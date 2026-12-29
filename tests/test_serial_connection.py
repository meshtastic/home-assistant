# SPDX-FileCopyrightText: 2026 Kris Rice
#
# SPDX-License-Identifier: MIT

"""Offline tests for serial disconnect: a fake writer holds the port until close completes."""

import asyncio
import contextlib
from typing import Any, cast

import pytest

from custom_components.meshtastic.aiomeshtastic.connection import serial
from custom_components.meshtastic.aiomeshtastic.connection.serial import SerialConnection


class FakeTransport:
    def __init__(self) -> None:
        self.aborted = False
        self.abort_event = asyncio.Event()
        self.release = asyncio.Event()

    def abort(self) -> None:
        self.aborted = True
        self.abort_event.set()

    async def wait_closed(self) -> None:
        await self.release.wait()


class FakeWriter:
    """A writer whose transport releases the port only when the test lets it."""

    def __init__(self) -> None:
        self.transport = FakeTransport()
        self.close_called = False
        self.release = asyncio.Event()

    def close(self) -> None:
        self.close_called = True

    async def wait_closed(self) -> None:
        await self.release.wait()


def _connection(writer: FakeWriter) -> SerialConnection:
    connection = SerialConnection("/dev/ttyFAKE0")
    connection._writer = cast("Any", writer)
    connection._reader = cast("Any", object())
    return connection


async def test_disconnect_waits_for_the_port_to_be_released() -> None:
    writer = FakeWriter()
    connection = _connection(writer)

    disconnect = asyncio.create_task(connection._disconnect())
    await asyncio.sleep(0.05)

    # The old transport is still closing, so a reload must not reopen the port yet.
    assert writer.close_called
    assert not disconnect.done()

    writer.release.set()
    await asyncio.wait_for(disconnect, 1)

    assert connection._writer is None
    assert connection._reader is None
    assert not writer.transport.aborted


async def test_disconnect_does_not_hang_when_close_never_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(serial, "_CLOSE_TIMEOUT_S", 0.01)
    writer = FakeWriter()
    connection = _connection(writer)

    await asyncio.wait_for(connection._disconnect(), 1)

    assert writer.close_called
    assert writer.transport.aborted
    assert connection._writer is None
    assert connection._reader is None


class SharedCloseWriter(FakeWriter):
    """
    A writer like the real one: wait_closed() awaits one shared close future.

    The transport keeps its own waiter, released only when the test says so,
    the way serialx closes the fd in a background task after abort().
    """

    transport: "SharedCloseTransport"

    def __init__(self) -> None:
        super().__init__()
        self.shared_close: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.port_held = True

    async def wait_closed(self) -> None:
        await self.shared_close

    def reopen(self) -> bool:
        return not self.port_held


class SharedCloseTransport(FakeTransport):
    def __init__(self, writer: SharedCloseWriter) -> None:
        super().__init__()
        self._writer = writer

    def release_port(self) -> None:
        self._writer.port_held = False
        self.release.set()


def _shared_close_connection() -> tuple[SharedCloseWriter, SerialConnection]:
    writer = SharedCloseWriter()
    writer.transport = SharedCloseTransport(writer)
    return writer, _connection(writer)


async def test_disconnect_returns_after_the_fd_release_when_the_close_wait_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(serial, "_CLOSE_TIMEOUT_S", 0.1)
    writer, connection = _shared_close_connection()

    disconnect = asyncio.create_task(connection._disconnect())
    await asyncio.wait_for(writer.transport.abort_event.wait(), 1)

    # The graceful wait timed out and abort() returned, but the fd still
    # holds the port, so a reload must not reopen it yet.
    assert writer.port_held
    assert not disconnect.done()

    # Disconnect returns normally once the fd is released, even though the
    # timed-out wait cancelled the writer's shared close future, and the
    # port can reopen immediately.
    writer.transport.release_port()
    await asyncio.wait_for(disconnect, 1)
    assert writer.shared_close.cancelled()
    assert writer.reopen()
    assert connection._writer is None
    assert connection._reader is None


async def test_cancelling_disconnect_during_the_fd_release_still_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(serial, "_CLOSE_TIMEOUT_S", 0.1)
    writer, connection = _shared_close_connection()

    disconnect = asyncio.create_task(connection._disconnect())
    await asyncio.wait_for(writer.transport.abort_event.wait(), 1)
    assert not disconnect.done()

    disconnect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disconnect

    assert connection._writer is None
    assert connection._reader is None


async def test_cancelled_disconnect_still_cleans_up_the_log_reader() -> None:
    writer = FakeWriter()
    connection = _connection(writer)
    log_reader = asyncio.StreamReader()
    connection._log_reader = log_reader

    async def read_log() -> None:
        # Mirrors the debug log task: blocked on readline until cancelled.
        with contextlib.suppress(asyncio.CancelledError):
            await log_reader.readline()

    log_task = asyncio.create_task(read_log())
    connection._log_reader_task = log_task
    await asyncio.sleep(0.01)

    disconnect = asyncio.create_task(connection._disconnect())
    await asyncio.sleep(0.05)
    assert not disconnect.done()

    disconnect.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disconnect

    assert writer.transport.aborted
    assert connection._writer is None
    assert connection._reader is None
    assert connection._log_reader is None
    assert connection._log_reader_task is None
    assert log_task.done()
