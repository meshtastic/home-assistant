# SPDX-FileCopyrightText: 2026 Fredrik Hedberg
#
# SPDX-License-Identifier: MIT

"""GATT operations share a connection even during notification setup and cleanup."""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from bleak.exc import BleakError, BleakGATTProtocolError

from custom_components.meshtastic.aiomeshtastic.connection import bluetooth
from custom_components.meshtastic.aiomeshtastic.connection.bluetooth import (
    BluetoothConnection,
    BluetoothConnectionError,
)
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Coroutine

ADDRESS = "AA:BB:CC:DD:EE:FF"


class ControlledClient:
    """Suspend selected operations and record actual backend overlap."""

    def __init__(self) -> None:
        self.is_connected = True
        self.active = 0
        self.max_active = 0
        self.calls: list[str] = []
        self.started: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)
        self.gates: dict[str, asyncio.Event] = {}
        self.outcomes: defaultdict[str, deque[Any]] = defaultdict(deque)

    def hold(self, name: str) -> None:
        self.gates[name] = asyncio.Event()

    def release(self, name: str) -> None:
        self.gates[name].set()

    async def call(self, name: str, default: Any = None) -> Any:
        self.calls.append(name)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started[name].set()
        try:
            if name in self.gates:
                await self.gates[name].wait()
            await asyncio.sleep(0)
            result = self.outcomes[name].popleft() if self.outcomes[name] else default
            if isinstance(result, BaseException):
                raise result
            return result
        finally:
            self.active -= 1

    async def start_notify(self, _characteristic: Any, _callback: Any) -> None:
        await self.call("start_notify")

    async def stop_notify(self, _characteristic: Any) -> None:
        await self.call("stop_notify")

    async def read_gatt_char(self, _characteristic: Any) -> bytes:
        return await self.call("read", mesh_pb2.FromRadio(config_complete_id=1).SerializeToString())

    async def write_gatt_char(self, _characteristic: Any, _data: bytes) -> None:
        await self.call("write")

    async def pair(self) -> None:
        await self.call("pair")


class Radio:
    """Keep every task and stream available for cleanup after failed assertions."""

    def __init__(self) -> None:
        self.client = ControlledClient()
        self.connection = BluetoothConnection(ADDRESS)
        self.connection._bleak_client = self.client
        self.connection._ble_from_num = object()  # type: ignore[assignment]
        self.connection._ble_from_radio = object()  # type: ignore[assignment]
        self.connection._ble_to_radio = object()  # type: ignore[assignment]
        self.payload = mesh_pb2.ToRadio(want_config_id=1).SerializeToString()
        self.tasks: list[asyncio.Task[Any]] = []
        self.streams: list[AsyncGenerator[mesh_pb2.FromRadio, Any]] = []

    def task(self, coroutine: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine)
        self.tasks.append(task)
        return task

    def stream(self) -> AsyncGenerator[mesh_pb2.FromRadio, Any]:
        stream = self.connection._packet_stream()
        self.streams.append(stream)
        return stream

    async def started(self, operation: str) -> None:
        await asyncio.wait_for(self.client.started[operation].wait(), timeout=2)

    async def assert_usable(self) -> None:
        assert await asyncio.wait_for(self.connection._send_packet(self.payload), timeout=2)
        assert self.client.active == 0


@pytest.fixture
async def radio() -> AsyncIterator[Radio]:
    radio = Radio()
    try:
        yield radio
    finally:
        for task in radio.tasks:
            task.cancel()
        for gate in radio.client.gates.values():
            gate.set()
        await asyncio.gather(*radio.tasks, return_exceptions=True)
        await asyncio.gather(*(stream.aclose() for stream in radio.streams), return_exceptions=True)


async def _schedule_pending_operations() -> None:
    # wait_for() creates an extra task for notification operations; let those tasks enter the backend too.
    for _ in range(4):
        await asyncio.sleep(0)


@pytest.mark.parametrize("blocked", ["start_notify", "read"])
async def test_stream_setup_and_reads_serialize_with_configuration_write(radio: Radio, blocked: str) -> None:
    radio.client.hold(blocked)
    stream = radio.stream()
    receive = radio.task(anext(stream))
    await radio.started(blocked)
    write = radio.task(radio.connection._send_packet(radio.payload))
    await _schedule_pending_operations()

    assert "write" not in radio.client.calls

    radio.client.release(blocked)
    packet, written = await asyncio.wait_for(asyncio.gather(receive, write), timeout=2)
    await stream.aclose()

    assert written
    assert packet.config_complete_id == 1
    assert radio.client.max_active == 1


async def test_stream_cleanup_waits_for_inflight_write(radio: Radio) -> None:
    stream = radio.stream()
    await anext(stream)
    radio.client.hold("write")
    write = radio.task(radio.connection._send_packet(radio.payload))
    await radio.started("write")
    close = radio.task(stream.aclose())
    await _schedule_pending_operations()

    assert "stop_notify" not in radio.client.calls

    radio.client.release("write")
    await asyncio.wait_for(asyncio.gather(write, close), timeout=2)

    assert radio.client.calls[-1] == "stop_notify"
    assert radio.client.max_active == 1


async def test_notification_restart_serializes_stop_with_write(radio: Radio) -> None:
    radio.client.outcomes["read"].append(b"")
    radio.client.hold("stop_notify")

    async def restart_then_cancel(*args: Any) -> None:
        await args[-1]()
        raise asyncio.CancelledError

    with patch.object(radio.connection, "_handle_notify_wait", restart_then_cancel):
        receive = radio.task(anext(radio.stream()))
        await radio.started("stop_notify")
        write = radio.task(radio.connection._send_packet(radio.payload))
        await _schedule_pending_operations()

        assert "write" not in radio.client.calls

        radio.client.release("stop_notify")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(receive, timeout=2)
        assert await asyncio.wait_for(write, timeout=2)

    assert radio.client.calls.count("start_notify") == 2
    assert radio.client.max_active == 1


async def test_failed_notification_setup_still_cleans_up(radio: Radio) -> None:
    failure = BleakError("setup failed")
    radio.client.outcomes["start_notify"].append(failure)

    with pytest.raises(BluetoothConnectionError) as raised:
        await anext(radio.stream())

    assert raised.value.__cause__ is failure
    assert radio.client.calls == ["start_notify", "stop_notify"]


async def test_cancelled_notification_setup_still_cleans_up(radio: Radio) -> None:
    radio.client.hold("start_notify")
    receive = radio.task(anext(radio.stream()))
    await radio.started("start_notify")
    receive.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(receive, timeout=2)

    assert radio.client.calls == ["start_notify", "stop_notify"]
    assert radio.client.max_active == 1
    await radio.assert_usable()


async def test_notification_start_cancelled_while_queued_does_not_unsubscribe(radio: Radio) -> None:
    radio.client.hold("write")
    write = radio.task(radio.connection._send_packet(radio.payload))
    await radio.started("write")
    receive = radio.task(anext(radio.stream()))
    await _schedule_pending_operations()
    receive.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(receive, timeout=2)

    assert radio.client.calls == ["write"]
    radio.client.release("write")
    assert await write
    await radio.assert_usable()


async def test_cleanup_timeout_includes_waiting_for_inflight_write(radio: Radio) -> None:
    stream = radio.stream()
    await anext(stream)
    radio.client.hold("write")
    write = radio.task(radio.connection._send_packet(radio.payload))
    await radio.started("write")

    # Expire the cleanup deadline at its first suspension: waiting to acquire the GATT lock.
    with patch.object(bluetooth, "_NOTIFY_TIMEOUT", 0):
        await asyncio.wait_for(stream.aclose(), timeout=2)

    assert "stop_notify" not in radio.client.calls
    assert not write.done()
    radio.client.release("write")
    assert await write
    await radio.assert_usable()


async def test_cancellation_of_queued_operation_does_not_call_backend(radio: Radio) -> None:
    radio.client.hold("write")
    first = radio.task(radio.connection._send_packet(radio.payload))
    await radio.started("write")
    queued = radio.task(radio.connection._gatt(lambda: radio.client.read_gatt_char(None)))
    await _schedule_pending_operations()
    queued.cancel()

    with pytest.raises(asyncio.CancelledError):
        await queued

    radio.client.release("write")
    assert await first
    assert "read" not in radio.client.calls
    await radio.assert_usable()


async def test_cancellation_of_active_operation_releases_lock(radio: Radio) -> None:
    radio.client.hold("write")
    active = radio.task(radio.connection._send_packet(radio.payload))
    await radio.started("write")
    active.cancel()

    with pytest.raises(asyncio.CancelledError):
        await active

    radio.client.release("write")
    await radio.assert_usable()


@pytest.mark.parametrize("cleanup_error", [None, TimeoutError(), BleakError("disconnected")])
async def test_cancelled_stream_cleans_up_without_suppressing_cancellation(
    radio: Radio, cleanup_error: Exception | None
) -> None:
    radio.client.hold("read")
    radio.client.outcomes["stop_notify"].append(cleanup_error)
    receive = radio.task(anext(radio.stream()))
    await radio.started("read")
    receive.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(receive, timeout=2)

    assert radio.client.calls[-1] == "stop_notify"
    assert radio.client.max_active == 1
    await radio.assert_usable()


@pytest.mark.parametrize("auth_code", [0x05, 0x0F], ids=["authentication", "encryption"])
async def test_pairing_and_retry_remain_atomic_against_other_operations(radio: Radio, auth_code: int) -> None:
    radio.client.outcomes["read"].extend([BleakGATTProtocolError(auth_code), b"ok"])
    radio.client.hold("pair")
    read = radio.task(radio.connection._gatt(lambda: radio.client.read_gatt_char(None)))
    await radio.started("pair")
    write = radio.task(radio.connection._send_packet(radio.payload))
    await _schedule_pending_operations()

    assert "write" not in radio.client.calls

    radio.client.release("pair")
    result, written = await asyncio.wait_for(asyncio.gather(read, write), timeout=2)

    assert result == b"ok"
    assert written
    assert radio.client.calls == ["read", "pair", "read", "write"]
    assert radio.client.max_active == 1


async def test_pairing_cancellation_releases_lock(radio: Radio) -> None:
    radio.client.outcomes["read"].append(BleakGATTProtocolError(0x05))
    radio.client.hold("pair")
    active = radio.task(radio.connection._gatt(lambda: radio.client.read_gatt_char(None)))
    await radio.started("pair")
    active.cancel()

    with pytest.raises(asyncio.CancelledError):
        await active

    assert radio.connection._pair_attempted
    assert not radio.connection._paired
    await radio.assert_usable()


async def test_cleanup_authentication_error_does_not_initiate_pairing(radio: Radio) -> None:
    stream = radio.stream()
    await anext(stream)
    radio.client.outcomes["stop_notify"].append(BleakGATTProtocolError(0x05))

    await stream.aclose()

    assert "pair" not in radio.client.calls
    await radio.assert_usable()
