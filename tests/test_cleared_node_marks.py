# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A mark of a node that was cleared on the radio is cleared here too."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import async_capture_events

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2

from .conftest import GATEWAY_NUM, PEER_NUM
from .test_interface_reboot import FakeRadio, node_packet, settle

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.meshtastic.coordinator import MeshtasticDataUpdateCoordinator

MARKS = {
    "is_favorite": "isFavorite",
    "is_ignored": "isIgnored",
    "is_muted": "isMuted",
    "is_key_manually_verified": "isKeyManuallyVerified",
    "via_mqtt": "viaMqtt",
}


def peer(*marks: str, channel: int = 0) -> mesh_pb2.FromRadio:
    packet = node_packet(PEER_NUM, "Peer")
    packet.node_info.channel = channel
    packet.node_info.snr = 5.5
    for mark in marks:
        setattr(packet.node_info, mark, True)
    return packet


@pytest.mark.parametrize("live", [True, False], ids=["live", "reconnect"])
async def test_cleared_marks_do_not_survive_the_next_record(*, live: bool) -> None:
    radio = FakeRadio()
    radio.config_stream_packets = [[peer(*MARKS, channel=2)]]
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    try:
        assert all(interface.nodes()[PEER_NUM][mark] for mark in MARKS.values())

        if live:
            radio.receive(peer("is_muted"))
            await settle()
        else:
            radio.config_stream_packets = [[peer("is_muted")]]
            await interface._reconnect_while_running(force=True)

        node = interface.nodes()[PEER_NUM]
        assert {mark for mark in MARKS.values() if node.get(mark)} == {"isMuted"}
        assert not node.get("channel")
        assert node["user"]["longName"] == "Peer"
    finally:
        await interface.stop()


async def test_a_record_without_readings_keeps_them() -> None:
    radio = FakeRadio()
    first = peer()
    first.node_info.last_heard = 100
    first.node_info.position.latitude_i = 1
    first.node_info.position.longitude_i = 2
    radio.config_stream_packets = [[first], [node_packet(PEER_NUM, "Peer")]]
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    try:
        await interface._reconnect_while_running(force=True)

        node = interface.nodes()[PEER_NUM]
        assert (node["snr"], node["lastHeard"]) == (5.5, 100)
        assert node["position"] == {"latitudeI": 1, "longitudeI": 2}
    finally:
        await interface.stop()


@pytest.fixture
async def radio() -> FakeRadio:
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    radio.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), peer(*MARKS, channel=2)]]
    return radio


@pytest.fixture
async def coordinator(
    hass: HomeAssistant, entry: MockConfigEntry, radio: FakeRadio
) -> AsyncIterator[MeshtasticDataUpdateCoordinator]:
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry.runtime_data.coordinator
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_home_assistant_clears_the_marks_with_the_record(
    hass: HomeAssistant, radio: FakeRadio, coordinator: MeshtasticDataUpdateCoordinator
) -> None:
    radio.receive(peer("is_muted"))
    await settle()
    await hass.async_block_till_done()

    node = coordinator.data[PEER_NUM]
    assert {mark for mark in MARKS.values() if node.get(mark)} == {"isMuted"}
    assert node["channel"] == 0


async def test_home_assistant_clears_the_marks_after_a_reconnect(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    radio: FakeRadio,
    coordinator: MeshtasticDataUpdateCoordinator,
) -> None:
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    radio.config_stream_packets = [[my_info, peer("is_muted")]]
    await entry.runtime_data.client._interface._reconnect_while_running(force=True)
    await hass.async_block_till_done()

    assert {mark for mark in MARKS.values() if coordinator.data[PEER_NUM].get(mark)} == {"isMuted"}


@pytest.mark.parametrize("rebooted", [False, True], ids=["known", "after a reboot"])
async def test_an_announcement_over_the_air_keeps_the_marks(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    radio: FakeRadio,
    coordinator: MeshtasticDataUpdateCoordinator,
    *,
    rebooted: bool,
) -> None:
    if rebooted:
        entry.runtime_data.client._interface._node_database.pop(PEER_NUM)
    announcement = mesh_pb2.FromRadio()
    setattr(announcement.packet, "from", PEER_NUM)
    announcement.packet.decoded.portnum = portnums_pb2.PortNum.NODEINFO_APP
    announcement.packet.decoded.payload = mesh_pb2.User(long_name="Renamed").SerializeToString()
    radio.receive(announcement)
    await settle()
    await hass.async_block_till_done()

    node = coordinator.data[PEER_NUM]
    assert node["user"]["longName"] == "Renamed"
    assert {mark for mark in MARKS.values() if node[mark]} == {*MARKS.values()} - {"viaMqtt"}
    assert node["channel"] == 2


@pytest.mark.parametrize("live", [True, False], ids=["live", "reconnect"])
async def test_an_event_leaves_out_what_is_not_set(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    radio: FakeRadio,
    coordinator: MeshtasticDataUpdateCoordinator,
    *,
    live: bool,
) -> None:
    events = async_capture_events(hass, "meshtastic_api_node_updated")
    if live:
        radio.receive(peer("is_muted"))
        await settle()
    else:
        my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
        radio.config_stream_packets = [[my_info, peer("is_muted")]]
        await entry.runtime_data.client._interface._reconnect_while_running(force=True)
    await hass.async_block_till_done()

    records = [event.data["data"] for event in events if event.data["node"] == PEER_NUM]
    assert records
    assert all({*MARKS.values(), "channel"} & record.keys() == {"isMuted", "viaMqtt"} for record in records)
    assert not any(record["viaMqtt"] for record in records)
    assert not coordinator.data[PEER_NUM]["isFavorite"]
