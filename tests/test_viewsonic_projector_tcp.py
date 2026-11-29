"""Tests for the ViewSonic projector TCP protocol layer.

These tests do not need Home Assistant: they exercise packet building,
response parsing and connection handling against a small fake TCP/RS-232
bridge.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import importlib.util
from pathlib import Path
import sys
import unittest

# Load the protocol module directly: importing the integration package would
# import Home Assistant, which is not installed in this repository's test
# environment.
_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "viewsonic_projector"
    / "viewsonic_projector_tcp.py"
)
_spec = importlib.util.spec_from_file_location("viewsonic_projector_tcp", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
_tcp = importlib.util.module_from_spec(_spec)
sys.modules["viewsonic_projector_tcp"] = _tcp
_spec.loader.exec_module(_tcp)

Command = _tcp.Command
InputSource = _tcp.InputSource
ProjectorTimeoutError = _tcp.ProjectorTimeoutError
ViewSonicProjectorTCP = _tcp.ViewSonicProjectorTCP
build_read_packet = _tcp.build_read_packet
build_write_packet = _tcp.build_write_packet

ACK = bytes.fromhex("03 14 00 00 00 14")
EMPTY = bytes(6)
DISABLED = bytes.fromhex("00 14 00 00 00 14")


def read_response(data: bytes) -> bytes:
    """Build a spec-compliant read response for the given data bytes."""
    payload = b"\x00\x00" + data
    packet = bytes([0x05, 0x14, 0x00, len(payload), 0x00]) + payload
    return packet + bytes([sum(packet[1:]) & 0xFF])


class FakeBridge:
    """A minimal TCP-RS232 bridge that answers ViewSonic packets."""

    def __init__(self) -> None:
        self.server: asyncio.AbstractServer | None = None
        self.port = 0
        self.connections = 0
        self.received: list[bytes] = []
        self.responses: dict[tuple[int, int], bytes] = {}
        self.default_read: bytes | None = EMPTY
        self.reply = True
        self.close_after_response = False
        self._handlers: set[asyncio.Task] = set()

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            with suppress(Exception):
                await self.server.wait_closed()
        for task in list(self._handlers):
            task.cancel()
        for task in list(self._handlers):
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
        self.connections += 1
        try:
            while True:
                header = await reader.readexactly(5)
                length = header[3] | (header[4] << 8)
                body = await reader.readexactly(length + 1)
                packet = header + body
                self.received.append(packet)

                if not self.reply:
                    continue

                if packet[0] == 0x06:
                    response = ACK
                elif packet[0] == 0x07:
                    key = (packet[8], packet[9])
                    response = self.responses.get(key, self.default_read)
                else:  # pragma: no cover - the client never sends this
                    response = ACK

                if response is None:
                    continue
                writer.write(response)
                await writer.drain()
                if self.close_after_response:
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
            if task is not None:
                self._handlers.discard(task)


class PacketBuildingTest(unittest.TestCase):
    """The packet builders must match the spec byte for byte."""

    def test_power_on(self) -> None:
        self.assertEqual(
            build_write_packet(Command.POWER, b"\x00"),
            bytes.fromhex("06 14 00 04 00 34 11 00 00 5D"),
        )

    def test_power_off(self) -> None:
        self.assertEqual(
            build_write_packet(Command.POWER_OFF, b"\x00"),
            bytes.fromhex("06 14 00 04 00 34 11 01 00 5E"),
        )

    def test_power_toggle(self) -> None:
        self.assertEqual(
            build_write_packet(Command.POWER_TOGGLE, b"\x00"),
            bytes.fromhex("06 14 00 04 00 34 11 34 00 91"),
        )

    def test_power_status_read(self) -> None:
        self.assertEqual(
            build_read_packet(Command.POWER),
            bytes.fromhex("07 14 00 05 00 34 00 00 11 00 5E"),
        )

    def test_input_source_values(self) -> None:
        self.assertEqual(int(InputSource.HDMI_1), 0x03)
        self.assertEqual(int(InputSource.HDMI_2), 0x07)
        self.assertEqual(int(InputSource.USB_C), 0x0F)

    def test_volume_value_uses_0x13_0x2a(self) -> None:
        self.assertEqual(Command.VOLUME_VALUE, (0x13, 0x2A))

    def test_volume_max_is_20(self) -> None:
        self.assertEqual(_tcp.VOLUME_MAX, 20)


class ConnectionTest(unittest.IsolatedAsyncioTestCase):
    """Behaviour against a fake bridge."""

    async def asyncSetUp(self) -> None:
        self.bridge = FakeBridge()
        await self.bridge.start()
        self.addAsyncCleanup(self.bridge.stop)
        self.projector = ViewSonicProjectorTCP("127.0.0.1", self.bridge.port)
        self.addAsyncCleanup(self.projector.async_close)
        await self.projector.async_init()

    async def test_power_on_reply(self) -> None:
        self.bridge.responses[(0x11, 0x00)] = read_response(b"\x01")
        self.assertEqual((await self.projector.power_status()).value, 1)

    async def test_power_off_reply(self) -> None:
        self.bridge.responses[(0x11, 0x00)] = read_response(b"\x00")
        self.assertEqual((await self.projector.power_status()).name, "OFF")

    async def test_standby_zero_reply_is_no_data(self) -> None:
        self.bridge.responses[(0x14, 0x03)] = bytes(6)
        self.assertIsNone(await self.projector.volume_status())

    async def test_disabled_reply_is_no_data(self) -> None:
        self.bridge.responses[(0x14, 0x00)] = DISABLED
        self.assertIsNone(await self.projector.mute_status())

    async def test_light_source_hours(self) -> None:
        self.bridge.responses[(0x15, 0x01)] = bytes.fromhex(
            "05 14 00 06 00 00 00 B8 0B 00 00 DD"
        )
        self.assertEqual(await self.projector.get_light_source_usage_time(), 3000)

    async def test_temperature(self) -> None:
        # 0x00000129 = 297 -> 29.7 C (spec note 1)
        self.bridge.responses[(0x15, 0x03)] = bytes.fromhex(
            "05 14 00 0A 00 00 00 29 01 00 00 00 00 00 00 48"
        )
        self.assertEqual(await self.projector.get_operating_temperature(), 29.7)

    async def test_volume_set_clamps_and_uses_correct_command(self) -> None:
        await self.projector.volume_set(25)
        packet = self.bridge.received[-1]
        self.assertEqual(packet[0], 0x06)
        self.assertEqual((packet[6], packet[7]), (0x13, 0x2A))
        self.assertEqual(packet[8], 20)

        await self.projector.volume_set(-5)
        self.assertEqual(self.bridge.received[-1][8], 0)

    async def test_input_selection_sends_protocol_value(self) -> None:
        await self.projector.set_input(InputSource.USB_C)
        packet = self.bridge.received[-1]
        self.assertEqual((packet[6], packet[7], packet[8]), (0x13, 0x01, 0x0F))

    async def test_volume_step_packets(self) -> None:
        await self.projector.volume_up()
        self.assertEqual(
            self.bridge.received[-1],
            bytes.fromhex("06 14 00 04 00 34 14 01 00 61"),
        )
        await self.projector.volume_down()
        self.assertEqual(
            self.bridge.received[-1],
            bytes.fromhex("06 14 00 04 00 34 14 02 00 62"),
        )

    async def test_concurrent_requests_reuse_one_connection(self) -> None:
        self.bridge.responses[(0x11, 0x00)] = read_response(b"\x01")
        await asyncio.gather(
            *(self.projector.power_status() for _ in range(5))
        )
        self.assertEqual(self.bridge.connections, 1)

    async def test_timeout_drops_connection_and_reconnects(self) -> None:
        self.bridge.reply = False
        with self.assertRaises(ProjectorTimeoutError):
            await self.projector.volume_status()
        self.assertIsNone(self.projector._writer)

        self.bridge.reply = True
        self.bridge.responses[(0x14, 0x03)] = read_response(b"\x2A")
        self.assertEqual(await self.projector.volume_status(), 42)
        self.assertEqual(self.bridge.connections, 2)

    async def test_server_close_is_detected_and_reconnected(self) -> None:
        self.bridge.responses[(0x11, 0x00)] = read_response(b"\x01")
        self.bridge.close_after_response = True
        self.assertEqual((await self.projector.power_status()).name, "ON")
        await asyncio.sleep(0.05)
        self.assertFalse(self.projector._is_connected())

        self.bridge.close_after_response = False
        self.assertEqual((await self.projector.power_status()).name, "ON")
        self.assertEqual(self.bridge.connections, 2)

    async def test_repeated_init_does_not_leak_connections(self) -> None:
        await asyncio.gather(
            self.projector.async_init(),
            self.projector.async_init(),
            self.projector.async_init(),
        )
        # async_init is idempotent and keeps the single owned connection.
        self.assertEqual(self.bridge.connections, 1)
        self.assertTrue(self.projector._is_connected())
