# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Events that carry the gateway number wait for the gateway to be confirmed (issue #363)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_capture_events

from custom_components import meshtastic as meshtastic_integration
from custom_components.meshtastic import api, frontend
from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.protobuf import (
    channel_pb2,
    mesh_beacon_pb2,
    mesh_pb2,
    portnums_pb2,
    storeforward_pb2,
)
from custom_components.meshtastic.chat import DATA_CHAT
from custom_components.meshtastic.const import (
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    DOMAIN,
    EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG,
    ConnectionType,
)

from .test_interface_reboot import FakeRadio, node_packet

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

GATEWAY_NUM = 0x11111111
OTHER_GATEWAY_NUM = 0x99999999
PEER_NUM = 0x22222222
GATEWAY_KEY = base64.b64encode(bytes(range(32))).decode()
OTHER_KEY_BYTES = bytes(range(100, 132))
DATA = {
    CONF_CONNECTION_TYPE: ConnectionType.TCP.value,
    CONF_CONNECTION_TCP_HOST: "192.0.2.10",
    CONF_CONNECTION_TCP_PORT: 4403,
}


class StartupRadio(FakeRadio):
    """FakeRadio that can hold back the completion of a config exchange while its records arrive."""

    def __init__(self) -> None:
        super().__init__()
        self.held_config_ids: list[int] = []
        self.hold_next_config = False

    async def _send_packet(self, packet: bytes) -> bool:
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if self.hold_next_config and to_radio.HasField("want_config_id"):
            self.hold_next_config = False
            self.config_requests += 1
            for stream_packet in self.config_stream_packets.pop(0):
                self._from_radio.put_nowait(stream_packet)
            self.held_config_ids.append(to_radio.want_config_id)
            return True
        return await super()._send_packet(packet)

    def complete_held_config(self) -> None:
        self.receive(mesh_pb2.FromRadio(config_complete_id=self.held_config_ids.pop(0)))


def my_info_record(gateway_num: int = GATEWAY_NUM) -> mesh_pb2.FromRadio:
    record = mesh_pb2.FromRadio()
    record.my_info.my_node_num = gateway_num
    return record


def channel_record() -> mesh_pb2.FromRadio:
    channel = channel_pb2.Channel(
        index=0,
        role=channel_pb2.Channel.Role.PRIMARY,
        settings=channel_pb2.ChannelSettings(name="LongFast", psk=b"\x01"),
    )
    return mesh_pb2.FromRadio(channel=channel)


def startup_records(gateway_num: int = GATEWAY_NUM, *, channel: bool = False) -> list[mesh_pb2.FromRadio]:
    records = [my_info_record(gateway_num), node_packet(gateway_num, "Gateway"), node_packet(PEER_NUM, "Peer")]
    if channel:
        records.append(channel_record())
    return records


def gateway_packet(portnum: portnums_pb2.PortNum.ValueType, payload: bytes, packet_id: int) -> mesh_pb2.FromRadio:
    packet = mesh_pb2.FromRadio()
    setattr(packet.packet, "from", PEER_NUM)
    packet.packet.to = GATEWAY_NUM
    packet.packet.id = packet_id
    packet.packet.decoded.portnum = portnum
    packet.packet.decoded.payload = payload
    return packet


def text_packet(text: str, packet_id: int) -> mesh_pb2.FromRadio:
    return gateway_packet(portnums_pb2.PortNum.TEXT_MESSAGE_APP, text.encode(), packet_id)


def channel_text_packet(text: str, packet_id: int) -> mesh_pb2.FromRadio:
    packet = text_packet(text, packet_id)
    packet.packet.to = 0xFFFFFFFF  # the broadcast address: a channel message
    return packet


def replay_packet(text: str, original_id: int, packet_id: int = 900) -> mesh_pb2.FromRadio:
    replay = storeforward_pb2.StoreAndForward(
        rr=storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST,
        text=text.encode(),
        original_id=original_id,
    )
    return gateway_packet(portnums_pb2.PortNum.STORE_FORWARD_APP, replay.SerializeToString(), packet_id)


async def wait_for(predicate: Callable[[], bool]) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    msg = "condition was never reached"
    raise AssertionError(msg)


def texts(events: list) -> list[tuple[str, int, int]]:
    return [(e.data["data"]["message"], e.data["data"]["gateway"], e.data["message_id"]) for e in events]


async def test_text_message_received_before_the_gateway_is_confirmed_is_delivered_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text that arrives during the startup exchange waits for the confirmed gateway (issue #363)."""
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records()]
    radio.hold_next_config = True
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry")
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await wait_for(lambda: PEER_NUM in client._interface.nodes())
        assert not client._interface._connected_node_ready.is_set()  # the gateway is still unconfirmed

        radio.receive(text_packet("before", 101))
        await asyncio.sleep(0.05)
        assert texts(events) == []

        radio.complete_held_config()
        await asyncio.wait_for(connect, timeout=5)

        radio.receive(text_packet("after", 102))
        await wait_for(lambda: len(events) == 2)
        await hass.async_block_till_done()

        assert texts(events) == [("before", GATEWAY_NUM, 101), ("after", GATEWAY_NUM, 102)]
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        await client.disconnect()


async def test_a_failed_exchange_does_not_attribute_a_message_to_its_gateway(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exchange that never completed must not name its gateway: the message waits for the confirmed one."""
    monkeypatch.setattr(interface_module, "_CONFIG_EXCHANGE_TIMEOUT_S", 0.1)
    monkeypatch.setattr(interface_module, "_STARTUP_CONFIG_RETRY_S", 0.01)
    radio = StartupRadio()
    # the first exchange is never completed and reports another node as the gateway
    radio.incomplete_config_requests = 1
    radio.config_stream_packets = [startup_records(OTHER_GATEWAY_NUM), startup_records()]
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry")
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await wait_for(lambda: PEER_NUM in client._interface.nodes())
        radio.receive(text_packet("before", 101))
        await asyncio.sleep(0.05)
        assert texts(events) == []

        await asyncio.wait_for(connect, timeout=5)
        await wait_for(lambda: len(events) == 1)
        await hass.async_block_till_done()

        assert texts(events) == [("before", GATEWAY_NUM, 101)]
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        await client.disconnect()


@pytest.mark.parametrize(
    ("portnum", "payload", "event_type", "field"),
    [
        (
            portnums_pb2.PortNum.DETECTION_SENSOR_APP,
            b"motion",
            api.EVENT_MESHTASTIC_API_DETECTION_SENSOR,
            "message",
        ),
        (
            portnums_pb2.PortNum.WAYPOINT_APP,
            mesh_pb2.Waypoint(id=1, name="camp", latitude_i=481_370_000, longitude_i=115_750_000).SerializeToString(),
            api.EVENT_MESHTASTIC_API_WAYPOINT,
            "waypoint",
        ),
        (
            portnums_pb2.PortNum.MESH_BEACON_APP,
            mesh_beacon_pb2.MeshBeacon(message="hello").SerializeToString(),
            api.EVENT_MESHTASTIC_API_MESH_BEACON,
            "beacon",
        ),
    ],
    ids=["detection-sensor", "waypoint", "mesh-beacon"],
)
async def test_other_events_that_name_the_gateway_also_wait_for_confirmation(  # noqa: PLR0913
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    portnum: portnums_pb2.PortNum.ValueType,
    payload: bytes,
    event_type: str,
    field: str,
) -> None:
    """Waypoints, beacons and detection sensors read the gateway the same way and must not raise KeyError."""
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records()]
    radio.hold_next_config = True
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry")
    events = async_capture_events(hass, event_type)
    connect = asyncio.create_task(client.connect())
    try:
        await wait_for(lambda: PEER_NUM in client._interface.nodes())
        radio.receive(gateway_packet(portnum, payload, 201))
        await asyncio.sleep(0.05)
        assert events == []

        radio.complete_held_config()
        await asyncio.wait_for(connect, timeout=5)
        await wait_for(lambda: len(events) == 1)
        await hass.async_block_till_done()

        assert [e.data["data"]["gateway"] for e in events] == [GATEWAY_NUM]
        assert field in events[0].data["data"]
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        with contextlib.suppress(Exception):
            await client.disconnect()


async def test_startup_messages_reach_chat_and_logbook_once_after_full_setup(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup texts are held until Mesh Chat and the message logger listen, and fire once."""
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records(channel=True)]
    radio.hold_next_config = True
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    created: list[api.MeshtasticApiClient] = []
    real_client = api.MeshtasticApiClient

    def make_client(*args: Any, **kwargs: Any) -> api.MeshtasticApiClient:
        client = real_client(*args, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(meshtastic_integration, "MeshtasticApiClient", make_client)
    monkeypatch.setattr(meshtastic_integration, "fetch_meshtastic_hardware_names", AsyncMock(return_value={}))
    monkeypatch.setattr(frontend, "_async_register_static_path", AsyncMock())

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Gateway",
        version=1,
        minor_version=2,
        unique_id=str(GATEWAY_NUM),
        data=dict(DATA),
        options={
            "nodes": [],
            "notify_platform": {"channels": False, "nodes": "none"},
            "web_client": {"enable": False},
            "tcp_proxy": {"enable": False},
            "chat": {"enable": True, "require_admin": False},
        },
    )
    entry.add_to_hass(hass)
    text_events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    log_events = async_capture_events(hass, EVENT_MESHTASTIC_DOMAIN_MESSAGE_LOG)
    setup = asyncio.create_task(hass.config_entries.async_setup(entry.entry_id))
    try:
        await wait_for(lambda: bool(created) and PEER_NUM in created[0]._interface.nodes())
        radio.receive(channel_text_packet("before", 101))
        radio.receive(replay_packet("missed you", 4242))
        await asyncio.sleep(0.05)
        assert texts(text_events) == []

        radio.complete_held_config()
        assert await asyncio.wait_for(setup, timeout=10)
        await hass.async_block_till_done()

        chat = hass.data[DATA_CHAT][entry.entry_id]
        assert [m["text"] for m in chat.history("channel:0")] == ["before", "missed you"]
        assert [event.data["message"] for event in log_events] == ["before", "missed you"]

        # the repeated replay is still suppressed, and new messages are delivered as before
        radio.receive(replay_packet("missed you", 4242))
        radio.receive(channel_text_packet("after", 102))
        radio.receive(channel_text_packet("later", 103))
        await wait_for(lambda: len(text_events) == 4)
        await hass.async_block_till_done()

        assert [m["text"] for m in chat.history("channel:0")] == ["before", "missed you", "after", "later"]
        assert [event.data["message"] for event in log_events] == ["before", "missed you", "after", "later"]
    finally:
        if not setup.done():
            setup.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await setup
        with contextlib.suppress(Exception):
            await hass.config_entries.async_unload(entry.entry_id)
        if created:
            with contextlib.suppress(Exception):
                await created[0].disconnect()


async def test_a_replay_queued_just_before_release_does_not_overtake_the_live_text(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A live text waiting at the gate publishes before a replay whose task is queued just before release.

    The interface creates the replay's listener task in the loop turn that can precede
    the entry's release: the task has not run its first step yet when the gate opens,
    so a single shared event would let the replay pass first, record itself as the
    delivery, and skip the earlier live copy.
    """
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records()]
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry", hold_events_until_released=True)
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await asyncio.wait_for(connect, timeout=5)
        radio.receive(text_packet("hello", 7))
        await wait_for(
            lambda: any(t.get_name().startswith("app-listener-") for t in client._interface._background_tasks)
        )
        await asyncio.sleep(0.05)

        # the same message's Store & Forward replay is queued in this turn: its
        # listener task exists but has not run its first step when the gate opens
        node = client._interface.find_node(PEER_NUM)
        parsed = client._interface._parse_mesh_packet(replay_packet("hello", 7, packet_id=8))
        listener = client._interface._app_listeners[portnums_pb2.PortNum.STORE_FORWARD_APP][0]
        replay_task = asyncio.create_task(listener(node, parsed))
        client.release_startup_events()
        await asyncio.wait_for(replay_task, timeout=5)
        await hass.async_block_till_done()

        assert texts(events) == [("hello", GATEWAY_NUM, 7)]
        assert events[0].data["data"]["store_forward"] is False
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        with contextlib.suppress(Exception):
            await client.disconnect()


async def test_an_earlier_live_text_keeps_its_turn_while_it_waits_for_confirmation(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replay that reaches the gate first does not overtake a live text still resuming from confirmation."""
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: StartupRadio())
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry", hold_events_until_released=True)
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    confirmed = False
    release_readiness = asyncio.Event()
    ready_calls = 0

    async def connected_node_ready() -> bool:
        nonlocal ready_calls
        ready_calls += 1
        if ready_calls == 1:
            # the live text's listener is still waiting for the gateway to be confirmed
            await release_readiness.wait()
        return True

    monkeypatch.setattr(client, "get_own_node", lambda: {"num": GATEWAY_NUM} if confirmed else {})
    monkeypatch.setattr(client._interface, "connected_node_ready", connected_node_ready)
    node = interface_module.MeshNode.stub_node(PEER_NUM)
    live_listener = client._interface._app_listeners[portnums_pb2.PortNum.TEXT_MESSAGE_APP][0]
    replay_listener = client._interface._app_listeners[portnums_pb2.PortNum.STORE_FORWARD_APP][0]
    live_task = asyncio.create_task(live_listener(node, client._interface._parse_mesh_packet(text_packet("hello", 7))))
    replay_task: asyncio.Task[None] | None = None
    try:
        await wait_for(lambda: ready_calls == 1)

        # the gateway is confirmed now: a replay of the same message reaches the gate
        # while the live text's listener has not resumed from its confirmation wait
        confirmed = True
        replay_task = asyncio.create_task(
            replay_listener(node, client._interface._parse_mesh_packet(replay_packet("hello", 7, packet_id=8)))
        )
        await asyncio.sleep(0)
        client.release_startup_events()
        release_readiness.set()
        await asyncio.wait_for(asyncio.gather(live_task, replay_task), timeout=5)
        await hass.async_block_till_done()

        assert texts(events) == [("hello", GATEWAY_NUM, 7)]
        assert events[0].data["data"]["store_forward"] is False
    finally:
        for task in (live_task, replay_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


async def test_a_refusal_after_the_gateway_was_confirmed_publishes_nothing(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gateway refused while the text waits at the gate does not publish the text under its number."""
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records()]
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry", hold_events_until_released=True)
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await asyncio.wait_for(connect, timeout=5)
        radio.receive(text_packet("hello", 7))
        await wait_for(
            lambda: any(t.get_name().startswith("app-listener-") for t in client._interface._background_tasks)
        )
        await asyncio.sleep(0.05)

        # the gateway is refused while the confirmed text is still waiting at the gate
        client._interface._identity_refused.set()
        client.release_startup_events()
        await asyncio.sleep(0.05)
        await hass.async_block_till_done()

        assert texts(events) == []
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        with contextlib.suppress(Exception):
            await client.disconnect()


async def test_the_gateway_confirmed_before_the_wait_is_kept_when_the_radio_reconnects(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconnect while the text waits at the gate does not drop the gateway confirmed before it."""
    radio = StartupRadio()
    radio.config_stream_packets = [startup_records()]
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(dict(DATA), hass, "entry", hold_events_until_released=True)
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await asyncio.wait_for(connect, timeout=5)
        radio.receive(text_packet("hello", 7))
        await wait_for(
            lambda: any(t.get_name().startswith("app-listener-") for t in client._interface._background_tasks)
        )
        await asyncio.sleep(0.05)

        # the radio reconnects while the text waits at the gate: the connected node is cleared
        monkeypatch.setattr(client, "get_own_node", dict)
        client.release_startup_events()

        await wait_for(lambda: len(events) == 1)
        await hass.async_block_till_done()
        assert texts(events) == [("hello", GATEWAY_NUM, 7)]
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        monkeypatch.undo()
        with contextlib.suppress(Exception):
            await client.disconnect()


async def test_a_refused_gateway_ends_the_wait_instead_of_spinning(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused gateway is terminal: a listener waiting for confirmation stops instead of looping (#348)."""
    radio = StartupRadio()
    radio.config_stream_packets = [[my_info_record()]]
    radio.hold_next_config = True
    monkeypatch.setattr(api, "AioTcpConnection", lambda **_kwargs: radio)
    client = api.MeshtasticApiClient(
        dict(DATA), hass, "entry", expected_gateway_public_key=GATEWAY_KEY, expected_gateway_node_num=GATEWAY_NUM
    )
    # connected_node_ready() returns False at once after a refusal; stop a runaway wait instead of hanging
    ready = client._interface.connected_node_ready
    ready_calls = 0

    async def counted_ready() -> bool:
        nonlocal ready_calls
        ready_calls += 1
        if ready_calls > 32:
            msg = "connected_node_ready() was asked again after the gateway was refused"
            raise AssertionError(msg)
        return await ready()

    monkeypatch.setattr(client._interface, "connected_node_ready", counted_ready)
    events = async_capture_events(hass, api.EVENT_MESHTASTIC_API_TEXT_MESSAGE)
    connect = asyncio.create_task(client.connect())
    try:
        await wait_for(lambda: client._interface._connected_node_info is not None)
        radio.receive(text_packet("before", 101))
        await asyncio.sleep(0.05)
        listeners = [t for t in client._interface._background_tasks if t.get_name().startswith("app-listener-")]
        assert len(listeners) == 1
        assert not listeners[0].done()

        # the gateway identifies itself with a key the entry did not expect: terminal refusal
        radio.receive(node_packet(GATEWAY_NUM, "Gateway", OTHER_KEY_BYTES))
        await asyncio.wait_for(asyncio.gather(*listeners), timeout=1)

        with pytest.raises(api.MeshtasticApiClientIdentityError):
            await asyncio.wait_for(connect, timeout=5)
        assert client.identity_refused
        assert texts(events) == []
        assert ready_calls <= 32
    finally:
        if not connect.done():
            connect.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await connect
        with contextlib.suppress(Exception):
            await client.disconnect()
