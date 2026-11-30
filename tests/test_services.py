"""Tests for Companion Energy actions."""

from types import SimpleNamespace

import aiohttp
import pytest
import voluptuous as vol
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant

from custom_components.companion_energy.api_client import CompanionEnergyApiClient
from custom_components.companion_energy.services import async_register_services

CUSTOMER = "789e4567-e89b-12d3-a456-426614174000"
BOILER = "456e4567-e89b-12d3-a456-426614174000"


async def test_submit_heat_intervals_posts_thermal_output(tmp_path):
    received = []

    async def receive(request):
        received.append((request.headers["Authorization"], await request.json()))
        return web.json_response({}, status=202)

    app = web.Application()
    app.router.add_post(
        f"/v2/customer/{CUSTOMER}/assets/{BOILER}/interval-data", receive
    )
    hass = HomeAssistant(str(tmp_path))
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        hass.data["companion_energy"] = {
            "first_entry": {"asset_coordinators": {}},
            "boiler_entry": {
                "asset_coordinators": {CUSTOMER: object()},
                "api_client": CompanionEnergyApiClient(
                    str(server.make_url("/v2")), "boiler-key", session
                ),
            },
        }
        async_register_services(hass, SimpleNamespace(entry_id="first_entry"))
        points = [
            {"timestamp_utc": "2026-11-30T10:00:00Z", "value": 1.7},
            {"timestamp_utc": "2026-11-30T10:15:00Z", "value": 0},
        ]
        await hass.services.async_call(
            "companion_energy",
            "submit_heat_intervals",
            {"customer_id": CUSTOMER, "asset_id": BOILER, "points": points},
            blocking=True,
        )

    assert received == [
        (
            "Bearer boiler-key",
            {
                "series": [
                    {"type": "heat_energy", "direction": "injection", "points": points}
                ]
            },
        )
    ]


async def test_submit_telemetry_sends_temperatures_for_the_selected_customer(tmp_path):
    received = []
    tank = "29679551-8e6c-4adf-8d7b-5b6b2475eb5b"

    async def receive(request):
        received.append((request.headers["Authorization"], await request.json()))
        return web.json_response({})

    app = web.Application()
    app.router.add_post(f"/v2/customer/{CUSTOMER}/assets/{tank}/telemetry", receive)
    hass = HomeAssistant(str(tmp_path))
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        hass.data["companion_energy"] = {
            "first_entry": {"asset_coordinators": {}},
            "tank_entry": {
                "asset_coordinators": {CUSTOMER: object()},
                "api_client": CompanionEnergyApiClient(
                    str(server.make_url("/v2")), "tank-key", session
                ),
            },
        }
        async_register_services(hass, SimpleNamespace(entry_id="first_entry"))
        await hass.services.async_call(
            "companion_energy",
            "submit_telemetry",
            {
                "customer_id": CUSTOMER,
                "asset_id": tank,
                "inlet_temperature_celsius": 0,
                "outlet_temperature_celsius": "47.25",
            },
            blocking=True,
        )

    assert received == [
        (
            "Bearer tank-key",
            {"inlet_temperature_celsius": 0.0, "outlet_temperature_celsius": 47.25},
        )
    ]


@pytest.mark.parametrize("value", ["nan", "inf", -274])
async def test_submit_telemetry_rejects_invalid_temperature(tmp_path, value):
    hass = HomeAssistant(str(tmp_path))
    async_register_services(hass, SimpleNamespace(entry_id="tank_entry"))
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            "companion_energy",
            "submit_telemetry",
            {
                "customer_id": CUSTOMER,
                "asset_id": BOILER,
                "outlet_temperature_celsius": value,
            },
            blocking=True,
        )


@pytest.mark.parametrize(
    "points", [[], [{"timestamp_utc": "2026-11-30T10:00:00Z", "value": -1}]]
)
async def test_submit_heat_intervals_rejects_invalid_values(tmp_path, points):
    hass = HomeAssistant(str(tmp_path))
    async_register_services(hass, SimpleNamespace(entry_id="boiler_entry"))
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            "companion_energy",
            "submit_heat_intervals",
            {"customer_id": CUSTOMER, "asset_id": BOILER, "points": points},
            blocking=True,
        )
