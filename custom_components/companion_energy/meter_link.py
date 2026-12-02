"""Forward a Home Assistant meter sensor to a Companion Energy asset.

A *link* ties one sensor that totals up (state_class total or total_increasing)
to one asset, as one of the kinds in ``LINK_KINDS``:

- **Counter kinds** (electricity import/export) go to ``/telemetry`` as a
  cumulative kWh counter. The latest reading is sent once per interval when it
  changed since the last one sent. The API refuses a reading that is not newer
  than the last stored one, so the last-sent time is kept across restarts.
- **Interval kinds** (gas volume, heat) go to ``/interval-data`` as the amount
  used per interval of the asset's API integration. The amounts come from the
  recorder's 5-minute statistics, which HA keeps for about 10 days. That makes
  catching up after a restart the same code path as a normal run: every run
  sends every finished interval since the last one sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.helpers.event import (
    async_track_time_interval,
    async_track_utc_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .api_client import (
    CompanionEnergyApiClient,
    CompanionEnergyApiError,
    CompanionEnergyAuthError,
)
from .const import DOMAIN

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import CALLBACK_TYPE, HomeAssistant

_LOGGER = logging.getLogger(__name__)

STATISTICS_PERIOD = 300  # seconds: the recorder's short-term statistics
DEFAULT_COUNTER_INTERVAL = 300
STORAGE_VERSION = 1


@dataclass(frozen=True)
class LinkKind:
    """How a kind of meter reaches the API."""

    unit_class: str
    unit: str
    # Counter kinds: the telemetry field. Interval kinds: series type/direction.
    telemetry_field: str | None = None
    series_type: str | None = None
    direction: str | None = None

    @property
    def converter(self):
        return EnergyConverter if self.unit_class == "energy" else VolumeConverter

    @property
    def is_interval(self) -> bool:
        return self.series_type is not None


LINK_KINDS: dict[str, LinkKind] = {
    "electricity_import": LinkKind(
        "energy", UnitOfEnergy.KILO_WATT_HOUR, telemetry_field="consumption_kwh"
    ),
    "electricity_export": LinkKind(
        "energy", UnitOfEnergy.KILO_WATT_HOUR, telemetry_field="injection_kwh"
    ),
    "gas": LinkKind(
        "volume",
        UnitOfVolume.CUBIC_METERS,
        series_type="gas_volume",
        direction="consumption",
    ),
    "heat": LinkKind(
        "energy",
        UnitOfEnergy.KILO_WATT_HOUR,
        series_type="heat_energy",
        direction="injection",
    ),
}

# API integration granularities an interval link can serve from 5-minute
# statistics. 1T is finer than the statistics; 1D depends on which midnight.
SUPPORTED_GRANULARITIES: dict[str, int] = {
    "5T": 300,
    "15T": 900,
    "30T": 1800,
    "1H": 3600,
}


def api_granularity(asset: dict) -> str | None:
    """Granularity of the asset's API integration, if it has one."""
    for integration in asset.get("integrations") or []:
        if integration.get("type") == "api":
            return integration.get("granularity")
    return None


def period_amounts(rows: list[dict], period: int) -> dict[float, float]:
    """Amount used per period, keyed by period start; none right after a gap."""
    return {
        row["start"]: row["sum"] - previous["sum"]
        for previous, row in pairwise(rows)
        if row["start"] - previous["start"] == period
    }


def point(start: float, value: float) -> dict:
    """An interval-data point: UTC start of the interval and its amount."""
    return {
        "timestamp_utc": datetime.fromtimestamp(start, UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "value": round(value, 6),
    }


def interval_points(
    rows: list[dict], step: int, since: float, period: int = STATISTICS_PERIOD
) -> tuple[list[dict], float]:
    """Turn 5-minute statistics into points of *step* seconds from *since*.

    *rows* are the recorder's 5-minute rows ({"start": epoch, "sum": total}),
    oldest first, already in the API's unit. A row's sum is the total at the
    end of its period, so the amount used in a period is its sum minus the
    previous row's. A period right after a gap (HA was down) has no previous
    row and gets no amount, rather than lumping the gap into one interval.

    An interval is sent once all its periods have an amount. An interval that
    misses one is skipped once statistics exist past it, since the missing
    period will never come; until then it waits. Returns the points and the
    end of the last interval that is settled either way.
    """
    used = period_amounts(rows, period)
    if not rows:
        return [], since
    newest = rows[-1]["start"]
    per_interval = step // period

    points: list[dict] = []
    settled = since
    start = since
    while start + step - period <= newest:
        periods = [start + i * period for i in range(per_interval)]
        if all(p in used for p in periods):
            value = max(sum(used[p] for p in periods), 0.0)
            points.append(point(start, value))
        settled = start + step
        start += step
    return points, settled


class MeterLink:
    """One sensor forwarded to one asset."""

    def __init__(
        self,
        hass: HomeAssistant,
        api_client: CompanionEnergyApiClient,
        link: dict,
        state: dict,
        save: Callable[[], None],
        step: int,
    ) -> None:
        self.hass = hass
        self._client = api_client
        self.link = link
        self.kind = LINK_KINDS[link["kind"]]
        # Persisted: {"last_sent": epoch, "last_upload": epoch}
        self._state = state
        self._save = save
        self.step = step
        self.last_error: str | None = None
        self.last_error_at: datetime | None = None
        self._listeners: list[Callable[[], None]] = []

    @property
    def last_sent(self) -> float | None:
        return self._state.get("last_sent")

    @property
    def last_upload(self) -> datetime | None:
        """When the API last accepted an upload from this link."""
        ts = self._state.get("last_upload")
        return None if ts is None else datetime.fromtimestamp(ts, UTC)

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def record_error(self, error: str) -> None:
        self.last_error = error
        self.last_error_at = datetime.now(UTC)
        self._notify()

    def _mark_sent(self, until: float) -> None:
        self._state["last_sent"] = until
        self._save()

    def _mark_uploaded(self) -> None:
        self._state["last_upload"] = datetime.now(UTC).timestamp()
        self.last_error = None
        self.last_error_at = None
        self._save()
        self._notify()

    async def async_send_counter(self) -> None:
        """Send the sensor's reading if it changed since the last one sent."""
        state = self.hass.states.get(self.link["entity_id"])
        if state is None:
            return
        try:
            value = float(state.state)
        except ValueError:
            return  # unavailable / unknown
        changed = state.last_changed.timestamp()
        if self.last_sent is not None and changed <= self.last_sent:
            return
        unit = state.attributes.get("unit_of_measurement")
        kwh = self.kind.converter.convert(value, unit, self.kind.unit)
        field = self.kind.telemetry_field
        result = await self._client.submit_telemetry(
            self.link["customer_id"],
            self.link["asset_id"],
            {
                "timestamp_utc": state.last_changed.astimezone(UTC).strftime(
                    "%Y-%m-%dT%H:%M:%S"
                ),
                field: kwh,
            },
        )
        self._mark_uploaded()
        outcome = (result.get("results") or {}).get(field) or {}
        if outcome.get("success") is False:
            # Typically a reading not newer than one already stored (sent by
            # an earlier automation, say). Sending it again would fail again.
            _LOGGER.warning(
                "Companion did not store %s for asset %s: %s",
                self.link["entity_id"],
                self.link["asset_id"],
                outcome.get("error"),
            )
        self._mark_sent(changed)

    async def async_send_intervals(self, now: datetime) -> None:
        """Send every finished interval since the last one sent."""
        if self.last_sent is None:
            # A new link starts with the interval that just ended: the link was
            # added during it, and an automation it replaces may not have sent
            # it. Re-sending a timestamp overwrites it. Older history is a backfill.
            self._mark_sent(now.timestamp() // self.step * self.step - self.step)
        since = self.last_sent
        rows = await self._async_statistics(since - STATISTICS_PERIOD)
        points, settled = interval_points(rows, self.step, since)
        if points:
            await self._client.submit_interval_series(
                self.link["customer_id"],
                self.link["asset_id"],
                self.kind.series_type,
                self.kind.direction,
                points,
            )
            self._mark_uploaded()
        if settled > since:
            self._mark_sent(settled)

    async def _async_statistics(self, start: float) -> list[dict]:
        return await async_statistics(
            self.hass, self.link["entity_id"], self.kind, start, "5minute"
        )


async def async_statistics(
    hass: HomeAssistant, entity_id: str, kind: LinkKind, start: float, period: str
) -> list[dict]:
    """The recorder's *period* statistics of *entity_id* from *start*, in kind's unit."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import (
        statistics_during_period,
    )

    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        datetime.fromtimestamp(start, UTC),
        None,
        {entity_id},
        period,
        {kind.unit_class: kind.unit},
        {"sum"},
    )
    return [
        {"start": row["start"], "sum": row["sum"]}
        for row in result.get(entity_id, [])
        if row.get("sum") is not None
    ]


class MeterLinkManager:
    """Runs the links of one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api_client: CompanionEnergyApiClient,
        assets: dict[str, dict],
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._client = api_client
        self._assets = assets  # asset uuid -> asset
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.links"
        )
        self._data: dict[str, dict] = {}
        self.links: list[MeterLink] = []
        self._unsubs: list[CALLBACK_TYPE] = []

    async def async_start(self, links: list[dict]) -> None:
        self._data = await self._store.async_load() or {}
        for link in links:
            if link["kind"] not in LINK_KINDS:
                continue
            kind = LINK_KINDS[link["kind"]]
            asset = self._assets.get(link["asset_id"], {})
            if kind.is_interval:
                step = SUPPORTED_GRANULARITIES.get(api_granularity(asset) or "")
                if step is None:
                    _LOGGER.warning(
                        "Not forwarding %s: asset %s has no API integration with a "
                        "granularity of %s",
                        link["entity_id"],
                        link["asset_id"],
                        ", ".join(SUPPORTED_GRANULARITIES),
                    )
                    continue
            else:
                step = SUPPORTED_GRANULARITIES.get(
                    api_granularity(asset) or "", DEFAULT_COUNTER_INTERVAL
                )
            self.links.append(
                MeterLink(
                    self.hass,
                    self._client,
                    link,
                    self._data.setdefault(link["id"], {}),
                    self._save,
                    step,
                )
            )

        for meter in self.links:
            if meter.kind.is_interval:
                # Statistics for a 5-minute period are compiled right after it
                # ends; half a minute later they are in.
                self._unsubs.append(
                    async_track_utc_time_change(
                        self.hass,
                        self._interval_runner(meter),
                        minute=range(0, 60, 5),
                        second=30,
                    )
                )
            else:
                self._unsubs.append(
                    async_track_time_interval(
                        self.hass,
                        self._counter_runner(meter),
                        timedelta(seconds=meter.step),
                    )
                )

    def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()

    def _save(self) -> None:
        self._store.async_delay_save(lambda: self._data, 1)

    def _interval_runner(self, meter: MeterLink):
        async def run(now: datetime) -> None:
            await self._run(meter, meter.async_send_intervals(now))

        return run

    def _counter_runner(self, meter: MeterLink):
        async def run(now: datetime) -> None:
            await self._run(meter, meter.async_send_counter())

        return run

    async def _run(self, meter: MeterLink, upload) -> None:
        try:
            await upload
        except CompanionEnergyAuthError as exc:
            # The key was revoked or replaced: ask for a new one. Re-entering
            # it reloads the entry, and the links resume where they left off.
            meter.record_error(str(exc))
            self._entry.async_start_reauth(self.hass)
        except CompanionEnergyApiError as exc:
            meter.record_error(str(exc))
            # Interval links resend from the last interval sent; counter links
            # send the then-latest reading. Nothing is lost by waiting a run.
            _LOGGER.warning(
                "Uploading %s to asset %s failed, retrying next run: %s",
                meter.link["entity_id"],
                meter.link["asset_id"],
                exc,
            )
