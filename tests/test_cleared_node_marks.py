# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A mark of a node that was cleared on the radio is cleared here too."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface

from .conftest import PEER_NUM
from .test_interface_reboot import FakeRadio, node_packet, settle

if TYPE_CHECKING:
    from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2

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
