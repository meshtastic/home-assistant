# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""The radio's time zone is filled in when it has none, and otherwise left alone."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.errors import MeshInterfaceRequestError
from custom_components.meshtastic.aiomeshtastic.interface import posix_tz_string
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, config_pb2, mesh_pb2

Role = config_pb2.Config.DeviceConfig.Role


def _interface_with_tzdef(tzdef: str) -> MeshInterface:
    interface = MeshInterface(connection=None, enable_mqtt_proxy=False)
    interface.request_device_config = AsyncMock(return_value=config_pb2.Config.DeviceConfig(tzdef=tzdef))
    interface.write_device_config = AsyncMock()
    return interface


async def test_a_zone_set_on_the_radio_is_never_overwritten() -> None:
    interface = _interface_with_tzdef("CET-1CEST,M3.5.0,M10.5.0/3")

    assert not await interface.write_timezone_if_unset("America/Chicago")

    interface.write_device_config.assert_not_awaited()


async def test_a_radio_without_a_zone_gets_the_given_one() -> None:
    interface = _interface_with_tzdef("")

    assert await interface.write_timezone_if_unset("America/Chicago")

    written = interface.write_device_config.await_args.args[0]
    assert written.tzdef == "CST6CDT,M3.2.0,M11.1.0"


async def test_an_unknown_zone_writes_nothing() -> None:
    interface = _interface_with_tzdef("")

    assert not await interface.write_timezone_if_unset("Not/AZone")

    interface.write_device_config.assert_not_awaited()


def test_the_posix_string_comes_from_the_named_zone() -> None:
    assert posix_tz_string("Europe/Amsterdam") == "CET-1CEST,M3.5.0,M10.5.0/3"
    assert posix_tz_string("UTC") == "UTC0"


def test_a_path_is_not_a_zone() -> None:
    assert posix_tz_string("../../etc/passwd") is None


def _interface_answering(reply: admin_pb2.AdminMessage | None, written: list[admin_pb2.AdminMessage]) -> MeshInterface:
    interface = MeshInterface(connection=None, enable_mqtt_proxy=False)

    async def send(*, message: admin_pb2.AdminMessage, **_kwargs: Any) -> Any:
        if message.HasField("set_config"):
            written.append(message)
            return SimpleNamespace(app_payload=admin_pb2.AdminMessage())
        assert message.get_config_request == admin_pb2.AdminMessage.ConfigType.DEVICE_CONFIG
        return None if reply is None else SimpleNamespace(app_payload=reply)

    interface.send_admin_message_await_response = send  # type: ignore[method-assign]
    return interface


def _device_reply(tzdef: str) -> admin_pb2.AdminMessage:
    device = config_pb2.Config.DeviceConfig(role=Role.CLIENT_MUTE, node_info_broadcast_secs=10800, tzdef=tzdef)
    return admin_pb2.AdminMessage(get_config_response=config_pb2.Config(device=device))


@pytest.mark.parametrize(
    "reply",
    [
        admin_pb2.AdminMessage(get_device_metadata_response=mesh_pb2.DeviceMetadata(firmware_version="2.7.26")),
        admin_pb2.AdminMessage(get_config_response=config_pb2.Config(lora=config_pb2.Config.LoRaConfig(hop_limit=3))),
        admin_pb2.AdminMessage(get_config_response=config_pb2.Config()),
        admin_pb2.AdminMessage(),
        None,
    ],
    ids=["metadata", "another-config", "empty-config", "empty-reply", "no-reply"],
)
async def test_an_unexpected_reply_writes_nothing(reply: admin_pb2.AdminMessage | None) -> None:
    written: list[admin_pb2.AdminMessage] = []
    interface = _interface_answering(reply, written)

    with pytest.raises(MeshInterfaceRequestError, match=r"something else|connection ended"):
        await interface.write_timezone_if_unset("America/Chicago")

    assert not written


async def test_a_valid_reply_with_a_zone_writes_nothing() -> None:
    written: list[admin_pb2.AdminMessage] = []
    interface = _interface_answering(_device_reply("UTC0"), written)

    assert not await interface.write_timezone_if_unset("America/Chicago")
    assert not written


async def test_a_valid_reply_without_a_zone_changes_only_tzdef() -> None:
    written: list[admin_pb2.AdminMessage] = []
    interface = _interface_answering(_device_reply(""), written)

    assert await interface.write_timezone_if_unset("America/Chicago")

    assert len(written) == 1
    device = written[0].set_config.device
    assert device.role == Role.CLIENT_MUTE
    assert device.node_info_broadcast_secs == 10800
    assert device.tzdef == "CST6CDT,M3.2.0,M11.1.0"
