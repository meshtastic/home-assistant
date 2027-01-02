# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.meshtastic.aiomeshtastic.connection.errors import ClientApiNotConnectedError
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


WRONG_ANSWERS = [
    admin_pb2.AdminMessage(get_device_metadata_response=mesh_pb2.DeviceMetadata(firmware_version="2.7.26")),
    admin_pb2.AdminMessage(get_config_response=config_pb2.Config(lora=config_pb2.Config.LoRaConfig(hop_limit=3))),
]


def _misanswer(radio: Radio, read: int, answer: admin_pb2.AdminMessage) -> None:
    """Let the radio answer its nth read with something else, under the id of that request."""
    send = radio.send
    reads = 0

    async def misanswer(**kwargs: Any) -> Any:
        nonlocal reads
        reply = await send(**kwargs)
        if (kwargs["message"].WhichOneof("payload_variant") or "").startswith("get_"):
            reads += 1
            if reads == read:
                return SimpleNamespace(app_payload=answer)
        return reply

    radio.send = misanswer  # type: ignore[method-assign]


def _interface(radio: Radio) -> MeshInterface:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface.send_admin_message_await_response = radio.send
    return interface


async def test_a_connection_lost_during_the_readback_is_reported_as_unverified() -> None:
    radio = Radio()
    interface = _interface(radio)
    send = radio.send
    is_written = False

    async def lose_the_connection(**kwargs: Any) -> Any:
        nonlocal is_written
        if is_written:
            raise ClientApiNotConnectedError
        is_written = kwargs["message"].WhichOneof("payload_variant").startswith("set_")
        return await send(**kwargs)

    interface.send_admin_message_await_response = lose_the_connection
    with pytest.raises(MeshInterfaceRequestError, match="could not be verified: Not connected"):
        await interface.write_role(Role.CLIENT_MUTE)


async def test_the_timezone_written_at_startup_does_not_undo_a_role() -> None:
    radio = Radio()
    radio.config.device.tzdef = ""
    interface = _interface(radio)
    write = interface.write_device_config
    is_read = asyncio.Event()

    async def write_later(*args: Any, **kwargs: Any) -> None:
        is_read.set()
        for _ in range(20):  # long enough for a change that does not wait
            await asyncio.sleep(0)
        await write(*args, **kwargs)

    interface.write_device_config = write_later  # type: ignore[method-assign]
    timezone = asyncio.create_task(interface.write_timezone_if_unset("America/Chicago"))
    await asyncio.wait_for(is_read.wait(), 5)
    await interface.write_role(Role.CLIENT_MUTE)
    assert await timezone
    assert radio.config.device.role == Role.CLIENT_MUTE
    assert radio.config.device.tzdef == "CST6CDT,M3.2.0,M11.1.0"


@pytest.mark.parametrize("answer", WRONG_ANSWERS, ids=["metadata", "another-config"])
async def test_an_unexpected_answer_prevents_the_change(answer: admin_pb2.AdminMessage) -> None:
    radio = Radio()
    before = str(radio.config)
    _misanswer(radio, 1, answer)
    interface = _interface(radio)
    with pytest.raises(MeshInterfaceRequestError, match="something else"):
        await interface.write_role(Role.CLIENT_MUTE)
    assert str(radio.config) == before
    assert not interface._connected_node_local_config.ListFields()


@pytest.mark.parametrize("answer", WRONG_ANSWERS, ids=["metadata", "another-config"])
async def test_an_unexpected_answer_does_not_verify_the_change(answer: admin_pb2.AdminMessage) -> None:
    radio = Radio(stores=Role.CLIENT_MUTE)
    radio.config.device.role = Role.CLIENT_MUTE
    _misanswer(radio, 2, answer)
    interface = _interface(radio)
    with pytest.raises(MeshInterfaceRequestError, match="could not be verified"):
        await interface.write_role(Role.CLIENT)
    assert radio.config.device.tzdef == "CET-1CEST"
    assert interface._connected_node_local_config.device == radio.config.device
    assert not interface._connected_node_local_config.HasField("lora")


@pytest.mark.parametrize(("role", "shown"), [(Role.ROUTER, {"role": "ROUTER"}), (Role.CLIENT, {})])
async def test_the_node_database_follows_the_role(role: Role.ValueType, shown: dict[str, str]) -> None:
    interface = _interface(Radio())
    user = {"longName": "Home", "role": "CLIENT_MUTE"}
    interface._node_database[GATEWAY] = {"num": GATEWAY, "user": user}
    await interface.write_role(role)
    assert interface.nodes()[GATEWAY]["user"] == {"longName": "Home", **shown}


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
    assert details["role"] == "TRACKER"  # its database entry has no role yet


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


async def test_unloading_ends_changes_still_waiting(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    client = FakeClient()
    started = asyncio.Event()

    async def wait_for_the_gateway(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    client.async_set_role = wait_for_the_gateway
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/role", "entry_id": entry.entry_id, "role": "CLIENT"}
    await ws.send_json({"id": 1, **command})
    await ws.send_json({"id": 2, **command})  # waits for the first one
    await asyncio.wait_for(started.wait(), 5)
    await async_unload_chat(hass, entry)
    errors = [(await asyncio.wait_for(ws.receive_json(), 5))["error"]["message"] for _ in range(2)]
    assert set(errors) == {"The gateway did not answer in time. The change may still have been made."}
