"""Companion Energy integration for Home Assistant."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers.aiohttp_client import async_get_clientsession

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

from .analytics import CompanionAnalyticsClient
from .api_client import CompanionEnergyApiClient
from .const import (
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_CUSTOMERS,
    CONF_LINKS,
    DATA_API_CLIENT,
    DATA_ASSET_COORDINATORS,
    DATA_METER_LINKS,
    DOMAIN,
)
from .coordinator import CompanionEnergyAssetCoordinator
from .history import (
    CONF_IMPORT_SERIES,
    DATA_IMPORTER,
    CompanionDataImporter,
    async_register_import_action,
)
from .meter_link import MeterLinkManager

PLATFORMS = ["sensor"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Companion Energy from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    base_url: str = entry.data[CONF_BASE_URL]
    api_key: str = entry.data[CONF_API_KEY]
    customers: list[dict] = entry.data[CONF_CUSTOMERS]

    session = async_get_clientsession(hass)
    api_client = CompanionEnergyApiClient(base_url, api_key, session)

    # One coordinator per customer
    asset_coordinators: dict[str, CompanionEnergyAssetCoordinator] = {}
    for customer in customers:
        coordinator = CompanionEnergyAssetCoordinator(
            hass,
            api_client,
            customer_id=customer["id"],
            customer_name=customer["name"],
        )
        await coordinator.async_config_entry_first_refresh()
        asset_coordinators[customer["id"]] = coordinator

    meter_links = MeterLinkManager(
        hass,
        entry,
        api_client,
        {
            asset["uuid"]: asset
            for coordinator in asset_coordinators.values()
            for asset in coordinator.data.get("assets", [])
        },
    )
    await meter_links.async_start(entry.options.get(CONF_LINKS, []))
    entry.async_on_unload(meter_links.async_stop)
    # Linking or unlinking a meter changes the options: start over with them.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    importer = CompanionDataImporter(
        hass,
        entry,
        api_client,
        CompanionAnalyticsClient(api_key, session),
        {
            asset["uuid"]: {**asset, "customer_id": customer_id}
            for customer_id, coordinator in asset_coordinators.items()
            for asset in coordinator.data.get("assets", [])
        },
        entry.options.get(CONF_IMPORT_SERIES, []),
    )
    if importer.selected:
        importer.async_start()
        entry.async_on_unload(importer.async_stop)

    hass.data[DOMAIN][entry.entry_id] = {
        DATA_API_CLIENT: api_client,
        DATA_ASSET_COORDINATORS: asset_coordinators,
        DATA_METER_LINKS: meter_links,
        DATA_IMPORTER: importer,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register services after platforms are set up
    from . import services as svc

    svc.async_register_services(hass, entry)
    async_register_import_action(hass)

    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)

    return unload_ok
