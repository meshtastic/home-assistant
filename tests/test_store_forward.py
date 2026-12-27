# SPDX-FileCopyrightText: 2026 Kris Rice
#
# SPDX-License-Identifier: MIT

"""Store & Forward replay packets become flagged text message events (issue #299)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from homeassistant.components.automation import DOMAIN as AUTOMATION_DOMAIN
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import async_capture_events, async_mock_service

from custom_components.meshtastic import api
from custom_components.meshtastic.aiomeshtastic.packet import Packet
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, storeforward_pb2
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

ORIGINAL_ID = 4242
RX_TIME = 1_760_000_000


def bare_client(hass: HomeAssistant) -> MeshtasticApiClient:
    client = object.__new__(MeshtasticApiClient)
    client._hass = hass
    client._config_entry_id = "entry"
    client._interface = MagicMock()
    client._interface.identity_refused = False
    client._store_forward_seen = {}
    client._startup_gate = api._StartupGate(held=False)
    client.get_own_node = lambda: {"num": GATEWAY_NUM}  # type: ignore[method-assign]
    return client


def replay_packet(  # noqa: PLR0913
    rr: storeforward_pb2.StoreAndForward.RequestResponse.ValueType,
    text: bytes = b"missed you",
    *,
    packet_id: int = ORIGINAL_ID,
    original_id: int | None = None,
    channel: int = 1,
    payload: bytes | None = None,
    to: int = GATEWAY_NUM,
) -> Packet:
    """
    Build a replay as firmware does: original from/channel/rx_time, addressed to the requester.

    Current firmware sends a fresh header id with the original in original_id; older
    routers keep the original as the header id and leave original_id unset (0).
    """
    if payload is None:
        sf = storeforward_pb2.StoreAndForward(
            rr=rr, text=text, original_id=ORIGINAL_ID if original_id is None else original_id
        )
        payload = sf.SerializeToString()
    mesh_packet = mesh_pb2.MeshPacket(
        id=packet_id,
        to=to,
        channel=channel,
        rx_time=RX_TIME,
        rx_snr=5.5,
        rx_rssi=-95,
        hop_start=3,
        hop_limit=2,
        decoded=mesh_pb2.Data(portnum=portnums_pb2.STORE_FORWARD_APP, payload=payload),
    )
    setattr(mesh_packet, "from", PEER_NUM)
    return Packet(mesh_pb2.FromRadio(packet=mesh_packet))


async def fire(client: MeshtasticApiClient, hass: HomeAssistant, packet: Packet) -> list:
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    await client._on_store_forward(SimpleNamespace(id=PEER_NUM), packet)
    await hass.async_block_till_done()
    return list(events)


async def test_broadcast_replay_becomes_channel_text_message(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    packet = replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST)

    events = await fire(client, hass, packet)

    assert len(events) == 1
    data = events[0].data["data"]
    assert data["message"] == "missed you"
    assert data["from"] == PEER_NUM
    assert data["from_id"] == f"!{PEER_NUM:08x}"
    # the replay packet is addressed to the requesting gateway; rr says it was a broadcast
    assert data["to"] == {"node": None, "channel": 1}
    assert data["store_forward"] is True
    assert events[0].data["message_id"] == ORIGINAL_ID


async def test_direct_replay_becomes_direct_text_message(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    packet = replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_DIRECT)

    events = await fire(client, hass, packet)

    assert len(events) == 1
    assert events[0].data["data"]["to"] == {"node": GATEWAY_NUM, "channel": None}
    assert events[0].data["data"]["store_forward"] is True


async def test_repeated_replay_is_not_emitted_twice(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    rr = storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST

    events = await fire(client, hass, replay_packet(rr))
    events += await fire(client, hass, replay_packet(rr))

    assert len(events) == 1


@pytest.mark.parametrize(
    "rr",
    [
        storeforward_pb2.StoreAndForward.ROUTER_HEARTBEAT,
        storeforward_pb2.StoreAndForward.ROUTER_HISTORY,
        storeforward_pb2.StoreAndForward.ROUTER_STATS,
        storeforward_pb2.StoreAndForward.CLIENT_HISTORY,
    ],
)
async def test_non_text_store_forward_packets_are_ignored(
    hass: HomeAssistant, rr: storeforward_pb2.StoreAndForward.RequestResponse.ValueType
) -> None:
    client = bare_client(hass)

    assert await fire(client, hass, replay_packet(rr)) == []


async def test_malformed_payload_does_not_crash_or_emit(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    packet = replay_packet(
        storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, payload=b"\xff\xff\xff not a protobuf"
    )

    assert packet.app_payload is None
    assert await fire(client, hass, packet) == []


async def test_non_utf8_text_does_not_crash_or_emit(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    packet = replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, text=b"\xff\xfe\xfd")

    assert await fire(client, hass, packet) == []


async def test_replay_identity_is_the_original_id_not_the_fresh_header_id(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    packet = replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999)

    events = await fire(client, hass, packet)

    assert events[0].data["message_id"] == ORIGINAL_ID


async def test_old_router_replay_without_original_id_uses_header_id(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    packet = replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, original_id=0)

    events = await fire(client, hass, packet)
    events += await fire(
        client, hass, replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, original_id=0)
    )

    assert len(events) == 1
    assert events[0].data["message_id"] == ORIGINAL_ID


async def test_message_received_live_is_not_fired_again_when_replayed(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    live = SimpleNamespace(
        from_id=PEER_NUM,
        to_id=GATEWAY_NUM,
        channel_index=1,
        app_payload="missed you",
        mesh_packet=SimpleNamespace(
            id=ORIGINAL_ID,
            hop_start=3,
            hop_limit=2,
            rx_snr=5.5,
            rx_rssi=-95,
            rx_time=RX_TIME,
            via_mqtt=False,
            xeddsa_signed=False,
            decoded=SimpleNamespace(reply_id=0, emoji=0),
        ),
    )
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    await client._on_text_message(SimpleNamespace(id=PEER_NUM), live)
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999),
    )
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["data"]["store_forward"] is False


def live_packet(text: str = "missed you", packet_id: int = ORIGINAL_ID) -> SimpleNamespace:
    return SimpleNamespace(
        from_id=PEER_NUM,
        to_id=GATEWAY_NUM,
        channel_index=1,
        app_payload=text,
        mesh_packet=SimpleNamespace(
            id=packet_id,
            hop_start=3,
            hop_limit=2,
            rx_snr=5.5,
            rx_rssi=-95,
            rx_time=RX_TIME,
            via_mqtt=False,
            xeddsa_signed=False,
            decoded=SimpleNamespace(reply_id=0, emoji=0),
        ),
    )


async def test_live_copy_after_replay_is_not_fired_again(hass: HomeAssistant) -> None:
    """One message, one event: the replay already delivered it, flagged."""
    client = bare_client(hass)
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999),
    )
    await client._on_text_message(SimpleNamespace(id=PEER_NUM), live_packet())
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0].data["data"]["store_forward"] is True


async def test_off_target_direct_replay_is_dropped_and_not_remembered(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_DIRECT, to=0x33333333),
    )
    await hass.async_block_till_done()
    assert events == []
    # not recorded as delivered: a correctly addressed copy still gets through
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_DIRECT),
    )
    await hass.async_block_till_done()
    assert len(events) == 1


async def test_reused_packet_id_with_different_text_is_not_discarded(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    # async_capture_events registers a @callback listener; a plain list.append
    # listener is not a callback and made this test flaky
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    await client._on_text_message(SimpleNamespace(id=PEER_NUM), live_packet("first"))
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, text=b"second", packet_id=9999),
    )
    await hass.async_block_till_done()
    assert [e.data["data"]["message"] for e in events] == ["first", "second"]


async def test_dedupe_is_in_memory_only(hass: HomeAssistant) -> None:
    """No persisted dedupe and no startup buffering: a recreated client forgets."""
    client = bare_client(hass)
    assert not hasattr(client, "_store_forward_store")
    assert not hasattr(client, "_pending_text_events")
    assert not hasattr(MeshtasticApiClient, "mark_text_consumers_ready")
    assert not hasattr(MeshtasticApiClient, "async_remove_store_forward_store")

    events = await fire(
        client, hass, replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999)
    )
    assert len(events) == 1
    # same client: the repeat is suppressed from memory
    events = await fire(
        client, hass, replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=8888)
    )
    assert events == []
    # recreated client (restart / entry reload): nothing was persisted, so the
    # same replay fires again, still flagged store_forward
    recreated = bare_client(hass)
    events = await fire(
        recreated, hass, replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=7777)
    )
    assert len(events) == 1
    assert events[0].data["data"]["store_forward"] is True


async def test_replay_fires_flagged_event_but_not_domain_event_or_device_trigger(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """An old replayed message must not run an automation; a live one still does."""
    entry.runtime_data = SimpleNamespace(client=SimpleNamespace(get_node_info=lambda _node: None))
    device_registry = dr.async_get(hass)
    gateway = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(GATEWAY_NUM))}
    )
    device_registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(PEER_NUM))})
    er.async_get(hass).async_get_or_create(
        DOMAIN,
        DOMAIN,
        GatewayChannelEntity.build_unique_id(entry.entry_id, GATEWAY_NUM, 1),
        config_entry=entry,
    )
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
                "actions": {"action": "test.automation"},
            }
        },
    )
    cancel = await async_setup_message_logger(hass, entry)
    try:
        text_events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
        domain_events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_EVENT)
        log_events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG)

        client = bare_client(hass)
        client._config_entry_id = entry.entry_id
        await client._on_store_forward(
            SimpleNamespace(id=PEER_NUM),
            replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999),
        )
        await hass.async_block_till_done()

        # the flagged event and the log entry still happen...
        assert len(text_events) == 1
        assert text_events[0].data["data"]["store_forward"] is True
        assert len(log_events) == 1
        # ...but no domain event, so no device trigger and no automation run
        assert domain_events == []
        assert calls == []

        # a live message still fires the domain event and runs the automation
        await client._on_text_message(SimpleNamespace(id=PEER_NUM), live_packet("live now", packet_id=5555))
        await hass.async_block_till_done()
        assert len(text_events) == 2
        assert text_events[1].data["data"]["store_forward"] is False
        assert {(event.data["type"]) for event in domain_events} == {"message.sent", "message.received"}
        assert len(calls) == 1
    finally:
        cancel()
