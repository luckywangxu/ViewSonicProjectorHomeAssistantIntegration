"""TCP connection to a ViewSonic projector (RS-232 over a LAN bridge).

Protocol summary (ViewSonic RS-232 / LAN Control Protocol Specification,
PX701-4K / PX748-4K / PX728-4K):

* Write packet:   ``06 14 00 <len> 00 34 <cmd2> <cmd3> <data...> <cksum>``
* Read packet:    ``07 14 00 05 00 34 00 00 <cmd2> <cmd3> <cksum>``
* Write ACK:      ``03 14 00 00 00 14``
* Read response:  ``05 14 00 <len> 00 00 00 <data...> <cksum>``

``<len>`` counts every byte from BYTE 5 up to (but excluding) the checksum
byte, so a read response carries ``len - 2`` data bytes starting at BYTE 7.
The checksum is the sum of BYTE 1 .. the last data byte, modulo 256.

Standby behaviour (verified against the projector):

* Only power commands are answered while the projector is off.
* Every other request is answered with an empty packet
  (``00 00 00 00 00 00``, or ``00 14 00 00 00 14`` for a greyed-out
  function per spec note 5).
* During warm-up / cool-down the spec explicitly asks not to send
  non-power commands (spec note 7).

This module therefore never sends a non-power command on its own; gating is
done by the coordinator and the media player entity. The connector is also
kept strictly single-connection: a new socket is only opened after the old
one has been fully torn down, and a timed-out / desynchronised connection is
dropped instead of being reused.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from enum import IntEnum
import logging

_LOGGER = logging.getLogger(__name__)


# ====================================================================== #
# Local exceptions
# ====================================================================== #


class ProjectorError(Exception):
    """Base class for all ViewSonic projector errors."""


class ProjectorUnavailableError(ProjectorError):
    """Raised when the projector cannot be reached over TCP."""


class ProjectorTimeoutError(ProjectorUnavailableError):
    """Raised when the projector does not reply within the timeout."""


class ProjectorProtocolError(ProjectorError):
    """Raised when the projector returns an unexpected or malformed reply."""


# ====================================================================== #
# Protocol framing constants
# ====================================================================== #

VIEWSONIC_LAN_PORT = 4661

# TCP connect timeout. The original 0.1 s was also used for the TCP connect,
# which is far too short for a Wi-Fi RS-232 bridge.
CONNECT_TIMEOUT = 5.0

# Reply timeout. The projector answers in a few milliseconds over a cable,
# but a TCP/RS-232 bridge adds latency; 1 s is still comfortably below the
# 2 s poll interval.
REQUEST_TIMEOUT = 1.0
DEFAULT_TIMEOUT = REQUEST_TIMEOUT  # kept for backwards compatibility

PACKET_TYPE_WRITE = 0x06
PACKET_TYPE_READ = 0x07
PACKET_TYPE_WRITE_RESPONSE = 0x03  # ACK for a write
PACKET_TYPE_READ_RESPONSE = 0x05  # Reply for a read
PACKET_TYPE_EMPTY = 0x00  # "function disabled" / "no data" reply

HEADER_BYTE_1 = 0x14
HEADER_COMMAND_MARKER = 0x34
FILLER_BYTE = 0x00

READ_RESPONSE_HEADER_LEN = 5
READ_RESPONSE_DATA_OFFSET = 7
READ_RESPONSE_MIN_LEN = 9
MAX_PACKET_LENGTH = 64

# The protocol document does not state the volume range. ViewSonic projector
# OSDs show 0-20, while the RS-232 volume value is commonly 0-100. 100 is used
# here so that a 0-100 unit reaches full volume; if your unit reports a maximum
# of 20, change this constant to 20. Home Assistant always exposes 0.0-1.0.
VOLUME_MAX = 100


# ====================================================================== #
# Command table — each entry is a (cmd2, cmd3) tuple
# ====================================================================== #


class Command:
    """ViewSonic command identifiers as ``(cmd2, cmd3)`` tuples."""

    # --- Power (cmd2 = 0x11) ---
    POWER = (0x11, 0x00)  # ON / read status
    POWER_OFF = (0x11, 0x01)  # OFF
    POWER_TOGGLE = (0x11, 0x34)  # toggle

    # --- Input source (cmd2 = 0x13) ---
    SOURCE_INPUT = (0x13, 0x01)  # set / read

    # --- Mute / Volume (cmd2 = 0x14) ---
    MUTE = (0x14, 0x00)  # mute on/off + read status
    VOLUME_UP = (0x14, 0x01)
    VOLUME_DOWN = (0x14, 0x02)
    VOLUME_QUERY = (0x14, 0x03)
    # NOTE: the spec's "Volume Write Value" command is 0x13 0x2A, not 0x14 0x2A.
    VOLUME_VALUE = (0x13, 0x2A)

    # --- Info queries ---
    OPERATING_TEMP = (0x15, 0x03)  # command list no. 211
    LIGHT_SOURCE_USAGE = (0x15, 0x01)  # equivalent light-source hours


# ====================================================================== #
# Data byte values
# ====================================================================== #


class Action(IntEnum):
    """Data-byte values used by the supported commands."""

    ZERO = 0x00
    ON = 0x01


class PowerStatus(IntEnum):
    """Values returned by reading ``Command.POWER``."""

    OFF = 0x00
    ON = 0x01
    WARM_UP = 0x02
    COOL_DOWN = 0x03


class InputSource(IntEnum):
    """Values for ``Command.SOURCE_INPUT``.

    Verified against command list no. 122-124 (spec page 28):
    HDMI 1 = 0x03, HDMI 2 = 0x07, USB-C = 0x0F.
    """

    HDMI_1 = 0x03
    HDMI_2 = 0x07
    USB_C = 0x0F


# ====================================================================== #
# Packet builders  (raw hex lives only here)
# ====================================================================== #


def _checksum(data: bytes) -> int:
    """Return the ViewSonic checksum for a packet.

    The checksum is the sum of all bytes except BYTE 0 (the packet type)
    and the checksum byte itself, taken modulo 256.
    """
    return sum(data[1:]) & 0xFF


def build_write_packet(command: tuple[int, int], data: bytes = b"") -> bytes:
    """Build a Write-Function packet from a (cmd2, cmd3) tuple + data."""
    cmd2, cmd3 = command
    payload = bytes([HEADER_COMMAND_MARKER, cmd2, cmd3]) + data
    length = len(payload)
    packet = (
        bytes(
            [
                PACKET_TYPE_WRITE,
                HEADER_BYTE_1,
                FILLER_BYTE,
                length & 0xFF,
                (length >> 8) & 0xFF,
            ]
        )
        + payload
    )
    return packet + bytes([_checksum(packet)])


def build_read_packet(command: tuple[int, int]) -> bytes:
    """Build a Read-Function packet from a (cmd2, cmd3) tuple.

    The read payload is always ``34 00 00 cmd2 cmd3`` (length 5), matching
    the spec: ``07 14 00 05 00 34 00 00 11 00 5E`` for the power status.
    """
    cmd2, cmd3 = command
    payload = bytes(
        [
            HEADER_COMMAND_MARKER,
            FILLER_BYTE,
            FILLER_BYTE,
            cmd2,
            cmd3,
        ]
    )
    length = len(payload)
    packet = (
        bytes(
            [
                PACKET_TYPE_READ,
                HEADER_BYTE_1,
                FILLER_BYTE,
                length & 0xFF,
                (length >> 8) & 0xFF,
            ]
        )
        + payload
    )
    return packet + bytes([_checksum(packet)])


# ====================================================================== #
# Connector
# ====================================================================== #


class ViewSonicProjectorTCP:
    """ViewSonic TCP connector (power / input / mute / volume / info).

    The connector owns exactly one TCP connection at a time. All commands are
    serialised through ``_request_lock`` and the socket is (re)established
    under ``_connect_lock``, so concurrent callers cannot open extra sockets
    against a bridge that only accepts one client.
    """

    def __init__(
        self,
        host: str,
        port: int = VIEWSONIC_LAN_PORT,
        password: str | None = None,
        on_imevent=None,
    ) -> None:
        """Initialise the connector.

        :param host:       IP address or hostname of the projector / bridge.
        :param port:       TCP port. Defaults to ``VIEWSONIC_LAN_PORT``.
        :param password:   Unused; kept for API compatibility.
        :param on_imevent: Unused; kept for API compatibility.
        """
        self._host = host
        self._port = port

        self._writer: asyncio.StreamWriter | None = None
        self._listener_task: asyncio.Task | None = None

        self._pending_request_future: asyncio.Future | None = None
        self._request_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def async_init(self) -> None:
        """Open the TCP connection to the projector and start the listener.

        Idempotent: an existing healthy connection is reused, so calling this
        twice (e.g. setup retries) cannot leave two sessions on the bridge.

        :raises ProjectorUnavailableError: if the connection fails.
        """
        if self._is_connected():
            return
        async with self._connect_lock:
            if self._is_connected():
                return
            await self._async_connect_locked()

    async def async_close(self) -> None:
        """Cancel the listener and close the TCP socket.

        Awaits the socket shutdown so the RS-232 bridge sees the session end
        before Home Assistant reconnects (prevents lingering half-open
        sessions when the integration is reloaded).
        """
        async with self._request_lock:
            async with self._connect_lock:
                await self._async_teardown()

    def _is_connected(self) -> bool:
        """Return True when a healthy socket and listener are present."""
        return (
            self._writer is not None
            and not self._writer.is_closing()
            and self._listener_task is not None
            and not self._listener_task.done()
        )

    async def _ensure_connected(self) -> None:
        """Reconnect if needed. Caller must hold ``_request_lock``."""
        if self._is_connected():
            return
        async with self._connect_lock:
            if self._is_connected():
                return
            await self._async_connect_locked()

    async def _async_connect_locked(self) -> None:
        """Open a fresh single connection. Caller must hold ``_connect_lock``."""
        # Never leave a previous connection behind: doing so is what let the
        # integration accumulate multiple sessions on a TCP-RS232 bridge.
        await self._async_teardown()

        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                reader, writer = await asyncio.open_connection(
                    self._host, self._port
                )
        except TimeoutError as err:
            raise ProjectorUnavailableError(
                f"Timed out connecting to {self._host}:{self._port}"
            ) from err
        except OSError as err:
            raise ProjectorUnavailableError(
                f"Cannot connect to {self._host}:{self._port}: {err}"
            ) from err

        self._writer = writer
        self._listener_task = asyncio.create_task(
            self._listener_task_impl(reader, writer),
            name=f"viewsonic_projector_{self._host}",
        )
        _LOGGER.debug("Connection to %s:%s open", self._host, self._port)

    async def _async_teardown(self) -> None:
        """Close the socket and stop the listener. Caller must hold locks."""
        writer = self._writer
        self._writer = None

        task = self._listener_task
        self._listener_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        if writer is not None:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def _async_drop_connection(self) -> None:
        """Tear the connection down so the next request starts clean."""
        async with self._connect_lock:
            await self._async_teardown()

    # ------------------------------------------------------------------ #
    # Framing / listener
    # ------------------------------------------------------------------ #

    async def _read_packet(self, reader: asyncio.StreamReader) -> bytes | None:
        """Read one complete ViewSonic packet, or return ``None`` on EOF.

        :raises ProjectorProtocolError: on an unparseable header/length.
        """
        try:
            header = await reader.readexactly(READ_RESPONSE_HEADER_LEN)
        except (asyncio.IncompleteReadError, OSError):
            return None

        # Some units answer unsupported/standby queries with six zero bytes.
        # Treat that as a well-formed "empty" reply instead of desyncing.
        if header == bytes(READ_RESPONSE_HEADER_LEN):
            try:
                tail = await reader.readexactly(1)
            except (asyncio.IncompleteReadError, OSError):
                return None
            if tail != b"\x00":
                raise ProjectorProtocolError(
                    f"Malformed empty response: {(header + tail).hex(' ')}"
                )
            return header + tail

        if header[0] not in (
            PACKET_TYPE_EMPTY,
            PACKET_TYPE_WRITE_RESPONSE,
            PACKET_TYPE_READ_RESPONSE,
        ):
            raise ProjectorProtocolError(f"Unexpected packet type: {header.hex(' ')}")
        if header[1] != HEADER_BYTE_1:
            raise ProjectorProtocolError(f"Unexpected packet header: {header.hex(' ')}")

        length = header[3] | (header[4] << 8)
        if length > MAX_PACKET_LENGTH:
            raise ProjectorProtocolError(
                f"Refusing oversized packet (length {length}): {header.hex(' ')}"
            )

        try:
            rest = await reader.readexactly(length + 1)  # body + checksum
        except (asyncio.IncompleteReadError, OSError):
            return None
        return header + rest

    async def _listener_task_impl(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Route incoming packets to the pending request future."""
        try:
            while True:
                packet = await self._read_packet(reader)
                if packet is None:
                    _LOGGER.debug("EOF reached on %s", self._host)
                    break

                _LOGGER.debug("Received packet: %s", packet.hex(" "))

                if _checksum(packet[:-1]) != packet[-1]:
                    # A bad checksum means we lost framing; closing the
                    # connection is the only reliable way to resynchronise.
                    _LOGGER.warning(
                        "Bad checksum on %s, dropping connection: %s",
                        self._host,
                        packet.hex(" "),
                    )
                    break

                future = self._pending_request_future
                if future is not None and not future.done():
                    future.set_result(packet)
                    continue

                _LOGGER.debug("Dropping unsolicited packet: %s", packet.hex(" "))
        except asyncio.CancelledError:
            raise
        except (OSError, ProjectorProtocolError) as err:
            _LOGGER.warning("Connection to %s lost: %s", self._host, err)
        finally:
            if self._writer is writer:
                self._writer = None
            if not writer.is_closing():
                writer.close()

    # ------------------------------------------------------------------ #
    # Request / response core
    # ------------------------------------------------------------------ #

    async def send_request(
        self,
        packet: bytes,
        timeout: float = REQUEST_TIMEOUT,
        expected_type: int | None = None,
    ) -> bytes:
        """Send a raw, already-framed packet and return the raw reply.

        :param expected_type: if given, the reply type must match (an empty
            ``0x00`` reply is always accepted and interpreted by the caller).
        :raises ProjectorUnavailableError: if the socket cannot be opened.
        :raises ProjectorTimeoutError: if no reply arrives within ``timeout``.
        :raises ProjectorProtocolError: if the reply type is unexpected.
        """
        async with self._request_lock:
            await self._ensure_connected()
            writer = self._writer
            if writer is None:  # pragma: no cover - defensive
                raise ProjectorUnavailableError(
                    f"Not connected to {self._host}:{self._port}"
                )

            loop = asyncio.get_running_loop()
            pending: asyncio.Future = loop.create_future()
            self._pending_request_future = pending

            try:
                async with asyncio.timeout(timeout):
                    _LOGGER.debug("Sending packet: %s", packet.hex(" "))
                    writer.write(packet)
                    await writer.drain()
                    response: bytes = await pending
                _LOGGER.debug("Response packet: %s", response.hex(" "))
            except TimeoutError as err:
                # Do not reuse the connection: a late reply would otherwise
                # be matched to the next request and return stale data.
                if not pending.done():
                    pending.cancel()
                await self._async_drop_connection()
                _LOGGER.debug("Timeout on %s", packet.hex(" "))
                raise ProjectorTimeoutError(
                    f"Timeout waiting for reply to {packet.hex(' ')}"
                ) from err
            except OSError as err:
                if not pending.done():
                    pending.cancel()
                await self._async_drop_connection()
                raise ProjectorUnavailableError(
                    f"Connection error while sending {packet.hex(' ')}: {err}"
                ) from err
            finally:
                if self._pending_request_future is pending:
                    self._pending_request_future = None
                if not pending.done():
                    pending.cancel()

            if expected_type is not None and response[0] not in (
                expected_type,
                PACKET_TYPE_EMPTY,
            ):
                await self._async_drop_connection()
                raise ProjectorProtocolError(
                    f"Unexpected response type 0x{response[0]:02X} "
                    f"for {packet.hex(' ')}"
                )
            return response

    @staticmethod
    def _parse_read_response(packet: bytes) -> bytes | None:
        """Extract the data payload from a Read Response packet.

        Returns ``None`` for an empty/disabled reply (spec note 5).

        :raises ProjectorProtocolError: if the packet is malformed.
        """
        if packet[0] == PACKET_TYPE_EMPTY:
            return None
        if len(packet) < READ_RESPONSE_MIN_LEN:
            raise ProjectorProtocolError(
                f"Read response too short: {packet.hex(' ')}"
            )
        if packet[0] != PACKET_TYPE_READ_RESPONSE:
            raise ProjectorProtocolError(
                f"Not a valid read response: {packet.hex(' ')}"
            )
        if packet[1] != HEADER_BYTE_1 or packet[2] != FILLER_BYTE:
            raise ProjectorProtocolError(
                f"Malformed read response header: {packet.hex(' ')}"
            )

        length = packet[3] | (packet[4] << 8)
        if length < 3 or length > MAX_PACKET_LENGTH:
            raise ProjectorProtocolError(
                f"Invalid read response length {length}: {packet.hex(' ')}"
            )
        data = packet[READ_RESPONSE_DATA_OFFSET : READ_RESPONSE_HEADER_LEN + length]
        if not data:
            return None
        return bytes(data)

    async def _send_command(
        self,
        command: tuple[int, int],
        data: bytes = b"",
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        """Send a Write-Function command and verify the ACK.

        :raises ProjectorProtocolError: if the reply is not a write ACK.
        """
        packet = build_write_packet(command, data)
        response = await self.send_request(
            packet, timeout, expected_type=PACKET_TYPE_WRITE_RESPONSE
        )
        if response[0] == PACKET_TYPE_EMPTY:
            raise ProjectorProtocolError(
                f"Projector rejected command 0x{command[0]:02X}/0x{command[1]:02X} "
                "(disabled in the current state)"
            )

    async def _get_property(
        self,
        command: tuple[int, int],
        timeout: float = REQUEST_TIMEOUT,
    ) -> int | bytes | None:
        """Send a Read-Function and return the payload.

        - single byte payload -> ``int``
        - multi-byte payload  -> ``bytes``
        - empty/disabled reply -> ``None``

        :raises ProjectorProtocolError: if the reply is malformed.
        """
        packet = build_read_packet(command)
        response = await self.send_request(
            packet, timeout, expected_type=PACKET_TYPE_READ_RESPONSE
        )

        data = self._parse_read_response(response)
        if data is None:
            _LOGGER.debug(
                "No data for read command 0x%02X/0x%02X (function disabled?)",
                command[0],
                command[1],
            )
            return None
        if len(data) == 1:
            return data[0]
        return data

    # ================================================================== #
    # Power
    # ================================================================== #

    async def power_on(self) -> None:
        """Turn the projector on.

        The spec's ON command carries a 0x00 data byte (``34 11 00 00``).
        """
        await self._send_command(Command.POWER, bytes([Action.ZERO]))

    async def power_off(self) -> None:
        """Turn the projector off."""
        await self._send_command(Command.POWER_OFF, bytes([Action.ZERO]))

    async def power_toggle(self) -> None:
        """Toggle the projector's power state."""
        await self._send_command(Command.POWER_TOGGLE, bytes([Action.ZERO]))

    async def power_status(self) -> PowerStatus:
        """Return the current :class:`PowerStatus`.

        :raises ProjectorProtocolError: on a malformed or unknown reply.
        """
        value = await self._get_property(Command.POWER)
        if value is None:
            raise ProjectorProtocolError("Projector did not return a power state")
        if not isinstance(value, int):
            raise ProjectorProtocolError(f"Unexpected power payload: {value!r}")
        try:
            return PowerStatus(value)
        except ValueError as e:
            _LOGGER.warning("Unknown power state value: 0x%02X", value)
            raise ProjectorProtocolError(
                f"Unknown power state value: 0x{value:02X}"
            ) from e

    # ================================================================== #
    # Input source
    # ================================================================== #

    async def set_input(self, source: InputSource) -> None:
        """Select an input source."""
        await self._send_command(Command.SOURCE_INPUT, bytes([int(source)]))

    async def input_status(self) -> InputSource | None:
        """Return the currently selected :class:`InputSource`, if known."""
        value = await self._get_property(Command.SOURCE_INPUT)
        if value is None:
            return None
        if not isinstance(value, int):
            raise ProjectorProtocolError(f"Unexpected input source payload: {value!r}")
        try:
            return InputSource(value)
        except ValueError:
            _LOGGER.warning("Unknown input source value: 0x%02X", value)
            return None

    # ================================================================== #
    # Mute
    # ================================================================== #

    async def mute_on(self) -> None:
        """Mute the projector's audio output."""
        await self._send_command(Command.MUTE, bytes([Action.ON]))

    async def mute_off(self) -> None:
        """Unmute the projector's audio output."""
        await self._send_command(Command.MUTE, bytes([Action.ZERO]))

    async def mute_status(self) -> bool | None:
        """Return ``True`` if muted, ``False`` if not, ``None`` if unknown."""
        value = await self._get_property(Command.MUTE)
        if value is None:
            return None
        if not isinstance(value, int):
            raise ProjectorProtocolError(f"Unexpected mute payload: {value!r}")
        return bool(value)

    # ================================================================== #
    # Volume
    # ================================================================== #

    async def volume_up(self) -> None:
        """Increase the volume by one step.

        The spec's step commands carry a 0x00 data byte
        (``34 14 01 00`` / ``34 14 02 00``), not 0x01.
        """
        await self._send_command(Command.VOLUME_UP, bytes([Action.ZERO]))

    async def volume_down(self) -> None:
        """Decrease the volume by one step."""
        await self._send_command(Command.VOLUME_DOWN, bytes([Action.ZERO]))

    async def volume_set(self, value: int) -> None:
        """Set the volume to an absolute value (0-100)."""
        level = max(0, min(VOLUME_MAX, int(value)))
        await self._send_command(Command.VOLUME_VALUE, bytes([level]))

    async def volume_status(self) -> int | None:
        """Return the current volume level (0-100), or ``None`` if unknown."""
        value = await self._get_property(Command.VOLUME_QUERY)
        if value is None:
            return None
        if not isinstance(value, int):
            raise ProjectorProtocolError(f"Unexpected volume payload: {value!r}")
        return value

    # ================================================================== #
    # Info queries
    # ================================================================== #

    async def get_operating_temperature(self) -> float | None:
        """Return the operating temperature in degrees Celsius.

        Per spec note 1 the response carries a little-endian ``uint32`` at
        BYTE 7..10 whose value, divided by 10, is the temperature in C.
        """
        data = await self._get_property(Command.OPERATING_TEMP)
        if data is None:
            return None
        if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
            raise ProjectorProtocolError(
                f"Operating temperature payload too short: {data!r}"
            )
        return int.from_bytes(data[:4], "little") / 10.0

    async def get_light_source_usage_time(self) -> int | None:
        """Return the equivalent light-source usage time in hours.

        Per spec note 4 the response carries a little-endian ``uint32`` at
        BYTE 7..10 (e.g. ``B8 0B 00 00`` -> 3000 hours).
        """
        data = await self._get_property(Command.LIGHT_SOURCE_USAGE)
        if data is None:
            return None
        if not isinstance(data, (bytes, bytearray)) or len(data) < 4:
            raise ProjectorProtocolError(
                f"Light source usage payload too short: {data!r}"
            )
        return int.from_bytes(data[:4], "little")
