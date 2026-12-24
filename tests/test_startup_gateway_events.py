# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Events that carry the gateway number wait for the gateway to be confirmed (issue #363)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

import pytest
from pytest_homeassistant.common import async_capture_events

from custom_components.meshtastic import api
from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.protobuf import (
    mesh_beacon_pb2,
    mesh_pb2,
    portnums_pb2,
)
from custom_components.meshtastic.const import (
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    ConnectionType,
)

from .test_interface_reboot import FakeRadio, node_packet

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

GATEWAY_NUM = 0x11111111
OTHER_GATEWAY_NUM = 0x99999999
PEER_NUM = 0x22222222
DATA = {
    CONF_CONNECTION_TYPE: ConnectionType.TCP.value,
    CONF_CONNECTION_TCP_HOST: "192.0.2.10",
    CONF_CONNECTION_TCP_PORT: 4403,
}


class StartupRadio(FakeRadio):
    """FakeRadio that can hold back the completion of a config exchange while its records arrive."""

    def __init__(self) -> None:
        super().__init__()
        self.held_config_ids: list[int] = []
        self.hold_next_config = False

    async def _send_packet(self, packet: bytes) -> bool:
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if self.hold_next_config and to_radio.HasField("want_config_id"):
            self.hold_next_config = False
            self.config_requests += 1
            for stream_packet in self.config_stream_packets.pop(0):
                self._from_radio.put_nowait(stream_packet)
            self.held_config_ids.append(to_radio.want_config_id)
            return True
        return await super()._send_packet(packet)

    def complete_held_config(self) -> None:
        self.receive(mesh_pb2.FromRadio(config_complete_id=self.held_config_ids.pop(0)))


def startup_records(gateway_num: int = GATEWAY_NUM) -> list[mesh_pb2.FromRadio]:
    my_info = mesh_pb2.FromRadio()
    my_info.my_info.my_node_num = gateway_num
    return [my_info, node_packet(gateway_num, "Gateway"), node_packet(PEER_NUM, "Peer")]


def gateway_packet(portnum: portnums_pb2.PortNum.ValueType, payload: bytes, packet_id: int) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    setattr(packet.packet, "from", PEER_NUM)
    packet.packet.to = GATEWAY_NUM
    packet.packet.id = packet_id
    packet.packet.decoded.portnum = portnum
    packet.packet.decoded.payload = payload
    return packet


def text_packet(text: str, packet_id: int) -> mesh_pb2.FromRadio:
    return gateway_packet(portnums_pb2.PortNum.TEXT_MESSAGE_APP, text.encode(), packet_id)


async def wait_for(predicate: Callable[[], bool]) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    msg = "condition was never reached"
    raise AssertionError(msg)


def texts(events: list) -> list[tuple[str, int, int]]:
    return [(e.data["data"]["message"], e.data["data"]["gateway"], e.data["message_id"]) for e in events]


async def test_text_message_received_before_the_gateway_is_confirmed_is_delivered_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text that arrives during the startup exchange waits for the confirmed gateway (issue #363)."""
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records()]
    radio.hold_next_config = True
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry")
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await wait_for(lambda: PEER_NUM in client._interface.nodes())
        assert not client._interface._connected_node_ready.is_set()  # the gateway is still unconfirmed

        radio.receive(text_packet("before", 101))
        await asyncio.sleep(0.05)
        assert texts(events) == []

        radio.complete_held_config()
        await asyncio.wait_for(connect, timeout=5)

        radio.receive(text_packet("after", 102))
        await wait_for(lambda: len(events) == 2)
        await hass.async_block_till_done()

        assert texts(events) == [("before", GATEWAY_NUM, 101), ("after", GATEWAY_NUM, 102)]
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        await client.disconnect()


async def test_a_failed_exchange_does_not_attribute_a_message_to_its_gateway(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exchange that never completed must not name its gateway: the message waits for the confirmed one."""
    monkeypatch.setattr(interface_module, "_CONFIG_EXCHANGE_TIMEOUT_S", 0.1)
    monkeypatch.setattr(interface_module, "_STARTUP_CONFIG_RETRY_S", 0.01)
    radio = StartupRadio()
    # the first exchange is never completed and reports another node as the gateway
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [startup_records(OTHER_GATEWAY_NUM), startup_records()]
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry")
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await wait_for(lambda: PEER_NUM in client._interface.nodes())
        radio.receive(text_packet("before", 101))
        await asyncio.sleep(0.05)
        assert texts(events) == []

        await asyncio.wait_for(connect, timeout=5)
        await wait_for(lambda: len(events) == 1)
        await hass.async_block_till_done()

        assert texts(events) == [("before", GATEWAY_NUM, 101)]
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        await client.disconnect()


@pytest.mark.parametrize(
    ("portnum", "payload", "event_type", "field"),
    [
        (
            portnums_pb2.PortNum.DETECTION_SENSOR_APP,
            b"motion",
            api.EVENT_MESHTASTIC_API_DETECTION_SENSOR,
            "message",
        ),
        (
            portnums_pb2.PortNum.WAYPOINT_APP,
            mesh_pb2.Waypoint(id=1, name="camp", latitude_i=481_370_000, longitude_i=115_750_000).SerializeToString(),
            api.EVENT_MESHTASTIC_API_WAYPOINT,
            "waypoint",
        ),
        (
            portnums_pb2.PortNum.MESH_BEACON_APP,
            mesh_beacon_pb2.MeshBeacon(message="hello").SerializeToString(),
            api.EVENT_MESHTASTIC_API_MESH_BEACON,
            "beacon",
        ),
    ],
    ids=["detection-sensor", "waypoint", "mesh-beacon"],
)
async def test_other_events_that_name_the_gateway_also_wait_for_confirmation(  # noqa: PLR0913
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    portnum: portnums_pb2.PortNum.ValueType,
    payload: bytes,
    event_type: str,
    field: str,
) -> None:
    """Waypoints, beacons and detection sensors read the gateway the same way and must not raise KeyError."""
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records()]
    radio.hold_next_config = True
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry")
    events = async_capture_events(hass, event_type)
    connect = asyncio.create_task(client.connect())
    try:
        await wait_for(lambda: PEER_NUM in client._interface.nodes())
        radio.receive(gateway_packet(portnum, payload, 201))
        await asyncio.sleep(0.05)
        assert events == []

        radio.complete_held_config()
        await asyncio.wait_for(connect, timeout=5)
        await wait_for(lambda: len(events) == 1)
        await hass.async_block_till_done()

        assert [e.data["data"]["gateway"] for e in events] == [GATEWAY_NUM]
        assert field in events[0].data["data"]
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        await client.disconnect()
