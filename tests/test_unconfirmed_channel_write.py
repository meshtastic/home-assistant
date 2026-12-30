# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A channel change without a confirmation is read back, and no text goes out on the channel until it is known."""

from __future__ import annotations

import asyncio
import datetime as dt
from typing import TYPE_CHECKING

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.connection.errors import ClientApiConnectionInterruptedError
from custom_components.meshtastic.aiomeshtastic.errors import (
    MeshInterfaceRequestError,
    MeshRoutingError,
    MeshtasticError,
)
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, channel_pb2, mesh_pb2, portnums_pb2

from .conftest import GATEWAY_NUM, PEER_NUM
from .test_interface_reboot import FakeRadio, settle

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from google.protobuf.message import Message

Role = channel_pb2.Channel.Role
ACK_TIMEOUT = 0.2


def _channel(index: int, name: str, psk: bytes, *, precision: int = 0, **settings: bool) -> channel_pb2.Channel:
    module_settings = channel_pb2.ModuleSettings(position_precision=precision)
    return channel_pb2.Channel(
        index=index,
        role=Role.SECONDARY if index else Role.PRIMARY,
        settings=channel_pb2.ChannelSettings(name=name, psk=psk, module_settings=module_settings, **settings),
    )


PRIMARY = _channel(0, "main", b"\x01")
FAMILY = _channel(1, "family", b"f" * 32)
OPEN = _channel(1, "open", b"\x01")
FAMILY_WITH_UPLINK = _channel(1, "family", b"f" * 32, uplink_enabled=True)
HIKERS = _channel(2, "hikers", b"h" * 32)
DEFAULT_PSK = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
KEYLESS = _channel(2, "hikers", b"")


class SlotRadio(FakeRadio):
    """Radio that stores the channels written to it, and can lose a write or its answers."""

    def __init__(self) -> None:
        super().__init__()
        self.slots = {channel.index: channel for channel in (PRIMARY, FAMILY, HIKERS)}
        self.loses_writes = False
        self.confirms_writes = True
        self.refuses_writes = False
        self.answers_reads = True
        self.breaks_on_write = False
        self.breaks_on_read = False
        self.streams_old_channels = False
        self.stores_as: channel_pb2.Channel | None = None
        self.writes: list[mesh_pb2.MeshPacket] = []
        self.wrote = asyncio.Event()
        self.asked = asyncio.Event()
        self.unanswered: asyncio.Queue[mesh_pb2.MeshPacket] = asyncio.Queue()
        self.texts: list[bytes] = []

    async def _send_packet(self, packet: bytes) -> bool:
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if to_radio.HasField("want_config_id"):
            self.receive(mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM)))
            stored = {**self.slots, FAMILY.index: FAMILY} if self.streams_old_channels else self.slots
            for channel in stored.values():
                self.receive(mesh_pb2.FromRadio(channel=channel))
        if not to_radio.HasField("packet"):
            return await super()._send_packet(packet)
        sent = to_radio.packet
        if sent.decoded.portnum == portnums_pb2.PortNum.TEXT_MESSAGE_APP:
            self.texts.append(sent.decoded.payload)
            if sent.want_ack:
                self.confirm(sent)
        elif sent.decoded.portnum == portnums_pb2.PortNum.ADMIN_APP:
            self._handle_admin(sent, admin_pb2.AdminMessage.FromString(sent.decoded.payload))
        return True

    def _handle_admin(self, request: mesh_pb2.MeshPacket, admin: admin_pb2.AdminMessage) -> None:
        variant = admin.WhichOneof("payload_variant")
        if variant == "set_channel":
            self.writes.append(request)
            self.wrote.set()
            if self.refuses_writes:
                self.confirm(request, mesh_pb2.Routing.Error.NOT_AUTHORIZED)
                return
            if not self.loses_writes:
                self.slots[admin.set_channel.index] = self.stores_as or admin.set_channel
            if self.breaks_on_write:
                self._connected = False
                raise ClientApiConnectionInterruptedError
            if self.confirms_writes:
                self.confirm(request)
        elif variant == "get_channel_request":
            self.asked.set()
            if self.breaks_on_read:
                self.breaks_on_read = False
                self._connected = False
                raise ClientApiConnectionInterruptedError
            if not self.answers_reads:
                self.unanswered.put_nowait(request)
                return
            self.answer_read(request, self.slots[admin.get_channel_request - 1])

    def answer_read(self, request: mesh_pb2.MeshPacket, channel: channel_pb2.Channel) -> None:
        self.confirm(request)
        response = admin_pb2.AdminMessage(get_channel_response=channel)
        self._answer(request, portnums_pb2.PortNum.ADMIN_APP, response)

    def confirm(
        self,
        request: mesh_pb2.MeshPacket,
        error: mesh_pb2.Routing.Error.ValueType = mesh_pb2.Routing.Error.NONE,
    ) -> None:
        self._answer(request, portnums_pb2.PortNum.ROUTING_APP, mesh_pb2.Routing(error_reason=error))

    def _answer(self, request: mesh_pb2.MeshPacket, port: portnums_pb2.PortNum.ValueType, message: Message) -> None:
        answer = mesh_pb2.FromRadio()
        setattr(answer.packet, "from", GATEWAY_NUM)
        answer.packet.decoded.portnum = port
        answer.packet.decoded.payload = message.SerializeToString()
        answer.packet.decoded.request_id = request.id
        self.receive(answer)


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module, "_CHANNEL_READ_TIMEOUT_S", ACK_TIMEOUT, raising=False)
    monkeypatch.setattr(interface_module, "_CHANNEL_READ_RETRY_S", ACK_TIMEOUT / 10, raising=False)


@pytest.fixture
async def radio() -> SlotRadio:
    return SlotRadio()


@pytest.fixture
async def interface(radio: SlotRadio) -> AsyncIterator[MeshInterface]:
    interface = MeshInterface(
        connection=radio,
        no_nodes=True,
        enable_mqtt_proxy=False,
        acknowledgement_timeout=dt.timedelta(seconds=ACK_TIMEOUT),
    )
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    yield interface
    await interface.stop()


def _known(interface: MeshInterface, index: int = 1) -> channel_pb2.Channel:
    return next(channel for channel in interface.connected_node_channels() or [] if channel.index == index)


async def _start_write(radio: SlotRadio, interface: MeshInterface, channel: channel_pb2.Channel) -> asyncio.Task[None]:
    write = asyncio.create_task(interface.write_channel(channel))
    await asyncio.wait_for(radio.wrote.wait(), timeout=5)
    return write


async def test_a_change_whose_confirmation_got_lost_succeeds(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.confirms_writes = False

    await interface.write_channel(OPEN)

    assert _known(interface) == OPEN


async def test_a_change_that_got_lost_fails_and_the_channel_stays(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.confirms_writes = False
    radio.loses_writes = True

    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await interface.write_channel(OPEN)

    assert _known(interface) == FAMILY
    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


@pytest.mark.parametrize(
    ("requested", "stored"),
    [
        pytest.param(_channel(1, "Default", b"n" * 32), _channel(1, "", b"n" * 32), id="name"),
        pytest.param(
            _channel(1, "open", b"\x01", precision=32), _channel(1, "open", b"\x01", precision=15), id="precision"
        ),
        pytest.param(
            _channel(1, "open", DEFAULT_PSK, precision=32),
            _channel(1, "open", DEFAULT_PSK, precision=15),
            id="precision-full-default-key",
        ),
        pytest.param(
            _channel(1, "open", b"", precision=32), _channel(1, "open", b"", precision=15), id="precision-inherited-key"
        ),
        pytest.param(_channel(1, "open", b"\x00", use_aead=True), _channel(1, "open", b"\x00"), id="aead-without-key"),
    ],
)
async def test_a_change_that_the_firmware_stores_differently_succeeds(
    radio: SlotRadio, interface: MeshInterface, requested: channel_pb2.Channel, stored: channel_pb2.Channel
) -> None:
    radio.confirms_writes = False
    radio.stores_as = stored

    await interface.write_channel(requested)

    assert _known(interface) == stored


async def test_a_channel_report_right_after_the_read_back_does_not_fail_the_change(
    radio: SlotRadio, interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio.confirms_writes = False
    radio.stores_as = _channel(1, "open", b"\x01", precision=15)
    request_channel = interface.request_channel

    async def read_then_report(index: int, **kwargs: float) -> channel_pb2.Channel:
        channel = await request_channel(index, **kwargs)
        interface._store_connected_node_channel(FAMILY)
        return channel

    monkeypatch.setattr(interface, "request_channel", read_then_report)

    await interface.write_channel(_channel(1, "open", b"\x01", precision=32))


@pytest.mark.parametrize(
    ("requested", "stored"),
    [
        pytest.param(_channel(1, "Default", b"n" * 32), _channel(1, "", b"o" * 32), id="other-key"),
        pytest.param(_channel(1, "Default", b"n" * 32), _channel(1, "other", b"n" * 32), id="other-name"),
        pytest.param(_channel(1, "open", b"n" * 32), _channel(1, "", b"n" * 32), id="name-missing"),
        pytest.param(_channel(1, "open", b"n" * 32), _channel(1, "open", b""), id="key-missing"),
        pytest.param(
            _channel(1, "open", b"\x01", precision=32), _channel(1, "open", b"\x01", precision=10), id="other-precision"
        ),
        pytest.param(
            _channel(1, "open", b"n" * 32, precision=32),
            _channel(1, "open", b"n" * 32, precision=15),
            id="precision-private-key",
        ),
        pytest.param(_channel(1, "open", b"n" * 32, use_aead=True), _channel(1, "open", b"n" * 32), id="aead-missing"),
        pytest.param(
            _channel(1, "open", b"", use_aead=True), _channel(1, "open", b""), id="aead-missing-inherited-key"
        ),
    ],
)
async def test_an_unconfirmed_change_fails_when_the_slot_holds_another_channel(
    radio: SlotRadio, interface: MeshInterface, requested: channel_pb2.Channel, stored: channel_pb2.Channel
) -> None:
    radio.confirms_writes = False
    radio.stores_as = stored

    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await interface.write_channel(requested)

    assert _known(interface) == stored


async def test_a_lost_change_of_the_precision_fails(radio: SlotRadio, interface: MeshInterface) -> None:
    before = _channel(1, "open", b"\x01", precision=15)
    await interface.write_channel(before)
    radio.confirms_writes = False
    radio.loses_writes = True

    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await interface.write_channel(_channel(1, "open", b"\x01", precision=32))

    assert _known(interface) == before


async def test_a_refused_change_is_not_read_back(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.refuses_writes = True
    radio.answers_reads = False

    with pytest.raises(MeshRoutingError, match="NOT_AUTHORIZED"):
        await interface.write_channel(OPEN)

    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]
    assert radio.connects == 1


@pytest.mark.parametrize("is_confirmed", [True, False], ids=["confirmed", "confirmation-lost"])
async def test_a_text_for_a_channel_being_replaced_is_not_sent(
    radio: SlotRadio, interface: MeshInterface, *, is_confirmed: bool
) -> None:
    radio.confirms_writes = is_confirmed
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))

    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)
    await write
    assert radio.texts == []


async def test_a_text_that_waits_for_its_turn_is_not_sent_on_a_channel_being_replaced(
    radio: SlotRadio, interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.meshtastic.aiomeshtastic.connection.TEXT_MESSAGE_INTERVAL", 0.05)
    radio.confirms_writes = False
    await interface.send_text_message("first", channel_index=2)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    await settle()
    write = await _start_write(radio, interface, OPEN)

    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)
    await write
    assert radio.texts == [b"first"]


@pytest.mark.parametrize("want_ack", [False, True], ids=["no-ack", "ack"])
@pytest.mark.parametrize("is_lost", [True, False], ids=["lost", "applied"])
async def test_a_text_that_waits_for_space_in_the_radio_waits_for_a_change_too(
    radio: SlotRadio, interface: MeshInterface, *, is_lost: bool, want_ack: bool
) -> None:
    radio.confirms_writes = False
    radio.loses_writes = is_lost
    radio._queue_status = mesh_pb2.QueueStatus(free=0, maxlen=16)
    text = asyncio.create_task(interface.send_text_message("hello", channel_index=1, want_ack=want_ack))
    await settle()
    write = asyncio.create_task(interface.write_channel(OPEN))
    await settle()
    assert not radio.wrote.is_set()
    radio.receive(mesh_pb2.FromRadio(queueStatus=mesh_pb2.QueueStatus(free=16, maxlen=16)))
    await asyncio.wait_for(radio.wrote.wait(), timeout=5)
    await settle()
    assert radio.texts == []

    [saved] = await asyncio.gather(write, return_exceptions=True)
    if is_lost:
        assert isinstance(saved, MeshInterfaceRequestError)
        await asyncio.wait_for(text, timeout=5)
        assert radio.texts == [b"hello"]
    else:
        assert saved == OPEN
        with pytest.raises(ValueError, match="Channel #1 changed"):
            await asyncio.wait_for(text, timeout=5)
        assert radio.texts == []


async def test_a_text_waits_for_a_lost_change_and_is_sent(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.confirms_writes = False
    radio.loses_writes = True
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("hello", channel_index=1))
    await asyncio.sleep(ACK_TIMEOUT / 2)
    assert radio.texts == []

    with pytest.raises(MeshInterfaceRequestError):
        await write
    await asyncio.wait_for(text, timeout=5)
    assert radio.texts == [b"hello"]


@pytest.mark.parametrize(
    ("written", "target"),
    [
        (OPEN, {"channel_index": 2}),
        (OPEN, {"destination": PEER_NUM}),
        (FAMILY_WITH_UPLINK, {"channel_index": 1}),
    ],
    ids=["other-channel", "direct", "other-option"],
)
async def test_a_text_that_the_change_does_not_affect_does_not_wait(
    radio: SlotRadio, interface: MeshInterface, written: channel_pb2.Channel, target: dict[str, int]
) -> None:
    radio.confirms_writes = False
    write = await _start_write(radio, interface, written)

    await asyncio.wait_for(interface.send_text_message("hello", **target), timeout=ACK_TIMEOUT / 2)

    assert radio.texts == [b"hello"]
    assert not write.done()
    await write


async def test_a_text_on_a_channel_without_a_key_waits_for_the_key_of_the_primary_channel(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    await interface.write_channel(KEYLESS)
    radio.wrote.clear()
    radio.confirms_writes = False
    write = await _start_write(radio, interface, _channel(0, "main", b"n" * 32))

    with pytest.raises(ValueError, match="Channel #2 changed"):
        await asyncio.wait_for(interface.send_text_message("secret", channel_index=2), timeout=5)
    await write
    assert radio.texts == []


async def _reads(radio: SlotRadio, count: int) -> None:
    async with asyncio.timeout(5):
        for _ in range(count):
            await radio.unanswered.get()


async def test_a_text_waits_until_the_radio_answers_a_read_of_the_channel(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.confirms_writes = radio.answers_reads = False
    radio.streams_old_channels = True
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))

    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await write
    await _reads(radio, 4)
    assert radio.texts == []
    assert not text.done()

    radio.answers_reads = True
    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)
    assert _known(interface) == OPEN
    assert radio.texts == []


async def test_reading_a_channel_back_keeps_a_working_connection(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.confirms_writes = radio.answers_reads = False
    write = await _start_write(radio, interface, OPEN)

    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await write
    await _reads(radio, 4)

    assert radio.connects == 1


@pytest.mark.parametrize("is_read_back", [False, True], ids=["unconfirmed", "read-back"])
async def test_stopping_fails_a_text_that_waits_for_a_change(
    radio: SlotRadio, interface: MeshInterface, *, is_read_back: bool
) -> None:
    radio.confirms_writes = radio.answers_reads = False
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    if is_read_back:
        await _reads(radio, 1)
    await settle()

    await interface.stop()

    with pytest.raises(MeshtasticError):
        await asyncio.wait_for(text, timeout=1)
    with pytest.raises(MeshtasticError):
        await asyncio.wait_for(write, timeout=5)
    assert radio.texts == []


async def test_stopping_does_not_send_a_text_that_waits_for_space_in_the_radio(
    radio: SlotRadio, interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    radio.confirms_writes = False
    radio._queue_status = mesh_pb2.QueueStatus(free=0, maxlen=16)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    await settle()
    radio._queue_status = mesh_pb2.QueueStatus(free=1, maxlen=16)
    write = await _start_write(radio, interface, OPEN)
    assert not text.done()
    send_disconnect = radio.send_disconnect

    async def make_space_and_disconnect() -> bool:
        await radio._update_queue_status(
            mesh_pb2.FromRadio(queueStatus=mesh_pb2.QueueStatus(free=16, maxlen=16)),
        )
        await settle()
        return await send_disconnect()

    monkeypatch.setattr(radio, "send_disconnect", make_space_and_disconnect)
    await interface.stop()

    with pytest.raises(MeshtasticError):
        await asyncio.wait_for(text, timeout=5)
    with pytest.raises(MeshtasticError):
        await asyncio.wait_for(write, timeout=5)
    assert radio.texts == []


async def test_a_change_during_which_the_connection_broke_is_read_back(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.breaks_on_write = True

    await interface.write_channel(OPEN)

    assert _known(interface) == OPEN


async def test_a_reconnect_that_still_reports_the_old_channel_does_not_settle_a_change(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.breaks_on_write = True
    radio.streams_old_channels = True
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))

    await write
    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)

    assert _known(interface) == OPEN
    assert radio.texts == []


async def test_texts_are_sent_again_after_a_restart_during_a_change(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.confirms_writes = False
    write = await _start_write(radio, interface, OPEN)

    await interface.stop()
    with pytest.raises(MeshtasticError):
        await asyncio.wait_for(write, timeout=5)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)

    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert _known(interface) == OPEN
    assert radio.texts == [b"hello"]


async def test_a_cancelled_change_is_read_back(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.confirms_writes = False
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    await settle()
    write.cancel()

    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)

    assert _known(interface) == OPEN
    assert radio.texts == []


async def test_a_change_cancelled_while_it_is_read_back_holds_texts_until_it_is_known(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.confirms_writes = False
    radio.answers_reads = False
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    await asyncio.wait_for(radio.asked.wait(), timeout=5)
    write.cancel()

    with pytest.raises(asyncio.CancelledError):
        await write
    assert not text.done()
    radio.answers_reads = True
    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)

    assert _known(interface) == OPEN
    assert radio.texts == []


async def test_stopping_while_a_change_is_read_back_fails_the_change(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.confirms_writes = False
    radio.answers_reads = False
    write = await _start_write(radio, interface, OPEN)
    await asyncio.wait_for(radio.asked.wait(), timeout=5)

    await interface.stop()

    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await asyncio.wait_for(write, timeout=5)


async def test_stopping_while_a_change_waits_for_its_confirmation_fails_the_change(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.confirms_writes = False
    write = await _start_write(radio, interface, OPEN)

    await interface.stop()

    with pytest.raises(MeshtasticError):
        await asyncio.wait_for(write, timeout=5)


@pytest.mark.parametrize("is_answered", [True, False], ids=["late-answer", "no-answer"])
async def test_the_read_back_of_an_earlier_change_does_not_settle_a_newer_one(
    radio: SlotRadio, interface: MeshInterface, *, is_answered: bool
) -> None:
    radio.confirms_writes = radio.answers_reads = False
    radio.loses_writes = True
    with pytest.raises(MeshInterfaceRequestError):
        await interface.write_channel(OPEN)
    async with asyncio.timeout(5):
        await radio.unanswered.get()
        second_read = await radio.unanswered.get()

    radio.loses_writes = False
    radio.wrote.clear()
    interface._ack_timeout = 5 * ACK_TIMEOUT
    write = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    if is_answered:
        radio.answer_read(second_read, FAMILY)
    await asyncio.sleep(3 * ACK_TIMEOUT)
    assert radio.texts == []
    assert not text.done()

    radio.answers_reads = True
    await asyncio.wait_for(write, timeout=5)
    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)
    assert radio.texts == []


@pytest.mark.parametrize(
    "answer", [mesh_pb2.Routing.Error.NONE, mesh_pb2.Routing.Error.NOT_AUTHORIZED], ids=["confirmed", "refused"]
)
async def test_the_answer_to_an_earlier_change_does_not_settle_a_newer_one(
    radio: SlotRadio, interface: MeshInterface, answer: mesh_pb2.Routing.Error.ValueType
) -> None:
    interface._ack_timeout = 25 * ACK_TIMEOUT
    radio.confirms_writes = False
    earlier = await _start_write(radio, interface, FAMILY_WITH_UPLINK)
    radio.wrote.clear()
    newer = await _start_write(radio, interface, OPEN)
    text = asyncio.create_task(interface.send_text_message("secret", channel_index=1))

    radio.confirm(radio.writes[0], answer)
    await asyncio.wait([earlier], timeout=5)
    await settle()
    assert radio.texts == []
    assert not text.done()

    radio.confirm(radio.writes[1])
    await asyncio.wait_for(newer, timeout=5)
    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(text, timeout=5)
    await asyncio.gather(earlier, return_exceptions=True)
    assert radio.texts == []
    assert _known(interface) == OPEN


async def test_a_superseded_change_is_not_reported_as_saved(radio: SlotRadio, interface: MeshInterface) -> None:
    """A newer change replacing the slot leaves the earlier one unverified, not saved."""
    interface._ack_timeout = 25 * ACK_TIMEOUT
    radio.confirms_writes = False
    earlier = await _start_write(radio, interface, FAMILY_WITH_UPLINK)
    radio.wrote.clear()
    newer = await _start_write(radio, interface, OPEN)

    radio.confirm(radio.writes[0])
    with pytest.raises(MeshInterfaceRequestError, match="superseded"):
        await asyncio.wait_for(earlier, timeout=5)
    assert not newer.done()

    radio.confirm(radio.writes[1])
    await asyncio.wait_for(newer, timeout=5)
    assert _known(interface) == OPEN


async def test_a_refused_newer_change_does_not_release_an_unconfirmed_earlier_one(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    """The earlier change may already be on the radio, so its slot stays blocked until a read confirms it."""
    interface._response_timeout = ACK_TIMEOUT
    radio.answers_reads = False
    earlier = await _start_write(radio, interface, OPEN)
    await asyncio.wait_for(radio.asked.wait(), timeout=5)

    radio.refuses_writes = True
    with pytest.raises(MeshRoutingError, match="NOT_AUTHORIZED"):
        await interface.write_channel(_channel(1, "other", b"o" * 32))
    with pytest.raises(MeshInterfaceRequestError):
        await asyncio.wait_for(earlier, timeout=5)

    with pytest.raises(ValueError, match="not confirmed"):
        await asyncio.wait_for(interface.send_text_message("secret", channel_index=1), timeout=5)
    assert radio.texts == []

    radio.answers_reads = True
    await interface.request_channel(1)
    assert _known(interface) == OPEN
    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


async def test_a_read_back_after_a_refused_newer_change_confirms_the_earlier_one(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.answers_reads = False
    earlier = await _start_write(radio, interface, OPEN)
    await asyncio.wait_for(radio.asked.wait(), timeout=5)
    read = await radio.unanswered.get()

    radio.refuses_writes = True
    with pytest.raises(MeshRoutingError, match="NOT_AUTHORIZED"):
        await interface.write_channel(_channel(1, "other", b"o" * 32))
    radio.answer_read(read, OPEN)

    assert await asyncio.wait_for(earlier, timeout=5) == OPEN
    assert _known(interface) == OPEN
    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


async def test_a_failed_read_back_after_a_newer_change_confirmed_does_not_block_the_slot(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    interface._response_timeout = 5 * ACK_TIMEOUT
    radio.answers_reads = False
    earlier = await _start_write(radio, interface, OPEN)
    await asyncio.wait_for(radio.asked.wait(), timeout=5)

    radio.answers_reads = True
    await interface.write_channel(_channel(1, "other", b"o" * 32))
    with pytest.raises(MeshInterfaceRequestError):
        await asyncio.wait_for(earlier, timeout=5)

    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


async def test_an_earlier_change_that_times_out_does_not_settle_a_newer_one(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.confirms_writes = False
    earlier = await _start_write(radio, interface, FAMILY_WITH_UPLINK)
    interface._ack_timeout = 25 * ACK_TIMEOUT
    radio.wrote.clear()
    newer = await _start_write(radio, interface, OPEN)

    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await asyncio.wait_for(earlier, timeout=5)
    assert not radio.asked.is_set()
    assert not newer.done()

    radio.confirm(radio.writes[1])
    await asyncio.wait_for(newer, timeout=5)
    assert _known(interface) == OPEN


async def test_a_change_held_by_a_reconnect_still_holds_texts(radio: SlotRadio, interface: MeshInterface) -> None:
    radio.confirms_writes = False
    reconnect = asyncio.create_task(interface._reconnect_while_running(force=True))
    await settle()
    write = asyncio.create_task(interface.write_channel(OPEN))
    await asyncio.wait_for(reconnect, timeout=5)
    await asyncio.wait_for(radio.wrote.wait(), timeout=5)

    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(interface.send_text_message("secret", channel_index=1), timeout=5)
    await write
    assert radio.texts == []


async def _send_once_confirmed(interface: MeshInterface, text: str) -> None:
    async with asyncio.timeout(5):
        while True:
            try:
                await interface.send_text_message(text, channel_index=1)
            except ValueError:
                await asyncio.sleep(ACK_TIMEOUT / 10)
            else:
                return


async def test_a_confirmed_change_whose_read_back_got_lost_succeeds(radio: SlotRadio, interface: MeshInterface) -> None:
    interface._response_timeout = ACK_TIMEOUT
    radio.answers_reads = False
    write = await _start_write(radio, interface, OPEN)
    await asyncio.wait_for(radio.asked.wait(), timeout=5)
    radio.answers_reads = True

    assert await asyncio.wait_for(write, timeout=5) == OPEN
    assert _known(interface) == OPEN
    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


async def test_a_confirmed_change_succeeds_when_the_connection_breaks_before_it_is_read_back(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.breaks_on_read = True

    assert await asyncio.wait_for(interface.write_channel(OPEN), timeout=5) == OPEN

    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


async def test_a_confirmed_change_is_read_back_until_the_radio_answers(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    interface._response_timeout = ACK_TIMEOUT
    radio.answers_reads = False
    with pytest.raises(MeshInterfaceRequestError):
        await asyncio.wait_for(interface.write_channel(OPEN), timeout=5)
    secret = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    await asyncio.sleep(ACK_TIMEOUT)
    assert radio.texts == []

    radio.answers_reads = True
    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(secret, timeout=5)
    assert _known(interface) == OPEN
    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


async def test_a_confirmed_change_cancelled_during_its_read_back_is_still_read(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.answers_reads = False
    write = await _start_write(radio, interface, OPEN)
    await asyncio.wait_for(radio.asked.wait(), timeout=5)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write

    secret = asyncio.create_task(interface.send_text_message("secret", channel_index=1))
    await settle()
    assert not secret.done()

    radio.answers_reads = True
    with pytest.raises(ValueError, match="Channel #1 changed"):
        await asyncio.wait_for(secret, timeout=5)
    assert _known(interface) == OPEN
    assert radio.texts == []


async def test_a_confirmed_change_does_not_wait_for_a_long_reconnect(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.confirms_writes = False
    write = await _start_write(radio, interface, OPEN)
    interface._set_reconnect_active(active=True)
    radio.confirm(radio.writes[0])

    done, _ = await asyncio.wait([write], timeout=10 * ACK_TIMEOUT)
    interface._set_reconnect_active(active=False)
    await interface._pulse_identity_confirmation()
    assert done
    with pytest.raises(MeshInterfaceRequestError, match="Channel 1 could not be read back"):
        await write

    await _send_once_confirmed(interface, "hello")
    assert _known(interface) == OPEN
    assert radio.texts == [b"hello"]


async def _block_and_restart(radio: SlotRadio, interface: MeshInterface) -> None:
    interface._response_timeout = ACK_TIMEOUT
    radio.answers_reads = False
    with pytest.raises(MeshInterfaceRequestError):
        await asyncio.wait_for(interface.write_channel(OPEN), timeout=5)
    await interface.stop()
    while not radio.unanswered.empty():
        radio.unanswered.get_nowait()
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)


async def test_a_channel_left_unconfirmed_is_read_after_a_restart(radio: SlotRadio, interface: MeshInterface) -> None:
    await _block_and_restart(radio, interface)
    with pytest.raises(ValueError, match="not confirmed"):
        await asyncio.wait_for(interface.send_text_message("secret", channel_index=1), timeout=5)

    radio.answers_reads = True
    await _send_once_confirmed(interface, "hello")

    assert _known(interface) == OPEN
    assert radio.texts == [b"hello"]


async def test_reading_an_unconfirmed_channel_does_not_settle_a_newer_change(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.streams_old_channels = True
    await _block_and_restart(radio, interface)
    read = await asyncio.wait_for(radio.unanswered.get(), timeout=5)
    interface._ack_timeout = 25 * ACK_TIMEOUT
    radio.confirms_writes = False
    radio.wrote.clear()
    newest = _channel(1, "other", b"o" * 32)
    newer = await _start_write(radio, interface, newest)

    radio.answer_read(read, OPEN)
    await asyncio.sleep(2 * ACK_TIMEOUT)
    assert not newer.done()
    assert _known(interface) == FAMILY
    assert radio.unanswered.empty()

    radio.answers_reads = True
    radio.confirm(radio.writes[-1])
    assert await asyncio.wait_for(newer, timeout=5) == newest
    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert _known(interface) == newest


async def test_an_older_read_answered_after_a_newer_change_was_saved_is_not_kept(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    radio.streams_old_channels = True
    await _block_and_restart(radio, interface)
    read = await asyncio.wait_for(radio.unanswered.get(), timeout=5)
    radio.answers_reads = True
    newest = _channel(1, "other", b"\x01")
    assert await asyncio.wait_for(interface.write_channel(newest), timeout=5) == newest

    radio.answer_read(read, FAMILY)
    await asyncio.wait_for(interface._channel_confirmations[1], timeout=5)

    assert _known(interface) == newest
    await asyncio.wait_for(interface.send_text_message("hello", channel_index=1), timeout=5)
    assert radio.texts == [b"hello"]


async def test_an_earlier_change_is_read_after_a_newer_one_was_refused(
    radio: SlotRadio, interface: MeshInterface
) -> None:
    interface._response_timeout = ACK_TIMEOUT
    radio.answers_reads = False
    earlier = await _start_write(radio, interface, OPEN)
    await asyncio.wait_for(radio.asked.wait(), timeout=5)
    radio.refuses_writes = True
    with pytest.raises(MeshRoutingError, match="NOT_AUTHORIZED"):
        await interface.write_channel(_channel(1, "other", b"o" * 32))
    with pytest.raises(MeshInterfaceRequestError):
        await asyncio.wait_for(earlier, timeout=5)

    radio.answers_reads = True
    await _send_once_confirmed(interface, "hello")

    assert _known(interface) == OPEN
    assert radio.texts == [b"hello"]
