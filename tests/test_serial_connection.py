# SPDX-FileCopyrightText: 2026 Kris Rice
#
# SPDX-License-Identifier: MIT

"""Offline tests for serial disconnect: a fake writer holds the port until close completes."""

import asyncio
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
