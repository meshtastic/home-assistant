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

    def abort(self) -> None:
        self.aborted = True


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


class AbortWriter(FakeWriter):
    """A writer whose graceful close times out; abort frees the fd only when let go."""

    def __init__(self) -> None:
        super().__init__()
        self.fd_release = asyncio.Event()
        self.wait_calls = 0

    async def wait_closed(self) -> None:
        self.wait_calls += 1
        if self.wait_calls == 1:
            # The graceful close timed out, as wait_for reports it.
            raise TimeoutError
        await self.fd_release.wait()


async def test_disconnect_waits_for_the_fd_release_after_aborting() -> None:
    writer = AbortWriter()
    connection = _connection(writer)

    disconnect = asyncio.create_task(connection._disconnect())
    await asyncio.sleep(0.05)

    # abort() returned, but the fd still holds the port, so a reload must not
    # reopen it yet.
    assert writer.transport.aborted
    assert not disconnect.done()

    writer.fd_release.set()
    await asyncio.wait_for(disconnect, 1)

    assert writer.wait_calls == 2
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
