# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A role or counter that protobuf leaves out because it is the default is shown, not unknown."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import STATE_UNKNOWN

from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2
from custom_components.meshtastic.const import DOMAIN
from custom_components.meshtastic.field_metadata import node_role

from .conftest import GATEWAY_NUM, PEER_NUM
from .test_interface_reboot import FakeRadio, node_packet, settle

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State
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

    states = _roles(hass, entity_registry)
    assert states
    assert {state.state for state in states} == {"CLIENT"}
    assert all(state.attributes["role_label"] for state in states)


def _roles(hass: HomeAssistant, entity_registry: EntityRegistry) -> list[State]:
    return [
        hass.states.get(entity.entity_id)
        for entity in entity_registry.entities.values()
        if entity.platform == DOMAIN and entity.unique_id.endswith("node_role") and str(PEER_NUM) in entity.unique_id
    ]


def _from_peer(port_num: portnums_pb2.PortNum.ValueType, payload: bytes, rx_time: int = 0) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    setattr(packet.packet, "from", PEER_NUM)
    packet.packet.rx_time = rx_time
    packet.packet.decoded.portnum = port_num
    packet.packet.decoded.payload = payload
    return packet


TELEMETRY = telemetry_pb2.Telemetry(device_metrics=telemetry_pb2.DeviceMetrics(battery_level=50))


@pytest.mark.parametrize(
    "heard",
    [
        _from_peer(portnums_pb2.PortNum.TELEMETRY_APP, TELEMETRY.SerializeToString()),
        _from_peer(portnums_pb2.PortNum.TEXT_MESSAGE_APP, b"hi", rx_time=1_700_000_000),
    ],
    ids=["telemetry", "text"],
)
async def test_a_node_has_no_role_until_it_introduces_itself(
    hass: HomeAssistant, entry: MockConfigEntry, entity_registry: EntityRegistry, heard: mesh_pb2.FromRadio
) -> None:
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    unknown = mesh_pb2.FromRadio(node_info=mesh_pb2.NodeInfo(num=PEER_NUM))
    radio.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), unknown]]
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert {state.state for state in _roles(hass, entity_registry)} == {STATE_UNKNOWN}

        radio.receive(heard)
        await settle()
        await hass.async_block_till_done()
        assert {state.state for state in _roles(hass, entity_registry)} == {STATE_UNKNOWN}

        user = mesh_pb2.User(id="!22222222", long_name="Peer")
        radio.receive(_from_peer(portnums_pb2.PortNum.NODEINFO_APP, user.SerializeToString()))
        await settle()
        await hass.async_block_till_done()
        assert {state.state for state in _roles(hass, entity_registry)} == {"CLIENT"}
        assert await hass.config_entries.async_unload(entry.entry_id)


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
