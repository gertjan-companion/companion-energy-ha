"""Tests for the Companion Energy config flow."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.companion_energy.api_client import CompanionEnergyAuthError
from custom_components.companion_energy.config_flow import (
    _API_KEY_RE,
    CompanionEnergyConfigFlow,
)


@pytest.mark.parametrize(
    "api_key",
    [
        "sk-comp-legacydbkey==",  # legacy DB-backed key
        "sk_live_9YZq3TnB4xK7",  # WorkOS key — what new customer keys look like
        "sk_local_1c0e4b2a-3f5d-4a6b-8c9d-0e1f2a3b4c5d",  # fake IdP, local dev
    ],
)
def test_accepts_both_key_systems(api_key):
    assert _API_KEY_RE.match(api_key)


@pytest.mark.parametrize(
    "api_key",
    [
        "",
        "sk-comp-",
        "sk_",
        "sk_live_",
        "hunter2",
        "Bearer sk_live_abc12345",
        "sk_live abc12345",
    ],
)
def test_rejects_malformed_keys(api_key):
    assert _API_KEY_RE.match(api_key) is None


def _reauth_flow():
    entry = MagicMock(
        data={"base_url": "https://api.example", "api_key": "sk_live_old12345"}
    )
    flow = CompanionEnergyConfigFlow()
    flow.hass = MagicMock()
    flow.hass.config_entries.async_get_entry.return_value = entry
    flow.context = {"source": "reauth", "entry_id": "e"}
    flow.async_update_reload_and_abort = MagicMock(
        return_value={"type": "abort", "reason": "reauth_successful"}
    )
    return flow, entry


async def test_reauth_stores_the_new_key():
    flow, entry = _reauth_flow()
    form = await flow.async_step_reauth({})
    assert form["step_id"] == "reauth_confirm"

    with patch(
        "custom_components.companion_energy.config_flow.CompanionEnergyApiClient"
    ) as client:
        client.return_value.get_customers = AsyncMock(return_value=[])
        result = await flow.async_step_reauth_confirm({"api_key": "sk_live_new12345"})

    assert result["reason"] == "reauth_successful"
    client.assert_called_once()
    assert client.call_args.args[:2] == ("https://api.example", "sk_live_new12345")
    flow.async_update_reload_and_abort.assert_called_once_with(
        entry, data={"base_url": "https://api.example", "api_key": "sk_live_new12345"}
    )


async def test_reauth_refused_key_shows_an_error():
    flow, _ = _reauth_flow()
    with patch(
        "custom_components.companion_energy.config_flow.CompanionEnergyApiClient"
    ) as client:
        client.return_value.get_customers = AsyncMock(
            side_effect=CompanionEnergyAuthError("401", status=401)
        )
        result = await flow.async_step_reauth_confirm({"api_key": "sk_live_bad12345"})
    assert result["errors"] == {"api_key": "invalid_auth"}
    flow.async_update_reload_and_abort.assert_not_called()
