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
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, config_pb2, mesh_pb2
from custom_components.meshtastic.chat import MeshtasticChat, async_setup_chat, async_unload_chat

from .test_chat import GATEWAY, FakeClient, _make_entry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.typing import WebSocketGenerator

Role = config_pb2.Config.DeviceConfig.Role


class Radio:
    """Answers admin messages like ``AdminModule::handleSetConfig`` and ``handleGetConfig``."""

    def __init__(self, stores: Role.ValueType | None = None) -> None:
        self.stores = stores
        self.config = config_pb2.Config()
        self.config.device.role = Role.CLIENT
        self.config.device.tzdef = "CET-1CEST"

    async def send(self, *, node: int | None, message: admin_pb2.AdminMessage, expect_response: bool = True) -> Any:
        assert node is None
        reply = admin_pb2.AdminMessage()
        if message.HasField("set_config"):
            assert not expect_response
            self.config.CopyFrom(message.set_config)
            if self.stores is not None:
                self.config.device.role = self.stores
        else:
            assert message.HasField("get_config_request")
            assert message.get_config_request == admin_pb2.AdminMessage.ConfigType.DEVICE_CONFIG
            reply.get_config_response.CopyFrom(self.config)
        return SimpleNamespace(app_payload=reply)


def _interface(radio: Radio) -> MeshInterface:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface.send_admin_message_await_response = radio.send
    return interface


async def test_write_role_keeps_the_rest_of_the_config() -> None:
    radio = Radio()
    interface = _interface(radio)
    await interface.write_role(Role.CLIENT_MUTE)
    assert radio.config.device.role == Role.CLIENT_MUTE
    assert radio.config.device.tzdef == "CET-1CEST"
    assert interface._connected_node_local_config.device.role == Role.CLIENT_MUTE


async def test_write_role_reports_what_the_node_stored() -> None:
    interface = _interface(Radio(stores=Role.CLIENT))
    with pytest.raises(MeshInterfaceRequestError, match="it is now CLIENT"):
        await interface.write_role(Role.ROUTER)


async def test_write_role_without_an_answer() -> None:
    interface = _interface(Radio())
    interface.send_admin_message_await_response = AsyncMock(return_value=None)
    with pytest.raises(MeshInterfaceRequestError, match="connection ended"):
        await interface.write_role(Role.ROUTER)


async def test_websocket_role(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str
) -> None:
    client = FakeClient()
    client.async_set_role = AsyncMock()
    entry = _make_entry(hass, client, require_admin=False)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/role", "entry_id": entry.entry_id}

    await ws.send_json({"id": 1, **command, "role": "CLIENT_MUTE"})
    assert (await ws.receive_json())["success"]
    client.async_set_role.assert_awaited_once_with("CLIENT_MUTE")
    for number, role in enumerate(("REPEATER", "NONSENSE"), start=2):
        await ws.send_json({"id": number, **command, "role": role})
        assert (await ws.receive_json())["error"]["code"] == "invalid_format"
    client.async_set_role.assert_awaited_once()

    reader = await hass_ws_client(hass, hass_read_only_access_token)
    await reader.send_json({"id": 1, **command, "role": "CLIENT"})
    assert (await reader.receive_json())["error"]["code"] == "unauthorized"
    await reader.send_json({"id": 2, "type": "meshtastic/chat/gateways"})
    assert (await reader.receive_json())["result"][0]["can_edit_settings"] is False
    await async_unload_chat(hass, entry)


async def test_details_show_a_changed_role(hass: HomeAssistant) -> None:
    client = FakeClient()  # its metadata still says CLIENT
    client.async_get_node_local_config = AsyncMock(return_value={"device": {"role": "TRACKER"}})
    details = await MeshtasticChat(hass, _make_entry(hass, client)).async_node_details(GATEWAY)
    assert details["gateway_info"]["role"] == "TRACKER"


async def test_a_gateway_that_stays_away_does_not_block_later_changes(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.meshtastic.chat.CHAT_SETTINGS_TIMEOUT", 0.05)
    client = FakeClient()

    async def wait_for_the_gateway(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    client.async_set_role = wait_for_the_gateway
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/role", "entry_id": entry.entry_id, "role": "CLIENT"}
    await ws.send_json({"id": 1, **command})
    error = (await asyncio.wait_for(ws.receive_json(), 5))["error"]
    assert error["message"] == "The gateway did not answer in time. The change may still have been made."

    client.async_set_role = AsyncMock()
    await ws.send_json({"id": 2, **command})
    assert (await asyncio.wait_for(ws.receive_json(), 5))["success"]
    await async_unload_chat(hass, entry)
