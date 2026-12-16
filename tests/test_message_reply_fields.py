# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Tests for the reply fields on device triggers and the reply_id validation of the send services."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import probatio as vol
import pytest
from homeassistant.components.automation import DOMAIN as AUTOMATION_DOMAIN
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import async_capture_events, async_mock_service

from custom_components.meshtastic import services
from custom_components.meshtastic.api import EVENT_MESHTASTIC_API_TEXT_MESSAGE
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

MESSAGE_ID = 2834221771


def _text_message(entry: MockConfigEntry, *, reply_id: int | None, is_reaction: bool) -> dict[str, Any]:
    """Event data as MeshtasticApiClient fires it for a channel message from the peer."""
    return {
        "config_entry_id": entry.entry_id,
        "node": PEER_NUM,
        "data": {
            "from": PEER_NUM,
            "to": {"node": None, "channel": 0},
            "gateway": GATEWAY_NUM,
            "message": "👋",
            "reply_id": reply_id,
            "is_reaction": is_reaction,
        },
        "message_id": MESSAGE_ID,
    }


@pytest.fixture
async def devices(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[dr.DeviceEntry, dr.DeviceEntry]:
    entry.runtime_data = SimpleNamespace(client=SimpleNamespace(get_node_info=lambda _node: None))
    device_registry = dr.async_get(hass)
    gateway = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(GATEWAY_NUM))}
    )
    peer = device_registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(PEER_NUM))})
    return gateway, peer


@pytest.mark.parametrize(("reply_id", "is_reaction"), [(None, False), (123, False), (123, True)])
async def test_domain_events_carry_message_reply_fields(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    devices: tuple[dr.DeviceEntry, dr.DeviceEntry],
    reply_id: int | None,
    *,
    is_reaction: bool,
) -> None:
    """Both the sent and the received domain event carry message_id, reply_id and is_reaction."""
    gateway, peer = devices
    events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_EVENT)
    cancel = await async_setup_message_logger(hass, entry)

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_TEXT_MESSAGE, _text_message(entry, reply_id=reply_id, is_reaction=is_reaction)
    )
    await hass.async_block_till_done()
    cancel()

    assert {(event.data["device_id"], event.data["type"]) for event in events} == {
        (peer.id, "message.sent"),
        (gateway.id, "message.received"),
    }
    for event in events:
        assert event.data["message_id"] == MESSAGE_ID
        assert event.data["reply_id"] == reply_id
        assert event.data["is_reaction"] is is_reaction


async def test_device_trigger_exposes_message_id_for_a_reaction(
    hass: HomeAssistant, entry: MockConfigEntry, devices: tuple[dr.DeviceEntry, dr.DeviceEntry]
) -> None:
    """An automation on the gateway's device trigger can read the fields it needs to react to the message."""
    gateway, _peer = devices
    calls = async_mock_service(hass, "test", "automation")
    assert await async_setup_component(
        hass,
        AUTOMATION_DOMAIN,
        {
            AUTOMATION_DOMAIN: {
                "triggers": {
                    "trigger": "device",
                    "domain": DOMAIN,
                    "device_id": gateway.id,
                    "type": "message.received",
                },
                "actions": {
                    "action": "test.automation",
                    "data": {
                        "message_id": "{{ trigger.event.data.message_id }}",
                        "reply_id": "{{ trigger.event.data.reply_id }}",
                        "is_reaction": "{{ trigger.event.data.is_reaction }}",
                    },
                },
            }
        },
    )
    cancel = await async_setup_message_logger(hass, entry)

    hass.bus.async_fire(EVENT_MESHTASTIC_API_TEXT_MESSAGE, _text_message(entry, reply_id=7, is_reaction=True))
    await hass.async_block_till_done()
    cancel()

    assert len(calls) == 1
    assert calls[0].data == {"message_id": MESSAGE_ID, "reply_id": 7, "is_reaction": True}


@pytest.mark.parametrize(
    ("schema", "base"),
    [
        (services.SERVICE_SEND_TEXT_SCHEMA, {"text": "hi"}),
        (services.SERVICE_SEND_DIRECT_MESSAGE_SCHEMA, {"to": "!22222222", "message": "hi"}),
        (services.SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA, {"channel": "0", "message": "hi"}),
    ],
)
def test_reply_id_must_be_a_packet_id(schema: vol.Schema, base: dict[str, Any]) -> None:
    """reply_id 0 means "not a reply" in the protobuf, so the send services reject it."""
    assert schema({**base, "reply_id": "123"})["reply_id"] == 123
    with pytest.raises(vol.Invalid):
        schema({**base, "reply_id": 0})
    with pytest.raises(vol.Invalid):
        schema({**base, "reply_id": "0"})


@pytest.mark.usefixtures("devices")
async def test_replay_does_not_fire_device_trigger_domain_events(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Historical replays must not activate existing live-message device triggers."""
    events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_EVENT)
    cancel = await async_setup_message_logger(hass, entry)
    data = _text_message(entry, reply_id=None, is_reaction=False)
    data["data"]["store_forward"] = True
    hass.bus.async_fire(EVENT_MESHTASTIC_API_TEXT_MESSAGE, data)
    await hass.async_block_till_done()
    cancel()
    assert events == []


@pytest.mark.usefixtures("devices")
async def test_live_after_replay_fires_domain_event_but_no_log_entry(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """The live occurrence reaches device triggers; history already logged it, so no second log entry."""
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, GatewayChannelEntity.build_unique_id(entry.entry_id, GATEWAY_NUM, 0)
    )
    events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_EVENT)
    log_events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG)
    cancel = await async_setup_message_logger(hass, entry)
    data = _text_message(entry, reply_id=None, is_reaction=False)
    data["data"]["store_forward"] = False
    data["data"]["live_after_replay"] = True
    hass.bus.async_fire(EVENT_MESHTASTIC_API_TEXT_MESSAGE, data)
    await hass.async_block_till_done()
    cancel()
    assert {event.data["type"] for event in events} == {"message.sent", "message.received"}
    assert log_events == []
