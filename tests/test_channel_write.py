# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Writing a channel keeps unedited settings and only reports a save the radio confirms."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.errors import MeshInterfaceRequestError, MeshRoutingError
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, channel_pb2, mesh_pb2
from custom_components.meshtastic.api import MeshtasticApiClient, MeshtasticApiClientError
from custom_components.meshtastic.chat import MeshtasticChat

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
    stored: channel_pb2.Channel, role: str, *, name: str = "Old", psk: bytes = b"o" * 32
) -> channel_pb2.Channel:
    client = object.__new__(MeshtasticApiClient)
    client._logger = MagicMock()
    client._interface = SimpleNamespace(
        connected_node_channels=lambda: [channel_pb2.Channel(index=0, role=Role.PRIMARY), stored],
        write_channel=AsyncMock(return_value=stored),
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


async def test_a_change_keeps_the_mute_and_the_id() -> None:
    stored = _stored(Role.SECONDARY)
    written = await _write(stored, "SECONDARY")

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


def _interface(old: channel_pb2.Channel, readback: Any) -> Any:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=0x1234)
    interface._connected_node_channels = [channel_pb2.Channel(index=0, role=Role.PRIMARY), old]
    interface._connected_node_ready.set()
    if isinstance(readback, BaseException):
        answers: list[Any] = [SimpleNamespace(), readback]
    else:
        response = SimpleNamespace(app_payload=admin_pb2.AdminMessage())
        response.app_payload.get_channel_response.CopyFrom(readback)
        answers = [SimpleNamespace(), response]
    interface.send_admin_message_await_response = AsyncMock(side_effect=answers)
    return interface


def _channel(name: str, psk: bytes = b"k" * 32) -> channel_pb2.Channel:
    channel = channel_pb2.Channel(index=1, role=Role.SECONDARY)
    channel.settings.name = name
    channel.settings.psk = psk
    return channel


async def test_a_rejected_write_is_not_reported_as_saved() -> None:
    """A delivery acknowledgement alone does not prove the radio stored the channel."""
    old = _channel("Old")
    interface = _interface(old, _channel("Old"))

    with pytest.raises(MeshInterfaceRequestError, match="did not store"):
        await interface.write_channel(_channel("New"))

    assert interface.connected_node_channels()[1].settings.name == "Old"


async def test_a_failed_readback_is_not_reported_as_saved() -> None:
    old = _channel("Old")
    interface = _interface(old, MeshRoutingError(mesh_pb2.Routing.Error.BAD_REQUEST))

    with pytest.raises(MeshRoutingError, match="BAD_REQUEST"):
        await interface.write_channel(_channel("New", b"n" * 32))

    assert interface.connected_node_channels()[1].settings.name == "Old"


async def test_a_failed_readback_blocks_sends_on_the_slot_until_confirmed() -> None:
    """The write was acknowledged, so the slot may already hold the new channel."""
    old = _channel("Private")
    interface = _interface(old, MeshInterfaceRequestError("No response received"))
    connection = interface._connection

    @asynccontextmanager
    async def text_turn(check: Any = None) -> Any:
        if check is not None:
            check()
        yield lambda: None

    connection.text_turn = text_turn
    connection.send_mesh_packet = AsyncMock()

    with pytest.raises(MeshInterfaceRequestError, match="No response"):
        await interface.write_channel(_channel("Open", b"\x01"))

    with pytest.raises(ValueError, match="not confirmed"):
        await interface.send_text_message("secret", channel_index=1)
    connection.send_mesh_packet.assert_not_awaited()

    confirmed = SimpleNamespace(app_payload=admin_pb2.AdminMessage())
    confirmed.app_payload.get_channel_response.CopyFrom(_channel("Open", b"\x01"))
    interface.send_admin_message_await_response = AsyncMock(return_value=confirmed)
    await interface.request_channel(1)

    await interface.send_text_message("hello", channel_index=1)
    connection.send_mesh_packet.assert_awaited_once()


async def test_a_stored_write_returns_the_readback() -> None:
    old = _channel("Old")
    interface = _interface(old, _channel("New"))

    stored = await interface.write_channel(_channel("New"))

    assert stored.settings.name == "New"
    assert interface.connected_node_channels()[1].settings.name == "New"


async def test_firmware_normalised_default_channel_is_saved() -> None:
    """Channels::fixupChannel stores the name "Default" as "" and the full default key as its index."""
    old = _channel("Old")
    readback = _channel("", b"\x01")
    interface = _interface(old, readback)

    stored = await interface.write_channel(_channel("Default", bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")))

    assert stored.settings.name == ""
    assert stored.settings.psk == b"\x01"


async def test_exact_default_key_readback_is_saved() -> None:
    """A radio may return the full default key exactly as it received it."""
    old = _channel("Old")
    default_key = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
    interface = _interface(old, _channel("", default_key))

    stored = await interface.write_channel(_channel("Default", default_key))

    assert stored.settings.name == ""
    assert stored.settings.psk == default_key


async def test_a_public_channel_save_returns_the_firmware_limited_precision() -> None:
    """Firmware 2.8.4 stores 15 bits on a public channel asked for 32; that save succeeded."""
    requested = _channel("Open", b"\x01")
    requested.settings.module_settings.position_precision = 32
    readback = _channel("Open", b"\x01")
    readback.settings.module_settings.position_precision = 15
    interface = _interface(_channel("Private"), readback)

    stored = await interface.write_channel(requested)

    assert stored.settings.module_settings.position_precision == 15


async def test_a_private_channel_precision_reduction_is_not_saved() -> None:
    requested = _channel("Private", b"n" * 32)
    requested.settings.module_settings.position_precision = 32
    readback = _channel("Private", b"n" * 32)
    readback.settings.module_settings.position_precision = 15
    interface = _interface(_channel("Old"), readback)

    with pytest.raises(MeshInterfaceRequestError, match="did not store"):
        await interface.write_channel(requested)


@pytest.mark.parametrize(
    ("firmware_version", "is_saved"), [("2.8.4", True), ("2.7.15", False)], ids=["limits", "older"]
)
async def test_an_unchanged_normalised_precision_is_saved_only_when_the_firmware_limits_it(
    firmware_version: str, *, is_saved: bool
) -> None:
    """A retry of a public channel already at 15 is not a failure on firmware that limits it to 15."""
    old = _channel("Open", b"\x01")
    old.settings.module_settings.position_precision = 15
    requested = _channel("Open", b"\x01")
    requested.settings.module_settings.position_precision = 32
    readback = _channel("Open", b"\x01")
    readback.settings.module_settings.position_precision = 15
    interface = _interface(old, readback)
    interface._connected_node_metadata = mesh_pb2.DeviceMetadata(firmware_version=firmware_version)

    if is_saved:
        stored = await interface.write_channel(requested)
        assert stored.settings.module_settings.position_precision == 15
    else:
        with pytest.raises(MeshInterfaceRequestError, match="did not store"):
            await interface.write_channel(requested)


@pytest.mark.parametrize(
    ("primary_psk", "is_saved"), [(b"\x01", True), (b"p" * 32, False)], ids=["public-primary", "private-primary"]
)
async def test_a_remote_secondary_without_a_key_is_judged_by_the_remote_primary(
    primary_psk: bytes, *, is_saved: bool
) -> None:
    """A secondary channel without a key inherits the remote primary's, public or private."""
    requested = _channel("Open", b"")
    requested.settings.module_settings.position_precision = 32
    readback = _channel("Open", b"")
    readback.settings.module_settings.position_precision = 15
    primary = channel_pb2.Channel(index=0, role=Role.PRIMARY)
    primary.settings.name = "Primary"
    primary.settings.psk = primary_psk
    interface = _interface(_channel("Old"), readback)

    def response(channel: channel_pb2.Channel) -> SimpleNamespace:
        answer = SimpleNamespace(app_payload=admin_pb2.AdminMessage())
        answer.app_payload.get_channel_response.CopyFrom(channel)
        return answer

    interface.send_admin_message_await_response = AsyncMock(
        side_effect=[SimpleNamespace(), response(readback), response(primary)]
    )

    if is_saved:
        stored = await interface.write_channel(requested, node=0x5678)
        assert stored.settings.module_settings.position_precision == 15
    else:
        with pytest.raises(MeshInterfaceRequestError, match="did not store"):
            await interface.write_channel(requested, node=0x5678)


@pytest.mark.parametrize("field", ["id", "use_aead"])
async def test_a_readback_with_another_id_or_aead_setting_is_not_saved(field: str) -> None:
    requested = _channel("New")
    requested.settings.id = 77
    requested.settings.use_aead = True
    readback = _channel("New")
    readback.settings.id = 77
    readback.settings.use_aead = True
    if field == "id":
        readback.settings.id = 78
    else:
        readback.settings.use_aead = False
    interface = _interface(_channel("Old"), readback)

    with pytest.raises(MeshInterfaceRequestError, match="did not store"):
        await interface.write_channel(requested)


def _text_turn(interface: Any) -> None:
    @asynccontextmanager
    async def text_turn(check: Any = None) -> Any:
        if check is not None:
            check()
        yield lambda: None

    interface._connection.text_turn = text_turn
    interface._connection.send_mesh_packet = AsyncMock()


async def test_a_failed_primary_readback_blocks_a_secondary_inheriting_its_key() -> None:
    primary = channel_pb2.Channel(index=0, role=Role.PRIMARY)
    primary.settings.name = "Primary"
    primary.settings.psk = b"o" * 32
    secondary = _channel("Secondary", b"")
    interface = _interface(secondary, MeshInterfaceRequestError("No response received"))
    interface._connected_node_channels = [primary, secondary]
    _text_turn(interface)

    replacement = channel_pb2.Channel(index=0, role=Role.PRIMARY)
    replacement.settings.name = "Primary"
    replacement.settings.psk = b"n" * 32
    with pytest.raises(MeshInterfaceRequestError, match="No response"):
        await interface.write_channel(replacement)

    with pytest.raises(ValueError, match="not confirmed"):
        await interface.send_text_message("secret", channel_index=1)
    interface._connection.send_mesh_packet.assert_not_awaited()


async def test_a_stale_reconnect_does_not_release_texts_on_the_slot() -> None:
    """
    A reconnect snapshot can predate the queued write, so it must not clear the block.

    The write was acknowledged and its readback dropped; the reconnect then
    reports the old private channel while the radio applies the queued
    change to the public one. Only an explicit read confirms the slot.
    """
    interface = _interface(_channel("Private"), MeshInterfaceRequestError("No response received"))
    _text_turn(interface)
    with pytest.raises(MeshInterfaceRequestError, match="No response"):
        await interface.write_channel(_channel("Open", b"\x01"))

    packet = mesh_pb2.FromRadio()
    packet.channel.CopyFrom(_channel("Private"))
    await interface._commit_staged_reconnect_packets([packet])

    with pytest.raises(ValueError, match="not confirmed"):
        await interface.send_text_message("secret", channel_index=1)
    interface._connection.send_mesh_packet.assert_not_awaited()

    confirmed = SimpleNamespace(app_payload=admin_pb2.AdminMessage())
    confirmed.app_payload.get_channel_response.CopyFrom(_channel("Open", b"\x01"))
    interface.send_admin_message_await_response = AsyncMock(return_value=confirmed)
    await interface.request_channel(1)

    await interface.send_text_message("hello", channel_index=1)
    interface._connection.send_mesh_packet.assert_awaited_once()


async def test_a_completed_startup_exchange_does_not_confirm_the_slot() -> None:
    interface = _interface(_channel("Open", b"\x01"), _channel("Open", b"\x01"))
    _text_turn(interface)
    interface._unconfirmed_channel_slots.add(1)
    interface._pending_config_completions[5] = asyncio.get_running_loop().create_future()

    interface._fail_pending_config_completions()
    assert 1 in interface._unconfirmed_channel_slots

    interface._pending_config_completions[5] = asyncio.get_running_loop().create_future()
    packet = mesh_pb2.FromRadio(config_complete_id=5)
    interface._resolve_pending_config_completion(packet)
    assert 1 in interface._unconfirmed_channel_slots

    with pytest.raises(ValueError, match="not confirmed"):
        await interface.send_text_message("secret", channel_index=1)
    interface._connection.send_mesh_packet.assert_not_awaited()

    confirmed = SimpleNamespace(app_payload=admin_pb2.AdminMessage())
    confirmed.app_payload.get_channel_response.CopyFrom(_channel("Open", b"\x01"))
    interface.send_admin_message_await_response = AsyncMock(return_value=confirmed)
    await interface.request_channel(1)
    await interface.send_text_message("hello", channel_index=1)
    interface._connection.send_mesh_packet.assert_awaited_once()


def _response(channel: channel_pb2.Channel | None) -> SimpleNamespace:
    response = SimpleNamespace(app_payload=admin_pb2.AdminMessage())
    if channel is not None:
        response.app_payload.get_channel_response.CopyFrom(channel)
    return response


async def _unconfirmed_private_slot() -> Any:
    """Private slot 1 was replaced by a public channel, but the readback was dropped."""
    interface = _interface(_channel("Private"), MeshInterfaceRequestError("No response received"))
    _text_turn(interface)
    with pytest.raises(MeshInterfaceRequestError, match="No response"):
        await interface.write_channel(_channel("Open", b"\x01"))
    return interface


async def test_a_read_of_another_slot_does_not_confirm_the_requested_slot() -> None:
    interface = await _unconfirmed_private_slot()
    other = channel_pb2.Channel(index=2, role=Role.SECONDARY)
    other.settings.name = "Hikers"
    interface.send_admin_message_await_response = AsyncMock(return_value=_response(other))

    with pytest.raises(MeshInterfaceRequestError, match="did not identify the requested channel"):
        await interface.request_channel(1)

    assert interface.connected_node_channels()[1].settings.name == "Private"
    with pytest.raises(ValueError, match="not confirmed"):
        await interface.send_text_message("secret", channel_index=1)
    interface._connection.send_mesh_packet.assert_not_awaited()

    interface.send_admin_message_await_response = AsyncMock(return_value=_response(_channel("Open", b"\x01")))
    await interface.request_channel(1)

    assert interface.connected_node_channels()[1].settings.name == "Open"
    await interface.send_text_message("hello", channel_index=1)
    interface._connection.send_mesh_packet.assert_awaited_once()


async def test_a_read_of_another_slot_does_not_let_a_stale_edit_through() -> None:
    interface = await _unconfirmed_private_slot()
    other = channel_pb2.Channel(index=2, role=Role.SECONDARY)
    other.settings.name = "Hikers"
    interface.send_admin_message_await_response = AsyncMock(return_value=_response(other))

    client = object.__new__(MeshtasticApiClient)
    client._interface = interface
    client.async_write_channel = AsyncMock()
    chat = object.__new__(MeshtasticChat)
    chat.entry = SimpleNamespace(runtime_data=SimpleNamespace(client=client))

    with pytest.raises(MeshtasticApiClientError):
        await chat.async_set_channel(1, expected_url="stale", role="DISABLED")

    client.async_write_channel.assert_not_awaited()
    assert interface.connected_node_channels()[1].settings.name == "Private"


async def test_a_read_without_a_channel_response_is_rejected_for_slot_zero() -> None:
    primary = channel_pb2.Channel(index=0, role=Role.PRIMARY)
    primary.settings.name = "Primary"
    primary.settings.psk = b"o" * 32
    interface = _interface(_channel("Private"), _channel("Private"))
    interface._connected_node_channels = [primary, _channel("Private")]
    interface.send_admin_message_await_response = AsyncMock(return_value=_response(None))

    with pytest.raises(MeshInterfaceRequestError, match="did not identify the requested channel"):
        await interface.request_channel(0)

    assert interface.connected_node_channels()[0].settings.name == "Primary"


@pytest.mark.parametrize(
    ("old", "requested", "settled", "is_saved"),
    [
        (_channel("Private"), _channel("Open", b"\x01"), _channel("Private"), False),
        (_channel("Private"), _channel("Open", b"\x01"), _channel("Open", b"\x01"), True),
    ],
    ids=["old-channel", "requested-channel"],
)
async def test_a_concurrent_read_before_the_ack_is_compared_before_reporting_saved(
    old: channel_pb2.Channel, requested: channel_pb2.Channel, settled: channel_pb2.Channel, *, is_saved: bool
) -> None:
    """A read settling the slot while the write awaits its ACK does not prove the write stored."""
    interface = _interface(old, settled)
    write_sent = asyncio.Event()
    release_ack = asyncio.Event()

    async def answer(*, message: admin_pb2.AdminMessage, **_kwargs: Any) -> Any:
        if message.HasField("set_channel"):
            write_sent.set()
            await release_ack.wait()
            return SimpleNamespace()
        return _response(settled)

    interface.send_admin_message_await_response = AsyncMock(side_effect=answer)
    write_task = asyncio.create_task(interface.write_channel(requested))
    await write_sent.wait()

    read = await interface.request_channel(1)
    assert read.settings.name == settled.settings.name
    release_ack.set()

    if is_saved:
        stored = await write_task
        assert stored.settings.name == "Open"
    else:
        with pytest.raises(MeshInterfaceRequestError, match="did not store"):
            await write_task
    assert interface.connected_node_channels()[1].settings.name == settled.settings.name


async def test_a_concurrent_read_before_the_ack_keeps_public_precision_normalisation() -> None:
    """The settled comparison is acknowledged, so firmware-limited precision still counts as saved."""
    old = _channel("Open", b"\x01")
    old.settings.module_settings.position_precision = 15
    requested = _channel("Open", b"\x01")
    requested.settings.module_settings.position_precision = 32
    settled = _channel("Open", b"\x01")
    settled.settings.module_settings.position_precision = 15
    interface = _interface(old, settled)
    interface._connected_node_metadata = mesh_pb2.DeviceMetadata(firmware_version="2.8.4")
    write_sent = asyncio.Event()
    release_ack = asyncio.Event()

    async def answer(*, message: admin_pb2.AdminMessage, **_kwargs: Any) -> Any:
        if message.HasField("set_channel"):
            write_sent.set()
            await release_ack.wait()
            return SimpleNamespace()
        return _response(settled)

    interface.send_admin_message_await_response = AsyncMock(side_effect=answer)
    write_task = asyncio.create_task(interface.write_channel(requested))
    await write_sent.wait()
    await interface.request_channel(1)
    release_ack.set()

    stored = await write_task
    assert stored.settings.module_settings.position_precision == 15


async def _write_awaiting_ack(
    interface: Any, requested: channel_pb2.Channel, settled: channel_pb2.Channel
) -> tuple[asyncio.Task[channel_pb2.Channel], asyncio.Event]:
    """Start a write whose acknowledgement waits until the event is set; reads answer ``settled``."""
    write_sent = asyncio.Event()
    release_ack = asyncio.Event()

    async def answer(*, message: admin_pb2.AdminMessage, **_kwargs: Any) -> Any:
        if message.HasField("set_channel"):
            write_sent.set()
            await release_ack.wait()
            return SimpleNamespace()
        return _response(settled)

    interface.send_admin_message_await_response = AsyncMock(side_effect=answer)
    write_task = asyncio.create_task(interface.write_channel(requested))
    await write_sent.wait()
    return write_task, release_ack


async def test_a_late_stale_channel_packet_does_not_reject_a_settled_write() -> None:
    """The confirming readback is compared, not whatever the packet loop last put in the cache."""
    interface = _interface(_channel("Private"), _channel("Open", b"\x01"))
    write_task, release_ack = await _write_awaiting_ack(interface, _channel("Open", b"\x01"), _channel("Open", b"\x01"))
    await interface.request_channel(1)

    packet = mesh_pb2.FromRadio()
    packet.channel.CopyFrom(_channel("Private"))
    await interface._process_connected_node_packets(packet)
    assert interface.connected_node_channels()[1].settings.name == "Private"
    release_ack.set()

    stored = await write_task
    assert stored.settings.name == "Open"


async def test_a_write_settled_without_a_readback_is_not_reported_as_saved() -> None:
    """No confirming readback means no comparison against the request itself."""
    interface = _interface(_channel("Private"), _channel("Open", b"\x01"))
    write_task, release_ack = await _write_awaiting_ack(interface, _channel("Open", b"\x01"), _channel("Open", b"\x01"))

    # a stop drops the open write and the snapshot is cleared before the
    # acknowledgement resumes, so the cache no longer holds the slot at all
    interface._drop_channel_write(1)
    interface._clear_config_snapshot()
    release_ack.set()

    with pytest.raises(MeshInterfaceRequestError, match="did not store"):
        await write_task
