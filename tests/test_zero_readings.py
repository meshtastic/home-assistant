# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A role or counter that protobuf leaves out because it is the default is shown, not unknown."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from homeassistant.const import STATE_UNKNOWN

from custom_components.meshtastic.const import DOMAIN
from custom_components.meshtastic.field_metadata import node_role

from .conftest import GATEWAY_NUM, PEER_NUM

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_registry import EntityRegistry
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import FakeClient

COUNTERS = {
    "numPacketsTx": "stats_packets_tx",
    "numPacketsRx": "stats_packets_rx",
    "numPacketsRxBad": "stats_packets_rx_bad",
    "numRxDupe": "stats_packets_rx_duplicate",
    "numTxRelay": "stats_packets_tx_relayed",
    "numTxRelayCanceled": "stats_packets_tx_relay_cancelled",
}


@pytest.mark.parametrize(
    ("user", "role"),
    [
        ({"longName": "Peer", "role": "ROUTER"}, "ROUTER"),
        ({"longName": "Peer", "hwModel": "TBEAM"}, "CLIENT"),
        ({"longName": "Peer"}, "CLIENT"),
        ({"longName": "Meshtastic 2222", "hwModel": "UNSET"}, None),
        ({}, None),
    ],
    ids=["router", "client", "client-without-model", "placeholder", "no-user"],
)
def test_role_of_a_node(user: dict[str, Any], role: str | None) -> None:
    assert node_role(user) == role


async def test_a_client_node_shows_its_role(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry, entity_registry: EntityRegistry
) -> None:
    fake_client.nodes[PEER_NUM]["user"]["hwModel"] = "TBEAM"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    states = [
        hass.states.get(entity.entity_id)
        for entity in entity_registry.entities.values()
        if entity.platform == DOMAIN and entity.unique_id.endswith("node_role") and str(PEER_NUM) in entity.unique_id
    ]
    assert states
    assert {state.state for state in states} == {"CLIENT"}
    assert all(state.attributes["role_label"] for state in states)


def _counters(hass: HomeAssistant, entity_registry: EntityRegistry) -> dict[str, str]:
    return {
        field: hass.states.get(entity.entity_id).state
        for entity in entity_registry.entities.values()
        for field, key in COUNTERS.items()
        if entity.platform == DOMAIN and entity.unique_id.endswith(key)
    }


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_counters_at_zero_are_zero_and_unknown_without_statistics(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry, entity_registry: EntityRegistry
) -> None:
    fake_client.nodes[GATEWAY_NUM]["localStats"] = {"uptimeSeconds": 60, "numPacketsTx": 7}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _counters(hass, entity_registry) == {**dict.fromkeys(COUNTERS, "0"), "numPacketsTx": "7"}

    del fake_client.nodes[GATEWAY_NUM]["localStats"]
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _counters(hass, entity_registry) == dict.fromkeys(COUNTERS, STATE_UNKNOWN)
