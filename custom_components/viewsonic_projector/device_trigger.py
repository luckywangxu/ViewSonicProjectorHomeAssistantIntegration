"""Provides device triggers for ViewSonic Projector.

The projector is controlled through a media player entity, so the triggers
are state-based: "turned_on" fires when the entity becomes on (including the
warm-up phase) and "turned_off" fires when it becomes off (after cool-down).
"""

import probatio

from homeassistant.components.device_automation import (
    DEVICE_TRIGGER_BASE_SCHEMA,
    toggle_entity,
)
from homeassistant.components.device_automation.const import (
    CONF_TURNED_OFF,
    CONF_TURNED_ON,
)
from homeassistant.const import (
    CONF_DEVICE_ID,
    CONF_DOMAIN,
    CONF_ENTITY_ID,
    CONF_FOR,
    CONF_PLATFORM,
    CONF_TYPE,
    Platform,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN

TRIGGER_TYPES = {CONF_TURNED_ON, CONF_TURNED_OFF}

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {
        probatio.Required(CONF_ENTITY_ID): cv.entity_id_or_uuid,
        probatio.Required(CONF_TYPE): probatio.In(TRIGGER_TYPES),
        probatio.Optional(CONF_FOR): cv.positive_time_period_dict,
    }
)


async def async_get_triggers(
    hass: HomeAssistant, device_id: str
) -> list[dict[str, str]]:
    """Return the device triggers for a projector device."""
    entity_registry = er.async_get(hass)
    triggers: list[dict[str, str]] = []

    for entry in er.async_entries_for_device(entity_registry, device_id):
        if entry.domain != Platform.MEDIA_PLAYER or entry.platform != DOMAIN:
            continue
        triggers.extend(
            {
                CONF_PLATFORM: "device",
                CONF_DOMAIN: DOMAIN,
                CONF_DEVICE_ID: device_id,
                CONF_ENTITY_ID: entry.id,
                CONF_TYPE: trigger_type,
            }
            for trigger_type in (CONF_TURNED_ON, CONF_TURNED_OFF)
        )

    return triggers


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    """Attach the trigger to the media player's state changes."""
    return await toggle_entity.async_attach_trigger(
        hass, config, action, trigger_info
    )


async def async_get_trigger_capabilities(
    hass: HomeAssistant, config: ConfigType
) -> dict[str, probatio.Schema]:
    """Return the optional "for" duration capability."""
    return await toggle_entity.async_get_trigger_capabilities(hass, config)
