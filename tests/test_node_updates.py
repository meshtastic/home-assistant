# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Node DB reads, coordinator updates and text message events."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic import api, helpers
from custom_components.meshtastic.aiomeshtastic.interface import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, storeforward_pb2
from custom_components.meshtastic.api import MeshtasticApiClient, MeshtasticApiClientError
from custom_components.meshtastic.const import (
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    DOMAIN,
    ConnectionType,
)
from custom_components.meshtastic.coordinator import MeshtasticDataUpdateCoordinator

from .conftest import GATEWAY_NUM, PEER_KEY, PEER_NUM, FakeClient, canonical, make_node

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry


def bare_client(hass: HomeAssistant | None = None) -> MeshtasticApiClient:
    client = object.__new__(MeshtasticApiClient)
    client._hass = hass
    client._config_entry_id = "entry"
    client._interface = MagicMock()
    client._store_forward_seen = {}
    client._text_consumers_ready = True
    client._pending_text_events = []
    client._pending_text_keys = {}
    client._seen_node_ids = set()
    client._seen_public_keys = set()
    client._node_discovery_seeded = False
    client._interface.connected_node_info.return_value = None
    return client


async def test_coordinator_updates_add_only_entities_the_platform_lacks(hass: HomeAssistant) -> None:
    def entity(unique_id: str) -> SimpleNamespace:
        # entity_id stays None until a platform adds the entity, so only unique_id can match
        return SimpleNamespace(unique_id=unique_id, entity_id=None)

    listeners = []
    on_unload = []

    def remove_listener() -> None:
        return None

    def add_listener(listener: Callable[[], None]) -> Callable[[], None]:
        listeners.append(listener)
        return remove_listener

    entry = SimpleNamespace(
        entry_id="entry",
        async_on_unload=on_unload.append,
        runtime_data=SimpleNamespace(coordinator=SimpleNamespace(async_add_listener=add_listener)),
    )
    platform = SimpleNamespace(domain="sensor", entities={"sensor.a": entity("a")})
    added = []

    with (
        patch.object(helpers, "get_nodes", return_value={}),
        patch.object(helpers.entity_platform, "async_get_current_platform", return_value=platform),
    ):
        await helpers.setup_platform_entry(
            hass,
            entry,
            lambda entities: added.append([e.unique_id for e in entities]),
            lambda *_: [entity("a"), entity("b")],
        )
        listeners[0]()

    assert added == [["a", "b"], ["b"]]
    assert on_unload == [remove_listener]  # the entry drops the listener when it unloads


async def test_a_zero_last_heard_reads_as_unknown(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    fake_client.nodes[PEER_NUM]["lastHeard"] = 0
    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_node_last_heard"
    )
    assert entity_id is not None
    assert hass.states.get(entity_id).state == STATE_UNKNOWN


@pytest.mark.parametrize(
    "read",
    [
        "async_get_all_nodes",
        "async_get_own_node",
        "async_get_channels",
        "async_get_node_local_config",
        "async_get_node_module_config",
    ],
)
async def test_reading_the_radio_gives_up_when_the_node_never_gets_ready(read: str) -> None:
    client = bare_client()
    client._interface.connected_node_ready.side_effect = lambda: asyncio.Event().wait()

    with patch.object(api, "NODE_READY_TIMEOUT", 0.01), pytest.raises(MeshtasticApiClientError):
        await getattr(client, read)()


async def test_reading_the_radio_fails_when_readiness_is_cleared_under_the_waiter() -> None:
    client = bare_client()
    client._interface.connected_node_ready = AsyncMock(return_value=False)

    with pytest.raises(MeshtasticApiClientError):
        await client.async_get_channels()


@pytest.mark.parametrize(("hop_start", "hops_away"), [(7, 2), (0, None)])
async def test_text_message_events_carry_the_sender_id_and_hop_count(
    hass: HomeAssistant, hop_start: int, hops_away: int | None
) -> None:
    client = bare_client(hass)
    client.get_own_node = lambda: {"num": GATEWAY_NUM}
    mesh_packet = SimpleNamespace(
        id=42,
        hop_start=hop_start,
        hop_limit=5,
        rx_snr=6.25,
        rx_rssi=-90,
        rx_time=0,
        via_mqtt=False,
        xeddsa_signed=False,
        decoded=SimpleNamespace(reply_id=0, emoji=0),
    )
    packet = SimpleNamespace(
        from_id=PEER_NUM, to_id=GATEWAY_NUM, channel_index=0, app_payload="hi", mesh_packet=mesh_packet
    )
    events = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_TEXT_MESSAGE, events.append)

    await client._on_text_message(SimpleNamespace(id=PEER_NUM), packet)
    await hass.async_block_till_done()

    data = events[0].data["data"]
    assert data["from_id"] == f"!{PEER_NUM:08x}"
    assert data["hops_away"] == hops_away
    assert events[0].data["message_id"] == 42


async def _announce(client: MeshtasticApiClient, num: int) -> None:
    await client._on_node_info(SimpleNamespace(id=num), {"num": num, "user": {"id": f"!{num:08x}", "longName": "Node"}})


async def test_unknown_node_fires_discovered_once(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    client._interface.nodes.return_value = {GATEWAY_NUM: {}, PEER_NUM: {}}
    client._seed_seen_nodes()
    updated, discovered = [], []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_NODE_UPDATED, updated.append)
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_NODE_DISCOVERED, discovered.append)

    await _announce(client, 0x33333333)
    await _announce(client, 0x33333333)  # repeat announcement must not re-fire
    await hass.async_block_till_done()

    assert [e.data["is_new"] for e in updated] == [True, False]
    assert len(discovered) == 1
    assert discovered[0].data["node"] == 0x33333333
    assert discovered[0].data["is_new"] is True
    assert discovered[0].data["data"]["user"]["longName"] == "Node"


async def test_seeded_and_initial_dump_nodes_are_not_new(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    updated, discovered = [], []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_NODE_UPDATED, updated.append)
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_NODE_DISCOVERED, discovered.append)

    # the gateway's initial node DB dump arrives before connect() seeds discovery
    await _announce(client, PEER_NUM)
    client._interface.nodes.return_value = {GATEWAY_NUM: {}, PEER_NUM: {}}
    client._seed_seen_nodes()
    # reconnect re-dumps the same DB; known nodes stay known
    await _announce(client, PEER_NUM)
    await _announce(client, GATEWAY_NUM)
    await hass.async_block_till_done()

    assert [e.data["is_new"] for e in updated] == [False, False, False]
    assert discovered == []


async def test_renumbered_node_and_gateway_itself_are_not_discovered(hass: HomeAssistant) -> None:
    client = bare_client(hass)
    client._interface.nodes.return_value = {PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY)}
    client._interface.connected_node_info.return_value = SimpleNamespace(my_node_num=GATEWAY_NUM)
    client._seed_seen_nodes()
    discovered = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_NODE_DISCOVERED, discovered.append)

    # firmware 2.8: the known peer announces at crc32(public_key), a new number
    await client._on_node_info(
        SimpleNamespace(id=canonical(PEER_KEY)), make_node(canonical(PEER_KEY), "Peer", PEER_KEY)
    )
    # the gateway re-dumps itself after renumbering; it is never new to itself
    await _announce(client, GATEWAY_NUM)
    await hass.async_block_till_done()

    assert discovered == []


async def test_connect_seeds_discovery_from_the_node_db(hass: HomeAssistant) -> None:
    client = MeshtasticApiClient(
        {
            CONF_CONNECTION_TYPE: ConnectionType.TCP.value,
            CONF_CONNECTION_TCP_HOST: "192.0.2.10",
            CONF_CONNECTION_TCP_PORT: 4403,
        },
        hass,
        "entry",
    )
    client._interface = MagicMock()
    client._interface.start = AsyncMock()
    client._interface.connected_node_ready = AsyncMock(return_value=True)
    client._interface.nodes.return_value = {GATEWAY_NUM: {}, PEER_NUM: {}}
    client._interface.connected_node_info.return_value = SimpleNamespace(my_node_num=GATEWAY_NUM)

    async def noop() -> None:
        return None

    client._process_meshtastic_packet = noop
    discovered = []
    hass.bus.async_listen(api.EVENT_MESHTASTIC_API_NODE_DISCOVERED, discovered.append)
    try:
        await client.connect()
        await _announce(client, PEER_NUM)  # in the DB at connect: known
        await _announce(client, 0x33333333)  # first seen after connect: discovered
        await hass.async_block_till_done()
    finally:
        for task in client._background_tasks:
            task.cancel()

    assert [e.data["node"] for e in discovered] == [0x33333333]


async def test_coordinator_preserves_local_receipt_across_snapshots(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """A node snapshot with an older lastHeard must not undo a just-heard live packet."""
    coordinator = MeshtasticDataUpdateCoordinator(hass=hass, config_entry=entry)
    now = int(time.time())
    coordinator.data = {PEER_NUM: {"num": PEER_NUM, "lastHeard": now, "user": {"longName": "Peer"}}}
    # node announcement republishing the radio DB's older lastHeard
    hass.bus.async_fire(
        api.EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {"num": PEER_NUM, "lastHeard": now - 7200, "user": {"longName": "Peer2"}},
            "is_new": False,
        },
    )
    await hass.async_block_till_done()
    assert coordinator.data[PEER_NUM]["lastHeard"] == now
    assert coordinator.data[PEER_NUM]["user"]["longName"] == "Peer2"
    await coordinator.async_shutdown()


async def test_replay_packet_does_not_refresh_sender_last_heard() -> None:
    """Receipt of history is not contact with the original sender."""
    interface = object.__new__(MeshInterface)
    old = 1_700_000_000
    interface._node_database = {PEER_NUM: {"num": PEER_NUM, "lastHeard": old, "user": {"id": f"!{PEER_NUM:08x}"}}}
    interface._app_listeners = defaultdict(list)
    sf = storeforward_pb2.StoreAndForward(
        rr=storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST, text=b"old", original_id=42
    )
    mesh_packet = mesh_pb2.MeshPacket(
        id=9999,
        to=GATEWAY_NUM,
        rx_time=old + 100_000,
        rx_snr=5.5,
        decoded=mesh_pb2.Data(portnum=portnums_pb2.STORE_FORWARD_APP, payload=sf.SerializeToString()),
    )
    setattr(mesh_packet, "from", PEER_NUM)
    await interface._process_node_info(mesh_pb2.FromRadio(packet=mesh_packet))
    assert interface._node_database[PEER_NUM]["lastHeard"] == old
    # a live packet still refreshes it
    live = mesh_pb2.MeshPacket(
        id=43,
        to=GATEWAY_NUM,
        rx_time=old + 100_000,
        rx_snr=5.5,
        decoded=mesh_pb2.Data(portnum=portnums_pb2.TEXT_MESSAGE_APP, payload=b"hi"),
    )
    setattr(live, "from", PEER_NUM)
    await interface._process_node_info(mesh_pb2.FromRadio(packet=live))
    assert interface._node_database[PEER_NUM]["lastHeard"] == old + 100_000
