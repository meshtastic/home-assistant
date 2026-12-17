# SPDX-FileCopyrightText: 2026 Kris Rice
#
# SPDX-License-Identifier: MIT

"""Store & Forward replay packets become flagged text message events (issue #299)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.meshtastic import api
from custom_components.meshtastic.aiomeshtastic.packet import Packet
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, storeforward_pb2
from custom_components.meshtastic.api import MeshtasticApiClient

from .conftest import GATEWAY_NUM, PEER_NUM

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

ORIGINAL_ID = 4242
RX_TIME = 1_760_000_000


def bare_client(hass: HomeAssistant) -> MeshtasticApiClient:
    client = object.__new__(MeshtasticApiClient)
    client._hass = hass
    client._config_entry_id = "entry"
    client._interface = MagicMock()
    client._store_forward_seen = {}
    client._text_consumers_ready = True
    client._pending_text_events = []
    client._pending_text_keys = {}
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
    events = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, events.append)
    await client._on_store_forward(SimpleNamespace(id=PEER_NUM), packet)
    await hass.async_block_till_done()
    return events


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
    assert data["original_id"] == ORIGINAL_ID
    assert data["rx_time"] is None  # original time is not transmitted with a replay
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
    assert events[0].data["data"]["original_id"] == ORIGINAL_ID


async def test_old_router_replay_without_original_id_uses_header_id(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    packet = replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, original_id=0)

    events = await fire(client, hass, packet)
    events += await fire(
        client, hass, replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, original_id=0)
    )

    assert len(events) == 1
    assert events[0].data["message_id"] == ORIGINAL_ID
    assert events[0].data["data"]["original_id"] == ORIGINAL_ID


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
    events = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, events.append)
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


async def test_live_copy_after_replay_still_reaches_live_consumers(hass: HomeAssistant) -> None:
    """History first must not swallow the live occurrence automations would have seen."""
    client = bare_client(hass)
    events = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, events.append)
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999),
    )
    await client._on_text_message(SimpleNamespace(id=PEER_NUM), live_packet())
    await hass.async_block_till_done()
    assert len(events) == 2
    assert events[0].data["data"]["store_forward"] is True
    assert events[1].data["data"]["store_forward"] is False
    assert events[1].data["data"]["live_after_replay"] is True


async def test_off_target_direct_replay_is_dropped_and_not_remembered(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    events = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, events.append)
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


async def test_startup_text_is_buffered_until_consumers_ready(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    client._text_consumers_ready = False
    events = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, events.append)
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999),
    )
    # a repeat while buffered is still one message
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=8888),
    )
    await hass.async_block_till_done()
    assert events == []
    client.mark_text_consumers_ready()
    await hass.async_block_till_done()
    assert len(events) == 1
    # and only now is it recorded: a later resend is suppressed
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=7777),
    )
    await hass.async_block_till_done()
    assert len(events) == 1


async def test_buffered_replay_from_failed_setup_does_not_suppress_resend(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    client._init_store_forward_store()
    client._text_consumers_ready = False
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999),
    )
    client._packet_processor = MagicMock()
    client._background_tasks = set()
    client._interface.stop = AsyncMock()
    await client.disconnect()
    recreated = bare_client(hass)
    recreated._init_store_forward_store()
    await recreated._async_load_store_forward_seen()
    events = await fire(
        recreated, hass, replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=8888)
    )
    assert len(events) == 1


async def test_reused_packet_id_with_different_text_is_not_discarded(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    events = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, events.append)
    await client._on_text_message(SimpleNamespace(id=PEER_NUM), live_packet("first"))
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, text=b"second", packet_id=9999),
    )
    await hass.async_block_till_done()
    assert [e.data["data"]["message"] for e in events] == ["first", "second"]


async def test_dedupe_survives_client_recreation(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    client._init_store_forward_store()
    await client._on_store_forward(
        SimpleNamespace(id=PEER_NUM),
        replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=9999),
    )
    # disconnect must flush the delayed save, as on entry reload
    client._packet_processor = MagicMock()
    client._background_tasks = set()
    client._interface.stop = AsyncMock()
    await client.disconnect()
    recreated = bare_client(hass)
    recreated._init_store_forward_store()
    await recreated._async_load_store_forward_seen()
    events = await fire(
        recreated, hass, replay_packet(storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, packet_id=8888)
    )
    assert events == []
