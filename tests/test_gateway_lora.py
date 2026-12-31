# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.meshtastic.aiomeshtastic.connection.errors import ClientApiNotConnectedError
from custom_components.meshtastic.aiomeshtastic.errors import MeshInterfaceRequestError
from custom_components.meshtastic.aiomeshtastic.interface import MeshInterface
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, config_pb2, mesh_pb2
from custom_components.meshtastic.api import MeshtasticApiClient, MeshtasticApiClientError
from custom_components.meshtastic.chat import async_setup_chat, async_unload_chat

from .test_chat import GATEWAY, FakeClient, _make_entry

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.typing import WebSocketGenerator

LoRa = config_pb2.Config.LoRaConfig


class Radio:
    """Answers admin messages like ``AdminModule::handleSetConfig`` and ``handleGetConfig``."""

    def __init__(self, correct: Callable[[LoRa], None] | None = None, **lora: Any) -> None:
        self.correct = correct
        self.is_ack_lost = False
        self.reads = 0
        self.config = config_pb2.Config()
        self.config.lora.CopyFrom(LoRa(use_preset=True, hop_limit=3, tx_power=20, channel_num=7, **lora))

    async def send(self, *, node: int | None, message: admin_pb2.AdminMessage, expect_response: bool = True) -> Any:
        assert node is None
        reply = admin_pb2.AdminMessage()
        if message.HasField("set_config"):
            assert not expect_response
            self.config.CopyFrom(message.set_config)
            if self.correct is not None:
                self.correct(self.config.lora)
            if self.is_ack_lost:
                msg = "No acknowledgement received"
                raise MeshInterfaceRequestError(msg)
        else:
            assert message.get_config_request == admin_pb2.AdminMessage.ConfigType.LORA_CONFIG
            self.reads += 1
            reply.get_config_response.CopyFrom(self.config)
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


def _interface(radio: Radio, firmware: str = "2.7.26.54e0d8d") -> MeshInterface:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._connected_node_metadata = mesh_pb2.DeviceMetadata(firmware_version=firmware)
    interface.send_admin_message_await_response = radio.send
    return interface


async def test_a_connection_lost_during_the_readback_is_reported_as_unverified() -> None:
    radio = Radio(region=LoRa.US)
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
        await interface.write_lora_settings(hop_limit=5)


@pytest.mark.parametrize("answer", WRONG_ANSWERS, ids=["metadata", "another-config"])
async def test_an_unexpected_answer_prevents_the_change(answer: admin_pb2.AdminMessage) -> None:
    radio = Radio(region=LoRa.US, tx_enabled=True)
    before = str(radio.config)
    _misanswer(radio, 1, answer)
    interface = _interface(radio)
    with pytest.raises(MeshInterfaceRequestError, match="something else"):
        await interface.write_lora_settings(hop_limit=5)
    assert str(radio.config) == before
    assert not interface._connected_node_local_config.ListFields()


@pytest.mark.parametrize("answer", WRONG_ANSWERS, ids=["metadata", "another-config"])
async def test_an_unexpected_answer_does_not_verify_the_change(answer: admin_pb2.AdminMessage) -> None:
    radio = Radio(region=LoRa.US, tx_enabled=True)
    _misanswer(radio, 2, answer)
    interface = _interface(radio)
    with pytest.raises(MeshInterfaceRequestError, match="could not be verified"):
        await interface.write_lora_settings(hop_limit=5)
    lora = radio.config.lora
    assert (lora.hop_limit, lora.region, lora.tx_enabled, lora.tx_power, lora.channel_num) == (5, LoRa.US, True, 20, 7)
    # read once more for the details, as the node does not restart for this change
    assert interface._connected_node_local_config.lora == lora
    assert not interface._connected_node_local_config.HasField("device")


async def test_a_lost_acknowledgement_does_not_leave_old_settings_behind() -> None:
    radio = Radio(region=LoRa.US)
    radio.is_ack_lost = True
    interface = _interface(radio)
    with pytest.raises(MeshInterfaceRequestError, match="No acknowledgement"):
        await interface.write_lora_settings(hop_limit=0)
    # texts without a hop limit of their own go by these settings, and the node does not restart for this change
    assert interface._connected_node_local_config.lora == radio.config.lora
    assert radio.config.lora.hop_limit == 0
    assert not interface.may_be_renumbered


async def test_hop_limit_keeps_the_rest_of_the_config() -> None:
    radio = Radio(region=LoRa.EU_868)
    interface = _interface(radio)
    await interface.write_lora_settings(hop_limit=5)
    lora = radio.config.lora
    assert (lora.hop_limit, lora.region, lora.tx_power, lora.channel_num) == (5, LoRa.EU_868, 20, 7)
    assert interface._connected_node_local_config.lora.hop_limit == 5


async def test_a_new_preset_replaces_custom_values_and_the_slot() -> None:
    radio = Radio(region=LoRa.EU_868)
    radio.config.lora.use_preset = False
    await _interface(radio).write_lora_settings(modem_preset=LoRa.MEDIUM_FAST)
    lora = radio.config.lora
    assert (lora.modem_preset, lora.use_preset, lora.channel_num) == (LoRa.MEDIUM_FAST, True, 0)


async def test_settings_the_node_corrects_are_reported() -> None:
    def correct(lora: LoRa) -> None:
        lora.modem_preset = LoRa.LONG_FAST

    interface = _interface(Radio(correct, region=LoRa.EU_868))
    with pytest.raises(MeshInterfaceRequestError, match="region EU_868, modem preset LONG_FAST and hop limit 3"):
        await interface.write_lora_settings(modem_preset=LoRa.SHORT_TURBO)


@pytest.mark.parametrize(
    ("firmware", "is_renumbered", "reads"), [("2.7.26.54e0d8d", False, 2), ("2.8.4.518d1da", True, 1)]
)
@pytest.mark.parametrize("is_ack_lost", [False, True])
async def test_first_region_can_renumber_the_node(
    firmware: str, *, is_renumbered: bool, reads: int, is_ack_lost: bool
) -> None:
    radio = Radio()
    radio.is_ack_lost = is_ack_lost
    interface = _interface(radio, firmware)
    with pytest.raises(MeshInterfaceRequestError) if is_ack_lost else contextlib.nullcontext():
        await interface.write_lora_settings(region=LoRa.US)
    assert radio.config.lora.region == LoRa.US
    assert interface.may_be_renumbered is is_renumbered
    assert radio.reads == reads


def _client(presets: mesh_pb2.LoRaRegionPresetMap | None, *, is_licensed: bool = False) -> MeshtasticApiClient:
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    user = {"isLicensed": True} if is_licensed else {}
    client._interface = SimpleNamespace(lora_region_presets=lambda: presets, connected_node=lambda: {"user": user})
    return client


def test_choices_of_older_firmware() -> None:
    choices = _client(None).lora_choices()
    regions = {region["value"]: region for region in choices["regions"]}
    assert {"US", "EU_868", "BR_902"} <= set(regions)
    assert not {"UNSET", "UA_868", "EU_N_868", "ITU1_2M"} & set(regions)
    assert regions["US"]["label"] == "United States"
    presets = {preset["value"] for preset in choices["presets"]}
    assert {"LONG_FAST", "LONG_TURBO"} <= presets
    assert not {"LONG_SLOW", "VERY_LONG_SLOW", "NARROW_FAST"} & presets
    assert set(regions["US"]["presets"]) == presets


@pytest.mark.parametrize(("is_licensed", "regions"), [(False, ["EU_868"]), (True, ["EU_868", "ITU1_2M"])])
def test_choices_reported_by_the_node(regions: list[str], *, is_licensed: bool) -> None:
    groups = [
        mesh_pb2.LoRaPresetGroup(presets=[LoRa.LONG_FAST, LoRa.LONG_SLOW], default_preset=LoRa.LONG_FAST),
        mesh_pb2.LoRaPresetGroup(presets=[LoRa.TINY_FAST], default_preset=LoRa.TINY_FAST, licensed_only=True),
    ]
    region_groups = [
        mesh_pb2.LoRaRegionPresets(region=LoRa.UNSET, group_index=0),
        mesh_pb2.LoRaRegionPresets(region=LoRa.EU_868, group_index=0),
        mesh_pb2.LoRaRegionPresets(region=LoRa.ITU1_2M, group_index=1),
        mesh_pb2.LoRaRegionPresets(region=LoRa.US, group_index=9),
    ]
    reported = mesh_pb2.LoRaRegionPresetMap(groups=groups, region_groups=region_groups)
    choices = _client(reported, is_licensed=is_licensed).lora_choices()
    assert [region["value"] for region in choices["regions"]] == regions
    assert choices["regions"][0]["presets"] == ["LONG_FAST", "LONG_SLOW"]
    assert choices["regions"][0]["default_preset"] == "LONG_FAST"
    # what the node reports is offered with its label, also LONG_SLOW, which the protobufs mark as deprecated
    labels = {preset["value"]: preset["label"] for preset in choices["presets"]}
    assert labels["LONG_SLOW"] == "Long Range - Slow"
    assert ("TINY_FAST" in labels) is is_licensed
    assert "MEDIUM_FAST" not in labels


async def test_reported_regions_do_not_outlive_the_firmware_that_reported_them() -> None:
    interface = _interface(Radio())
    reported = mesh_pb2.LoRaRegionPresetMap(region_groups=[mesh_pb2.LoRaRegionPresets(region=LoRa.EU_868)])
    new, old = (mesh_pb2.DeviceMetadata(firmware_version=version) for version in ("2.8.0.abc", "2.7.26.54e0d8d"))
    for packet in (mesh_pb2.FromRadio(metadata=new), mesh_pb2.FromRadio(region_presets=reported)):
        await interface._process_connected_node_packets(packet)
    assert interface.lora_region_presets() == reported
    await interface._process_connected_node_packets(mesh_pb2.FromRadio(metadata=old))
    assert interface.lora_region_presets() is None


async def test_websocket_lora(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeClient()
    client.async_set_lora = AsyncMock()
    reload = MagicMock()
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)
    entry = _make_entry(hass, client, require_admin=False)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/lora", "entry_id": entry.entry_id}

    await ws.send_json({"id": 1, **command, "hop_limit": 0})
    assert (await ws.receive_json())["success"]
    client.async_set_lora.assert_awaited_once_with(hop_limit=0)
    reload.assert_not_called()

    refused: tuple[dict[str, Any], ...] = (
        {},
        {"hop_limit": 8},
        {"region": "US"},
        {"region": "UNSET"},
        {"modem_preset": "NARROW_FAST"},
        {"region": "EU_N_868"},  # the current preset is not allowed there
    )
    for number, change in enumerate(refused, start=2):
        await ws.send_json({"id": number, **command, **change})
        assert (await ws.receive_json())["error"]["code"] == "invalid_format", change
    client.async_set_lora.assert_awaited_once()

    client.may_be_renumbered = True
    first_region = {**command, "region": "EU_N_868", "modem_preset": "NARROW_FAST"}
    # the node can have made the change although it is reported as failed, also when it is given up
    failures = (MeshtasticApiClientError("No acknowledgement"), TimeoutError("No answer"))
    for number, failure in enumerate(failures, start=11):
        client.async_set_lora.side_effect = failure
        await ws.send_json({"id": number, **first_region})
        assert str(failure) in (await ws.receive_json())["error"]["message"]
    assert reload.call_args_list == [call(entry.entry_id)] * 2
    entry.mock_state(hass, ConfigEntryState.UNLOAD_IN_PROGRESS)
    await ws.send_json({"id": 13, **first_region})
    assert not (await ws.receive_json())["success"]
    assert reload.call_count == 2

    reader = await hass_ws_client(hass, hass_read_only_access_token)
    await reader.send_json({"id": 1, **command, "hop_limit": 3})
    assert (await reader.receive_json())["error"]["code"] == "unauthorized"
    await reader.send_json({"id": 2, "type": "meshtastic/chat/gateways"})
    assert (await reader.receive_json())["result"][0]["can_edit_settings"] is False
    await async_unload_chat(hass, entry)


@pytest.mark.parametrize(
    ("stored", "error"),
    [
        ({"region": "EU_N_868", "usePreset": True, "modemPreset": "NARROW_FAST"}, None),
        (
            {"usePreset": True, "modemPreset": "NARROW_FAST"},
            "did not store the settings as requested, it now uses region UNSET",
        ),
        (
            {"region": "EU_N_868", "usePreset": False, "modemPreset": "NARROW_FAST"},
            "it now uses region EU_N_868, modem preset none (custom values)",
        ),
        (None, "did not come back in time to verify it"),
    ],
    ids=["stored", "dropped", "custom-values", "stays-away"],
)
async def test_first_region_is_verified_after_the_reload(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    monkeypatch: pytest.MonkeyPatch,
    stored: dict[str, Any] | None,
    error: str | None,
) -> None:
    client = FakeClient()
    client.async_set_lora = AsyncMock()
    client.may_be_renumbered = True
    entry = _make_entry(hass, client)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    await async_setup_chat(hass, entry)

    async def set_up_again() -> None:
        await asyncio.sleep(0)
        entry.mock_state(hass, ConfigEntryState.LOADED)

    def reload(_entry_id: str) -> None:
        entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
        if stored is not None:
            entry.runtime_data.client = FakeClient()
            entry.runtime_data.client.async_get_node_local_config = AsyncMock(return_value={"lora": stored})
            hass.async_create_task(set_up_again(), eager_start=False)

    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", reload)
    if stored is None:
        monkeypatch.setattr("custom_components.meshtastic.chat.CHAT_SETTINGS_TIMEOUT", 0.05)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/lora", "entry_id": entry.entry_id}
    await ws.send_json({"id": 1, **command, "region": "EU_N_868", "modem_preset": "NARROW_FAST"})
    answer = await asyncio.wait_for(ws.receive_json(), 5)
    assert answer["success"] is (error is None)
    if error is not None:
        assert error in answer["error"]["message"]
    await async_unload_chat(hass, entry)


async def test_a_gateway_that_stays_away_does_not_block_later_changes(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("custom_components.meshtastic.chat.CHAT_SETTINGS_TIMEOUT", 0.05)
    client = FakeClient()

    async def wait_for_the_gateway(*_args: Any, **_kwargs: Any) -> None:
        await asyncio.Event().wait()

    client.async_set_lora = wait_for_the_gateway
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/lora", "entry_id": entry.entry_id, "hop_limit": 3}
    await ws.send_json({"id": 1, **command})
    error = (await asyncio.wait_for(ws.receive_json(), 5))["error"]
    assert error["message"] == "The gateway did not answer in time. The change may still have been made."

    client.async_set_lora = AsyncMock()
    await ws.send_json({"id": 2, **command})
    assert (await asyncio.wait_for(ws.receive_json(), 5))["success"]
    await async_unload_chat(hass, entry)


async def test_unloading_ends_changes_still_waiting(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    client = FakeClient()
    started = asyncio.Event()

    async def wait_for_the_gateway(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    client.async_set_lora = wait_for_the_gateway
    entry = _make_entry(hass, client)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    command = {"type": "meshtastic/chat/gateway/lora", "entry_id": entry.entry_id, "hop_limit": 3}
    await ws.send_json({"id": 1, **command})
    await ws.send_json({"id": 2, **command})  # waits for the first one
    await asyncio.wait_for(started.wait(), 5)
    await async_unload_chat(hass, entry)
    errors = [(await asyncio.wait_for(ws.receive_json(), 5))["error"]["message"] for _ in range(2)]
    assert set(errors) == {"The gateway did not answer in time. The change may still have been made."}
