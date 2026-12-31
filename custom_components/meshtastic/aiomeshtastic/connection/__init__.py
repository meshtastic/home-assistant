# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
# SPDX-FileCopyrightText: 2025 Ovidiu D. Nițan @ov1d1u
#
# SPDX-License-Identifier: MIT

import asyncio
import contextlib
import logging
import math
import random
import time
from abc import abstractmethod
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any, Self

import google
from google.protobuf.message import Message

from ..const import TEXT_MESSAGE_INTERVAL  # noqa: TID252
from ..packet import Packet  # noqa: TID252
from ..protobuf import mesh_pb2, portnums_pb2  # noqa: TID252
from ..redact import without_secrets  # noqa: TID252
from .errors import (
    ClientApiConnectFailedError,
    ClientApiConnectionError,
    ClientApiConnectionInterruptedError,
    ClientApiDisconnectFailedError,
    ClientApiListenInterruptedError,
    ClientApiNotConnectedError,
)
from .listener import ClientApiConnectionPacketStreamListener

LOGGER = logging.getLogger(__package__)


class _LazyProtobufLog:
    """
    Defer protobuf formatting until a log record is actually emitted.

    repr() of a protobuf is expensive and these are logged per packet. Passed
    as a logging argument it would otherwise be evaluated on every call, even
    with debug logging disabled, which is enough to stall the event loop while
    a node database is streaming.
    """

    __slots__ = ("_message",)

    def __init__(self, message: Message) -> None:
        self._message = message

    def __str__(self) -> str:
        # users attach debug logs to bug reports, and the config exchange carries keys and passwords
        return repr(without_secrets(self._message)).replace("\n", "")

    __repr__ = __str__


class ClientApiConnection:
    _CONFIG_ID_MINIMAL = 69420

    def __init__(self) -> None:
        self._packet_stream_listeners: list[ClientApiConnectionPacketStreamListener] = []
        self._on_demand_streaming_task: asyncio.Task | None = None
        self._pending_config_requests: dict[int, asyncio.Event] = {}
        # told of every write to the radio, Home Assistant's own and other clients'
        self.on_write: Callable[[mesh_pb2.ToRadio], None] | None = None
        self._processing_packets_consumer_count = 0
        self._processing_packets_consumer_lock = asyncio.Lock()
        self._on_demand_streaming_processing_lock = asyncio.Lock()
        self._on_demand_streaming_processing_stop = asyncio.Event()
        self._current_packet_id: int | None = None
        self._interrupted_writes: deque[int] = deque(maxlen=16)
        self._queue_status: mesh_pb2.QueueStatus | None = None
        self._queue_status_update = asyncio.Event()
        self._link = 0
        self._write_turn = asyncio.Lock()
        self._text_turn = asyncio.Lock()
        self._last_text_write = -math.inf
        self._check_text: Callable[[], None] | None = None
        self._logger = LOGGER.getChild(self.__class__.__name__)
        self._reconnect_lock = asyncio.Lock()
        self._reconnect_in_progress = asyncio.Event()
        self._reconnect_completed = asyncio.Event()
        self._reconnect_failed = asyncio.Event()
        self._reconnect_status_lock = asyncio.Lock()

    async def connect(self) -> None:
        try:
            await self._connect()
        except ClientApiConnectionError:
            raise
        except Exception as e:
            raise ClientApiConnectFailedError from e
        self._start_new_link()

    async def disconnect(self) -> None:
        for listener in self._packet_stream_listeners:
            listener.close()

        try:
            await self._disconnect()
        except ClientApiConnectionError:
            raise
        except Exception as e:
            raise ClientApiDisconnectFailedError from e

        await self._stop_on_demand_steaming_task()

    async def _stop_on_demand_steaming_task(self) -> None:
        async with self._on_demand_streaming_processing_lock:
            if self._on_demand_streaming_task is not None:
                self._on_demand_streaming_processing_stop.set()
                task = self._on_demand_streaming_task
                task.cancel()
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                finally:
                    if self._on_demand_streaming_task is not None:
                        self._on_demand_streaming_task = None

    @abstractmethod
    async def _connect(self) -> None:
        pass

    @abstractmethod
    async def _disconnect(self) -> None:
        pass

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        pass

    async def __aenter__(self) -> Self:
        if not self.is_connected:
            await self.connect()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.disconnect()

    async def listen(
        self, on_start: Coroutine | None = None, queue_size: int = 16
    ) -> AsyncGenerator[mesh_pb2.FromRadio, None]:
        """
        Yield the received packets, after running ``on_start``.

        Once ``queue_size`` packets wait to be taken, nothing more is received; 0 sets no limit.
        """
        if not self.is_connected:
            if on_start is not None:
                on_start.close()
            raise ClientApiNotConnectedError

        async with self._ensure_processing_packets():
            with ClientApiConnectionPacketStreamListener(queue_size) as listener:
                self._packet_stream_listeners.append(listener)
                try:
                    if on_start is not None:
                        try:
                            await on_start
                        except Exception as e:
                            raise ClientApiConnectionError(str(e)) from e
                    async for packet in listener:
                        yield packet
                except Exception as e:
                    raise ClientApiListenInterruptedError(str(e)) from e
                finally:
                    with contextlib.suppress(ValueError):
                        self._packet_stream_listeners.remove(listener)

    async def nodes(self) -> AsyncIterable[mesh_pb2.NodeInfo]:
        async for packet in self.listen():
            if packet.HasField("node_info"):
                self._logger.debug("Received node info: %s", self._protobuf_log(packet.node_info))
                yield packet.node_info

    async def _process_packet_stream(self) -> None:
        if self._reconnect_in_progress.is_set():
            self._logger.debug("Reconnect in progress, need to wait")
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_completed.wait()
                self._logger.debug("Reconnect completed")

        if not self.is_connected:
            self._logger.debug("Not connected")
            raise ClientApiNotConnectedError

        try:
            async for packet in self._packet_stream():
                await self._update_queue_status(packet)
                await self._notify_packet_stream_listeners(packet)
                # give listener higher change to process packet before continuing ourselves
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            self._logger.debug("Packet stream processing cancelled", exc_info=True)
            raise
        except Exception as e:
            await self._notify_packet_stream_listeners_error(e)
            raise
        finally:
            await self._close_packet_stream_listeners()

    async def _update_queue_status(self, packet: mesh_pb2.FromRadio) -> None:
        if packet.HasField("queueStatus"):
            self._queue_status = packet.queueStatus
            self._queue_status_update.set()
            self._queue_status_update.clear()
            self._logger.debug("New Queue Status: %s", repr(self._queue_status).replace("\n", ""))

    def _start_new_link(self) -> None:
        """Forget the packets counted on the previous link, and end the sends still waiting on it."""
        self._link += 1
        self._write_turn = asyncio.Lock()
        if self._queue_status is not None:
            maxlen = self._queue_status.maxlen
            self._queue_status = mesh_pb2.QueueStatus(free=maxlen, maxlen=maxlen)
        self._queue_status_update.set()
        self._queue_status_update.clear()

    def _require_link(self, link: int) -> None:
        """Refuse a packet meant for an earlier link: the radio's channels may have changed since."""
        if link != self._link:
            msg = "Connection was replaced before the packet was sent"
            raise ClientApiConnectionInterruptedError(msg)

    async def _notify_packet_stream_listeners(self, packet: mesh_pb2.FromRadio, *, sequential: bool = False) -> None:
        async def notify(listener: ClientApiConnectionPacketStreamListener, new_packet: mesh_pb2.FromRadio) -> None:
            try:
                await listener.notify(new_packet)
            except Exception:
                self._logger.warning("Listener notify failed: %s", listener, exc_info=True)

        if sequential:
            for listener in self._packet_stream_listeners:
                await notify(listener, packet)
        else:
            await asyncio.wait(
                [asyncio.create_task(notify(listener, packet)) for listener in self._packet_stream_listeners]
            )

    async def _close_packet_stream_listeners(self) -> None:
        for listener in self._packet_stream_listeners:
            listener.close()

    async def _notify_packet_stream_listeners_error(self, e: Exception) -> None:
        for listener in self._packet_stream_listeners:
            listener.set_failure(e)

    @abstractmethod
    def _packet_stream(self) -> AsyncIterable[mesh_pb2.FromRadio]:
        pass

    @abstractmethod
    async def _send_packet(self, packet: bytes) -> bool:
        pass

    async def send_heartbeat(self) -> None:
        p = mesh_pb2.ToRadio()
        p.heartbeat.CopyFrom(mesh_pb2.Heartbeat())
        if not await self.send_packet(p):
            msg = "Heartbeat failed"
            raise ClientApiConnectionInterruptedError(msg)

    def next_want_config_id(self, minimal: bool = False) -> int:  # noqa: FBT001, FBT002
        """Allocate the want_config_id for a configuration request, before it is sent."""
        if minimal:
            return self._CONFIG_ID_MINIMAL
        # not using 0 as config id as it is default for config_complete_id
        want_config_id = random.randint(1, 0xFFFFFFFF)  # noqa: S311
        if want_config_id == self._CONFIG_ID_MINIMAL:
            want_config_id += 1
        return want_config_id

    async def send_want_config(self, want_config_id: int) -> None:
        """
        Ask the radio for its configuration under an allocated want_config_id.

        The caller must already be listening for the reply and must register
        its interest in the id before sending: this only sends the request, so
        a caller whose packet loop owns the stream can watch that stream for
        the matching config_complete_id instead of opening a second consumer
        that would race the loop applying the same records.
        """
        await self.send_packet(mesh_pb2.ToRadio(want_config_id=want_config_id))

    async def request_config(
        self,
        minimal: bool = False,  # noqa: FBT001, FBT002
        on_packet: Callable[[mesh_pb2.FromRadio], Awaitable[None]] | None = None,
    ) -> bool:
        start_config_packet = mesh_pb2.ToRadio(want_config_id=self.next_want_config_id(minimal))

        async for packet in self.listen(on_start=self.send_packet(start_config_packet)):
            if on_packet is not None:
                try:
                    await on_packet(packet)
                except Exception:
                    self._logger.warning("Request config packet callback failed", exc_info=True)
            try:
                if (
                    packet.HasField("config_complete_id")
                    and packet.config_complete_id == start_config_packet.want_config_id
                ):
                    return True
            except Exception:
                self._logger.warning("Failed to check request config", exc_info=True)
        return False

    def extract_mesh_packet_data(self, from_radio: mesh_pb2.FromRadio) -> mesh_pb2.Data | None:
        if not from_radio.HasField("packet"):
            return None

        packet = from_radio.packet
        if not packet.HasField("decoded"):
            self._logger.debug("Packet could not be decoded: %s", self._protobuf_log(packet))
            return None

        return packet.decoded

    async def send_mesh_packet(  # noqa: PLR0913
        self,
        to_node: int,
        message: google.protobuf.message.Message | bytes,
        port_num: portnums_pb2.PortNum.ValueType = portnums_pb2.PortNum.PRIVATE_APP,
        priority: mesh_pb2.MeshPacket.Priority.ValueType = mesh_pb2.MeshPacket.Priority.DEFAULT,
        channel_index: int | None = None,
        *,
        from_node: int | None = None,
        ack: bool = False,
        reply_id: int | None = None,
        emoji: bool = False,
        want_response: bool = False,
        hop_limit: int | None = None,
        packet_id: int | None = None,
        out_callback: Callable[[Packet], Awaitable[None]] | None = None,
        ack_callback: Callable[[Packet[mesh_pb2.Routing]], Awaitable[None]] | None = None,
        ack_from: int | None = None,
        response_callback: Callable[[Packet], Awaitable[None]] | None = None,
        notification_callback: Callable[[mesh_pb2.ClientNotification], None] | None = None,
    ) -> Packet | None:
        """
        Send a packet, and with ``ack`` or ``want_response`` wait for the answer to it.

        With ``ack_from`` only that node can acknowledge it. The radio also acknowledges a packet itself, once it
        hears another node repeat it. An answer is an acknowledgement too: the radio reports no other one after it.
        An error ends the wait whoever reports it.

        ``notification_callback`` gets the notifications the radio sends to its user until the answer arrives.
        """
        mesh_packet = mesh_pb2.MeshPacket()
        if channel_index is not None:
            mesh_packet.channel = channel_index
        mesh_packet.decoded.payload = (
            message.SerializeToString() if (isinstance(message, google.protobuf.message.Message)) else message
        )
        mesh_packet.decoded.portnum = port_num
        mesh_packet.decoded.want_response = want_response
        if reply_id is not None:
            mesh_packet.decoded.reply_id = reply_id
        if emoji:
            mesh_packet.decoded.emoji = 1
        mesh_packet.id = packet_id or self.generate_packet_id()
        if from_node is not None:
            mesh_packet.__setattr__("from", from_node)
        mesh_packet.to = to_node
        mesh_packet.priority = priority
        mesh_packet.want_ack = ack
        if hop_limit is not None:
            mesh_packet.hop_limit = hop_limit

        to_radio = mesh_pb2.ToRadio()
        to_radio.packet.CopyFrom(mesh_packet)

        if not ack and not want_response:
            await self._send_or_raise(to_radio)
            if out_callback is not None:
                try:
                    await out_callback(Packet(to_radio))
                except Exception:
                    self._logger.debug("Out callback failed", exc_info=True)
            return None

        return await self._send_await_response(
            to_radio,
            want_response=want_response,
            out_callback=out_callback,
            ack_callback=ack_callback,
            ack_from=ack_from,
            response_callback=response_callback,
            notification_callback=notification_callback,
        )

    @staticmethod
    def _pass_notification(
        from_radio: mesh_pb2.FromRadio, callback: Callable[[mesh_pb2.ClientNotification], None] | None
    ) -> None:
        if callback is not None and from_radio.HasField("clientNotification"):
            callback(from_radio.clientNotification)

    async def _send_await_response(  # noqa: PLR0913
        self,
        to_radio: mesh_pb2.ToRadio,
        *,
        want_response: bool = False,
        out_callback: Callable[[Packet], Awaitable[None]] | None = None,
        ack_callback: Callable[[Packet[mesh_pb2.Routing]], Awaitable[None]] | None = None,
        ack_from: int | None = None,
        response_callback: Callable[[Packet], Awaitable[None]] | None = None,
        notification_callback: Callable[[mesh_pb2.ClientNotification], None] | None = None,
    ) -> Packet | None:
        ack_packet = None
        response_packet = None

        async def on_start() -> None:
            await self._send_or_raise(to_radio)
            if out_callback is not None:
                try:
                    await out_callback(Packet(to_radio))
                except Exception:
                    self._logger.debug("Out callback failed", exc_info=True)

        async for from_radio in self.listen(on_start=on_start(), queue_size=0):
            # in the order the radio sent them, so a notification is known before the answer that follows it
            self._pass_notification(from_radio, notification_callback)
            packet: Packet[Any] = Packet(from_radio)
            if packet.data is None or packet.data.request_id != to_radio.packet.id:
                continue

            if packet.is_malformed:
                self._logger.debug("Ignoring a malformed reply")
                continue

            if packet.data.portnum == portnums_pb2.PortNum.ROUTING_APP:
                self._logger.debug("Received routing ACK: %s", packet.app_payload)
                is_error = packet.app_payload.error_reason != mesh_pb2.Routing.Error.NONE
                if is_error or ack_from in (None, packet.from_id):
                    ack_packet = packet
                if ack_callback is not None:
                    try:
                        await ack_callback(packet)
                    except Exception:
                        self._logger.debug("Ack callback failed", exc_info=True)
            else:
                self._logger.debug("Received response")
                response_packet = packet
                if ack_from in (None, packet.from_id):
                    ack_packet = packet
                if response_callback is not None:
                    try:
                        await response_callback(response_packet)
                    except Exception:
                        self._logger.debug("Response callback failed", exc_info=True)

            awaited_packet = response_packet if want_response else ack_packet
            if awaited_packet is None:
                continue

            return awaited_packet

        return None

    def generate_packet_id(self) -> int:
        if self._current_packet_id is None:
            self._current_packet_id = random.randint(0, 0xFFFFFFFF)  # noqa: S311

        next_packet_id = (self._current_packet_id + 1) & 0xFFFFFFFF
        next_packet_id = next_packet_id & 0x3FF
        random_part = (random.randint(0, 0x3FFFFF) << 10) & 0xFFFFFFFF  # noqa: S311
        self._current_packet_id = next_packet_id | random_part
        return self._current_packet_id

    def is_write_interrupted(self, packet_id: int) -> bool:
        """Say whether the write of this packet was cancelled halfway, so the radio may have it."""
        return packet_id in self._interrupted_writes

    async def send_packet(self, to_radio: mesh_pb2.ToRadio) -> bool:
        try:
            return await self._send_queued(to_radio)
        finally:
            self._note_write(to_radio)

    async def _send_or_raise(self, to_radio: mesh_pb2.ToRadio) -> None:
        if not await self.send_packet(to_radio):
            msg = "The radio did not take the packet"
            raise ClientApiConnectionInterruptedError(msg)

    @asynccontextmanager
    async def text_turn(self, check: Callable[[], None] | None = None) -> AsyncIterator[Callable[[], None]]:
        """
        Wait until the radio accepts another text; calling the given function after the write ends the turn.

        ``check`` is called right before the write and refuses the text by raising an exception.
        """
        held = True

        def end_turn() -> None:
            nonlocal held
            if held:
                held = False
                self._check_text = None
                self._text_turn.release()

        await self._text_turn.acquire()
        self._check_text = check
        try:
            while (wait := self._text_gap()) > 0:  # noqa: ASYNC110
                await asyncio.sleep(wait)
            yield end_turn
        finally:
            end_turn()

    def _text_gap(self) -> float:
        """Return the seconds until the radio accepts another text."""
        return self._last_text_write + TEXT_MESSAGE_INTERVAL - time.monotonic()

    async def forward(self, packet: bytes, to_radio: mesh_pb2.ToRadio) -> bool:
        """Send another client's ToRadio (the web client's or a proxy client's) to the radio as received."""
        link = self._link
        try:
            async with self._write_turn:
                self._require_link(link)
                return await self._write(packet, to_radio)
        finally:
            self._note_write(to_radio)

    async def _write(self, packet: bytes, to_radio: mesh_pb2.ToRadio) -> bool:
        is_sent = True
        try:
            is_sent = await self._send_packet(packet)
        finally:
            if is_sent and to_radio.packet.decoded.portnum == portnums_pb2.PortNum.TEXT_MESSAGE_APP:
                self._last_text_write = time.monotonic()
        return is_sent

    def _note_write(self, to_radio: mesh_pb2.ToRadio) -> None:
        if self.on_write is not None:
            try:
                self.on_write(to_radio)
            except Exception:
                self._logger.warning("Watching a write to the radio failed", exc_info=True)

    async def _send_queued(self, to_radio: mesh_pb2.ToRadio) -> bool:
        packet: bytes = to_radio.SerializeToString()
        link = self._link

        if not to_radio.HasField("packet"):
            async with self._write_turn:
                self._require_link(link)
                return await self._send_packet(packet)
        self._logger.debug(
            "Sending packet (id=0x%x fr=0x%x to=0x%x)",
            to_radio.packet.id,
            getattr(to_radio.packet, "from"),
            to_radio.packet.to,
        )
        is_text = to_radio.packet.decoded.portnum == portnums_pb2.PortNum.TEXT_MESSAGE_APP
        while True:
            async with self._write_turn:
                self._require_link(link)
                is_queue_full = self._queue_status is not None and self._queue_status.free == 0
                wait = self._text_gap() if is_text else 0
                if not is_queue_full and wait <= 0:
                    if is_text and self._check_text is not None:
                        self._check_text()
                    if self._queue_status is not None:
                        self._queue_status.free -= 1
                    return await self._write(packet, to_radio)
            if is_queue_full:
                await self._wait_for_queue_update()
            else:
                await asyncio.sleep(wait)

    async def _wait_for_queue_update(self) -> None:
        self._logger.debug("Queue is full, waiting")
        queue_status_update_task = asyncio.create_task(self._queue_status_update.wait())
        sleep_task = asyncio.create_task(asyncio.sleep(1.0))
        try:
            await asyncio.wait([queue_status_update_task, sleep_task], return_when=asyncio.FIRST_COMPLETED)
        finally:  # also when the send itself is cancelled
            queue_status_update_task.cancel()
            sleep_task.cancel()

    @asynccontextmanager
    async def _ensure_processing_packets(self) -> AsyncIterator[None]:
        if not self.is_connected:
            raise ClientApiNotConnectedError

        if self._reconnect_in_progress.is_set():
            self._logger.debug("_ensure_processing_packets but reconnect in progress")
            await self._reconnect_completed.wait()

        async with self._processing_packets_consumer_lock:
            # start consuming
            if self._processing_packets_consumer_count == 0:
                await self._start_on_demand_stream_processor()

            self._processing_packets_consumer_count += 1
        try:
            yield
        finally:
            async with self._processing_packets_consumer_lock:
                self._processing_packets_consumer_count -= 1

                # stop consuming when no consumer left
                if self._processing_packets_consumer_count == 0:
                    await self._stop_on_demand_steaming_task()

    async def _start_on_demand_stream_processor(self) -> None:
        async with self._on_demand_streaming_processing_lock:
            self._on_demand_streaming_processing_stop.clear()

            async def _on_demand_stream_processor() -> None:
                self._logger.debug("On demand packet stream processor started")
                try:
                    while not self._on_demand_streaming_processing_stop.is_set():
                        try:
                            await self._process_packet_stream()
                        except (ClientApiConnectionError, asyncio.exceptions.IncompleteReadError):
                            self._logger.debug("On demand processing failed with connection error", exc_info=True)
                            if self._reconnect_in_progress.is_set():
                                self._logger.debug("On demand processing, waiting for reconnect")
                                await self._reconnect_completed.wait()
                                self._logger.debug("On demand processing, reconnect done")
                            else:
                                with contextlib.suppress(asyncio.CancelledError):
                                    await asyncio.sleep(5)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            self._logger.warning("On demand processing failed with unexpected error", exc_info=True)
                            await asyncio.sleep(10)

                except asyncio.CancelledError:
                    self._logger.debug("On demand processor cancelled", exc_info=True)
                except Exception:
                    self._logger.debug("On demand processor failed", exc_info=True)
                finally:
                    self._on_demand_streaming_task = None
                    self._logger.debug("On demand processor ended")

            self._on_demand_streaming_task = asyncio.create_task(
                _on_demand_stream_processor(), name="on_demand_stream_processor"
            )

    async def reconnect(self, *, force: bool = False) -> bool:
        """
        Reconnect connection.

        If reconnect is already in progress, waits until pending reconnect is completed.
        Returns true if new reconnect has been performed
        """
        async with self._reconnect_status_lock:
            reconnect_was_in_progress = self._reconnect_in_progress.is_set()

            if not force and self.is_connected:
                self._logger.debug("Aborting reconnect, already connected")
                return False

            if not reconnect_was_in_progress:
                self._reconnect_in_progress.set()
                self._reconnect_completed.clear()

        if reconnect_was_in_progress:
            self._logger.debug("Reconnect in progress, waiting")
            complete_task = asyncio.create_task(self._reconnect_completed.wait())
            failed_task = asyncio.create_task(self._reconnect_failed.wait())
            try:
                done, _ = await asyncio.wait([complete_task, failed_task], return_when=asyncio.FIRST_COMPLETED)
            finally:
                complete_task.cancel()
                failed_task.cancel()
            if done == {failed_task}:
                msg = "Already ongoing reconnect failed"
                raise ClientApiConnectionError(msg)
            return False

        self._logger.debug("Reconnect started")
        try:
            async with self._reconnect_lock:
                if self.is_connected or force:
                    self._logger.debug("Reconnect: disconnecting first")
                    with contextlib.suppress(Exception):
                        await self._disconnect()
                    self._logger.debug("Reconnect: disconnecting complete")
                await self._connect()
                self._start_new_link()

                async with self._reconnect_status_lock:
                    self._reconnect_completed.set()
                    self._reconnect_in_progress.clear()
                    self._reconnect_failed.clear()
                self._logger.debug("Reconnect completed")

        except BaseException:  # a cancelled reconnect must also release the callers waiting on it
            self._logger.debug("Failed to reconnect", exc_info=True)
            async with self._reconnect_status_lock:
                self._reconnect_completed.clear()
                self._reconnect_in_progress.clear()
                self._reconnect_failed.set()
            raise
        return True

    async def send_disconnect(self) -> None:
        m = mesh_pb2.ToRadio()
        m.disconnect = True
        await self.send_packet(m)

    @staticmethod
    def _protobuf_log(message: Message) -> _LazyProtobufLog:
        return _LazyProtobufLog(message)
