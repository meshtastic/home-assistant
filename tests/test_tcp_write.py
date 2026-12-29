# SPDX-FileCopyrightText: 2026 Joe Meyer
#
# SPDX-License-Identifier: MIT

import asyncio
import contextlib

import pytest

from custom_components.meshtastic.aiomeshtastic.connection.tcp import TcpConnection


@pytest.mark.usefixtures("socket_enabled")
async def test_a_write_after_the_radio_dropped_the_connection_is_not_reported_as_sent() -> None:
    accepted: asyncio.Queue[asyncio.StreamWriter] = asyncio.Queue()
    server = await asyncio.start_server(lambda _reader, writer: accepted.put(writer), "127.0.0.1", 0)
    connection = TcpConnection("127.0.0.1", server.sockets[0].getsockname()[1])
    await connection._connect()
    radio = await accepted.get()
    assert await connection._write_bytes(b"x") is True

    radio.transport.abort()
    writer = connection._writer
    assert writer is not None
    with contextlib.suppress(ConnectionError):
        await asyncio.wait_for(writer.wait_closed(), 5)

    assert await connection._write_bytes(b"x") is False
    await connection._disconnect()
    server.close()
