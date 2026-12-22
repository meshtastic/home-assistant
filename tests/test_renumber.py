# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Following nodes whose number changed (firmware 2.8: crc32 of the public key)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic.const import (
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_NODES,
    DOMAIN,
    ConfigOptionNotifyPlatformNodes,
)
from custom_components.meshtastic.renumber import (
    canonical_node_num,
    find_renumbered_nodes,
    is_same_gateway,
    rewrite_unique_id,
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
