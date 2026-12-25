# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""What a sender learns when a message is not acknowledged or not sent."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic import api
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
from .test_interface_reboot import FakeRadio

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall
    from pytest_homeassistant.common import MockConfigEntry

ALPHA = {"index": 0, "role": "PRIMARY", "settings": {"name": "Alpha", "psk": "AQ=="}}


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
        await on_message_sent(SimpleNamespace(mesh_packet=SimpleNamespace(id=1)))
        await asyncio.Event().wait()

    monkeypatch.setattr(api, "CHAT_ACK_TIMEOUT", 0.05)
    client = api_client(side_effect=hand_over_and_wait)
    client._publish_event_text_message_out = AsyncMock()

    with pytest.raises(MeshtasticApiNoAckError):
        await client.send_text("hi", want_ack=True)


async def test_a_connection_lost_after_the_message_was_sent_is_a_missing_acknowledgement() -> None:
    async def hand_over_and_fail(*_args: Any, on_message_sent: Any, **_kwargs: Any) -> None:
        await on_message_sent(SimpleNamespace(mesh_packet=SimpleNamespace(id=1)))
        raise MeshtasticError

    client = api_client(side_effect=hand_over_and_fail)
    client._publish_event_text_message_out = AsyncMock()

    with pytest.raises(MeshtasticApiNoAckError):
        await client.send_text("hi", want_ack=True)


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

    monkeypatch.setattr(api, "CHAT_ACK_TIMEOUT", 0.05)

    assert await api_client(side_effect=wait_for_the_radio).send_text("hi", want_ack=True) is False


@pytest.mark.parametrize("packet_id", [None, 5])
async def test_a_message_the_radio_may_have_taken_is_not_reported_as_unsent(
    monkeypatch: pytest.MonkeyPatch, packet_id: int | None
) -> None:
    """Otherwise a channel's notify entity sends it again through the next gateway."""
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

    with pytest.raises(MeshtasticApiNoAckError):
        await client.send_text("hi", want_ack=True, packet_id=packet_id)

    assert await client.send_text("hi", want_ack=False, packet_id=packet_id) is True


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
