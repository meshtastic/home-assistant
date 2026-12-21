# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
# SPDX-FileCopyrightText: 2025 Ovidiu D. Nițan @ov1d1u
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
from copy import deepcopy
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Self, cast

import google
from google.protobuf.json_format import MessageToDict
from homeassistant.exceptions import IntegrationError
from homeassistant.helpers.storage import Store

from .aiomeshtastic import (
    BluetoothConnection as AioBluetoothConnection,
)
from .aiomeshtastic import (
    MeshInterface,
)
from .aiomeshtastic import (
    MeshInterface as AioMeshInterface,
)
from .aiomeshtastic import (
    SerialConnection as AioSerialConnection,
)
from .aiomeshtastic import (
    TcpConnection as AioTcpConnection,
)
from .aiomeshtastic.errors import MeshRoutingError, MeshtasticError
from .aiomeshtastic.protobuf import apponly_pb2, channel_pb2, mesh_pb2, portnums_pb2, storeforward_pb2
from .const import (
    CONF_CONNECTION_BLUETOOTH_ADDRESS,
    CONF_CONNECTION_SERIAL_PORT,
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    DOMAIN,
    LOGGER,
    ConnectionType,
)
from .renumber import canonical_node_num, node_public_key

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Iterable, Mapping, MutableMapping
    from types import TracebackType

    from google.protobuf.message import Message
    from homeassistant.core import HomeAssistant

    from .aiomeshtastic.connection import ClientApiConnection
    from .aiomeshtastic.interface import ConnectionState, MeshNode, TelemetryType
    from .aiomeshtastic.packet import Packet

_LOGGER = LOGGER.getChild(__name__)


EVENT_MESHTASTIC_API_BASE = f"{DOMAIN}_api"
EVENT_MESHTASTIC_API_NODE_UPDATED = EVENT_MESHTASTIC_API_BASE + "_node_updated"
EVENT_MESHTASTIC_API_NODE_DISCOVERED = EVENT_MESHTASTIC_API_BASE + "_node_discovered"
EVENT_MESHTASTIC_API_TELEMETRY = EVENT_MESHTASTIC_API_BASE + "_telemetry"
EVENT_MESHTASTIC_API_PACKET = EVENT_MESHTASTIC_API_BASE + "_packet"
EVENT_MESHTASTIC_API_TEXT_MESSAGE = EVENT_MESHTASTIC_API_BASE + "_text_message"
EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT = EVENT_MESHTASTIC_API_BASE + "_text_message_out"
EVENT_MESHTASTIC_API_DETECTION_SENSOR = EVENT_MESHTASTIC_API_BASE + "_detection_sensor"
EVENT_MESHTASTIC_API_MESH_BEACON = EVENT_MESHTASTIC_API_BASE + "_mesh_beacon"
EVENT_MESHTASTIC_API_POSITION = EVENT_MESHTASTIC_API_BASE + "_position"
EVENT_MESHTASTIC_API_WAYPOINT = EVENT_MESHTASTIC_API_BASE + "_waypoint"

# How long to wait for the connected node to finish its config exchange
# before treating the connection as unusable.
NODE_READY_TIMEOUT = 30

# How many replayed Store & Forward messages to remember for deduplication. A server
# replays from its last-request index, but a repeated request can resend the same
# history; the original packet id identifies a replayed message.
STORE_FORWARD_DEDUPE_SIZE = 4096
# Text events held while an entry is still setting up its logbook/chat listeners.
# Bounded so a setup that never finishes cannot grow without limit; the oldest
# are dropped unrecorded, so a later replay can still deliver them.
TEXT_EVENT_BUFFER_SIZE = 1024
STORE_FORWARD_DEDUPE_STORAGE_VERSION = 1
STORE_FORWARD_DEDUPE_SAVE_DELAY = 10

ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_EVENT_MESHTASTIC_API_NODE = "node"
ATTR_EVENT_MESHTASTIC_API_DATA = "data"
ATTR_EVENT_MESHTASTIC_API_TELEMETRY_TYPE = "telemetry_type"
ATTR_EVENT_MESHTASTIC_API_NODE_INFO = "node_info"
ATTR_EVENT_MESHTASTIC_API_IS_NEW = "is_new"


def _without_admin_payload(packet: mesh_pb2.MeshPacket) -> mesh_pb2.MeshPacket:
    """
    Drop an admin packet's payload before it is published.

    Admin replies carry config the integration requests itself, such as the connection status with the
    Bluetooth PIN, and the packet event reaches the recorder and every listener.
    """
    if not packet.HasField("decoded") or packet.decoded.portnum != portnums_pb2.PortNum.ADMIN_APP:
        return packet
    redacted = mesh_pb2.MeshPacket()
    redacted.CopyFrom(packet)
    redacted.decoded.ClearField("payload")
    return redacted


class EventMeshtasticApiTelemetryType(StrEnum):
    DEVICE_METRICS = "device_metrics"
    LOCAL_STATS = "local_stats"
    ENVIRONMENT_METRICS = "environment_metrics"
    AIR_QUALITY_METRICS = "air_quality_metrics"
    POWER_METRICS = "power_metrics"
    HOST_METRICS = "host_metrics"


class MeshtasticApiClientError(IntegrationError):
    """Exception to indicate a general API error."""


class MeshtasticApiClientCommunicationError(
    MeshtasticApiClientError,
):
    """Exception to indicate a communication error."""


class MeshtasticApiClient:
    def __init__(
        self,
        data: Mapping[str, Any],
        hass: HomeAssistant,
        config_entry_id: str | None,
        *,
        no_nodes: bool = False,
    ) -> None:
        self._logger = LOGGER.getChild(self.__class__.__name__)
        self._connected = asyncio.Event()
        self._hass = hass
        self._config_entry_id = config_entry_id

        connection_type = data[CONF_CONNECTION_TYPE]

        connection: ClientApiConnection
        if connection_type == ConnectionType.TCP.value:
            connection = AioTcpConnection(host=data[CONF_CONNECTION_TCP_HOST], port=data[CONF_CONNECTION_TCP_PORT])
        elif connection_type == ConnectionType.BLUETOOTH.value:
            ble_address = data[CONF_CONNECTION_BLUETOOTH_ADDRESS]
            # Imported lazily: the bluetooth component is optional and may not be
            # loaded, and importing it at module scope pulls it in unconditionally.
            from homeassistant.components.bluetooth import (  # noqa: PLC0415
                async_ble_device_from_address,
            )

            # asked on every connect: an adapter or proxy change makes an earlier device stale
            connection = AioBluetoothConnection(
                ble_address=ble_address,
                ble_device_provider=lambda: async_ble_device_from_address(hass, ble_address, connectable=True),
            )
        elif connection_type == ConnectionType.SERIAL.value:
            connection = AioSerialConnection(device=data[CONF_CONNECTION_SERIAL_PORT])
        else:
            msg = f"Unsupported connection type {connection_type}"
            raise ValueError(msg)

        self._interface = AioMeshInterface(
            connection=connection, no_nodes=no_nodes, heartbeat_interval=timedelta(minutes=5)
        )
        self._packet_processor: asyncio.Task | None = None
        self._background_tasks: set[asyncio.Task] = set()
        # Nodes this gateway already knows, for the discovered event. Seeded from the
        # gateway's node DB once connect() finishes the config exchange, so the
        # initial DB dump (and a reconnect re-dump) never reports known nodes as new.
        self._seen_node_ids: set[int] = set()
        self._seen_public_keys: set[str] = set()
        self._node_discovery_seeded = False
        # (sender, packet id, text): the text matters because the protocol only
        # guarantees packet ids are unique for a few minutes, so a later distinct
        # message reusing an id must not be discarded as a replay of the first
        # value: True when first delivered as a replay (a later live copy then
        # fires flagged live_after_replay; live-live repeats keep existing behaviour)
        self._store_forward_seen: dict[tuple[int | None, int, str], bool] = {}
        # The gateway connects before the entry attaches its logbook and Mesh Chat
        # listeners, and the bus only reaches current listeners. Text events are
        # buffered until the entry says those consumers are ready, and only then
        # recorded as delivered: a replay published into the gap (or lost to a
        # failed setup) must not suppress a later resend. Clients without a
        # config entry (config flow probes) have no such consumers to wait for.
        self._text_consumers_ready = config_entry_id is None
        self._pending_text_events: list[tuple[MutableMapping[str, Any], tuple[int | None, int, str, bool] | None]] = []
        self._pending_text_keys: dict[tuple[int | None, int, str], bool] = {}
        self._store_forward_store: Store[list[list[Any]]] | None = None
        self._store_forward_dirty = False
        self._init_store_forward_store()

        add_listener = self._interface.add_packet_app_listener
        add_listener(packet_type=portnums_pb2.PortNum.NODEINFO_APP, callback=self._on_node_info, as_dict=True)
        add_listener(packet_type=portnums_pb2.PortNum.TEXT_MESSAGE_APP, callback=self._on_text_message, as_packet=True)
        add_listener(
            packet_type=portnums_pb2.PortNum.DETECTION_SENSOR_APP,
            callback=self._on_detection_sensor,
            as_packet=True,
        )
        add_listener(packet_type=portnums_pb2.PortNum.MESH_BEACON_APP, callback=self._on_mesh_beacon, as_packet=True)
        add_listener(packet_type=portnums_pb2.PortNum.TELEMETRY_APP, callback=self._on_telemetry, as_dict=True)
        add_listener(packet_type=portnums_pb2.PortNum.WAYPOINT_APP, callback=self._on_waypoint, as_packet=True)
        add_listener(packet_type=portnums_pb2.PortNum.POSITION_APP, callback=self._on_position, as_dict=True)
        add_listener(
            packet_type=portnums_pb2.PortNum.STORE_FORWARD_APP, callback=self._on_store_forward, as_packet=True
        )

    @staticmethod
    async def async_remove_store_forward_store(hass: HomeAssistant, entry_id: str) -> None:
        await Store(
            hass, STORE_FORWARD_DEDUPE_STORAGE_VERSION, f"{DOMAIN}.store_forward_seen.{entry_id}", private=True
        ).async_remove()

    def _init_store_forward_store(self) -> None:
        if self._config_entry_id:
            self._store_forward_store = Store(
                self._hass,
                STORE_FORWARD_DEDUPE_STORAGE_VERSION,
                f"{DOMAIN}.store_forward_seen.{self._config_entry_id}",
                private=True,
            )

    def _store_forward_seen_data(self) -> list[list[Any]]:
        return [
            [from_id, message_id, text, replay]
            for (from_id, message_id, text), replay in self._store_forward_seen.items()
        ]

    async def _async_load_store_forward_seen(self) -> None:
        """Restore replay suppression across client recreation / HA restarts."""
        if self._store_forward_store is None:
            return
        try:
            stored = await self._store_forward_store.async_load()
        except Exception:
            self._logger.warning("Could not load Store & Forward dedupe state; starting empty", exc_info=True)
            return
        for entry in stored or []:
            if isinstance(entry, list) and len(entry) in (3, 4):
                from_id, message_id, text = entry[:3]
                replay = bool(entry[3]) if len(entry) == 4 else False  # noqa: PLR2004
                if isinstance(message_id, int) and isinstance(text, str):
                    key = (from_id if isinstance(from_id, int) else None, message_id, text)
                    self._store_forward_seen[key] = replay
        while len(self._store_forward_seen) > STORE_FORWARD_DEDUPE_SIZE:
            del self._store_forward_seen[next(iter(self._store_forward_seen))]

    async def connect(self) -> None:
        await self._async_load_store_forward_seen()
        try:
            await asyncio.wait_for(self._interface.start(), timeout=30)
        except Exception as e:
            raise MeshtasticApiClientCommunicationError from e

        try:
            ready = await asyncio.wait_for(self._interface.connected_node_ready(), timeout=60)
            exception = None
        except Exception as e:  # noqa: BLE001
            ready = False
            exception = e

        if not ready:
            with contextlib.suppress(Exception):
                await self._interface.stop()
            if exception:
                raise MeshtasticApiClientCommunicationError from exception
            raise MeshtasticApiClientCommunicationError

        self._seed_seen_nodes()
        self._packet_processor = asyncio.create_task(self._process_meshtastic_packet())

        async def send_time() -> None:
            await asyncio.sleep(1)
            try:
                await self._interface.send_time()
                await self._interface.write_timezone_if_unset(self._hass.config.time_zone)
            except Exception:
                self._logger.debug("Send time failed", exc_info=True)

        self._add_background_task(send_time())

    async def disconnect(self) -> None:
        # buffered text was never dispatched, so it was never recorded either;
        # dropping it lets a later client still receive a resend
        self._pending_text_events = []
        self._pending_text_keys = {}
        try:
            cast("asyncio.Task[Any]", self._packet_processor).cancel()
            for task in self._background_tasks:
                task.cancel()
            await self._interface.stop()
        except Exception as e:
            raise MeshtasticApiClientCommunicationError from e
        finally:
            # flush dedupe state now the interface is stopped: the delayed save
            # alone loses entries on reload, and a stale pending save from this
            # client could overwrite the next client's state
            store = getattr(self, "_store_forward_store", None)
            if store is not None and getattr(self, "_store_forward_dirty", False):
                self._store_forward_dirty = False
                await store.async_save(self._store_forward_seen_data())

    @property
    def connection_state(self) -> ConnectionState:
        return self._interface.connection_state

    def add_connection_state_listener(self, listener: Callable[[ConnectionState], None]) -> Callable[[], None]:
        return self._interface.add_connection_state_listener(listener)

    async def _async_wait_node_ready(self) -> None:
        # The readiness event is cleared whenever the connection drops or the node re-runs its config
        # exchange, so an unbounded wait would hang setup on a radio that never comes back.
        try:
            ready = await asyncio.wait_for(self._interface.connected_node_ready(), timeout=NODE_READY_TIMEOUT)
        except TimeoutError as e:
            msg = f"Node not ready after {NODE_READY_TIMEOUT} seconds"
            raise MeshtasticApiClientError(msg) from e
        if not ready:
            # readiness was cleared again before this waiter resumed
            msg = "Node stopped being ready"
            raise MeshtasticApiClientError(msg)

    async def async_get_channels(self) -> list[Mapping[str, Any]]:
        await self._async_wait_node_ready()
        channels = self._interface.connected_node_channels()
        assert channels is not None  # noqa: S101  (iterated immediately; None raised TypeError already)
        return [self._message_to_dict(c) for c in channels]

    async def async_get_channel_ids(self) -> dict[int, str]:
        """Return the id firmware gives each channel by index: its name, else the modem preset's."""
        await self._async_wait_node_ready()
        channels = self._interface.connected_node_channels()
        assert channels is not None  # noqa: S101  (iterated immediately; None raised TypeError already)
        return {channel.index: self._interface.channel_id(channel) for channel in channels}

    async def async_get_node_local_config(self) -> dict:
        await self._async_wait_node_ready()
        local_config = self._interface.connected_node_local_config()
        assert local_config is not None  # noqa: S101  (MessageToDict dereferences it; None raised already)
        return self._message_to_dict(local_config)

    async def async_get_node_module_config(self) -> dict:
        await self._async_wait_node_ready()
        module_config = self._interface.connected_node_module_config()
        assert module_config is not None  # noqa: S101  (MessageToDict dereferences it; None raised already)
        return self._message_to_dict(module_config)

    async def async_get_own_node(self) -> Mapping[str, Any]:
        await self._async_wait_node_ready()
        return self.get_own_node()

    def get_own_node(self) -> Mapping[str, Any]:
        return self._interface.connected_node() or {}

    def get_node_info(self, node_id: int) -> MeshNode | None:
        return self._interface.find_node(node_id=node_id)

    def _sender_names(self, node_id: int | None) -> tuple[str | None, str | None]:
        """
        Return the sender's (short name, long name) from the node DB, for message events.

        Resolved here rather than taken from the listener's node argument, which is a stub with
        fabricated names for a sender the DB does not know. Unknown or unnamed senders get None,
        never an invented name.
        """
        node_info = self.get_node_info(node_id) if node_id is not None else None
        if node_info is None:
            return None, None
        short_name = node_info.short_name if isinstance(node_info.short_name, str) and node_info.short_name else None
        long_name = node_info.long_name if isinstance(node_info.long_name, str) and node_info.long_name else None
        return short_name, long_name

    async def async_get_all_nodes(self) -> Mapping[int, Mapping[str, Any]]:
        await self._async_wait_node_ready()
        return {node_id: self._transform_node_info(node_info) for node_id, node_info in self._interface.nodes().items()}

    def _transform_node_info(self, node_info: Mapping[str, Any]) -> Mapping[str, Any]:
        transformed = deepcopy(node_info)
        if "position" in transformed:
            self._modify_position(transformed["position"])

        return transformed

    async def _publish_event_text_message_out(  # noqa: PLR0913
        self,
        text: str,
        message_id: int,
        destination_id: int | str = MeshInterface.BROADCAST_ADDR,
        channel_index: int | None = None,
        *,
        reply_id: int | None = None,
        is_reaction: bool = False,
    ) -> None:
        if destination_id == MeshInterface.BROADCAST_NUM or channel_index is not None:
            to_channel = channel_index
            to_node = None
        else:
            to_channel = None
            to_node = destination_id

        gateway_id = self.get_own_node()["num"]
        from_short_name, from_long_name = self._sender_names(gateway_id)
        event_data = self._build_event_data(
            gateway_id,
            {
                "from": gateway_id,
                "from_id": f"!{gateway_id:08x}",
                "from_short_name": from_short_name,
                "from_long_name": from_long_name,
                "to": {"node": to_node, "channel": to_channel},
                "gateway": gateway_id,
                "message": text,
                "reply_id": reply_id or None,
                "is_reaction": is_reaction,
            },
        )

        event_data["message_id"] = message_id
        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TEXT_MESSAGE_OUT, event_data)

    async def send_text(  # noqa: PLR0913
        self,
        text: str,
        destination_id: int | str = MeshInterface.BROADCAST_ADDR,
        *,
        want_ack: bool = False,
        channel_index: int | None = None,
        packet_id: int | None = None,
        reply_id: int | None = None,
        is_reaction: bool = False,
    ) -> bool:
        """
        Send a text message without waiting for an acknowledgement.

        ``reply_id`` marks it as the answer to the packet with that id, ``packet_id`` (see ``new_packet_id``)
        fixes the id of the new packet.
        """

        async def _on_message_sent(packet: Packet) -> None:
            # publish event so that outgoing messages are recorded to logbook
            assert packet.mesh_packet is not None  # noqa: S101  (dereferenced next)
            await self._publish_event_text_message_out(
                text,
                packet.mesh_packet.id,
                destination_id=destination_id,
                channel_index=channel_index,
                reply_id=reply_id,
                is_reaction=is_reaction,
            )

        try:
            await asyncio.wait_for(
                self._interface.send_text_message(
                    text,
                    destination=destination_id,
                    want_ack=want_ack,
                    channel_index=channel_index,
                    packet_id=packet_id,
                    reply_id=reply_id,
                    is_reaction=is_reaction,
                    on_message_sent=_on_message_sent,
                ),
                timeout=30,
            )
        except TimeoutError:
            return False
        except Exception as e:
            raise MeshtasticApiClientError from e
        else:
            return True

    async def send_text_with_ack(  # noqa: PLR0913
        self,
        text: str,
        destination_id: int = MeshInterface.BROADCAST_NUM,
        *,
        channel_index: int | None = None,
        ack_timeout: float = 60,
        packet_id: int | None = None,
        reply_id: int | None = None,
        on_sent: Callable[[], None] | None = None,
    ) -> tuple[int | None, str | None]:
        """
        Send a text message requesting an acknowledgement.

        ``reply_id`` marks it as the answer to the packet with that id, ``packet_id`` (see ``new_packet_id``)
        fixes the id of the new packet. ``on_sent`` is called once the packet has been handed to the radio,
        before the wait for the acknowledgement.

        Returns (node id that sent the routing ack, routing error name). Both are None if no acknowledgement
        arrived before the timeout. An error name of "NONE" means the packet was acknowledged without error.
        """

        async def _on_message_sent(packet: Packet) -> None:  # noqa: ARG001
            if on_sent is not None:
                on_sent()

        try:
            ack_packet = await asyncio.wait_for(
                self._interface.send_text_message(
                    text,
                    destination=destination_id,
                    want_ack=True,
                    channel_index=channel_index,
                    packet_id=packet_id,
                    reply_id=reply_id,
                    on_message_sent=_on_message_sent,
                ),
                timeout=ack_timeout,
            )
        except TimeoutError:
            return None, None
        except Exception as e:
            raise MeshtasticApiClientError(str(e)) from e

        if ack_packet is None:
            return None, None

        routing = ack_packet.app_payload
        error_name = "NONE"
        if isinstance(routing, mesh_pb2.Routing):
            error_name = mesh_pb2.Routing.Error.Name(routing.error_reason)
        return ack_packet.from_id, error_name

    def new_packet_id(self) -> int:
        return self._interface.generate_packet_id()

    @property
    def my_info(self) -> Mapping[str, Any]:
        my_info = self._interface.connected_node_info()
        return MessageToDict(my_info) if my_info is not None else {}

    @property
    def node_count(self) -> int:
        return len(self._interface.nodes())

    @property
    def metadata(self) -> Mapping[str, Any]:
        metadata = self._interface.connected_node_metadata()
        return MessageToDict(metadata) if metadata is not None else {}

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.disconnect()

    def _build_event_data(self, node_id: int, data: Mapping[str, Any]) -> MutableMapping[str, Any]:
        return {
            ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID: self._config_entry_id,
            ATTR_EVENT_MESHTASTIC_API_NODE: node_id,
            ATTR_EVENT_MESHTASTIC_API_DATA: data,
        }

    def _seed_seen_nodes(self) -> None:
        """Mark every node in the gateway's DB as known; only later arrivals are new."""
        nodes = self._interface.nodes()
        self._seen_node_ids.update(nodes)
        self._seen_public_keys.update(key for node in nodes.values() if (key := node_public_key(node)))
        self._node_discovery_seeded = True

    async def _on_node_info(self, node: MeshNode, info: dict[str, Any]) -> None:
        # Before seeding, announcements are the gateway's initial DB dump, not
        # discoveries. Afterwards a node id never seen by this gateway is new,
        # exactly once: it joins the seen set before either event fires. A known
        # public key announcing at its canonical number is a firmware 2.8
        # renumber of a seen node, not a discovery, and the gateway itself is
        # never new to itself.
        public_key = node_public_key(info)
        my_info = self._interface.connected_node_info()
        renumbered = (
            public_key is not None
            and public_key in self._seen_public_keys
            and canonical_node_num(public_key) == node.id
        )
        is_new = (
            self._node_discovery_seeded
            and node.id not in self._seen_node_ids
            and not renumbered
            and (my_info is None or node.id != my_info.my_node_num)
        )
        self._seen_node_ids.add(node.id)
        if public_key:
            self._seen_public_keys.add(public_key)

        event_data = self._build_event_data(node.id, info)
        event_data[ATTR_EVENT_MESHTASTIC_API_IS_NEW] = is_new
        position = event_data.get(ATTR_EVENT_MESHTASTIC_API_DATA, {}).get("position", {})
        if position:
            self._modify_position(position)

        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_NODE_UPDATED, event_data)
        if is_new:
            self._hass.bus.async_fire(EVENT_MESHTASTIC_API_NODE_DISCOVERED, dict(event_data))

    async def _on_text_message(self, node: MeshNode, packet: Packet) -> None:
        if packet.to_id == MeshInterface.BROADCAST_NUM:
            to_channel = packet.channel_index
            to_node = None
        else:
            to_channel = None
            to_node = packet.to_id
        assert packet.mesh_packet is not None  # noqa: S101  (dereferenced next)
        # A live copy arriving after its Store & Forward replay is the same
        # message for history consumers, but it is still the live occurrence:
        # device triggers and live-only automations rejected the replay, so
        # swallowing this copy would take away the one event they act on.
        # Fire it flagged live_after_replay; logbook skips its log entry and
        # Mesh Chat deduplicates it against the replay already in history.
        live_after_replay = bool(
            packet.mesh_packet.id
            and self._already_delivered(packet.from_id, packet.mesh_packet.id, packet.app_payload, replay_only=True)
        )
        self._fire_text_message(
            node,
            packet,
            packet.app_payload,
            to_node=to_node,
            to_channel=to_channel,
            live_after_replay=live_after_replay,
            remember=(
                (packet.from_id, packet.mesh_packet.id, packet.app_payload, False) if packet.mesh_packet.id else None
            ),
        )

    async def _on_store_forward(self, node: MeshNode, packet: Packet) -> None:
        """
        Re-emit a Store & Forward replay as the text message it originally was.

        The server wraps each replayed message in a STORE_FORWARD_APP packet instead of
        resending it as TEXT_MESSAGE_APP, so without this the replay is dropped. The
        mesh packet keeps the original sender, packet id, channel and rx_time, but is
        addressed to the requesting gateway even for an original broadcast; the
        RequestResponse value says which it was. Other values (heartbeat, history and
        stats replies) carry no message and are ignored.
        """
        store_forward = packet.app_payload
        if not isinstance(store_forward, storeforward_pb2.StoreAndForward):
            return
        rr = store_forward.rr
        if rr not in (
            storeforward_pb2.StoreAndForward.ROUTER_TEXT_DIRECT,
            storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST,
        ):
            _LOGGER.debug("Ignoring Store & Forward packet with rr=%s", rr)
            return
        if store_forward.WhichOneof("variant") != "text":
            return
        try:
            message = store_forward.text.decode()
        except UnicodeDecodeError:
            _LOGGER.debug("Store & Forward replay is not valid UTF-8 text")
            return

        assert packet.mesh_packet is not None  # noqa: S101  (dereferenced below)
        # A replay envelope is addressed to the requesting gateway, even for an
        # original broadcast. A direct replay addressed elsewhere is not this
        # gateway's history: promoting it would publish its text here and log
        # it against this gateway's direct-message entity. (A broadcast replay
        # may also arrive under the broadcast address.) Off-target replays are
        # dropped unrecorded, so a correctly addressed copy can still deliver.
        gateway_id = self.get_own_node().get("num")
        if packet.to_id != gateway_id and not (
            rr == storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST and packet.to_id == MeshInterface.BROADCAST_NUM
        ):
            _LOGGER.debug("Ignoring Store & Forward replay addressed to %s, not this gateway", packet.to_id)
            return
        original_id = store_forward.original_id or packet.mesh_packet.id
        if original_id and self._already_delivered(packet.from_id, original_id, message):
            _LOGGER.debug("Ignoring repeated Store & Forward replay of packet %s", original_id)
            return

        if rr == storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST:
            to_node, to_channel = None, packet.channel_index
        else:
            to_node, to_channel = packet.to_id, None
        self._fire_text_message(
            node,
            packet,
            message,
            to_node=to_node,
            to_channel=to_channel,
            store_forward=True,
            original_id=original_id or None,
            remember=(packet.from_id, original_id, message, True) if original_id else None,
        )

    def _already_delivered(
        self, from_id: int | None, message_id: int, message: str, *, replay_only: bool = False
    ) -> bool:
        digest = hashlib.sha256(message.encode()).hexdigest()
        key = (from_id, message_id, digest)
        delivered_as_replay = self._store_forward_seen.get(key)
        if delivered_as_replay is None:
            # still buffered for startup consumers: delivered in effect, so a
            # repeat in the gap is the same message, not a second one
            delivered_as_replay = getattr(self, "_pending_text_keys", {}).get(key)
        return delivered_as_replay is not None and (delivered_as_replay or not replay_only)

    def mark_text_consumers_ready(self) -> None:
        """Dispatch text buffered during entry setup, recording delivery only now."""
        self._text_consumers_ready = True
        pending = getattr(self, "_pending_text_events", [])
        self._pending_text_events = []
        for event_data, remember in pending:
            self._dispatch_text_message(event_data, remember)

    def _dispatch_text_message(
        self,
        event_data: MutableMapping[str, Any],
        remember: tuple[int | None, int, str, bool] | None,
    ) -> None:
        if remember is not None:
            from_id, message_id, message, _replay = remember
            digest = hashlib.sha256(message.encode()).hexdigest()
            getattr(self, "_pending_text_keys", {}).pop((from_id, message_id, digest), None)
        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TEXT_MESSAGE, event_data)
        if remember is not None:
            self._remember_text_message(*remember[:3], replay=remember[3])

    def _remember_text_message(self, from_id: int | None, message_id: int, message: str, *, replay: bool) -> None:
        # only the digest is kept, so persisted dedupe state holds no message text
        key = (from_id, message_id, hashlib.sha256(message.encode()).hexdigest())
        # first delivery wins: a live repeat must not erase that a replay came first
        if key not in self._store_forward_seen:
            self._store_forward_seen[key] = replay
        else:
            self._store_forward_seen[key] = self._store_forward_seen.pop(key)
        while len(self._store_forward_seen) > STORE_FORWARD_DEDUPE_SIZE:
            del self._store_forward_seen[next(iter(self._store_forward_seen))]
        self._store_forward_dirty = True
        store = getattr(self, "_store_forward_store", None)
        if store is not None:
            store.async_delay_save(self._store_forward_seen_data, STORE_FORWARD_DEDUPE_SAVE_DELAY)

    def _fire_text_message(  # noqa: PLR0913
        self,
        node: MeshNode,
        packet: Packet,
        message: str,
        *,
        to_node: int | None,
        to_channel: int | None,
        store_forward: bool = False,
        original_id: int | None = None,
        live_after_replay: bool = False,
        remember: tuple[int | None, int, str, bool] | None = None,
    ) -> None:
        assert packet.mesh_packet is not None  # noqa: S101  (dereferenced below)
        from_short_name, from_long_name = self._sender_names(packet.from_id)
        event_data = self._build_event_data(
            node.id,
            {
                "from": packet.from_id,
                "from_id": f"!{packet.from_id:08x}" if packet.from_id is not None else None,
                "from_short_name": from_short_name,
                "from_long_name": from_long_name,
                "to": {"node": to_node, "channel": to_channel},
                "gateway": self.get_own_node()["num"],
                "message": message,
                # hop_start is 0 on packets from firmware too old to set it, so the hop count is unknown
                "hops_away": (
                    packet.mesh_packet.hop_start - packet.mesh_packet.hop_limit
                    if packet.mesh_packet.hop_start
                    else None
                ),
                "hop_start": packet.mesh_packet.hop_start,
                "hop_limit": packet.mesh_packet.hop_limit,
                "rx_snr": packet.mesh_packet.rx_snr,
                "rx_rssi": packet.mesh_packet.rx_rssi,
                # a replay's header rx_time is when the gateway received the replay,
                # not the original message (the original time is not transmitted),
                # so report it as unknown rather than as the original time
                "rx_time": None if store_forward else getattr(packet.mesh_packet, "rx_time", None) or None,
                "via_mqtt": packet.mesh_packet.via_mqtt,
                "xeddsa_signed": packet.mesh_packet.xeddsa_signed,
                # 0 means not a reply; emoji is a flag marking the text as a reaction to reply_id
                "reply_id": packet.mesh_packet.decoded.reply_id or None,
                "is_reaction": bool(packet.mesh_packet.decoded.emoji),
                # a Store & Forward replay of a message the gateway missed;
                # original_id is its original packet id
                "store_forward": store_forward,
                "original_id": original_id,
                # the live copy of a message already delivered as a replay:
                # live for automations, already in history for chat/logbook
                "live_after_replay": live_after_replay,
            },
        )

        # a replay's identity is the original message: current firmware sends it under a
        # fresh header id with the original in original_id, older routers keep the
        # original as the header id and leave original_id unset
        event_data["message_id"] = original_id or packet.mesh_packet.id
        if not getattr(self, "_text_consumers_ready", True):
            if not hasattr(self, "_pending_text_events"):
                self._pending_text_events = []
                self._pending_text_keys = {}
            if remember is not None:
                from_id, message_id, message, replay = remember
                digest = hashlib.sha256(message.encode()).hexdigest()
                self._pending_text_keys.setdefault((from_id, message_id, digest), replay)
            self._pending_text_events.append((event_data, remember))
            while len(self._pending_text_events) > TEXT_EVENT_BUFFER_SIZE:
                _dropped, dropped_remember = self._pending_text_events.pop(0)
                if dropped_remember is not None:
                    from_id, message_id, message, _replay = dropped_remember
                    digest = hashlib.sha256(message.encode()).hexdigest()
                    key = (from_id, message_id, digest)
                    # a replay and its live copy share a key; only forget it
                    # once no buffered copy remains, or a third copy in the
                    # gap would be delivered as a new message
                    if not any(
                        pending_remember is not None
                        and pending_remember[:2] == (from_id, message_id)
                        and hashlib.sha256(pending_remember[2].encode()).hexdigest() == digest
                        for _event, pending_remember in self._pending_text_events
                    ):
                        self._pending_text_keys.pop(key, None)
            return
        self._dispatch_text_message(event_data, remember)

    async def _on_detection_sensor(self, node: MeshNode, packet: Packet) -> None:
        if packet.to_id == MeshInterface.BROADCAST_NUM:
            to_channel = packet.channel_index
            to_node = None
        else:
            to_channel = None
            to_node = packet.to_id

        event_data = self._build_event_data(
            node.id,
            {
                "from": packet.from_id,
                "to": {"node": to_node, "channel": to_channel},
                "gateway": self.get_own_node()["num"],
                "message": packet.app_payload,
            },
        )

        assert packet.mesh_packet is not None  # noqa: S101  (dereferenced next)
        event_data["message_id"] = packet.mesh_packet.id
        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_DETECTION_SENSOR, event_data)

    async def _on_waypoint(self, node: MeshNode, packet: Packet) -> None:
        waypoint = self._message_to_dict(packet.app_payload)
        self._modify_position(waypoint)

        if packet.to_id == MeshInterface.BROADCAST_NUM:
            to_channel = packet.channel_index
            to_node = None
        else:
            to_channel = None
            to_node = packet.to_id

        event_data = self._build_event_data(
            node.id,
            {
                "from": packet.from_id,
                "to": {"node": to_node, "channel": to_channel},
                "gateway": self.get_own_node()["num"],
                "waypoint": waypoint,
            },
        )

        assert packet.mesh_packet is not None  # noqa: S101  (dereferenced next)
        event_data["message_id"] = packet.mesh_packet.id
        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_WAYPOINT, event_data)

    async def _on_mesh_beacon(self, node: MeshNode, packet: Packet) -> None:
        if packet.to_id == MeshInterface.BROADCAST_NUM:
            to_channel = packet.channel_index
            to_node = None
        else:
            to_channel = None
            to_node = packet.to_id

        assert packet.mesh_packet is not None  # noqa: S101  (dereferenced below)
        event_data = self._build_event_data(
            node.id,
            {
                "from": packet.from_id,
                "to": {"node": to_node, "channel": to_channel},
                "gateway": self.get_own_node()["num"],
                "beacon": self._message_to_dict(packet.app_payload),
                "hop_start": packet.mesh_packet.hop_start,
                "hop_limit": packet.mesh_packet.hop_limit,
                "rx_snr": packet.mesh_packet.rx_snr,
                "rx_rssi": packet.mesh_packet.rx_rssi,
            },
        )

        event_data["message_id"] = packet.mesh_packet.id
        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_MESH_BEACON, event_data)

    async def _on_telemetry(self, node: MeshNode, telemetry: dict[str, Any]) -> None:
        device_metrics = telemetry.get("deviceMetrics")
        local_stats = telemetry.get("localStats")
        environment_metrics = telemetry.get("environmentMetrics")
        air_quality_metrics = telemetry.get("airQualityMetrics")
        power_metrics = telemetry.get("powerMetrics")
        host_metrics = telemetry.get("hostMetrics")

        node_info = {"name": node.long_name}
        if device_metrics:
            event_data = self._build_event_data(node.id, device_metrics)
            event_data[ATTR_EVENT_MESHTASTIC_API_NODE_INFO] = node_info
            event_data[ATTR_EVENT_MESHTASTIC_API_TELEMETRY_TYPE] = EventMeshtasticApiTelemetryType.DEVICE_METRICS
            self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TELEMETRY, event_data)

        if local_stats:
            event_data = self._build_event_data(node.id, local_stats)
            event_data[ATTR_EVENT_MESHTASTIC_API_NODE_INFO] = node_info
            event_data[ATTR_EVENT_MESHTASTIC_API_TELEMETRY_TYPE] = EventMeshtasticApiTelemetryType.LOCAL_STATS
            self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TELEMETRY, event_data)

        if environment_metrics is not None:
            event_data = self._build_event_data(node.id, environment_metrics)
            event_data[ATTR_EVENT_MESHTASTIC_API_NODE_INFO] = node_info
            event_data[ATTR_EVENT_MESHTASTIC_API_TELEMETRY_TYPE] = EventMeshtasticApiTelemetryType.ENVIRONMENT_METRICS
            self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TELEMETRY, event_data)

        if air_quality_metrics:
            event_data = self._build_event_data(node.id, air_quality_metrics)
            event_data[ATTR_EVENT_MESHTASTIC_API_NODE_INFO] = node_info
            event_data[ATTR_EVENT_MESHTASTIC_API_TELEMETRY_TYPE] = EventMeshtasticApiTelemetryType.AIR_QUALITY_METRICS
            self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TELEMETRY, event_data)

        if power_metrics:
            event_data = self._build_event_data(node.id, power_metrics)
            event_data[ATTR_EVENT_MESHTASTIC_API_NODE_INFO] = node_info
            event_data[ATTR_EVENT_MESHTASTIC_API_TELEMETRY_TYPE] = EventMeshtasticApiTelemetryType.POWER_METRICS
            self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TELEMETRY, event_data)

        if host_metrics:
            event_data = self._build_event_data(node.id, host_metrics)
            event_data[ATTR_EVENT_MESHTASTIC_API_NODE_INFO] = node_info
            event_data[ATTR_EVENT_MESHTASTIC_API_TELEMETRY_TYPE] = EventMeshtasticApiTelemetryType.HOST_METRICS
            self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TELEMETRY, event_data)

    async def _on_position(self, node: MeshNode, position: dict[str, Any]) -> None:
        self._modify_position(position)

        event_data = self._build_event_data(node.id, position)
        node_info = {"name": node.long_name}
        event_data[ATTR_EVENT_MESHTASTIC_API_NODE_INFO] = node_info
        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_POSITION, event_data)

    def _modify_position(self, position: dict[str, Any]) -> None:
        if "latitudeI" in position:
            position["latitude"] = float(position["latitudeI"] * 10**-7)
        if "longitudeI" in position:
            position["longitude"] = float(position["longitudeI"] * 10**-7)

    async def _process_meshtastic_packet(self) -> None:
        async for packet in self._interface.packet_stream():
            try:
                packet_clone = google.protobuf.json_format.MessageToDict(_without_admin_payload(packet))
                node_id = packet_clone["from"]
                self._hass.bus.async_fire(EVENT_MESHTASTIC_API_PACKET, self._build_event_data(node_id, packet_clone))
            except Exception:
                self._logger.warning("Failed to process packet %s", packet.id, exc_info=True)

    def _add_background_task(self, coro: Coroutine[Any, Any, None], name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _message_to_dict(self, message: Message) -> dict[str, Any]:
        try:
            return MessageToDict(message, always_print_fields_with_no_presence=True)
        except TypeError:
            # older protobuf version; the stubs omit its keyword, hence the ignore
            return MessageToDict(message, including_default_value_fields=True)  # type: ignore[call-arg]

    async def request_telemetry(self, node: int, telemetry_type: TelemetryType) -> Mapping[str, Any]:
        try:
            response = await self._interface.request_telemetry(node, telemetry_type=telemetry_type)
            return self._message_to_dict(response)
        except MeshRoutingError as e:
            raise MeshtasticApiClientError(
                translation_domain=DOMAIN,
                translation_key="no_telemetry_response",
                translation_placeholders={"telemetry_type": str(telemetry_type)},
            ) from e
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    async def request_position(self, node: int) -> Mapping[str, Any]:
        try:
            response = await self._interface.request_position(node)
            return self._message_to_dict(response)
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    async def request_traceroute(self, node: int) -> Mapping[str, Any]:
        try:
            response = await self._interface.request_traceroute(node)
            return self._message_to_dict(response)
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    @staticmethod
    def _request_failed(error: MeshtasticError) -> MeshtasticApiClientError:
        return MeshtasticApiClientError(
            translation_domain=DOMAIN,
            translation_key="request_failed",
            translation_placeholders={"error": str(error)},
        )

    async def async_set_favorite(self, node: int, *, favorite: bool) -> None:
        """Star or unstar a node in the gateway's node database."""
        try:
            await self._interface.set_favorite_node(node, favorite=favorite)
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    async def async_write_channel(  # noqa: PLR0913
        self,
        index: int,
        *,
        role: str,
        name: str,
        psk: bytes,
        uplink_enabled: bool,
        downlink_enabled: bool,
        position_precision: int,
    ) -> Mapping[str, Any]:
        """Write a channel to the gateway and return the channel as the gateway stored it."""
        channel = channel_pb2.Channel(index=index, role=channel_pb2.Channel.Role.Value(role))
        channel.settings.name = name
        channel.settings.psk = psk
        channel.settings.uplink_enabled = uplink_enabled
        channel.settings.downlink_enabled = downlink_enabled
        channel.settings.module_settings.position_precision = position_precision
        try:
            await self._interface.write_channel(channel)
        except MeshtasticError as e:
            raise self._request_failed(e) from e
        try:
            stored = await self._interface.request_channel(index)
        except MeshtasticError:
            self._logger.debug("Could not read channel %s back after writing it", index, exc_info=True)
            stored = channel
        return self._message_to_dict(stored)

    def channel_url(self, indexes: Iterable[int] | None = None, *, add: bool = False) -> str | None:
        """
        Build a meshtastic.org channel URL (the one the apps show as QR code).

        ``indexes`` limits the URL to those channels; ``add`` marks it as "add these channels" instead of
        "replace all channels" for the app that scans it. None if no enabled channel matches.
        """
        channel_set = apponly_pb2.ChannelSet()
        for channel in self._interface.connected_node_channels() or []:
            if channel.role == channel_pb2.Channel.Role.DISABLED:
                continue
            if indexes is not None and channel.index not in indexes:
                continue
            channel_set.settings.append(channel.settings)
        if not channel_set.settings:
            return None
        local_config = self._interface.connected_node_local_config()
        if local_config is not None:
            channel_set.lora_config.CopyFrom(local_config.lora)
        encoded = base64.urlsafe_b64encode(channel_set.SerializeToString()).decode("ascii").rstrip("=")
        return f"https://meshtastic.org/e/{'?add=true' if add else ''}#{encoded}"
