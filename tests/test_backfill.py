"""Tests for uploading history from statistics."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.companion_energy.backfill import backfill_points
from custom_components.companion_energy.services import async_register_services

T = datetime(2026, 11, 20, tzinfo=UTC).timestamp()
CUSTOMER = "789e4567-e89b-12d3-a456-426614174000"
GAS = "456e4567-e89b-12d3-a456-426614174000"

# Hourly totals from 23:00 the day before; 1.2 m³ per hour.
HOURS = [{"start": T + (i - 1) * 3600, "sum": 1.2 * i} for i in range(4)]
# 5-minute totals from 01:50: the first amount is 01:55, so real 5-minute
# points start at the next whole hour, 02:00.
SHORT = [
    {"start": T + 6600 + i * 300, "sum": s}
    for i, s in enumerate((2.30, 2.35, 2.40, 2.50, 2.50, 2.70))
]


def _stamp(ts):
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_hours_are_spread_until_five_minute_statistics_take_over():
    points = backfill_points(HOURS, SHORT, 300, T, T + 7200 + 900)

    assert len(points) == 24 + 3
    assert points[0] == {"timestamp_utc": _stamp(T), "value": 0.1}
    assert {p["value"] for p in points[:24]} == {0.1}
    assert points[23]["timestamp_utc"] == _stamp(T + 7200 - 300)
    assert points[24:] == [
        {"timestamp_utc": _stamp(T + 7200), "value": pytest.approx(0.05)},
        {"timestamp_utc": _stamp(T + 7500), "value": pytest.approx(0.1)},
        {"timestamp_utc": _stamp(T + 7800), "value": 0},
    ]


def test_recent_range_uses_five_minute_statistics_inside_the_hour():
    # 02:05-02:20, with 5-minute rows from 02:00 as the action fetches them
    # (one period before the start), and no hourly row for 02:00 yet.
    short = [row for row in SHORT if row["start"] >= T + 7200]
    points = backfill_points(HOURS[:3], short, 300, T + 7500, T + 8400)

    assert points == [
        {"timestamp_utc": _stamp(T + 7500), "value": pytest.approx(0.1)},
        {"timestamp_utc": _stamp(T + 7800), "value": 0},
        {"timestamp_utc": _stamp(T + 8100), "value": pytest.approx(0.2)},
    ]


def test_quarter_hours_and_bounds():
    points = backfill_points(HOURS, [], 900, T + 600, T + 3600 + 1000)
    # Starts at the first whole quarter from 00:10, ends before 01:16's quarter.
    assert [p["timestamp_utc"] for p in points] == [
        _stamp(T + 900 * i) for i in range(1, 5)
    ]
    assert {p["value"] for p in points} == {0.3}


def test_hours_after_a_gap_are_left_out():
    hours = [row for row in HOURS if row["start"] != T + 3600]
    points = backfill_points(hours, [], 3600, T, T + 3 * 3600)
    assert [p["timestamp_utc"] for p in points] == [_stamp(T)]


# ---------------------------------------------------------------------------
# Action
# ---------------------------------------------------------------------------


def _hass(tmp_path, granularity="5T"):
    hass = HomeAssistant(str(tmp_path))
    coordinator = MagicMock()
    coordinator.data = {
        "assets": [
            {
                "uuid": GAS,
                "name": "Home",
                "integrations": [{"type": "api", "granularity": granularity}],
            }
        ]
    }
    client = AsyncMock()
    hass.data["companion_energy"] = {
        "e": {"asset_coordinators": {CUSTOMER: coordinator}, "api_client": client}
    }
    async_register_services(hass, SimpleNamespace(entry_id="e"))
    return hass, client


async def test_backfill_action_uploads_and_reports(tmp_path):
    hass, client = _hass(tmp_path)

    async def statistics(hass_, entity_id, kind, start, period):
        assert entity_id == "sensor.gas_meter"
        assert kind.unit == "m³"
        return HOURS if period == "hour" else SHORT

    with patch(
        "custom_components.companion_energy.services.async_statistics", statistics
    ):
        response = await hass.services.async_call(
            "companion_energy",
            "backfill_statistics",
            {
                "customer_id": CUSTOMER,
                "asset_id": GAS,
                "entity_id": "sensor.gas_meter",
                "kind": "gas",
                "start": datetime.fromtimestamp(T, UTC),
                "end": datetime.fromtimestamp(T + 8100, UTC),
            },
            blocking=True,
            return_response=True,
        )

    customer, asset, series_type, direction, points = (
        client.submit_interval_series.await_args.args
    )
    assert (customer, asset, series_type, direction) == (
        CUSTOMER,
        GAS,
        "gas_volume",
        "consumption",
    )
    assert len(points) == 27
    assert response == {
        "points": 27,
        "first": _stamp(T),
        "last": _stamp(T + 7800),
    }


async def test_backfill_needs_an_api_integration_granularity(tmp_path):
    hass, _ = _hass(tmp_path, granularity="1D")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "companion_energy",
            "backfill_statistics",
            {
                "customer_id": CUSTOMER,
                "asset_id": GAS,
                "entity_id": "sensor.gas_meter",
                "kind": "heat",
                "start": datetime.fromtimestamp(T, UTC),
            },
            blocking=True,
            return_response=True,
        )


async def test_backfill_refuses_electricity(tmp_path):
    hass, _ = _hass(tmp_path)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            "companion_energy",
            "backfill_statistics",
            {
                "customer_id": CUSTOMER,
                "asset_id": GAS,
                "entity_id": "sensor.p1",
                "kind": "electricity_import",
                "start": datetime.fromtimestamp(T, UTC),
            },
            blocking=True,
            return_response=True,
        )
