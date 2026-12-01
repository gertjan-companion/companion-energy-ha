"""Tests for forwarding meter sensors to assets."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.companion_energy.api_client import (
    CompanionEnergyApiError,
    CompanionEnergyAuthError,
)
from custom_components.companion_energy.config_flow import CompanionEnergyOptionsFlow
from custom_components.companion_energy.meter_link import (
    MeterLink,
    MeterLinkManager,
    interval_points,
)
from custom_components.companion_energy.sensor import MeterLinkStatusSensor

T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC).timestamp()
CUSTOMER = "cust-1"
GAS = "gas-asset"
GRID = "grid-asset"


def rows(*sums, start=T0 - 300):
    """5-minute statistics rows from *start*, one per sum (None = missing)."""
    return [
        {"start": start + i * 300, "sum": s}
        for i, s in enumerate(sums)
        if s is not None
    ]


# ---------------------------------------------------------------------------
# interval_points
# ---------------------------------------------------------------------------


def test_five_minute_points_are_the_change_per_period():
    points, settled = interval_points(rows(10, 10.5, 10.5, 11.25), 300, T0)
    assert points == [
        {"timestamp_utc": "2026-12-01T10:00:00Z", "value": 0.5},
        {"timestamp_utc": "2026-12-01T10:05:00Z", "value": 0},
        {"timestamp_utc": "2026-12-01T10:10:00Z", "value": 0.75},
    ]
    assert settled == T0 + 900


def test_longer_intervals_add_up_their_periods():
    points, settled = interval_points(rows(10, 10.5, 10.5, 11.25), 900, T0)
    assert points == [{"timestamp_utc": "2026-12-01T10:00:00Z", "value": 1.25}]
    assert settled == T0 + 900


def test_unfinished_interval_waits():
    points, settled = interval_points(rows(10, 10.5, 10.5), 900, T0)
    assert points == []
    assert settled == T0


def test_interval_with_a_gap_is_skipped_once_data_continues():
    # 10:05 is missing, so 10:05 and 10:10 have no amount: 10:00-10:15 never
    # completes. 10:15-10:30 does.
    sums = (10, 10.5, None, 11, 11.5, 12, 12.5)
    points, settled = interval_points(rows(*sums), 900, T0)
    assert points == [{"timestamp_utc": "2026-12-01T10:15:00Z", "value": 1.5}]
    assert settled == T0 + 1800


def test_negative_amounts_become_zero():
    points, _ = interval_points(rows(10, 9.8), 300, T0)
    assert points == [{"timestamp_utc": "2026-12-01T10:00:00Z", "value": 0}]


def test_no_statistics_sends_nothing():
    assert interval_points([], 300, T0) == ([], T0)


# ---------------------------------------------------------------------------
# Counter links (electricity)
# ---------------------------------------------------------------------------


def _link(hass, client, kind="electricity_import", entity="sensor.p1_import"):
    state, saves = {}, []
    link = MeterLink(
        hass,
        client,
        {
            "id": "l1",
            "customer_id": CUSTOMER,
            "asset_id": GRID,
            "entity_id": entity,
            "kind": kind,
        },
        state,
        lambda: saves.append(dict(state)),
        300,
    )
    return link, state, saves


async def test_counter_sends_the_reading_in_kwh_once(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set("sensor.p1_import", "1234567", {"unit_of_measurement": "Wh"})
    client = AsyncMock()
    client.submit_telemetry.return_value = {
        "results": {"consumption_kwh": {"success": True}}
    }
    link, state, _ = _link(hass, client)

    await link.async_send_counter()
    await link.async_send_counter()

    client.submit_telemetry.assert_awaited_once()
    customer, asset, payload = client.submit_telemetry.await_args.args
    assert (customer, asset) == (CUSTOMER, GRID)
    assert payload["consumption_kwh"] == pytest.approx(1234.567)
    changed = hass.states.get("sensor.p1_import").last_changed
    assert payload["timestamp_utc"] == changed.strftime("%Y-%m-%dT%H:%M:%S")
    assert state["last_sent"] == changed.timestamp()


async def test_counter_skips_unavailable(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set("sensor.p1_import", "unavailable")
    client = AsyncMock()
    link, state, _ = _link(hass, client)
    await link.async_send_counter()
    client.submit_telemetry.assert_not_awaited()
    assert state == {}


async def test_counter_refused_reading_is_not_sent_again(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set("sensor.p1_export", "5", {"unit_of_measurement": "kWh"})
    client = AsyncMock()
    client.submit_telemetry.return_value = {
        "results": {"injection_kwh": {"success": False, "error": "not newer"}}
    }
    link, state, _ = _link(hass, client, "electricity_export", "sensor.p1_export")
    await link.async_send_counter()
    await link.async_send_counter()
    assert client.submit_telemetry.await_count == 1
    assert "last_sent" in state


# ---------------------------------------------------------------------------
# Interval links (gas, heat)
# ---------------------------------------------------------------------------


async def test_new_interval_link_sends_the_interval_it_was_added_in(tmp_path):
    # Added at 09:57, first run at 10:00:30: 09:55-10:00 goes out, not only
    # what follows.
    client = AsyncMock()
    link, state, _ = _link(HomeAssistant(str(tmp_path)), client, "gas", "sensor.gas")
    with patch.object(
        link,
        "_async_statistics",
        AsyncMock(return_value=rows(1, 1.4, start=T0 - 600)),
    ) as stats:
        await link.async_send_intervals(datetime.fromtimestamp(T0 + 30, UTC))

    stats.assert_awaited_once_with(T0 - 600)
    points = client.submit_interval_series.await_args.args[4]
    assert points == [{"timestamp_utc": "2026-12-01T09:55:00Z", "value": 0.4}]
    assert state["last_sent"] == T0


async def test_new_interval_link_keeps_its_start_when_the_upload_fails(tmp_path):
    client = AsyncMock()
    client.submit_interval_series.side_effect = CompanionEnergyApiError("503")
    link, state, _ = _link(HomeAssistant(str(tmp_path)), client, "gas", "sensor.gas")
    with (
        patch.object(
            link,
            "_async_statistics",
            AsyncMock(return_value=rows(1, 1.4, start=T0 - 600)),
        ),
        pytest.raises(CompanionEnergyApiError),
    ):
        await link.async_send_intervals(datetime.fromtimestamp(T0 + 30, UTC))
    assert state["last_sent"] == T0 - 300


async def test_interval_link_sends_everything_since_the_last_interval(tmp_path):
    client = AsyncMock()
    link, state, _ = _link(HomeAssistant(str(tmp_path)), client, "gas", "sensor.gas")
    state["last_sent"] = T0
    with patch.object(
        link, "_async_statistics", AsyncMock(return_value=rows(1, 1.2, 1.2, 1.5))
    ) as stats:
        await link.async_send_intervals(datetime.fromtimestamp(T0 + 930, UTC))

    stats.assert_awaited_once_with(T0 - 300)
    client.submit_interval_series.assert_awaited_once()
    customer, asset, series_type, direction, points = (
        client.submit_interval_series.await_args.args
    )
    assert (customer, asset, series_type, direction) == (
        CUSTOMER,
        GRID,
        "gas_volume",
        "consumption",
    )
    assert [p["value"] for p in points] == pytest.approx([0.2, 0, 0.3])
    assert state["last_sent"] == T0 + 900


async def test_failed_interval_upload_is_resent_next_run(tmp_path):
    client = AsyncMock()
    client.submit_interval_series.side_effect = CompanionEnergyApiError("503")
    link, state, _ = _link(HomeAssistant(str(tmp_path)), client, "heat", "sensor.h")
    state["last_sent"] = T0
    with (
        patch.object(link, "_async_statistics", AsyncMock(return_value=rows(1, 2))),
        pytest.raises(CompanionEnergyApiError),
    ):
        await link.async_send_intervals(datetime.fromtimestamp(T0 + 330, UTC))
    assert state["last_sent"] == T0


async def test_manager_records_upload_errors_instead_of_raising(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = MagicMock(entry_id="e")
    manager = MeterLinkManager(hass, entry, AsyncMock(), {})
    link, _, _ = _link(hass, AsyncMock(), "gas", "sensor.gas")
    seen = []
    link.async_add_listener(lambda: seen.append(link.last_error))

    async def fail():
        raise CompanionEnergyApiError("HTTP 500")

    await manager._run(link, fail())

    assert link.last_error == "HTTP 500"
    assert link.last_error_at is not None
    assert seen == ["HTTP 500"]
    entry.async_start_reauth.assert_not_called()


async def test_manager_asks_for_a_new_key_when_it_is_refused(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    entry = MagicMock(entry_id="e")
    manager = MeterLinkManager(hass, entry, AsyncMock(), {})
    link, _, _ = _link(hass, AsyncMock())

    async def refused():
        raise CompanionEnergyAuthError("HTTP 401", status=401)

    await manager._run(link, refused())

    entry.async_start_reauth.assert_called_once_with(hass)
    assert link.last_error == "HTTP 401"


async def test_successful_upload_is_recorded_and_clears_the_error(tmp_path):
    client = AsyncMock()
    link, state, _ = _link(HomeAssistant(str(tmp_path)), client, "gas", "sensor.gas")
    state["last_sent"] = T0
    link.record_error("HTTP 503")
    with patch.object(link, "_async_statistics", AsyncMock(return_value=rows(1, 1.5))):
        await link.async_send_intervals(datetime.fromtimestamp(T0 + 330, UTC))
    assert link.last_error is None
    assert link.last_upload is not None
    assert "last_upload" in state


async def test_status_sensor_shows_the_link(tmp_path):
    link, state, _ = _link(
        HomeAssistant(str(tmp_path)), AsyncMock(), "gas", "sensor.gas"
    )
    state["last_upload"] = T0
    link.record_error("HTTP 503")
    sensor = MeterLinkStatusSensor(link)
    assert sensor.name == "Gas upload"
    assert sensor.unique_id == "companion_energy_link_l1"
    assert sensor.device_info["identifiers"] == {("companion_energy", GRID)}
    assert sensor.native_value == datetime.fromtimestamp(T0, UTC)
    assert sensor.extra_state_attributes["source"] == "sensor.gas"
    assert sensor.extra_state_attributes["last_error"] == "HTTP 503"


async def test_manager_skips_interval_links_without_a_usable_api_integration(
    tmp_path,
):
    hass = HomeAssistant(str(tmp_path))
    assets = {
        GAS: {"uuid": GAS, "integrations": [{"type": "api", "granularity": "1D"}]},
        "heat-asset": {
            "uuid": "heat-asset",
            "integrations": [{"type": "api", "granularity": "15T"}],
        },
    }
    manager = MeterLinkManager(hass, MagicMock(entry_id="e"), AsyncMock(), assets)
    links = [
        {
            "id": "a",
            "customer_id": CUSTOMER,
            "asset_id": GAS,
            "entity_id": "sensor.g",
            "kind": "gas",
        },
        {
            "id": "b",
            "customer_id": CUSTOMER,
            "asset_id": "heat-asset",
            "entity_id": "sensor.h",
            "kind": "heat",
        },
        {
            "id": "c",
            "customer_id": CUSTOMER,
            "asset_id": GRID,
            "entity_id": "sensor.e",
            "kind": "electricity_import",
        },
    ]
    with (
        patch.object(manager._store, "async_load", AsyncMock(return_value=None)),
        patch(
            "custom_components.companion_energy.meter_link.async_track_utc_time_change"
        ),
        patch(
            "custom_components.companion_energy.meter_link.async_track_time_interval"
        ),
    ):
        await manager.async_start(links)

    assert [(m.link["id"], m.step) for m in manager.links] == [("b", 900), ("c", 300)]


# ---------------------------------------------------------------------------
# Options flow
# ---------------------------------------------------------------------------


def _options_flow(hass, options=None):
    coordinator = MagicMock()
    coordinator.data = {
        "assets": [
            {
                "uuid": GAS,
                "name": "Home",
                "asset_type": "gas connection",
                "integrations": [
                    {"type": "fluvius", "granularity": None},
                    {"type": "api", "granularity": "5T"},
                ],
            },
            {"uuid": GRID, "name": "Home", "asset_type": "grid connection"},
        ]
    }
    entry = MagicMock(entry_id="e", options=options or {})
    hass.data["companion_energy"] = {
        "e": {"asset_coordinators": {CUSTOMER: coordinator}}
    }
    flow = CompanionEnergyOptionsFlow(entry)
    flow.hass = hass
    return flow


async def test_options_add_link(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set(
        "sensor.gas",
        "10",
        {"unit_of_measurement": "ft³", "state_class": "total_increasing"},
    )
    flow = _options_flow(hass)

    result = await flow.async_step_add_link(
        {"asset_id": GAS, "kind": "gas", "entity_id": "sensor.gas"}
    )

    assert result["type"] == "create_entry"
    [link] = result["data"]["links"]
    assert {k: v for k, v in link.items() if k != "id"} == {
        "customer_id": CUSTOMER,
        "asset_id": GAS,
        "entity_id": "sensor.gas",
        "kind": "gas",
    }


@pytest.mark.parametrize(
    ("asset", "kind", "attributes", "error"),
    [
        (GAS, "gas", {"unit_of_measurement": "m³"}, {"entity_id": "not_a_total"}),
        (
            GAS,
            "gas",
            {"unit_of_measurement": "kWh", "state_class": "total"},
            {"entity_id": "unit_not_volume"},
        ),
        (
            GRID,
            "heat",
            {"unit_of_measurement": "kWh", "state_class": "total"},
            {"asset_id": "granularity_unsupported"},
        ),
    ],
)
async def test_options_add_link_rejects(tmp_path, asset, kind, attributes, error):
    hass = HomeAssistant(str(tmp_path))
    hass.states.async_set("sensor.meter", "1", attributes)
    result = await _options_flow(hass).async_step_add_link(
        {"asset_id": asset, "kind": kind, "entity_id": "sensor.meter"}
    )
    assert result["type"] == "form"
    assert result["errors"] == error


async def test_options_add_link_waits_for_the_assets(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    flow = _options_flow(hass)
    hass.data["companion_energy"] = {}  # reloading after the previous link

    result = await flow.async_step_add_link()

    assert result["type"] == "abort"
    assert result["reason"] == "assets_not_loaded"


async def test_options_remove_link(tmp_path):
    links = [{"id": "a", "asset_id": GAS, "entity_id": "sensor.g", "kind": "gas"}]
    keep = {
        "id": "b",
        "asset_id": GRID,
        "entity_id": "sensor.e",
        "kind": "electricity_import",
    }
    flow = _options_flow(HomeAssistant(str(tmp_path)), {"links": [*links, keep]})
    result = await flow.async_step_remove_link({"links": ["a"]})
    assert result["data"]["links"] == [keep]
