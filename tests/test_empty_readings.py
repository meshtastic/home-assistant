# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A packet that carries no reading leaves what is known about the node alone."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2
from custom_components.meshtastic.api import EVENT_MESHTASTIC_API_POSITION

from .conftest import PEER_NUM
from .test_interface_reboot import FakeRadio, collect_node_updates, node_packet, settle

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from google.protobuf.message import Message
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import FakeClient

NOW = int(time.time())
KNOWN_POSITION = {"latitudeI": 10, "longitudeI": 20, "latitude": 1.0, "longitude": 2.0}


def packet(message: Message) -> mesh_pb2.FromRadio:
    is_position = isinstance(message, mesh_pb2.Position)
    from_radio = mesh_pb2.FromRadio()
    setattr(from_radio.packet, "from", PEER_NUM)
    from_radio.packet.rx_time = NOW
    from_radio.packet.decoded.portnum = (
        portnums_pb2.PortNum.POSITION_APP if is_position else portnums_pb2.PortNum.TELEMETRY_APP
    )
    from_radio.packet.decoded.payload = message.SerializeToString()
    return from_radio


@pytest.fixture
async def radio() -> FakeRadio:
    peer = node_packet(PEER_NUM, "Peer")
    peer.node_info.position.latitude_i = 10
    peer.node_info.position.longitude_i = 20
    peer.node_info.device_metrics.battery_level = 88
    radio = FakeRadio()
    radio.config_stream_packets = [[peer]]
    return radio


@pytest.fixture
async def interface(radio: FakeRadio) -> AsyncIterator[MeshInterface]:
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    yield interface
    await interface.stop()


@pytest.mark.parametrize(
    "message",
    [
        mesh_pb2.Position(),
        mesh_pb2.Position(time=NOW),
        mesh_pb2.Position(altitude=5, sats_in_view=3),
        telemetry_pb2.Telemetry(device_metrics=telemetry_pb2.DeviceMetrics()),
        telemetry_pb2.Telemetry(time=NOW, device_metrics=telemetry_pb2.DeviceMetrics()),
    ],
    ids=["position-request", "time-only", "no-coordinates", "telemetry-request", "telemetry-request-with-time"],
)
async def test_the_node_database_keeps_its_readings(
    radio: FakeRadio, interface: MeshInterface, message: Message
) -> None:
    updates = collect_node_updates(interface)

    radio.receive(packet(message))
    await settle()

    node = interface.nodes()[PEER_NUM]
    assert node["position"] == {"latitudeI": 10, "longitudeI": 20}
    assert node["deviceMetrics"] == {"batteryLevel": 88}
    assert node["lastHeard"] == NOW
    assert updates
    assert all(update["deviceMetrics"] and update["position"] for _, update in updates)


async def test_a_position_on_the_equator_is_a_reading(radio: FakeRadio, interface: MeshInterface) -> None:
    radio.receive(packet(mesh_pb2.Position(latitude_i=0, longitude_i=30)))
    await settle()

    assert interface.nodes()[PEER_NUM]["position"] == {"latitudeI": 0, "longitudeI": 30}


@pytest.mark.parametrize("data", [{}, {"time": NOW}, {"altitude": 5}])
async def test_the_coordinator_keeps_a_position(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry, data: dict[str, Any]
) -> None:
    fake_client.nodes[PEER_NUM]["position"] = KNOWN_POSITION
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_POSITION, {"config_entry_id": entry.entry_id, "node": PEER_NUM, "data": data}
    )
    await hass.async_block_till_done()

    assert entry.runtime_data.coordinator.data[PEER_NUM]["position"] == KNOWN_POSITION


@pytest.mark.parametrize(
    ("reading", "empty", "field"),
    [
        (mesh_pb2.Position(latitude_i=30, longitude_i=40), mesh_pb2.Position(), "position"),
        (
            telemetry_pb2.Telemetry(device_metrics=telemetry_pb2.DeviceMetrics(battery_level=42)),
            telemetry_pb2.Telemetry(device_metrics=telemetry_pb2.DeviceMetrics()),
            "deviceMetrics",
        ),
    ],
    ids=["position", "telemetry"],
)
async def test_an_empty_packet_after_an_interrupted_exchange_does_not_drop_a_reading(
    reading: Message, empty: Message, field: str
) -> None:
    peer = node_packet(PEER_NUM, "Peer")
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [[peer], [peer, packet(empty)]]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if PEER_NUM in interface.nodes():
                break
            await asyncio.sleep(0.01)
        radio.receive(packet(reading))
        await settle()
        known = interface.nodes()[PEER_NUM][field]

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        assert interface.nodes()[PEER_NUM][field] == known
    finally:
        await interface.stop()
