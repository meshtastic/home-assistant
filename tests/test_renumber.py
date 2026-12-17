# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Following nodes whose number changed (firmware 2.8: crc32 of the public key)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic.const import CONF_OPTION_FILTER_NODES, DOMAIN
from custom_components.meshtastic.renumber import (
    canonical_node_num,
    find_renumbered_nodes,
    is_same_gateway,
    notify_node_num,
    rewrite_unique_id,
    stale_renumbered_nums,
)

from .conftest import GATEWAY_KEY, GATEWAY_NUM, PEER_KEY, PEER_NUM, FakeClient, canonical, make_entry, make_node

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


@pytest.mark.usefixtures("fake_client")
async def test_an_unselected_gateway_keeps_its_named_device_across_setups(hass: HomeAssistant) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]})
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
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
