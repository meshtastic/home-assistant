# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Gateway identity is enforced on the connection that actually activates. Simulated radio only."""

from __future__ import annotations

import asyncio
import base64
from typing import TYPE_CHECKING

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.errors import MeshGatewayIdentityError
from custom_components.meshtastic.aiomeshtastic.interface import ConnectionState
from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, channel_pb2, mesh_pb2, portnums_pb2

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


GATEWAY_NUM = 0x11111111
OTHER_NUM = 0x33333333
PEER_NUM = 0x22222222
GATEWAY_KEY_BYTES = bytes(range(32))
OTHER_KEY_BYTES = bytes(range(100, 132))
GATEWAY_KEY = base64.b64encode(GATEWAY_KEY_BYTES).decode()
OTHER_KEY = base64.b64encode(OTHER_KEY_BYTES).decode()


def gateway_exchange(num: int, key: bytes | None) -> list[mesh_pb2.FromRadio]:
    return [mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=num)), node_packet(num, "Gateway", key)]


async def start_gateway(  # noqa: PLR0913
    radio: FakeRadio,
    *,
    expected_key: str | None = GATEWAY_KEY,
    expected_num: int | None = GATEWAY_NUM,
    key: bytes | None = GATEWAY_KEY_BYTES,
    num: int = GATEWAY_NUM,
    conflicted: bool = False,
) -> MeshInterface:
    radio.config_stream_packets = [gateway_exchange(num, key)]
    interface = MeshInterface(
        connection=radio,
        no_nodes=True,
        enable_mqtt_proxy=False,
        expected_gateway_public_key=expected_key,
        expected_gateway_node_num=expected_num,
        gateway_identity_conflicted=conflicted,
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
        scripted_reconnect(radio, [(gateway_exchange(GATEWAY_NUM, None), True, None)])

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.CONNECTED
        connected = interface.connected_node()
        assert connected is not None
        assert connected["num"] == GATEWAY_NUM
    finally:
        await interface.stop()


async def test_reconnect_to_a_keyless_radio_with_a_different_number_is_refused(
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
                        *gateway_exchange(OTHER_NUM, None),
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
        assert ConnectionState.CONNECTED not in states
        assert not radio.is_connected
        assert radio.connects == 2
        assert interface._connected_node_info is not None
        assert interface._connected_node_info.my_node_num == GATEWAY_NUM
        assert OTHER_NUM not in interface._node_database
        assert PEER_NUM not in interface._node_database
        assert events == []
        assert texts == []
    finally:
        await interface.stop()


async def test_incomplete_reconnect_exchange_from_a_keyless_different_radio_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    attempts: list[tuple[list[mesh_pb2.FromRadio], bool, Callable[[], None] | None]] = [
        (gateway_exchange(OTHER_NUM, None), False, None),
        (gateway_exchange(OTHER_NUM, None), True, None),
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


async def test_keyless_first_activation_pins_its_number(monkeypatch: pytest.MonkeyPatch) -> None:
    # no saved identity at all: the first keyless gateway loads, a later
    # keyless swap to a different number does not
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio, expected_key=None, expected_num=None, key=None)
    try:
        assert not interface.identity_refused
        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, None), True, None)])

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert OTHER_NUM not in interface._node_database
    finally:
        await interface.stop()


async def test_keyless_reconnect_at_the_renumbered_number_still_activates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        # same key at a new number renumbers; the known number follows it, so
        # a later keyless reconnect is judged against the new number
        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, GATEWAY_KEY_BYTES), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()
        assert not interface.identity_refused

        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, None), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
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


async def test_startup_to_a_keyless_radio_with_a_different_number_is_refused() -> None:
    radio = FakeRadio()
    radio.config_stream_packets = [
        [
            *gateway_exchange(OTHER_NUM, None),
            node_packet(PEER_NUM, "Replacement peer"),
            timestamp_packet(PEER_NUM, 123456),
        ]
    ]
    interface = MeshInterface(
        connection=radio,
        no_nodes=True,
        enable_mqtt_proxy=False,
        expected_gateway_public_key=GATEWAY_KEY,
        expected_gateway_node_num=GATEWAY_NUM,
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
        assert OTHER_NUM not in interface._node_database
        assert PEER_NUM not in interface._node_database
        assert events == []
        assert texts == []
        assert "node_info" not in streamed
        assert "packet" not in streamed
    finally:
        subscriber.cancel()
        await interface.stop()


async def test_reboot_restart_to_a_keyless_different_radio_is_refused_without_retry() -> None:
    radio = FakeRadio()
    interface = await start_gateway(radio)
    events = collect_node_updates(interface)
    texts = collect_text(interface)
    streamed, subscriber = collect_stream(interface)
    await settle()
    try:
        radio.config_stream_packets = [
            [
                *gateway_exchange(OTHER_NUM, None),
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
        assert events == []
        assert texts == []
        assert "node_info" not in streamed
        assert "packet" not in streamed
    finally:
        subscriber.cancel()
        await interface.stop()


async def test_reconnect_exchange_with_no_gateway_record_is_judged_by_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a completed exchange that never carries the gateway's own record is
    # keyless evidence: my_info's number alone decides
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        scripted_reconnect(
            radio,
            [([mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=OTHER_NUM))], True, None)],
        )

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert not radio.is_connected
        assert OTHER_NUM not in interface._node_database
    finally:
        await interface.stop()


async def test_completed_reconnect_exchange_with_no_my_info_is_refused_without_committing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a completed exchange that never identifies the gateway at all is not
    # the confirmed gateway: it must not activate or commit over its snapshot
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    events = collect_node_updates(interface)
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)
    try:
        scripted_reconnect(
            radio,
            [([node_packet(PEER_NUM, "Replacement peer"), timestamp_packet(PEER_NUM, 123456)], True, None)],
        )

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert not interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.FAILED
        assert ConnectionState.CONNECTED not in states
        assert not radio.is_connected
        assert radio.connects == 2
        assert interface._connected_node_info is not None
        assert interface._connected_node_info.my_node_num == GATEWAY_NUM
        assert PEER_NUM not in interface._node_database
        assert events == []
    finally:
        await interface.stop()


async def test_startup_exchange_with_no_my_info_is_refused_with_only_a_saved_key() -> None:
    # a saved key with no known number is still an expected identity: a
    # completed exchange with no my_info does not satisfy it
    radio = FakeRadio()
    radio.config_stream_packets = [[node_packet(PEER_NUM, "Replacement peer")]]
    interface = MeshInterface(
        connection=radio, no_nodes=True, enable_mqtt_proxy=False, expected_gateway_public_key=GATEWAY_KEY
    )
    await interface.start()
    try:
        assert not await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert not radio.is_connected
        assert interface.connected_node() is None
    finally:
        await interface.stop()


async def _assert_startup_refused(interface: MeshInterface, radio: FakeRadio) -> None:
    await interface.start()
    try:
        assert not await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert not radio.is_connected
        assert interface.connected_node() is None
    finally:
        await interface.stop()


async def test_startup_keyless_gateway_is_refused_while_gateway_evidence_conflicts() -> None:
    # gateway entities at two numbers prove neither, with or without a saved
    # key: a keyless gateway at either number cannot prove itself and is
    # refused terminally instead of activating as the entry's gateway
    for expected_key in (None, GATEWAY_KEY):
        radio = FakeRadio()
        radio.config_stream_packets = [
            [
                *gateway_exchange(OTHER_NUM, None),
                node_packet(PEER_NUM, "Replacement peer"),
                timestamp_packet(PEER_NUM, 123456),
            ]
        ]
        interface = MeshInterface(
            connection=radio,
            no_nodes=True,
            enable_mqtt_proxy=False,
            expected_gateway_public_key=expected_key,
            gateway_identity_conflicted=True,
        )
        events = collect_node_updates(interface)
        texts = collect_text(interface)

        await _assert_startup_refused(interface, radio)

        assert OTHER_NUM not in interface._node_database
        assert PEER_NUM not in interface._node_database
        assert events == []
        assert texts == []


async def test_startup_exchange_with_no_my_info_is_refused_while_gateway_evidence_conflicts() -> None:
    # conflicted evidence with no saved key or known number is still an
    # expected identity: a completed exchange with no my_info satisfies none
    radio = FakeRadio()
    radio.config_stream_packets = [[node_packet(PEER_NUM, "Replacement peer")]]
    interface = MeshInterface(
        connection=radio, no_nodes=True, enable_mqtt_proxy=False, gateway_identity_conflicted=True
    )

    await _assert_startup_refused(interface, radio)


async def test_saved_key_match_activates_while_gateway_evidence_conflicts_and_pins_the_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the saved key is the recovery: a keyed gateway matching it activates at
    # a conflicted number and pins that number, so a later keyless reconnect
    # there still activates while a keyless reconnect at the other conflicted
    # number is refused
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio, expected_num=None, num=OTHER_NUM, conflicted=True)
    try:
        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()

        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, None), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()

        scripted_reconnect(radio, [(gateway_exchange(GATEWAY_NUM, None), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert not interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.FAILED
        assert not radio.is_connected
    finally:
        await interface.stop()


async def test_unproven_keyed_gateway_while_conflicted_does_not_pin_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # conflicted evidence with no saved key proves neither number: a keyed
    # gateway loads, but its arrival must not pin key or number, so a keyless
    # reconnect at either conflicted number is still refused and the keyed
    # gateway at the other number still activates
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    for keyless_num in (OTHER_NUM, GATEWAY_NUM):
        radio = FakeRadio()
        interface = await start_gateway(
            radio, expected_key=None, expected_num=None, key=OTHER_KEY_BYTES, num=OTHER_NUM, conflicted=True
        )
        try:
            scripted_reconnect(radio, [(gateway_exchange(keyless_num, None), True, None)])
            await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
            await settle()

            assert interface.identity_refused
            assert interface.connection_state == ConnectionState.FAILED
        finally:
            await interface.stop()

    radio = FakeRadio()
    interface = await start_gateway(
        radio, expected_key=None, expected_num=None, key=OTHER_KEY_BYTES, num=OTHER_NUM, conflicted=True
    )
    try:
        scripted_reconnect(radio, [(gateway_exchange(GATEWAY_NUM, GATEWAY_KEY_BYTES), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
        connected = interface.connected_node()
        assert connected is not None
        assert connected["num"] == GATEWAY_NUM
    finally:
        await interface.stop()


async def test_unproven_keyed_gateway_at_a_different_number_does_not_pin_its_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a known number with no saved key does not prove a keyed gateway at a
    # different number (it may be a renumber, or a replacement): it loads
    # without pinning, so the keyless gateway at the known number still
    # activates afterwards instead of being locked out by the arrival
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio, expected_key=None, key=OTHER_KEY_BYTES, num=OTHER_NUM)
    try:
        assert not interface.identity_refused

        scripted_reconnect(radio, [(gateway_exchange(GATEWAY_NUM, None), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
    finally:
        await interface.stop()


async def test_key_learned_at_the_known_number_is_reported_for_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a serial-style entry with a known number but no saved key: the gateway
    # first reports no key, then reconnects keyed at the known number. That
    # key is proven by the number, so it is reported for persistence instead
    # of living only in this interface, where a reload would forget it and
    # attach a replacement the interface itself would have refused
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    learned: list[str] = []
    radio = FakeRadio()
    radio.config_stream_packets = [gateway_exchange(GATEWAY_NUM, None)]
    interface = MeshInterface(
        connection=radio,
        no_nodes=True,
        enable_mqtt_proxy=False,
        expected_gateway_node_num=GATEWAY_NUM,
        on_gateway_key_learned=learned.append,
    )
    await interface.start()
    try:
        assert await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()
        assert learned == []

        scripted_reconnect(radio, [(gateway_exchange(GATEWAY_NUM, GATEWAY_KEY_BYTES), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert learned == [GATEWAY_KEY]

        # the learned key now judges reconnects in this interface...
        scripted_reconnect(radio, [(gateway_exchange(GATEWAY_NUM, OTHER_KEY_BYTES), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()
        assert interface.identity_refused
    finally:
        await interface.stop()

    # ...and, persisted, it judges a fresh interface after a reload too
    radio = FakeRadio()
    radio.config_stream_packets = [gateway_exchange(GATEWAY_NUM, OTHER_KEY_BYTES)]
    reloaded = MeshInterface(
        connection=radio,
        no_nodes=True,
        enable_mqtt_proxy=False,
        expected_gateway_public_key=learned[0],
        expected_gateway_node_num=GATEWAY_NUM,
    )
    await _assert_startup_refused(reloaded, radio)


async def test_reconnect_identity_is_not_rejudged_for_every_staged_packet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the staged exchange is judged when a packet can change the gateway's
    # identity, not rescanned and rejudged for every packet it streams in
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        judged = 0
        original = interface._gateway_identity_matches

        def counting(*args: object, **kwargs: object) -> bool:
            nonlocal judged
            judged += 1
            return original(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(interface, "_gateway_identity_matches", counting)
        exchange = [
            *gateway_exchange(GATEWAY_NUM, GATEWAY_KEY_BYTES),
            *[node_packet(PEER_NUM + offset, f"Peer {offset}") for offset in range(50)],
        ]
        scripted_reconnect(radio, [(exchange, True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
        assert judged <= 2
    finally:
        await interface.stop()


async def test_reconnect_gateway_record_before_my_info_still_identifies_the_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the gateway's record can arrive before my_info names it; the staged
    # identity must still be judged from that record, in both directions
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        scripted_reconnect(
            radio,
            [
                (
                    [
                        node_packet(OTHER_NUM, "Replacement", OTHER_KEY_BYTES),
                        mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=OTHER_NUM)),
                    ],
                    True,
                    None,
                )
            ],
        )
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert OTHER_NUM not in interface._node_database
    finally:
        await interface.stop()

    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        scripted_reconnect(
            radio,
            [
                (
                    [
                        node_packet(GATEWAY_NUM, "Gateway", GATEWAY_KEY_BYTES),
                        mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM)),
                    ],
                    True,
                    None,
                )
            ],
        )
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
    finally:
        await interface.stop()


async def test_confirmation_mid_exchange_is_rejudged_when_the_exchange_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # setup proves a renumber while a reconnect exchange is in flight: the
    # exchange identified the gateway keyless at its renumbered number and
    # was judged mismatched against the old known number, then setup
    # confirms the renumbered identity and the exchange fails with no
    # further packet to rejudge on. The stale verdict must not terminally
    # refuse the gateway setup just proved; the retry activates it
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio, expected_key=None, key=OTHER_KEY_BYTES, num=OTHER_NUM)
    try:

        def confirm_then_fail() -> None:
            interface.confirm_gateway_identity(OTHER_NUM, OTHER_KEY)
            raise ConnectionError

        attempts: list[tuple[list[mesh_pb2.FromRadio], bool, Callable[[], None] | None]] = [
            (gateway_exchange(OTHER_NUM, None), False, confirm_then_fail),
            (gateway_exchange(OTHER_NUM, None), True, None),
        ]
        scripted_reconnect(radio, attempts)

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
        assert interface.connection_state == ConnectionState.CONNECTED
        connected = interface.connected_node()
        assert connected is not None
        assert connected["num"] == OTHER_NUM
        assert attempts == []
    finally:
        await interface.stop()


async def test_confirmation_mid_exchange_making_it_mismatched_is_rejudged_when_it_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the mirror direction: setup confirms the original gateway's identity
    # while an exchange from a keyed gateway at a different number (loaded
    # unproven, nothing pinned) is in flight, and the exchange then fails.
    # Rejudging against the confirmed identity refuses it at once instead
    # of retrying against the replacement
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio, expected_key=None, key=OTHER_KEY_BYTES, num=OTHER_NUM)
    try:

        def confirm_then_fail() -> None:
            interface.confirm_gateway_identity(GATEWAY_NUM, GATEWAY_KEY)
            raise ConnectionError

        attempts: list[tuple[list[mesh_pb2.FromRadio], bool, Callable[[], None] | None]] = [
            (gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES), False, confirm_then_fail),
            (gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES), True, None),
        ]
        scripted_reconnect(radio, attempts)

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert interface.identity_refused
        assert interface.connection_state == ConnectionState.FAILED
        assert len(attempts) == 1
    finally:
        await interface.stop()


async def test_packets_staged_while_mismatched_are_committed_when_confirmation_reverses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a reconnect identifies a keyless gateway at its renumbered number and
    # is judged mismatched, so channel and peer records after it are not
    # delivered; setup then confirms that number mid-exchange and the
    # completion rejudges it matching. The records staged while mismatched
    # must be committed, not discarded, or channel settings stay stale and
    # the new peer is missing from a snapshot reported ready
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    try:
        channel = mesh_pb2.FromRadio(channel=channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY))
        channel.channel.settings.name = "Renumbered"
        attempts: list[tuple[list[mesh_pb2.FromRadio], bool, Callable[[], None] | None]] = [
            (
                [*gateway_exchange(OTHER_NUM, None), node_packet(PEER_NUM, "New peer"), channel],
                True,
                lambda: interface.confirm_gateway_identity(OTHER_NUM, GATEWAY_KEY),
            )
        ]
        scripted_reconnect(radio, attempts)

        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert interface._connected_node_ready.is_set()
        assert PEER_NUM in interface._node_database
        channels = interface.connected_node_channels()
        assert channels is not None
        assert [c.settings.name for c in channels] == ["Renumbered"]
    finally:
        await interface.stop()


async def test_same_key_renumber_pin_is_reported_for_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    # a same-key renumber on reconnect moves the client's known number;
    # that pin is reported so the entry can persist it, or a reload would
    # judge the gateway keyless at its new number against the old one
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    pinned: list[tuple[int, str | None]] = []
    radio = FakeRadio()
    radio.config_stream_packets = [gateway_exchange(GATEWAY_NUM, GATEWAY_KEY_BYTES)]
    interface = MeshInterface(
        connection=radio,
        no_nodes=True,
        enable_mqtt_proxy=False,
        expected_gateway_public_key=GATEWAY_KEY,
        expected_gateway_node_num=GATEWAY_NUM,
        on_gateway_identity_pinned=lambda num, key: pinned.append((num, key)),
    )
    await interface.start()
    try:
        assert await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()
        assert pinned == []

        scripted_reconnect(radio, [(gateway_exchange(OTHER_NUM, GATEWAY_KEY_BYTES), True, None)])
        await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
        await settle()

        assert not interface.identity_refused
        assert pinned == [(OTHER_NUM, GATEWAY_KEY)]
        assert interface.expected_gateway_identity == (OTHER_NUM, GATEWAY_KEY)
    finally:
        await interface.stop()


async def test_a_send_during_reconnect_is_held_until_the_identity_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the replacement radio's final configuration packet is delayed: a text
    # sent in that interval must not go out through the unconfirmed radio,
    # and must fail once it is refused instead of returning success
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    written: list[mesh_pb2.ToRadio] = []
    original_send_packet = radio._send_packet

    async def recording_send_packet(packet: bytes) -> bool:
        written.append(mesh_pb2.ToRadio.FromString(packet))
        return await original_send_packet(packet)

    radio._send_packet = recording_send_packet  # type: ignore[method-assign]
    exchange_started = asyncio.Event()
    release_exchange = asyncio.Event()

    async def delayed_request_config(
        minimal: bool = False,  # noqa: FBT001, FBT002, ARG001
        on_packet: object = None,
    ) -> bool:
        exchange_started.set()
        await release_exchange.wait()
        for packet in gateway_exchange(OTHER_NUM, OTHER_KEY_BYTES):
            await on_packet(packet)  # type: ignore[operator]
        return True

    radio.request_config = delayed_request_config  # type: ignore[method-assign]
    try:
        reconnect = asyncio.create_task(interface._reconnect_while_running(force=True))
        await asyncio.wait_for(exchange_started.wait(), timeout=5)

        send = asyncio.create_task(interface.send_text_message("secret"))
        admin = asyncio.create_task(interface.send_admin_message(GATEWAY_NUM, admin_pb2.AdminMessage(set_time_only=1)))
        # a proxy or web client's write takes the same hold, not the raw connection
        forwarded_packet = mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(to=PEER_NUM, decoded={"payload": b"secret"}))
        forwarded = asyncio.create_task(
            interface.forward_client_write(forwarded_packet.SerializeToString(), forwarded_packet)
        )
        await settle()
        assert not send.done()
        assert not admin.done()
        assert not forwarded.done()
        assert [w for w in written if w.HasField("packet")] == []

        release_exchange.set()
        await asyncio.wait_for(reconnect, timeout=5)
        assert interface.identity_refused
        with pytest.raises(MeshGatewayIdentityError):
            await asyncio.wait_for(send, timeout=5)
        with pytest.raises(MeshGatewayIdentityError):
            await asyncio.wait_for(admin, timeout=5)
        with pytest.raises(MeshGatewayIdentityError):
            await asyncio.wait_for(forwarded, timeout=5)
        assert [w for w in written if w.HasField("packet")] == []
    finally:
        release_exchange.set()
        await interface.stop()


async def test_a_forwarded_write_goes_through_once_the_gateway_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the other side of the hold: a proxy or web client's write waits out
    # the reconnect's identity check, then reaches the confirmed radio
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = await start_gateway(radio)
    written: list[mesh_pb2.ToRadio] = []
    original_send_packet = radio._send_packet

    async def recording_send_packet(packet: bytes) -> bool:
        written.append(mesh_pb2.ToRadio.FromString(packet))
        return await original_send_packet(packet)

    radio._send_packet = recording_send_packet  # type: ignore[method-assign]
    exchange_started = asyncio.Event()
    release_exchange = asyncio.Event()

    async def delayed_request_config(
        minimal: bool = False,  # noqa: FBT001, FBT002, ARG001
        on_packet: object = None,
    ) -> bool:
        exchange_started.set()
        await release_exchange.wait()
        for packet in gateway_exchange(GATEWAY_NUM, GATEWAY_KEY_BYTES):
            await on_packet(packet)  # type: ignore[operator]
        return True

    radio.request_config = delayed_request_config  # type: ignore[method-assign]
    try:
        reconnect = asyncio.create_task(interface._reconnect_while_running(force=True))
        await asyncio.wait_for(exchange_started.wait(), timeout=5)

        forwarded_packet = mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(to=PEER_NUM, decoded={"payload": b"hello"}))
        forwarded = asyncio.create_task(
            interface.forward_client_write(forwarded_packet.SerializeToString(), forwarded_packet)
        )
        await settle()
        assert not forwarded.done()
        assert [w for w in written if w.HasField("packet")] == []

        release_exchange.set()
        await asyncio.wait_for(reconnect, timeout=5)
        assert not interface.identity_refused
        assert await asyncio.wait_for(forwarded, timeout=5)
        assert [w.packet.decoded.payload for w in written if w.HasField("packet")] == [b"hello"]
    finally:
        release_exchange.set()
        await interface.stop()
