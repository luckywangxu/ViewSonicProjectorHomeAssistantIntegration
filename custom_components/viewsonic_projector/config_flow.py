"""Config flow for the viewsonic_projector integration."""

import asyncio
from contextlib import suppress
import logging
from typing import Any

import probatio

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_MODEL, CONF_PORT
from homeassistant.helpers import config_validation as cv, selector

from .const import DOMAIN, PROJECTOR_MODELS_LIST
from .viewsonic_projector_tcp import VIEWSONIC_LAN_PORT

_LOGGER = logging.getLogger(__name__)

TCP_TIMEOUT = 5.0


STEP_USER_DATA_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_HOST): cv.string,
        probatio.Required(CONF_PORT, default=VIEWSONIC_LAN_PORT): probatio.All(
            selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=65535, mode=selector.NumberSelectorMode.BOX
                ),
            ),
            probatio.Coerce(int),
        ),
        probatio.Required(CONF_MODEL): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=PROJECTOR_MODELS_LIST,
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        ),
    }
)


class ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for viewsonic_projector."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            port = int(user_input[CONF_PORT])
            await self.async_set_unique_id(f"{host.lower()}:{port}")
            self._abort_if_unique_id_configured()

            if not await self._async_can_connect(host, port):
                errors["base"] = "cannot_connect"
            else:
                return self.async_create_entry(
                    title=f"{user_input[CONF_MODEL]} at {host}:{port}",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    @staticmethod
    async def _async_can_connect(host: str, port: int) -> bool:
        """Return True if a TCP session can be opened and closed cleanly."""
        try:
            async with asyncio.timeout(TCP_TIMEOUT):
                _reader, writer = await asyncio.open_connection(host, port)
        except (TimeoutError, OSError) as err:
            _LOGGER.debug("Cannot connect to %s:%s: %s", host, port, err)
            return False

        writer.close()
        with suppress(Exception):
            await writer.wait_closed()
        return True
