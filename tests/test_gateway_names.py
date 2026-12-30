# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.meshtastic.aiomeshtastic.errors import MeshInterfaceRequestError
from custom_components.meshtastic.aiomeshtastic.interface import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, mesh_pb2
from custom_components.meshtastic.api import MeshtasticApiClientError
from custom_components.meshtastic.chat import async_setup_chat, async_unload_chat

from .test_chat import GATEWAY, FakeClient, _make_entry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.typing import WebSocketGenerator


class Radio:
    """Answers admin messages like ``AdminModule::handleSetOwner`` and ``handleGetOwner``."""

    def __init__(self, max_long_name: int = 39) -> None:
        self.max_long_name = max_long_name
        self.owner = mesh_pb2.User(id="!00004904", long_name="Home", short_name="HOME", is_licensed=True)
        self.owner.is_unmessagable = True

    async def send(self, *, node: int | None, message: admin_pb2.AdminMessage, expect_response: bool = True) -> Any:
        assert node is None
        reply = admin_pb2.AdminMessage()
        if message.HasField("set_owner"):
            assert not expect_response
            self.owner.CopyFrom(message.set_owner)
            self.owner.long_name = self.owner.long_name[: self.max_long_name]
        else:
            assert message.get_owner_request
            reply.get_owner_response.CopyFrom(self.owner)
        return SimpleNamespace(app_payload=reply)


def _interface(radio: Radio) -> MeshInterface:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._node_database[GATEWAY] = {"num": GATEWAY, "user": {"longName": "Home", "hwModel": "HELTEC_V3"}}
    interface.send_admin_message_await_response = radio.send
    return interface


async def test_write_names_keeps_the_rest_of_the_user() -> None:
    radio = Radio()
    interface = _interface(radio)
    await interface.write_names(long_name="Roof")
    assert (radio.owner.long_name, radio.owner.short_name) == ("Roof", "HOME")
    assert radio.owner.is_licensed
    assert radio.owner.is_unmessagable
    user = interface.nodes()[GATEWAY]["user"]
    assert (user["longName"], user["hwModel"]) == ("Roof", "HELTEC_V3")


async def test_write_names_reports_what_the_node_stored() -> None:
    interface = _interface(Radio(max_long_name=4))
    with pytest.raises(MeshInterfaceRequestError, match='it is now "Roof"'):
        await interface.write_names(long_name="Roof top")
    assert interface.nodes()[GATEWAY]["user"]["longName"] == "Roof"


async def test_write_names_without_an_answer() -> None:
    interface = _interface(Radio())
    interface.send_admin_message_await_response = AsyncMock(return_value=None)
    with pytest.raises(MeshInterfaceRequestError, match="connection ended"):
        await interface.write_names(long_name="Roof")


@pytest.mark.parametrize(("version", "limit"), [("2.7.26.54e0d8d", 39), ("2.8.0.1234567", 24), ("", 39)])
def test_long_name_limit_follows_the_firmware(version: str, limit: int) -> None:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_metadata = mesh_pb2.DeviceMetadata(firmware_version=version)
    assert interface.max_long_name_bytes() == limit


async def test_websocket_names(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str
) -> None:
    client = FakeClient()
    client.async_set_names = AsyncMock()
    entry = _make_entry(hass, client, require_admin=False)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/names", "entry_id": entry.entry_id}

    await ws.send_json({"id": 1, **command, "long_name": " Roof ", "short_name": "🏠"})
    assert (await ws.receive_json())["success"]
    client.async_set_names.assert_awaited_once_with(long_name="Roof", short_name="🏠")

    refused = ({}, {"long_name": " "}, {"long_name": "x" * 40}, {"short_name": "🏠x"})
    for number, names in enumerate(refused, start=2):
        await ws.send_json({"id": number, **command, **names})
        assert (await ws.receive_json())["error"]["code"] == "invalid_format"
    client.async_set_names.assert_awaited_once()

    client.async_set_names.side_effect = MeshtasticApiClientError("no answer")
    await ws.send_json({"id": 10, **command, "long_name": "Roof"})
    assert (await ws.receive_json())["error"] == {"code": "unknown_error", "message": "no answer"}

    reader = await hass_ws_client(hass, hass_read_only_access_token)
    await reader.send_json({"id": 1, **command, "long_name": "Roof"})
    assert (await reader.receive_json())["error"]["code"] == "unauthorized"
    await reader.send_json({"id": 2, "type": "meshtastic/chat/gateways"})
    assert (await reader.receive_json())["result"][0]["can_edit_settings"] is False
    await async_unload_chat(hass, entry)


async def test_gateways_use_the_current_name(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    client = FakeClient()
    client.get_own_node = lambda: {"num": GATEWAY, "user": {"longName": "Roof", "shortName": "ROOF"}}
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    gateway = (await ws.receive_json())["result"][0]
    assert gateway["can_edit_settings"] is True
    assert gateway["gateway"]["long_name"] == "Roof"
    await async_unload_chat(hass, entry)


async def test_gateways_keep_the_new_name_while_the_node_restarts(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    client = FakeClient()
    own: dict[str, Any] = {"num": GATEWAY, "user": {"longName": "Home", "shortName": "HOME"}}
    client.get_own_node = lambda: own

    async def rename(**_names: str) -> None:
        own["user"] = {"longName": "Roof", "shortName": "HOME"}

    client.async_set_names = rename
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    await ws.send_json(
        {"id": 1, "type": "meshtastic/chat/gateway/names", "entry_id": entry.entry_id, "long_name": "Roof"}
    )
    assert (await ws.receive_json())["success"]
    own.clear()
    await ws.send_json({"id": 2, "type": "meshtastic/chat/gateways"})
    assert (await ws.receive_json())["result"][0]["gateway"]["long_name"] == "Roof"
    await async_unload_chat(hass, entry)


async def test_a_gateway_that_stays_away_does_not_block_later_changes(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.meshtastic.chat.CHAT_SETTINGS_TIMEOUT", 0.05)
    client = FakeClient()

    async def wait_for_the_gateway(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    client.async_set_names = wait_for_the_gateway
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/names", "entry_id": entry.entry_id, "long_name": "Roof"}
    await ws.send_json({"id": 1, **command})
    error = (await asyncio.wait_for(ws.receive_json(), 5))["error"]
    assert error["message"] == "The gateway did not answer in time. The change may still have been made."

    client.async_set_names = AsyncMock()
    await ws.send_json({"id": 2, **command})
    assert (await asyncio.wait_for(ws.receive_json(), 5))["success"]
    await async_unload_chat(hass, entry)


async def test_write_names_clears_flags_the_node_no_longer_has() -> None:
    radio = Radio()
    radio.owner.is_licensed = False
    interface = _interface(radio)
    interface._node_database[GATEWAY]["user"]["isLicensed"] = True
    await interface.write_names(long_name="Roof")
    assert "isLicensed" not in interface.nodes()[GATEWAY]["user"]
