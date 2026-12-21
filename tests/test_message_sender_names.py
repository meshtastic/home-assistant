# SPDX-FileCopyrightText: 2026 Kris Rice
#
# SPDX-License-Identifier: MIT

"""Sender identity (user id, short name, long name) on received-message events."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import async_capture_events

from custom_components.meshtastic import api
from custom_components.meshtastic.aiomeshtastic.interface import MeshNode
from custom_components.meshtastic.api import MeshtasticApiClient
from custom_components.meshtastic.const import (
    DOMAIN,
    EVENT_MESHTASTIC_DOMAIN_EVENT,
    EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG,
)
from custom_components.meshtastic.entity import GatewayChannelEntity
from custom_components.meshtastic.logbook import async_setup_message_logger

from .conftest import GATEWAY_NUM, PEER_NUM

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

PEER = MeshNode(id=PEER_NUM, user_id=f"!{PEER_NUM:08x}", short_name="PEER", long_name="Peer Node")
GATEWAY = MeshNode(id=GATEWAY_NUM, user_id=f"!{GATEWAY_NUM:08x}", short_name="GWAY", long_name="Gateway Node")


def _client(nodes: dict[int, MeshNode]) -> MeshtasticApiClient:
    def find_node(node_id: int) -> MeshNode | None:
        return nodes.get(node_id)

    client = object.__new__(MeshtasticApiClient)
    client._hass = MagicMock()
    client._config_entry_id = "entry"
    client._interface = SimpleNamespace(connected_node=lambda: {"num": GATEWAY_NUM}, find_node=find_node)
    client._store_forward_seen = {}
    client._text_consumers_ready = True
    client._pending_text_events = []
    client._pending_text_keys = {}
    return client


def _packet(from_id: int = PEER_NUM) -> SimpleNamespace:
    return SimpleNamespace(
        from_id=from_id,
        to_id=GATEWAY_NUM,
        channel_index=0,
        app_payload="hi",
        mesh_packet=SimpleNamespace(
            id=42,
            hop_start=3,
            hop_limit=2,
            rx_snr=6.25,
            rx_rssi=-90,
            via_mqtt=False,
            xeddsa_signed=False,
            decoded=SimpleNamespace(reply_id=0, emoji=0),
        ),
    )


async def test_received_message_carries_sender_id_and_names() -> None:
    client = _client({PEER_NUM: PEER, GATEWAY_NUM: GATEWAY})

    await client._on_text_message(PEER, _packet())

    event_type, event = client._hass.bus.async_fire.call_args.args
    assert event_type == api.EVENT_MESHTASTIC_API_TEXT_MESSAGE
    data = event["data"]
    assert data["from"] == PEER_NUM
    assert data["from_id"] == f"!{PEER_NUM:08x}"
    assert data["from_short_name"] == "PEER"
    assert data["from_long_name"] == "Peer Node"
    # existing keys are unchanged
    assert data["to"] == {"node": GATEWAY_NUM, "channel": None}
    assert data["gateway"] == GATEWAY_NUM
    assert data["message"] == "hi"
    assert data["hops_away"] == 1
    assert data["reply_id"] is None
    assert data["is_reaction"] is False
    assert event["message_id"] == 42


@pytest.mark.parametrize(
    "nodes",
    [
        {},
        {PEER_NUM: MeshNode(id=PEER_NUM, user_id=f"!{PEER_NUM:08x}", short_name="", long_name="")},
    ],
)
async def test_received_message_from_unknown_sender_has_no_names(nodes: dict[int, MeshNode]) -> None:
    """A sender the node DB does not know (or has no names for) gets null names, never invented ones."""
    client = _client(nodes)

    # the listener argument is a stub with fabricated names for unknown senders; it must not leak through
    await client._on_text_message(MeshNode.stub_node(PEER_NUM), _packet())

    data = client._hass.bus.async_fire.call_args.args[1]["data"]
    assert data["from"] == PEER_NUM
    assert data["from_id"] == f"!{PEER_NUM:08x}"
    assert data["from_short_name"] is None
    assert data["from_long_name"] is None


async def test_sent_message_carries_gateway_id_and_names() -> None:
    client = _client({GATEWAY_NUM: GATEWAY})

    await client._publish_event_text_message_out("hello", 7, channel_index=0)

    event_type, event = client._hass.bus.async_fire.call_args.args
    assert event_type == api.EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT
    data = event["data"]
    assert data["from"] == GATEWAY_NUM
    assert data["from_id"] == f"!{GATEWAY_NUM:08x}"
    assert data["from_short_name"] == "GWAY"
    assert data["from_long_name"] == "Gateway Node"


def _text_message(entry: MockConfigEntry, *, known: bool) -> dict[str, Any]:
    """Event data as MeshtasticApiClient fires it for a channel message from the peer."""
    return {
        "config_entry_id": entry.entry_id,
        "node": PEER_NUM,
        "data": {
            "from": PEER_NUM,
            "from_id": f"!{PEER_NUM:08x}",
            "from_short_name": "PEER" if known else None,
            "from_long_name": "Peer Node" if known else None,
            "to": {"node": None, "channel": 0},
            "gateway": GATEWAY_NUM,
            "message": "hi",
            "reply_id": None,
            "is_reaction": False,
        },
        "message_id": 42,
    }


@pytest.mark.parametrize("known", [True, False])
async def test_domain_and_message_log_events_carry_sender_identity(
    hass: HomeAssistant, entry: MockConfigEntry, *, known: bool
) -> None:
    """Device-trigger and message-log automations can read who sent the message without parsing from_name."""
    entry.runtime_data = SimpleNamespace(
        client=SimpleNamespace(get_node_info=lambda node_id: PEER if known and node_id == PEER_NUM else None)
    )
    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(GATEWAY_NUM))})
    device_registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(PEER_NUM))})
    er.async_get(hass).async_get_or_create(
        DOMAIN,
        DOMAIN,
        GatewayChannelEntity.build_unique_id(entry.entry_id, GATEWAY_NUM, 0),
        config_entry=entry,
    )
    domain_events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_EVENT)
    log_events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG)
    cancel = await async_setup_message_logger(hass, entry)

    hass.bus.async_fire(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, _text_message(entry, known=known))
    await hass.async_block_till_done()
    cancel()

    assert len(domain_events) == 2
    for event in domain_events:
        assert event.data["from_id"] == f"!{PEER_NUM:08x}"
        assert event.data["from_short_name"] == ("PEER" if known else None)
        assert event.data["from_long_name"] == ("Peer Node" if known else None)
        assert event.data["message"] == "hi"

    assert len(log_events) == 1
    log_data = log_events[0].data
    assert log_data["from_id"] == f"!{PEER_NUM:08x}"
    assert log_data["from_short_name"] == ("PEER" if known else None)
    assert log_data["from_long_name"] == ("Peer Node" if known else None)
    assert log_data["from_name"] == (f"Peer Node (!{PEER_NUM:08x})" if known else f"!{PEER_NUM:08x}")
