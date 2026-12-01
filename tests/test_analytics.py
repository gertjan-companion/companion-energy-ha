"""Tests for the analytics API client."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from custom_components.companion_energy.analytics import (
    CompanionAnalyticsClient,
    CompanionAnalyticsError,
)


def _client(*responses):
    client = CompanionAnalyticsClient("sk_live_test1234", session=None)
    client._request = AsyncMock(side_effect=list(responses))
    return client


async def test_graphql_errors_raise():
    client = _client({"errors": [{"message": "FORBIDDEN: missing sensordata:read"}]})
    with pytest.raises(CompanionAnalyticsError, match="sensordata:read"):
        await client.asset_sensors("c", "a")


async def test_unknown_asset_is_none():
    client = _client({"data": {"asset": None}})
    assert await client.asset_sensors("c", "a") is None


async def test_queries_go_to_graphql_and_are_safe_to_retry():
    client = _client({"data": {"asset": {"sensors": []}}})
    await client.asset_sensors("c", "a")
    method, path = client._request.await_args.args
    kwargs = client._request.await_args.kwargs
    assert (method, path) == ("POST", "/graphql")
    assert kwargs["idempotent"] is True
    assert kwargs["json"]["variables"] == {"customer_id": "c", "asset_id": "a"}


async def test_sensor_hours_reads_in_windows_and_keys_by_hour():
    client = _client(
        {"data": {"sensorSeries": [{"time": "2026-01-01T00:00:00Z", "sum": 1.5}]}},
        {
            "data": {
                "sensorSeries": [
                    {"time": "2026-04-01T00:00:00Z", "sum": 2.0},
                    {"time": "2026-04-01T01:00:00Z", "sum": None},
                ]
            }
        },
    )
    hours = await client.sensor_hours(
        "c",
        "s",
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2026, 4, 15, tzinfo=UTC),
    )
    windows = [
        (
            call.kwargs["json"]["variables"]["from"],
            call.kwargs["json"]["variables"]["to"],
        )
        for call in client._request.await_args_list
    ]
    assert windows == [
        ("2026-01-01T00:00:00Z", "2026-04-01T00:00:00Z"),
        ("2026-04-01T00:00:00Z", "2026-04-15T00:00:00Z"),
    ]
    assert hours == {
        datetime(2026, 1, 1, tzinfo=UTC).timestamp(): 1.5,
        datetime(2026, 4, 1, tzinfo=UTC).timestamp(): 2.0,
    }
