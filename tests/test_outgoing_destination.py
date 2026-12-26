# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The destination in the event for a sent message: a node number, or the channel of a broadcast."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import async_capture_events

from custom_components.meshtastic.aiomeshtastic.connection import ClientApiConnection
from custom_components.meshtastic.aiomeshtastic.interface import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import channel_pb2, mesh_pb2
from custom_components.meshtastic.api import MeshtasticApiClient
from custom_components.meshtastic.chat import async_setup_chat
from custom_components.meshtastic.const import DOMAIN, EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG
from custom_components.meshtastic.entity import GatewayDirectMessageEntity

from .conftest import GATEWAY_NUM, PEER_NUM
from .test_chat import ANNA, chat_setup  # noqa: F401

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .test_chat import ChatSetup


class _Connection(ClientApiConnection):
    async def send_packet(self, to_radio: mesh_pb2.ToRadio) -> bool:  # noqa: ARG002
        return True


@pytest.mark.parametrize(
    ("destination", "to"),
    [
        ({}, {"node": None, "channel": 0}),
        ({"channel_index": 1}, {"node": None, "channel": 1}),
        ({"destination_id": MeshInterface.BROADCAST_NUM}, {"node": None, "channel": 0}),
        ({"destination_id": PEER_NUM}, {"node": PEER_NUM, "channel": None}),
        ({"destination_id": f"!{PEER_NUM:08x}"}, {"node": PEER_NUM, "channel": None}),
        ({"destination_id": PEER_NUM, "channel_index": 1}, {"node": PEER_NUM, "channel": None}),
    ],
    ids=["default", "channel", "broadcast-number", "node", "user-id", "node-on-a-channel"],
)
async def test_event_names_where_the_message_went(
    hass: HomeAssistant, destination: dict[str, Any], to: dict[str, int | None]
) -> None:
    connection = _Connection.__new__(_Connection)
    connection._current_packet_id = None
    interface = MeshInterface(connection=connection)
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM)
    interface._connected_node_channels = [
        channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY),
        channel_pb2.Channel(index=1, role=channel_pb2.Channel.Role.SECONDARY),
    ]
    interface.connected_node = lambda: {"num": GATEWAY_NUM}
    client = object.__new__(MeshtasticApiClient)
    client._hass = hass
    client._config_entry_id = "entry"
    client._interface = interface
    events = async_capture_events(hass, "meshtastic_api_text_message_out")

    assert await client.send_text("hello", **destination)
    await hass.async_block_till_done()

    assert [event.data["data"]["to"] for event in events] == [to]


async def test_a_direct_message_on_a_channel_stays_a_direct_message(
    hass: HomeAssistant,
    chat_setup: ChatSetup,  # noqa: F811
) -> None:
    _, chat, client = chat_setup
    client.ack = (ANNA, "NONE")
    logged: list[SimpleNamespace] = []
    chat._log_sent_message = lambda message, destination, channel: logged.append(
        SimpleNamespace(text=message["text"], destination=destination, channel=channel)
    )
    events = async_capture_events(hass, "meshtastic_chat_message_sent")

    await chat.async_send(f"node:{ANNA}", "hello", channel_index=1)
    await hass.async_block_till_done()

    assert client.sent[-1]["channel"] == 1
    assert chat.history(f"node:{ANNA}")[-1]["status"] == "delivered"
    assert events[-1].data["to"] == {"node": ANNA, "channel": None}
    assert logged == [SimpleNamespace(text="hello", destination=ANNA, channel=1)]


@pytest.mark.parametrize("channel_index", [None, 1])
async def test_a_direct_message_has_the_lock_in_the_logbook_on_any_channel(
    hass: HomeAssistant,
    chat_setup: ChatSetup,  # noqa: F811
    channel_index: int | None,
) -> None:
    entry, chat, client = chat_setup
    client.ack = (ANNA, "NONE")
    unique_id = GatewayDirectMessageEntity.build_unique_id(entry.entry_id, chat.gateway_id)
    entity = er.async_get(hass).async_get_or_create(DOMAIN, DOMAIN, unique_id)
    events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG)

    await chat.async_send(f"node:{ANNA}", "hello", channel_index=channel_index)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [(event.data["entity_id"], event.data["pki"]) for event in events] == [(entity.entity_id, True)]


async def test_a_message_to_the_broadcast_address_goes_to_the_primary_channel(
    hass: HomeAssistant,
    chat_setup: ChatSetup,  # noqa: F811
) -> None:
    _, chat, client = chat_setup
    client.ack = (GATEWAY_NUM, "NONE")
    logged: list[int | None] = []
    log_sent_message = chat._log_sent_message
    chat._log_sent_message = lambda message, destination, channel: (
        logged.append(channel),
        log_sent_message(message, destination, channel),
    )
    events = async_capture_events(hass, "meshtastic_chat_message_sent")

    await chat.async_send(f"node:{MeshInterface.BROADCAST_NUM}", "hello")
    await hass.async_block_till_done(wait_background_tasks=True)

    assert [event.data["to"] for event in events] == [{"node": None, "channel": 0}]
    assert logged == [0]
    assert [message["text"] for message in chat.history("channel:0")] == ["hello"]
    assert not chat.history(f"node:{MeshInterface.BROADCAST_NUM}")


async def test_messages_stored_under_the_broadcast_address_move_to_the_primary_channel(
    hass: HomeAssistant,
    chat_setup: ChatSetup,  # noqa: F811
) -> None:
    entry, chat, client = chat_setup
    client.ack = (GATEWAY_NUM, "NONE")
    for text in ("first", "second", "third"):
        await chat.async_send("channel:0", text)
        await hass.async_block_till_done(wait_background_tasks=True)
    first, second, third = chat._conversations["channel:0"]
    broadcast = f"node:{MeshInterface.BROADCAST_NUM}"
    second["to"] = MeshInterface.BROADCAST_NUM
    chat._conversations = {"channel:0": [first, third], broadcast: [second]}

    chat = await async_setup_chat(hass, entry)

    assert [(message["text"], message["to"]) for message in chat.history("channel:0")] == [
        ("first", None),
        ("second", None),
        ("third", None),
    ]
    assert list(chat.summaries()) == ["channel:0"]

    answer = await chat.async_send(broadcast, "answer", reply_to=second["id"])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert answer["reply_to"] == second["packet_id"]
    assert chat.history("channel:0")[-1]["text"] == "answer"
