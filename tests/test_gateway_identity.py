# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Gateway identity is enforced on the connection that actually activates. Simulated radio only."""

from __future__ import annotations

import asyncio
import base64
from typing import TYPE_CHECKING

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.interface import ConnectionState
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2

from .test_interface_reboot import (
    FakeRadio,
    collect_node_updates,
    node_packet,
    scripted_reconnect,
    settle,
    timestamp_packet,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytest

GATEWAY_NUM = 0x11111111
OTHER_NUM = 0x33333333
PEER_NUM = 0x22222222
GATEWAY_KEY_BYTES = bytes(range(32))
OTHER_KEY_BYTES = bytes(range(100, 132))
GATEWAY_KEY = base64.b64encode(GATEWAY_KEY_BYTES).decode()
OTHER_KEY = base64.b64encode(OTHER_KEY_BYTES).decode()


def gateway_exchange(num: int, key: bytes | None) -> list[mesh_pb2.FromRadio]:
    return [mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=num)), node_packet(num, "Gateway", key)]


async def start_gateway(
    radio: FakeRadio, *, expected_key: str | None = GATEWAY_KEY, key: bytes | None = GATEWAY_KEY_BYTES
) -> MeshInterface:
    radio.config_stream_packets = [gateway_exchange(GATEWAY_NUM, key)]
    interface = MeshInterface(
        connection=radio, no_nodes=True, enable_mqtt_proxy=False, expected_gateway_public_key=expected_key
    )
    await interface.start()
    assert await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    await settle()
    return interface


def collect_stream(interface: MeshInterface) -> tuple[list[str | None], asyncio.Task[None]]:
    variants: list[str | None] = []

    async def subscribe() -> None:
        async for packet in interface.from_radio_stream():
            variants.extend([packet.WhichOneof("payload_variant")])

    return variants, asyncio.create_task(subscribe())


def collect_text(interface: MeshInterface) -> list[object]:
    packets: list[object] = []

    async def listener(node: object, packet: object) -> None:  # noqa: ARG001
        packets.append(packet)

    interface.add_packet_app_listener(portnums_pb2.PortNum.TEXT_MESSAGE_APP, listener, as_packet=True)
    return packets


async def test_reconnect_to_a_different_keyed_radio_is_refused_without_publishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    events = collect_node_updates(interface)
    texts = collect_text(interface)
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)
    try:
        scripted_reconnect(
            radio,
            [
                (
                    [
                        *gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES),
                        node_packet(PEER_NUM, "Replacement peer"),
                        timestamp_packet(PEER_NUM, 123456),
                    ],
                    True,
                    None,
                )
            ],
        )

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert not interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.FAILED
        assert states[-1] == ConnectionState.FAILED
        assert ConnectionState.CONNECTED not in states
        assert not radio.is_connected
        assert radio.connects == 2
        # the replacement exchange was never committed over the confirmed snapshot
        assert interface._connected_node_info is not None
        assert interface._connected_node_info.my_node_num == GATEWAY_NUM
        assert OTHER_NUM not in interface._node_database
        assert PEER_NUM not in interface._node_database
        assert events == []
        assert texts == []
    finally:
        await interface.stop()


async def test_reconnect_swap_is_refused_even_without_a_saved_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio, expected_key=None)
    try:
        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES), True, None)])

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert OTHER_NUM not in interface._node_database
    finally:
        await interface.stop()


async def test_incomplete_reconnect_exchange_from_a_different_radio_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    attempts: list[tuple[list[mesh_pb2.FromRadio], bool, Callable[[], None] | None]] = [
        (gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES), False, None),
        (gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES), True, None),
    ]
    try:
        scripted_reconnect(radio, attempts)

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert len(attempts) == 1
        assert not radio.is_connected
    finally:
        await interface.stop()


async def test_reconnect_same_key_renumbered_gateway_still_activates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, GATEWAY_KEY_BYTES), True, None)])

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.CONNECTED
        connected = interface.connected_node()
        assert connected is not None
        assert connected["num"] == OTHER_NUM
    finally:
        await interface.stop()


async def test_reconnect_keyless_gateway_still_activates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, None), True, None)])

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.CONNECTED
        connected = interface.connected_node()
        assert connected is not None
        assert connected["num"] == OTHER_NUM
    finally:
        await interface.stop()


async def test_startup_to_a_different_keyed_radio_is_refused() -> None:
    radio = FakeRadio()
    radio.config_stream_packets = [
        [
            *gateway_exchange(GATEWAY_NUM, GATEWAY_KEY_BYTES),
            node_packet(PEER_NUM, "Replacement peer"),
            timestamp_packet(PEER_NUM, 123456),
        ]
    ]
    interface = MeshInterface(
        connection=radio, no_nodes=True, enable_mqtt_proxy=False, expected_gateway_public_key=OTHER_KEY
    )
    events = collect_node_updates(interface)
    texts = collect_text(interface)
    streamed, subscriber = collect_stream(interface)
    await settle()
    await interface.start()
    try:
        assert not await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert not radio.is_connected
        assert interface.connected_node() is None
        assert GATEWAY_NUM not in interface._node_database
        assert PEER_NUM not in interface._node_database
        # once the gateway record identifies the replacement, nothing from it
        # is published: no node updates, no text, no node records on the stream
        assert events == []
        assert texts == []
        assert "node_info" not in streamed
        assert "packet" not in streamed
    finally:
        subscriber.cancel()
        await interface.stop()


async def test_incomplete_startup_exchange_from_a_different_radio_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module, "_CONFIG_EXCHANGE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(interface_module, "_STARTUP_CONFIG_RETRY_S", 0.01)
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    exchange = [
        *gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES),
        node_packet(PEER_NUM, "Replacement peer"),
        timestamp_packet(PEER_NUM, 123456),
    ]
    # a retry would stream the same replacement records again and complete
    radio.config_stream_packets = [exchange, exchange]
    interface = MeshInterface(
        connection=radio, no_nodes=True, enable_mqtt_proxy=False, expected_gateway_public_key=GATEWAY_KEY
    )
    events = collect_node_updates(interface)
    texts = collect_text(interface)
    streamed, subscriber = collect_stream(interface)
    await settle()
    await interface.start()
    try:
        assert not await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        # long enough for the timed-out exchange to have been retried
        await asyncio.sleep(0.2)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert not radio.is_connected
        assert radio.config_requests == 1
        assert radio.connects == 1
        assert OTHER_NUM not in interface._node_database
        assert PEER_NUM not in interface._node_database
        assert events == []
        assert texts == []
        assert "node_info" not in streamed
        assert "packet" not in streamed
    finally:
        subscriber.cancel()
        await interface.stop()


async def test_startup_keyless_gateway_still_activates_with_a_saved_key() -> None:
    radio = FakeRadio()
    interface = await start_gateway(radio, key=None)
    try:
        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
    finally:
        await interface.stop()


async def test_reboot_restart_to_a_different_keyed_radio_is_refused_without_retry() -> None:
    radio = FakeRadio()
    interface = await start_gateway(radio)
    events = collect_node_updates(interface)
    texts = collect_text(interface)
    streamed, subscriber = collect_stream(interface)
    await settle()
    try:
        radio.config_stream_packets = [
            [
                *gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES),
                node_packet(PEER_NUM, "Replacement peer"),
                timestamp_packet(PEER_NUM, 123456),
            ]
        ]
        radio.receive(mesh_pb2.FromRadio(rebooted=True))

        for _ in range(500):
            if interface.identity_refused:
                break
            await asyncio.sleep(0.01)
        await settle()

        assert interface.identity_refused
        assert not interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.FAILED
        assert not radio.is_connected
        assert radio.connects == 2
        assert OTHER_NUM not in interface._node_database
        assert PEER_NUM not in interface._node_database
        # the replacement exchange is not published on the reboot path either
        assert events == []
        assert texts == []
        assert "node_info" not in streamed
        assert "packet" not in streamed
    finally:
        subscriber.cancel()
        await interface.stop()


async def test_reconnect_same_number_different_key_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        scripted_reconnect(radio, [(gateway_exchange(GATEWAY_NUM, OTHER_KEY_BYTES), True, None)])

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface._node_database[GATEWAY_NUM]["user"]["publicKey"] == GATEWAY_KEY
    finally:
        await interface.stop()
