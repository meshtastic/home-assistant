# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Writing a channel keeps the settings that Home Assistant does not edit."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.meshtastic.aiomeshtastic.errors import MeshtasticError
from custom_components.meshtastic.aiomeshtastic.protobuf import channel_pb2
from custom_components.meshtastic.api import MeshtasticApiClient

Role = channel_pb2.Channel.Role


def _stored(role: channel_pb2.Channel.Role.ValueType) -> channel_pb2.Channel:
    channel = channel_pb2.Channel(index=1, role=role)
    channel.settings.name = "Old"
    channel.settings.psk = b"o" * 32
    channel.settings.id = 77
    channel.settings.module_settings.is_muted = True
    channel.settings.module_settings.position_precision = 32
    return channel


async def _write(
    stored: channel_pb2.Channel, role: str, *, readable: bool = True, name: str = "Old", psk: bytes = b"o" * 32
) -> channel_pb2.Channel:
    known = channel_pb2.Channel()
    known.CopyFrom(stored)
    if readable:
        known.settings.module_settings.is_muted = False
    client = object.__new__(MeshtasticApiClient)
    client._logger = MagicMock()
    client._interface = SimpleNamespace(
        connected_node_channels=lambda: [channel_pb2.Channel(index=0, role=Role.PRIMARY), known],
        write_channel=AsyncMock(),
        request_channel=AsyncMock(return_value=stored) if readable else AsyncMock(side_effect=MeshtasticError),
    )
    await client.async_write_channel(
        1,
        role=role,
        name=name,
        psk=psk,
        uplink_enabled=True,
        downlink_enabled=False,
        position_precision=0,
    )
    return client._interface.write_channel.await_args.args[0]


@pytest.mark.parametrize("readable", [True, False], ids=["read-from-radio", "last-known"])
async def test_a_change_keeps_the_mute_and_the_id(*, readable: bool) -> None:
    stored = _stored(Role.SECONDARY)
    written = await _write(stored, "SECONDARY", readable=readable)

    assert written.settings.module_settings.is_muted
    assert written.settings.id == 77
    assert written.settings.uplink_enabled
    assert written.settings.module_settings.position_precision == 0
    assert stored.settings.module_settings.position_precision == 32


@pytest.mark.parametrize("change", [{"name": "New"}, {"psk": b"n" * 32}], ids=["name", "key"])
async def test_another_name_or_key_gets_another_id(change: dict[str, Any]) -> None:
    stored = _stored(Role.SECONDARY)
    written = await _write(stored, "SECONDARY", **change)

    assert written.settings.module_settings.is_muted
    assert written.settings.id not in (0, 77)
    assert stored.settings.id == 77


async def test_a_channel_without_an_id_stays_without_one() -> None:
    stored = _stored(Role.SECONDARY)
    stored.settings.id = 0
    written = await _write(stored, "SECONDARY", name="New")

    assert written.settings.id == 0


@pytest.mark.parametrize(
    ("before", "after"), [(Role.DISABLED, "SECONDARY"), (Role.SECONDARY, "DISABLED")], ids=["new", "deleted"]
)
async def test_a_new_or_deleted_channel_inherits_nothing(
    before: channel_pb2.Channel.Role.ValueType, after: str
) -> None:
    written = await _write(_stored(before), after)

    assert not written.settings.module_settings.is_muted
    assert written.settings.id == 0
