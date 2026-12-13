"""The DiapStash integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.storage import Store

from .api import DiapStashApiClient
from .const import DOMAIN, STORAGE_VERSION
from .coordinator import DiapStashConfigEntry, DiapStashCoordinator

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: DiapStashConfigEntry) -> bool:
    """Set up DiapStash from a config entry; the coordinator goes in runtime_data."""
    # Resolve the OAuth2 implementation registered via application_credentials.
    # This provides the token URL, client id, and handles token refresh automatically.
    implementation = await config_entry_oauth2_flow.async_get_config_entry_implementation(
        hass, entry
    )
    oauth_session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)
    client = DiapStashApiClient(
        oauth_session=oauth_session,
        client_id=implementation.client_id,
    )

    # Fail immediately if no refresh token is stored. This happens when offline_access
    # was not granted during authorization (the consent screen was skipped or denied).
    # Without a refresh token the integration will silently fail after the first 1-hour
    # access-token expiry instead of prompting the user to re-authorize now.
    token = entry.data.get("token", {})
    if not token.get("refresh_token"):
        raise ConfigEntryAuthFailed(
            "No refresh token stored. Re-authorize and accept the offline_access "
            "consent prompt to enable long-lived token refresh."
        )

    coordinator = DiapStashCoordinator(hass, entry, client)
    await coordinator.async_load_seen_accidents()
    # Perform the first data fetch synchronously so HA can report setup failure
    # immediately (e.g. auth error, network unreachable) rather than deferring it.
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Reload when the options (update interval) change so the coordinator picks up
    # the new interval immediately. The listener also fires whenever the OAuth session
    # stores a refreshed token in entry.data (every hour), so compare the options and
    # ignore every other update - reloading then would blank all entities and forget
    # which accidents were already announced.
    loaded_options = dict(entry.options)

    async def _async_entry_updated(hass: HomeAssistant, entry: DiapStashConfigEntry) -> None:
        if dict(entry.options) != loaded_options:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the stored accident IDs when the integration is removed."""
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.seen_accidents").async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: DiapStashConfigEntry) -> bool:
    """Unload a DiapStash config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
