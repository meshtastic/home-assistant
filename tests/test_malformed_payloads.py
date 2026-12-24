# SPDX-FileCopyrightText: 2026 Joe Meyer
#
# SPDX-License-Identifier: MIT

"""A payload that cannot be decoded costs only its own packet."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.interface import MeshNode, TelemetryType
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2

from .test_interface_reboot import FakeRadio, node_packet

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

GATEWAY_NUM = 0x11111111
PEER_NUM = 0x22222222
TRUNCATED = b"\x0a\xff"
TEXT_PORT = portnums_pb2.PortNum.TEXT_MESSAGE_APP


def payload_packet(port: portnums_pb2.PortNum.ValueType, payload: bytes, request_id: int = 0) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    setattr(packet.packet, "from", PEER_NUM)
    packet.packet.decoded.portnum = port
    packet.packet.decoded.payload = payload
    packet.packet.decoded.request_id = request_id
    return packet


def startup_packets(*extra: mesh_pb2.FromRadio) -> list[mesh_pb2.FromRadio]:
    my_info = mesh_pb2.FromRadio()
    my_info.my_info.my_node_num = GATEWAY_NUM
    return [my_info, node_packet(GATEWAY_NUM, "Gateway"), *extra, node_packet(PEER_NUM, "Peer")]


class AnsweringRadio(FakeRadio):
    """Radio that answers every mesh packet with the prepared replies."""

    def __init__(self) -> None:
        super().__init__()
        self.replies: list[tuple[portnums_pb2.PortNum.ValueType, bytes]] = []

    async def _send_packet(self, packet: bytes) -> bool:
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if not to_radio.HasField("packet"):
            return await super()._send_packet(packet)
        for port, payload in self.replies:
            self.receive(payload_packet(port, payload, request_id=to_radio.packet.id))
        return True


@pytest.fixture(autouse=True)
def no_packet_loop_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module, "_PROCESS_RESTART_DELAY_S", 60)


@pytest.fixture
def radio() -> AnsweringRadio:
    return AnsweringRadio()


@pytest.fixture
async def interface(radio: AnsweringRadio) -> AsyncIterator[MeshInterface]:
    radio.config_stream_packets = [startup_packets()]
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), 2)
    yield interface
    await interface.stop()


def collect_texts(interface: MeshInterface) -> asyncio.Queue[str]:
    texts: asyncio.Queue[str] = asyncio.Queue()

    async def on_text(_: MeshNode, text: str) -> None:
        texts.put_nowait(text)

    interface.add_packet_app_listener(TEXT_PORT, on_text)
    return texts


@pytest.mark.parametrize(
    ("port", "payload"),
    [
        (TEXT_PORT, b"\xff"),
        (TEXT_PORT, "cut off 😀".encode()[:-1]),
        (portnums_pb2.PortNum.DETECTION_SENSOR_APP, b"\xff"),
        (portnums_pb2.PortNum.ROUTING_APP, TRUNCATED),
        (portnums_pb2.PortNum.MESH_BEACON_APP, TRUNCATED),
        (portnums_pb2.PortNum.TELEMETRY_APP, TRUNCATED),
        (portnums_pb2.PortNum.ADMIN_APP, TRUNCATED),
        (portnums_pb2.PortNum.POSITION_APP, TRUNCATED),
        (portnums_pb2.PortNum.WAYPOINT_APP, TRUNCATED),
        (portnums_pb2.PortNum.NODEINFO_APP, TRUNCATED),
        (portnums_pb2.PortNum.NODEINFO_APP, b"\x12\x01\xff"),
        (portnums_pb2.PortNum.STORE_FORWARD_APP, TRUNCATED),
        (portnums_pb2.PortNum.TRACEROUTE_APP, TRUNCATED),
    ],
)
async def test_a_malformed_payload_does_not_hold_up_the_next_packets(
    interface: MeshInterface, radio: AnsweringRadio, port: portnums_pb2.PortNum.ValueType, payload: bytes
) -> None:
    texts = collect_texts(interface)

    radio.receive(payload_packet(port, payload))
    radio.receive(payload_packet(TEXT_PORT, b"first"))
    radio.receive(payload_packet(TEXT_PORT, b"second"))

    assert await asyncio.wait_for(texts.get(), 2) == "first"
    assert await asyncio.wait_for(texts.get(), 2) == "second"
    assert interface.nodes()[PEER_NUM]["user"]["longName"] == "Peer"


async def test_a_malformed_payload_does_not_delay_startup(radio: AnsweringRadio) -> None:
    radio.config_stream_packets = [startup_packets(payload_packet(TEXT_PORT, b"\xff"))]
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), 2)
        assert radio.config_requests == 1
        assert PEER_NUM in interface.nodes()
    finally:
        await interface.stop()


async def test_a_malformed_payload_does_not_fail_a_reconnect(interface: MeshInterface, radio: AnsweringRadio) -> None:
    renamed = node_packet(PEER_NUM, "Renamed")
    radio.config_stream_packets = [[*startup_packets(payload_packet(TEXT_PORT, b"\xff")), renamed]]

    await asyncio.wait_for(interface._reconnect_while_running(force=True), 2)

    assert interface.nodes()[PEER_NUM]["user"]["longName"] == "Renamed"


async def test_a_malformed_routing_reply_is_not_an_acknowledgement(
    interface: MeshInterface, radio: AnsweringRadio
) -> None:
    refused = mesh_pb2.Routing(error_reason=mesh_pb2.Routing.Error.NO_CHANNEL)
    radio.replies = [
        (portnums_pb2.PortNum.ROUTING_APP, TRUNCATED),
        (portnums_pb2.PortNum.ROUTING_APP, refused.SerializeToString()),
    ]

    ack = await asyncio.wait_for(interface.send_text_message("hello", PEER_NUM, want_ack=True), 2)

    assert ack.app_payload == refused


async def test_a_malformed_response_is_skipped_for_the_real_one(
    interface: MeshInterface, radio: AnsweringRadio
) -> None:
    telemetry = telemetry_pb2.Telemetry(device_metrics=telemetry_pb2.DeviceMetrics(battery_level=80))
    radio.replies = [
        (portnums_pb2.PortNum.TELEMETRY_APP, TRUNCATED),
        (portnums_pb2.PortNum.TELEMETRY_APP, telemetry.SerializeToString()),
    ]

    assert await interface.request_telemetry(PEER_NUM, TelemetryType.DEVICE_METRICS, timeout=2) == telemetry


async def test_a_response_on_a_port_that_is_not_decoded_is_still_returned(
    interface: MeshInterface, radio: AnsweringRadio
) -> None:
    radio.replies = [(portnums_pb2.PortNum.PRIVATE_APP, b"\xff")]

    response = await asyncio.wait_for(
        interface._connection.send_mesh_packet(PEER_NUM, b"question", want_response=True), 2
    )

    assert response.data.payload == b"\xff"


@pytest.mark.parametrize(
    ("port", "payload"),
    [
        (portnums_pb2.PortNum.ADMIN_APP, b"\x0a\xffhunter2"),
        (TEXT_PORT, b"hunter2\xff"),
        (portnums_pb2.PortNum.DETECTION_SENSOR_APP, b"hunter2\xff"),
        (portnums_pb2.PortNum.PRIVATE_APP, b"hunter2"),
    ],
    ids=["admin", "text", "detection-sensor", "unhandled-port"],
)
async def test_a_payload_that_is_not_decoded_is_not_logged(
    interface: MeshInterface,
    radio: AnsweringRadio,
    caplog: pytest.LogCaptureFixture,
    port: portnums_pb2.PortNum.ValueType,
    payload: bytes,
) -> None:
    caplog.set_level(logging.DEBUG)
    texts = collect_texts(interface)

    radio.receive(payload_packet(port, payload))
    radio.receive(payload_packet(TEXT_PORT, b"next"))

    assert await asyncio.wait_for(texts.get(), 2) == "next"
    assert f"Packet has no payload on port {port}" in caplog.text
    assert "hunter2" not in caplog.text
