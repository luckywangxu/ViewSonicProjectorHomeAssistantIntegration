"""The ViewSonic Projector integration."""

import logging

from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .coordinator import ProjectorConfigEntry, ProjectorUpdateCoordinator
from .viewsonic_projector_tcp import ProjectorError, ViewSonicProjectorTCP

_PLATFORMS: list[Platform] = [Platform.MEDIA_PLAYER]
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ProjectorConfigEntry) -> bool:
    """Set up viewsonic_projector from a config entry."""

    host = entry.data[CONF_HOST]
    port = entry.data[CONF_PORT]
    projector = ViewSonicProjectorTCP(host=host, port=port)

    try:
        await projector.async_init()
    except (ProjectorError, TimeoutError, OSError) as err:
        _LOGGER.warning("Cannot connect to %s:%s: %s", host, port, err)
        raise ConfigEntryNotReady(
            f"Cannot connect to projector at {host}:{port}: {err}"
        ) from err

    coordinator = ProjectorUpdateCoordinator(hass, projector)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        # Do not leave the socket open when setup fails: Home Assistant
        # retries ConfigEntryNotReady and every retry would otherwise open an
        # additional session against the TCP-RS232 bridge.
        await projector.async_close()
        raise

    entry.runtime_data = coordinator

    try:
        await hass.config_entries.async_forward_entry_setups(entry, _PLATFORMS)
    except Exception:
        await coordinator.async_shutdown()
        await projector.async_close()
        raise

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ProjectorConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, _PLATFORMS)
    if unload_ok:
        coordinator: ProjectorUpdateCoordinator = entry.runtime_data
        await coordinator.async_shutdown()
        await coordinator.projector.async_close()
    return unload_ok
