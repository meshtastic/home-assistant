# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Node notify entities: nodes that share a long name stay distinguishable."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic import notify
from custom_components.meshtastic.api import (
    ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID,
    ATTR_EVENT_MESHTASTIC_API_DATA,
    ATTR_EVENT_MESHTASTIC_API_NODE,
    EVENT_MESHTASTIC_API_NODE_UPDATED,
)
from custom_components.meshtastic.const import CONF_OPTION_NOTIFY_PLATFORM, CONF_OPTION_NOTIFY_PLATFORM_NODES, DOMAIN

from .conftest import FakeClient, make_entry, make_node

if TYPE_CHECKING:
    import pytest
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

OURS = 0x121207D5
THEIRS = 0x49B5B850
NAME = "juppidu145 Base"


def _entry() -> MockConfigEntry:
    return make_entry({CONF_OPTION_NOTIFY_PLATFORM: {CONF_OPTION_NOTIFY_PLATFORM_NODES: "all"}})


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _friendly(hass: HomeAssistant, node: int) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node}")
    assert entity_id is not None
    return hass.states.get(entity_id).attributes["friendly_name"]


async def _rename(hass: HomeAssistant, entry: MockConfigEntry, node: int, long_name: str) -> None:
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: entry.entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: node,
            ATTR_EVENT_MESHTASTIC_API_DATA: make_node(node, long_name),
        },
    )
    await hass.async_block_till_done()


async def test_nodes_with_the_same_long_name_carry_their_id(hass: HomeAssistant, fake_client: FakeClient) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, NAME)
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)

    assert _friendly(hass, OURS) == f"Node {NAME} (!121207d5)"
    assert _friendly(hass, THEIRS) == f"Node {NAME} (!49b5b850)"
    assert _friendly(hass, fake_client.gateway_num) == "Node Gateway"  # a name of its own is left as it is


async def test_a_rename_adds_and_removes_the_id(hass: HomeAssistant, fake_client: FakeClient) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, "andis test")
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    assert _friendly(hass, OURS) == f"Node {NAME}"

    await _rename(hass, entry, THEIRS, NAME)
    assert _friendly(hass, OURS) == f"Node {NAME} (!121207d5)"
    assert _friendly(hass, THEIRS) == f"Node {NAME} (!49b5b850)"

    await _rename(hass, entry, THEIRS, "andis test")
    assert _friendly(hass, OURS) == f"Node {NAME}"
    assert _friendly(hass, THEIRS) == "Node andis test"


async def test_a_name_stored_by_an_earlier_rename_is_told_apart_after_a_restart(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, NAME)
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stored = registry.async_get_or_create(
        "notify",
        DOMAIN,
        f"meshtastic_node_{THEIRS}",
        config_entry=entry,
        original_name="Node andis test",
        suggested_object_id="mesh_node_andis_test",
    )
    registry.async_update_entity(stored.entity_id, name=f"Node {NAME}")
    await _setup(hass, entry)

    assert _friendly(hass, THEIRS) == f"Node {NAME} (!49b5b850)"
    assert _friendly(hass, OURS) == f"Node {NAME} (!121207d5)"


async def test_a_name_the_user_chose_is_not_touched(hass: HomeAssistant, fake_client: FakeClient) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, NAME)
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stored = registry.async_get_or_create("notify", DOMAIN, f"meshtastic_node_{THEIRS}", config_entry=entry)
    registry.async_update_entity(stored.entity_id, name="Andi's node")
    await _setup(hass, entry)

    assert _friendly(hass, THEIRS) == "Andi's node"


async def test_a_long_name_that_reads_like_a_name_with_an_id_is_told_apart(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    imitator = 3
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, NAME)
    fake_client.nodes[imitator] = make_node(imitator, f"{NAME} (!121207d5)")
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)

    assert _friendly(hass, OURS) == f"Node {NAME} (!121207d5)"
    assert _friendly(hass, imitator) == f"Node {NAME} (!121207d5) (!00000003)"


async def test_a_chosen_name_ending_in_another_node_id_is_not_touched(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    entry = _entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stored = registry.async_get_or_create("notify", DOMAIN, f"meshtastic_node_{OURS}", config_entry=entry)
    registry.async_update_entity(stored.entity_id, name=f"Node {NAME} (!deadbeef)")
    await _setup(hass, entry)

    assert _friendly(hass, OURS) == f"Node {NAME} (!deadbeef)"


async def test_new_entity_ids_do_not_carry_the_node_id(hass: HomeAssistant, fake_client: FakeClient) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, NAME)
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)

    registry = er.async_get(hass)
    entity_ids = {registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{n}") for n in (OURS, THEIRS)}
    assert entity_ids == {"notify.mesh_node_juppidu145_base", "notify.mesh_node_juppidu145_base_2"}


async def test_a_name_the_user_chose_survives_a_node_rename(hass: HomeAssistant, fake_client: FakeClient) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{OURS}")
    registry.async_update_entity(entity_id, name="Andi's node")
    await hass.async_block_till_done()

    await _rename(hass, entry, OURS, "andis test")

    assert _friendly(hass, OURS) == "Andi's node"


def _registry_names(hass: HomeAssistant, node: int) -> tuple[str | None, str | None]:
    """Return the user's name and the integration's own name, as the registry holds them."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node}")
    assert entity_id is not None
    entry = registry.async_get(entity_id)
    return entry.name, entry.original_name


async def test_renames_leave_the_users_name_field_empty(hass: HomeAssistant, fake_client: FakeClient) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, "andis test")
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)

    await _rename(hass, entry, THEIRS, NAME)
    assert _registry_names(hass, OURS) == (None, f"Node {NAME} (!121207d5)")
    assert _registry_names(hass, THEIRS) == (None, f"Node {NAME} (!49b5b850)")

    await _rename(hass, entry, THEIRS, "andis test")
    assert _registry_names(hass, THEIRS) == (None, "Node andis test")
    assert _friendly(hass, THEIRS) == "Node andis test"


async def test_a_rename_while_unloaded_shows_the_new_name(hass: HomeAssistant, fake_client: FakeClient) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    fake_client.nodes[THEIRS] = make_node(THEIRS, "andis test")
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    await _rename(hass, entry, THEIRS, NAME)
    assert await hass.config_entries.async_unload(entry.entry_id)

    fake_client.nodes[THEIRS] = make_node(THEIRS, "moved on")
    await _setup(hass, entry)

    assert _friendly(hass, THEIRS) == "Node moved on"
    assert _friendly(hass, OURS) == f"Node {NAME}"


async def test_an_update_without_a_rename_names_nothing(
    hass: HomeAssistant, fake_client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_client.nodes[OURS] = make_node(OURS, NAME)
    entry = _entry()
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    passes = []
    monkeypatch.setattr(notify, "_async_name_node_entities", lambda *args: passes.append(args))

    await _rename(hass, entry, OURS, NAME)
    assert not passes

    await _rename(hass, entry, OURS, "andis test")
    assert len(passes) == 1
