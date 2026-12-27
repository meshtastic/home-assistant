# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Hops, SNR and the MQTT mark of a node follow its packets, by the rules of NodeDB::updateFrom in the firmware."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import async_capture_events

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2
from custom_components.meshtastic.api import EVENT_MESHTASTIC_API_NODE_DISCOVERED, EVENT_MESHTASTIC_API_NODE_UPDATED

from .conftest import GATEWAY_NUM, PEER_NUM
from .test_interface_reboot import FakeRadio, collect_node_updates, node_packet, settle

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.meshtastic.coordinator import MeshtasticDataUpdateCoordinator

NOW = int(time.time())
LORA = mesh_pb2.MeshPacket.TransportMechanism.TRANSPORT_LORA
MY_INFO = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))


def text(from_id: int = PEER_NUM, *, bitfield: int | None = None, **fields: Any) -> mesh_pb2.FromRadio:
    from_radio = mesh_pb2.FromRadio(packet=mesh_pb2.MeshPacket(**{"rx_time": NOW, **fields}))
    setattr(from_radio.packet, "from", from_id)
    if not from_radio.packet.encrypted:
        from_radio.packet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
        from_radio.packet.decoded.payload = b"hi"
        if bitfield is not None:
            from_radio.packet.decoded.bitfield = bitfield
    return from_radio


@pytest.fixture
async def radio() -> FakeRadio:
    peer = node_packet(PEER_NUM, "Peer")
    peer.node_info.hops_away = 1
    peer.node_info.snr = 5.5
    radio = FakeRadio()
    radio.config_stream_packets = [[MY_INFO, node_packet(GATEWAY_NUM, "Gateway"), peer]]
    return radio


@pytest.fixture
async def interface(radio: FakeRadio) -> AsyncIterator[MeshInterface]:
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    yield interface
    await interface.stop()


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


@pytest.mark.parametrize(
    ("packet", "hops"),
    [
        (text(hop_start=5, hop_limit=2), 3),
        (text(hop_start=3, hop_limit=3), 0),
        (text(hop_start=0, hop_limit=0, bitfield=0), 0),
        (text(hop_start=0, hop_limit=0), 1),
        (text(hop_start=0, hop_limit=3), 1),
        (text(hop_start=2, hop_limit=3), 1),
        (text(hop_start=5, hop_limit=2, encrypted=b"x"), 1),
    ],
    ids=["relayed", "direct", "direct-zero-hop", "old-firmware", "old-firmware-limit", "invalid", "encrypted"],
)
async def test_hops_follow_a_packet_that_tells_them(
    radio: FakeRadio, interface: MeshInterface, packet: mesh_pb2.FromRadio, hops: int
) -> None:
    updates = collect_node_updates(interface)

    radio.receive(packet)
    await settle()

    assert interface.nodes()[PEER_NUM]["hopsAway"] == hops
    assert updates[-1][1]["hopsAway"] == hops


async def test_snr_is_kept_when_a_packet_has_none(radio: FakeRadio, interface: MeshInterface) -> None:
    radio.receive(text(via_mqtt=True))
    await settle()
    assert interface.nodes()[PEER_NUM]["snr"] == 5.5
    assert interface.nodes()[PEER_NUM]["viaMqtt"] is True

    radio.receive(text(rx_snr=-2.25, rx_rssi=-90))
    await settle()
    assert interface.nodes()[PEER_NUM]["snr"] == -2.25
    assert interface.nodes()[PEER_NUM]["viaMqtt"] is False


async def test_an_snr_of_zero_is_a_reading(radio: FakeRadio, interface: MeshInterface) -> None:
    updates = collect_node_updates(interface)

    radio.receive(text(rx_snr=0, rx_rssi=-90, transport_mechanism=LORA))
    await settle()

    assert interface.nodes()[PEER_NUM]["snr"] == 0
    assert updates[-1][1]["snr"] == 0


@pytest.mark.parametrize("rx_time", [NOW, 0], ids=["time known", "time unknown"])
async def test_history_replayed_after_connecting_changes_no_reception_values(
    radio: FakeRadio, interface: MeshInterface, rx_time: int
) -> None:
    radio.receive(text(hop_start=7, hop_limit=2, rx_snr=-2.25, rx_rssi=-90, via_mqtt=True, transport_mechanism=LORA))
    await settle()

    radio.receive(text(rx_time=rx_time, hop_start=3, hop_limit=0, rx_snr=1.5, transport_mechanism=LORA))
    await settle()

    node = interface.nodes()[PEER_NUM]
    assert (node["hopsAway"], node["snr"], node["viaMqtt"]) == (5, -2.25, True)


async def test_hops_follow_a_packet_the_gateway_could_not_timestamp(radio: FakeRadio, interface: MeshInterface) -> None:
    updates = collect_node_updates(interface)

    radio.receive(text(rx_time=0, hop_start=5, hop_limit=2))
    radio.receive(text(rx_time=0, hop_start=5, hop_limit=2))
    await settle()

    assert interface.nodes()[PEER_NUM]["hopsAway"] == 3
    assert "lastHeard" not in interface.nodes()[PEER_NUM]
    assert len(updates) == 1


async def test_the_gateway_has_no_hops_to_itself(radio: FakeRadio, interface: MeshInterface) -> None:
    radio.receive(text(GATEWAY_NUM, hop_start=3, hop_limit=3, rx_snr=1))
    await settle()

    node = interface.nodes()[GATEWAY_NUM]
    assert node["lastHeard"] == NOW
    assert not {"hopsAway", "snr"} & node.keys()
    assert not node.get("viaMqtt")


async def test_hops_of_a_packet_during_a_reconnect_are_kept(radio: FakeRadio, interface: MeshInterface) -> None:
    radio.config_stream_packets = [[MY_INFO, text(hop_start=5, hop_limit=2)]]

    await interface._reconnect_while_running(force=True)

    assert interface.nodes()[PEER_NUM]["hopsAway"] == 3


async def test_a_full_node_record_clears_the_mqtt_mark(radio: FakeRadio, interface: MeshInterface) -> None:
    updates = collect_node_updates(interface)
    radio.receive(text(via_mqtt=True))
    await settle()
    assert interface.nodes()[PEER_NUM]["viaMqtt"] is True

    radio.receive(node_packet(PEER_NUM, "Peer"))
    radio.receive(text(encrypted=b"x"))
    await settle()

    assert interface.nodes()[PEER_NUM]["viaMqtt"] is False
    assert updates[-1][1]["viaMqtt"] is False


async def test_a_reconnect_clears_the_mqtt_mark(radio: FakeRadio, interface: MeshInterface) -> None:
    radio.receive(text(via_mqtt=True))
    await settle()
    updates = collect_node_updates(interface)
    radio.config_stream_packets = [[MY_INFO, node_packet(GATEWAY_NUM, "Gateway"), node_packet(PEER_NUM, "Peer")]]

    await interface._reconnect_while_running(force=True)
    await settle()

    assert interface.nodes()[PEER_NUM]["viaMqtt"] is False
    assert updates[-1][1]["viaMqtt"] is False


async def test_a_packet_from_a_node_without_snr_or_time_is_still_processed(radio: FakeRadio) -> None:
    radio.config_stream_packets = [[MY_INFO, node_packet(GATEWAY_NUM, "Gateway"), node_packet(PEER_NUM, "Peer")]]
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        updates = collect_node_updates(interface)

        radio.receive(text(rx_time=0, hop_start=5, hop_limit=2))
        await settle()
        radio.receive(text(hop_start=5, hop_limit=1))
        await settle()

        assert [update["hopsAway"] for _, update in updates] == [3, 4]
        assert interface.nodes()[PEER_NUM]["lastHeard"] == NOW
        assert "snr" not in interface.nodes()[PEER_NUM]
    finally:
        await interface.stop()


async def reconnect_after_interrupted_exchange(
    radio: FakeRadio, live: list[mesh_pb2.FromRadio], retry: list[mesh_pb2.FromRadio]
) -> tuple[dict[str, Any], list[tuple[int, dict]]]:
    """Receive packets during an exchange that never completes, and return their sender after the next one."""
    from_id = getattr(live[0].packet, "from")
    gateway = [MY_INFO, node_packet(GATEWAY_NUM, "Gateway")]
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [[*gateway, node_packet(PEER_NUM, "Peer")], [*gateway, *retry]]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    updates = collect_node_updates(interface)
    await interface.start()
    try:
        for _ in range(500):
            if PEER_NUM in interface.nodes():
                break
            await asyncio.sleep(0.01)
        assert not interface._connected_node_ready.is_set()
        for packet in live:
            radio.receive(packet)
            await settle()

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()
        return dict(interface.nodes()[from_id]), updates
    finally:
        await interface.stop()


def announcement(**fields: Any) -> mesh_pb2.FromRadio:
    from_radio = text(PEER_NUM + 1, **fields)
    from_radio.packet.decoded.portnum = portnums_pb2.PortNum.NODEINFO_APP
    from_radio.packet.decoded.payload = mesh_pb2.User(long_name="New").SerializeToString()
    return from_radio


LIVE = {"hop_start": 5, "hop_limit": 2, "rx_snr": -2.25, "rx_rssi": -90, "via_mqtt": True}


@pytest.mark.parametrize(
    ("retry", "expected"),
    [
        ([], (3, -2.25, True)),
        ([node_packet(PEER_NUM, "Peer")], (3, -2.25, False)),
        ([node_packet(PEER_NUM, "Peer"), text(hop_start=4, hop_limit=0)], (4, -2.25, False)),
    ],
    ids=["not reported again", "reported without them", "heard again"],
)
async def test_how_a_node_was_heard_survives_an_interrupted_exchange(
    radio: FakeRadio, retry: list[mesh_pb2.FromRadio], expected: tuple[int, float, bool]
) -> None:
    node, updates = await reconnect_after_interrupted_exchange(radio, [text(**LIVE)], retry)

    assert (node["hopsAway"], node["snr"], node["viaMqtt"]) == expected
    assert node["lastHeard"] == NOW
    assert [update for num, update in updates if num == PEER_NUM][-1]["viaMqtt"] is expected[2]


async def test_a_live_value_that_the_interrupted_exchange_reported_too_is_kept(radio: FakeRadio) -> None:
    record = node_packet(PEER_NUM, "Peer")
    record.node_info.hops_away = 4
    live = [text(**LIVE), record, text(rx_time=0, hop_start=5, hop_limit=1)]

    node, updates = await reconnect_after_interrupted_exchange(radio, live, [node_packet(PEER_NUM, "Peer")])

    assert (node["hopsAway"], node["snr"], node["viaMqtt"]) == (4, -2.25, False)
    assert len([num for num, _ in updates if num == PEER_NUM]) == 3


async def test_a_packet_that_tells_nothing_does_not_keep_its_sender(radio: FakeRadio) -> None:
    with pytest.raises(KeyError):
        await reconnect_after_interrupted_exchange(radio, [text(rx_time=0, encrypted=b"x")], [])


async def test_how_a_new_node_was_heard_survives_an_interrupted_exchange(radio: FakeRadio) -> None:
    node, _ = await reconnect_after_interrupted_exchange(radio, [announcement(**LIVE)], [])

    assert (node["hopsAway"], node["snr"], node["viaMqtt"], node["lastHeard"]) == (3, -2.25, True, NOW)


async def test_a_later_announcement_replaces_how_a_node_was_heard_before(radio: FakeRadio) -> None:
    again = announcement(rx_time=0, hop_start=5, hop_limit=4)

    node, _ = await reconnect_after_interrupted_exchange(radio, [announcement(**LIVE)], [again])

    assert (node["hopsAway"], node["snr"], node["viaMqtt"], node["lastHeard"]) == (1, -2.25, False, NOW)


async def test_the_mqtt_mark_reaches_home_assistant_and_is_cleared_there(
    hass: HomeAssistant, radio: FakeRadio, coordinator: MeshtasticDataUpdateCoordinator
) -> None:
    announcement = text(via_mqtt=True)
    announcement.packet.decoded.portnum = portnums_pb2.PortNum.NODEINFO_APP
    announcement.packet.decoded.payload = mesh_pb2.User(long_name="Peer").SerializeToString()
    radio.receive(announcement)
    await settle()
    await hass.async_block_till_done()
    assert coordinator.data[PEER_NUM]["viaMqtt"] is True

    radio.receive(text(hop_start=3, hop_limit=3))
    await settle()
    await hass.async_block_till_done()
    assert coordinator.data[PEER_NUM]["viaMqtt"] is False
    assert coordinator.data[PEER_NUM]["hopsAway"] == 0
    assert coordinator.data[PEER_NUM]["snr"] == 5.5


async def test_an_snr_of_zero_reaches_home_assistant(
    hass: HomeAssistant, radio: FakeRadio, coordinator: MeshtasticDataUpdateCoordinator
) -> None:
    assert coordinator.data[PEER_NUM]["snr"] == 5.5

    radio.receive(text(rx_snr=0, rx_rssi=-90, transport_mechanism=LORA))
    await settle()
    await hass.async_block_till_done()

    assert coordinator.data[PEER_NUM]["snr"] == 0


@pytest.mark.usefixtures("coordinator")
async def test_a_node_first_heard_over_mqtt_is_discovered_with_its_reception(
    hass: HomeAssistant, radio: FakeRadio
) -> None:
    discovered = async_capture_events(hass, EVENT_MESHTASTIC_API_NODE_DISCOVERED)
    new_node = PEER_NUM + 1
    announcement = text(new_node, via_mqtt=True, hop_start=5, hop_limit=2, rx_snr=-2.25, rx_rssi=-90)
    announcement.packet.decoded.portnum = portnums_pb2.PortNum.NODEINFO_APP
    announcement.packet.decoded.payload = mesh_pb2.User(long_name="New").SerializeToString()

    radio.receive(announcement)
    await settle()
    await hass.async_block_till_done()

    data = discovered[0].data["data"]
    assert (data["viaMqtt"], data["hopsAway"], data["snr"], data["lastHeard"]) == (True, 3, -2.25, NOW)


async def test_an_announcement_is_published_with_the_identity_it_brings(
    hass: HomeAssistant, radio: FakeRadio, coordinator: MeshtasticDataUpdateCoordinator
) -> None:
    def announce(key: bytes, name: str, **fields: Any) -> mesh_pb2.FromRadio:
        packet = text(**fields)
        packet.packet.decoded.portnum = portnums_pb2.PortNum.NODEINFO_APP
        packet.packet.decoded.payload = mesh_pb2.User(long_name=name, public_key=key).SerializeToString()
        return packet

    radio.receive(announce(b"\x01" * 32, "Old", hop_start=3, hop_limit=2, rx_snr=5.5, rx_rssi=-90))
    await settle()
    await hass.async_block_till_done()
    old_key = coordinator.data[PEER_NUM]["user"]["publicKey"]
    events = async_capture_events(hass, EVENT_MESHTASTIC_API_NODE_UPDATED)

    radio.receive(announce(b"\x02" * 32, "New", hop_start=5, hop_limit=2, rx_snr=-2.25, rx_rssi=-90, via_mqtt=True))
    await settle()
    await hass.async_block_till_done()

    records = [event.data["data"] for event in events if event.data["node"] == PEER_NUM]
    assert records
    for record in records:
        assert record["user"]["longName"] == "New"
        assert record["user"]["publicKey"] != old_key
    received = [(r["hopsAway"], r["snr"], r["viaMqtt"]) for r in records if "hopsAway" in r]
    assert received == [(3, -2.25, True)]
