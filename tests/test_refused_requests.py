# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A request the radio refuses fails with the radio's reason."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.errors import MeshRoutingError
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, channel_pb2, mesh_pb2, portnums_pb2

from .conftest import GATEWAY_NUM, PEER_NUM
from .test_interface_reboot import FakeRadio, node_packet

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from google.protobuf.message import Message

REFUSED = mesh_pb2.Routing(error_reason=mesh_pb2.Routing.Error.NOT_AUTHORIZED)
ACCEPTED = mesh_pb2.Routing(error_reason=mesh_pb2.Routing.Error.NONE)


class AnsweringRadio(FakeRadio):
    """Answers each mesh packet with the given messages, all at once."""

    def __init__(self) -> None:
        super().__init__()
        self.answers: list[tuple[portnums_pb2.PortNum.ValueType, Message]] = []

    async def _send_packet(self, packet: bytes) -> bool:
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if not to_radio.HasField("packet"):
            return await super()._send_packet(packet)
        for port_num, message in self.answers:
            answer = mesh_pb2.FromRadio()
            setattr(answer.packet, "from", to_radio.packet.to)
            answer.packet.decoded.portnum = port_num
            answer.packet.decoded.payload = message.SerializeToString()
            answer.packet.decoded.request_id = to_radio.packet.id
            self.receive(answer)
        return True


@pytest.fixture
async def radio() -> AnsweringRadio:
    radio = AnsweringRadio()
    my_info = mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM))
    radio.config_stream_packets = [[my_info, node_packet(GATEWAY_NUM, "Gateway"), node_packet(PEER_NUM, "Peer")]]
    return radio


@pytest.fixture
async def interface(radio: AnsweringRadio) -> AsyncIterator[MeshInterface]:
    interface = MeshInterface(connection=radio, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    yield interface
    await interface.stop()


async def test_a_refused_write_names_the_reason(radio: AnsweringRadio, interface: MeshInterface) -> None:
    radio.answers = [(portnums_pb2.PortNum.ROUTING_APP, REFUSED)]

    with pytest.raises(MeshRoutingError, match="NOT_AUTHORIZED"):
        await interface.write_channel(channel_pb2.Channel(index=1))


async def test_a_refused_request_names_the_reason(radio: AnsweringRadio, interface: MeshInterface) -> None:
    radio.answers = [(portnums_pb2.PortNum.ROUTING_APP, REFUSED)]

    with pytest.raises(MeshRoutingError, match="NOT_AUTHORIZED"):
        await interface.request_position(PEER_NUM)


async def test_an_accepted_write_succeeds(radio: AnsweringRadio, interface: MeshInterface) -> None:
    # the write is only acknowledged; the readback after it confirms the stored channel
    response = admin_pb2.AdminMessage(get_channel_response=channel_pb2.Channel(index=1))
    radio.answers = [(portnums_pb2.PortNum.ROUTING_APP, ACCEPTED), (portnums_pb2.PortNum.ADMIN_APP, response)]

    stored = await interface.write_channel(channel_pb2.Channel(index=1))

    assert stored.index == 1


async def test_an_answer_with_its_acknowledgement_is_returned(radio: AnsweringRadio, interface: MeshInterface) -> None:
    response = admin_pb2.AdminMessage(get_channel_response=channel_pb2.Channel(index=1))
    radio.answers = [(portnums_pb2.PortNum.ROUTING_APP, ACCEPTED), (portnums_pb2.PortNum.ADMIN_APP, response)]

    assert (await interface.request_channel(1)).index == 1
