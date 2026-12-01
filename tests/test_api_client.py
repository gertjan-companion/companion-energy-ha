"""Tests for the Companion Energy API client."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.companion_energy.api_client import (
    CompanionEnergyApiClient,
    CompanionEnergyApiError,
    CompanionEnergyAuthError,
)

BASE_URL = "https://api.companion.energy"
API_KEY = "sk-comp-testkey=="


def _make_response(
    status: int,
    json_data: dict | None = None,
    text: str = "",
    headers: dict | None = None,
):
    resp = AsyncMock()
    resp.status = status
    resp.headers = headers or {}
    resp.json = AsyncMock(return_value=json_data or {})
    resp.text = AsyncMock(return_value=text)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


@pytest.fixture
def mock_session():
    session = MagicMock(spec=aiohttp.ClientSession)
    session.request = MagicMock()
    return session


@pytest.fixture
def client(mock_session):
    client = CompanionEnergyApiClient(BASE_URL, API_KEY, mock_session)
    client.sleeps = []

    async def sleep(delay):
        client.sleeps.append(delay)

    client._sleep = sleep
    return client


async def test_get_customers_success(client, mock_session):
    mock_session.request.return_value = _make_response(
        200, {"customers": [{"id": "1", "name": "Acme"}]}
    )
    result = await client.get_customers()
    assert result == [{"id": "1", "name": "Acme"}]


async def test_get_customers_auth_error(client, mock_session):
    mock_session.request.return_value = _make_response(401)
    with pytest.raises(CompanionEnergyAuthError):
        await client.get_customers()


async def test_get_customers_server_error(client, mock_session):
    mock_session.request.return_value = _make_response(
        500, text="Internal Server Error"
    )
    with pytest.raises(CompanionEnergyApiError):
        await client.get_customers()


async def test_get_assets(client, mock_session):
    mock_session.request.return_value = _make_response(
        200,
        {
            "assets": [
                {
                    "uuid": "abc",
                    "name": "Battery",
                    "asset_type": "battery",
                    "config": {},
                    "steering_enabled": True,
                    "nomination_enabled": False,
                }
            ]
        },
    )
    result = await client.get_assets("cust-1")
    assert len(result) == 1
    assert result[0]["uuid"] == "abc"


async def test_get_asset_setpoint_requests_the_schedule(client, mock_session):
    # Without `limit` the API omits scheduled_setpoints entirely.
    mock_session.request.return_value = _make_response(
        200,
        {"power_kw": -5.0, "steering_state": "discharge", "scheduled_setpoints": []},
    )
    await client.get_asset_setpoint("cust-1", "asset-1")
    assert mock_session.request.call_args.kwargs["params"] == {"limit": 24}


async def test_get_asset_setpoint_404_returns_none(client, mock_session):
    mock_session.request.return_value = _make_response(404, text="Not Found")
    result = await client.get_asset_setpoint("cust-1", "asset-1")
    assert result is None


async def test_submit_telemetry(client, mock_session):
    mock_session.request.return_value = _make_response(
        200,
        {
            "asset_id": "asset-1",
            "timestamp_utc": "2026-03-09T14:00:00",
            "results": {"soc": {"success": True, "error": None}},
        },
    )
    result = await client.submit_telemetry("cust-1", "asset-1", {"soc": 0.8})
    assert result["results"]["soc"]["success"] is True


async def test_base_url_trailing_slash_stripped():
    session = MagicMock(spec=aiohttp.ClientSession)
    resp = _make_response(200, {"customers": []})
    session.request.return_value = resp
    client = CompanionEnergyApiClient(BASE_URL + "/", API_KEY, session)
    await client.get_customers()
    call_args = session.request.call_args
    url = call_args[0][1] if call_args[0] else call_args[1]["url"]
    assert not url.startswith(BASE_URL + "//")


# ---------------------------------------------------------------------------
# Retries
# ---------------------------------------------------------------------------


async def test_503_is_retried_after_retry_after(client, mock_session):
    mock_session.request.side_effect = [
        _make_response(503, headers={"Retry-After": "7"}),
        _make_response(200, {"customers": []}),
    ]
    assert await client.get_customers() == []
    assert client.sleeps == [7.0]


async def test_429_without_retry_after_backs_off(client, mock_session):
    mock_session.request.side_effect = [
        _make_response(429),
        _make_response(429),
        _make_response(200, {"results": {}}),
    ]
    await client.submit_telemetry("c", "a", {"power_kw": 1.0})
    assert client.sleeps == [2.0, 4.0]


async def test_retry_after_is_capped(client, mock_session):
    mock_session.request.side_effect = [
        _make_response(503, headers={"Retry-After": "3600"}),
        _make_response(200, {"customers": []}),
    ]
    await client.get_customers()
    assert client.sleeps == [60.0]


async def test_gives_up_after_three_attempts(client, mock_session):
    mock_session.request.side_effect = [_make_response(503) for _ in range(3)]
    with pytest.raises(CompanionEnergyApiError) as exc:
        await client.get_customers()
    assert exc.value.status == 503
    assert mock_session.request.call_count == 3


async def test_other_errors_are_not_retried(client, mock_session):
    mock_session.request.return_value = _make_response(400)
    with pytest.raises(CompanionEnergyApiError):
        await client.submit_gas_intervals(
            "c", "a", [{"timestamp_utc": "t", "value": 1}]
        )
    assert mock_session.request.call_count == 1


async def test_timeouts_are_retried_for_reads(client, mock_session):
    mock_session.request.side_effect = [
        TimeoutError(),
        _make_response(200, {"customers": []}),
    ]
    assert await client.get_customers() == []


async def test_timeouts_are_retried_for_interval_uploads(client, mock_session):
    mock_session.request.side_effect = [
        aiohttp.ClientConnectionError(),
        _make_response(202, {"series": [{"points_stored": 1}]}),
    ]
    await client.submit_gas_intervals("c", "a", [{"timestamp_utc": "t", "value": 1}])
    assert mock_session.request.call_count == 2


async def test_timeouts_are_not_retried_for_telemetry(client, mock_session):
    # The reading may have arrived; a second copy would be refused as not newer.
    mock_session.request.side_effect = [TimeoutError()]
    with pytest.raises(CompanionEnergyApiError):
        await client.submit_telemetry("c", "a", {"consumption_kwh": 1.0})
    assert mock_session.request.call_count == 1


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


async def test_interval_points_are_sent_in_chunks_of_1000(client, mock_session):
    mock_session.request.side_effect = [
        _make_response(202, {"series": [{"points_stored": n}]})
        for n in (1000, 1000, 500)
    ]
    points = [{"timestamp_utc": f"t{i}", "value": i} for i in range(2500)]

    result = await client.submit_heat_intervals("c", "a", points)

    sent = [
        call.kwargs["json"]["series"][0]["points"]
        for call in mock_session.request.call_args_list
    ]
    assert [len(chunk) for chunk in sent] == [1000, 1000, 500]
    assert [p for chunk in sent for p in chunk] == points
    assert result["points_stored"] == 2500


async def test_get_interval_data_asks_for_each_type(client, mock_session):
    from datetime import UTC, datetime

    mock_session.request.return_value = _make_response(200, {"series": []})
    await client.get_interval_data(
        "c",
        "a",
        start=datetime(2026, 12, 1, tzinfo=UTC),
        end=datetime(2026, 12, 2, tzinfo=UTC),
        types=["energy", "gas_volume"],
    )
    call = mock_session.request.call_args
    assert call.args == ("GET", f"{BASE_URL}/customer/c/assets/a/interval-data")
    assert call.kwargs["params"] == [
        ("start", "2026-12-01T00:00:00Z"),
        ("end", "2026-12-02T00:00:00Z"),
        ("type", "energy"),
        ("type", "gas_volume"),
    ]
