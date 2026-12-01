"""Tests for importing Companion data into statistics."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant

from custom_components.companion_energy.api_client import CompanionEnergyAuthError
from custom_components.companion_energy.config_flow import CompanionEnergyOptionsFlow
from custom_components.companion_energy.history import (
    DATA_IMPORTER,
    CompanionDataImporter,
    async_register_import_action,
    cumulative,
    hourly_amounts,
    series_key,
    statistic_id,
)

ENERGY_KEY = series_key("68A8F1E8-f37a-46eb-a910-0dde4392866b", "energy", "consumption")

ASSET = {
    "uuid": "68A8F1E8-f37a-46eb-a910-0dde4392866b",
    "name": "Home",
    "customer_id": "cust-1",
}
ENERGY = {
    "type": "energy",
    "direction": "consumption",
    "unit": "kWh",
    "granularity": "15T",
    "points": [
        {"timestamp_utc": "2026-12-01T10:00:00Z", "value": 0.25},
        {"timestamp_utc": "2026-12-01T10:15:00Z", "value": 0.25},
        {"timestamp_utc": "2026-12-01T10:30:00Z", "value": 0.5},
        {"timestamp_utc": "2026-12-01T10:45:00Z", "value": 0},
        {"timestamp_utc": "2026-12-01T11:00:00Z", "value": 1.5},
    ],
}


def test_statistic_id_is_a_valid_external_id():
    assert statistic_id(ASSET["uuid"], "gas_volume", "consumption") == (
        "companion_energy:68a8f1e8f37a46eba9100dde4392866b_gas_volume_consumption"
    )
    assert statistic_id("a-b", "energy", None) == "companion_energy:ab_energy_total"


def test_hourly_amounts_sum_the_points_of_each_hour():
    assert hourly_amounts(ENERGY) == {
        datetime(2026, 12, 1, 10, tzinfo=UTC).timestamp(): 1.0,
        datetime(2026, 12, 1, 11, tzinfo=UTC).timestamp(): 1.5,
    }


def test_daily_amount_lands_on_the_hour_the_day_starts():
    series = {
        "granularity": "1D",
        "points": [{"timestamp_utc": "2026-11-30T23:00:00Z", "value": 12.0}],
    }
    assert hourly_amounts(series) == {
        datetime(2026, 11, 30, 23, tzinfo=UTC).timestamp(): 12.0
    }


def test_series_on_no_fixed_grid_are_left_out():
    assert hourly_amounts({"granularity": None, "period": "quarter"}) is None


def test_cumulative_continues_from_the_previous_total():
    hours = hourly_amounts(ENERGY)
    assert [row["sum"] for row in cumulative(hours, 100.0)] == [101.0, 102.5]


def _importer(hass, client, selected=(ENERGY_KEY,)):
    entry = MagicMock(entry_id="e")
    importer = CompanionDataImporter(
        hass, entry, client, {ASSET["uuid"]: ASSET}, list(selected)
    )
    return importer, entry


async def test_import_writes_one_statistic_per_series(tmp_path):
    client = AsyncMock()
    client.get_interval_data.return_value = {
        "series": [
            ENERGY,
            {**ENERGY, "direction": "injection"},  # not chosen
            {"type": "network_traffic", "granularity": "15T", "points": []},
            {"type": "gas_volume", "direction": "consumption", "granularity": None},
        ]
    }
    importer, _ = _importer(HomeAssistant(str(tmp_path)), client)
    added = []
    with (
        patch.object(importer, "_async_sum_before", AsyncMock(return_value=100.0)),
        patch.object(
            importer, "_add_statistics", lambda m, rows: added.append((m, rows))
        ),
    ):
        hours = await importer.async_import_asset(
            ASSET, datetime(2026, 12, 1, 10, 20, tzinfo=UTC)
        )

    assert hours == 2
    kwargs = client.get_interval_data.await_args.kwargs
    assert kwargs["start"] == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert kwargs["types"] == ["energy", "gas_volume", "gas_energy", "heat_energy"]
    [(metadata, rows)] = added
    assert metadata["statistic_id"] == statistic_id(
        ASSET["uuid"], "energy", "consumption"
    )
    assert metadata["name"] == "Home energy consumption"
    assert metadata["unit_of_measurement"] == "kWh"
    assert metadata["source"] == "companion_energy"
    assert metadata["has_sum"] is True
    assert [row["sum"] for row in rows] == [101.0, 102.5]


async def test_scheduled_import_skips_assets_with_nothing_chosen(tmp_path):
    client = AsyncMock()
    importer, _ = _importer(HomeAssistant(str(tmp_path)), client, selected=())
    await importer._async_scheduled()
    client.get_interval_data.assert_not_awaited()


async def test_scheduled_import_asks_for_a_new_key_when_refused(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    client = AsyncMock()
    client.get_interval_data.side_effect = CompanionEnergyAuthError("401", status=401)
    importer, entry = _importer(hass, client)
    await importer._async_scheduled()
    entry.async_start_reauth.assert_called_once_with(hass)


async def test_import_action_imports_and_reports(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    importer = MagicMock()
    importer.selected_assets.return_value = [ASSET]
    importer.async_import_asset = AsyncMock(return_value=24)
    hass.data["companion_energy"] = {"e": {DATA_IMPORTER: importer}}
    async_register_import_action(hass)

    response = await hass.services.async_call(
        "companion_energy",
        "import_companion_data",
        {"start": datetime(2026, 1, 1, tzinfo=UTC)},
        blocking=True,
        return_response=True,
    )

    assert response == {"assets": 1, "hours": 24}
    importer.async_import_asset.assert_awaited_once_with(
        ASSET, datetime(2026, 1, 1, tzinfo=UTC)
    )


async def test_options_offer_each_assets_series(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    importer = MagicMock(assets={ASSET["uuid"]: ASSET})
    importer.async_available_series = AsyncMock(
        return_value=[
            {**ENERGY, "points": []},
            {**ENERGY, "direction": "injection", "points": []},
        ]
    )
    hass.data["companion_energy"] = {"e": {DATA_IMPORTER: importer}}
    entry = MagicMock(
        entry_id="e", options={"links": [], "import_series": [ENERGY_KEY, "gone|x|"]}
    )
    flow = CompanionEnergyOptionsFlow(entry)
    flow.hass = hass

    form = await flow.async_step_data_import()
    [field] = form["data_schema"].schema
    options = form["data_schema"].schema[field].config["options"]
    assert [o["label"] for o in options] == [
        "Home: energy consumption (kWh, 15T)",
        "Home: energy injection (kWh, 15T)",
    ]
    # A series the asset no longer carries drops out of the default.
    assert field.default() == [ENERGY_KEY]

    result = await flow.async_step_data_import(
        {"import_series": [o["value"] for o in options]}
    )
    assert result["data"]["import_series"] == [o["value"] for o in options]
    assert result["data"]["links"] == []


async def test_options_need_the_series_to_be_readable(tmp_path):
    from custom_components.companion_energy.api_client import CompanionEnergyApiError

    hass = HomeAssistant(str(tmp_path))
    importer = MagicMock(assets={ASSET["uuid"]: ASSET})
    importer.async_available_series = AsyncMock(
        side_effect=CompanionEnergyApiError("x")
    )
    hass.data["companion_energy"] = {"e": {DATA_IMPORTER: importer}}
    flow = CompanionEnergyOptionsFlow(MagicMock(entry_id="e", options={}))
    flow.hass = hass
    result = await flow.async_step_data_import()
    assert result == {**result, "type": "abort", "reason": "cannot_connect"}


async def test_available_series_are_the_importable_ones(tmp_path):
    client = AsyncMock()
    client.get_interval_data.return_value = {
        "series": [
            ENERGY,
            {"type": "active_meters", "granularity": "15T"},
            {"type": "gas_volume", "direction": "consumption", "granularity": None},
        ]
    }
    importer, _ = _importer(HomeAssistant(str(tmp_path)), client)
    assert await importer.async_available_series(ASSET) == [ENERGY]
