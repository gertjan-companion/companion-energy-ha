"""HA services for Companion Energy."""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall

from .api_client import CompanionEnergyApiError
from .backfill import HOUR, backfill_points
from .const import (
    DATA_API_CLIENT,
    DATA_ASSET_COORDINATORS,
    DOMAIN,
    SERVICE_BACKFILL_STATISTICS,
    SERVICE_SUBMIT_ENERGY_INTERVALS,
    SERVICE_SUBMIT_GAS_INTERVALS,
    SERVICE_SUBMIT_HEAT_INTERVALS,
    SERVICE_SUBMIT_TELEMETRY,
)
from .meter_link import (
    LINK_KINDS,
    STATISTICS_PERIOD,
    SUPPORTED_GRANULARITIES,
    api_granularity,
    async_statistics,
)

_LOGGER = logging.getLogger(__name__)

_UUID_RE = (
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_UUID_FIELD = vol.All(str, vol.Match(_UUID_RE))

_ENERGY_DATA_POINT_SCHEMA = vol.Schema(
    {
        vol.Required("timestamp_utc"): str,
        vol.Required("energy_kwh"): vol.All(vol.Coerce(float), vol.Range(min=0)),
    }
)

_SUBMIT_ENERGY_INTERVALS_SCHEMA = vol.Schema(
    {
        vol.Required("customer_id"): _UUID_FIELD,
        vol.Required("asset_id"): _UUID_FIELD,
        vol.Optional("consumption"): [_ENERGY_DATA_POINT_SCHEMA],
        vol.Optional("injection"): [_ENERGY_DATA_POINT_SCHEMA],
    }
)

_SUBMIT_INTERVALS_SCHEMA = vol.Schema(
    {
        vol.Required("customer_id"): _UUID_FIELD,
        vol.Required("asset_id"): _UUID_FIELD,
        vol.Required("points"): vol.All(
            [
                {
                    vol.Required("timestamp_utc"): str,
                    vol.Required("value"): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=0, max=float("inf"), max_included=False),
                    ),
                }
            ],
            vol.Length(min=1),
        ),
    }
)


_INTERVAL_KINDS = [name for name, kind in LINK_KINDS.items() if kind.is_interval]

_BACKFILL_STATISTICS_SCHEMA = vol.Schema(
    {
        vol.Required("customer_id"): _UUID_FIELD,
        vol.Required("asset_id"): _UUID_FIELD,
        vol.Required("entity_id"): cv.entity_id,
        vol.Required("kind"): vol.In(_INTERVAL_KINDS),
        vol.Required("start"): cv.datetime,
        vol.Optional("end"): cv.datetime,
    }
)


def _temperature_celsius(value: float) -> float:
    if not math.isfinite(value) or value < -273.15:
        raise vol.Invalid("Temperature must be finite and at least -273.15 °C.")
    return value


_SUBMIT_TELEMETRY_SCHEMA = vol.Schema(
    {
        vol.Required("customer_id"): _UUID_FIELD,
        vol.Required("asset_id"): _UUID_FIELD,
        vol.Optional("timestamp_utc"): str,
        vol.Optional("soc"): vol.All(vol.Coerce(float), vol.Range(min=0, max=1)),
        vol.Optional("power_kw"): vol.Coerce(float),
        vol.Optional("consumption_kwh"): vol.Coerce(float),
        vol.Optional("injection_kwh"): vol.Coerce(float),
        vol.Optional("inlet_temperature_celsius"): vol.All(
            vol.Coerce(float), _temperature_celsius
        ),
        vol.Optional("outlet_temperature_celsius"): vol.All(
            vol.Coerce(float), _temperature_celsius
        ),
    }
)


def async_register_services(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Register integration services (idempotent — only registers once)."""
    if hass.services.has_service(DOMAIN, SERVICE_SUBMIT_TELEMETRY):
        return

    def _get_customer_entry_data(customer_id: str) -> dict:
        for entry_data in hass.data.get(DOMAIN, {}).values():
            if customer_id in entry_data[DATA_ASSET_COORDINATORS]:
                return entry_data
        raise ServiceValidationError("Companion Energy customer is not configured.")

    async def handle_submit_energy_intervals(call: ServiceCall) -> None:
        customer_id: str = call.data["customer_id"]
        asset_id: str = call.data["asset_id"]
        consumption: list | None = call.data.get("consumption")
        injection: list | None = call.data.get("injection")

        if not consumption and not injection:
            raise ServiceValidationError(
                "At least one of consumption or injection must be provided."
            )

        api_client = _get_customer_entry_data(customer_id)[DATA_API_CLIENT]

        try:
            result = await api_client.submit_energy_intervals(
                customer_id,
                asset_id,
                consumption=consumption,
                injection=injection,
            )
        except CompanionEnergyApiError as exc:
            raise HomeAssistantError(
                f"Energy interval submission failed: {exc}"
            ) from exc

        _LOGGER.debug("Energy intervals result for %s: %s", asset_id, result)

        hass.bus.async_fire(
            f"{DOMAIN}_energy_intervals_result",
            {
                "asset_id": asset_id,
                "customer_id": customer_id,
                "consumption_points": result.get("consumption_points"),
                "injection_points": result.get("injection_points"),
            },
        )

    async def handle_submit_heat_intervals(call: ServiceCall) -> None:
        customer_id: str = call.data["customer_id"]
        asset_id: str = call.data["asset_id"]
        api_client = _get_customer_entry_data(customer_id)[DATA_API_CLIENT]

        try:
            await api_client.submit_heat_intervals(
                customer_id, asset_id, call.data["points"]
            )
        except CompanionEnergyApiError as exc:
            raise HomeAssistantError(f"Heat interval submission failed: {exc}") from exc

    async def handle_submit_gas_intervals(call: ServiceCall) -> None:
        customer_id: str = call.data["customer_id"]
        asset_id: str = call.data["asset_id"]
        api_client = _get_customer_entry_data(customer_id)[DATA_API_CLIENT]

        try:
            await api_client.submit_gas_intervals(
                customer_id, asset_id, call.data["points"]
            )
        except CompanionEnergyApiError as exc:
            raise HomeAssistantError(f"Gas interval submission failed: {exc}") from exc

    async def handle_backfill_statistics(call: ServiceCall) -> dict[str, Any]:
        customer_id: str = call.data["customer_id"]
        asset_id: str = call.data["asset_id"]
        entity_id: str = call.data["entity_id"]
        kind = LINK_KINDS[call.data["kind"]]
        entry_data = _get_customer_entry_data(customer_id)
        coordinator = entry_data[DATA_ASSET_COORDINATORS][customer_id]
        asset = next(
            (a for a in coordinator.data.get("assets", []) if a["uuid"] == asset_id),
            None,
        )
        if asset is None:
            raise ServiceValidationError("Asset not found for this customer.")
        step = SUPPORTED_GRANULARITIES.get(api_granularity(asset) or "")
        if step is None:
            raise ServiceValidationError(
                "The asset needs an API integration with a granularity of "
                f"{', '.join(SUPPORTED_GRANULARITIES)}."
            )

        start = dt_util.as_utc(call.data["start"]).timestamp()
        end = dt_util.as_utc(call.data.get("end") or dt_util.utcnow()).timestamp()
        if start >= end:
            raise ServiceValidationError("start must be before end.")

        hour_rows = await async_statistics(hass, entity_id, kind, start - HOUR, "hour")
        short_rows = await async_statistics(
            hass, entity_id, kind, start - STATISTICS_PERIOD, "5minute"
        )
        points = backfill_points(hour_rows, short_rows, step, start, end)
        if points:
            try:
                await entry_data[DATA_API_CLIENT].submit_interval_series(
                    customer_id, asset_id, kind.series_type, kind.direction, points
                )
            except CompanionEnergyApiError as exc:
                raise HomeAssistantError(f"Backfill failed: {exc}") from exc
        return {
            "points": len(points),
            "first": points[0]["timestamp_utc"] if points else None,
            "last": points[-1]["timestamp_utc"] if points else None,
        }

    async def handle_submit_telemetry(call: ServiceCall) -> None:
        customer_id: str = call.data["customer_id"]
        asset_id: str = call.data["asset_id"]

        # Mutual exclusion: power_kw vs energy counters
        has_power = "power_kw" in call.data
        has_energy = "consumption_kwh" in call.data or "injection_kwh" in call.data
        if has_power and has_energy:
            raise ServiceValidationError(
                "power_kw and consumption_kwh/injection_kwh are mutually exclusive."
            )

        payload: dict[str, Any] = {
            k: v
            for k, v in call.data.items()
            if k not in ("customer_id", "asset_id") and v is not None
        }
        temperature_fields = [
            field
            for field in ("inlet_temperature_celsius", "outlet_temperature_celsius")
            if field in payload
        ]

        entry_data = _get_customer_entry_data(customer_id)
        api_client = entry_data[DATA_API_CLIENT]

        try:
            result = await api_client.submit_telemetry(customer_id, asset_id, payload)
        except CompanionEnergyApiError as exc:
            if exc.status == 422 and temperature_fields:
                raise HomeAssistantError(
                    "The Customer API rejected the telemetry request (HTTP 422). "
                    "Temperature upload requires Customer API support for the temperature fields. "
                    "If your API supports them, check the other values and timestamp."
                ) from exc
            raise HomeAssistantError(f"Telemetry submission failed: {exc}") from exc

        _LOGGER.debug("Telemetry result for %s: %s", asset_id, result)
        results = result.get("results", {})

        # Fire event so automations can react
        hass.bus.async_fire(
            f"{DOMAIN}_telemetry_result",
            {
                "asset_id": asset_id,
                "customer_id": customer_id,
                "results": results,
            },
        )

        # If SOC was submitted and succeeded, update the coordinator immediately
        submitted_soc: float | None = payload.get("soc")
        if submitted_soc is not None:
            soc_success = results.get("soc", {}).get("success", False)
            if soc_success:
                asset_coordinators = entry_data[DATA_ASSET_COORDINATORS]
                coordinator = asset_coordinators.get(customer_id)
                if coordinator and coordinator.data:
                    updated_data = dict(coordinator.data)
                    updated_data["last_soc"] = {
                        **coordinator.data.get("last_soc", {}),
                        asset_id: submitted_soc,
                    }
                    coordinator.async_set_updated_data(updated_data)

        unconfirmed = [
            field
            for field in temperature_fields
            if results.get(field, {}).get("success") is not True
        ]
        if unconfirmed:
            raise HomeAssistantError(
                "The Customer API did not confirm temperature upload for: "
                f"{', '.join(unconfirmed)}. Check API support and telemetry results."
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SUBMIT_ENERGY_INTERVALS,
        handle_submit_energy_intervals,
        schema=_SUBMIT_ENERGY_INTERVALS_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SUBMIT_HEAT_INTERVALS,
        handle_submit_heat_intervals,
        schema=_SUBMIT_INTERVALS_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SUBMIT_GAS_INTERVALS,
        handle_submit_gas_intervals,
        schema=_SUBMIT_INTERVALS_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKFILL_STATISTICS,
        handle_backfill_statistics,
        schema=_BACKFILL_STATISTICS_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SUBMIT_TELEMETRY,
        handle_submit_telemetry,
        schema=_SUBMIT_TELEMETRY_SCHEMA,
    )
