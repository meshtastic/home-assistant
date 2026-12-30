# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from custom_components.meshtastic.aiomeshtastic.connection import ClientApiConnection
from custom_components.meshtastic.aiomeshtastic.errors import MeshInterfaceRequestError
from custom_components.meshtastic.aiomeshtastic.interface import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

GATEWAY = 0x4904
ANNA = 0x1234


class Radio(ClientApiConnection):
    """Sends its notifications before it acknowledges a request, like ``AdminModule`` and ``PhoneAPI``."""

    def __init__(self, *notifications: str) -> None:
        super().__init__()
        self._notifications = notifications
        self._from_radio: asyncio.Queue[mesh_pb2.FromRadio] = asyncio.Queue()

    async def _connect(self) -> None:
        pass

    async def _disconnect(self) -> None:
        pass

    @property
    def is_connected(self) -> bool:
        return True

    async def _packet_stream(self) -> AsyncIterator[mesh_pb2.FromRadio]:
        while True:
            yield await self._from_radio.get()

    async def _send_packet(self, packet: bytes) -> bool:
        request = mesh_pb2.ToRadio.FromString(packet).packet
        for text in self._notifications:
            notification = mesh_pb2.FromRadio()
            notification.clientNotification.message = text
            self._from_radio.put_nowait(notification)
        answer = mesh_pb2.FromRadio()
        setattr(answer.packet, "from", GATEWAY)
        answer.packet.to = GATEWAY
        answer.packet.decoded.portnum = portnums_pb2.PortNum.ROUTING_APP
        answer.packet.decoded.request_id = request.id
        answer.packet.decoded.payload = mesh_pb2.Routing(error_reason=mesh_pb2.Routing.Error.NONE).SerializeToString()
        self._from_radio.put_nowait(answer)
        return True


def _interface(firmware: str, *notifications: str) -> MeshInterface:
    """Return an interface whose own packet loop does not run, as when it is held up by another packet."""
    interface = MeshInterface(connection=Radio(*notifications))
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._connected_node_metadata = mesh_pb2.DeviceMetadata(firmware_version=firmware)
    interface._connected_node_ready.set()
    interface._node_database[ANNA] = {
        "num": ANNA,
        "user": {"longName": "Anna", "publicKey": "a2V5"},
        "position": {"latitudeI": 1},
        "deviceMetrics": {"batteryLevel": 50},
        "environmentMetrics": {"temperature": 20},
    }
    return interface


async def test_a_refused_ignore_is_an_error() -> None:
    interface = _interface("2.8.1.8e6a88d", "Can't ignore 0x00001234: protected-node limit (78) reached")
    with pytest.raises(MeshInterfaceRequestError, match="protected-node limit"):
        await asyncio.wait_for(interface.set_ignored_node(ANNA), 5)
    node = interface.nodes()[ANNA]
    assert "isIgnored" not in node
    assert "position" in node


async def test_other_notifications_do_not_refuse_an_ignore() -> None:
    others = ("Can't ignore 0x00005678: protected-node limit (78) reached", "Duty cycle limit reached")
    interface = _interface("2.8.1.8e6a88d", *others)
    await asyncio.wait_for(interface.set_ignored_node(ANNA), 5)
    assert interface.nodes()[ANNA]["isIgnored"] is True


async def test_an_ignore_without_an_answer_is_an_error() -> None:
    interface = _interface("2.8.1.8e6a88d")
    interface.send_admin_message_await_response = AsyncMock(return_value=None)
    with pytest.raises(MeshInterfaceRequestError):
        await interface.set_ignored_node(ANNA)
    assert "isIgnored" not in interface.nodes()[ANNA]


@pytest.mark.parametrize(("firmware", "keeps_key"), [("2.7.26.54e0d8d", False), ("2.8.1.8e6a88d", True)])
async def test_ignoring_forgets_what_the_firmware_deletes(firmware: str, *, keeps_key: bool) -> None:
    interface = _interface(firmware)
    await asyncio.wait_for(interface.set_ignored_node(ANNA, ignored=True), 5)
    await asyncio.wait_for(interface.set_ignored_node(ANNA, ignored=False), 5)
    node = interface.nodes()[ANNA]
    assert node["isIgnored"] is False
    assert node["user"]["longName"] == "Anna"
    assert ("publicKey" in node["user"]) is keeps_key
    assert "position" not in node
    assert "deviceMetrics" not in node
    assert ("environmentMetrics" in node) is not keeps_key
