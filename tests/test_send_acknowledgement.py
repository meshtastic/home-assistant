# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""What a sender learns when a message is not acknowledged or not sent."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic import api
from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.errors import MeshtasticError
from custom_components.meshtastic.aiomeshtastic.packet import Packet
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2
from custom_components.meshtastic.api import MeshtasticApiClient, MeshtasticApiClientError, MeshtasticApiNoAckError
from custom_components.meshtastic.const import (
    DOMAIN,
    SERVICE_BROADCAST_CHANNEL_MESSAGE,
    SERVICE_SEND_DIRECT_MESSAGE,
    SERVICE_SEND_TEXT,
)
from custom_components.meshtastic.device_action import async_call_action_from_config
from custom_components.meshtastic.entity import GatewayChannelEntity
from custom_components.meshtastic.notify import MeshtasticChannelNotify, MeshtasticNodeNotify

from .conftest import GATEWAY_NUM, PEER_NUM, FakeClient
from .test_interface_reboot import FakeRadio, node_packet

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant, ServiceCall
    from pytest_homeassistant.common import MockConfigEntry

ALPHA = {"index": 0, "role": "PRIMARY", "settings": {"name": "Alpha", "psk": "AQ=="}}
SENT = SimpleNamespace(mesh_packet=SimpleNamespace(id=1, to=PEER_NUM, channel=0))


def routing_reply(error: mesh_pb2.Routing.Error.ValueType) -> Packet:
    from_radio = mesh_pb2.FromRadio()
    from_radio.packet.decoded.portnum = portnums_pb2.PortNum.ROUTING_APP
    from_radio.packet.decoded.payload = mesh_pb2.Routing(error_reason=error).SerializeToString()
    return Packet(from_radio)


def api_client(**send: Any) -> MeshtasticApiClient:
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(
        send_text_message=AsyncMock(**send), generate_packet_id=lambda: 7, is_write_interrupted=lambda _: False
    )
    return client


async def test_an_acknowledged_text_is_sent() -> None:
    client = api_client(return_value=routing_reply(mesh_pb2.Routing.Error.NONE))

    assert await client.send_text("hi", want_ack=True) is True


@pytest.mark.parametrize(
    ("send", "reason"),
    [
        ({"return_value": routing_reply(mesh_pb2.Routing.Error.MAX_RETRANSMIT)}, "MAX_RETRANSMIT"),
        ({"return_value": None}, "the connection to the radio ended"),
    ],
)
async def test_a_missing_acknowledgement_is_an_error(send: dict[str, Any], reason: str) -> None:
    client = api_client(**send)

    with pytest.raises(MeshtasticApiNoAckError) as error:
        await client.send_text("hi", want_ack=True)

    assert error.value.translation_key == "not_acknowledged"
    assert reason in error.value.translation_placeholders["error"]


async def test_an_acknowledgement_that_never_comes_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hand_over_and_wait(*_args: Any, on_message_sent: Any, **_kwargs: Any) -> None:
        await on_message_sent(SENT)
        await asyncio.Event().wait()

    monkeypatch.setattr(api, "CHAT_ACK_TIMEOUT", 0.05)
    client = api_client(side_effect=hand_over_and_wait)
    client._publish_event_text_message_out = AsyncMock()

    with pytest.raises(MeshtasticApiNoAckError) as error:
        await client.send_text("hi", want_ack=True)

    assert error.value.translation_placeholders["error"] == "nothing arrived within 0.05 seconds"


@pytest.mark.parametrize("want_ack", [False, True])
async def test_the_radio_has_as_long_to_take_a_message_with_or_without_ack(
    monkeypatch: pytest.MonkeyPatch, *, want_ack: bool
) -> None:
    """A message holds up the ones behind it until the radio takes it."""

    async def never_handed_over(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(api, "SEND_TEXT_TIMEOUT", 0.05)
    client = api_client(side_effect=never_handed_over)

    assert await asyncio.wait_for(client.send_text("hi", want_ack=want_ack), timeout=5) is False


async def test_the_time_for_the_acknowledgement_starts_when_the_radio_has_the_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def wait_hand_over_and_wait(*_args: Any, on_message_sent: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(0.2)
        await on_message_sent(SENT)
        await asyncio.sleep(0.2)
        return routing_reply(mesh_pb2.Routing.Error.NONE)

    monkeypatch.setattr(api, "CHAT_ACK_TIMEOUT", 0.3)
    client = api_client(side_effect=wait_hand_over_and_wait)
    client._publish_event_text_message_out = AsyncMock()

    assert await client.send_text("hi", want_ack=True) is True


async def test_a_connection_lost_after_the_message_was_sent_is_a_missing_acknowledgement() -> None:
    async def hand_over_and_fail(*_args: Any, on_message_sent: Any, **_kwargs: Any) -> None:
        await on_message_sent(SENT)
        raise MeshtasticError

    client = api_client(side_effect=hand_over_and_fail)
    client._publish_event_text_message_out = AsyncMock()

    with pytest.raises(MeshtasticApiNoAckError) as error:
        await client.send_text("hi", want_ack=True)

    assert isinstance(error.value.__cause__, MeshtasticError)


async def test_a_connection_lost_before_the_message_was_sent_says_why() -> None:
    client = api_client(side_effect=MeshtasticError("no link"))

    with pytest.raises(MeshtasticApiClientError, match="no link") as error:
        await client.send_text("hi", want_ack=True)

    assert not isinstance(error.value, MeshtasticApiNoAckError)


@pytest.mark.parametrize("want_ack", [True, False])
async def test_a_failed_write_is_not_a_sent_message(*, want_ack: bool) -> None:
    radio = FakeRadio()
    await radio.connect()
    radio._send_packet = AsyncMock(return_value=False)
    on_sent = AsyncMock()

    with pytest.raises(MeshtasticError, match="did not take"):
        await asyncio.wait_for(radio.send_mesh_packet(PEER_NUM, b"hi", ack=want_ack, out_callback=on_sent), timeout=2)

    on_sent.assert_not_awaited()


async def test_a_message_the_radio_never_took_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def wait_for_the_radio(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(api, "SEND_TEXT_TIMEOUT", 0.05)

    assert await api_client(side_effect=wait_for_the_radio).send_text("hi", want_ack=True) is False


def client_with_interrupted_writes(monkeypatch: pytest.MonkeyPatch) -> MeshtasticApiClient:
    interrupted = set()

    async def write_until_cancelled(*_args: Any, packet_id: int, **_kwargs: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            interrupted.add(packet_id)
            raise

    monkeypatch.setattr(api, "CHAT_ACK_TIMEOUT", 0.05)
    monkeypatch.setattr(api, "SEND_TEXT_TIMEOUT", 0.05)
    client = api_client(side_effect=write_until_cancelled)
    client._interface.is_write_interrupted = interrupted.__contains__
    client._interface.connected_node = lambda: {"num": GATEWAY_NUM}
    client._publish_event_text_message_out = AsyncMock()
    return client


@pytest.mark.parametrize("packet_id", [None, 5])
async def test_a_message_the_radio_may_have_taken_is_not_reported_as_unsent(
    monkeypatch: pytest.MonkeyPatch, packet_id: int | None
) -> None:
    """Otherwise a channel's notify entity sends it again through the next gateway."""
    client = client_with_interrupted_writes(monkeypatch)

    with pytest.raises(MeshtasticApiNoAckError):
        await client.send_text("hi", want_ack=True, packet_id=packet_id)

    assert await client.send_text("hi", want_ack=False, packet_id=packet_id) is True


@pytest.mark.parametrize("want_ack", [False, True])
@pytest.mark.parametrize(
    ("destination", "to"),
    [
        ({"destination_id": PEER_NUM}, {"destination_id": PEER_NUM, "channel_index": 0}),
        ({"destination_id": f"!{PEER_NUM:08x}"}, {"destination_id": PEER_NUM, "channel_index": 0}),
        ({"destination_id": None}, {"destination_id": MeshInterface.BROADCAST_NUM, "channel_index": 0}),
        ({"channel_index": 2}, {"destination_id": MeshInterface.BROADCAST_NUM, "channel_index": 2}),
    ],
    ids=["node", "user-id", "default", "channel"],
)
async def test_a_message_the_radio_may_have_taken_is_recorded_once(
    monkeypatch: pytest.MonkeyPatch, destination: dict[str, Any], to: dict[str, int], *, want_ack: bool
) -> None:
    client = client_with_interrupted_writes(monkeypatch)

    with contextlib.suppress(MeshtasticApiNoAckError):
        await client.send_text("hi", want_ack=want_ack, packet_id=5, reply_id=3, **destination)

    client._publish_event_text_message_out.assert_awaited_once_with("hi", 5, **to, reply_id=3, is_reaction=False)


async def test_a_message_the_radio_may_have_taken_counts_as_sent_while_the_gateway_restarts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = client_with_interrupted_writes(monkeypatch)
    del client._publish_event_text_message_out
    client._interface.connected_node = lambda: None

    assert await client.send_text("hi", want_ack=False) is True


OTHER_NUM = 0x33333333
NONE = mesh_pb2.Routing.Error.NONE


class MeshRadio(FakeRadio):
    """Radio on a mesh: it passes on the prepared acknowledgements of a text, each a sender and an error."""

    def __init__(self) -> None:
        super().__init__()
        my_info = mesh_pb2.FromRadio()
        my_info.my_info.my_node_num = GATEWAY_NUM
        self.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), node_packet(PEER_NUM, "Peer")]]
        self.acks: list[tuple[int, mesh_pb2.Routing.Error.ValueType]] = []
        self.answer: bytes | None = None
        self.answer_from = OTHER_NUM

    async def _send_packet(self, packet: bytes) -> bool:
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if not to_radio.HasField("packet"):
            return await super()._send_packet(packet)
        for sender, error in self.acks:
            ack = mesh_pb2.FromRadio()
            setattr(ack.packet, "from", sender)
            ack.packet.decoded.portnum = portnums_pb2.PortNum.ROUTING_APP
            ack.packet.decoded.payload = mesh_pb2.Routing(error_reason=error).SerializeToString()
            ack.packet.decoded.request_id = to_radio.packet.id
            self.receive(ack)
        if self.answer is not None:
            answer = mesh_pb2.FromRadio()
            setattr(answer.packet, "from", self.answer_from)
            answer.packet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
            answer.packet.decoded.payload = self.answer
            answer.packet.decoded.request_id = to_radio.packet.id
            self.receive(answer)
        return True


@pytest.fixture
async def mesh_radio(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MeshRadio]:
    monkeypatch.setattr(api, "CHAT_ACK_TIMEOUT", 0.2)
    radio = MeshRadio()
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), 2)
    radio.client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    radio.client._interface = interface
    radio.client._publish_event_text_message_out = AsyncMock()
    yield radio
    await interface.stop()


@pytest.mark.parametrize("sender", [GATEWAY_NUM, OTHER_NUM])
async def test_a_repeated_direct_message_waits_for_its_recipient(mesh_radio: MeshRadio, sender: int) -> None:
    mesh_radio.acks = [(sender, NONE)]

    with pytest.raises(MeshtasticApiNoAckError) as error:
        await mesh_radio.client.send_text("hi", PEER_NUM, want_ack=True)

    assert "the recipient did not confirm" in error.value.translation_placeholders["error"]


@pytest.mark.parametrize("acks", [[(PEER_NUM, NONE)], [(GATEWAY_NUM, NONE), (PEER_NUM, NONE)]])
async def test_a_direct_message_confirmed_by_its_recipient_is_sent(mesh_radio: MeshRadio, acks: Any) -> None:
    mesh_radio.acks = acks

    assert await mesh_radio.client.send_text("hi", PEER_NUM, want_ack=True) is True


async def test_an_answer_does_not_turn_a_repeat_into_an_acknowledgement(mesh_radio: MeshRadio) -> None:
    mesh_radio.acks = [(GATEWAY_NUM, NONE)]
    mesh_radio.answer = b"auto reply"

    with pytest.raises(MeshtasticApiNoAckError) as error:
        await mesh_radio.client.send_text("hi", PEER_NUM, want_ack=True)

    assert "the recipient did not confirm" in error.value.translation_placeholders["error"]


@pytest.mark.parametrize(
    ("sender", "destination"),
    [
        (OTHER_NUM, {}),
        (PEER_NUM, {"destination_id": PEER_NUM}),
        (OTHER_NUM, {"destination_id": PEER_NUM, "accept_repeat": True}),
    ],
)
async def test_an_answer_is_an_acknowledgement(mesh_radio: MeshRadio, sender: int, destination: dict[str, Any]) -> None:
    """The radio stops repeating a message that was answered and reports no acknowledgement for it."""
    mesh_radio.answer = b"auto reply"
    mesh_radio.answer_from = sender

    assert await mesh_radio.client.send_text("hi", want_ack=True, **destination) is True


async def test_an_answer_in_the_chat_is_an_acknowledgement_by_its_sender(mesh_radio: MeshRadio) -> None:
    mesh_radio.answer = b"auto reply"

    assert await mesh_radio.client.send_text_with_ack("hi", ack_timeout=0.2) == (OTHER_NUM, "NONE")


async def test_an_error_after_a_repeat_ends_the_wait(mesh_radio: MeshRadio) -> None:
    mesh_radio.acks = [(GATEWAY_NUM, NONE), (GATEWAY_NUM, mesh_pb2.Routing.Error.MAX_RETRANSMIT)]

    with pytest.raises(MeshtasticApiNoAckError) as error:
        await mesh_radio.client.send_text("hi", PEER_NUM, want_ack=True)

    assert "MAX_RETRANSMIT" in error.value.translation_placeholders["error"]


async def test_nothing_heard_does_not_claim_a_repeat(mesh_radio: MeshRadio) -> None:
    with pytest.raises(MeshtasticApiNoAckError) as error:
        await mesh_radio.client.send_text("hi", PEER_NUM, want_ack=True)

    assert error.value.translation_placeholders["error"] == "nothing arrived within 0.2 seconds"


@pytest.mark.parametrize("destination", [MeshInterface.BROADCAST_ADDR, MeshInterface.BROADCAST_NUM, GATEWAY_NUM])
async def test_a_message_without_another_recipient_needs_no_other_acknowledgement(
    mesh_radio: MeshRadio, destination: int | str
) -> None:
    mesh_radio.acks = [(GATEWAY_NUM, NONE)]

    assert await mesh_radio.client.send_text("hi", destination, want_ack=True) is True


async def test_a_repeat_is_enough_for_a_sender_that_accepts_it(mesh_radio: MeshRadio) -> None:
    mesh_radio.acks = [(GATEWAY_NUM, NONE)]

    assert await mesh_radio.client.send_text("hi", PEER_NUM, want_ack=True, accept_repeat=True) is True


async def test_mesh_chat_still_learns_of_a_repeat(mesh_radio: MeshRadio) -> None:
    mesh_radio.acks = [(GATEWAY_NUM, NONE), (PEER_NUM, NONE)]

    assert await mesh_radio.client.send_text_with_ack("hi", PEER_NUM) == (GATEWAY_NUM, "NONE")


async def test_a_text_without_ack_only_reports_whether_it_was_sent() -> None:
    assert await api_client(return_value=None).send_text("hi") is True
    assert await api_client(side_effect=TimeoutError).send_text("hi") is False


async def call_send_action(hass: HomeAssistant, entry: MockConfigEntry, action: str, *, ack: bool) -> None:
    peer = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    channel = er.async_get(hass).async_get_entity_id(
        DOMAIN, DOMAIN, GatewayChannelEntity.build_unique_id(entry.entry_id, GATEWAY_NUM, 0)
    )
    data = {
        SERVICE_SEND_TEXT: {"text": "hi"},
        SERVICE_SEND_DIRECT_MESSAGE: {"message": "hi", "to": peer.id},
        SERVICE_BROADCAST_CHANNEL_MESSAGE: {"message": "hi", "channel": channel},
    }[action]
    await hass.services.async_call(DOMAIN, action, {**data, "ack": ack}, blocking=True)


SEND_ACTIONS = [SERVICE_SEND_TEXT, SERVICE_SEND_DIRECT_MESSAGE, SERVICE_BROADCAST_CHANNEL_MESSAGE]


@pytest.mark.parametrize("action", SEND_ACTIONS)
async def test_a_send_action_fails_without_the_acknowledgement(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry, action: str
) -> None:
    fake_client.send_text = AsyncMock(side_effect=MeshtasticApiNoAckError("MAX_RETRANSMIT"))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(MeshtasticApiNoAckError):
        await call_send_action(hass, entry, action, ack=True)


@pytest.mark.parametrize("action", SEND_ACTIONS)
async def test_a_send_action_fails_when_the_radio_took_no_message(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry, action: str
) -> None:
    fake_client.send_text = AsyncMock(return_value=False)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(HomeAssistantError) as error:
        await call_send_action(hass, entry, action, ack=False)

    assert error.value.translation_key == "message_not_sent"


@pytest.mark.parametrize("action", [SERVICE_SEND_TEXT, SERVICE_SEND_DIRECT_MESSAGE])
async def test_a_send_action_does_not_accept_a_repeat(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry, action: str
) -> None:
    fake_client.send_text = AsyncMock(return_value=True)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await call_send_action(hass, entry, action, ack=True)

    assert fake_client.send_text.await_args.kwargs["accept_repeat"] is False


async def test_a_node_notify_entity_accepts_a_repeat(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry
) -> None:
    fake_client.send_text = AsyncMock(return_value=True)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    node = MeshtasticNodeNotify(node_id=PEER_NUM, entity_name="Peer")
    node.hass = hass

    await node.async_send_message("hi")

    assert fake_client.send_text.await_args.kwargs["accept_repeat"] is True


async def test_a_device_action_does_not_depend_on_the_acknowledgement(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry
) -> None:
    fake_client.send_text = AsyncMock(side_effect=MeshtasticApiNoAckError("MAX_RETRANSMIT"))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    peer = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    message = SimpleNamespace(async_render=lambda variables: "hi")  # noqa: ARG005

    await async_call_action_from_config(
        hass, {"type": "send_message", "device_id": peer.id, "message": message}, {}, None
    )

    fake_client.send_text.assert_awaited_once()
    assert fake_client.send_text.await_args.kwargs["accept_repeat"] is True


async def test_notify_entities_do_not_depend_on_the_acknowledgement_or_send_twice(hass: HomeAssistant) -> None:
    calls: list[dict[str, Any]] = []

    async def not_acknowledged(call: ServiceCall) -> None:
        calls.append(dict(call.data))
        msg = "MAX_RETRANSMIT"
        raise MeshtasticApiNoAckError(msg)

    hass.services.async_register(DOMAIN, SERVICE_SEND_TEXT, not_acknowledged)
    node = MeshtasticNodeNotify(node_id=PEER_NUM, entity_name="Peer")
    channel = MeshtasticChannelNotify(ALPHA, "Alpha", gateway_node_id=1)
    channel.add_gateway(2, 0)
    node.hass = channel.hass = hass

    await node.async_send_message("to the node")
    await channel.async_send_message("to the channel")

    assert [call["text"] for call in calls] == ["to the node", "to the channel"]
