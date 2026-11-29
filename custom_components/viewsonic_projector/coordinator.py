"""DataUpdateCoordinator for the viewsonic_projector integration."""

from dataclasses import dataclass
from datetime import timedelta
import logging
from typing import Awaitable, Callable, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN
from .viewsonic_projector_tcp import (
    InputSource,
    PowerStatus,
    ProjectorError,
    ProjectorProtocolError,
    ViewSonicProjectorTCP,
)

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(seconds=2)

type ProjectorConfigEntry = ConfigEntry[ProjectorUpdateCoordinator]

_T = TypeVar("_T")


@dataclass
class ProjectorData:
    """One polling snapshot of the projector's state.

    Only ``power`` is guaranteed: the projector answers nothing but power
    commands while it is off, during warm-up or during cool-down, so all
    other values are ``None`` in those states.
    """

    power: PowerStatus
    volume: int | None = None
    source: InputSource | None = None
    muted: bool | None = None
    temperature: float | None = None
    lamp_hours: int | None = None


class ProjectorUpdateCoordinator(DataUpdateCoordinator[ProjectorData]):
    """Class to manage fetching status from a single ViewSonic projector."""

    projector: ViewSonicProjectorTCP

    def __init__(
        self,
        hass: HomeAssistant,
        projector: ViewSonicProjectorTCP,
    ) -> None:
        """Initialise projector status updater."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.projector = projector

    async def _read_optional(
        self,
        name: str,
        getter: Callable[[], Awaitable[_T]],
    ) -> _T | None:
        """Read one non-power value, tolerating "function disabled" replies.

        Transport problems (timeout / connection lost) are still raised so
        the coordinator marks the entity unavailable; a protocol-level
        "disabled"/"no data" reply just means the value is unknown right now.
        """
        try:
            return await getter()
        except ProjectorProtocolError as err:
            _LOGGER.debug("Could not read %s: %s", name, err)
            return None

    async def _async_update_data(self) -> ProjectorData:
        """Fetch status from the projector.

        The power state is queried first and everything else is only queried
        while the projector is fully on. This is required by the protocol:
        in standby every non-power request is answered with an empty
        ``00 00 00 00 00 00`` packet, and during warm-up / cool-down the
        spec asks not to send non-power commands at all (note 7).
        """
        try:
            power = await self.projector.power_status()
        except ProjectorError as err:
            raise UpdateFailed(f"Error communicating with projector: {err}") from err

        if power is not PowerStatus.ON:
            return ProjectorData(power=power)

        return ProjectorData(
            power=power,
            volume=await self._read_optional("volume", self.projector.volume_status),
            source=await self._read_optional("source", self.projector.input_status),
            muted=await self._read_optional("mute", self.projector.mute_status),
            temperature=await self._read_optional(
                "temperature", self.projector.get_operating_temperature
            ),
            lamp_hours=await self._read_optional(
                "light source usage", self.projector.get_light_source_usage_time
            ),
        )
