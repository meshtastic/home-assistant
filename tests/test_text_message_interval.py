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
from custom_components.meshtastic.aiomeshtastic.errors import MeshtasticError
from custom_components.meshtastic.aiomeshtastic.packet import Packet
from custom_components.meshtastic.aiomeshtastic.protobuf import channel_pb2, mesh_pb2, portnums_pb2, telemetry_pb2
from custom_components.meshtastic.api import MeshtasticApiClient

from .conftest import PEER_NUM
from .test_channel_after_reconnect import FAMILY, FAMILY_WITH_A_NEW_KEY, PUBLIC, ChannelRadio
from .test_interface_reboot import settle

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

INTERVAL = 0.3
TEXT = portnums_pb2.PortNum.TEXT_MESSAGE_APP
LISTENER_QUEUE_SIZE = 16
OWN_KEY = b"\x07" * 16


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


@pytest.mark.parametrize("is_queue_full", [False, True])
async def test_packets_are_received_while_a_text_waits(
    monkeypatch: pytest.MonkeyPatch, radio: TimedRadio, interface: MeshInterface, *, is_queue_full: bool
) -> None:
    monkeypatch.setattr(connection, "TEXT_MESSAGE_INTERVAL", 0 if is_queue_full else 60)
    received = []

    async def on_telemetry(_node: Any, packet: Any) -> None:
        received.append(packet)

    interface.add_packet_app_listener(portnums_pb2.PortNum.TELEMETRY_APP, on_telemetry)
    await interface.send_text_message("1")
    if is_queue_full:
        _set_free_queue_slots(radio, 0)
        await settle()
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


def _set_free_queue_slots(radio: TimedRadio, free: int) -> None:
    radio.receive(mesh_pb2.FromRadio(queueStatus=mesh_pb2.QueueStatus(free=free, maxlen=16)))


@pytest.mark.parametrize("want_ack", [False, True])
async def test_a_text_that_waited_for_the_queue_keeps_the_gap(
    radio: TimedRadio, interface: MeshInterface, *, want_ack: bool
) -> None:
    _set_free_queue_slots(radio, 0)
    await settle()
    waiting = await _start_waiting_text(interface, "2", want_ack=want_ack)
    await _forward_text(interface, b"1")
    _set_free_queue_slots(radio, 16)
    async with asyncio.timeout(5):
        while len(radio.texts) < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)

    assert radio.texts == [b"1", b"2"]
    assert radio.sent_at[1] - radio.sent_at[0] >= INTERVAL * 0.9
    await _cancel(waiting)


@pytest.mark.parametrize("want_ack", [False, True])
async def test_a_text_that_waited_for_the_queue_is_not_sent_on_another_channel(
    radio: TimedRadio, interface: MeshInterface, *, want_ack: bool
) -> None:
    _set_free_queue_slots(radio, 0)
    await settle()
    waiting = await _start_waiting_text(interface, "secret", channel_index=0, want_ack=want_ack)
    interface._connected_node_channels[0].settings.CopyFrom(PUBLIC)
    _set_free_queue_slots(radio, 16)

    with pytest.raises((ValueError, MeshtasticError)):
        await asyncio.wait_for(waiting, timeout=5)
    assert radio.texts == []


async def test_a_text_is_not_sent_on_a_slot_disabled_meanwhile(radio: TimedRadio, interface: MeshInterface) -> None:
    _set_free_queue_slots(radio, 0)
    await settle()
    waiting = await _start_waiting_text(interface, "1", channel_index=0)
    interface._connected_node_channels[0].role = channel_pb2.Channel.Role.DISABLED
    _set_free_queue_slots(radio, 16)

    with pytest.raises(ValueError, match="Channel #0 changed"):
        await asyncio.wait_for(waiting, timeout=5)
    assert radio.texts == []


@pytest.mark.parametrize(("settings", "sent"), [(FAMILY, [b"1"]), (PUBLIC, [])], ids=["same", "other"])
async def test_a_text_started_during_a_restart_is_only_sent_on_the_same_channel(
    radio: TimedRadio, interface: MeshInterface, settings: Any, sent: list[bytes]
) -> None:
    interface._connected_node_ready.clear()
    waiting = await _start_waiting_text(interface, "1", channel_index=0)
    interface._connected_node_channels[0].settings.CopyFrom(settings)
    interface._connected_node_ready.set()
    async with interface._identity_confirmation:
        interface._identity_confirmation.notify_all()
    await asyncio.wait([waiting], timeout=5)

    assert radio.texts == sent
    assert isinstance(waiting.exception(), ValueError) is (not sent)


async def test_a_refused_text_does_not_hold_up_the_next(
    monkeypatch: pytest.MonkeyPatch, radio: TimedRadio, interface: MeshInterface
) -> None:
    monkeypatch.setattr(connection, "TEXT_MESSAGE_INTERVAL", 60)
    _set_free_queue_slots(radio, 0)
    await settle()
    refused = await _start_waiting_text(interface, "1", channel_index=0)
    interface._connected_node_channels[0].settings.CopyFrom(PUBLIC)
    _set_free_queue_slots(radio, 16)
    with pytest.raises(ValueError, match="Channel #0 changed"):
        await asyncio.wait_for(refused, timeout=5)

    await asyncio.wait_for(interface.send_text_message("2"), timeout=5)

    assert radio.texts == [b"2"]


@pytest.mark.parametrize("is_changed", [False, True])
async def test_a_text_started_before_the_channels_are_known_keeps_the_first_channel(
    radio: TimedRadio, interface: MeshInterface, *, is_changed: bool
) -> None:
    channels = interface._connected_node_channels
    interface._connected_node_ready.clear()
    interface._connected_node_channels = []
    waiting = await _start_waiting_text(interface, "1", channel_index=0)
    _set_free_queue_slots(radio, 0)
    await settle()
    interface._connected_node_channels = channels
    interface._connected_node_ready.set()
    async with interface._identity_confirmation:
        interface._identity_confirmation.notify_all()
    await settle()
    if is_changed:
        channels[0].settings.CopyFrom(PUBLIC)
    _set_free_queue_slots(radio, 16)
    await asyncio.wait([waiting], timeout=5)

    assert radio.texts == ([] if is_changed else [b"1"])
    assert isinstance(waiting.exception(), ValueError) is is_changed


async def test_a_text_the_radio_did_not_take_does_not_hold_up_the_next(
    monkeypatch: pytest.MonkeyPatch, radio: TimedRadio, interface: MeshInterface
) -> None:
    monkeypatch.setattr(connection, "TEXT_MESSAGE_INTERVAL", 60)

    async def fail(_packet: bytes) -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr(radio, "_send_packet", fail)
        with pytest.raises(MeshtasticError):
            await interface.send_text_message("1")

    await asyncio.wait_for(interface.send_text_message("2"), timeout=5)

    assert radio.texts == [b"2"]


async def _hold_write(monkeypatch: pytest.MonkeyPatch, radio: TimedRadio, held: bytes) -> asyncio.Event:
    """Keep the write of a packet with the given payload going until the returned event is set."""
    send_packet = radio._send_packet
    release = asyncio.Event()

    async def _send_packet(packet: bytes) -> bool:
        if mesh_pb2.ToRadio.FromString(packet).packet.decoded.payload == held:
            await release.wait()
        return await send_packet(packet)

    monkeypatch.setattr(radio, "_send_packet", _send_packet)
    return release


async def test_a_text_that_waited_for_another_write_keeps_the_gap(
    monkeypatch: pytest.MonkeyPatch, radio: TimedRadio, interface: MeshInterface
) -> None:
    release = await _hold_write(monkeypatch, radio, b"1")
    forwarded = asyncio.create_task(_forward_text(interface, b"1"))
    await settle()
    waiting = await _start_waiting_text(interface, "2")
    release.set()
    await asyncio.wait_for(asyncio.gather(forwarded, waiting), timeout=5)

    assert radio.texts == [b"1", b"2"]
    assert radio.sent_at[1] - radio.sent_at[0] >= INTERVAL * 0.9


async def test_a_text_that_waited_for_another_write_is_not_sent_on_another_channel(
    monkeypatch: pytest.MonkeyPatch, radio: TimedRadio, interface: MeshInterface
) -> None:
    release = await _hold_write(monkeypatch, radio, b"other")
    other = asyncio.create_task(radio.send_mesh_packet(5, b"other"))
    await settle()
    waiting = await _start_waiting_text(interface, "secret", channel_index=0)
    interface._connected_node_channels[0].settings.CopyFrom(PUBLIC)
    release.set()

    with pytest.raises(ValueError, match="Channel #0 changed"):
        await asyncio.wait_for(waiting, timeout=5)
    await other
    assert radio.texts == [b"other"]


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


@pytest.mark.parametrize(
    ("key", "new_primary", "new_key", "sent"),
    [
        (b"", FAMILY_WITH_A_NEW_KEY, b"", False),
        (b"", FAMILY, FAMILY.psk, True),
        (OWN_KEY, FAMILY_WITH_A_NEW_KEY, OWN_KEY, True),
    ],
    ids=["other-inherited-key", "same-key-stored", "own-key"],
)
async def test_a_text_waiting_during_a_reconnect_is_only_sent_with_the_same_key(
    radio: TimedRadio, key: bytes, new_primary: Any, new_key: bytes, *, sent: bool
) -> None:
    radio.secondary = channel_pb2.ChannelSettings(name="hikers", psk=key)
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await interface.send_text_message("1", channel_index=1)
        waiting = await _start_waiting_text(interface, "2", channel_index=1)
        radio.settings = new_primary
        radio.secondary = channel_pb2.ChannelSettings(name="hikers", psk=new_key)
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await asyncio.wait([waiting], timeout=5)

        assert radio.texts == ([b"1", b"2"] if sent else [b"1"])
        assert isinstance(waiting.exception(), ValueError) is (not sent)
    finally:
        await interface.stop()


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

    async def send_text_message(*_args: Any, **_kwargs: Any) -> Any:
        async with turn:
            await asyncio.sleep(INTERVAL)
        return SimpleNamespace(app_payload=None)

    monkeypatch.setattr(api, "TEXT_MESSAGE_INTERVAL", INTERVAL, raising=False)
    monkeypatch.setattr(api, "SEND_TEXT_TIMEOUT", INTERVAL * 2, raising=False)
    monkeypatch.setattr(api, "CHAT_ACK_TIMEOUT", INTERVAL * 2)
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(send_text_message=send_text_message, generate_packet_id=lambda: 1)

    results = await asyncio.gather(*(client.send_text(str(n), want_ack=want_ack) for n in range(6)))

    assert results == [True] * 6


async def test_a_text_that_is_sent_does_not_give_the_next_one_more_time(monkeypatch: pytest.MonkeyPatch) -> None:
    async def send_text_message(*_args: Any, on_message_sent: Any, **_kwargs: Any) -> None:
        await on_message_sent(Packet(mesh_pb2.ToRadio()))
        await asyncio.Event().wait()

    monkeypatch.setattr(api, "TEXT_MESSAGE_INTERVAL", 60)
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(send_text_message=send_text_message)
    unacknowledged = asyncio.create_task(client.send_text_with_ack("1", PEER_NUM, ack_timeout=60))
    await settle()

    assert await asyncio.wait_for(client.send_text_with_ack("2", PEER_NUM, ack_timeout=0.05), 5) == (None, None)
    await _cancel(unacknowledged)


async def test_the_time_for_the_acknowledgement_starts_when_the_text_is_sent() -> None:
    async def send_text_message(*_args: Any, on_message_sent: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(INTERVAL * 0.7)
        await on_message_sent(Packet(mesh_pb2.ToRadio()))
        await asyncio.sleep(INTERVAL * 0.7)
        return SimpleNamespace(app_payload=None, from_id=PEER_NUM)

    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(send_text_message=send_text_message)

    assert await client.send_text_with_ack("1", PEER_NUM, ack_timeout=INTERVAL) == (PEER_NUM, "NONE")
