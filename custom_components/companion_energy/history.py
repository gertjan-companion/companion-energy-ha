"""Import assets' interval data from the Companion platform as HA statistics.

Each asset's data on the Companion platform can be read back. Where the
analytics API knows the asset, every sensor is offered on its own, so one
source can be chosen over another. Otherwise the Customer API's series are
offered, each from the source Companion prefers for it. A chosen sensor or
series becomes one external statistic in Home Assistant's long-term
statistics, so it can go in the Energy dashboard or next to a local meter.

Data reaches Companion with a delay that depends on its source, and can be
corrected afterwards. Each run therefore re-imports the last few days, which
overwrites the same hours. Older history goes through the import action.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .api_client import CompanionEnergyApiError, CompanionEnergyAuthError
from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import CALLBACK_TYPE, HomeAssistant

    from .analytics import CompanionAnalyticsClient
    from .api_client import CompanionEnergyApiClient

_LOGGER = logging.getLogger(__name__)

# Chosen series, as series_key() strings. Nothing chosen means no import.
CONF_IMPORT_SERIES = "import_series"
DATA_IMPORTER = "importer"
IMPORT_DAYS = 7
IMPORT_EVERY = timedelta(hours=3)
HOUR = 3600

# Series that add up per period, so they make sense as an HA sum.
SERIES_LABELS = {
    "energy": "energy",
    "gas_volume": "gas volume",
    "gas_energy": "gas energy",
    "heat_energy": "heat",
}
# Analytics sensor types that add up per period.
SENSOR_LABELS = {
    "ENERGY": "energy",
    "GAS_VOLUME": "gas volume",
    "GAS_ENERGY": "gas energy",
    "HEAT_ENERGY": "heat",
    "REPORTING_ENERGY": "reporting energy",
    "REPORTING_GAS_ENERGY": "reporting gas energy",
}
GRANULARITY_LABELS = {
    "1T": "1 min",
    "5T": "5 min",
    "15T": "15 min",
    "30T": "30 min",
    "1H": "hourly",
    "1D": "daily",
}

# Grids that fold into HA's hourly statistics. A daily amount lands on the
# hour the day starts; series on no fixed grid (quarters, months) are left out.
GRID_SECONDS = {"1T": 60, "5T": 300, "15T": 900, "30T": 1800, "1H": 3600, "1D": 86400}


def statistic_id(asset_uuid: str, series_type: str, direction: str | None) -> str:
    return (
        f"{DOMAIN}:{asset_uuid.replace('-', '').lower()}_{series_type}"
        f"_{direction or 'total'}"
    )


def series_key(asset_uuid: str, series_type: str, direction: str | None) -> str:
    """A Customer API series of the asset: whichever source Companion prefers."""
    return f"{asset_uuid}|{series_type}|{direction or ''}"


def sensor_key(asset_uuid: str, sensor_uuid: str) -> str:
    """One sensor of the asset, read through the analytics API."""
    return f"{asset_uuid}|sensor|{sensor_uuid}"


def sensor_statistic_id(asset_uuid: str, sensor: dict) -> str:
    return (
        f"{DOMAIN}:{asset_uuid.replace('-', '').lower()}"
        f"_{sensor['sensor_type'].lower()}_{(sensor.get('direction') or 'total').lower()}"
        f"_{sensor['uuid'].replace('-', '').lower()[:8]}"
    )


def _day(stamp: str | None) -> str:
    return (stamp or "?")[:10]


def sensor_label(asset: dict, sensor: dict, preferred: bool) -> str:
    parts = [
        f"{asset['name']}: {SENSOR_LABELS[sensor['sensor_type']]} "
        f"{(sensor.get('direction') or '').lower()}".rstrip(),
        GRANULARITY_LABELS.get(sensor.get("granularity"), sensor.get("granularity")),
        f"{_day(sensor.get('datetime_first_data_utc'))} → "
        f"{_day(sensor.get('datetime_last_data_utc'))}",
        f"sensor {sensor['uuid'][:8]}",
    ]
    if preferred:
        parts.append("preferred")
    return " · ".join(str(part) for part in parts if part)


def _epoch(stamp: str) -> float:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def hourly_amounts(series: dict) -> dict[float, float] | None:
    """The series' amounts summed per UTC hour, or None if it has no usable grid."""
    if GRID_SECONDS.get(series.get("granularity") or "") is None:
        return None
    hours: dict[float, float] = {}
    for point in series.get("points") or []:
        value = point.get("value")
        if value is None:
            continue
        hour = _epoch(point["timestamp_utc"]) // HOUR * HOUR
        hours[hour] = hours.get(hour, 0.0) + value
    return hours


def cumulative(hours: dict[float, float], base: float) -> list[dict]:
    """HA statistic rows: the running total at the end of each hour."""
    rows, total = [], base
    for hour in sorted(hours):
        total += hours[hour]
        rows.append({"start": datetime.fromtimestamp(hour, UTC), "sum": total})
    return rows


# The API spells some units in ASCII; HA (and its Energy dashboard) wants these.
_UNITS = {"m3": "m³", "ft3": "ft³"}


def _metadata(name: str, unit: str | None, sid: str) -> dict[str, Any]:
    unit = _UNITS.get(unit, unit)
    metadata: dict[str, Any] = {
        "has_sum": True,
        "name": name,
        "source": DOMAIN,
        "statistic_id": sid,
        "unit_of_measurement": unit,
    }
    try:  # 2025.x: mean_type and unit_class replace has_mean
        from homeassistant.components.recorder.models import StatisticMeanType
    except ImportError:
        metadata["has_mean"] = False
    else:
        metadata["mean_type"] = StatisticMeanType.NONE
        metadata["unit_class"] = next(
            (
                converter.UNIT_CLASS
                for converter in (EnergyConverter, VolumeConverter)
                if unit in converter.VALID_UNITS
            ),
            None,
        )
    return metadata


def _series_name(asset: dict, series: dict) -> str:
    return " ".join(
        part
        for part in (
            asset.get("name"),
            SERIES_LABELS[series["type"]],
            series.get("direction"),
        )
        if part
    )


class CompanionDataImporter:
    """Keeps the entry's chosen Companion data in HA statistics."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api_client: CompanionEnergyApiClient,
        analytics: CompanionAnalyticsClient,
        assets: dict[str, dict],
        selected: list[str],
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._client = api_client
        self._analytics = analytics
        self.assets = assets  # asset uuid -> asset, with "customer_id"
        self.selected = set(selected)  # sensor_key() / series_key() strings
        self._unsub: CALLBACK_TYPE | None = None

    def selected_assets(self) -> list[dict]:
        """Assets with at least one chosen sensor or series."""
        chosen = {key.split("|", 1)[0] for key in self.selected}
        return [asset for uuid, asset in self.assets.items() if uuid in chosen]

    async def _async_sensors(self, asset: dict) -> list[dict] | None:
        """The asset's importable sensors, or None if analytics can't serve it."""
        try:
            sensors = await self._analytics.asset_sensors(
                asset["customer_id"], asset["uuid"]
            )
        except CompanionEnergyApiError as exc:
            # A key without assets:read / sensordata:read, say: use the Customer API.
            _LOGGER.debug("No analytics sensors for %s: %s", asset["name"], exc)
            return None
        if sensors is None:
            return None
        return [s for s in sensors if s.get("sensor_type") in SENSOR_LABELS]

    async def async_options(self, asset: dict) -> list[dict]:
        """What can be imported for the asset: [{"key", "label"}]."""
        sensors = await self._async_sensors(asset)
        if sensors is not None:
            preferred = set()
            for combo in {(s["sensor_type"], s["direction"]) for s in sensors}:
                try:
                    uuid = await self._analytics.preferred_sensor(
                        asset["customer_id"], asset["uuid"], *combo
                    )
                except CompanionEnergyApiError:
                    uuid = None
                if uuid:
                    preferred.add(uuid)
            return [
                {
                    "key": sensor_key(asset["uuid"], s["uuid"]),
                    "label": sensor_label(asset, s, s["uuid"] in preferred),
                }
                for s in sensors
            ]

        now = datetime.now(UTC)
        data = await self._client.get_interval_data(
            asset["customer_id"],
            asset["uuid"],
            start=now - timedelta(days=3),
            end=now,
            types=list(SERIES_LABELS),
        )
        return [
            {
                "key": series_key(
                    asset["uuid"], series["type"], series.get("direction")
                ),
                "label": f"{asset['name']}: "
                f"{_series_name({}, series)} "
                f"({series.get('unit')}, {series.get('granularity')})",
            }
            for series in data.get("series") or []
            if series.get("type") in SERIES_LABELS
            and GRID_SECONDS.get(series.get("granularity") or "") is not None
        ]

    def async_start(self) -> None:
        from homeassistant.helpers.event import async_track_time_interval

        self._unsub = async_track_time_interval(
            self.hass, self._async_scheduled, IMPORT_EVERY
        )
        self._entry.async_create_background_task(
            self.hass, self._async_scheduled(), f"{DOMAIN} data import"
        )

    def async_stop(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    async def _async_scheduled(self, _now: datetime | None = None) -> None:
        start = datetime.now(UTC) - timedelta(days=IMPORT_DAYS)
        for asset in self.selected_assets():
            try:
                await self.async_import_asset(asset, start)
            except CompanionEnergyAuthError:
                self._entry.async_start_reauth(self.hass)
                return
            except CompanionEnergyApiError as exc:
                _LOGGER.warning(
                    "Importing Companion data for %s failed: %s", asset["name"], exc
                )

    async def async_import_asset(self, asset: dict, start: datetime) -> int:
        """Import the asset's chosen data from *start* to now. Returns hours written."""
        start = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        end = datetime.now(UTC)
        chosen = {k for k in self.selected if k.split("|", 1)[0] == asset["uuid"]}
        written = 0

        sensor_ids = {k.split("|")[2] for k in chosen if k.split("|")[1] == "sensor"}
        if sensor_ids:
            sensors = {s["uuid"]: s for s in await self._async_sensors(asset) or []}
            for sensor_id in sorted(sensor_ids):
                sensor = sensors.get(sensor_id)
                if sensor is None:
                    _LOGGER.warning(
                        "Sensor %s of %s is no longer available to import",
                        sensor_id,
                        asset["name"],
                    )
                    continue
                hours = await self._analytics.sensor_hours(
                    asset["customer_id"], sensor_id, start, end
                )
                sid = sensor_statistic_id(asset["uuid"], sensor)
                name = sensor_label(asset, sensor, False).split(" · ")
                written += await self._async_write(
                    _metadata(
                        f"{name[0].replace(': ', ' ')} ({name[1]}, {name[-1]})",
                        sensor.get("unit"),
                        sid,
                    ),
                    hours,
                )

        if chosen - {sensor_key(asset["uuid"], s) for s in sensor_ids}:
            data = await self._client.get_interval_data(
                asset["customer_id"],
                asset["uuid"],
                start=start,
                end=end,
                types=list(SERIES_LABELS),
            )
            for series in data.get("series") or []:
                if series.get("type") not in SERIES_LABELS:
                    continue
                key = series_key(asset["uuid"], series["type"], series.get("direction"))
                if key not in chosen:
                    continue
                hours = hourly_amounts(series)
                sid = statistic_id(
                    asset["uuid"], series["type"], series.get("direction")
                )
                written += await self._async_write(
                    _metadata(_series_name(asset, series), series.get("unit"), sid),
                    hours or {},
                )
        return written

    async def _async_write(self, metadata: dict, hours: dict[float, float]) -> int:
        if not hours:
            return 0
        base = await self._async_sum_before(metadata["statistic_id"], min(hours))
        self._add_statistics(metadata, cumulative(hours, base))
        return len(hours)

    async def _async_sum_before(self, sid: str, hour: float) -> float:
        """The statistic's total before *hour*, so a re-import continues it."""
        from homeassistant.components.recorder import get_instance
        from homeassistant.components.recorder.statistics import (
            statistics_during_period,
        )

        result = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            datetime.fromtimestamp(hour, UTC) - timedelta(days=366),
            datetime.fromtimestamp(hour, UTC),
            {sid},
            "hour",
            None,
            {"sum"},
        )
        rows = [row for row in result.get(sid, []) if row.get("sum") is not None]
        return rows[-1]["sum"] if rows else 0.0

    def _add_statistics(self, metadata: dict, rows: list[dict]) -> None:
        from homeassistant.components.recorder.statistics import (
            async_add_external_statistics,
        )

        async_add_external_statistics(self.hass, metadata, rows)


SERVICE_IMPORT_COMPANION_DATA = "import_companion_data"


def async_register_import_action(hass: HomeAssistant) -> None:
    """Register companion_energy.import_companion_data once."""
    import voluptuous as vol
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
    from homeassistant.helpers import config_validation as cv
    from homeassistant.util import dt as dt_util

    if hass.services.has_service(DOMAIN, SERVICE_IMPORT_COMPANION_DATA):
        return

    async def handle(call) -> dict[str, Any]:
        importers = [
            data[DATA_IMPORTER]
            for data in hass.data.get(DOMAIN, {}).values()
            if DATA_IMPORTER in data
        ]
        wanted = call.data.get("asset_id")
        targets = [
            (importer, asset)
            for importer in importers
            for asset in importer.selected_assets()
            if wanted in (None, asset["uuid"])
        ]
        if not targets:
            raise ServiceValidationError(
                "No series chosen for import. Choose them under Configure → "
                "Import Companion data into statistics."
            )
        start = dt_util.as_utc(call.data["start"])
        hours = 0
        try:
            for importer, asset in targets:
                hours += await importer.async_import_asset(asset, start)
        except CompanionEnergyApiError as exc:
            raise HomeAssistantError(f"Import failed: {exc}") from exc
        return {"assets": len(targets), "hours": hours}

    hass.services.async_register(
        DOMAIN,
        SERVICE_IMPORT_COMPANION_DATA,
        handle,
        schema=vol.Schema(
            {
                vol.Optional("asset_id"): cv.string,
                vol.Required("start"): cv.datetime,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
