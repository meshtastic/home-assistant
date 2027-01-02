# SPDX-FileCopyrightText: 2026 Marc Warne <marc@kernel-panic.im>
#
# SPDX-License-Identifier: MIT

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.connection import ClientApiConnection
from custom_components.meshtastic.aiomeshtastic.interface import ConnectionState
from custom_components.meshtastic.aiomeshtastic.packet import node_info_defaults
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2, portnums_pb2, telemetry_pb2


class FakeRadio(ClientApiConnection):
    """In-memory radio that answers a config request with an empty bootstrap."""

    def __init__(self) -> None:
        super().__init__()
        self.connects = 0
        self.config_requests = 0
        self.ignore_config_requests = 0
        self.incomplete_config_requests = 0
        self.fail_next_disconnect = False
        self.stall_next_disconnect = False
        self.disconnect_started = asyncio.Event()
        self.reconnected = asyncio.Event()
        # holds an incomplete config exchange open, so a test can look at the
        # interface while the exchange is still unfinished
        self.config_gate: asyncio.Event | None = None
        # packets streamed before the completion response of each config request, in order
        self.config_stream_packets: list[list[mesh_pb2.FromRadio]] = []
        self._connected = False
        self._from_radio: asyncio.Queue[mesh_pb2.FromRadio] = asyncio.Queue()

    async def _connect(self) -> None:
        self._connected = True
        self.connects += 1
        if self.connects > 1:
            self.reconnected.set()

    async def _disconnect(self) -> None:
        if self.fail_next_disconnect:
            self.fail_next_disconnect = False
            raise OSError
        if self.stall_next_disconnect:
            self.stall_next_disconnect = False
            self.disconnect_started.set()
            await asyncio.Event().wait()
        self._connected = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    async def _packet_stream(self) -> AsyncIterator[mesh_pb2.FromRadio]:
        while True:
            yield await self._from_radio.get()

    async def _send_packet(self, packet: bytes) -> bool:
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if to_radio.HasField("want_config_id"):
            self.config_requests += 1
            if self.ignore_config_requests:
                self.ignore_config_requests -= 1
                return True
            if self.config_stream_packets:
                for stream_packet in self.config_stream_packets.pop(0):
                    self._from_radio.put_nowait(stream_packet)
            if self.incomplete_config_requests:
                # the exchange stops before its completion response
                self.incomplete_config_requests -= 1
            else:
                self._from_radio.put_nowait(mesh_pb2.FromRadio(config_complete_id=to_radio.want_config_id))
        return True

    async def request_config(
        self,
        minimal: bool = False,  # noqa: FBT001, FBT002
        on_packet: Callable[[mesh_pb2.FromRadio], Awaitable[None]] | None = None,
    ) -> bool:
        if self.incomplete_config_requests and self.config_gate is None:
            # the stream ended cleanly before a matching config_complete_id arrived;
            # the startup path sends want_config itself, so it is counted there
            self.config_requests += 1
            self.incomplete_config_requests -= 1
            return False
        if self.incomplete_config_requests:
            # stream the partial exchange through the real listener dispatch, then
            # hold it open until the test releases it; it never completes.
            # _send_packet consumes the incomplete count when the delegated
            # exchange sends its request, so no completion response is emitted
            # behind the gate.
            exchange = asyncio.create_task(super().request_config(minimal=minimal, on_packet=on_packet))
            try:
                await self.config_gate.wait()
            finally:
                exchange.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await exchange
            return False
        return await super().request_config(minimal=minimal, on_packet=on_packet)

    def receive(self, packet: mesh_pb2.FromRadio) -> None:
        self._from_radio.put_nowait(packet)


def node_packet(num: int, long_name: str, public_key: bytes | None = None) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    packet.node_info.num = num
    packet.node_info.user.id = f"!{num:08x}"
    packet.node_info.user.long_name = long_name
    if public_key is not None:
        packet.node_info.user.public_key = public_key
    return packet


def timestamp_packet(from_id: int, rx_time: int) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    mesh_packet = packet.packet
    mesh_packet.__setattr__("from", from_id)
    mesh_packet.rx_time = rx_time
    mesh_packet.rx_snr = 1.5
    mesh_packet.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    mesh_packet.decoded.payload = b"hi"
    return packet


def range_test_packet(from_id: int, rx_time: int) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    mesh_packet = packet.packet
    mesh_packet.__setattr__("from", from_id)
    mesh_packet.rx_time = rx_time
    mesh_packet.hop_start = 5
    mesh_packet.hop_limit = 2
    mesh_packet.via_mqtt = True
    mesh_packet.decoded.portnum = portnums_pb2.PortNum.RANGE_TEST_APP
    mesh_packet.decoded.payload = b"range test"
    return packet


def telemetry_packet(from_id: int, rx_time: int, battery_level: int = 87) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    mesh_packet = packet.packet
    mesh_packet.__setattr__("from", from_id)
    mesh_packet.rx_time = rx_time
    mesh_packet.decoded.portnum = portnums_pb2.PortNum.TELEMETRY_APP
    mesh_packet.decoded.payload = telemetry_pb2.Telemetry(
        device_metrics=telemetry_pb2.DeviceMetrics(battery_level=battery_level)
    ).SerializeToString()
    return packet


def announcement_packet(
    from_id: int, long_name: str, rx_time: int = 123456, public_key: bytes | None = None
) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    mesh_packet = packet.packet
    mesh_packet.__setattr__("from", from_id)
    mesh_packet.rx_time = rx_time
    mesh_packet.decoded.portnum = portnums_pb2.PortNum.NODEINFO_APP
    user = mesh_pb2.User(id=f"!{from_id:08x}", long_name=long_name)
    if public_key is not None:
        user.public_key = public_key
    mesh_packet.decoded.payload = user.SerializeToString()
    return packet


def position_packet(
    from_id: int, rx_time: int, latitude_i: int = 481_370_000, longitude_i: int = 115_750_000
) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    mesh_packet = packet.packet
    mesh_packet.__setattr__("from", from_id)
    mesh_packet.rx_time = rx_time
    mesh_packet.decoded.portnum = portnums_pb2.PortNum.POSITION_APP
    mesh_packet.decoded.payload = mesh_pb2.Position(latitude_i=latitude_i, longitude_i=longitude_i).SerializeToString()
    return packet


def collect_node_updates(interface: MeshInterface) -> list[tuple[int, dict]]:
    events: list[tuple[int, dict]] = []

    async def listener(node: object, info: dict) -> None:
        events.append((node.id, info))  # type: ignore[attr-defined]

    interface.add_packet_app_listener(portnums_pb2.PortNum.NODEINFO_APP, listener, as_dict=True)
    return events


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


def scripted_reconnect(
    radio: FakeRadio,
    attempts: list[tuple[list[mesh_pb2.FromRadio], bool, Callable[[], None] | None]],
) -> None:
    """Answer each reconnect config request by feeding packets to its callback, as the stream would."""

    async def request_config(
        minimal: bool = False,  # noqa: FBT001, FBT002, ARG001
        on_packet: Callable[[mesh_pb2.FromRadio], Awaitable[None]] | None = None,
    ) -> bool:
        packets, completed, check = attempts.pop(0)
        for packet in packets:
            if on_packet is not None:
                await on_packet(packet)
        if check is not None:
            check()
        return completed

    radio.request_config = request_config  # type: ignore[method-assign]


async def test_reconnects_after_radio_reboot() -> None:
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)

        radio.receive(mesh_pb2.FromRadio(rebooted=True))

        await asyncio.wait_for(radio.reconnected.wait(), timeout=5)
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        assert interface.is_running
        assert radio.connects == 2
    finally:
        await interface.stop()


async def test_a_packet_stream_subscriber_keeps_receiving_after_a_reboot() -> None:
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    received = asyncio.Event()

    async def subscribe() -> None:
        async for packet in interface.packet_stream():
            if packet.id == 7:
                received.set()

    subscriber = asyncio.create_task(subscribe())
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio.receive(mesh_pb2.FromRadio(rebooted=True))
        await asyncio.wait_for(radio.reconnected.wait(), timeout=5)
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)

        radio.receive(mesh_pb2.FromRadio(packet=mesh_pb2.MeshPacket(id=7)))

        await asyncio.wait_for(received.wait(), timeout=5)
        assert not subscriber.done()
    finally:
        subscriber.cancel()
        await interface.stop()


async def test_a_failed_restart_is_retried_and_the_connection_state_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module, "_REBOOT_RESTART_RETRY_S", 0.01)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)
    await interface.start()
    refusals = 2
    connect = radio._connect

    async def flaky() -> None:
        nonlocal refusals
        if refusals:
            refusals -= 1
            raise OSError
        await connect()

    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio._connect = flaky  # type: ignore[method-assign]
        radio.receive(mesh_pb2.FromRadio(rebooted=True))

        await asyncio.wait_for(radio.reconnected.wait(), timeout=5)
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        for _ in range(100):
            if states and states[-1] == ConnectionState.CONNECTED:
                break
            await asyncio.sleep(0.01)

        assert refusals == 0
        assert interface.is_running
        assert states[0] == ConnectionState.RECONNECTING
        assert ConnectionState.FAILED in states
        assert states[-1] == ConnectionState.CONNECTED
    finally:
        await interface.stop()


async def test_stop_ends_a_restart_that_keeps_failing_and_its_subscriber(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module, "_REBOOT_RESTART_RETRY_S", 0.01)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    attempts = 0
    retried = asyncio.Event()

    async def subscribe() -> None:
        async for _ in interface.packet_stream():
            pass

    async def refuse() -> None:
        nonlocal attempts
        attempts += 1
        if attempts >= 2:
            retried.set()
        raise OSError

    subscriber = asyncio.create_task(subscribe())
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio._connect = refuse  # type: ignore[method-assign]
        radio.receive(mesh_pb2.FromRadio(rebooted=True))
        await asyncio.wait_for(retried.wait(), timeout=5)
        assert not interface.is_running

        await interface.stop()
        settled = attempts
        await asyncio.sleep(0.1)

        assert attempts == settled
        await asyncio.wait_for(subscriber, timeout=5)
    finally:
        subscriber.cancel()


async def test_a_restart_whose_config_never_completes_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(interface_module, "_REBOOT_RESTART_RETRY_S", 0.01)
    monkeypatch.setattr(interface_module, "_REBOOT_CONFIG_TIMEOUT_S", 0.05)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio.ignore_config_requests = 1
        radio.receive(mesh_pb2.FromRadio(rebooted=True))

        for _ in range(300):
            if radio.connects >= 3 and states and states[-1] == ConnectionState.CONNECTED:
                break
            await asyncio.sleep(0.01)

        assert radio.connects == 3
        assert interface.is_running
        assert await interface.connected_node_ready()
        assert states.count(ConnectionState.CONNECTED) == 1
        assert states[-1] == ConnectionState.CONNECTED
    finally:
        await interface.stop()


async def test_stop_releases_the_transport_when_it_cancels_a_restart_mid_teardown() -> None:
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio.stall_next_disconnect = True
        radio.receive(mesh_pb2.FromRadio(rebooted=True))
        await asyncio.wait_for(radio.disconnect_started.wait(), timeout=5)
        assert not interface.is_running

        await interface.stop()

        assert not radio.is_connected
        assert not interface.is_running
    finally:
        await interface.stop()


async def test_a_restart_survives_the_old_transport_failing_to_disconnect() -> None:
    # a serial port that vanished with the reboot can refuse the disconnect; the restart must go on
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio.fail_next_disconnect = True
        radio.receive(mesh_pb2.FromRadio(rebooted=True))

        await asyncio.wait_for(radio.reconnected.wait(), timeout=5)
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        assert interface.is_running
        assert interface.connection_state == ConnectionState.CONNECTED
    finally:
        await interface.stop()


async def test_an_incomplete_config_exchange_does_not_signal_readiness() -> None:
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [[node_packet(0x2222, "Partial")]]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if 0x2222 in interface._node_database:
                break
            await asyncio.sleep(0.01)

        # the packet loop applied the partial rebuild, but the exchange never
        # completed, so nothing may treat it as ready to publish
        assert 0x2222 in interface._node_database
        assert not interface._connected_node_ready.is_set()
        assert radio.config_requests == 1

        # the stream ending fails the pending exchange; the reconnect that
        # follows completes its own exchange before readiness is signalled
        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)

        assert interface._connected_node_ready.is_set()
        assert radio.config_requests == 2
    finally:
        await interface.stop()


async def test_an_incomplete_config_exchange_after_a_reboot_is_retried_not_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module, "_REBOOT_RESTART_RETRY_S", 0.01)
    monkeypatch.setattr(interface_module, "_REBOOT_CONFIG_TIMEOUT_S", 0.05)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio.incomplete_config_requests = 1
        radio.receive(mesh_pb2.FromRadio(rebooted=True))

        for _ in range(300):
            if radio.connects >= 3 and states and states[-1] == ConnectionState.CONNECTED:
                break
            await asyncio.sleep(0.01)

        # the first restart attempt's exchange never completed, so it was retried instead of
        # publishing CONNECTED over the partial rebuild; only the completed attempt reports it
        assert radio.connects == 3
        assert interface.is_running
        assert await interface.connected_node_ready()
        assert ConnectionState.FAILED in states
        assert states.count(ConnectionState.CONNECTED) == 1
        assert states[-1] == ConnectionState.CONNECTED
    finally:
        await interface.stop()


async def test_a_peer_from_an_interrupted_startup_exchange_does_not_survive_the_retry() -> None:
    """Peer A is only in the dropped startup exchange, so the completed retry must not publish it. Simulated."""
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x3333, "Peer A"),
        ],
        # the completed retry carries only Peer B and the gateway
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x4444, "Peer B"),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    await interface.start()
    try:
        for _ in range(500):
            if 0x3333 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        assert 0x3333 in interface._node_database
        assert not interface._connected_node_ready.is_set()
        events.clear()

        # the stream drops before config_complete_id; the reconnect that
        # follows completes its own exchange with Peer B only
        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        assert set(interface._node_database) == {0x1111, 0x4444}
        assert interface._node_database[0x4444]["user"]["longName"] == "Peer B"
        assert [node_id for node_id, _ in events] == [0x1111, 0x4444]
        assert radio.config_requests == 2
    finally:
        await interface.stop()


async def test_a_peer_from_an_interrupted_exchange_after_a_reboot_does_not_survive_the_retry() -> None:
    """The first exchange after a reboot drops with Peer A in it; the completed retry must not publish it."""
    radio = FakeRadio()
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
        ]
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()
        events.clear()

        radio.incomplete_config_requests = 1
        radio.config_stream_packets = [
            [
                mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
                node_packet(0x1111, "Gateway"),
                node_packet(0x3333, "Peer A"),
            ],
            # the completed retry carries only Peer B and the gateway
            [
                mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
                node_packet(0x1111, "Gateway"),
                node_packet(0x4444, "Peer B"),
            ],
        ]
        radio.receive(mesh_pb2.FromRadio(rebooted=True))

        for _ in range(500):
            if 0x3333 in interface._node_database and not interface._connected_node_ready.is_set():
                break
            await asyncio.sleep(0.01)
        await settle()
        assert 0x3333 in interface._node_database
        assert not interface._connected_node_ready.is_set()
        events.clear()

        # the stream drops before config_complete_id; the reconnect that
        # follows completes its own exchange with Peer B only
        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        for _ in range(500):
            if interface.connection_state == ConnectionState.CONNECTED:
                break
            await asyncio.sleep(0.01)
        await settle()

        assert set(interface._node_database) == {0x1111, 0x4444}
        assert interface._node_database[0x4444]["user"]["longName"] == "Peer B"
        assert [node_id for node_id, _ in events] == [0x1111, 0x4444]
        assert radio.config_requests == 3
        assert interface.connection_state == ConnectionState.CONNECTED
    finally:
        await interface.stop()


async def test_a_completed_exchange_with_a_delayed_write_survives_the_reconnect() -> None:
    """The completion is processed before the config write returns, so its peers are confirmed, not discarded."""
    radio = FakeRadio()
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x3333, "Peer A"),
        ],
        # the reconnect exchange carries only Peer B and the gateway
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x4444, "Peer B"),
        ],
    ]
    # the radio answers the first config request in full, completion included,
    # but the write itself does not return until the test releases it
    write_gate = asyncio.Event()
    send_packet = radio._send_packet
    delayed_writes = 1

    async def delayed_send_packet(packet: bytes) -> bool:
        nonlocal delayed_writes
        sent = await send_packet(packet)
        if delayed_writes and mesh_pb2.ToRadio.FromString(packet).HasField("want_config_id"):
            delayed_writes -= 1
            await write_gate.wait()
        return sent

    radio._send_packet = delayed_send_packet  # type: ignore[method-assign]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if 0x3333 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        assert 0x3333 in interface._node_database
        # the startup coroutine is still stuck in the write, so readiness has
        # not been signalled even though the exchange completed
        assert not interface._connected_node_ready.is_set()

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        # Peer A came from a completed exchange, so the reconnect commit
        # merges Peer B into that snapshot instead of discarding it
        assert set(interface._node_database) == {0x1111, 0x3333, 0x4444}
        assert radio.config_requests == 2
    finally:
        write_gate.set()
        await settle()
        await interface.stop()


async def test_live_peers_from_an_interrupted_exchange_survive_the_reconnect() -> None:
    """Live traffic is not exchange state: only the peer the dropped exchange alone reported is discarded."""
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x3333, "Peer A"),
            node_packet(0x6666, "Peer D"),
            node_packet(0x7777, "Peer E"),
        ],
        # the completed retry carries only Peer B and the gateway
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x4444, "Peer B"),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    await interface.start()
    try:
        for _ in range(500):
            if 0x7777 in interface._node_database:  # the last one
                break
            await asyncio.sleep(0.01)
        await settle()
        assert not interface._connected_node_ready.is_set()

        # live mesh traffic while the exchange is still unfinished: an
        # announcement creates its peer, telemetry and a text update peers
        # the exchange reported
        radio.receive(announcement_packet(0x5555, "Live Peer"))
        radio.receive(telemetry_packet(0x6666, 123456))
        radio.receive(timestamp_packet(0x7777, 123456))
        for _ in range(500):
            if "lastHeard" in interface._node_database[0x7777]:  # set by the last packet
                break
            await asyncio.sleep(0.01)
        await settle()
        assert interface._node_database[0x5555]["user"]["longName"] == "Live Peer"
        assert interface._node_database[0x6666]["deviceMetrics"]["batteryLevel"] == 87
        assert interface._node_database[0x7777]["lastHeard"] == 123456
        events.clear()

        # the stream drops before config_complete_id; the reconnect that
        # follows completes its own exchange without any of these peers
        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        # Peer A was only in the interrupted exchange, so it is discarded;
        # the live peers were heard on the mesh, so the fields their packets
        # set stay, while the user records only the dump supplied do not.
        # Peers D and E are notified again because their final records lost
        # those dump-only fields; the announcement peer is restored exactly
        # as listeners last saw it, so it stays silent
        assert set(interface._node_database) == {0x1111, 0x4444, 0x5555, 0x6666, 0x7777}
        assert interface._node_database[0x5555]["user"]["longName"] == "Live Peer"
        assert interface._node_database[0x6666]["deviceMetrics"]["batteryLevel"] == 87
        assert "user" not in interface._node_database[0x6666]
        assert interface._node_database[0x7777]["lastHeard"] == 123456
        assert "user" not in interface._node_database[0x7777]
        assert [node_id for node_id, _ in events] == [0x1111, 0x4444, 0x6666, 0x7777]
        assert radio.config_requests == 2
    finally:
        await interface.stop()


async def test_a_live_text_does_not_carry_the_interrupted_dumps_position() -> None:
    """Only the fields live traffic set survive: a text must not make the dump's position look current."""
    peer = node_packet(0x8888, "Peer P")
    peer.node_info.position.latitude_i = 481_370_000
    peer.node_info.position.longitude_i = 115_750_000
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            peer,
        ],
        # the completed retry omits Peer P entirely
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x4444, "Peer B"),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    await interface.start()
    try:
        for _ in range(500):
            if 0x8888 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        assert "position" in interface._node_database[0x8888]

        # a live text from Peer P updates only its receipt time and signal
        radio.receive(timestamp_packet(0x8888, 123456))
        await settle()
        assert interface._node_database[0x8888]["lastHeard"] == 123456
        events.clear()

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        # the live contact survives, but the position and user record only
        # the interrupted dump supplied do not ride along with it, and
        # listeners are told the final record instead of keeping the dump's
        record = interface._node_database[0x8888]
        assert record["lastHeard"] == 123456
        assert "position" not in record
        assert "user" not in record
        assert 0x8888 in [node_id for node_id, _ in events]
    finally:
        await interface.stop()


@pytest.mark.parametrize(
    ("retry_key", "retry_name", "keeps_live_position"),
    [
        # a different peer now owns the number: the original's live fields go
        (b"\x02" * 32, "Replacement Peer", False),
        # the same peer renamed: its live position is still its own
        (b"\x01" * 32, "Renamed Peer", True),
    ],
)
async def test_live_fields_follow_the_peers_key_across_the_reconnect(
    retry_key: bytes, retry_name: str, *, keeps_live_position: bool
) -> None:
    """Saved live fields belong to the peer that sent them, not to its node number."""
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x8888, "Peer P", public_key=b"\x01" * 32),
        ],
        # the completed retry reports the same number, with no position
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x8888, retry_name, public_key=retry_key),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if 0x8888 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()

        # a live position from Peer P while the exchange is still unfinished
        radio.receive(position_packet(0x8888, 123456))
        await settle()
        assert interface._node_database[0x8888]["position"]["latitudeI"] == 481_370_000
        assert interface._node_database[0x8888]["lastHeard"] == 123456

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        record = interface._node_database[0x8888]
        assert record["user"]["longName"] == retry_name
        if keeps_live_position:
            assert record["position"]["latitudeI"] == 481_370_000
            assert record["lastHeard"] == 123456
        else:
            assert "position" not in record
            assert "lastHeard" not in record
    finally:
        await interface.stop()


@pytest.mark.parametrize(
    ("retry_key", "retry_name", "replacement_position", "expected_latitude"),
    [
        # a replacement peer announcing itself with a different key: the
        # original's live position goes, the replacement's own stays
        (b"\x02" * 32, "Replacement Peer", True, 491_370_000),
        (b"\x02" * 32, "Replacement Peer", False, None),
        # the same peer announcing a rename: its live position is still its own
        (b"\x01" * 32, "Renamed Peer", False, 481_370_000),
    ],
)
async def test_live_fields_follow_the_announced_key_across_the_reconnect(
    retry_key: bytes, retry_name: str, *, replacement_position: bool, expected_latitude: int | None
) -> None:
    """A live announcement in the retry establishes ownership just as a node_info record does."""
    retry_packets = [
        mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
        node_packet(0x1111, "Gateway"),
        # no node_info for the peer: it identifies itself by announcing
        announcement_packet(0x8888, retry_name, rx_time=234567, public_key=retry_key),
    ]
    if replacement_position:
        retry_packets.append(position_packet(0x8888, 234568, latitude_i=491_370_000))
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x8888, "Peer P", public_key=b"\x01" * 32),
        ],
        retry_packets,
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if 0x8888 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()

        # a live position from Peer P while the exchange is still unfinished
        radio.receive(position_packet(0x8888, 123456))
        await settle()
        assert interface._node_database[0x8888]["position"]["latitudeI"] == 481_370_000
        assert interface._node_database[0x8888]["lastHeard"] == 123456

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        record = interface._node_database[0x8888]
        assert record["user"]["longName"] == retry_name
        if expected_latitude is None:
            assert "position" not in record
        else:
            assert record["position"]["latitudeI"] == expected_latitude
        # last-heard is the retry traffic's, never the original peer's
        assert record["lastHeard"] == (234568 if replacement_position else 234567)
    finally:
        await interface.stop()


@pytest.mark.parametrize("announces_first", [True, False])
async def test_saved_live_fields_keep_their_original_owner_across_a_dump_overwrite(*, announces_first: bool) -> None:
    """A later dump record for another peer must not re-own fields live traffic already saved."""
    first_exchange = [
        mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
        node_packet(0x1111, "Gateway"),
    ]
    if not announces_first:
        first_exchange.append(node_packet(0x8888, "Peer B", public_key=b"\x02" * 32))
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        first_exchange,
        # the completed retry identifies Peer B at the number, with no position
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x8888, "Peer B", public_key=b"\x02" * 32),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if 0x1111 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        assert not interface._connected_node_ready.is_set()

        # Peer B is heard live while the exchange is still unfinished, then a
        # later record from that exchange reports Peer A at the same number
        # and overwrites the database key
        if announces_first:
            radio.receive(announcement_packet(0x8888, "Peer B", rx_time=123456, public_key=b"\x02" * 32))
            for _ in range(500):
                if 0x8888 in interface._node_database:
                    break
                await asyncio.sleep(0.01)
            await settle()
        radio.receive(position_packet(0x8888, 123457))
        for _ in range(500):
            if "position" in interface._node_database.get(0x8888, {}):
                break
            await asyncio.sleep(0.01)
        await settle()
        assert interface._node_database[0x8888]["position"]["latitudeI"] == 481_370_000
        radio.receive(node_packet(0x8888, "Peer A", public_key=b"\x01" * 32))
        for _ in range(500):
            if interface._node_database.get(0x8888, {}).get("user", {}).get("longName") == "Peer A":
                break
            await asyncio.sleep(0.01)
        await settle()
        assert interface._node_database[0x8888]["user"]["longName"] == "Peer A"

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        # the retry confirms Peer B, so the position and receipt fields it
        # sent live are still its own, not discarded as Peer A's
        record = interface._node_database[0x8888]
        assert record["user"]["longName"] == "Peer B"
        assert record["position"]["latitudeI"] == 481_370_000
        assert record["lastHeard"] == 123457
    finally:
        await interface.stop()


async def test_a_stored_position_in_the_retry_does_not_overwrite_the_newer_live_fix() -> None:
    """A stored position staged before the peer's record is dropped, as on the base, not restored over."""
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x8888, "Peer P", public_key=b"\x01" * 32),
        ],
        # the completed retry replays a stored position with no receipt
        # timestamp before the peer's record, which carries neither a
        # position nor a receipt time of its own
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            position_packet(0x8888, 0, latitude_i=491_370_000),
            node_packet(0x8888, "Peer P", public_key=b"\x01" * 32),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if 0x8888 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()

        # a live position from Peer P while the exchange is still unfinished
        radio.receive(position_packet(0x8888, 123456))
        await settle()
        assert interface._node_database[0x8888]["position"]["latitudeI"] == 481_370_000
        assert interface._node_database[0x8888]["lastHeard"] == 123456

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        # the stored fix must not pair with the live receipt time and look
        # current: the newer live fix is the one that survives
        record = interface._node_database[0x8888]
        assert record["position"]["latitudeI"] == 481_370_000
        assert record["lastHeard"] == 123456
    finally:
        await interface.stop()


async def test_a_keyless_packet_does_not_reown_saved_live_fields() -> None:
    """A text supplies no identity, so a dump-overwritten key must not delete the captured owner's fields."""
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
        ],
        # the completed retry omits the number entirely
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x4444, "Peer B"),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        for _ in range(500):
            if 0x1111 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        assert not interface._connected_node_ready.is_set()

        # Peer B announces and sends a position live, a later record from
        # the interrupted exchange overwrites the number with Peer A, and
        # then a keyless text arrives
        radio.receive(announcement_packet(0x8888, "Peer B", rx_time=123456, public_key=b"\x02" * 32))
        for _ in range(500):
            if 0x8888 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        radio.receive(position_packet(0x8888, 123457))
        await settle()
        assert interface._node_database[0x8888]["position"]["latitudeI"] == 481_370_000
        radio.receive(node_packet(0x8888, "Peer A", public_key=b"\x01" * 32))
        for _ in range(500):
            if interface._node_database.get(0x8888, {}).get("user", {}).get("longName") == "Peer A":
                break
            await asyncio.sleep(0.01)
        await settle()
        radio.receive(timestamp_packet(0x8888, 123458))
        await settle()
        # Peer B's readings are kept with its saved fields, not published on
        # Peer A's provisional record while the identity is unconfirmed
        assert "position" not in interface._node_database[0x8888]
        assert "lastHeard" not in interface._node_database[0x8888]

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        # the text carried no identity evidence, so Peer B's saved
        # announcement and position survive alongside its receipt fields
        record = interface._node_database[0x8888]
        assert record["user"]["longName"] == "Peer B"
        assert record["position"]["latitudeI"] == 481_370_000
        assert record["lastHeard"] == 123458
    finally:
        await interface.stop()


@pytest.mark.parametrize("rx_time", [0, 123458])
async def test_new_reception_is_not_published_under_a_conflicting_startup_identity(rx_time: int) -> None:
    """
    While the saved live owner and the provisional record disagree, reception stays unpublished.

    The keyless packet's hops and MQTT mark are live measurements to keep
    for recovery, but publishing them on the record the interrupted
    exchange overwrote would name the wrong peer, and an automation can
    already have acted before the retry sorts the identity out.
    """
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
        ],
        # the completed retry omits the number entirely
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x4444, "Peer B"),
        ],
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    await interface.start()
    try:
        for _ in range(500):
            if 0x1111 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        assert not interface._connected_node_ready.is_set()

        # Peer B announces and sends a position live, a later record from
        # the interrupted exchange overwrites the number with Peer A, and
        # then a keyless range test packet arrives before completion
        radio.receive(announcement_packet(0x8888, "Peer B", rx_time=123456, public_key=b"\x02" * 32))
        for _ in range(500):
            if 0x8888 in interface._node_database:
                break
            await asyncio.sleep(0.01)
        await settle()
        radio.receive(position_packet(0x8888, 123457))
        await settle()
        radio.receive(node_packet(0x8888, "Peer A", public_key=b"\x01" * 32))
        for _ in range(500):
            if interface._node_database.get(0x8888, {}).get("user", {}).get("longName") == "Peer A":
                break
            await asyncio.sleep(0.01)
        await settle()
        events.clear()
        radio.receive(range_test_packet(0x8888, rx_time))
        await settle()

        # no event names Peer A with the new reception, and the provisional
        # record does not hold it either
        for node_id, info in events:
            if node_id == 0x8888 and info.get("user", {}).get("longName") == "Peer A":
                assert info.get("hopsAway") != 3
                assert info.get("viaMqtt") is not True
        record = interface._node_database[0x8888]
        assert record["user"]["longName"] == "Peer A"
        assert record.get("hopsAway") != 3
        assert record.get("viaMqtt") is not True

        await radio.disconnect()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        # recovery keeps the measurements with Peer B, the peer that
        # identified itself live, and every event that carries them names it
        record = interface._node_database[0x8888]
        assert record["user"]["longName"] == "Peer B"
        assert record["position"]["latitudeI"] == 481_370_000
        assert record["hopsAway"] == 3
        assert record["viaMqtt"] is True
        for node_id, info in events:
            if node_id == 0x8888 and (info.get("hopsAway") == 3 or info.get("viaMqtt") is True):
                assert info.get("user", {}).get("longName") == "Peer B"
    finally:
        await interface.stop()


async def test_reconnect_retries_an_incomplete_config_exchange_before_reporting_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()  # as start() does, without the packet loop, which is busy during a reconnect
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)

    await asyncio.wait_for(interface._reconnect_while_running(), timeout=5)

    assert radio.config_requests == 2
    assert radio.connects == 2
    assert interface._connected_node_ready.is_set()
    assert states == [ConnectionState.RECONNECTING, ConnectionState.CONNECTED]


async def test_reconnect_exchange_rebuilds_the_node_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A completed reconnect exchange must commit its node records.

    The packet loop is not listening during reconnect recovery, so without this
    CONNECTED can publish over a node database the exchange never rebuilt.
    """
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    radio.config_stream_packets = [[node_packet(0x12345678, "Peer")]]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()
    events = collect_node_updates(interface)

    await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
    await settle()

    assert interface._node_database[0x12345678]["user"]["longName"] == "Peer"
    assert [node_id for node_id, _ in events] == [0x12345678]


async def test_a_reboot_during_stop_does_not_start_a_replacement_restart() -> None:
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        radio.stall_next_disconnect = True
        radio.receive(mesh_pb2.FromRadio(rebooted=True))
        await asyncio.wait_for(radio.disconnect_started.wait(), timeout=5)
        restart = interface._reboot_restart
        cancel = interface._cancel_task

        async def cancel_with_a_reboot_arriving(task: asyncio.Task) -> None:
            await cancel(task)
            if task is restart:
                # a rebooted packet processed while stop() waits for the old restart to end
                await interface._process_connected_node_packets(mesh_pb2.FromRadio(rebooted=True))
                await asyncio.sleep(0.05)

        interface._cancel_task = cancel_with_a_reboot_arriving  # type: ignore[method-assign]

        await interface.stop()
        await asyncio.sleep(0.1)

        assert not interface.is_running
        assert not radio.is_connected
        assert radio.connects == 1
    finally:
        interface._cancel_task = type(interface)._cancel_task.__get__(interface)  # type: ignore[method-assign]
        await interface.stop()


async def test_a_failed_reconnect_attempt_discards_its_node_and_gateway_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()
    interface._connected_node_ready.set()
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=0x1111)
    interface._node_database = {
        0x1111: {"num": 0x1111, "user": {"id": "!00001111", "longName": "Gateway"}},
        0x2222: {"num": 0x2222, "user": {"id": "!00002222", "longName": "Known"}},
    }
    events = collect_node_updates(interface)

    def mid_attempt() -> None:
        # nothing from the unfinished exchange may be visible or notified yet:
        # the cache keeps serving the last confirmed snapshot
        assert 0x3333 not in interface._node_database
        assert interface._node_database[0x2222]["user"]["longName"] == "Known"
        assert interface._connected_node_info is not None
        assert interface._connected_node_info.my_node_num == 0x1111
        assert interface._connected_node_ready.is_set()
        assert events == []

    scripted_reconnect(
        radio,
        [
            (
                [
                    mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x9999)),
                    node_packet(0x3333, "Peer A"),
                    node_packet(0x2222, "Renamed mid-attempt"),
                    timestamp_packet(0x2222, 123456),
                ],
                False,
                mid_attempt,
            ),
            # the successful retry carries only Peer B and the gateway; Peer A
            # from the failed attempt must not carry over into it
            (
                [
                    mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
                    node_packet(0x4444, "Peer B"),
                ],
                True,
                None,
            ),
        ],
    )

    await asyncio.wait_for(interface._reconnect_while_running(), timeout=5)
    await settle()

    assert 0x3333 not in interface._node_database
    assert interface._node_database[0x4444]["user"]["longName"] == "Peer B"
    # valid node data from before the failed attempt is preserved as it was
    assert interface._node_database[0x2222] == {"num": 0x2222, "user": {"id": "!00002222", "longName": "Known"}}
    assert interface._connected_node_info is not None
    assert interface._connected_node_info.my_node_num == 0x1111
    assert [node_id for node_id, _ in events] == [0x4444]
    assert interface.connection_state == ConnectionState.CONNECTED


async def test_reconnect_notifies_only_new_and_changed_nodes_once_after_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()
    interface._connected_node_ready.set()
    gateway_key = bytes(range(32))
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=0x1111)
    interface._node_database = {
        0x1111: {"num": 0x1111, "user": {"id": "!00001111", "longName": "Gateway"}},
        0x2222: {"num": 0x2222, "user": {"id": "!00002222", "longName": "Unchanged"}, **node_info_defaults()},
        0x3333: {"num": 0x3333, "user": {"id": "!00003333", "longName": "Old name"}},
        0x4444: {"num": 0x4444, "user": {"id": "!00004444", "longName": "Timestamped"}},
    }
    events = collect_node_updates(interface)

    def mid_attempt() -> None:
        assert events == []
        assert 0x5555 not in interface._node_database
        assert interface._node_database[0x3333]["user"]["longName"] == "Old name"

    scripted_reconnect(
        radio,
        [
            (
                [
                    # the gateway renumbered while the link was down: its key now sits at the new number
                    mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x9999)),
                    node_packet(0x9999, "Gateway", gateway_key),
                    node_packet(0x2222, "Unchanged"),
                    node_packet(0x3333, "Middle name"),
                    node_packet(0x5555, "New node"),
                    node_packet(0x3333, "New name"),
                    timestamp_packet(0x4444, 123456),
                    timestamp_packet(0x6666, 123456),
                ],
                True,
                mid_attempt,
            )
        ],
    )

    await asyncio.wait_for(interface._reconnect_while_running(), timeout=5)
    await settle()

    # new, changed and renumbered-gateway nodes notify exactly once, with the final
    # record; the unchanged node and the unknown timestamp sender do not notify
    assert [node_id for node_id, _ in events] == [0x9999, 0x3333, 0x5555, 0x4444]
    assert dict(events)[0x3333]["user"]["longName"] == "New name"
    assert interface._node_database[0x4444]["lastHeard"] == 123456
    assert 0x6666 not in interface._node_database
    connected = interface.connected_node()
    assert connected is not None
    assert connected["num"] == 0x9999


async def test_startup_readiness_waits_for_the_packet_loop_and_never_regresses() -> None:
    radio = FakeRadio()
    radio.config_stream_packets = [
        [node_packet(0x2222, "Older"), node_packet(0x2222, "Newer"), timestamp_packet(0x2222, 123456)]
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    gate = asyncio.Event()
    loop_entered = asyncio.Event()
    process_node_info = interface._process_node_info
    gated = False

    async def delayed_packet_loop(packet: mesh_pb2.FromRadio) -> None:
        nonlocal gated
        if not gated:
            gated = True
            loop_entered.set()
            await gate.wait()
        await process_node_info(packet)

    interface._process_node_info = delayed_packet_loop  # type: ignore[method-assign]
    await interface.start()
    try:
        await asyncio.wait_for(loop_entered.wait(), timeout=5)
        # a listener joining while the loop is behind still sees the records it has not applied
        late_events = collect_node_updates(interface)
        await asyncio.sleep(0.1)

        # the exchange has completed in the stream, but the packet loop has applied
        # nothing yet, so readiness must not publish over the empty rebuild
        assert not interface._connected_node_ready.is_set()
        assert 0x2222 not in interface._node_database

        gate.set()
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        assert interface._node_database[0x2222]["user"]["longName"] == "Newer"
        assert interface._node_database[0x2222]["lastHeard"] == 123456
        # one notification per packet, in stream order: no duplicate timestamp
        # notification from the config callback, no older record after the newer one
        assert [info["user"]["longName"] for _, info in events] == ["Older", "Newer", "Newer"]
        assert [info["user"]["longName"] for _, info in late_events] == ["Older", "Newer", "Newer"]
    finally:
        gate.set()
        await interface.stop()


async def assert_live_announcement_is_applied(
    interface: MeshInterface, radio: FakeRadio, events: list[tuple[int, dict]]
) -> None:
    """Check the packet loop owns the stream again after a reconnect handover."""
    radio.receive(node_packet(0x5555, "Live"))
    for _ in range(100):
        if 0x5555 in interface._node_database:
            break
        await asyncio.sleep(0.01)
    await settle()
    assert interface._node_database[0x5555]["user"]["longName"] == "Live"
    assert [node_id for node_id, _ in events] == [0x4444, 0x5555]


async def test_a_forced_reconnect_exchange_is_not_applied_live_by_the_packet_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A restart-probe forced reconnect must stage its exchange like any other.

    The probe runs outside the packet loop, so the loop is still listening when
    the exchange streams in. It must hand the stream over instead of applying
    the unfinished exchange live next to the staging callback: Peer A from the
    incomplete attempt stays invisible and unnotified, and only Peer B and the
    gateway from the completed retry are committed. Simulated radio only.
    """
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
            node_packet(0x2222, "Known"),
        ]
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    await interface.start()
    probe: asyncio.Task | None = None
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()
        events.clear()

        async def probe_fails(*_args: object, **_kwargs: object) -> None:
            raise ConnectionError

        monkeypatch.setattr(interface, "request_connection_status", probe_fails)
        radio.incomplete_config_requests = 1
        radio.config_gate = asyncio.Event()
        radio.config_stream_packets = [
            [
                mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x9999)),
                node_packet(0x3333, "Peer A"),
                node_packet(0x2222, "Renamed mid-attempt"),
            ],
            # the completed retry carries only Peer B and the gateway
            [
                mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
                node_packet(0x1111, "Gateway"),
                node_packet(0x4444, "Peer B"),
            ],
        ]
        probe = asyncio.create_task(interface._check_connection("Restart check", 15.0))
        # let the unfinished exchange stream in and any live application happen
        await asyncio.sleep(0.2)

        assert 0x3333 not in interface._node_database
        assert interface._node_database[0x2222]["user"]["longName"] == "Known"
        assert interface._connected_node_info is not None
        assert interface._connected_node_info.my_node_num == 0x1111
        assert interface._connected_node_ready.is_set()
        assert events == []

        radio.config_gate.set()
        await asyncio.wait_for(probe, timeout=5)
        await settle()

        assert 0x3333 not in interface._node_database
        assert interface._node_database[0x4444]["user"]["longName"] == "Peer B"
        assert interface._node_database[0x1111]["user"]["longName"] == "Gateway"
        # valid node data from before the failed attempt is preserved as it was
        assert interface._node_database[0x2222]["user"]["longName"] == "Known"
        assert [node_id for node_id, _ in events] == [0x4444]
        assert interface.connection_state == ConnectionState.CONNECTED

        await assert_live_announcement_is_applied(interface, radio, events)
    finally:
        if radio.config_gate is not None:
            radio.config_gate.set()
        if probe is not None and not probe.done():
            probe.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await probe
        await interface.stop()


async def test_a_loop_initiated_reconnect_still_commits_its_exchange() -> None:
    """The packet loop's own stream dropping still reconnects and commits. Simulated."""
    radio = FakeRadio()
    radio.config_stream_packets = [
        [mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)), node_packet(0x1111, "Gateway")]
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    events = collect_node_updates(interface)
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()
        events.clear()
        # a completed exchange identifies the gateway with my_info; one that
        # never does is refused once an identity is pinned
        radio.config_stream_packets = [
            [mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)), node_packet(0x4444, "Peer B")]
        ]

        # the stream ends under the loop, which reconnects by itself
        await radio.disconnect()
        for _ in range(500):
            if 0x4444 in interface._node_database and interface.connection_state == ConnectionState.CONNECTED:
                break
            await asyncio.sleep(0.01)
        await settle()

        assert interface._node_database[0x4444]["user"]["longName"] == "Peer B"
        assert interface._node_database[0x1111]["user"]["longName"] == "Gateway"
        assert [node_id for node_id, _ in events] == [0x4444]
        assert interface._connected_node_ready.is_set()
    finally:
        await interface.stop()


async def test_the_packet_loop_dying_fails_the_pending_startup_exchange() -> None:
    """A loop exception mid-exchange must release the startup waiter, not strand it."""
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [[node_packet(0x2222, "Partial")]]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    exploded = asyncio.Event()
    pending_at_explode: list[asyncio.Future[bool]] = []

    async def explode(packet: mesh_pb2.FromRadio) -> None:  # noqa: ARG001
        # the startup exchange registers its pending future before sending the
        # request this packet answers, so it must already be registered here;
        # capturing it proves the assertions below are about that future
        pending_at_explode.extend(interface._pending_config_completions.values())
        exploded.set()
        msg = "loop died processing a packet"
        raise RuntimeError(msg)

    interface._process_node_info = explode  # type: ignore[method-assign]
    await interface.start()
    try:
        # wait for the loop to actually die first: polling the pending dict
        # before the get-config task registers would pass without the loop
        # ever exploding
        await asyncio.wait_for(exploded.wait(), timeout=5)
        assert len(pending_at_explode) == 1

        for _ in range(200):
            if not interface._pending_config_completions and not interface._connected_node_config_lock.locked():
                break
            await asyncio.sleep(0.01)

        # the pending future itself was failed by the loop dying, not merely
        # absent, and the startup waiter released the config lock
        assert pending_at_explode[0].done()
        assert pending_at_explode[0].result() is False
        assert interface._pending_config_completions == {}
        assert not interface._connected_node_ready.is_set()
        assert not interface._connected_node_config_lock.locked()
    finally:
        await interface.stop()


async def test_the_startup_config_wait_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exchange that never completes times out instead of holding the lock forever."""
    monkeypatch.setattr(interface_module, "_CONFIG_EXCHANGE_TIMEOUT_S", 0.05, raising=False)
    radio = FakeRadio()
    radio.ignore_config_requests = 1
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()

    await asyncio.wait_for(interface._start_config(), timeout=5)

    assert not interface._connected_node_ready.is_set()
    assert interface._pending_config_completions == {}
    assert not interface._connected_node_config_lock.locked()


async def test_start_config_does_not_clear_a_database_reconnect_already_recovered() -> None:
    """Readiness re-checked under the lock: a recovered snapshot is not cleared to redo it."""
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()
    interface._connected_node_ready.set()
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=0x1111)
    interface._node_database = {0x1111: {"num": 0x1111, "user": {"id": "!00001111", "longName": "Gateway"}}}

    await asyncio.wait_for(interface._start_config(), timeout=5)

    assert interface._node_database[0x1111]["user"]["longName"] == "Gateway"
    assert radio.config_requests == 0
    assert interface._connected_node_ready.is_set()


async def test_stop_during_a_heartbeat_driven_reconnect_terminates(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    stop() must end a heartbeat-driven reconnect, not hang on it. Simulated.

    The heartbeat drives the reconnect from outside the packet loop, so stop()
    cancelling the processing tasks is the only way out of a gated exchange.
    If the reconnect swallows that cancellation, the heartbeat goes back to
    its sleep/check loop (600 s by default) and stop() never returns.
    """
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    radio.config_stream_packets = [
        [
            mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111)),
            node_packet(0x1111, "Gateway"),
        ]
    ]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._heartbeat_interval_s = 0.05
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
        await settle()

        async def heartbeat_fails(*_args: object, **_kwargs: object) -> None:
            raise ConnectionError

        monkeypatch.setattr(interface, "request_connection_status", heartbeat_fails)
        radio.incomplete_config_requests = 1
        radio.config_gate = asyncio.Event()
        radio.config_stream_packets = [[node_packet(0x3333, "Peer A")]]

        # wait until the heartbeat is inside the gated reconnect exchange,
        # holding the stream claim, before stopping
        for _ in range(500):
            if interface._reconnect_active.is_set() and radio.config_requests >= 2:
                break
            await asyncio.sleep(0.01)
        assert interface._reconnect_active.is_set()
        assert radio.config_requests >= 2
        tasks = list(interface._processing_tasks)
        assert tasks
        assert not any(task.done() for task in tasks)

        await asyncio.wait_for(interface.stop(), timeout=5)

        assert not interface.is_running
        assert not interface._reconnect_active.is_set()
        assert all(task.done() for task in tasks)
        assert not radio.is_connected
        # the cancelled attempt's staged record was dropped, not committed
        assert 0x3333 not in interface._node_database
    finally:
        if radio.config_gate is not None:
            radio.config_gate.set()
        # if stop() hung above, do not leak the heartbeat into other tests
        for task in list(interface._processing_tasks):
            task.cancel()
        await asyncio.gather(*interface._processing_tasks, return_exceptions=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(interface.stop(), timeout=5)


async def test_store_forward_heartbeat_freshens_sender_last_heard() -> None:
    """A router's own Store & Forward heartbeat is live traffic, so it freshens lastHeard."""
    interface = MeshInterface(connection=FakeRadio(), no_nodes=True, enable_mqtt_proxy=False)
    peer = 0x1234ABCD
    interface._node_database[peer] = {"num": peer, "lastHeard": 1000}

    def packet(portnum: portnums_pb2.PortNum.ValueType, rx_time: int) -> mesh_pb2.FromRadio:
        mesh_packet = mesh_pb2.MeshPacket(id=7, rx_time=rx_time, decoded=mesh_pb2.Data(portnum=portnum))
        setattr(mesh_packet, "from", peer)
        return mesh_pb2.FromRadio(packet=mesh_packet)

    await interface._process_node_info(packet(portnums_pb2.PortNum.STORE_FORWARD_APP, 2000))
    assert interface._node_database[peer]["lastHeard"] == 2000

    await interface._process_node_info(packet(portnums_pb2.PortNum.TEXT_MESSAGE_APP, 3000))
    assert interface._node_database[peer]["lastHeard"] == 3000


async def test_the_gated_exchange_stays_incomplete_until_released() -> None:
    """The gate must hold a genuinely unfinished exchange, not one that already completed behind it."""
    radio = FakeRadio()
    await radio.connect()
    radio.incomplete_config_requests = 1
    radio.config_gate = asyncio.Event()
    radio.config_stream_packets = [[node_packet(0x2222, "Partial")]]
    received: list[mesh_pb2.FromRadio] = []

    async def on_packet(packet: mesh_pb2.FromRadio) -> None:
        received.append(packet)

    exchange = asyncio.create_task(radio.request_config(on_packet=on_packet))
    try:
        # give a completion response every chance to arrive behind the gate
        for _ in range(100):
            if any(packet.HasField("config_complete_id") for packet in received):
                break
            await asyncio.sleep(0.01)
        assert [packet.WhichOneof("payload_variant") for packet in received] == ["node_info"]
        assert not exchange.done()
    finally:
        radio.config_gate.set()
    assert await asyncio.wait_for(exchange, timeout=5) is False
    assert radio.config_requests == 1


async def test_startup_config_is_retried_after_the_packet_loop_dies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loop dying mid-exchange must not strand readiness: the startup exchange runs again once it is back."""
    monkeypatch.setattr(interface_module, "_PROCESS_RESTART_DELAY_S", 0.01, raising=False)
    monkeypatch.setattr(interface_module, "_STARTUP_CONFIG_RETRY_S", 0.01, raising=False)
    radio = FakeRadio()
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [[node_packet(0x2222, "Partial")], [node_packet(0x3333, "Recovered")]]
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    process_node_info = interface._process_node_info
    exploded = False

    async def explode_once(packet: mesh_pb2.FromRadio) -> None:
        nonlocal exploded
        if not exploded:
            exploded = True
            msg = "loop died processing a packet"
            raise RuntimeError(msg)
        await process_node_info(packet)

    interface._process_node_info = explode_once  # type: ignore[method-assign]
    await interface.start()
    try:
        await asyncio.wait_for(interface.connected_node_ready(), timeout=5)

        assert interface._connected_node_ready.is_set()
        assert radio.config_requests == 2
        assert interface._node_database[0x3333]["user"]["longName"] == "Recovered"
        assert 0x2222 not in interface._node_database
    finally:
        await interface.stop()


async def test_mesh_packets_during_a_failed_reconnect_are_delivered_but_their_state_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live traffic in the exchange window reaches listeners at once; only its node state waits for commit."""
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()
    interface._connected_node_ready.set()
    interface._node_database = {
        0x2222: {"num": 0x2222, "user": {"id": "!00002222", "longName": "Known"}, "lastHeard": 1000}
    }
    texts: list[str] = []
    telemetries: list[dict] = []
    streamed: list[str | None] = []

    async def on_text(node: object, payload: str) -> None:  # noqa: ARG001
        texts.append(payload)

    async def on_telemetry(node: object, payload: dict) -> None:  # noqa: ARG001
        telemetries.append(payload)

    interface.add_packet_app_listener(portnums_pb2.PortNum.TEXT_MESSAGE_APP, on_text)
    interface.add_packet_app_listener(portnums_pb2.PortNum.TELEMETRY_APP, on_telemetry, as_dict=True)
    events = collect_node_updates(interface)

    async def subscribe() -> None:
        async for packet in interface.from_radio_stream():
            streamed.extend([packet.WhichOneof("payload_variant")])

    subscriber = asyncio.create_task(subscribe())
    await settle()
    scripted_reconnect(
        radio,
        [
            (
                [
                    node_packet(0x3333, "Peer A"),
                    timestamp_packet(0x2222, 2000),
                    telemetry_packet(0x2222, 2000),
                    mesh_pb2.FromRadio(mqttClientProxyMessage=mesh_pb2.MqttClientProxyMessage(topic="t", data=b"x")),
                ],
                False,
                None,
            ),
            ([mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=0x1111))], True, None),
        ],
    )
    try:
        await asyncio.wait_for(interface._reconnect_while_running(), timeout=5)
        await settle()

        # the text, telemetry and MQTT proxy message really arrived, so listeners
        # saw them even though the attempt carrying them failed
        assert texts == ["hi"]
        assert telemetries == [{"deviceMetrics": {"batteryLevel": 87}}]
        assert streamed == ["packet", "packet", "mqttClientProxyMessage"]
        # their node state was staged with the failed attempt and discarded with it
        assert 0x3333 not in interface._node_database
        assert "deviceMetrics" not in interface._node_database[0x2222]
        assert interface._node_database[0x2222]["lastHeard"] == 1000
        assert events == []
    finally:
        subscriber.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await subscriber


async def test_mesh_packet_state_commits_once_with_a_completed_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telemetry and position in the window land in the node DB at commit, notified once with the final record."""
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    radio = FakeRadio()
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    interface._is_running.set()
    interface._connected_node_ready.set()
    texts: list[str] = []

    async def on_text(node: object, payload: str) -> None:  # noqa: ARG001
        texts.append(payload)

    interface.add_packet_app_listener(portnums_pb2.PortNum.TEXT_MESSAGE_APP, on_text)
    events = collect_node_updates(interface)

    def mid_attempt() -> None:
        assert 0x2222 not in interface._node_database
        assert events == []

    scripted_reconnect(
        radio,
        [
            (
                [
                    node_packet(0x2222, "Peer"),
                    telemetry_packet(0x2222, 2000),
                    position_packet(0x2222, 2000),
                    timestamp_packet(0x2222, 2000),
                ],
                True,
                mid_attempt,
            )
        ],
    )

    await asyncio.wait_for(interface._reconnect_while_running(), timeout=5)
    await settle()

    assert texts == ["hi"]
    node = interface._node_database[0x2222]
    assert node["deviceMetrics"] == {"batteryLevel": 87}
    assert node["position"]["latitudeI"] == 481_370_000
    assert node["lastHeard"] == 2000
    assert [node_id for node_id, _ in events] == [0x2222]
    assert events[0][1]["deviceMetrics"] == {"batteryLevel": 87}


async def test_a_queued_packet_is_drained_before_the_handover() -> None:
    """A packet already queued when a reconnect claims the stream is delivered, not dropped with the session."""
    interface = MeshInterface(connection=FakeRadio(), no_nodes=True, enable_mqtt_proxy=False)
    queued = mesh_pb2.FromRadio(mqttClientProxyMessage=mesh_pb2.MqttClientProxyMessage(topic="t", data=b"x"))

    async def stream() -> AsyncIterator[mesh_pb2.FromRadio]:
        # a queued packet still takes a few scheduler hops to surface through
        # the listener, while the reconnect claim is already set
        for _ in range(3):
            await asyncio.sleep(0)
        yield queued
        await asyncio.Event().wait()
        yield queued  # pragma: no cover

    interface._set_reconnect_active(active=True)
    packet, outcome = await asyncio.wait_for(
        interface._next_packet_or_handover(stream()),
        timeout=5,  # type: ignore[arg-type]
    )
    assert packet is queued
    assert outcome is None

    # with the drain budget spent, the next call hands over instead of
    # letting a busy stream starve the reconnect
    packet, outcome = await asyncio.wait_for(
        interface._next_packet_or_handover(stream(), may_drain=False),
        timeout=5,  # type: ignore[arg-type]
    )
    assert packet is None
    assert outcome == "handed_over"
