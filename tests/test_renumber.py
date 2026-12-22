# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Following nodes whose number changed (firmware 2.8: crc32 of the public key)."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from pytest_homeassistant.common import MockConfigEntry

from custom_components.meshtastic.api import (
    ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID,
    ATTR_EVENT_MESHTASTIC_API_DATA,
    ATTR_EVENT_MESHTASTIC_API_NODE,
    EVENT_MESHTASTIC_API_NODE_UPDATED,
)
from custom_components.meshtastic.const import (
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_NODES,
    DOMAIN,
    ConfigOptionNotifyPlatformNodes,
    ConnectionType,
)
from custom_components.meshtastic.renumber import (
    async_load_notify_node_keys,
    async_load_notify_node_state,
    async_save_notify_node_keys,
    canonical_node_num,
    find_renumbered_nodes,
    is_same_gateway,
    notify_node_num,
    rewrite_unique_id,
    stale_renumbered_nums,
)

from .conftest import GATEWAY_KEY, GATEWAY_NUM, HOST, PEER_KEY, PEER_NUM, FakeClient, canonical, make_entry, make_node

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

NEW_GATEWAY = canonical(GATEWAY_KEY)
NEW_PEER = canonical(PEER_KEY)


def test_canonical_node_num_is_crc32_of_the_decoded_key() -> None:
    assert canonical_node_num(PEER_KEY) == NEW_PEER
    assert canonical_node_num(None) is None
    assert canonical_node_num("not base64!") is None


def test_peer_follows_only_to_the_crc32_of_its_own_key() -> None:
    nodes = {
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
        # a node squatting on the key at a number that is not its crc32 captures nothing
        0x44444444: make_node(0x44444444, "Squatter", PEER_KEY),
    }

    assert find_renumbered_nodes({PEER_NUM: PEER_KEY}, nodes) == {PEER_NUM: NEW_PEER}
    assert find_renumbered_nodes({PEER_NUM: PEER_KEY}, {0x44444444: nodes[0x44444444]}) == {}
    assert find_renumbered_nodes({NEW_PEER: PEER_KEY}, nodes) == {}


def test_gateway_identity_prefers_the_key_over_the_number() -> None:
    assert is_same_gateway(GATEWAY_NUM, GATEWAY_KEY, make_node(NEW_GATEWAY, "Gateway", GATEWAY_KEY))
    assert not is_same_gateway(GATEWAY_NUM, GATEWAY_KEY, make_node(GATEWAY_NUM, "Gateway", PEER_KEY))
    assert is_same_gateway(GATEWAY_NUM, None, make_node(GATEWAY_NUM, "Gateway"))
    assert not is_same_gateway(GATEWAY_NUM, None, make_node(PEER_NUM, "Peer"))


def test_unique_ids_are_rewritten_by_whole_token_only() -> None:
    renumbered = {5: 9}

    assert rewrite_unique_id("abc_sensor_5_node_snr", renumbered) == "abc_sensor_9_node_snr"
    assert rewrite_unique_id("abc_gateway_5", renumbered) == "abc_gateway_9"
    assert rewrite_unique_id("abc_sensor_55_node_snr", renumbered) == "abc_sensor_55_node_snr"
    assert rewrite_unique_id("5_sensor", renumbered) == "5_sensor"


def test_notify_unique_ids_and_stale_db_entries_are_recognised() -> None:
    assert notify_node_num(f"meshtastic_node_{PEER_NUM}") == PEER_NUM
    assert notify_node_num("meshtastic_channel_abc") is None
    assert notify_node_num("meshtastic_node_") is None

    nodes = {
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
    }
    assert stale_renumbered_nums(nodes) == {PEER_NUM}
    # without the canonical twin in the DB the old entry is the only one there is, not stale
    assert stale_renumbered_nums({PEER_NUM: nodes[PEER_NUM]}) == set()


async def test_setup_moves_devices_entities_and_options_to_the_new_numbers(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [
                {"id": GATEWAY_NUM, "name": "Gateway"},
                {"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY},
            ]
        }
    )
    entry.add_to_hass(hass)

    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    devices = {
        num: device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(num))}, name=name
        )
        for num, name in ((GATEWAY_NUM, "Gateway"), (PEER_NUM, "Peer"))
    }
    seeded = {
        "sensor.old_peer_snr": ("sensor", "meshtastic", f"{entry.entry_id}_sensor_{PEER_NUM}_node_snr", PEER_NUM),
        "meshtastic.old_gateway": ("meshtastic", "meshtastic", f"{entry.entry_id}_gateway_{GATEWAY_NUM}", GATEWAY_NUM),
        "meshtastic.old_channel": (
            "meshtastic",
            "meshtastic",
            f"{entry.entry_id}_channel_{GATEWAY_NUM}_0",
            GATEWAY_NUM,
        ),
        "notify.old_peer": ("notify", "meshtastic", f"meshtastic_node_{PEER_NUM}", PEER_NUM),
    }
    for entity_id, (domain, platform, unique_id, num) in seeded.items():
        entity_registry.async_get_or_create(
            domain,
            platform,
            unique_id,
            suggested_object_id=entity_id.split(".")[1],
            config_entry=entry,
            device_id=devices[num].id,
        )

    # the radio now reports both nodes at crc32(key); the gateway is the connection, the peer is found by key
    fake_client.nodes = {
        NEW_GATEWAY: make_node(NEW_GATEWAY, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }
    fake_client.gateway_num = NEW_GATEWAY

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(NEW_GATEWAY)
    assert entry.options[CONF_OPTION_FILTER_NODES] == [
        {"id": NEW_GATEWAY, "name": "Gateway", "public_key": GATEWAY_KEY},
        {"id": NEW_PEER, "name": "Peer", "public_key": PEER_KEY},
    ]

    # the same device rows moved: ids kept, identifiers rewritten, nothing left behind
    moved = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert {d.id for d in moved} == {d.id for d in devices.values()}
    assert {ident for d in moved for _, ident in d.identifiers} == {str(NEW_GATEWAY), str(NEW_PEER)}

    # the same entity rows moved, so entity ids survive and the platforms attach to them instead of duplicating
    for entity_id, (domain, platform, unique_id, _) in seeded.items():
        new_unique_id = unique_id.replace(str(GATEWAY_NUM), str(NEW_GATEWAY)).replace(str(PEER_NUM), str(NEW_PEER))
        assert entity_registry.async_get_entity_id(domain, platform, unique_id) is None
        assert entity_registry.async_get_entity_id(domain, platform, new_unique_id) == entity_id

    all_unique_ids = [
        e.unique_id for e in entity_registry.entities.values() if e.platform == DOMAIN or e.config_entry_id
    ]
    assert len(all_unique_ids) == len(set(all_unique_ids))
    assert not any(str(old) in unique_id for unique_id in all_unique_ids for old in (GATEWAY_NUM, PEER_NUM))


async def test_a_renumber_onto_an_existing_device_is_not_merged(hass: HomeAssistant, fake_client: FakeClient) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    old = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(PEER_NUM))}, name="Peer"
    )
    new = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(NEW_PEER))}, name="Peer"
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert device_registry.async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id).id == old.id
    assert device_registry.async_get_device_by_identifier((DOMAIN, str(NEW_PEER)), entry.entry_id).id == new.id


async def test_notify_entity_for_an_unselected_node_follows_its_renumber(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # notify defaults to all nodes, selected or not; the peer is not selected, so only its notify
    # entity (and the old node DB entry the radio still holds) ties the old number to the key
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="mesh_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") is None
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == "notify.mesh_peer"


async def test_notify_key_is_kept_so_a_later_renumber_is_followed_without_the_old_db_entry(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # the peer renumbered while unloaded and the radio has forgotten its old entry entirely
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") is None
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == entity_id


async def test_another_radio_behind_the_same_connection_is_not_taken_for_a_renumber(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway", "public_key": GATEWAY_KEY}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(GATEWAY_NUM))}, name="Gateway"
    )
    old_unique_id = f"{entry.entry_id}_gateway_{GATEWAY_NUM}"
    entity_registry.async_get_or_create(
        "meshtastic", "meshtastic", old_unique_id, config_entry=entry, device_id=old_device.id
    )

    # a swapped serial port: a different radio, with its own key, now answers on this entry's connection
    other = canonical(PEER_KEY)
    fake_client.nodes = {
        other: make_node(other, "Other radio", PEER_KEY),
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
    }
    fake_client.gateway_num = other

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("meshtastic", "meshtastic", old_unique_id) is not None
    assert (
        device_registry.async_get_device_by_identifier((DOMAIN, str(GATEWAY_NUM)), entry.entry_id).id == old_device.id
    )
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.options[CONF_OPTION_FILTER_NODES][0]["public_key"] == GATEWAY_KEY


OTHER_KEY = base64.b64encode(bytes(range(200, 232))).decode()
OTHER_GATEWAY_KEY = base64.b64encode(bytes(range(160, 192))).decode()
OTHER_GATEWAY_NUM = 0x33333333
NEW_OTHER = canonical(OTHER_KEY)


def _two_clients(client_a: FakeClient, client_b: FakeClient):  # noqa: ANN202
    return (
        patch(
            "custom_components.meshtastic.MeshtasticApiClient",
            side_effect=[client_a, client_b],
        ),
        patch(
            "custom_components.meshtastic.fetch_meshtastic_hardware_names",
            AsyncMock(return_value={}),
        ),
    )


def _make_other_entry(options: dict) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=2,
        unique_id=str(OTHER_GATEWAY_NUM),
        title="Gateway B",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.TCP.value,
            CONF_CONNECTION_TCP_HOST: HOST,
            CONF_CONNECTION_TCP_PORT: 4403,
        },
        options=options,
    )


async def test_another_gateways_setup_does_not_rewrite_this_gateways_notify_entity(hass: HomeAssistant) -> None:
    # both gateways hold a different peer at PEER_NUM; the notify entity for that number was
    # created through entry A for A's peer, so B's renumber evidence must not move it
    entry_a = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry_a.add_to_hass(hass)
    entry_b = _make_other_entry({CONF_OPTION_FILTER_NODES: [{"id": OTHER_GATEWAY_NUM, "name": "Gateway B"}]})
    client_a = FakeClient(
        {
            GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
            PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
        },
        GATEWAY_NUM,
    )
    client_b = FakeClient(
        {
            OTHER_GATEWAY_NUM: make_node(OTHER_GATEWAY_NUM, "Gateway B", OTHER_GATEWAY_KEY),
            PEER_NUM: make_node(PEER_NUM, "Other peer", OTHER_KEY),
            NEW_OTHER: make_node(NEW_OTHER, "Other peer", OTHER_KEY),
        },
        OTHER_GATEWAY_NUM,
    )
    patch_client, patch_names = _two_clients(client_a, client_b)
    with patch_client, patch_names:
        assert await hass.config_entries.async_setup(entry_a.entry_id)
        await hass.async_block_till_done()
        entity_registry = er.async_get(hass)
        entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
        assert entity_id is not None
        assert entity_registry.async_get(entity_id).config_entry_id == entry_a.entry_id

        entry_b.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry_b.entry_id)
        await hass.async_block_till_done()

    # A's entity still targets A's peer at the old number; B may have its own canonical entity
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == entity_id


async def test_a_newly_selected_node_without_a_filter_key_follows_by_its_saved_notify_key(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # the peer was selected after its notify key was saved, so the filter carries no key; when it
    # renumbers and the radio forgets the old entry, the saved key must still be used
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # selected in the options while the radio no longer holds the old entry, so no key is stored
    # with the selection; only the saved notify key ties the old number to the peer
    hass.config_entries.async_update_entry(
        entry, options={CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]}
    )

    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") is None
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == entity_id


@pytest.mark.usefixtures("fake_client")
async def test_live_renumber_moves_the_notify_entity_instead_of_adding_a_second(hass: HomeAssistant) -> None:
    # the peer renumbers while HA is running: the live update at the new number carries the key
    # kept for the old number, so the existing entity moves instead of a second one being added
    # (which would orphan the old entity and block the move at the next setup)
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: NEW_PEER,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(NEW_PEER, "Peer", PEER_KEY),
        },
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") is None
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == entity_id
    live = [
        entity
        for platform in entity_platform.async_get_platforms(hass, DOMAIN)
        if platform.domain == "notify"
        for entity in platform.domain_entities.values()
        if entity.entity_id == entity_id
    ]
    assert len({id(entity) for entity in live}) == 1
    assert live[0]._node_id == NEW_PEER
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["node_id"] == NEW_PEER

    # the old-to-new mapping the next setup migrates the rest by is kept apart from
    # the identity keys, so a successor at the old number records its own key there
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    keys, moved = await async_load_notify_node_state(hass, entry.entry_id)
    assert keys.get(NEW_PEER) == PEER_KEY
    assert keys.get(PEER_NUM) is None
    assert moved == {PEER_NUM: (PEER_KEY, NEW_PEER)}


@pytest.mark.usefixtures("fake_client")
async def test_notify_node_keys_are_saved_with_a_delay_not_per_new_node(hass: HomeAssistant) -> None:
    # with notify on all, every new node on the mesh records a key; rewriting the whole store
    # for each one is wasteful, so the writes batch behind Store.async_delay_save and the
    # unload flush keeps them from being lost
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)

    delay_saves: list = []
    immediate_saves: list = []
    real_delay_save = Store.async_delay_save
    real_save = Store.async_save

    def record_delay_save(store, data_func, delay=0):  # noqa: ANN001, ANN202
        if store.key.startswith(f"{DOMAIN}.notify_node_keys."):
            delay_saves.append((data_func, delay))
        return real_delay_save(store, data_func, delay)

    async def record_save(store, data):  # noqa: ANN001, ANN202
        if store.key.startswith(f"{DOMAIN}.notify_node_keys."):
            immediate_saves.append(data)
        return await real_save(store, data)

    new_keys = {}
    with (
        patch.object(Store, "async_delay_save", record_delay_save),
        patch.object(Store, "async_save", record_save),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # setup itself may write the kept keys once; what must not happen is a rewrite per node
        immediate_saves.clear()
        delay_saves.clear()
        for index in range(3):
            num = 0x33333330 + index
            key = base64.b64encode(bytes(range(150 + index, 182 + index))).decode()
            new_keys[num] = key
            hass.bus.async_fire(
                EVENT_MESHTASTIC_API_NODE_UPDATED,
                {
                    ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
                    ATTR_EVENT_MESHTASTIC_API_NODE: num,
                    ATTR_EVENT_MESHTASTIC_API_DATA: make_node(num, f"Node {index}", key),
                },
            )
            await hass.async_block_till_done()

        # no immediate whole-store rewrite per new node; delayed saves are scheduled instead,
        # and the data callback returns every key recorded so far, merged
        assert immediate_saves == []
        assert delay_saves
        assert all(delay > 0 for _, delay in delay_saves)
        saved = {node["id"]: node["public_key"] for node in delay_saves[-1][0]()["nodes"]}
        assert saved[PEER_NUM] == PEER_KEY
        for num, key in new_keys.items():
            assert saved[num] == key

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    # unloading flushed the pending keys instead of losing them
    keys = await async_load_notify_node_keys(hass, entry.entry_id)
    assert keys[PEER_NUM] == PEER_KEY
    for num, key in new_keys.items():
        assert keys[num] == key


@pytest.mark.usefixtures("fake_client")
async def test_a_retained_alias_record_does_not_move_the_live_entity_back(hass: HomeAssistant) -> None:
    # after O->N the saved key sits at N; a later update of the retained O database record
    # carries the same key, but O is not the key's canonical number, so it must not
    # retarget the automation back to the number the node no longer answers on
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None

    for num in (NEW_PEER, PEER_NUM):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_NODE_UPDATED,
            {
                ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
                ATTR_EVENT_MESHTASTIC_API_NODE: num,
                ATTR_EVENT_MESHTASTIC_API_DATA: make_node(num, "Peer", PEER_KEY),
            },
        )
        await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") is None
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["node_id"] == NEW_PEER


async def test_a_live_move_needs_an_eligible_number_at_one_end(hass: HomeAssistant, fake_client: FakeClient) -> None:
    # Selected notifications with neither the old nor the new number selected: the live
    # update must not retarget the existing entity on a key match alone
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}],
            CONF_OPTION_NOTIFY_PLATFORM: {CONF_OPTION_NOTIFY_PLATFORM_NODES: ConfigOptionNotifyPlatformNodes.SELECTED},
        }
    )
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="mesh_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: NEW_PEER,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(NEW_PEER, "Peer", PEER_KEY),
        },
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == "notify.mesh_peer"
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") is None


@pytest.mark.usefixtures("fake_client")
async def test_a_live_move_onto_an_occupied_device_is_refused(hass: HomeAssistant) -> None:
    # the destination gained a device after setup: the live path must refuse like setup
    # would, leaving the registry record where it is instead of merging onto the device
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(NEW_PEER))}, name="Occupied"
    )

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: NEW_PEER,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(NEW_PEER, "Peer", PEER_KEY),
        },
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == entity_id
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["node_id"] == PEER_NUM
    # and no canonical entity is created, which would block the setup retry
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") is None


async def test_an_occupied_destination_is_refused_even_without_an_old_device(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # an unselected node holds only a notify entity and its saved key; following it onto an
    # occupied destination would rewrite the entity and let device setup remove that device
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    occupied = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(NEW_PEER))}, name="Occupied"
    )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="mesh_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == "notify.mesh_peer"
    destination = device_registry.async_get_device_by_identifier((DOMAIN, str(NEW_PEER)), entry.entry_id)
    assert destination is not None
    assert destination.id == occupied.id
    assert destination.name == "Occupied"
    # the old target stays live and setup creates no canonical entity of its own:
    # that row would block the retry once the device obstruction clears, and the
    # automation would lose its target for good
    old_state = hass.states.get("notify.mesh_peer")
    assert old_state is not None
    assert old_state.state != "unavailable"
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") is None


async def test_startup_keeps_the_old_target_when_the_rewrite_was_blocked(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # both numbers in the DB with the same key and the canonical notify id already
    # registered: the rewrite leaves the old entity in place, so startup must not
    # suppress it as stale and strand its automation
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="old_peer", config_entry=entry
    )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{NEW_PEER}", suggested_object_id="new_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("notify.old_peer")
    assert state is not None
    assert state.state != "unavailable"
    assert state.attributes["node_id"] == PEER_NUM


@pytest.mark.usefixtures("fake_client")
async def test_a_replacement_radio_at_the_same_number_does_not_inherit_the_notify_entity(
    hass: HomeAssistant,
) -> None:
    # a different key at a known number is a different radio: recording it would carry the
    # existing automation to the replacement when the replacement later renumbers
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None

    replacement_key = base64.b64encode(bytes(range(200, 232))).decode()
    replacement_num = canonical(replacement_key)
    for num in (PEER_NUM, replacement_num):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_NODE_UPDATED,
            {
                ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
                ATTR_EVENT_MESHTASTIC_API_NODE: num,
                ATTR_EVENT_MESHTASTIC_API_DATA: make_node(num, "Replacement", replacement_key),
            },
        )
        await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == entity_id
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{replacement_num}") != entity_id
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    keys = await async_load_notify_node_keys(hass, entry.entry_id)
    assert keys.get(PEER_NUM) == PEER_KEY


async def test_a_live_move_of_a_selected_peer_leaves_the_rest_for_setup_to_migrate(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # only the notify entity moves live: advancing the selection and dropping the old
    # kept key would leave setup no old-to-new mapping, so the device and sensors would
    # return under new ids on reload. They migrate together at the next setup instead
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [
                {"id": GATEWAY_NUM, "name": "Gateway"},
                {"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY},
            ]
        }
    )
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    device = device_registry.async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    assert device is not None
    sensor_ids = {
        e.entity_id: e.unique_id
        for e in entity_registry.entities.values()
        if e.config_entry_id == entry.entry_id and f"_{PEER_NUM}_" in e.unique_id
    }
    assert sensor_ids
    notify_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert notify_id is not None

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: NEW_PEER,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(NEW_PEER, "Peer", PEER_KEY),
        },
    )
    await hass.async_block_till_done()

    # the notify entity moved live; the selection still holds the old number
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == notify_id
    assert [el["id"] for el in entry.options[CONF_OPTION_FILTER_NODES]] == [GATEWAY_NUM, PEER_NUM]

    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    # the same device and entity rows moved at setup, so their ids survive
    moved = device_registry.async_get_device_by_identifier((DOMAIN, str(NEW_PEER)), entry.entry_id)
    assert moved is not None
    assert moved.id == device.id
    assert device_registry.async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id) is None
    for entity_id, unique_id in sensor_ids.items():
        new_unique_id = unique_id.replace(f"_{PEER_NUM}_", f"_{NEW_PEER}_")
        assert entity_registry.async_get_entity_id(entity_id.split(".")[0], DOMAIN, new_unique_id) == entity_id
    assert [el["id"] for el in entry.options[CONF_OPTION_FILTER_NODES]] == [GATEWAY_NUM, NEW_PEER]
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == notify_id


async def test_a_different_radio_at_the_canonical_number_does_not_suppress_a_node(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # an entity at the canonical number holding a different recorded key is another
    # radio's, so this node's update is not a stale pre-renumber entry to suppress
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    other_key = base64.b64encode(bytes(range(200, 232))).decode()
    await async_save_notify_node_keys(hass, entry.entry_id, {NEW_PEER: other_key})
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{NEW_PEER}", suggested_object_id="other_peer", config_entry=entry
    )
    fake_client.nodes = {GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY)}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: PEER_NUM,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(PEER_NUM, "Peer", PEER_KEY),
        },
    )
    await hass.async_block_till_done()

    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["node_id"] == PEER_NUM


async def test_an_unmoved_selected_node_without_a_filter_key_keeps_its_stored_key(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # the selection carries no key and a replacement radio now sits at the number:
    # recording its key would lose the original peer's later renumber
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]})
    entry.add_to_hass(hass)
    await async_save_notify_node_keys(hass, entry.entry_id, {PEER_NUM: PEER_KEY})
    replacement_key = base64.b64encode(bytes(range(200, 232))).decode()
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Replacement", replacement_key),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.options[CONF_OPTION_FILTER_NODES] == [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]


async def test_a_refused_renumber_does_not_recreate_the_old_notify_target(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # selected notifications, only the old number selected, its move refused onto an
    # occupied destination and the radio has forgotten the old entry: nothing answers
    # at the old number, so setup must not instantiate its target again
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}],
            CONF_OPTION_NOTIFY_PLATFORM: {CONF_OPTION_NOTIFY_PLATFORM_NODES: ConfigOptionNotifyPlatformNodes.SELECTED},
        }
    )
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(PEER_NUM))}, name="Peer"
    )
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(NEW_PEER))}, name="Occupied"
    )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="mesh_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("notify.mesh_peer")
    assert state is None or state.state == "unavailable"


async def test_a_missing_recorded_key_does_not_suppress_a_node(hass: HomeAssistant, fake_client: FakeClient) -> None:
    # the entity at the canonical number is another gateway's and this entry has no
    # recorded key for it: a missing key is not matching evidence, so this node's
    # update must still get its entity in ALL mode
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    other_entry = _make_other_entry({CONF_OPTION_FILTER_NODES: [{"id": OTHER_GATEWAY_NUM, "name": "Gateway B"}]})
    other_entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{NEW_PEER}", suggested_object_id="other_peer", config_entry=other_entry
    )
    fake_client.nodes = {GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY)}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: PEER_NUM,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(PEER_NUM, "Peer", PEER_KEY),
        },
    )
    await hass.async_block_till_done()

    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["node_id"] == PEER_NUM


async def test_an_unselected_gateway_keeps_its_named_device_across_setups(
    hass: HomeAssistant,
    fake_client: FakeClient,  # noqa: ARG001
) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    # left over from when the gateway was selected: its node entities go, the rest stay
    seeded = {
        "sensor.gateway_snr": ("sensor", f"{entry.entry_id}_sensor_{GATEWAY_NUM}_node_snr"),
        "binary_sensor.gateway_online": ("binary_sensor", f"{entry.entry_id}_binary_sensor_{GATEWAY_NUM}_online"),
        "device_tracker.gateway": ("device_tracker", f"{entry.entry_id}_device_tracker_{GATEWAY_NUM}_position"),
        "meshtastic.gateway": ("meshtastic", f"{entry.entry_id}_gateway_{GATEWAY_NUM}"),
        "meshtastic.channel": ("meshtastic", f"{entry.entry_id}_channel_{GATEWAY_NUM}_0"),
        "meshtastic.messages": ("meshtastic", f"{entry.entry_id}_messages_{GATEWAY_NUM}_dm"),
    }
    for entity_id, (domain, unique_id) in seeded.items():
        entity_registry.async_get_or_create(
            domain, DOMAIN, unique_id, suggested_object_id=entity_id.split(".")[1], config_entry=entry
        )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    remaining = {e.unique_id for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)}
    assert not any(
        f"_{platform}_{GATEWAY_NUM}_" in unique_id
        for unique_id in remaining
        for platform in ("sensor", "binary_sensor", "device_tracker")
    )
    assert f"{entry.entry_id}_gateway_{GATEWAY_NUM}" in remaining
    assert f"{entry.entry_id}_channel_{GATEWAY_NUM}_0" in remaining
    assert f"{entry.entry_id}_messages_{GATEWAY_NUM}_dm" in remaining
    await hass.async_block_till_done()
    gateway = device_registry.async_get_device_by_identifier((DOMAIN, str(GATEWAY_NUM)), entry.entry_id)
    assert gateway is not None
    assert gateway.name == "Gateway"
    # the gateway entities carry only identifiers, so without a device setup of its own the device
    # is nameless in the registry and loses these on every setup
    assert gateway.serial_number == f"!{GATEWAY_NUM:08x}"
    assert gateway.sw_version == "2.8.0"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    again = device_registry.async_get_device_by_identifier((DOMAIN, str(GATEWAY_NUM)), entry.entry_id)
    assert again is not None
    assert again.id == gateway.id
    assert again.name == "Gateway"
    assert again.serial_number == gateway.serial_number
    assert again.sw_version == gateway.sw_version


async def test_a_renumber_onto_an_existing_device_rewrites_nothing_else(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # "not merging" must mean it: entities and the stored filter id stay on the old number too,
    # or the old device is left behind while everything else points at the new one
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    old_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(PEER_NUM))}, name="Peer"
    )
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(NEW_PEER))}, name="Peer"
    )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="old_peer", config_entry=entry
    )
    entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_sensor_{PEER_NUM}_node_snr",
        suggested_object_id="old_peer_snr",
        config_entry=entry,
        device_id=old_device.id,
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == "notify.old_peer"
    assert (
        entity_registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_node_snr")
        == "sensor.old_peer_snr"
    )
    assert entry.options[CONF_OPTION_FILTER_NODES] == [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]


async def test_a_refused_renumber_keeps_the_selected_notify_target_live(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # collision: both devices exist, so the move is refused and the filter keeps the old number;
    # with Selected notifications the old target must still be activated, not neither
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}],
            CONF_OPTION_NOTIFY_PLATFORM: {CONF_OPTION_NOTIFY_PLATFORM_NODES: ConfigOptionNotifyPlatformNodes.SELECTED},
        }
    )
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    for num in (PEER_NUM, NEW_PEER):
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(num))}, name="Peer"
        )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="old_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == "notify.old_peer"
    state = hass.states.get("notify.old_peer")
    assert state is not None
    assert state.state != "unavailable"
    assert entry.options[CONF_OPTION_FILTER_NODES] == [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]


async def test_a_refused_gateway_renumber_still_moves_the_entry_to_the_new_number(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # the unselected gateway renumbered onto a number whose device already exists; the devices
    # are not merged, but the entry follows the gateway's number and stores its key
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    peer_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(PEER_NUM))}, name="Peer"
    )
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(GATEWAY_NUM))}, name="Gateway"
    )
    occupied = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, str(NEW_GATEWAY))},
        name="Occupied",
        serial_number="!occupied",
        via_device_id=peer_device.id,
    )
    for entity_id, domain, unique_id in (
        ("meshtastic.old_gateway", "meshtastic", f"{entry.entry_id}_gateway_{GATEWAY_NUM}"),
        ("meshtastic.old_channel", "meshtastic", f"{entry.entry_id}_channel_{GATEWAY_NUM}_0"),
        ("meshtastic.old_messages", "meshtastic", f"{entry.entry_id}_messages_{GATEWAY_NUM}_dm"),
        # the destination device's own node entity: kept, not deleted by gateway cleanup
        ("sensor.occupied_snr", "sensor", f"{entry.entry_id}_sensor_{NEW_GATEWAY}_node_snr"),
        # the old gateway number's node entity: not merged, stays on the old number
        ("sensor.old_gateway_snr", "sensor", f"{entry.entry_id}_sensor_{GATEWAY_NUM}_node_snr"),
    ):
        entity_registry.async_get_or_create(
            domain,
            DOMAIN,
            unique_id,
            suggested_object_id=entity_id.split(".")[1],
            config_entry=entry,
        )
    fake_client.nodes = {
        NEW_GATEWAY: make_node(NEW_GATEWAY, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
    }
    fake_client.gateway_num = NEW_GATEWAY

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    destination = device_registry.async_get_device_by_identifier((DOMAIN, str(NEW_GATEWAY)), entry.entry_id)
    assert destination.id == occupied.id
    # the gateway device is always set up, so its name and serial are refreshed in place
    assert destination.name == "Gateway"
    assert destination.serial_number == f"!{NEW_GATEWAY:08x}"
    assert destination.via_device_id is None
    assert entry.unique_id == str(NEW_GATEWAY)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    # the entry followed the gateway, so its gateway, channel and messages entities
    # keep their entity ids at the new number; node entities are not merged
    assert (
        entity_registry.async_get_entity_id("meshtastic", DOMAIN, f"{entry.entry_id}_gateway_{NEW_GATEWAY}")
        == "meshtastic.old_gateway"
    )
    assert (
        entity_registry.async_get_entity_id("meshtastic", DOMAIN, f"{entry.entry_id}_channel_{NEW_GATEWAY}_0")
        == "meshtastic.old_channel"
    )
    assert (
        entity_registry.async_get_entity_id("meshtastic", DOMAIN, f"{entry.entry_id}_messages_{NEW_GATEWAY}_dm")
        == "meshtastic.old_messages"
    )
    assert (
        entity_registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_sensor_{NEW_GATEWAY}_node_snr")
        == "sensor.occupied_snr"
    )
    assert (
        entity_registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_sensor_{GATEWAY_NUM}_node_snr")
        == "sensor.old_gateway_snr"
    )


async def test_a_missing_old_device_with_the_new_number_taken_still_follows(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # no device at the old number, so there is nothing to merge: the device at the new
    # number is the same node's, and the follow goes ahead
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    new_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(NEW_PEER))}, name="Peer"
    )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="old_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.options[CONF_OPTION_FILTER_NODES] == [{"id": NEW_PEER, "name": "Peer", "public_key": PEER_KEY}]
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == "notify.old_peer"
    destination = device_registry.async_get_device_by_identifier((DOMAIN, str(NEW_PEER)), entry.entry_id)
    assert destination.id == new_device.id


async def test_a_refused_renumber_with_both_numbers_selected_still_refreshes_both_devices(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # only removal is guarded for a refused renumber: selected devices at both numbers
    # still get their name and serial refreshed
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [
                {"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY},
                {"id": NEW_PEER, "name": "Peer new"},
            ]
        }
    )
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    for num in (PEER_NUM, NEW_PEER):
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, str(num))},
            name="Stale",
            serial_number="!stale",
        )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer"),
        NEW_PEER: make_node(NEW_PEER, "Peer new", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    old = device_registry.async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    new = device_registry.async_get_device_by_identifier((DOMAIN, str(NEW_PEER)), entry.entry_id)
    assert (old.name, old.serial_number) == ("Peer", f"!{PEER_NUM:08x}")
    assert (new.name, new.serial_number) == ("Peer new", f"!{NEW_PEER:08x}")


async def test_a_refused_renumber_keeps_the_detected_nodes_key(hass: HomeAssistant, fake_client: FakeClient) -> None:
    # refused move with a different radio now at the old number: the stored key must stay
    # the detected node's, or the refusal cannot be found again on the next setup
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    for num in (PEER_NUM, NEW_PEER):
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(num))}, name="Peer"
        )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Other radio", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.options[CONF_OPTION_FILTER_NODES] == [{"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]
    assert device_registry.async_get_device_by_identifier((DOMAIN, str(NEW_PEER)), entry.entry_id) is not None


async def test_a_missing_notify_key_is_seeded_from_the_filter_key_not_the_node_db(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # the selection retains the peer's key but no notify key was saved, and a different
    # radio now sits at the peer's number: seeding from the node DB would record the
    # replacement's key and the live path would move the peer's entity to it
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [
                {"id": GATEWAY_NUM, "name": "Gateway"},
                {"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY},
            ]
        }
    )
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="mesh_peer", config_entry=entry
    )
    replacement_key = base64.b64encode(bytes(range(200, 232))).decode()
    replacement_num = canonical(replacement_key)
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Replacement", replacement_key),
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: replacement_num,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(replacement_num, "Replacement", replacement_key),
        },
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == "notify.mesh_peer"
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{replacement_num}") != (
        "notify.mesh_peer"
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    keys = await async_load_notify_node_keys(hass, entry.entry_id)
    assert keys.get(PEER_NUM) == PEER_KEY


async def test_the_old_notify_key_is_kept_when_its_entity_did_not_move(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # the destination notify id is already taken, so the rewrite leaves the old entity
    # at the old number; its key must stay there too, or it can never be followed once
    # the radio forgets the old record
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    await async_save_notify_node_keys(hass, entry.entry_id, {PEER_NUM: PEER_KEY})
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="old_peer", config_entry=entry
    )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{NEW_PEER}", suggested_object_id="new_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == "notify.old_peer"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    keys = await async_load_notify_node_keys(hass, entry.entry_id)
    assert keys.get(PEER_NUM) == PEER_KEY


@pytest.mark.usefixtures("fake_client")
async def test_a_live_moved_notify_target_still_gets_name_updates(hass: HomeAssistant) -> None:
    # selected notifications: after a live move only the old number is selected, so
    # updates at the new number must still reach the moved entity
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [
                {"id": GATEWAY_NUM, "name": "Gateway"},
                {"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY},
            ],
            CONF_OPTION_NOTIFY_PLATFORM: {CONF_OPTION_NOTIFY_PLATFORM_NODES: ConfigOptionNotifyPlatformNodes.SELECTED},
        }
    )
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    notify_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert notify_id is not None

    for name in ("Peer", "Renamed"):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_NODE_UPDATED,
            {
                ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
                ATTR_EVENT_MESHTASTIC_API_NODE: NEW_PEER,
                ATTR_EVENT_MESHTASTIC_API_DATA: make_node(NEW_PEER, name, PEER_KEY),
            },
        )
        await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == notify_id
    state = hass.states.get(notify_id)
    assert state is not None
    assert state.attributes["friendly_name"] == "Node Renamed"
    # the stored selection still holds the old number for setup to migrate
    assert [el["id"] for el in entry.options[CONF_OPTION_FILTER_NODES]] == [GATEWAY_NUM, PEER_NUM]


@pytest.mark.usefixtures("fake_client")
async def test_a_completed_live_move_does_not_authorize_moving_a_successor(hass: HomeAssistant) -> None:
    # after the peer's entity moves live, a different radio gets its own entity at the
    # vacated number; the retained old key is the setup migration mapping, not evidence
    # that the successor's entity belongs to the peer
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    notify_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert notify_id is not None

    successor_key = base64.b64encode(bytes(range(200, 232))).decode()
    updates = [
        (NEW_PEER, "Peer", PEER_KEY),
        (PEER_NUM, "Successor", successor_key),
    ]
    for num, name, key in updates:
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_NODE_UPDATED,
            {
                ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
                ATTR_EVENT_MESHTASTIC_API_NODE: num,
                ATTR_EVENT_MESHTASTIC_API_DATA: make_node(num, name, key),
            },
        )
        await hass.async_block_till_done()
    successor_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert successor_id is not None
    assert successor_id != notify_id

    # the peer's canonical entity goes away; its next update must not move the successor
    entity_registry.async_remove(notify_id)
    await hass.async_block_till_done()
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: NEW_PEER,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(NEW_PEER, "Peer", PEER_KEY),
        },
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == successor_id
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") != successor_id


@pytest.mark.usefixtures("fake_client")
async def test_a_successor_at_the_old_number_survives_a_reload(hass: HomeAssistant, fake_client: FakeClient) -> None:
    # the peer moves live, a different radio then gets its own entity at the vacated
    # number, and the peer's canonical entity is removed: on reload the retained
    # old-to-new mapping must not rewrite the successor's entity onto the peer
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    notify_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert notify_id is not None

    successor_key = base64.b64encode(bytes(range(200, 232))).decode()
    for num, name, key in ((NEW_PEER, "Peer", PEER_KEY), (PEER_NUM, "Successor", successor_key)):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_NODE_UPDATED,
            {
                ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
                ATTR_EVENT_MESHTASTIC_API_NODE: num,
                ATTR_EVENT_MESHTASTIC_API_DATA: make_node(num, name, key),
            },
        )
        await hass.async_block_till_done()
    successor_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}")
    assert successor_id is not None
    assert successor_id != notify_id

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    keys = await async_load_notify_node_keys(hass, entry.entry_id)
    # the successor's entity keeps its own key; the peer's key sits at its new number
    assert keys.get(PEER_NUM) == successor_key
    assert keys.get(NEW_PEER) == PEER_KEY

    entity_registry.async_remove(notify_id)
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Successor", successor_key),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == successor_id
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") != successor_id


async def test_a_legacy_unselected_entity_is_not_bound_to_the_radio_now_at_its_number(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # an entity from before keys were kept, with no saved key: the radio the gateway
    # now lists at its number may be a replacement, so recording its key would carry
    # the existing automation to the replacement when the replacement renumbers
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    entity_registry = er.async_get(hass)
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="mesh_peer", config_entry=entry
    )
    replacement_key = base64.b64encode(bytes(range(200, 232))).decode()
    replacement_num = canonical(replacement_key)
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Replacement", replacement_key),
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: replacement_num,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(replacement_num, "Replacement", replacement_key),
        },
    )
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") == "notify.mesh_peer"
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{replacement_num}") != (
        "notify.mesh_peer"
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    keys = await async_load_notify_node_keys(hass, entry.entry_id)
    assert keys.get(PEER_NUM) != replacement_key


async def test_a_refused_move_keeps_the_old_target_and_can_retry_once_the_device_is_gone(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    # an occupied destination device refuses the move: setup must not create a
    # canonical notify entity of its own, or that row blocks the retry forever once
    # the device obstruction is cleared, and the old automation loses its live target
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    occupied = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(NEW_PEER))}, name="Occupied"
    )
    entity_registry.async_get_or_create(
        "notify", DOMAIN, f"meshtastic_node_{PEER_NUM}", suggested_object_id="old_peer", config_entry=entry
    )
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
        NEW_PEER: make_node(NEW_PEER, "Peer", PEER_KEY),
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("notify.old_peer")
    assert state is not None
    assert state.state != "unavailable"
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    device_registry.async_remove_device(occupied.id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") is None
    assert entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{NEW_PEER}") == "notify.old_peer"
