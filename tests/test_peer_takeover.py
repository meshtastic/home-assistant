# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A different known key at a peer number does not inherit the old peer's readings."""

from __future__ import annotations

import asyncio
import base64
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from google.protobuf import json_format
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2
from custom_components.meshtastic.api import EVENT_MESHTASTIC_API_NODE_UPDATED, EVENT_MESHTASTIC_API_PACKET
from custom_components.meshtastic.const import DOMAIN

from .conftest import GATEWAY_NUM, PEER_NUM
from .test_interface_reboot import FakeRadio, announcement_packet, node_packet, position_packet, settle

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

OLD_KEY, NEW_KEY, THIRD_KEY = bytes(range(32)), bytes(range(32, 64)), bytes(range(64, 96))
READINGS = [
    "position",
    "deviceMetrics",
    "environmentMetrics",
    "localStats",
    "powerMetrics",
    "airQualityMetrics",
    "hostMetrics",
    "healthMetrics",
    "trafficManagementStats",
    "soilWaterMetrics",
    "time",
]


def old_peer() -> mesh_pb2.FromRadio:
    packet = node_packet(PEER_NUM, "Old peer", OLD_KEY)
    packet.node_info.position.latitude_i, packet.node_info.position.longitude_i = 481_370_000, 115_750_000
    packet.node_info.device_metrics.battery_level, packet.node_info.device_metrics.voltage = 88, 4.1
    packet.node_info.snr, packet.node_info.hops_away, packet.node_info.via_mqtt = 9.5, 5, True
    packet.node_info.last_heard = 1000
    return packet


async def started(radio: FakeRadio) -> MeshInterface:
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    return interface


async def test_a_live_announcement_from_a_replacement_clears_the_old_readings(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    radio.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), old_peer()]]
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator, interface = entry.runtime_data.coordinator, entry.runtime_data.client._interface
        for node in (interface._node_database[PEER_NUM], coordinator.data[PEER_NUM]):
            node.update({name: {"value": 1} for name in READINGS[2:]})

        heard_at = int(time.time())
        announcement = announcement_packet(PEER_NUM, "Replacement", heard_at, NEW_KEY)
        announcement.packet.rx_rssi, announcement.packet.rx_snr = -80, 2.5
        announcement.packet.hop_start, announcement.packet.hop_limit = 3, 1
        radio.receive(announcement)
        await settle()
        await hass.async_block_till_done()

        for node in (interface.nodes()[PEER_NUM], coordinator.data[PEER_NUM]):
            assert not {*READINGS} & node.keys()
            assert (node["snr"], node["hopsAway"], node["viaMqtt"], node["lastHeard"]) == (2.5, 2, False, heard_at)

        # empty answers and a coordinator refresh cannot bring the readings back
        empty_telemetry = telemetry_pb2.Telemetry(device_metrics=telemetry_pb2.DeviceMetrics()).SerializeToString()
        for portnum, payload in (
            (portnums_pb2.PortNum.POSITION_APP, mesh_pb2.Position().SerializeToString()),
            (portnums_pb2.PortNum.TELEMETRY_APP, empty_telemetry),
        ):
            empty = mesh_pb2.FromRadio()
            setattr(empty.packet, "from", PEER_NUM)
            empty.packet.decoded.portnum, empty.packet.decoded.payload = portnum, payload
            radio.receive(empty)
        await settle()
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        node = coordinator.data[PEER_NUM]
        assert not node.get("position")
        assert not node.get("deviceMetrics")
        assert not {*READINGS[2:]} & node.keys()
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("live", [True, False], ids=["full record", "reconnect"])
async def test_a_replacement_record_keeps_only_the_readings_it_supplies(*, live: bool) -> None:
    radio = FakeRadio()
    radio.config_stream_packets = [[old_peer()]]
    interface = await started(radio)
    try:
        interface._node_database[PEER_NUM].update({name: {"value": 1} for name in READINGS[2:]})
        replacement = node_packet(PEER_NUM, "Replacement", NEW_KEY)
        replacement.node_info.position.latitude_i = replacement.node_info.position.longitude_i = 0
        replacement.node_info.device_metrics.battery_level = replacement.node_info.hops_away = 0
        replacement.node_info.last_heard = 2000
        if live:
            radio.receive(replacement)
            await settle()
        else:
            radio.config_stream_packets = [[replacement]]
            await interface._reconnect_while_running(force=True)

        node = interface.nodes()[PEER_NUM]
        assert node["position"] == {"latitudeI": 0, "longitudeI": 0}
        assert node["deviceMetrics"] == {"batteryLevel": 0}
        assert (node["hopsAway"], node["lastHeard"]) == (0, 2000)
        assert not {*READINGS[2:], "snr"} & node.keys()
        assert not node.get("viaMqtt")
    finally:
        await interface.stop()


@pytest.mark.parametrize("key", [OLD_KEY, None], ids=["same key", "keyless"])
async def test_a_partial_update_without_a_new_key_keeps_the_readings(key: bytes | None) -> None:
    radio = FakeRadio()
    radio.config_stream_packets = [[old_peer()]]
    interface = await started(radio)
    try:
        interface._node_database[PEER_NUM].update({name: {"value": 1} for name in READINGS[2:]})
        radio.receive(announcement_packet(PEER_NUM, "Renamed", 2000, key))
        await settle()

        node = interface.nodes()[PEER_NUM]
        assert {*READINGS} <= node.keys()
        assert node["deviceMetrics"]["batteryLevel"] == 88
        assert node["lastHeard"] == 2000
    finally:
        await interface.stop()


async def test_a_staged_replacement_announcement_keeps_its_own_receipt(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """A zero-rxTime announcement during a staged exchange is heard under its own key."""
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    radio.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), old_peer()]]
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data.coordinator
        assert coordinator.data[PEER_NUM]["lastHeard"] == 1000

        # the staged exchange delivers the packet event at once, while the
        # announcement itself is not published until the commit
        before = int(time.time())
        announcement = announcement_packet(PEER_NUM, "Replacement", 0, NEW_KEY)
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_PACKET,
            {
                "config_entry_id": entry.entry_id,
                "node": PEER_NUM,
                "data": json_format.MessageToDict(announcement.packet),
            },
        )
        await hass.async_block_till_done()
        # the receipt is the replacement's, so the old peer is not freshened
        assert coordinator.data[PEER_NUM]["lastHeard"] == 1000

        # the commit publishes the replacement with no lastHeard of its own
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_NODE_UPDATED,
            {
                "config_entry_id": entry.entry_id,
                "node": PEER_NUM,
                "data": {
                    "num": PEER_NUM,
                    "user": {
                        "id": f"!{PEER_NUM:08x}",
                        "longName": "Replacement",
                        "publicKey": base64.b64encode(NEW_KEY).decode(),
                    },
                },
            },
        )
        await hass.async_block_till_done()

        node = coordinator.data[PEER_NUM]
        assert node["user"]["longName"] == "Replacement"
        assert before <= node["lastHeard"] <= int(time.time())
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_keyless_update_does_not_transfer_the_old_readings_to_a_replacement(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Removing the advertised key does not make the retained readings ownerless."""
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    radio.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), old_peer()]]
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator, interface = entry.runtime_data.coordinator, entry.runtime_data.client._interface
        for node in (interface._node_database[PEER_NUM], coordinator.data[PEER_NUM]):
            node.update({name: {"value": 1} for name in READINGS[2:]})

        radio.receive(announcement_packet(PEER_NUM, "Key removed", 2000))
        await settle()
        await hass.async_block_till_done()

        for node in (interface.nodes()[PEER_NUM], coordinator.data[PEER_NUM]):
            # the deliberately removed key stays removed, and the readings
            # it supplied stay until a different known key claims the number
            assert "publicKey" not in node["user"]
            assert {*READINGS} <= node.keys()
            assert node["deviceMetrics"]["batteryLevel"] == 88
            assert node["lastHeard"] == 2000

        heard_at = int(time.time())
        announcement = announcement_packet(PEER_NUM, "Replacement", heard_at, NEW_KEY)
        announcement.packet.rx_rssi, announcement.packet.rx_snr = -80, 2.5
        announcement.packet.hop_start, announcement.packet.hop_limit = 3, 1
        radio.receive(announcement)
        await settle()
        await hass.async_block_till_done()
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        for node in (interface.nodes()[PEER_NUM], coordinator.data[PEER_NUM]):
            assert node["user"]["publicKey"] == base64.b64encode(NEW_KEY).decode()
            assert not {*READINGS} & node.keys()
            assert (node["snr"], node["hopsAway"], node["viaMqtt"], node["lastHeard"]) == (2.5, 2, False, heard_at)
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_replacement_after_a_keyless_update_keeps_only_the_readings_it_supplies() -> None:
    radio = FakeRadio()
    radio.config_stream_packets = [[old_peer()]]
    interface = await started(radio)
    try:
        interface._node_database[PEER_NUM].update({name: {"value": 1} for name in READINGS[2:]})
        radio.receive(announcement_packet(PEER_NUM, "Key removed", 2000))
        await settle()
        assert "publicKey" not in interface.nodes()[PEER_NUM]["user"]

        replacement = node_packet(PEER_NUM, "Replacement", NEW_KEY)
        replacement.node_info.position.latitude_i = replacement.node_info.position.longitude_i = 0
        replacement.node_info.device_metrics.battery_level = replacement.node_info.hops_away = 0
        replacement.node_info.last_heard = 3000
        radio.receive(replacement)
        await settle()

        node = interface.nodes()[PEER_NUM]
        assert node["position"] == {"latitudeI": 0, "longitudeI": 0}
        assert node["deviceMetrics"] == {"batteryLevel": 0}
        assert (node["hopsAway"], node["lastHeard"]) == (0, 3000)
        assert not {*READINGS[2:], "snr"} & node.keys()
        assert not node.get("viaMqtt")
    finally:
        await interface.stop()


@pytest.mark.parametrize("final_supplies_position", [False, True], ids=["saved restored", "final supplied"])
async def test_saved_fields_return_when_replay_cleanup_removes_the_replacements(
    *, final_supplies_position: bool
) -> None:
    """B's replayed position must not block A's saved position once A is final again."""
    replacement = node_packet(PEER_NUM, "Replacement", NEW_KEY)
    replacement.node_info.position.latitude_i, replacement.node_info.position.longitude_i = 491_370_000, 115_750_000
    retry_packets = [
        mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM)),
        node_packet(GATEWAY_NUM, "Gateway"),
        replacement,
        announcement_packet(PEER_NUM, "Old peer", 234567, OLD_KEY),
    ]
    if final_supplies_position:
        retry_packets.append(position_packet(PEER_NUM, 234568, latitude_i=501_370_000))

    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM)),
            node_packet(GATEWAY_NUM, "Gateway"),
            node_packet(PEER_NUM, "Old peer", OLD_KEY),
        ],
        retry_packets,
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if PEER_NUM in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        assert not interface._connected_node_ready.is_set()

        # A's live position is saved while the first exchange is unfinished
        radio.receive(position_packet(PEER_NUM, 123456))
        await settle()
        assert interface._node_database[PEER_NUM]["position"]["latitudeI"] == 481_370_000

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        node = interface.nodes()[PEER_NUM]
        assert node["user"]["publicKey"] == base64.b64encode(OLD_KEY).decode()
        assert node["position"]["latitudeI"] == (501_370_000 if final_supplies_position else 481_370_000)
        assert node["lastHeard"] == (234568 if final_supplies_position else 234567)
    finally:
        await interface.stop()


@pytest.mark.parametrize(
    ("final_name", "final_key"),
    [("Replacement", NEW_KEY), ("Third peer", THIRD_KEY)],
    ids=["first announcer final", "second announcer final"],
)
async def test_staged_announcements_in_the_same_second_keep_receipts_per_key(
    hass: HomeAssistant, entry: MockConfigEntry, final_name: str, final_key: bytes
) -> None:
    """B and C announcing at A's number in one second must not suppress each other's receipt."""
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    radio.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), old_peer()]]
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data.coordinator
        assert coordinator.data[PEER_NUM]["lastHeard"] == 1000

        heard_at = int(time.time())
        with patch("custom_components.meshtastic.coordinator.time.time", return_value=heard_at):
            for name, key in (("Replacement", NEW_KEY), ("Third peer", THIRD_KEY)):
                announcement = announcement_packet(PEER_NUM, name, 0, key)
                hass.bus.async_fire(
                    EVENT_MESHTASTIC_API_PACKET,
                    {
                        "config_entry_id": entry.entry_id,
                        "node": PEER_NUM,
                        "data": json_format.MessageToDict(announcement.packet),
                    },
                )
                await hass.async_block_till_done()

        # neither receipt freshens the old peer still standing at the number
        assert coordinator.data[PEER_NUM]["lastHeard"] == 1000

        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_NODE_UPDATED,
            {
                "config_entry_id": entry.entry_id,
                "node": PEER_NUM,
                "data": {
                    "num": PEER_NUM,
                    "user": {
                        "id": f"!{PEER_NUM:08x}",
                        "longName": final_name,
                        "publicKey": base64.b64encode(final_key).decode(),
                    },
                },
            },
        )
        await hass.async_block_till_done()

        node = coordinator.data[PEER_NUM]
        assert node["user"]["longName"] == final_name
        assert node["lastHeard"] == heard_at
        assert await hass.config_entries.async_unload(entry.entry_id)


def _entity_state(hass: HomeAssistant, domain: str, unique_id: str) -> Any:
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, unique_id)
    assert entity_id is not None, unique_id
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


@pytest.mark.parametrize("scenario", ["startup", "reconnect"])
@pytest.mark.parametrize("full_record", [False, True], ids=["announcement", "full record"])
@pytest.mark.parametrize("final_key", [NEW_KEY, OLD_KEY], ids=["replacement", "same key"])
async def test_coordinator_learns_the_reading_owner_when_the_last_update_omits_the_key(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    scenario: str,
    full_record: bool,
    final_key: bytes,
) -> None:
    """
    The coordinator's first sight of a peer can be a keyless record.

    The interface still knows who supplied the retained readings; that
    owner must reach the coordinator on initial setup and on reconnect,
    without the removed key reappearing in the advertised record, so a
    replacement does not inherit the readings until the next refresh.
    """
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    gateway = node_packet(GATEWAY_NUM, "Gateway")
    # A loads with its key and readings, then its last update before the
    # coordinator refresh omits the key and keeps the readings
    peer_stream = [old_peer(), announcement_packet(PEER_NUM, "Old peer", 2000)]
    if scenario == "startup":
        radio.config_stream_packets = [[my_info, gateway, *peer_stream]]
    else:
        radio.config_stream_packets = [[my_info, gateway]]
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data.coordinator
        if scenario == "reconnect":
            radio.config_stream_packets = [[my_info, gateway, *peer_stream]]
            await entry.runtime_data.client._interface._reconnect_while_running(force=True)
            await settle()
            await hass.async_block_till_done()

        node = coordinator.data[PEER_NUM]
        assert "publicKey" not in node["user"]
        assert node["deviceMetrics"] == {"batteryLevel": 88, "voltage": 4.1}
        assert node["position"]["latitudeI"] == 481_370_000

        heard_at = int(time.time())
        if full_record:
            final = node_packet(PEER_NUM, "Final peer", final_key)
            final.node_info.last_heard = heard_at
        else:
            final = announcement_packet(PEER_NUM, "Final peer", heard_at, final_key)
        radio.receive(final)
        await settle()
        await hass.async_block_till_done()

        # checked immediately, before any manual refresh
        node = coordinator.data[PEER_NUM]
        assert node["user"]["publicKey"] == base64.b64encode(final_key).decode()
        tracker = _entity_state(hass, "device_tracker", f"{entry.entry_id}_device_tracker_{PEER_NUM}_node_position")
        battery = _entity_state(hass, "sensor", f"{entry.entry_id}_sensor_{PEER_NUM}_device_battery_level")
        voltage = _entity_state(hass, "sensor", f"{entry.entry_id}_sensor_{PEER_NUM}_device_voltage")
        if final_key == NEW_KEY:
            assert not {*READINGS} & node.keys()
            assert tracker.attributes.get("latitude") is None
            assert battery.state in ("unknown", "unavailable")
            assert voltage.state in ("unknown", "unavailable")
        else:
            assert node["deviceMetrics"] == {"batteryLevel": 88, "voltage": 4.1}
            assert node["position"]["latitudeI"] == 481_370_000
            assert tracker.attributes["latitude"] == pytest.approx(48.137)
            assert battery.state == "88"
            assert voltage.state == "4.1"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_keyless_final_record_for_a_replacement_does_not_inherit_the_old_peer(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """
    A replacement's final record can omit its key.

    A reconnect replay applies B's keyed record, then a keyless update
    for B, while the coordinator still holds A. The interface clears
    A's readings and records B as owner, but publishes a keyless
    record; the coordinator must use that owner for the merge and for
    lastHeard, not treat B as A.
    """
    radio = FakeRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    gateway = node_packet(GATEWAY_NUM, "Gateway")
    old = old_peer()
    old.node_info.last_heard = int(time.time())
    radio.config_stream_packets = [[my_info, gateway, old]]
    with (
        patch("custom_components.meshtastic.api.AioTcpConnection", return_value=radio),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data.coordinator
        assert coordinator.data[PEER_NUM]["deviceMetrics"] == {"batteryLevel": 88, "voltage": 4.1}
        old_heard = coordinator.data[PEER_NUM]["lastHeard"]

        replacement = node_packet(PEER_NUM, "New peer", NEW_KEY)
        replacement.node_info.last_heard = 2000
        radio.config_stream_packets = [[my_info, gateway, replacement, announcement_packet(PEER_NUM, "New peer", 2000)]]
        await entry.runtime_data.client._interface._reconnect_while_running(force=True)
        await settle()
        await hass.async_block_till_done()

        node = coordinator.data[PEER_NUM]
        assert "publicKey" not in node["user"]
        assert not {*READINGS} & node.keys()
        assert node.get("snr") is None
        assert node["lastHeard"] == 2000
        assert node["lastHeard"] < old_heard
        tracker = _entity_state(hass, "device_tracker", f"{entry.entry_id}_device_tracker_{PEER_NUM}_node_position")
        battery = _entity_state(hass, "sensor", f"{entry.entry_id}_sensor_{PEER_NUM}_device_battery_level")
        assert tracker.attributes.get("latitude") is None
        assert battery.state in ("unknown", "unavailable")
        assert await hass.config_entries.async_unload(entry.entry_id)
