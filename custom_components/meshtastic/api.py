# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
# SPDX-FileCopyrightText: 2025 Ovidiu D. Nițan @ov1d1u
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import secrets
from copy import deepcopy
from datetime import timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Self, cast

import google
from google.protobuf.json_format import MessageToDict
from homeassistant.exceptions import IntegrationError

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
from .aiomeshtastic.const import TEXT_MESSAGE_INTERVAL
from .aiomeshtastic.errors import MeshGatewayIdentityError, MeshRoutingError, MeshtasticError
from .aiomeshtastic.protobuf import (
    apponly_pb2,
    channel_pb2,
    config_pb2,
    mesh_pb2,
    portnums_pb2,
    storeforward_pb2,
)
from .const import (
    CHAT_ACK_TIMEOUT,
    CONF_CONNECTION_BLUETOOTH_ADDRESS,
    CONF_CONNECTION_BLUETOOTH_PIN,
    CONF_CONNECTION_SERIAL_PORT,
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    DOMAIN,
    LOGGER,
    SEND_TEXT_TIMEOUT,
    ConnectionType,
)
from .field_metadata import enum_choices
from .renumber import canonical_node_num, node_public_key

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, MutableMapping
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

# How many messages to remember for Store & Forward deduplication. A server
# replays from its last-request index, but a repeated request can resend the same
# history; the original packet id identifies a replayed message. In memory only:
# a restart or entry reload forgets, so a replay after one can fire again (flagged).
STORE_FORWARD_DEDUPE_SIZE = 4096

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


class MeshtasticApiNoAckError(MeshtasticApiClientError):
    """A message was handed to the radio, but the requested acknowledgement did not come."""

    def __init__(self, error: str) -> None:
        super().__init__(
            translation_domain=DOMAIN, translation_key="not_acknowledged", translation_placeholders={"error": error}
        )


class MeshtasticApiClientIdentityError(MeshtasticApiClientError):
    """The endpoint serves a different radio than the entry was set up for."""


def _node_num(destination: int | str | None) -> int:
    if isinstance(destination, str) and destination.startswith("!"):
        return int(destination[1:], 16)
    return destination if isinstance(destination, int) else MeshInterface.BROADCAST_NUM


class MeshtasticApiClient:
    _texts_waiting = 0

    def __init__(  # noqa: PLR0913
        self,
        data: Mapping[str, Any],
        hass: HomeAssistant,
        config_entry_id: str | None,
        *,
        no_nodes: bool = False,
        expected_gateway_public_key: str | None = None,
        expected_gateway_node_num: int | None = None,
        gateway_identity_conflicted: bool = False,
        on_gateway_key_learned: Callable[[str], None] | None = None,
        on_gateway_identity_pinned: Callable[[int, str | None], None] | None = None,
        replace_bluetooth_bond: bool = False,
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
                pin=data.get(CONF_CONNECTION_BLUETOOTH_PIN),
                replace_bond=replace_bluetooth_bond,
            )
        elif connection_type == ConnectionType.SERIAL.value:
            connection = AioSerialConnection(device=data[CONF_CONNECTION_SERIAL_PORT])
        else:
            msg = f"Unsupported connection type {connection_type}"
            raise ValueError(msg)

        self._interface = AioMeshInterface(
            connection=connection,
            no_nodes=no_nodes,
            heartbeat_interval=timedelta(minutes=5),
            expected_gateway_public_key=expected_gateway_public_key,
            expected_gateway_node_num=expected_gateway_node_num,
            gateway_identity_conflicted=gateway_identity_conflicted,
            on_gateway_key_learned=on_gateway_key_learned,
            on_gateway_identity_pinned=on_gateway_identity_pinned,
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
        # value: True when first delivered as a replay, so a later live copy of
        # the same message is not fired again (live-live repeats keep existing behaviour)
        self._store_forward_seen: dict[tuple[int | None, int, str], bool] = {}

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

    async def connect(self) -> None:
        try:
            await asyncio.wait_for(self._interface.start(), timeout=30)
        except MeshGatewayIdentityError as e:
            raise MeshtasticApiClientIdentityError from e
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
            if self.identity_refused:
                raise MeshtasticApiClientIdentityError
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
        try:
            cast("asyncio.Task[Any]", self._packet_processor).cancel()
            for task in self._background_tasks:
                task.cancel()
            await self._interface.stop()
        except Exception as e:
            raise MeshtasticApiClientCommunicationError from e

    @property
    def connection_state(self) -> ConnectionState:
        return self._interface.connection_state

    @property
    def identity_refused(self) -> bool:
        return self._interface.identity_refused

    def add_connection_state_listener(self, listener: Callable[[ConnectionState], None]) -> Callable[[], None]:
        return self._interface.add_connection_state_listener(listener)

    @property
    def gateway_identity_version(self) -> int:
        return self._interface.gateway_identity_version

    @property
    def expected_gateway_identity(self) -> tuple[int | None, str | None]:
        return self._interface.expected_gateway_identity

    def confirm_gateway_identity(self, node_num: int, public_key: str | None) -> None:
        """Adopt the gateway identity entry setup proved and persisted."""
        self._interface.confirm_gateway_identity(node_num, public_key)

    async def _async_wait_node_ready(self) -> None:
        # The readiness event is cleared whenever the connection drops or the node re-runs its config
        # exchange, so an unbounded wait would hang setup on a radio that never comes back.
        try:
            ready = await asyncio.wait_for(self._interface.connected_node_ready(), timeout=NODE_READY_TIMEOUT)
        except TimeoutError as e:
            msg = f"Node not ready after {NODE_READY_TIMEOUT} seconds"
            raise MeshtasticApiClientError(msg) from e
        if not ready:
            if self.identity_refused:
                raise MeshtasticApiClientIdentityError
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

    def get_channels(self) -> tuple[list[Mapping[str, Any]], dict[int, str]] | None:
        """Return the channels and the id firmware gives each, or None while the gateway is not ready."""
        channels = self._interface.connected_node_channels()
        if channels is None:
            return None
        return (
            [self._message_to_dict(channel) for channel in channels],
            {channel.index: self._interface.channel_id(channel) for channel in channels},
        )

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

    def get_nodes_view(self) -> Mapping[int, Mapping[str, Any]]:
        """
        Read-only view of every node in the gateway's node DB, selected or not, without copying it.

        For a caller that only reads a few fields on every update: unlike ``async_get_all_nodes``
        there is no deepcopy of the whole DB and no position transform. The outer mapping snapshots
        which nodes exist and each node is a read-only proxy over the live DB entry, so consume the
        view immediately and do not mutate nested values. Call this from the event loop: the DB
        only changes in async interface code there, so a synchronous scan cannot see it change
        half-way through.
        """
        return MappingProxyType(
            {node_id: MappingProxyType(node_info) for node_id, node_info in self._interface.nodes().items()}
        )

    def get_node_view(self, node_id: int) -> Mapping[str, Any]:
        """Return one node of ``get_nodes_view`` without going through the others; empty if the node is not known."""
        return MappingProxyType(self._interface.nodes().get(node_id, {}))

    def get_peer_reading_owners(self) -> Mapping[int, str]:
        """Return the last known key that supplied each peer's retained readings, by node number."""
        return self._interface.peer_reading_owners()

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
        destination_id: int = MeshInterface.BROADCAST_NUM,
        channel_index: int = 0,
        *,
        reply_id: int | None = None,
        is_reaction: bool = False,
    ) -> None:
        to_channel: int | None
        to_node: int | None
        if destination_id == MeshInterface.BROADCAST_NUM:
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

    async def _send_text_message(
        self,
        timeout: float,  # noqa: ASYNC109
        text: str,
        *,
        ack_timeout: float | None = None,
        on_message_sent: Callable[[Packet], Awaitable[None]],
        **kwargs: Any,
    ) -> Packet | None:
        """
        Send a text, with time on top of ``timeout`` for the turns of the texts waiting before it.

        Once the text is sent, ``ack_timeout`` starts for the acknowledgement; by default it is ``timeout`` again.
        """
        limit = asyncio.timeout(timeout + self._texts_waiting * TEXT_MESSAGE_INTERVAL)
        self._texts_waiting += 1
        waiting = True

        def stop_waiting() -> None:
            nonlocal waiting
            if waiting:
                waiting = False
                self._texts_waiting -= 1

        async def _on_message_sent(packet: Packet) -> None:
            stop_waiting()
            if not limit.expired():
                limit.reschedule(asyncio.get_running_loop().time() + (timeout if ack_timeout is None else ack_timeout))
            await on_message_sent(packet)

        try:
            async with limit:
                return await self._interface.send_text_message(text, on_message_sent=_on_message_sent, **kwargs)
        finally:
            stop_waiting()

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
        accept_repeat: bool = False,
        hop_limit: int | None = None,
    ) -> bool:
        """
        Send a text message, and with ``want_ack`` wait for its acknowledgement.

        ``reply_id`` marks it as the answer to the packet with that id, ``packet_id`` (see ``new_packet_id``)
        fixes the id of the new packet.

        A direct message has to be acknowledged by its recipient, unless ``accept_repeat`` says that it is enough
        when another node repeats it, as for a channel message.

        Returns False when the radio did not take the message in time. Raises MeshtasticApiNoAckError when the
        requested acknowledgement did not come or reports an error. A message that the radio may have taken counts
        as sent.
        """
        if packet_id is None:
            packet_id = self.new_packet_id()
        handed_over = False
        is_repeated = False

        async def _on_message_sent(packet: Packet) -> None:
            nonlocal handed_over
            handed_over = True
            # publish event so that outgoing messages are recorded to logbook
            assert packet.mesh_packet is not None  # noqa: S101  (dereferenced next)
            await self._publish_event_text_message_out(
                text,
                packet.mesh_packet.id,
                destination_id=packet.mesh_packet.to,
                channel_index=packet.mesh_packet.channel,
                reply_id=reply_id,
                is_reaction=is_reaction,
            )

        async def _on_ack(_: Packet[mesh_pb2.Routing]) -> None:
            nonlocal is_repeated
            is_repeated = True

        try:
            ack_packet = await self._send_text_message(
                SEND_TEXT_TIMEOUT,
                text,
                ack_timeout=CHAT_ACK_TIMEOUT,
                destination=destination_id,
                want_ack=want_ack,
                channel_index=channel_index,
                packet_id=packet_id,
                reply_id=reply_id,
                is_reaction=is_reaction,
                hop_limit=hop_limit,
                on_message_sent=_on_message_sent,
                on_ack=_on_ack,
                ack_from_recipient=not accept_repeat,
            )
        except TimeoutError as e:
            is_sent = handed_over or self.is_write_interrupted(packet_id)
            if is_sent and not handed_over and self.get_own_node():
                await self._publish_event_text_message_out(
                    text,
                    packet_id,
                    destination_id=_node_num(destination_id),
                    channel_index=channel_index or 0,
                    reply_id=reply_id,
                    is_reaction=is_reaction,
                )
            if is_sent and want_ack:
                msg = (
                    "another node repeated it, but the recipient did not confirm it "
                    f"within {CHAT_ACK_TIMEOUT} seconds. It may still have arrived"
                    if is_repeated
                    else f"nothing arrived within {CHAT_ACK_TIMEOUT if handed_over else SEND_TEXT_TIMEOUT} seconds"
                )
                raise MeshtasticApiNoAckError(msg) from e
            return is_sent
        except Exception as e:
            if handed_over:
                msg = "the connection to the radio ended"
                raise MeshtasticApiNoAckError(msg) from e
            raise MeshtasticApiClientError from e

        if want_ack:
            if ack_packet is None:
                msg = "the connection to the radio ended"
                raise MeshtasticApiNoAckError(msg)
            routing = ack_packet.app_payload
            if isinstance(routing, mesh_pb2.Routing) and routing.error_reason != mesh_pb2.Routing.Error.NONE:
                raise MeshtasticApiNoAckError(str(MeshRoutingError(routing.error_reason)))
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
        hop_limit: int | None = None,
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
            ack_packet = await self._send_text_message(
                ack_timeout,
                text,
                destination=destination_id,
                want_ack=True,
                channel_index=channel_index,
                packet_id=packet_id,
                reply_id=reply_id,
                hop_limit=hop_limit,
                on_message_sent=_on_message_sent,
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

    def is_write_interrupted(self, packet_id: int) -> bool:
        """Say whether sending this packet was cancelled while the radio took it, so the radio may have it."""
        return self._interface.is_write_interrupted(packet_id)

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
        # message already delivered flagged store_forward; firing it again
        # would deliver one message twice.
        if packet.mesh_packet.id and self._already_delivered(
            packet.from_id, packet.mesh_packet.id, packet.app_payload, replay_only=True
        ):
            _LOGGER.debug("Ignoring live copy of packet %s already delivered as a replay", packet.mesh_packet.id)
            return
        self._fire_text_message(
            node,
            packet,
            packet.app_payload,
            to_node=to_node,
            to_channel=to_channel,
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
            message_id=original_id or None,
            remember=(packet.from_id, original_id, message, True) if original_id else None,
        )

    def _already_delivered(
        self, from_id: int | None, message_id: int, message: str, *, replay_only: bool = False
    ) -> bool:
        digest = hashlib.sha256(message.encode()).hexdigest()
        delivered_as_replay = self._store_forward_seen.get((from_id, message_id, digest))
        return delivered_as_replay is not None and (delivered_as_replay or not replay_only)

    def _remember_text_message(self, from_id: int | None, message_id: int, message: str, *, replay: bool) -> None:
        # in memory only, and only the digest is kept, not the message text
        key = (from_id, message_id, hashlib.sha256(message.encode()).hexdigest())
        # first delivery wins: a live repeat must not erase that a replay came first
        if key not in self._store_forward_seen:
            self._store_forward_seen[key] = replay
        else:
            self._store_forward_seen[key] = self._store_forward_seen.pop(key)
        while len(self._store_forward_seen) > STORE_FORWARD_DEDUPE_SIZE:
            del self._store_forward_seen[next(iter(self._store_forward_seen))]

    def _fire_text_message(  # noqa: PLR0913
        self,
        node: MeshNode,
        packet: Packet,
        message: str,
        *,
        to_node: int | None,
        to_channel: int | None,
        store_forward: bool = False,
        message_id: int | None = None,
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
                "via_mqtt": packet.mesh_packet.via_mqtt,
                "xeddsa_signed": packet.mesh_packet.xeddsa_signed,
                # 0 means not a reply; emoji is a flag marking the text as a reaction to reply_id
                "reply_id": packet.mesh_packet.decoded.reply_id or None,
                "is_reaction": bool(packet.mesh_packet.decoded.emoji),
                # true for a Store & Forward replay of a message the gateway missed
                "store_forward": store_forward,
            },
        )

        # a replay's identity is the original message: current firmware sends it under a
        # fresh header id with the original in original_id, older routers keep the
        # original as the header id and leave original_id unset
        event_data["message_id"] = message_id or packet.mesh_packet.id
        self._hass.bus.async_fire(EVENT_MESHTASTIC_API_TEXT_MESSAGE, event_data)
        if remember is not None:
            self._remember_text_message(*remember[:3], replay=remember[3])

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

    async def async_set_ignored(self, node: int, *, ignored: bool) -> None:
        """Let the gateway ignore a node, or stop ignoring it."""
        try:
            await self._interface.set_ignored_node(node, ignored=ignored)
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    @property
    def max_long_name_bytes(self) -> int:
        return self._interface.max_long_name_bytes()

    async def async_set_names(self, *, long_name: str | None = None, short_name: str | None = None) -> None:
        """Rename the gateway's node; a name left out stays."""
        try:
            await self._interface.write_names(long_name=long_name, short_name=short_name)
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    async def async_set_role(self, role: str) -> None:
        """Change the role of the gateway's node, given by its enum name."""
        try:
            await self._interface.write_role(config_pb2.Config.DeviceConfig.Role.Value(role))
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    @property
    def may_be_renumbered(self) -> bool:
        """Whether the gateway's node can have another number by now, so its connection has to be set up again."""
        return self._interface.may_be_renumbered

    def lora_choices(self) -> dict[str, list[dict[str, Any]]]:
        """
        Return the regions and modem presets that can be chosen on the gateway's node, with their labels.

        Since firmware 2.8 the node reports its regions with the presets each allows; regions for licensed operators
        are left out unless the node is set to licensed operation. What it reports counts, also a preset the protobufs
        mark as deprecated, like LONG_SLOW in the firmware's PRESETS_STD. Older firmware has the regions up to
        BR_902 and the presets up to LONG_TURBO, without a rule which go together; the deprecated ones are not
        offered there.
        """
        lora = config_pb2.Config.LoRaConfig
        regions = enum_choices(lora.RegionCode.DESCRIPTOR)
        presets = enum_choices(lora.ModemPreset.DESCRIPTOR)
        reported = self._interface.lora_region_presets()
        if reported is None:
            regions = [r for r in regions if lora.RegionCode.Value(r["value"]) <= lora.RegionCode.BR_902]
            presets = [p for p in presets if lora.ModemPreset.Value(p["value"]) <= lora.ModemPreset.LONG_TURBO]
            names = [preset["value"] for preset in presets]
            choices = [{**region, "presets": names, "default_preset": "LONG_FAST"} for region in regions]
        else:
            is_licensed = bool(self.get_own_node().get("user", {}).get("isLicensed", False))
            groups = {
                entry.region: reported.groups[entry.group_index]
                for entry in reported.region_groups
                if entry.group_index < len(reported.groups)
            }
            known = lora.ModemPreset.DESCRIPTOR.values_by_number
            choices = [
                {
                    **region,
                    "presets": [known[p].name for p in group.presets if p in known],
                    "default_preset": known[group.default_preset].name if group.default_preset in known else None,
                }
                for region in regions
                if (group := groups.get(lora.RegionCode.Value(region["value"]))) is not None
                and (is_licensed or not group.licensed_only)
            ]
            offered = {preset for choice in choices for preset in choice["presets"]}
            presets = enum_choices(lora.ModemPreset.DESCRIPTOR, with_deprecated=True)
            presets = [preset for preset in presets if preset["value"] in offered]
        return {"regions": [r for r in choices if r["value"] != "UNSET"], "presets": presets}

    async def async_set_lora(
        self, *, region: str | None = None, modem_preset: str | None = None, hop_limit: int | None = None
    ) -> None:
        """Change LoRa settings of the gateway's node."""
        lora = config_pb2.Config.LoRaConfig
        try:
            await self._interface.write_lora_settings(
                region=None if region is None else lora.RegionCode.Value(region),
                modem_preset=None if modem_preset is None else lora.ModemPreset.Value(modem_preset),
                hop_limit=hop_limit,
            )
        except MeshtasticError as e:
            raise self._request_failed(e) from e

    async def async_read_channel(self, index: int) -> None:
        """Read a channel from the gateway again, as another client may have changed it since."""
        try:
            await self._interface.request_channel(index)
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
        """
        Write a channel to the gateway and return the channel as the gateway stored it.

        Settings without a parameter keep the last known value. Another name or key gives a channel that has an id a
        new one, as ``ChannelSettings.id`` asks for.
        """
        new_role = channel_pb2.Channel.Role.Value(role)
        channel = channel_pb2.Channel()
        current = next((c for c in self._interface.connected_node_channels() or [] if c.index == index), None)
        if current is not None and channel_pb2.Channel.Role.DISABLED not in (current.role, new_role):
            channel.CopyFrom(current)
            if channel.settings.id and (channel.settings.name, channel.settings.psk) != (name, psk):
                channel.settings.id = secrets.randbits(32)
        channel.index = index
        channel.role = new_role
        channel.settings.name = name
        channel.settings.psk = psk
        channel.settings.uplink_enabled = uplink_enabled
        channel.settings.downlink_enabled = downlink_enabled
        channel.settings.module_settings.position_precision = position_precision
        try:
            stored = await self._interface.write_channel(channel)
        except MeshtasticError as e:
            raise self._request_failed(e) from e
        return self._message_to_dict(stored)

    def channel_url(self, indexes: Iterable[int] | None = None, *, add: bool = False, lora: bool = True) -> str | None:
        """
        Build a meshtastic.org channel URL (the one the apps show as QR code).

        ``indexes`` limits the URL to those channels; ``add`` marks it as "add these channels" instead of
        "replace all channels" for the app that scans it. ``lora`` includes the LoRa settings of the gateway, which the
        apps expect. None if no enabled channel matches.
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
        local_config = self._interface.connected_node_local_config() if lora else None
        if local_config is not None:
            channel_set.lora_config.CopyFrom(local_config.lora)
        encoded = base64.urlsafe_b64encode(channel_set.SerializeToString()).decode("ascii").rstrip("=")
        return f"https://meshtastic.org/e/{'?add=true' if add else ''}#{encoded}"
