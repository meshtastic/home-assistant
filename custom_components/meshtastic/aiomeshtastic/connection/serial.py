# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

import asyncio
import contextlib
import re
from asyncio import StreamReader, StreamReaderProtocol, StreamWriter
from typing import cast

import serialx

from custom_components.meshtastic.aiomeshtastic.connection import (
    ClientApiConnectionError,
)
from custom_components.meshtastic.aiomeshtastic.connection.streaming import (
    StreamingClientTransport,
)


class SerialConnectionError(ClientApiConnectionError):
    pass


# wait_closed() can hang while the transport releases the port; reload must not wait forever
_CLOSE_TIMEOUT_S = 5.0


class SerialConnection(StreamingClientTransport, asyncio.Protocol):
    def __init__(self, device: str, baud_rate: int = 115200, *, debug_logs: bool = False) -> None:
        super().__init__()
        self._log_reader_task: asyncio.Task | None = None
        self._log_reader: StreamReader | None = None
        self._writer: StreamWriter | None = None
        self._reader: StreamReader | None = None
        self._device = device
        self._baud_rate = baud_rate
        self._debug_logs = debug_logs

    async def _connect(self) -> None:
        loop = asyncio.get_running_loop()
        reader = StreamReader(loop=loop)
        protocol = StreamReaderProtocol(reader, loop=loop)
        transport, _ = await serialx.create_serial_connection(
            loop,
            lambda: protocol,
            self._device,
            baudrate=self._baud_rate,
            exclusive=True,
        )
        writer = StreamWriter(transport, protocol, reader, loop)
        self._reader = reader
        self._writer = writer

        if self._debug_logs:
            self._log_reader = StreamReader(loop=loop)

            async def read_log(reader: StreamReader) -> None:
                logger = self._logger.getChild("log")
                ansi_regex = (
                    r"\x1b("
                    r"(\[\??\d+[hl])|"
                    r"([=<>a-kzNM78])|"
                    r"([\(\)][a-b0-2])|"
                    r"(\[\d{0,2}[ma-dgkjqi])|"
                    r"(\[\d+;\d+[hfy]?)|"
                    r"(\[;?[hf])|"
                    r"(#[3-68])|"
                    r"([01356]n)|"
                    r"(O[mlnp-z]?)|"
                    r"(/Z)|"
                    r"(\d+)|"
                    r"(\[\?\d;\d0c)|"
                    r"(\d;\dR))"
                )

                ansi_escape = re.compile(ansi_regex, flags=re.IGNORECASE)
                while not reader.at_eof():
                    try:
                        line = await reader.readline()
                        line_str = line.decode(errors="replace")
                        log_mes = ansi_escape.sub("", line_str)
                        logger.debug(log_mes)
                    except asyncio.CancelledError:
                        break

            self._log_reader_task = asyncio.create_task(read_log(self._log_reader), name="log")

    async def _disconnect(self) -> None:
        try:
            if self._writer:
                writer = self._writer
                self._writer = None
                self._reader = None
                writer.close()
                try:
                    # The port stays busy until the transport finishes closing, so a
                    # reload reopening it right away must wait for the release.
                    await asyncio.wait_for(writer.wait_closed(), _CLOSE_TIMEOUT_S)
                except asyncio.CancelledError:
                    writer.transport.abort()
                    raise
                except Exception:
                    self._logger.debug("Graceful close of serial port failed, aborting", exc_info=True)
                    writer.transport.abort()
                    # abort() returns before serialx closes the fd in a background
                    # task, so wait bounded for that release too; a reload opening
                    # the port meanwhile fails on the old fd's exclusive lock. Wait
                    # on the transport, not the writer: the timed-out wait above
                    # cancelled the protocol's shared close future, so a second
                    # writer.wait_closed() would raise CancelledError at once.
                    # The transport's waiter is separate and resolves on release.
                    transport = cast("serialx.BaseSerialTransport", writer.transport)
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(transport.wait_closed(), _CLOSE_TIMEOUT_S)
        finally:
            # Cancellation during the wait above must not skip log cleanup;
            # the CancelledError still propagates once this block finishes.
            if self._log_reader:
                self._log_reader.at_eof()
                self._log_reader = None

            if self._log_reader_task is not None:
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        self._log_reader_task.cancel()
                        await self._log_reader_task
                finally:
                    self._log_reader_task = None

    async def _on_other_data(self, data: bytes) -> None:
        if self.START1 in data or self.START2 in data:
            pass

        if self._log_reader:
            self._log_reader.feed_data(data)

    @property
    def is_connected(self) -> bool:
        return self._writer is not None and self._reader is not None and not self._reader.at_eof()

    def _can_read(self) -> bool:
        return self._reader is not None and not self._reader.at_eof()

    async def _read_bytes(self, n: int = -1, *, exactly: int | None = None) -> bytes | None:
        if not self._can_read():
            msg = "Can not read bytes"
            raise ValueError(msg)
        assert self._reader is not None  # noqa: S101  # _can_read() above guarantees it
        try:
            if exactly is not None:
                return await self._reader.readexactly(exactly)
            return await self._reader.read(n=n)
        except (serialx.SerialException, OSError) as e:
            raise SerialConnectionError from e

    async def _write_bytes(self, data: bytes) -> bool:
        if self._writer is None:
            return False
        self._writer.write(data)
        return not self._writer.is_closing()
