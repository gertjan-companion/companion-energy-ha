"""Config flow for Companion Energy."""

from __future__ import annotations

import ipaddress
import re
import uuid
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api_client import (
    CompanionEnergyApiClient,
    CompanionEnergyApiError,
    CompanionEnergyAuthError,
)
from .const import (
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_CUSTOMERS,
    CONF_LINKS,
    DATA_ASSET_COORDINATORS,
    DOMAIN,
)
from .history import CONF_IMPORT_SERIES, DATA_IMPORTER, SERIES_LABELS, series_key
from .meter_link import LINK_KINDS, SUPPORTED_GRANULARITIES, api_granularity

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

# Two key systems are live: the legacy DB keys (`sk-comp-...`) and the
# WorkOS-issued ones every new customer key now gets (`sk_live_...`). The API
# validates against both, so this is deliberately only a shape check — enough to
# catch a pasted password or a truncated key, without encoding either system's
# prefix. The API is the authority on whether a key is valid.
_API_KEY_RE = re.compile(r"^sk[-_][A-Za-z0-9+/=_\-]{8,}$")


def _is_local_host(host: str) -> bool:
    """Return True for hostnames safe to use over plain HTTP (loopback only)."""
    if not host:
        return False
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_base_url(base_url: str) -> str | None:
    """Return an error key if *base_url* is unsafe, otherwise None."""
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "invalid_url"
    if parsed.scheme == "http" and not _is_local_host(parsed.hostname):
        return "insecure_url"
    return None


class CompanionEnergyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the UI-driven setup flow."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return CompanionEnergyOptionsFlow(config_entry)

    def __init__(self) -> None:
        self._base_url: str = ""
        self._api_key: str = ""
        self._all_customers: list[dict] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: Ask for base URL and API key."""
        errors: dict[str, str] = {}

        if user_input is not None:
            base_url = user_input[CONF_BASE_URL].rstrip("/")
            api_key = user_input[CONF_API_KEY].strip()

            # Prevent duplicate entries for the same API key
            self._async_abort_entries_match({CONF_API_KEY: api_key})

            url_error = _validate_base_url(base_url)
            if url_error:
                errors[CONF_BASE_URL] = url_error
            elif not _API_KEY_RE.match(api_key):
                errors[CONF_API_KEY] = "invalid_auth"
            else:
                async with aiohttp.ClientSession() as session:
                    client = CompanionEnergyApiClient(base_url, api_key, session)
                    try:
                        customers = await client.get_customers()
                    except CompanionEnergyAuthError:
                        errors[CONF_API_KEY] = "invalid_auth"
                    except CompanionEnergyApiError:
                        errors[CONF_BASE_URL] = "cannot_connect"
                    else:
                        self._base_url = base_url
                        self._api_key = api_key
                        self._all_customers = customers
                        return await self.async_step_select_customers()

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_BASE_URL, default="https://api.companion.energy/v2"
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Required(CONF_API_KEY): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_select_customers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: Let the user choose which customers to monitor.

        Auto-skipped when only one customer is available.
        """
        if not self._all_customers:
            return self.async_abort(reason="no_customers")

        # Auto-select when there is exactly one customer
        if len(self._all_customers) == 1:
            selected_ids = [self._all_customers[0]["id"]]
            return self._create_entry(selected_ids)

        errors: dict[str, str] = {}

        if user_input is not None:
            selected_ids: list[str] = user_input.get("customers", [])
            if not selected_ids:
                errors["customers"] = "no_customers_selected"
            else:
                return self._create_entry(selected_ids)

        options = [
            SelectOptionDict(value=c["id"], label=c["name"])
            for c in self._all_customers
        ]
        schema = vol.Schema(
            {
                vol.Required("customers"): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="select_customers", data_schema=schema, errors=errors
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """The API refused the key: ask for a new one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        errors: dict[str, str] = {}

        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            if not _API_KEY_RE.match(api_key):
                errors[CONF_API_KEY] = "invalid_auth"
            else:
                async with aiohttp.ClientSession() as session:
                    client = CompanionEnergyApiClient(
                        entry.data[CONF_BASE_URL], api_key, session
                    )
                    try:
                        await client.get_customers()
                    except CompanionEnergyAuthError:
                        errors[CONF_API_KEY] = "invalid_auth"
                    except CompanionEnergyApiError:
                        errors["base"] = "cannot_connect"
                    else:
                        return self.async_update_reload_and_abort(
                            entry, data={**entry.data, CONF_API_KEY: api_key}
                        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
        )

    def _create_entry(self, selected_ids: list[str]) -> ConfigFlowResult:
        selected_customers = [c for c in self._all_customers if c["id"] in selected_ids]
        return self.async_create_entry(
            title="Companion Energy",
            data={
                CONF_BASE_URL: self._base_url,
                CONF_API_KEY: self._api_key,
                CONF_CUSTOMERS: selected_customers,
            },
        )


class CompanionEnergyOptionsFlow(OptionsFlow):
    """Link meter sensors to assets, or unlink them."""

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry

    @property
    def _links(self) -> list[dict]:
        return list(self._entry.options.get(CONF_LINKS, []))

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        menu = ["add_link"]
        if self._links:
            menu.append("remove_link")
        menu.append("data_import")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_data_import(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose, per asset, which Companion series to import into statistics."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **self._entry.options,
                    CONF_IMPORT_SERIES: user_input.get(CONF_IMPORT_SERIES, []),
                }
            )

        importer = (
            self.hass.data.get(DOMAIN, {})
            .get(self._entry.entry_id, {})
            .get(DATA_IMPORTER)
        )
        if importer is None:
            return self.async_abort(reason="not_loaded")
        options: list[SelectOptionDict] = []
        try:
            for asset in importer.assets.values():
                for series in await importer.async_available_series(asset):
                    direction = series.get("direction")
                    label = " ".join(
                        part
                        for part in (SERIES_LABELS[series["type"]], direction)
                        if part
                    )
                    options.append(
                        SelectOptionDict(
                            value=series_key(asset["uuid"], series["type"], direction),
                            label=f"{asset['name']}: {label} "
                            f"({series.get('unit')}, {series.get('granularity')})",
                        )
                    )
        except CompanionEnergyApiError:
            return self.async_abort(reason="cannot_connect")
        if not options:
            return self.async_abort(reason="no_series")

        available = {option["value"] for option in options}
        current = [
            key
            for key in self._entry.options.get(CONF_IMPORT_SERIES, [])
            if key in available
        ]
        return self.async_show_form(
            step_id="data_import",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_IMPORT_SERIES, default=current): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    def _assets(self) -> dict[str, dict]:
        """Assets of the entry's customers, keyed by asset uuid."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id, {})
        assets: dict[str, dict] = {}
        for customer_id, coordinator in entry_data.get(
            DATA_ASSET_COORDINATORS, {}
        ).items():
            for asset in (coordinator.data or {}).get("assets", []):
                assets[asset["uuid"]] = {**asset, "customer_id": customer_id}
        return assets

    async def async_step_add_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assets = self._assets()
        errors: dict[str, str] = {}

        if user_input is not None:
            asset = assets.get(user_input["asset_id"])
            kind = LINK_KINDS[user_input["kind"]]
            state = self.hass.states.get(user_input["entity_id"])
            if asset is None:
                errors["asset_id"] = "unknown_asset"
            elif state is None:
                errors["entity_id"] = "entity_not_found"
            elif state.attributes.get("state_class") not in (
                "total",
                "total_increasing",
            ):
                errors["entity_id"] = "not_a_total"
            elif (
                state.attributes.get("unit_of_measurement")
                not in kind.converter.VALID_UNITS
            ):
                errors["entity_id"] = f"unit_not_{kind.unit_class}"
            elif (
                kind.is_interval
                and api_granularity(asset) not in SUPPORTED_GRANULARITIES
            ):
                errors["asset_id"] = "granularity_unsupported"
            else:
                link = {
                    "id": uuid.uuid4().hex,
                    "customer_id": asset["customer_id"],
                    "asset_id": asset["uuid"],
                    "entity_id": user_input["entity_id"],
                    "kind": user_input["kind"],
                }
                return self.async_create_entry(
                    data={**self._entry.options, CONF_LINKS: [*self._links, link]}
                )

        schema = vol.Schema(
            {
                vol.Required("asset_id"): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=uuid_,
                                label=f"{a['name']} ({a.get('asset_type', '?')})",
                            )
                            for uuid_, a in assets.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required("kind"): SelectSelector(
                    SelectSelectorConfig(
                        options=list(LINK_KINDS),
                        translation_key="link_kind",
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Required("entity_id"): EntitySelector(
                    EntitySelectorConfig(domain="sensor")
                ),
            }
        )
        return self.async_show_form(
            step_id="add_link",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    async def async_step_remove_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        links = self._links
        if user_input is not None:
            remove = set(user_input.get("links", []))
            return self.async_create_entry(
                data={
                    **self._entry.options,
                    CONF_LINKS: [link for link in links if link["id"] not in remove],
                }
            )

        assets = self._assets()
        options = [
            SelectOptionDict(
                value=link["id"],
                label=f"{link['entity_id']} → "
                f"{assets.get(link['asset_id'], {}).get('name', link['asset_id'])}"
                f" ({link['kind']})",
            )
            for link in links
        ]
        return self.async_show_form(
            step_id="remove_link",
            data_schema=vol.Schema(
                {
                    vol.Required("links"): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )
