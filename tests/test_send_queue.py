# SPDX-FileCopyrightText: 2026 Joe Meyer
#
# SPDX-License-Identifier: MIT

import asyncio

import pytest

from custom_components.meshtastic.aiomeshtastic.connection.errors import (
    ClientApiConnectFailedError,
    ClientApiConnectionInterruptedError,
)
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2

from .test_interface_reboot import FakeRadio, settle

QUEUE_SIZE = 2


class RecordingRadio(FakeRadio):
    """Radio that keeps the ids of the packets it was sent and never reports its queue on its own."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[int] = []
        self._queue_status = mesh_pb2.QueueStatus(free=QUEUE_SIZE, maxlen=QUEUE_SIZE)

    async def _send_packet(self, packet: bytes) -> bool:
        self.sent.append(mesh_pb2.ToRadio.FromString(packet).packet.id)
        return True


def _packet(packet_id: int) -> mesh_pb2.ToRadio:
    return mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(id=packet_id))


async def _radio_with_a_used_up_queue() -> RecordingRadio:
    radio = RecordingRadio()
    await radio.connect()
    for packet_id in range(1, QUEUE_SIZE + 1):
        await radio.send_packet(_packet(packet_id))
    radio.sent.clear()
    return radio


async def _start_waiting_sends(radio: RecordingRadio, *packet_ids: int) -> list[asyncio.Task[bool]]:
    sends = [asyncio.create_task(radio.send_packet(_packet(packet_id))) for packet_id in packet_ids]
    await settle()
    assert radio.sent == []
    return sends


async def _report_free_slots(radio: RecordingRadio, free: int) -> None:
    await radio._update_queue_status(mesh_pb2.FromRadio(queueStatus=mesh_pb2.QueueStatus(free=free, maxlen=QUEUE_SIZE)))
    await settle()


async def _cancel(sends: list[asyncio.Task[bool]]) -> None:
    for send in sends:
        send.cancel()
    await asyncio.gather(*sends, return_exceptions=True)


async def test_sending_works_after_a_reconnect_when_the_queue_was_used_up() -> None:
    radio = await _radio_with_a_used_up_queue()

    await radio.reconnect(force=True)
    await asyncio.wait_for(radio.send_packet(_packet(10)), timeout=2)

    assert radio.sent == [10]


async def test_sending_works_after_connecting_again_when_the_queue_was_used_up() -> None:
    radio = await _radio_with_a_used_up_queue()

    await radio.disconnect()
    await radio.connect()
    await asyncio.wait_for(radio.send_packet(_packet(10)), timeout=2)

    assert radio.sent == [10]


async def test_a_waiting_send_fails_when_its_link_is_replaced() -> None:
    radio = await _radio_with_a_used_up_queue()
    sends = await _start_waiting_sends(radio, 10, 11)

    await radio.reconnect(force=True)
    results = await asyncio.wait_for(asyncio.gather(*sends, return_exceptions=True), timeout=2)

    assert [type(result) for result in results] == [ClientApiConnectionInterruptedError] * 2
    assert radio.sent == []


async def test_a_queue_report_releases_a_waiting_send_on_the_same_link() -> None:
    radio = await _radio_with_a_used_up_queue()
    sends = await _start_waiting_sends(radio, 10, 11)
    try:
        await _report_free_slots(radio, 1)

        assert radio.sent == [10]
    finally:
        await _cancel(sends)


async def test_a_reconnect_allows_no_more_sends_than_the_queue_holds() -> None:
    radio = await _radio_with_a_used_up_queue()
    await radio.reconnect(force=True)
    sends = [asyncio.create_task(radio.send_packet(_packet(packet_id))) for packet_id in (10, 11, 12)]
    try:
        await settle()

        assert radio.sent == [10, 11]

        await _report_free_slots(radio, 1)

        assert radio.sent == [10, 11, 12]
    finally:
        await _cancel(sends)


async def test_a_failed_reconnect_keeps_sends_waiting() -> None:
    radio = await _radio_with_a_used_up_queue()
    sends = await _start_waiting_sends(radio, 10)

    async def refuse() -> None:
        raise ConnectionRefusedError

    radio._connect = refuse  # type: ignore[method-assign]
    try:
        with pytest.raises(ConnectionRefusedError):
            await radio.reconnect(force=True)
        with pytest.raises(ClientApiConnectFailedError):
            await radio.connect()
        await settle()

        assert radio.sent == []
    finally:
        await _cancel(sends)
