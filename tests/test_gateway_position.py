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
from custom_components.meshtastic.api import MeshtasticApiClient, MeshtasticApiClientError
from custom_components.meshtastic.chat import async_setup_chat, async_unload_chat

from .test_chat import GATEWAY, FakeClient, _make_entry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.typing import WebSocketGenerator


class Radio:
    """Answers admin messages like ``AdminModule::handleReceivedProtobuf``."""

    def __init__(self, *, stores: bool = True) -> None:
        self.stores = stores
        self.is_ack_lost = False
        self.writes: list[str] = []
        self.fixed: mesh_pb2.Position | None = None
        self.config = config_pb2.Config()
        self.config.position.position_broadcast_secs = 900
        self.config.position.gps_update_interval = 120

    async def send(self, *, node: int | None, message: admin_pb2.AdminMessage, expect_response: bool = True) -> Any:
        assert node is None
        reply = admin_pb2.AdminMessage()
        variant = message.WhichOneof("payload_variant")
        assert expect_response is (variant == "get_config_request")
        if variant == "get_config_request":
            assert message.get_config_request == admin_pb2.AdminMessage.ConfigType.POSITION_CONFIG
            reply.get_config_response.CopyFrom(self.config)
            return SimpleNamespace(app_payload=reply)
        self.writes.append(variant)
        if self.stores and variant == "set_config":
            self.config.CopyFrom(message.set_config)
        elif self.stores:
            self.config.position.fixed_position = variant == "set_fixed_position"
            self.fixed = message.set_fixed_position if variant == "set_fixed_position" else None
        if self.is_ack_lost:
            msg = "No acknowledgement received"
            raise MeshInterfaceRequestError(msg)
        return SimpleNamespace(app_payload=reply)


WRONG_ANSWERS = [
    admin_pb2.AdminMessage(get_device_metadata_response=mesh_pb2.DeviceMetadata(firmware_version="2.7.26")),
    admin_pb2.AdminMessage(get_config_response=config_pb2.Config(device=config_pb2.Config.DeviceConfig(tzdef="UTC0"))),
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


def _client(radio: Radio) -> tuple[MeshtasticApiClient, MeshInterface]:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._node_database[GATEWAY] = {"num": GATEWAY, "position": {"latitudeI": 1, "longitudeI": 2}}
    interface.send_admin_message_await_response = radio.send
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = interface
    return client, interface


@pytest.mark.parametrize("change", [{"broadcast_secs": 3600}, {"remove_fixed_position": True}])
async def test_a_connection_lost_during_the_readback_is_reported_as_unverified(change: dict[str, Any]) -> None:
    radio = Radio()
    _, interface = _client(radio)
    send = radio.send
    is_written = False

    async def lose_the_connection(**kwargs: Any) -> Any:
        nonlocal is_written
        if is_written:
            raise ClientApiNotConnectedError
        is_written = kwargs["message"].WhichOneof("payload_variant") != "get_config_request"
        return await send(**kwargs)

    interface.send_admin_message_await_response = lose_the_connection
    with pytest.raises(MeshInterfaceRequestError, match="could not be verified: Not connected"):
        await interface.write_position_settings(**change)


@pytest.mark.parametrize("answer", WRONG_ANSWERS, ids=["metadata", "another-config"])
async def test_an_unexpected_answer_prevents_the_change(answer: admin_pb2.AdminMessage) -> None:
    radio = Radio()
    _misanswer(radio, 1, answer)
    client, interface = _client(radio)
    with pytest.raises(MeshtasticApiClientError) as raised:
        await client.async_set_position(broadcast_secs=3600)
    assert "something else" in str(raised.value.__cause__)
    assert radio.writes == []
    assert not interface._connected_node_local_config.ListFields()


@pytest.mark.parametrize("answer", WRONG_ANSWERS, ids=["metadata", "another-config"])
@pytest.mark.parametrize(
    ("change", "read", "writes"),
    [
        ({"broadcast_secs": 3600}, 2, ["set_config"]),
        # without the settings the node has, the interval is not written either
        ({"fixed_position": True, "latitude": 47, "broadcast_secs": 3600}, 1, ["set_fixed_position"]),
    ],
)
async def test_an_unexpected_answer_does_not_verify_the_change(
    change: dict[str, Any], read: int, writes: list[str], answer: admin_pb2.AdminMessage
) -> None:
    radio = Radio()
    _misanswer(radio, read, answer)
    client, interface = _client(radio)
    with pytest.raises(MeshtasticApiClientError) as raised:
        await client.async_set_position(**change)
    assert "could not be verified" in str(raised.value.__cause__)
    assert radio.writes == writes
    assert radio.config.position.gps_update_interval == 120
    known = {} if "fixed_position" in change else {"latitudeI": 1, "longitudeI": 2}
    assert interface.nodes()[GATEWAY]["position"] == known


@pytest.mark.parametrize("failure", ["acknowledgement", "readback"])
@pytest.mark.parametrize("change", [{"fixed_position": True, "latitude": 47}, {"fixed_position": False}])
async def test_an_unclear_fixed_position_is_read_again(change: dict[str, Any], failure: str) -> None:
    radio = Radio()
    radio.config.position.fixed_position = not change["fixed_position"]
    if failure == "acknowledgement":
        radio.is_ack_lost = True
    else:
        _misanswer(radio, 1, WRONG_ANSWERS[0])
    client, interface = _client(radio)
    interface._process_connected_node_config(radio.config)
    with pytest.raises(MeshtasticApiClientError) as raised:
        await client.async_set_position(**change)
    assert ("No acknowledgement" if radio.is_ack_lost else "could not be verified") in str(raised.value.__cause__)
    # the node does not restart for this change, so it would not report the new state by itself
    assert interface._connected_node_local_config.position.fixed_position is change["fixed_position"]
    # which coordinates it has is not known then, neither the old nor the new ones
    assert interface.nodes()[GATEWAY]["position"] == {}


async def test_a_node_that_restarts_meanwhile_does_not_hide_the_failure() -> None:
    radio = Radio()
    client, interface = _client(radio)
    send = radio.send

    async def restart(**kwargs: Any) -> Any:
        if kwargs["message"].WhichOneof("payload_variant") != "get_config_request":
            interface._connected_node_info = None  # as _clear_config_snapshot does
            radio.is_ack_lost = True
        return await send(**kwargs)

    interface.send_admin_message_await_response = restart
    with pytest.raises(MeshtasticApiClientError) as raised:
        await client.async_set_position(fixed_position=True, latitude=47)
    assert "No acknowledgement" in str(raised.value.__cause__)
    assert interface._connected_node_local_config.position.fixed_position


async def test_interval_keeps_the_rest_of_the_config() -> None:
    radio = Radio()
    client, interface = _client(radio)
    await client.async_set_position(broadcast_secs=3600, smart_broadcast=True)
    position = radio.config.position
    assert (position.position_broadcast_secs, position.position_broadcast_smart_enabled) == (3600, True)
    assert position.gps_update_interval == 120
    assert radio.writes == ["set_config"]
    assert interface._connected_node_local_config.position == position
    assert interface.nodes()[GATEWAY]["position"] == {"latitudeI": 1, "longitudeI": 2}


async def test_fixed_position_needs_no_restart() -> None:
    radio = Radio()
    client, interface = _client(radio)
    await client.async_set_position(fixed_position=True, latitude=47.1234567, longitude=-8.5, altitude=0)
    assert radio.fixed is not None
    assert (radio.fixed.latitude_i, radio.fixed.longitude_i) == (471234567, -85000000)
    assert radio.fixed.HasField("altitude")
    assert radio.writes == ["set_fixed_position"]
    assert interface.nodes()[GATEWAY]["position"]["latitudeI"] == 471234567

    await client.async_set_position(fixed_position=False, broadcast_secs=3600)
    assert radio.writes[1:] == ["remove_fixed_position", "set_config"]
    assert not radio.config.position.fixed_position
    assert interface.nodes()[GATEWAY]["position"] == {}


@pytest.mark.parametrize("change", [{"fixed_position": True}, {"broadcast_secs": 60}])
async def test_settings_the_node_did_not_store_are_reported(change: dict[str, Any]) -> None:
    client, _ = _client(Radio(stores=False))
    with pytest.raises(MeshtasticApiClientError) as raised:
        await client.async_set_position(**change)
    assert isinstance(raised.value.__cause__, MeshInterfaceRequestError)


async def test_websocket_position(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeClient()
    client.async_set_position = AsyncMock()
    entry = _make_entry(hass, client, require_admin=False)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/position", "entry_id": entry.entry_id}

    fixed = {"fixed_position": True, "latitude": 47.125, "longitude": 0.0, "altitude": 0}
    await ws.send_json({"id": 1, **command, **fixed})
    assert (await ws.receive_json())["success"]
    client.async_set_position.assert_awaited_once_with(**fixed)
    (logged,) = [r.getMessage() for r in caplog.records if r.name.endswith("meshtastic.chat") and "Position" in r.msg]
    assert "fixed_position" in logged
    assert "47.125" not in logged

    refused: tuple[dict[str, Any], ...] = (
        {},
        {"fixed_position": True, "latitude": 47.1},
        {"latitude": 47.1, "longitude": 8.1},
        {"fixed_position": False, "altitude": 3},
        {"fixed_position": True, "latitude": 91, "longitude": 8.1},
        {"broadcast_secs": -1},
    )
    for number, change in enumerate(refused, start=2):
        await ws.send_json({"id": number, **command, **change})
        assert (await ws.receive_json())["error"]["code"] == "invalid_format", change
    client.async_set_position.assert_awaited_once()

    await ws.send_json({"id": 10, **command, "smart_broadcast": False})
    assert (await ws.receive_json())["success"]
    client.async_set_position.assert_awaited_with(smart_broadcast=False)

    reader = await hass_ws_client(hass, hass_read_only_access_token)
    await reader.send_json({"id": 1, **command, "smart_broadcast": True})
    assert (await reader.receive_json())["error"]["code"] == "unauthorized"
    await reader.send_json({"id": 2, "type": "meshtastic/chat/gateways"})
    assert (await reader.receive_json())["result"][0]["can_edit_settings"] is False
    await async_unload_chat(hass, entry)


async def test_a_gateway_that_stays_away_does_not_block_later_changes(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.meshtastic.chat.CHAT_SETTINGS_TIMEOUT", 0.05)
    client = FakeClient()

    async def wait_for_the_gateway(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    client.async_set_position = wait_for_the_gateway
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/position", "entry_id": entry.entry_id, "broadcast_secs": 3600}
    await ws.send_json({"id": 1, **command})
    error = (await asyncio.wait_for(ws.receive_json(), 5))["error"]
    assert error["message"] == "The gateway did not answer in time. The change may still have been made."

    client.async_set_position = AsyncMock()
    await ws.send_json({"id": 2, **command})
    assert (await asyncio.wait_for(ws.receive_json(), 5))["success"]
    await async_unload_chat(hass, entry)


async def test_unloading_ends_changes_still_waiting(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    client = FakeClient()
    started = asyncio.Event()

    async def wait_for_the_gateway(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    client.async_set_position = wait_for_the_gateway
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/position", "entry_id": entry.entry_id, "broadcast_secs": 3600}
    await ws.send_json({"id": 1, **command})
    await ws.send_json({"id": 2, **command})  # waits for the first one
    await asyncio.wait_for(started.wait(), 5)
    await async_unload_chat(hass, entry)
    errors = [(await asyncio.wait_for(ws.receive_json(), 5))["error"]["message"] for _ in range(2)]
    assert set(errors) == {"The gateway did not answer in time. The change may still have been made."}
