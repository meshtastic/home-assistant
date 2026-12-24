# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The radio refuses texts that follow each other too closely, so they are sent with a gap."""

from __future__ import annotations

import asyncio
import time
from itertools import pairwise
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from custom_components.meshtastic import api
from custom_components.meshtastic.aiomeshtastic import MeshInterface, connection
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2
from custom_components.meshtastic.api import MeshtasticApiClient

from .test_channel_after_reconnect import FAMILY, PUBLIC, ChannelRadio
from .test_interface_reboot import settle

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

INTERVAL = 0.3
TEXT = portnums_pb2.PortNum.TEXT_MESSAGE_APP
LISTENER_QUEUE_SIZE = 16


class TimedRadio(ChannelRadio):
    def __init__(self) -> None:
        super().__init__()
        self.sent_at: list[float] = []

    async def _send_packet(self, packet: bytes) -> bool:
        if mesh_pb2.ToRadio.FromString(packet).HasField("packet"):
            self.sent_at.append(time.monotonic())
        return await super()._send_packet(packet)


@pytest.fixture
async def radio(monkeypatch: pytest.MonkeyPatch) -> TimedRadio:
    monkeypatch.setattr(connection, "TEXT_MESSAGE_INTERVAL", INTERVAL, raising=False)
    return TimedRadio()


@pytest.fixture
async def interface(radio: TimedRadio) -> AsyncIterator[MeshInterface]:
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    yield interface
    await interface.stop()


async def _forward_text(interface: MeshInterface, text: bytes) -> None:
    packet = mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(id=1, decoded=mesh_pb2.Data(portnum=TEXT, payload=text)))
    await interface.forward_client_write(packet.SerializeToString(), packet)


async def _start_waiting_text(interface: MeshInterface, text: str, **kwargs: Any) -> asyncio.Task[Any]:
    send = asyncio.create_task(interface.send_text_message(text, **kwargs))
    await settle()
    return send


async def _cancel(send: asyncio.Task[Any]) -> None:
    send.cancel()
    await asyncio.gather(send, return_exceptions=True)


async def test_texts_are_sent_in_order_with_a_gap(radio: TimedRadio, interface: MeshInterface) -> None:
    await asyncio.gather(*(interface.send_text_message(text) for text in ("1", "2", "3")))

    assert radio.texts == [b"1", b"2", b"3"]
    assert all(later - earlier >= INTERVAL * 0.9 for earlier, later in pairwise(radio.sent_at))


async def test_other_packets_do_not_wait_for_a_text(radio: TimedRadio, interface: MeshInterface) -> None:
    await interface.send_text_message("1")
    waiting = await _start_waiting_text(interface, "2")
    await radio.send_mesh_packet(5, b"other")

    assert radio.texts == [b"1", b"other"]
    await waiting


async def test_a_text_keeps_the_gap_to_one_of_another_client(radio: TimedRadio, interface: MeshInterface) -> None:
    await interface.send_text_message("1")
    waiting = await _start_waiting_text(interface, "3")
    await asyncio.sleep(INTERVAL / 2)
    await _forward_text(interface, b"2")
    await waiting

    assert radio.texts == [b"1", b"2", b"3"]
    assert radio.sent_at[2] - radio.sent_at[1] >= INTERVAL * 0.9


async def test_the_next_text_does_not_wait_for_the_acknowledgement(radio: TimedRadio, interface: MeshInterface) -> None:
    unacknowledged = await _start_waiting_text(interface, "1", want_ack=True)

    await asyncio.wait_for(interface.send_text_message("2"), timeout=5)

    assert radio.texts == [b"1", b"2"]
    await _cancel(unacknowledged)


async def test_packets_are_received_while_a_text_waits(
    monkeypatch: pytest.MonkeyPatch, radio: TimedRadio, interface: MeshInterface
) -> None:
    monkeypatch.setattr(connection, "TEXT_MESSAGE_INTERVAL", 60)
    received = []

    async def on_telemetry(_node: Any, packet: Any) -> None:
        received.append(packet)

    interface.add_packet_app_listener(portnums_pb2.PortNum.TELEMETRY_APP, on_telemetry)
    await interface.send_text_message("1")
    waiting = await _start_waiting_text(interface, "2", want_ack=True)
    sent = 2 * LISTENER_QUEUE_SIZE
    for number in range(sent):
        packet = mesh_pb2.MeshPacket(id=number + 1, to=1)
        setattr(packet, "from", 5)
        packet.decoded.portnum = portnums_pb2.PortNum.TELEMETRY_APP
        packet.decoded.payload = telemetry_pb2.Telemetry(time=number).SerializeToString()
        radio.receive(mesh_pb2.FromRadio(packet=packet))
    for _ in range(sent):
        await settle()

    assert radio.texts == [b"1"]
    assert len(received) == sent
    await _cancel(waiting)


async def test_a_waiting_text_is_not_sent_when_its_slot_gets_another_channel(
    radio: TimedRadio, interface: MeshInterface
) -> None:
    await interface.send_text_message("1", channel_index=0)
    waiting = await _start_waiting_text(interface, "secret", channel_index=0)
    interface._connected_node_channels[0].settings.CopyFrom(PUBLIC)

    with pytest.raises(ValueError, match="Channel #0 changed"):
        await waiting
    assert radio.texts == [b"1"]


@pytest.mark.parametrize(("settings", "sent"), [(FAMILY, [b"1", b"2"]), (PUBLIC, [b"1"])], ids=["same", "other"])
async def test_a_text_waiting_during_a_reconnect_is_only_sent_on_the_same_channel(
    radio: TimedRadio, interface: MeshInterface, settings: Any, sent: list[bytes]
) -> None:
    await interface.send_text_message("1", channel_index=0)
    waiting = await _start_waiting_text(interface, "2", channel_index=0)
    radio.settings = settings
    await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
    await asyncio.gather(waiting, return_exceptions=True)

    assert radio.texts == sent


async def test_a_cancelled_text_leaves_its_turn_to_the_next(radio: TimedRadio, interface: MeshInterface) -> None:
    await interface.send_text_message("1")
    cancelled = await _start_waiting_text(interface, "2")
    following = await _start_waiting_text(interface, "3")
    cancelled.cancel()

    await asyncio.wait_for(following, timeout=5)

    assert radio.texts == [b"1", b"3"]


async def test_a_text_that_fails_leaves_its_turn_to_the_next(radio: TimedRadio, interface: MeshInterface) -> None:
    with pytest.raises(ValueError, match="Unavailable channel index"):
        await interface.send_text_message("1", channel_index=7)

    await asyncio.wait_for(interface.send_text_message("2"), timeout=5)

    assert radio.texts == [b"2"]


@pytest.mark.parametrize("want_ack", [False, True])
async def test_a_text_behind_others_does_not_run_out_of_time(
    monkeypatch: pytest.MonkeyPatch, *, want_ack: bool
) -> None:
    turn = asyncio.Lock()

    async def send_text_message(*_args: Any, **_kwargs: Any) -> None:
        async with turn:
            await asyncio.sleep(INTERVAL)

    monkeypatch.setattr(api, "TEXT_MESSAGE_INTERVAL", INTERVAL, raising=False)
    monkeypatch.setattr(api, "SEND_TEXT_TIMEOUT", INTERVAL * 2, raising=False)
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(send_text_message=send_text_message)

    results = await asyncio.gather(*(client.send_text(str(n), want_ack=want_ack) for n in range(6)))

    assert results == [True] * 6
