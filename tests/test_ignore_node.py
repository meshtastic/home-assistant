# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.meshtastic.aiomeshtastic.errors import MeshInterfaceRequestError
from custom_components.meshtastic.aiomeshtastic.interface import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, mesh_pb2

GATEWAY = 0x4904
ANNA = 0x1234


def _interface(firmware: str, *notifications: str) -> MeshInterface:
    """Return an interface whose radio sends these notifications before it acknowledges a request."""
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._connected_node_metadata = mesh_pb2.DeviceMetadata(firmware_version=firmware)
    interface._node_database[ANNA] = {
        "num": ANNA,
        "user": {"longName": "Anna", "publicKey": "a2V5"},
        "position": {"latitudeI": 1},
        "deviceMetrics": {"batteryLevel": 50},
        "environmentMetrics": {"temperature": 20},
    }

    async def send(*, node: int | None, message: admin_pb2.AdminMessage, expect_response: bool) -> Any:
        assert node is None
        assert not expect_response
        for text in notifications:
            packet = mesh_pb2.FromRadio()
            packet.clientNotification.message = text
            await interface._process_connected_node_packets(packet)
        return SimpleNamespace(app_payload=message)

    interface.send_admin_message_await_response = send
    return interface


async def test_a_refused_ignore_is_an_error() -> None:
    refusal = "Can't ignore 0x00001234: protected-node limit (78) reached"
    interface = _interface("2.8.1.8e6a88d", refusal)
    with pytest.raises(MeshInterfaceRequestError, match="protected-node limit"):
        await interface.set_ignored_node(ANNA)
    node = interface.nodes()[ANNA]
    assert "isIgnored" not in node
    assert "position" in node


async def test_other_notifications_do_not_refuse_an_ignore() -> None:
    others = ("Can't ignore 0x00005678: protected-node limit (78) reached", "Duty cycle limit reached")
    interface = _interface("2.8.1.8e6a88d", *others)
    await interface.set_ignored_node(ANNA)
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
    await interface.set_ignored_node(ANNA, ignored=True)
    await interface.set_ignored_node(ANNA, ignored=False)
    node = interface.nodes()[ANNA]
    assert node["isIgnored"] is False
    assert node["user"]["longName"] == "Anna"
    assert ("publicKey" in node["user"]) is keeps_key
    assert "position" not in node
    assert "deviceMetrics" not in node
    assert ("environmentMetrics" in node) is not keeps_key
