# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
# SPDX-FileCopyrightText: 2025 Hendrik @novag
# SPDX-FileCopyrightText: 2025 Ovidiu D. Nițan @ov1d1u
#
# SPDX-License-Identifier: MIT

import asyncio
import base64
import contextlib
import copy
import datetime as dt
import enum
import functools
import itertools
import random
import time
import zoneinfo
from collections import Counter, defaultdict, deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
    MutableMapping,
)
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import (
    Any,
    Self,
    cast,
)

from homeassistant.util.ssl import get_default_context

try:
    import aiomqtt
    from aiomqtt import MqttError

    _has_aiomqtt = True
except ImportError:
    _has_aiomqtt = False
from google.protobuf import json_format
from google.protobuf.message import Message

from .admin import changes_gateway, gateway_admin
from .connection import (
    ClientApiConnection,
    ClientApiConnectionPacketStreamListener,
    ClientApiNotConnectedError,
)
from .const import LOGGER, UNDEFINED
from .errors import MeshGatewayIdentityError, MeshInterfaceRequestError, MeshRoutingError, MeshtasticError
from .packet import DatabaseNodeInfoPacket, FullNodeInfoPacket, Packet, node_info_defaults
from .protobuf import (
    admin_pb2,
    channel_pb2,
    config_pb2,
    connection_status_pb2,
    localonly_pb2,
    mesh_pb2,
    module_config_pb2,
    portnums_pb2,
    storeforward_pb2,
    telemetry_pb2,
)
from .protobuf.mesh_pb2 import MeshPacket

# nanopb limits on MqttClientProxyMessage (mesh.options); firmware cannot decode anything larger.
# A string's max_size counts its terminating NUL, so the 60 byte topic field holds 59 bytes of text.
_MQTT_PROXY_TOPIC_MAX_SIZE = 59
_MQTT_PROXY_DATA_MAX_SIZE = 435

# broker messages waiting for the radio; a slow link (Bluetooth) drops the excess instead of growing without bound
_MQTT_MAX_QUEUED_INCOMING_MESSAGES = 100
_MQTT_MAX_PORT = 65535


def _fits_mqtt_proxy_message(message: "aiomqtt.Message") -> bool:
    """Return whether the radio can take a broker message as a ``MqttClientProxyMessage``."""
    payload = message.payload
    return (
        isinstance(payload, bytes | bytearray)
        and 0 < len(payload) <= _MQTT_PROXY_DATA_MAX_SIZE
        and len(message.topic.value.encode("utf-8")) <= _MQTT_PROXY_TOPIC_MAX_SIZE
    )


class _MqttDownlinkQueue(asyncio.Queue):
    """
    aiomqtt's incoming queue, refusing messages the radio cannot take.

    Filtering on the way in means they never hold memory or a place in the bounded queue, so a burst
    of them cannot crowd out a downlink that fits.
    """

    def put_nowait(self, item: "aiomqtt.Message") -> None:
        if _fits_mqtt_proxy_message(item):
            super().put_nowait(item)


# preset names firmware does not derive by title-casing the enum (DisplayFormatters::getModemPresetDisplayName)
_MQTT_PRESET_CHANNEL_IDS = {"LONG_MODERATE": "LongMod"}

# readings a peer supplied, as opposed to its identity and marks
_PEER_READING_FIELDS = {
    "position",
    "deviceMetrics",
    "environmentMetrics",
    "localStats",
    "powerMetrics",
    "airQualityMetrics",
    "hostMetrics",
    "healthMetrics",
    "trafficManagementStats",
    "soilWaterMetrics",
    "time",
    "snr",
    "hopsAway",
    "viaMqtt",
    "lastHeard",
}


class MeshInterfaceError(MeshtasticError):
    def __init__(self, message: str) -> None:
        super().__init__(message)


@dataclass
class MeshNode:
    id: int
    user_id: str
    short_name: str
    long_name: str

    @staticmethod
    def stub_node(node_id: int) -> "MeshNode":
        user_id = f"!{node_id:08x}"
        return MeshNode(
            id=node_id, user_id=user_id, short_name=f"{user_id[-4:]}", long_name=f"Meshtastic {user_id[-4:]}"
        )


@dataclass
class MeshChannel:
    index: int | None
    name: str


def process_while_running(f):  # noqa: ANN001, ANN201
    @functools.wraps(f)
    async def wrapper(self: "MeshInterface") -> None:
        while self.is_running:
            try:
                self._logger.debug("Processing while running starting, function: %s", f.__name__)
                await f(self)
            except asyncio.CancelledError:
                self._logger.debug("Processing while running, aborting, function: %s", f.__name__)
                raise
            except Exception:
                self._logger.debug(
                    "Processing while running failed, restarting soon, function: %s", f.__name__, exc_info=True
                )
                try:
                    await asyncio.sleep(_PROCESS_RESTART_DELAY_S)
                except asyncio.CancelledError:
                    self._logger.debug("Processing cancelled, aborting, function: %s", f.__name__)
                    break
                self._logger.debug("Resuming processing while running, function: %s", f.__name__)
        self._logger.debug("Processing while running ended, function: %s", f.__name__)

    return wrapper


class TelemetryType(enum.StrEnum):
    DEVICE_METRICS = "device_metrics"
    ENVIRONMENT_METRICS = "environment_metrics"
    POWER_METRICS = "power_metrics"
    AIR_QUALITY_METRICS = "air_quality_metrics"


class ConnectionState(enum.StrEnum):
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    # still retrying, but the fast backoff ladder is exhausted
    FAILED = "failed"


# firmware restarts this long after a commit, a reset or a setting that needs it
_RESTART_DELAY_S = 7.0
# a TCP gateway sends nothing when it restarts, so its connection is checked this long after it should have
_RESTART_PROBE_GRACE_S = 5.0
_RESTART_PROBE_TIMEOUT_S = 15.0
# a stream transport can take a while to re-enumerate after the radio reboots; retry its restart with this backoff
_REBOOT_RESTART_RETRY_S = 2.0
_REBOOT_RESTART_RETRY_MAX_S = 30.0
_REBOOT_CONFIG_TIMEOUT_S = 60.0
# a config exchange, startup or reconnect, gets this long to complete; the callers that
# wait on readiness (api connect, reboot restart) already give up after the same 60 s
_CONFIG_EXCHANGE_TIMEOUT_S = 60.0
_CHANNEL_READ_TIMEOUT_S = 15.0
_CHANNEL_READ_RETRY_S = 5.0
_UNEXPECTED_ANSWER = "The node answered with something else than the settings asked for"
_MAX_PUBLIC_POSITION_PRECISION = 15
_DEFAULT_PSK = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
# a processing loop that died restarts after this long
_PROCESS_RESTART_DELAY_S = 5.0
# a startup exchange that failed (the packet loop died under it, the stream
# ended, it timed out) is retried after this long, once the loop is listening
# again; readiness stays unset until an exchange actually completes
_STARTUP_CONFIG_RETRY_S = 2.0
# packets already queued in the packet loop's stream listener (its queue holds
# 16) are drained before a reconnect handover, so live traffic that arrived
# before the claim is not dropped with the session; the cap keeps a busy
# stream from starving the reconnect that is waiting for the handover
_HANDOVER_DRAIN_MAX = 16


# admin that restarts the radio after its own delay, and the firmware timer each sets: a negative delay cancels it
def posix_tz_string(zone: str) -> str | None:
    """Return the POSIX TZ string a TZif file carries as its last line, which is what the firmware's tzdef takes."""
    try:
        zoneinfo.ZoneInfo(zone)  # rejects a name that is not a zone, a path among them
        data = _read_tzif(zone)
        if not data.startswith(b"TZif") or not data.endswith(b"\n"):
            return None
        footer = data[:-1].rsplit(b"\n", 1)[-1].decode("ascii")
    except Exception:  # noqa: BLE001
        return None
    return footer if footer.isprintable() and footer else None


def _read_tzif(zone: str) -> bytes:
    for root in zoneinfo.TZPATH:
        file = Path(root) / zone
        if file.is_file():
            return file.read_bytes()
    return resources.files("tzdata.zoneinfo").joinpath(*zone.split("/")).read_bytes()


_RESTART_TIMERS = {"reboot_seconds": "reboot", "reboot_ota_seconds": "reboot", "shutdown_seconds": "shutdown"}


def _is_public_key(key: bytes) -> bool:
    """Say whether anyone can read a channel with this key (``Channels::usesPublicKey``)."""
    return len(key) <= 1 or (len(key) == len(_DEFAULT_PSK) and key[:-1] == _DEFAULT_PSK[:-1])


def _without_empty_settings(channel: channel_pb2.Channel) -> channel_pb2.Channel:
    """Return a channel without empty settings messages, whose presence alone is not a difference."""
    stripped = channel_pb2.Channel()
    stripped.CopyFrom(channel)
    if stripped.HasField("settings"):
        if stripped.settings.HasField("module_settings") and not stripped.settings.module_settings.ByteSize():
            stripped.settings.ClearField("module_settings")
        if not stripped.settings.ByteSize():
            stripped.ClearField("settings")
    return stripped


def _as_stored(channel: channel_pb2.Channel, *, limits_precision: bool, keeps_aead: bool) -> channel_pb2.Channel:
    """
    Return a channel with the changes the firmware makes when it stores one.

    ``Channels::fixupChannel`` empties the name "Default" and, since 2.8, clears ``use_aead`` without a key. Firmware
    2.8 also limits the position precision of a public channel to ``MAX_POSITION_PRECISION_PUBLIC_KEY``.
    """
    stored = channel_pb2.Channel()
    stored.CopyFrom(channel)
    if stored.settings.name == "Default":
        stored.settings.name = ""
    if not keeps_aead:
        stored.settings.use_aead = False
    module_settings = stored.settings.module_settings
    if limits_precision and module_settings.position_precision > _MAX_PUBLIC_POSITION_PRECISION:
        module_settings.position_precision = _MAX_PUBLIC_POSITION_PRECISION
    return stored


@dataclass(eq=False)
class _ChannelWrite:
    """
    A channel change whose outcome is not known yet.

    ``replaces`` holds the channels that have another name or key on air once the radio applies the change.
    ``is_dropped`` is set when the interface stopped before the outcome was known.
    ``read_back`` keeps what the read that settled the change showed, as the
    local copy can be replaced again before the change is judged against it.
    """

    replaces: set[int] = field(default_factory=set)
    is_dropped: bool = False
    is_superseded: bool = False
    is_acknowledged: bool = False
    read_back: channel_pb2.Channel | None = None
    settled: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _StagedReconnectExchange:
    """
    One reconnect config exchange, staged until it completes.

    The gateway identity is tracked as packets arrive instead of rescanning
    the whole staged exchange for every packet: only my_info and node
    records can change it, and a gateway record can arrive before my_info
    names the gateway, so the latest key seen for each node is kept. The
    mismatch verdict is rejudged only when one of those packets changes the
    identified gateway.
    """

    packets: list[mesh_pb2.FromRadio] = field(default_factory=list)
    my_node_num: int | None = None
    node_keys: dict[int, str | None] = field(default_factory=dict)
    identity_mismatched: bool = False
    # the expected-identity version the verdict was judged against, so a
    # confirmation landing mid-exchange is rejudged on the next packet, or
    # when the exchange fails before another packet arrives
    identity_version: int = -1


class MeshInterface:
    PKC_CHANNEL_INDEX = 8
    MAX_HOP_LIMIT = 7

    BROADCAST_NUM: int = 0xFFFFFFFF
    BROADCAST_ADDR = "^all"

    def __init__(  # noqa: PLR0913, PLR0915
        self,
        connection: "ClientApiConnection",
        *,
        debug_out: bool = False,
        no_proto: bool = False,
        no_nodes: bool = False,
        heartbeat_interval: dt.timedelta | None = None,
        acknowledgement_timeout: dt.timedelta | None = None,
        response_timeout: dt.timedelta | None = None,
        enable_mqtt_proxy: bool = True,
        expected_gateway_public_key: str | None = None,
        expected_gateway_node_num: int | None = None,
        gateway_identity_conflicted: bool = False,
        on_gateway_key_learned: Callable[[str], None] | None = None,
        on_gateway_identity_pinned: Callable[[int, str | None], None] | None = None,
    ) -> None:
        """Initialize radio state, packet listeners, and optional MQTT proxy lifecycle state."""
        self._logger = LOGGER.getChild(self.__class__.__name__)
        self._connection = connection
        self._is_running = asyncio.Event()
        self._is_stopped = asyncio.Event()
        self._reboot_restart: asyncio.Task | None = None
        self._stop_requested = False

        self.debug_out = debug_out
        self.no_nodes = no_nodes
        self.no_proto = no_proto

        self._connected_node_config_lock = asyncio.Lock()
        # held from reading the whole device config until it is written back, so one change cannot undo another
        self._device_config_lock = asyncio.Lock()
        self._connected_node_info: mesh_pb2.MyNodeInfo | None = None
        self._connected_node_metadata: mesh_pb2.DeviceMetadata | None = None
        self._connected_node_channels: list[channel_pb2.Channel] | None = None
        self._channel_writes: dict[int, _ChannelWrite] = {}
        self._channel_revisions: Counter[int] = Counter()
        # every write whose outcome is not known yet, by slot: a newer write replacing
        # the slot, or being refused, does not settle an earlier one still outstanding
        self._unresolved_channel_writes: dict[int, set[_ChannelWrite]] = {}
        # slots an acknowledged write left unconfirmed when its readback failed; texts on
        # them are refused until a read of the slot confirms what it holds. A
        # reconnect snapshot does not clear this: it can predate the queued write
        self._unconfirmed_channel_slots: set[int] = set()
        self._channel_confirmations: dict[int, asyncio.Task[None]] = {}
        self._connected_node_queue_status: mesh_pb2.QueueStatus | None = None
        self._connected_node_local_config = localonly_pb2.LocalConfig()
        self._connected_node_module_config = localonly_pb2.LocalModuleConfig()
        self._lora_region_presets: mesh_pb2.LoRaRegionPresetMap | None = None
        self._may_be_renumbered = False

        self._connected_node_ready = asyncio.Event()
        # The gateway identity this interface may activate: a saved public key and the
        # known node number are passed in. The key outranks the number, so a same-key
        # renumber still activates; a gateway reporting no key falls back to the number,
        # so a keyless replacement at a different number is refused while a keyless
        # gateway at the known number loads as it always has. Only a proven gateway
        # pins identity: one matching the saved key, one at the known number, or the
        # first gateway when nothing is expected yet. A key learned from a proven
        # gateway is reported through on_gateway_key_learned so it can be persisted
        # with the entry instead of living only here, where a reload would forget it
        # and attach a replacement this interface would have refused. A keyed gateway
        # nothing proves (a different number with no saved key, or conflicted
        # persisted evidence with no saved key to match) still loads, as a renumber
        # cannot be told from a replacement there, but pins nothing: its arrival
        # must not become proof that locks the other gateway out. Conflicted
        # evidence (gateway entities at two numbers, nothing resolving them) proves
        # neither number, so a keyless gateway is refused while it stands; a keyed
        # gateway matching the saved key still activates and pins its number, and
        # later keyless reconnects are judged against that pin. A keyless gateway
        # with a saved key but no known number loads and pins the first number it
        # is observed at, in memory only.
        self._expected_gateway_public_key = expected_gateway_public_key or None
        self._expected_gateway_node_num = expected_gateway_node_num
        self._gateway_identity_conflicted = gateway_identity_conflicted
        self._on_gateway_key_learned = on_gateway_key_learned
        self._on_gateway_identity_pinned = on_gateway_identity_pinned
        self._gateway_identity_version = 0
        self._identity_refused = asyncio.Event()
        # pulsed when a held outgoing write may proceed: identity confirmed,
        # refused, or the interface stopping
        self._identity_confirmation = asyncio.Condition()

        self._heartbeat_interval_s = 600 if heartbeat_interval is None else heartbeat_interval.total_seconds()

        self._ack_timeout = 30.0 if acknowledgement_timeout is None else acknowledgement_timeout.total_seconds()
        self._response_timeout = 60.0 if response_timeout is None else response_timeout.total_seconds()

        self._node_database: dict[int, dict[str, Any]] = {}
        # the last known key that owned each peer's retained readings,
        # tracked apart from the advertised key: a keyless update removes
        # publicKey from the record but keeps the readings, and they do
        # not become ownerless for a different key to inherit. The removed
        # key itself is never restored to the record
        self._peer_reading_owners: dict[int, str] = {}
        # set while a startup exchange rebuilds the snapshot _start_config
        # cleared: the packet loop applies its records live, so until that
        # exchange completes the node database and gateway fields are an
        # unconfirmed partial. A staged reconnect committing over it must
        # discard the partial instead of merging into it, or a peer only the
        # interrupted exchange reported would survive the completed retry.
        # A reconnect over a confirmed snapshot leaves this clear and merges,
        # preserving the records it already holds.
        self._config_snapshot_unconfirmed = False
        # fields live mesh traffic set while the snapshot is unconfirmed, by
        # node number. A mesh packet is not exchange state, so the reconnect
        # discard above must keep these and drop only what the interrupted
        # exchange itself reported, or a peer heard live during it would
        # vanish until it announced again. Only the fields each live packet
        # actually set are kept, never the whole record it touched: a text
        # updating receipt time must not carry the dump's position along
        # and publish it as current. The dict is cleared whenever the
        # snapshot is confirmed or rebuilt again. The key of the peer that
        # sent the saved fields is captured alongside them, when they are
        # saved: the database record at that number can be overwritten
        # afterwards, by a later record from the same interrupted exchange,
        # and comparing against that record at the reconnect would discard
        # the original sender's fields even when the retry confirms it.
        self._unconfirmed_live_nodes: dict[int, dict[str, Any]] = {}
        self._unconfirmed_live_node_keys: dict[int, str] = {}
        self._queue: asyncio.Queue = asyncio.Queue()

        self._processing_tasks: set[asyncio.Task] = set()
        self._background_tasks: set[asyncio.Task] = set()

        self._reconnect_lock = asyncio.Lock()
        self._listen_lock = asyncio.Lock()
        # set once the packet loop's stream listener is registered, so the startup
        # config exchange cannot send its request before the loop can hear the reply
        self._packet_loop_listening = asyncio.Event()
        self._packet_loop_task: asyncio.Task | None = None
        # Stream ownership: exactly one consumer applies packets at a time. Normally
        # that is the packet loop; while a reconnect runs, whoever started it (the
        # loop itself, the heartbeat, the restart probe), ownership passes to the
        # reconnect's staging callback and the loop drops its stream session and
        # waits, so an unfinished exchange cannot also be applied live by the loop.
        self._reconnect_active = asyncio.Event()
        # pulsed whenever packet-loop listening or reconnect ownership changes, so
        # the side waiting for the handover wakes without polling
        self._stream_ownership_changed = asyncio.Event()
        # startup config exchanges waiting for their completion response, keyed by
        # want_config_id. The packet loop resolves them after applying every
        # record before the completion, so it stays the only writer of the node
        # database while it is listening instead of racing a second consumer.
        self._pending_config_completions: dict[int, asyncio.Future[bool]] = {}

        self._packet_stream_listeners: list[ClientApiConnectionPacketStreamListener] = []
        self._app_listeners: dict[
            portnums_pb2.PortNum.ValueType, list[Callable[[MeshNode, Packet], Awaitable[None]]]
        ] = defaultdict(list)
        self._previous_reconnects: deque[dt.datetime] = deque(maxlen=10)
        self._connection_state = ConnectionState.CONNECTED
        self._connection_state_listeners: list[Callable[[ConnectionState], None]] = []

        # every client's admin writes reach the radio, so restarts are watched here
        self._restart_probe: asyncio.Task | None = None
        # when to check the connection, and the firmware timer that restart is on, if any
        self._restart_checks: list[tuple[float, str | None]] = []
        self._restart_checks_changed = asyncio.Event()

        # MQTT client for persistent connection
        self._mqtt_proxy_enabled = enable_mqtt_proxy
        if self._mqtt_proxy_enabled and not _has_aiomqtt:
            self._logger.warning("Could not enable MQTT proxy because aiomqtt is not installed")
            self._mqtt_proxy_enabled = False

        if self._mqtt_proxy_enabled:
            self._mqtt_client: aiomqtt.Client | None = None
            self._mqtt_connected = False
            self._mqtt_config_changed = asyncio.Event()
            self._mqtt_connection_task: asyncio.Task | None = None
            self._mqtt_config: dict[str, Any] | None = None

    def add_packet_app_listener(
        self,
        packet_type: portnums_pb2.PortNum.ValueType,
        # the payload is a Packet, a dict or the decoded message, as the as_packet / as_dict flags select
        callback: Callable[[MeshNode, Any], Awaitable[None]],
        *,
        as_dict: bool = False,
        as_packet: bool = False,
    ) -> Callable[[], None]:
        if as_dict and as_packet:
            msg = "as_dict and as_packet are mutually exclusive"
            raise ValueError(msg)

        async def wrapper(node: MeshNode, source: Packet) -> None:
            if as_dict:
                await callback(node, source.as_dict())
            elif as_packet:
                await callback(node, source)
            else:
                await callback(node, source.app_payload)

        self._app_listeners[packet_type].append(wrapper)
        return lambda: self._app_listeners[packet_type].remove(wrapper)

    @property
    def connection_state(self) -> ConnectionState:
        return self._connection_state

    def add_connection_state_listener(self, listener: Callable[[ConnectionState], None]) -> Callable[[], None]:
        """Call listener on every change of the connection state; returns the remover."""
        self._connection_state_listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._connection_state_listeners.remove(listener)

        return remove

    def _set_connection_state(self, state: ConnectionState) -> None:
        if state == self._connection_state:
            return
        self._connection_state = state
        for listener in list(self._connection_state_listeners):
            try:
                listener(state)
            except Exception:
                self._logger.exception("Connection state listener failed")

    @property
    def identity_refused(self) -> bool:
        """Whether a different gateway was refused; terminal for this interface."""
        return self._identity_refused.is_set()

    @property
    def gateway_identity_version(self) -> int:
        """Version of the expected gateway identity; bumps whenever the pin changes."""
        return self._gateway_identity_version

    @property
    def expected_gateway_identity(self) -> tuple[int | None, str | None]:
        """The (node number, public key) reconnects are currently judged against."""
        return self._expected_gateway_node_num, self._expected_gateway_public_key

    def _has_expected_gateway_identity(self) -> bool:
        # conflicted persisted evidence is an expected identity too: something
        # must be proven, even though no single number or key is known yet
        return (
            self._expected_gateway_public_key is not None
            or self._expected_gateway_node_num is not None
            or self._gateway_identity_conflicted
        )

    def _gateway_identity_matches(self, connected_num: int | None, connected_key: str | None, *, pin: bool) -> bool:
        if connected_num is None:
            # a completed exchange that never identified the gateway (no
            # my_info) satisfies no expected identity, key or number alike
            return not self._has_expected_gateway_identity()
        # proven is stricter than matches: a gateway nothing expected proves
        # still loads where a renumber cannot be told from a replacement, but
        # only a proven gateway may pin identity for later reconnects
        proven = False
        if connected_key and self._expected_gateway_public_key:
            # the key survives a renumber, so it outranks the node number
            matches = connected_key == self._expected_gateway_public_key
            proven = matches
        elif connected_key:
            # no saved key to judge against, so a keyed gateway loads; it is
            # proven only at the known number, or as the first gateway when
            # no number is known and the evidence does not conflict. At a
            # different number, or while conflicted, it pins nothing.
            matches = True
            proven = not self._gateway_identity_conflicted and (
                self._expected_gateway_node_num is None or connected_num == self._expected_gateway_node_num
            )
        elif self._expected_gateway_node_num is not None:
            # no key reported: fall back to the known node number
            matches = connected_num == self._expected_gateway_node_num
            proven = matches
        else:
            # keyless with no known number either: nothing to compare, as on
            # first setup, unless the persisted evidence conflicts between
            # two numbers and proves neither. A keyed gateway that matched
            # the saved key above pins its number, so a later keyless
            # reconnect is judged against that pin instead of the conflict.
            matches = not self._gateway_identity_conflicted
        if matches and pin:
            expected_before = (
                self._expected_gateway_public_key,
                self._expected_gateway_node_num,
                self._gateway_identity_conflicted,
            )
            if proven:
                # follow a same-key renumber, so a later keyless reconnect is
                # judged against the number the gateway actually moved to
                self._expected_gateway_node_num = connected_num
                self._gateway_identity_conflicted = False
                if connected_key and self._expected_gateway_public_key is None:
                    self._expected_gateway_public_key = connected_key
                    if self._on_gateway_key_learned is not None:
                        try:
                            self._on_gateway_key_learned(connected_key)
                        except Exception:
                            self._logger.warning("Could not persist the learned gateway key", exc_info=True)
            elif not connected_key and self._expected_gateway_node_num is None:
                # a keyless gateway with a saved key but no known number, or
                # the first gateway of all: pin the first number observed,
                # in memory only, so a later keyless swap is still refused
                self._expected_gateway_node_num = connected_num
            if expected_before != (
                self._expected_gateway_public_key,
                self._expected_gateway_node_num,
                self._gateway_identity_conflicted,
            ):
                self._gateway_identity_version += 1
                self._report_pinned_gateway_identity(proven=proven)
        return matches

    def _report_pinned_gateway_identity(self, *, proven: bool) -> None:
        # a proven pin (a same-key renumber, say) must reach the entry, or
        # a reload judges a keyless gateway against the stale number this
        # interface already moved past
        if not proven or self._expected_gateway_node_num is None or self._on_gateway_identity_pinned is None:
            return
        try:
            self._on_gateway_identity_pinned(self._expected_gateway_node_num, self._expected_gateway_public_key)
        except Exception:
            self._logger.warning("Could not persist the pinned gateway identity", exc_info=True)

    def confirm_gateway_identity(self, node_num: int, public_key: str | None) -> None:
        """
        Adopt an identity entry setup proved from persisted evidence.

        Setup can prove a renumber the interface alone cannot (the old
        gateway's key in the node DB, its canonical number), and persists
        that identity with the entry; the interface must then judge
        reconnects against it instead of the stale number it started with.
        """
        expected_before = (
            self._expected_gateway_public_key,
            self._expected_gateway_node_num,
            self._gateway_identity_conflicted,
        )
        self._expected_gateway_node_num = node_num
        if public_key:
            self._expected_gateway_public_key = public_key
        self._gateway_identity_conflicted = False
        if expected_before != (
            self._expected_gateway_public_key,
            self._expected_gateway_node_num,
            self._gateway_identity_conflicted,
        ):
            self._gateway_identity_version += 1

    def _connected_gateway_identity(self) -> tuple[int | None, str | None]:
        if self._connected_node_info is None:
            return None, None
        node = self._node_database.get(self._connected_node_info.my_node_num) or {}
        return self._connected_node_info.my_node_num, node.get("user", {}).get("publicKey") or None

    def _track_staged_identity(self, exchange: _StagedReconnectExchange, packet: mesh_pb2.FromRadio) -> None:
        # Only the staged exchange is evidence: the live database still holds
        # the previous gateway's record, which a replacement must not inherit.
        # The gateway is only identified once its own record is staged: before
        # that a missing key may just mean the record has not arrived yet, and
        # judging the number alone would refuse a same-key renumber
        # mid-exchange. Only my_info and node records can change the staged
        # identity, so the verdict is rejudged only when one of them does,
        # instead of rescanning the whole exchange for every packet.
        if packet.HasField("my_info"):
            exchange.my_node_num = packet.my_info.my_node_num
        elif packet.HasField("node_info"):
            key = packet.node_info.user.public_key
            exchange.node_keys[packet.node_info.num] = base64.b64encode(key).decode("ascii") if key else None
            if packet.node_info.num != exchange.my_node_num:
                return
        else:
            return
        self._rejudge_staged_identity(exchange)

    def _rejudge_staged_identity(self, exchange: _StagedReconnectExchange) -> None:
        exchange.identity_version = self._gateway_identity_version
        if exchange.my_node_num is None or exchange.my_node_num not in exchange.node_keys:
            exchange.identity_mismatched = False
            return
        exchange.identity_mismatched = not self._gateway_identity_matches(
            exchange.my_node_num, exchange.node_keys[exchange.my_node_num], pin=False
        )

    def _rejudge_staged_identity_if_stale(self, exchange: _StagedReconnectExchange) -> None:
        # a confirmation landing mid-exchange (setup proving a renumber,
        # say) changes the expected identity the verdict was judged against
        if exchange.identity_version != self._gateway_identity_version:
            self._rejudge_staged_identity(exchange)

    def _staged_identity_matches(self, exchange: _StagedReconnectExchange, *, configured: bool) -> bool:
        if exchange.my_node_num is None:
            # an incomplete exchange may still identify the gateway, so it
            # retries as before; a completed one with no my_info never did,
            # and activating it would publish an unidentified radio under
            # the confirmed gateway's snapshot
            return not configured or not self._has_expected_gateway_identity()
        if exchange.my_node_num not in exchange.node_keys and not configured:
            return True
        # a completed exchange with no gateway record is keyless evidence,
        # judged by its number alone
        return self._gateway_identity_matches(
            exchange.my_node_num, exchange.node_keys.get(exchange.my_node_num), pin=configured
        )

    def _startup_exchange_identity_mismatches(self, packet: mesh_pb2.FromRadio) -> bool:
        # During a startup exchange the packet loop applies records live, so
        # the identity decision cannot wait for the completion response: the
        # packet that identifies a different gateway (its own record once
        # my_info is known, or my_info once its record is in the rebuilt
        # database) must be refused before it or anything after it is
        # published, and whether or not the exchange ever completes. Only
        # while an exchange is in flight is the database the cleared rebuild
        # _start_config is filling, never a previous snapshot a replacement
        # could inherit or be judged against. A record with no key identifies
        # a keyless gateway, judged by its number; my_info alone does not,
        # because the key record may not have arrived yet.
        if not self._has_expected_gateway_identity() or not self._pending_config_completions:
            return False
        if packet.HasField("my_info"):
            node = self._node_database.get(packet.my_info.my_node_num)
            if node is None:
                return False
            connected_num = packet.my_info.my_node_num
            connected_key = node.get("user", {}).get("publicKey") or None
        elif (
            packet.HasField("node_info")
            and self._connected_node_info is not None
            and packet.node_info.num == self._connected_node_info.my_node_num
        ):
            connected_num = packet.node_info.num
            key = packet.node_info.user.public_key
            connected_key = base64.b64encode(key).decode("ascii") if key else None
        else:
            return False
        return not self._gateway_identity_matches(connected_num, connected_key, pin=False)

    async def _refuse_gateway_identity(self) -> None:
        if self._identity_refused.is_set():
            return
        self._identity_refused.set()
        self._connected_node_ready.clear()
        self._fail_pending_config_completions()
        self._logger.warning(
            "The gateway at this address is a different radio than the one expected; disconnecting from it"
        )
        self._set_connection_state(ConnectionState.FAILED)
        await self._pulse_identity_confirmation()
        with contextlib.suppress(Exception):
            await self._connection.disconnect()

    def nodes(self) -> Mapping[int, Mapping[str, Any]]:
        return MappingProxyType(self._node_database)

    def peer_reading_owners(self) -> Mapping[int, str]:
        """
        Return the last known key that supplied each peer's retained readings.

        A keyless update removes publicKey from the record but keeps the
        readings, so the owner is carried apart from the advertised
        record: a consumer whose first sight of the peer is that keyless
        record still learns whose readings they are, without the removed
        key being put back into the record.
        """
        return dict(self._peer_reading_owners)

    def connected_node(self) -> Mapping[str, Any] | None:
        if not self._connected_node_ready.is_set():
            return None

        if self._connected_node_info is None:
            return None

        node = self._node_database.get(self._connected_node_info.my_node_num)
        if node is None:
            return node

        return MappingProxyType(node)

    def connected_node_info(self) -> mesh_pb2.MyNodeInfo | None:
        if not self._connected_node_ready.is_set():
            return None

        return self._connected_node_info

    def connected_node_metadata(self) -> mesh_pb2.DeviceMetadata | None:
        if not self._connected_node_ready.is_set():
            return None

        return self._connected_node_metadata

    def connected_node_channels(self) -> list[channel_pb2.Channel] | None:
        if not self._connected_node_ready.is_set():
            return None

        return self._connected_node_channels

    def connected_node_local_config(self) -> localonly_pb2.LocalConfig | None:
        if not self._connected_node_ready.is_set():
            return None
        return self._connected_node_local_config

    def connected_node_module_config(self) -> localonly_pb2.LocalModuleConfig | None:
        if not self._connected_node_ready.is_set():
            return None
        return self._connected_node_module_config

    def find_node(
        self,
        node_id: int | None = None,
        user_id: str | None = None,
        short_name: str | None = None,
        long_name: str | None = None,
    ) -> MeshNode | None:
        """Find a node by number or available user fields, synthesizing a missing user ID."""
        if node_id is None and user_id is None and short_name is None and long_name is None:
            msg = "Most provide node_id, user_id, short_name or long_name"
            raise ValueError(msg)

        if node_id is not None:
            node_info = self._node_database.get(node_id)
        else:

            def matches(node_info: Mapping[str, Any]) -> bool:
                """Match only available user metadata against the requested identifiers."""
                if user_id is not None and node_info.get("user", {}).get("id") == user_id:
                    return True
                if short_name is not None and node_info.get("user", {}).get("shortName", "") == short_name:
                    return True

                return bool(long_name is not None and node_info.get("user", {}).get("longName", "") == long_name)

            node_info = next((node_info for node_info in self._node_database.values() if matches(node_info)), None)

        if node_info is None:
            return None

        return MeshNode(
            id=node_info["num"],
            user_id=node_info.get("user", {}).get("id") or f"!{node_info['num']:08x}",
            short_name=node_info.get("user", {}).get("shortName", ""),
            long_name=node_info.get("user", {}).get("longName", ""),
        )

    def find_channel(self, index: int | None = None, name: str | None = None) -> MeshChannel | None:
        if index is None and name is None:
            msg = "Most provide index or name"
            raise ValueError(msg)

        if self._connected_node_info is None:
            return None

        assert self._connected_node_channels is not None  # noqa: S101  # len() below would raise on None
        channel: channel_pb2.Channel | None
        if index is not None:
            if len(self._connected_node_channels) <= index:
                return None

            channel = self._connected_node_channels[index]
            if channel.role == channel_pb2.Channel.Role.DISABLED:
                return None

            if name is not None and channel.settings.name != name:
                return None
        else:
            channel = next(
                (
                    channel_info
                    for channel_info in self._connected_node_channels
                    if channel_info.settings.name == name and channel_info.role != channel_pb2.Channel.Role.DISABLED
                ),
                None,
            )
            if channel is None:
                return None

        return MeshChannel(index=index, name=channel.settings.name)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.stop()

    async def start(self) -> None:
        if self.identity_refused:
            msg = "Gateway identity was refused"
            raise MeshGatewayIdentityError(msg)
        self._connection.on_write = self._on_write
        await self._connection.connect()
        self._is_running.set()
        self._is_stopped.clear()

        self._processing_tasks.clear()
        self._set_packet_loop_listening(listening=False)
        self._processing_tasks.add(asyncio.create_task(self._heartbeat_loop(), name="heartbeat"))
        self._packet_loop_task = asyncio.create_task(
            self._process_from_radio_packets_loop(), name="process_from_radio_packets"
        )
        self._processing_tasks.add(self._packet_loop_task)

        async def get_config() -> None:
            # Retry until an exchange completes or the interface stops. A packet
            # loop that dies mid-exchange fails the pending completion and then
            # restarts listening, and a heartbeat that still answers would never
            # trigger a reconnect to redo the exchange: giving up after one
            # attempt would leave the node unready with nobody left to ask again.
            while self.is_running and not self._connected_node_ready.is_set() and not self.identity_refused:
                # the packet loop applies the exchange's records in stream order; the
                # request must not go out before its listener is registered, or the
                # loop would miss records the exchange then waits for it to apply
                await self._packet_loop_listening.wait()
                # a reconnect that took the stream over owns the exchange; if it
                # recovers the database, the startup exchange must not clear it again
                await self._wait_for_reconnect_to_finish()
                if not self.is_running or self._connected_node_ready.is_set() or self.identity_refused:
                    # the stream dropped and reconnect recovery completed an exchange
                    # before this ran; clearing the rebuilt database to redo it would
                    # publish a partial snapshot over the recovered one
                    return
                try:
                    await self._start_config()
                except Exception:
                    self._logger.debug("Startup config exchange failed, retrying", exc_info=True)
                if self.is_running and not self._connected_node_ready.is_set() and not self.identity_refused:
                    await asyncio.sleep(_STARTUP_CONFIG_RETRY_S)

        self._add_background_task(get_config(), name="get-config")
        for index in self._unconfirmed_channel_slots | set(self._unresolved_channel_writes):
            self._start_channel_confirmation(index)

        if self._mqtt_proxy_enabled:
            self._add_background_task(self._init_mqtt_client(), name="init-mqtt-client")

    async def stop(self) -> None:
        # stays authoritative until the teardown is done: no reboot restart may open the transport meanwhile
        self._stop_requested = True
        try:
            await self._stop(close_packet_streams=True)
        finally:
            self._stop_requested = False

    async def _stop(self, *, close_packet_streams: bool) -> None:
        # before the guard: a restart that failed leaves the interface stopped with subscribers still open
        cancelled_restart = False
        if close_packet_streams:
            # a stop that is asked for ends a restart still retrying after a reboot, which the guard below would miss
            restart, self._reboot_restart = self._reboot_restart, None
            if restart is not None and restart is not asyncio.current_task() and not restart.done():
                await self._cancel_task(restart)
                cancelled_restart = True
            await self._close_packet_streams()

        # a cancelled restart may have cleared the running flag before it released the transport, so tear down anyway
        if not self._is_running.is_set() and not cancelled_restart:
            return

        self._is_running.clear()
        self._connected_node_ready.clear()
        self._is_stopped.set()
        for index in list(self._channel_writes):
            self._drop_channel_write(index)
        await self._pulse_identity_confirmation()
        # a startup exchange still waiting for the packet loop to drain will never
        # see its completion applied now; release it without signalling readiness
        self._fail_pending_config_completions()

        # the reboot handler calls stop() from a background task; cancelling it here would skip the start() after
        self._background_tasks.discard(asyncio.current_task())

        await self._cancel_processing_tasks()
        await self._cancel_background_tasks()

        # MQTT client will be closed automatically when the context manager exits
        self._mqtt_client = None
        self._mqtt_connected = False

        with contextlib.suppress(Exception):
            await self._connection.send_disconnect()
        if cancelled_restart:
            # the restart may not have connected at all, so a failing disconnect is expected here
            with contextlib.suppress(Exception):
                await self._connection.disconnect()
        else:
            await self._connection.disconnect()

    async def _close_packet_streams(self) -> None:
        if not self._packet_stream_listeners:
            return

        for listener in self._packet_stream_listeners:
            listener.close()
        self._packet_stream_listeners.clear()

    async def _cancel_processing_tasks(self) -> None:
        if not self._processing_tasks:
            return

        await asyncio.wait(
            [
                asyncio.create_task(self._cancel_task(t), name=f"cancel-{t.get_name()}")
                for t in itertools.chain(self._processing_tasks, self._background_tasks)
            ]
        )
        self._processing_tasks.clear()

    async def _cancel_background_tasks(self) -> None:
        if not self._background_tasks:
            return

        await asyncio.wait(
            [asyncio.create_task(self._cancel_task(t), name=f"cancel-{t.get_name()}") for t in self._background_tasks]
        )

    async def _cancel_task(self, t: asyncio.Task) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            t.cancel()
            await t

    @property
    def is_running(self) -> bool:
        return self._is_running.is_set()

    async def connected_node_ready(self) -> bool:
        # a refused identity is terminal, so waiters wake with False instead of
        # hanging until their timeout on a connection that will never activate
        if self._connected_node_ready.is_set() or self.identity_refused:
            return self._connected_node_ready.is_set() and not self.identity_refused
        waiters = [
            asyncio.create_task(self._connected_node_ready.wait()),
            asyncio.create_task(self._identity_refused.wait()),
        ]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
        return self._connected_node_ready.is_set() and not self.identity_refused

    async def _init_mqtt_client(self) -> None:
        """Start the manager even if MQTT is initially disabled on the radio."""
        if not await self.connected_node_ready():
            return
        self._mqtt_connection_task = self._add_background_task(self._maintain_mqtt_connection(), name="mqtt-connection")

    def _read_mqtt_connection_config(self) -> dict[str, Any] | None:
        """Read the current broker settings without losing the bounded incoming queue."""
        mqtt_config = self._connected_node_module_config.mqtt
        if not mqtt_config.enabled or not mqtt_config.proxy_to_client_enabled:
            return None

        # Get MQTT configuration
        broker = mqtt_config.address or "mqtt.meshtastic.org"
        username = mqtt_config.username
        password = mqtt_config.password
        use_tls = mqtt_config.tls_enabled

        # Parse broker address
        hostname = broker.split(":", 1)[0]
        default_port = 8883 if use_tls else 1883
        port_text = broker.split(":", 1)[1] if ":" in broker else str(default_port)
        if not port_text.isdecimal() or not hostname or not 1 <= int(port_text) <= _MQTT_MAX_PORT:
            msg = "Invalid MQTT broker address or port"
            raise ValueError(msg)
        port = int(port_text)

        # Get node ID for client identifier
        assert self._connected_node_info is not None  # noqa: S101  # dereferenced on the next line
        node_id = self._connected_node_info.my_node_num
        client_id = f"!{node_id:08x}"

        self._logger.info("Initializing MQTT client")

        # Create MQTT client configuration
        return {
            "hostname": hostname,
            "port": port,
            "username": username or None,
            "password": password or None,
            "tls_context": get_default_context() if use_tls else None,
            "identifier": client_id,
            "max_queued_incoming_messages": _MQTT_MAX_QUEUED_INCOMING_MESSAGES,
            "queue_type": _MqttDownlinkQueue,
        }

    async def _maintain_mqtt_connection(self) -> None:
        """Maintains the MQTT connection, forwards downlink to the radio and handles reconnections."""
        while self.is_running and not self._is_stopped.is_set():
            try:
                self._mqtt_config_changed.clear()
                self._mqtt_config = self._read_mqtt_connection_config()
                if self._mqtt_config is None:
                    await self._wait_for_mqtt_config_change()
                    continue
                self._logger.debug("Connecting to MQTT broker")

                self._mqtt_client = aiomqtt.Client(**self._mqtt_config)

                # When the context manager exits, the connection is closed
                async with self._mqtt_client:
                    self._mqtt_connected = True
                    self._logger.debug("Connected to MQTT broker")

                    await self._subscribe_to_downlink_topics()
                    await self._forward_mqtt_downlink_until_stopped()

                if self._is_stopped.is_set():
                    break
                continue
            except (MqttError, ValueError) as e:
                self._logger.warning("Meshtastic MQTT proxy connection error: %s", e)
            finally:
                self._mqtt_connected = False
                self._mqtt_client = None
                self._logger.debug("MQTT connection closed")

            # Wait before attempting to reconnect
            self._logger.debug("Reconnecting MQTT in 5 seconds")
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                break

    def channel_id(self, channel: channel_pb2.Channel) -> str:
        """
        Return the channel id firmware uses in MQTT topics (``Channels::getGlobalId``).

        An unnamed channel is named after the modem preset, or "Custom" when no preset is used.
        """
        if channel.settings.name:
            return channel.settings.name
        lora = self._connected_node_local_config.lora
        if not lora.use_preset:
            return "Custom"
        try:
            preset = config_pb2.Config.LoRaConfig.ModemPreset.Name(lora.modem_preset)
        except ValueError:
            return "Invalid"
        return _MQTT_PRESET_CHANNEL_IDS.get(preset) or "".join(part.capitalize() for part in preset.split("_"))

    def _mqtt_downlink_topics(self) -> list[str]:
        """
        Return the topics firmware subscribes to itself when it reaches the broker directly.

        Mirrors ``MQTT::sendSubscriptions``: one topic per channel with downlink enabled, plus the
        PKI topic when any channel has downlink. In client proxy mode firmware subscribes to nothing,
        so the client has to.
        """
        root = self._connected_node_module_config.mqtt.root or "msh"
        channel_ids = dict.fromkeys(
            self.channel_id(channel)
            for channel in self._connected_node_channels or []
            if channel.role != channel_pb2.Channel.Role.DISABLED and channel.settings.downlink_enabled
        )
        if not channel_ids:
            return []
        return [f"{root}/2/e/{channel_id}/+" for channel_id in channel_ids] + [f"{root}/2/e/PKI/+"]

    async def _subscribe_to_downlink_topics(self) -> None:
        for topic in self._mqtt_downlink_topics():
            self._logger.debug("Subscribing to MQTT topic %s", topic)
            try:
                assert self._mqtt_client is not None  # noqa: S101  # dereferenced on the next line
                await self._mqtt_client.subscribe(topic, qos=1)
            except ValueError:
                # a channel name holding "+" or "#" makes an invalid filter; skip it, keep the connection
                self._logger.warning("Not subscribing to invalid MQTT topic filter %s", topic)

    async def _wait_for_mqtt_config_change(self) -> None:
        """Wait while disabled, waking on a configuration update or shutdown."""
        changed = asyncio.create_task(self._mqtt_config_changed.wait())
        stopped = asyncio.create_task(self._is_stopped.wait())
        try:
            await asyncio.wait({changed, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (changed, stopped):
                task.cancel()
            await asyncio.gather(changed, stopped, return_exceptions=True)

    async def _forward_mqtt_downlink_until_stopped(self) -> None:
        """Forward until shutdown, configuration change, or broker disconnection."""
        forward_task = asyncio.create_task(self._forward_mqtt_downlink())
        changed_task = asyncio.create_task(self._mqtt_config_changed.wait())
        stopped_task = asyncio.create_task(self._is_stopped.wait())
        tasks = {forward_task, changed_task, stopped_task}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if self._is_stopped.is_set() or self._mqtt_config_changed.is_set():
                return
            if forward_task in done:
                forward_task.result()
                msg = "MQTT message stream ended"
                raise MqttError(msg)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _forward_mqtt_downlink(self) -> None:
        assert self._mqtt_client is not None  # noqa: S101  # dereferenced on the next line
        async for message in self._mqtt_client.messages:
            await self._forward_mqtt_message_to_radio(message)

    async def _forward_mqtt_message_to_radio(self, message: "aiomqtt.Message") -> None:
        """
        Hand a broker message to the radio as a ``MqttClientProxyMessage``.

        Firmware decides what to do with it: it drops envelopes for channels without downlink enabled
        and turns our own gateway's packets into implicit ACKs, so nothing is filtered here beyond what
        the protobuf can carry.
        """
        topic = message.topic.value
        payload = message.payload
        if not _fits_mqtt_proxy_message(message):
            self._logger.debug("Ignoring MQTT message the radio cannot take on %s", topic)
            return

        to_radio = mesh_pb2.ToRadio(
            mqttClientProxyMessage=mesh_pb2.MqttClientProxyMessage(
                topic=topic, data=bytes(payload), retained=message.retain
            )
        )
        try:
            # the MQTT client only starts once the gateway is ready, so
            # only an exchange in flight can put an unconfirmed radio here
            await self._hold_outgoing_write(only_during_exchange=True)
            sent = await self._connection.send_packet(to_radio)
        except Exception:
            self._logger.exception("Error forwarding MQTT message to radio")
            return
        if not sent:
            self._logger.warning("Radio did not accept MQTT message on %s", topic)

    async def _handle_mqtt_client_proxy_message(self, message: mesh_pb2.MqttClientProxyMessage) -> None:
        """
        Handle MQTT client proxy messages from the radio.

        This receives MqttClientProxyMessage messages from the radio and forwards them to the
        configured MQTT broker.
        """
        if (
            not hasattr(self._connected_node_module_config, "mqtt")
            or not self._connected_node_module_config.mqtt.enabled
            or not self._connected_node_module_config.mqtt.proxy_to_client_enabled
        ):
            return

        if not self._mqtt_connected or self._mqtt_client is None:
            self._logger.debug("MQTT client not yet connected")
            return

        self._logger.debug("Publishing MQTT message")

        try:
            if message.HasField("data"):
                await self._mqtt_client.publish(
                    message.topic,
                    payload=message.data,
                    retain=message.retained,
                    qos=1,
                )
            elif message.HasField("text"):
                await self._mqtt_client.publish(
                    message.topic,
                    payload=message.text.encode("utf-8"),
                    retain=message.retained,
                    qos=1,
                )
            else:
                self._logger.debug("No payload in MQTT message, ignoring")
        except Exception:
            self._logger.exception("Error publishing MQTT message")

    @process_while_running
    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_interval_s)
            await self._check_connection("Heartbeat")

    async def _check_connection(self, kind: str, timeout: float = UNDEFINED) -> None:  # noqa: ASYNC109
        if self.identity_refused:
            return
        if self._reconnect_lock.locked():
            self._logger.debug("Skipping %s during reconnect", kind.lower())
            return
        try:
            self._logger.debug("Sending %s", kind.lower())
            if self._connected_node_ready.is_set():
                # perform request with an actual response from node, self._connection.send_heartbeat() does not
                # reliably work to detect broken connections as there is no response
                await self.request_connection_status(timeout=timeout)
            else:
                # use as fallback when we did not succeed to connect, and we don't have a node id
                await self._connection.send_heartbeat()
        except Exception:
            self._logger.info("%s failed, reconnecting", kind, exc_info=True)
            await self._reconnect_while_running(force=True)
        else:
            self._logger.debug("%s success", kind)

    def _on_write(self, to_radio: mesh_pb2.ToRadio) -> None:
        if not self._is_running.is_set() or self._connected_node_info is None:
            return  # a send finishing during stop(), whose tasks are already cancelled, or no gateway yet
        admin = gateway_admin(to_radio, self._connected_node_info.my_node_num)
        if admin is not None and changes_gateway(admin):
            # an admin write to the gateway, from Home Assistant or any client, may make the radio restart
            variant = admin.WhichOneof("payload_variant")
            self._schedule_restart_check(variant, getattr(admin, variant) if variant in _RESTART_TIMERS else None)

    def _schedule_restart_check(self, variant: str | None, seconds: int | None) -> None:
        # whether a write restarts the radio is the firmware's decision, so every one is followed by a check
        timer = _RESTART_TIMERS.get(variant or "")
        if seconds is not None and seconds < 0:
            self._restart_checks = [check for check in self._restart_checks if check[1] != timer]
        else:
            # a later write's check covers every earlier one on the same timer due before it, so a burst is checked
            # once; one on another timer stays, as cancelling this one must not cancel it
            due = time.monotonic() + (_RESTART_DELAY_S if seconds is None else seconds) + _RESTART_PROBE_GRACE_S
            self._restart_checks = [check for check in self._restart_checks if check[1] != timer or check[0] > due] + [
                (due, timer)
            ]
        self._restart_checks_changed.set()
        if self._restart_checks and (self._restart_probe is None or self._restart_probe.done()):
            self._restart_probe = self._add_background_task(self._probe_restart(), name="restart-probe")

    async def _probe_restart(self) -> None:
        # writes add and replace checks while this waits or checks, so the list is read again each time
        while self._restart_checks:
            wait = min(due for due, _ in self._restart_checks) - time.monotonic()
            if wait > 0:
                self._restart_checks_changed.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._restart_checks_changed.wait(), wait)
                continue
            now = time.monotonic()
            self._restart_checks = [check for check in self._restart_checks if check[0] > now]
            await self._check_connection("Restart check", _RESTART_PROBE_TIMEOUT_S)

    async def _process_connected_node_packets(self, packet: mesh_pb2.FromRadio) -> None:  # noqa: PLR0912
        """Apply radio state updates and signal MQTT refreshes after channel changes."""
        if packet.HasField("rebooted") and packet.rebooted:
            if (
                not self._stop_requested
                and not self.identity_refused
                and (self._reboot_restart is None or self._reboot_restart.done())
            ):
                self._reboot_restart = self._add_background_task(self._restart_after_reboot(), name="reconnect")
        elif packet.HasField("my_info"):
            self._connected_node_info = packet.my_info
        elif packet.HasField("metadata"):
            self._connected_node_metadata = packet.metadata
            # firmware since 2.8 sends its regions next (STATE_SEND_REGION_PRESETS), older firmware none at all
            self._lora_region_presets = None
        elif packet.HasField("channel"):
            # replace by index: a bootstrap requested by another party (e.g. a TCP proxy client) resends all channels
            channels = self._connected_node_channels
            if channels is None:
                channels = self._connected_node_channels = []
            # Other packet listeners receive the same FromRadio; don't retain their mutable submessage.
            channel = channel_pb2.Channel()
            channel.CopyFrom(packet.channel)
            for i, existing in enumerate(channels):
                if existing.index == channel.index:
                    changed = existing != channel
                    channels[i] = channel
                    break
            else:
                changed = True
                channels.append(channel)
                channels.sort(key=lambda c: c.index)
            if changed and self._mqtt_proxy_enabled:
                self._mqtt_config_changed.set()
        elif packet.HasField("queueStatus"):
            self._connected_node_queue_status = packet.queueStatus
        elif packet.HasField("log_record"):
            pass
        elif packet.HasField("config"):
            self._process_connected_node_config(packet.config)
        elif packet.HasField("moduleConfig"):
            self._process_connected_node_module_config(packet.moduleConfig)
        elif packet.HasField("region_presets"):
            self._lora_region_presets = packet.region_presets
        elif packet.HasField("mqttClientProxyMessage"):
            await self._handle_mqtt_client_proxy_message(packet.mqttClientProxyMessage)

    def _process_connected_node_config(self, config: config_pb2.Config) -> None:
        """Merge local configuration fields and refresh MQTT topics after LoRa updates."""
        if config.HasField("device"):
            self._connected_node_local_config.device.CopyFrom(config.device)
        if config.HasField("position"):
            self._connected_node_local_config.position.CopyFrom(config.position)
        if config.HasField("power"):
            self._connected_node_local_config.power.CopyFrom(config.power)
        if config.HasField("network"):
            self._connected_node_local_config.network.CopyFrom(config.network)
        if config.HasField("display"):
            self._connected_node_local_config.display.CopyFrom(config.display)
        if config.HasField("lora"):
            changed = (
                not self._connected_node_local_config.HasField("lora")
                or self._connected_node_local_config.lora != config.lora
            )
            self._connected_node_local_config.lora.CopyFrom(config.lora)
            if changed and self._mqtt_proxy_enabled:
                self._mqtt_config_changed.set()
        if config.HasField("bluetooth"):
            self._connected_node_local_config.bluetooth.CopyFrom(config.bluetooth)
        if config.HasField("security"):
            self._connected_node_local_config.security.CopyFrom(config.security)

    def _process_connected_node_module_config(self, module_config: module_config_pb2.ModuleConfig) -> None:  # noqa: PLR0912
        """Merge module configuration fields and wake the MQTT manager when settings change."""
        if module_config.HasField("mqtt"):
            changed = (
                not self._connected_node_module_config.HasField("mqtt")
                or self._connected_node_module_config.mqtt != module_config.mqtt
            )
            self._connected_node_module_config.mqtt.CopyFrom(module_config.mqtt)
            if changed and self._mqtt_proxy_enabled:
                self._mqtt_config_changed.set()
        if module_config.HasField("serial"):
            self._connected_node_module_config.serial.CopyFrom(module_config.serial)
        if module_config.HasField("external_notification"):
            self._connected_node_module_config.external_notification.CopyFrom(module_config.external_notification)
        if module_config.HasField("store_forward"):
            self._connected_node_module_config.store_forward.CopyFrom(module_config.store_forward)
        if module_config.HasField("range_test"):
            self._connected_node_module_config.range_test.CopyFrom(module_config.range_test)
        if module_config.HasField("telemetry"):
            self._connected_node_module_config.telemetry.CopyFrom(module_config.telemetry)
        if module_config.HasField("canned_message"):
            self._connected_node_module_config.canned_message.CopyFrom(module_config.canned_message)
        if module_config.HasField("audio"):
            self._connected_node_module_config.audio.CopyFrom(module_config.audio)
        if module_config.HasField("remote_hardware"):
            self._connected_node_module_config.remote_hardware.CopyFrom(module_config.remote_hardware)
        if module_config.HasField("neighbor_info"):
            self._connected_node_module_config.neighbor_info.CopyFrom(module_config.neighbor_info)
        if module_config.HasField("detection_sensor"):
            self._connected_node_module_config.detection_sensor.CopyFrom(module_config.detection_sensor)
        if module_config.HasField("ambient_lighting"):
            self._connected_node_module_config.ambient_lighting.CopyFrom(module_config.ambient_lighting)
        if module_config.HasField("paxcounter"):
            self._connected_node_module_config.paxcounter.CopyFrom(module_config.paxcounter)

    @process_while_running
    async def _process_from_radio_packets_loop(self) -> None:
        stream = self._listen_while_running()
        try:
            async for from_radio in stream:
                if self.identity_refused:
                    # terminal: packets already queued from the refused radio
                    # are dropped, never published after the refusal
                    continue
                if self._startup_exchange_identity_mismatches(from_radio):
                    # refuse at identification, not at completion: this packet
                    # and everything after it from the replacement is
                    # suppressed, the partial rebuild is discarded, and the
                    # pending exchange fails so get_config does not retry
                    # against the refused radio
                    self._node_database = {}
                    self._peer_reading_owners.clear()
                    await self._refuse_gateway_identity()
                    continue
                await self._process_connected_node_packets(from_radio)
                await self._process_node_info(from_radio)
                # stream order means every record before this completion is applied;
                # a startup exchange waiting on it may signal readiness now, without
                # also waiting for packet-stream subscribers to catch up
                self._resolve_pending_config_completion(from_radio)

                await self._deliver_to_packet_stream_listeners(from_radio)

                await self._process_packet_for_app_listener(from_radio)
        finally:
            # however the loop ends -- stream error, stop(), or dying while
            # processing a packet -- a startup exchange waiting for the loop to
            # reach its completion response will never see it applied now, so
            # fail it instead of leaving the waiter (and the config lock) stranded
            with contextlib.suppress(Exception):
                await stream.aclose()
            self._fail_pending_config_completions()

    def _parse_mesh_packet(self, from_radio: mesh_pb2.FromRadio) -> Packet[Any] | None:
        """Return the decoded mesh packet, or None for a packet no app listener can use."""
        packet: Packet[Any] = Packet(from_radio)
        if packet.mesh_packet is None:
            return None

        if packet.data is None:
            self._logger.debug("Packet could not be decoded: %s", repr(packet.mesh_packet).replace("\n", ""))
            return None

        if packet.port_num is None:
            return None

        if packet.app_payload is None:
            self._logger.debug("Packet has no payload on port %s", packet.port_num)
            return None

        return packet

    @staticmethod
    def _has_reading(payload: object) -> bool:
        """
        Return False for a position without coordinates or telemetry without values, as in a request for them.

        Environment telemetry without values counts as a reading: its sensors are gone.
        """
        if isinstance(payload, mesh_pb2.Position):
            return payload.HasField("latitude_i") and payload.HasField("longitude_i")
        if isinstance(payload, telemetry_pb2.Telemetry):
            variant = payload.WhichOneof("variant")
            return variant == "environment_metrics" or (
                variant is not None and bool(getattr(payload, variant).ListFields())
            )
        return True

    async def _apply_mesh_packet_state(self, packet: Packet[Any], *, notify: bool) -> None:
        """
        Fold a mesh packet's node state (telemetry, position, announcement) into the database.

        With notify=False the write is silent: a reconnect commit applies the
        whole staged exchange and then notifies once per changed node, so
        notifying here too would report the same node twice. That staged
        application is also not a live update to keep through a discard, so
        only the packet loop's notify=True application is noted as one.
        """
        if not self._has_reading(packet.app_payload):
            return

        node_id = int(cast("int", packet.from_id))
        if packet.port_num == portnums_pb2.PortNum.TELEMETRY_APP:
            updates: dict[str, Any] = json_format.MessageToDict(packet.app_payload)
        elif packet.port_num == portnums_pb2.PortNum.POSITION_APP:
            updates = {"position": json_format.MessageToDict(packet.app_payload)}
        elif packet.port_num == portnums_pb2.PortNum.NODEINFO_APP:
            # the announcement's own reception is its sender's fresh contact,
            # so a replacement keeps that and clears what it did not supply
            updates = {**self._contact_of(packet), **json_format.MessageToDict(packet.app_payload)}
        else:
            return

        if node_id in self._node_database:
            self._clear_replaced_peer_readings(node_id, self._node_database[node_id], updates)
            if notify:
                await self._node_database_update(node_id, **updates)
            else:
                self._node_database[node_id].update(**updates)
        elif packet.port_num == portnums_pb2.PortNum.NODEINFO_APP:
            # an announcement is the one packet that creates a node on its own
            self._create_db_node(node_id, updates)
            if notify:
                await self._notify_node_update(node_id)
        else:
            # telemetry or position for a node the database does not hold is
            # not applied, so there is no live field to keep either
            return
        if notify:
            self._note_live_node_update(node_id, updates)

    def _notify_app_listeners(self, packet: Packet[Any]) -> None:
        node_id = int(cast("int", packet.from_id))
        node = self.find_node(node_id) or MeshNode.stub_node(node_id)
        for listener in list(self._app_listeners[cast("portnums_pb2.PortNum.ValueType", packet.port_num)]):
            self._add_background_task(listener(node, packet), name=f"app-listener-{packet.port_num}")

    async def _process_packet_for_app_listener(self, from_radio: mesh_pb2.FromRadio) -> None:
        packet = self._parse_mesh_packet(from_radio)
        if packet is None:
            return
        await self._apply_mesh_packet_state(packet, notify=True)
        self._notify_app_listeners(packet)

    def _resolve_pending_config_completion(self, packet: mesh_pb2.FromRadio) -> None:
        if not packet.HasField("config_complete_id"):
            return
        pending = self._pending_config_completions.pop(packet.config_complete_id, None)
        if pending is not None and not pending.done():
            # stream order means the whole exchange is applied, so the
            # snapshot it rebuilt is confirmed now, not whenever the startup
            # coroutine resumes: its config write can return after this
            # response was processed, and a reconnect committing in between
            # must merge into the confirmed snapshot, not discard it as the
            # partial rebuild of an interrupted exchange
            self._confirm_config_snapshot()
            pending.set_result(True)

    def _fail_pending_config_completions(self) -> None:
        # the stream that would have carried the completion response is gone, so
        # the exchange cannot be shown to have completed: fail it rather than
        # signalling readiness over whatever part of the rebuild was applied
        pending, self._pending_config_completions = self._pending_config_completions, {}
        for future in pending.values():
            if not future.done():
                future.set_result(False)

    async def _deliver_to_packet_stream_listeners(self, packet: mesh_pb2.FromRadio) -> None:
        for listener in list(self._packet_stream_listeners):
            await listener.notify(packet)

    async def _stage_reconnect_packet(self, packet: mesh_pb2.FromRadio, exchange: _StagedReconnectExchange) -> None:
        # During a reconnect the packet loop has handed the stream over (see
        # _reconnect_active), so this callback is the only consumer of the exchange. State-bearing packets
        # are staged, not applied: the live cache keeps serving the last
        # confirmed snapshot until the exchange completes, and a failed attempt
        # is discarded whole instead of leaving unconfirmed records behind for
        # a later successful attempt to publish. Live mesh traffic is not
        # exchange state, though: a text or telemetry packet that arrives in
        # the window really arrived, so it is delivered to the app and packet
        # stream listeners at once, as the packet loop would have, while only
        # its node state waits for the commit. Holding it for the commit would
        # delay it by the whole exchange and drop it with a failed attempt.
        # A reboot signal and an MQTT proxy message are not state either, so
        # they keep acting at once rather than being dropped with a failed attempt.
        # Once the staged exchange identifies a different gateway, though,
        # nothing from that connection is delivered: the attempt is refused
        # whole when it ends, instead of publishing the replacement meanwhile.
        # Packets are still staged while mismatched, never discarded: a
        # confirmation landing mid-exchange can reverse the verdict, and the
        # commit must then apply the whole exchange, not whatever arrived
        # after the confirmation.
        self._rejudge_staged_identity_if_stale(exchange)
        if not exchange.identity_mismatched and (
            packet.HasField("rebooted") or packet.HasField("mqttClientProxyMessage")
        ):
            await self._process_connected_node_packets(packet)
            await self._deliver_to_packet_stream_listeners(packet)
            return
        # other stream listeners share this packet object; stage a copy so the
        # commit applies what the radio sent, not a later mutation of it
        staged_packet = mesh_pb2.FromRadio()
        staged_packet.CopyFrom(packet)
        exchange.packets.append(staged_packet)
        self._track_staged_identity(exchange, staged_packet)
        if exchange.identity_mismatched:
            return
        if packet.HasField("packet"):
            await self._deliver_to_packet_stream_listeners(packet)
            parsed = self._parse_mesh_packet(packet)
            # an announcement is node state: the commit notifies it once, with
            # the final record, instead of also firing it here half-applied
            if parsed is not None and parsed.port_num != portnums_pb2.PortNum.NODEINFO_APP:
                self._notify_app_listeners(parsed)
        elif packet.HasField("log_record"):
            await self._deliver_to_packet_stream_listeners(packet)

    def _clear_config_snapshot(self) -> None:
        # exactly the state a startup exchange rebuilds from scratch; local
        # and module config are not cleared there, so they are not here either
        self._connected_node_info = None
        self._connected_node_metadata = None
        self._connected_node_channels = []
        self._connected_node_queue_status = None
        self._node_database = {}
        self._peer_reading_owners.clear()

    def _note_live_node_update(self, node_id: int, updates: Mapping[str, Any], *, owner_key: str | None = None) -> None:
        # only while unconfirmed: a confirmed snapshot is merged into, not
        # discarded, so its live fields need no separate keeping. The fields
        # accumulate across packets, each at the value its live packet set,
        # so a later exchange record overwriting one does not replace it.
        # Ownership is captured now, from the announcement itself or, when
        # none is captured yet, the database record the sender is currently
        # known under: that record can be overwritten before the reconnect,
        # and the saved fields belong to whoever sent them, not to whoever
        # the number later reports. Fields saved under a different owner go
        # when a different peer identifies itself at the number, or they
        # would ride along as the new owner's. A packet carrying no
        # identity of its own is not that evidence, though: once an owner
        # is captured, a keyless packet must not re-own the fields from a
        # database record the interrupted exchange may since have
        # overwritten with another peer's key, deleting the captured
        # owner's announcement and position with it
        if not self._config_snapshot_unconfirmed:
            return
        user = updates.get("user")
        owner_key = owner_key or (user.get("publicKey") if isinstance(user, Mapping) else None)
        if not owner_key and node_id not in self._unconfirmed_live_node_keys:
            # a keyless record still has a reading owner when an earlier
            # known key supplied what it retains
            owner_key = self._peer_reading_owners.get(node_id) or self._node_database.get(node_id, {}).get(
                "user", {}
            ).get("publicKey")
        if owner_key:
            if self._unconfirmed_live_node_keys.get(node_id) not in (None, owner_key):
                self._unconfirmed_live_nodes[node_id] = {"num": node_id}
            self._unconfirmed_live_node_keys[node_id] = owner_key
        kept = self._unconfirmed_live_nodes.setdefault(node_id, {"num": node_id})
        kept.update(copy.deepcopy(dict(updates)))

    def _confirm_config_snapshot(self) -> None:
        self._config_snapshot_unconfirmed = False
        self._unconfirmed_live_nodes.clear()
        self._unconfirmed_live_node_keys.clear()

    def _staged_peer_keys(self, staged: list[mesh_pb2.FromRadio]) -> dict[int, str]:
        # the public key each number is established under by this exchange:
        # a node_info record, or a live announcement staged with it, since a
        # peer can identify itself in the window either way
        keys: dict[int, str] = {}
        for packet in staged:
            if packet.HasField("node_info"):
                key = json_format.MessageToDict(packet.node_info).get("user", {}).get("publicKey")
                if key:
                    keys[packet.node_info.num] = key
            elif packet.HasField("packet"):
                parsed = self._parse_mesh_packet(packet)
                if parsed is not None and parsed.port_num == portnums_pb2.PortNum.NODEINFO_APP and parsed.from_id:
                    key = json_format.MessageToDict(parsed.app_payload).get("user", {}).get("publicKey")
                    if key:
                        keys[int(parsed.from_id)] = key
        return keys

    async def _replay_staged_packet(self, packet: mesh_pb2.FromRadio) -> set[str]:
        # Apply one staged packet and report the node fields it set, so a
        # later merge can tell what the completed exchange itself reported.
        # A position or telemetry packet for a peer the replay has not
        # created yet is dropped, so it sets nothing; an announcement
        # creates its peer, so it always applies
        fields: set[str] = set()
        await self._process_connected_node_packets(packet)
        if self._apply_node_info_record(packet) is not None:
            fields.update(json_format.MessageToDict(packet.node_info), ("viaMqtt",))
        # mesh traffic delivered live during the window staged its node
        # state here; apply it silently, in arrival order, so the commit's
        # notify reports each changed node once with its final record
        if packet.HasField("packet"):
            parsed = self._parse_mesh_packet(packet)
            if parsed is not None and self._has_reading(parsed.app_payload):
                if parsed.from_id in self._node_database or parsed.port_num == portnums_pb2.PortNum.NODEINFO_APP:
                    if parsed.port_num == portnums_pb2.PortNum.POSITION_APP:
                        fields.add("position")
                    elif parsed.port_num in (
                        portnums_pb2.PortNum.TELEMETRY_APP,
                        portnums_pb2.PortNum.NODEINFO_APP,
                    ):
                        fields.update(json_format.MessageToDict(parsed.app_payload))
                await self._apply_mesh_packet_state(parsed, notify=False)
        contact = self._apply_node_contact(packet, live=False)
        if contact is not None and contact[3]:
            fields.update(contact[1])
        return fields

    def _note_restored_reading_owner(
        self, node_id: int, fields: Mapping[str, Any], existing: Mapping[str, Any]
    ) -> None:
        # restored readings keep the owner captured when they were saved,
        # even when the restored record itself is keyless; a known key the
        # replay established at the number stands
        restored_key = self._unconfirmed_live_node_keys.get(node_id)
        fields_user = fields.get("user")
        if not restored_key and isinstance(fields_user, Mapping):
            restored_key = fields_user.get("publicKey")
        existing_key = existing.get("user", {}).get("publicKey")
        if restored_key and existing_key in (None, restored_key):
            self._peer_reading_owners[node_id] = restored_key

    async def _commit_staged_reconnect_packets(self, staged: list[mesh_pb2.FromRadio]) -> None:
        # Apply the completed exchange in arrival order, then notify once per
        # node that is new or actually changed, with its final record. Known
        # nodes the dump merely repeats stay silent, so a reconnect re-dump
        # does not report the whole database as updated or discovered.
        # records as listeners last saw them, for nodes whose live fields are
        # about to be restored over the discard: the final record is compared
        # against these, not against the restored fields, or a retry
        # reporting the live value again would look unchanged and listeners
        # would keep whatever the interrupted dump last told them
        pre_restore: dict[int, dict[str, Any] | None] = {}
        kept_live_nodes: dict[int, dict[str, Any]] = {}
        if self._config_snapshot_unconfirmed:
            # the snapshot under this commit is the partial rebuild of a
            # startup exchange that never completed, not a confirmed one:
            # discard it, gateway fields included, so records only that
            # interrupted exchange reported do not survive into the snapshot
            # this completed exchange publishes. Fields live mesh traffic
            # set during it are not the exchange's, so they are merged back
            # once the staged records have replayed. They are not restored
            # first: a row restored ahead of the replay would let a stored
            # position or telemetry packet staged before that peer's record
            # land on it, where the replay alone drops it for want of a
            # row, pairing an older fix with the live receipt time as if
            # current. The flag stays set until the staged records are
            # applied, so a commit that fails partway is discarded again by
            # the next attempt, which restores the same live fields rather
            # than whatever the failed commit merged in.
            pre_restore = {
                node_id: copy.deepcopy(self._node_database.get(node_id)) for node_id in self._unconfirmed_live_nodes
            }
            # the saved fields belong to the peer that sent them, not to its
            # number: if this exchange, or a live announcement staged with
            # it, establishes a different public key at that number than the
            # owner captured when the fields were saved, a replacement peer
            # owns it now and the original's live fields must not be
            # published as the replacement's. The database record is not
            # that owner: a later record from the interrupted exchange can
            # have overwritten it since the fields were saved, and the
            # pre-restore record is kept only for the listener comparison
            # below. A missing key on either side establishes nothing, so
            # those fields are kept as before
            staged_keys = self._staged_peer_keys(staged)
            kept_live_nodes = {
                node_id: fields
                for node_id, fields in self._unconfirmed_live_nodes.items()
                if not (
                    (owner_key := self._unconfirmed_live_node_keys.get(node_id))
                    and (staged_key := staged_keys.get(node_id))
                    and staged_key != owner_key
                )
            }
            self._clear_config_snapshot()
        before: dict[int, dict[str, Any] | None] = {}
        # fields the replay itself set on a kept peer, so the merge below
        # only fills what the completed exchange did not report: a staged
        # value still on the final record wins over the saved live one,
        # exactly as it did when it overwrote the restored row. A staged
        # replacement's reading that a later announcement from the saved
        # owner cleaned off the record is no longer reported, though, so
        # the saved owner's own reading fills the gap it left
        staged_fields: dict[int, set[str]] = {}
        for packet in staged:
            touched = self._node_touched_by(packet)
            if touched is not None and touched not in before:
                before[touched] = pre_restore.pop(touched, copy.deepcopy(self._node_database.get(touched)))
            fields_set = await self._replay_staged_packet(packet)
            if touched in kept_live_nodes:
                staged_fields.setdefault(touched, set()).update(fields_set)

        for node_id, fields in kept_live_nodes.items():
            existing = self._node_database.get(node_id)
            if existing is None:
                existing = self._node_database[node_id] = copy.deepcopy(fields)
            else:
                for name, value in fields.items():
                    if name not in staged_fields.get(node_id, set()) or name not in existing:
                        existing[name] = copy.deepcopy(value)
                # a record the replay created for a node_info with no user of
                # its own holds only the presumptive placeholder: when neither
                # the exchange nor the live traffic reported a user, it is not
                # a value either of them set, so it does not survive the merge
                if (
                    "user" not in staged_fields.get(node_id, set())
                    and "user" not in fields
                    and existing.get("user") == self._presumptive_user(node_id)
                ):
                    del existing["user"]
            self._note_restored_reading_owner(node_id, fields, existing)

        # restored nodes the staged exchange never touched still compare
        # against their pre-restore records: one whose final record lost
        # dump-only fields has changed as far as listeners are concerned,
        # while one restored exactly as last seen stays silent
        before.update(pre_restore)
        # the completed exchange is applied, so the snapshot it built (or
        # merged into) is confirmed from here on. It does not confirm a slot
        # an acknowledged write left unconfirmed: the snapshot can predate
        # that queued write, so only an explicit read of the slot clears it
        self._confirm_config_snapshot()
        for node_id, previous in before.items():
            if self._node_database.get(node_id) != previous:
                await self._notify_node_update(node_id)

    @staticmethod
    def _node_touched_by(packet: mesh_pb2.FromRadio) -> int | None:
        if packet.HasField("node_info"):
            return packet.node_info.num
        # any mesh sender: its telemetry, position or announcement may change
        # the record even with rx_time 0, and a sender the exchange does not
        # create or change compares equal to its snapshot and stays silent
        parsed: Packet[Any] = Packet(packet)
        return parsed.from_id or None

    async def _process_node_info(self, packet: mesh_pb2.FromRadio) -> None:
        node_id = self._apply_node_info_record(packet)
        if node_id is not None:
            node = self.find_node(node_id) or MeshNode.stub_node(node_id)
            node_info_packet = FullNodeInfoPacket(packet)
            for listener in list(self._app_listeners[portnums_pb2.PortNum.NODEINFO_APP]):
                self._add_background_task(
                    listener(node, node_info_packet), name=f"app-listener-{portnums_pb2.PortNum.NODEINFO_APP}"
                )

        contact = self._apply_node_contact(packet)
        if contact is not None:
            # live contact with a peer the exchange reported: keep the
            # receipt fields it set, and only those, through a discard. An
            # announcement's receipt belongs to the peer announcing, whose
            # key the database record does not hold yet: this runs before
            # the packet's own state is applied, so the record still names
            # whoever held the number before it
            owner_key = None
            announcement = None
            if (
                packet.HasField("packet")
                and packet.packet.HasField("decoded")
                and packet.packet.decoded.portnum == portnums_pb2.PortNum.NODEINFO_APP
            ):
                announcement = self._parse_mesh_packet(packet)
                if announcement is not None:
                    owner_key = json_format.MessageToDict(announcement.app_payload).get("user", {}).get("publicKey")
            sender, updates, is_new, _applied = contact
            self._note_live_node_update(sender, updates, owner_key=owner_key)
            if announcement is not None:
                await self._apply_mesh_packet_state(announcement, notify=False)
            elif is_new:
                await self._notify_node_update(sender)

    def _clear_replaced_peer_readings(
        self, node_id: int, node: MutableMapping[str, Any], updates: Mapping[str, Any]
    ) -> None:
        """
        Drop the previous peer's readings when a different known key takes over its number.

        The previous peer is the retained readings' last known owner, not
        only the advertised key: a keyless update in between removes the
        key from the record without transferring its readings, so the
        owner is remembered separately and a keyless update leaves it
        standing. A known key in the update becomes the owner either way.
        """
        old_key = self._peer_reading_owners.get(node_id) or node.get("user", {}).get("publicKey")
        user = updates.get("user")
        new_key = user.get("publicKey") if isinstance(user, Mapping) else None
        if old_key and new_key and old_key != new_key:
            for name in _PEER_READING_FIELDS - updates.keys():
                node.pop(name, None)
        if new_key:
            self._peer_reading_owners[node_id] = new_key

    def _apply_node_info_record(self, packet: mesh_pb2.FromRadio) -> int | None:
        if not packet.HasField("node_info"):
            return None
        try:
            node_info_dict = {**node_info_defaults(), **json_format.MessageToDict(packet.node_info)}
            db_node = self._get_or_create_node(packet.node_info.num)
            if "viaMqtt" in db_node or "viaMqtt" in self._unconfirmed_live_nodes.get(packet.node_info.num, {}):
                node_info_dict.setdefault("viaMqtt", False)
            self._clear_replaced_peer_readings(packet.node_info.num, db_node, node_info_dict)
            db_node.update(node_info_dict)
        except Exception:
            self._logger.warning("Failed to process node info", exc_info=True)
            return None
        return packet.node_info.num

    def _apply_node_contact(
        self, packet: mesh_pb2.FromRadio, *, live: bool = True
    ) -> tuple[int, dict[str, Any], bool, bool] | None:
        """
        Update when and how a packet's sender was heard.

        Returns the sender, the fields the packet told, whether that is news
        (it has a time or changes a value) and whether the fields are on the
        record: a live packet carrying no identity of its own does not put
        its reception on a provisional record whose key disagrees with the
        saved live owner, so the fields are returned for keeping, not
        publishing. A staged replay is not live: nothing publishes until
        the commit's single final notify, by which the completed exchange
        has named the owner.
        """
        parsed: Packet[Any] = Packet(packet)
        # rx_time is 0 on packets the radio could not timestamp; writing it would
        # clobber a good lastHeard with the epoch.
        # Receipt of a replayed text is not contact with the original
        # sender: its header time describes the replay reaching this
        # gateway, so it must not refresh the sender's lastHeard (the
        # tracker judges location freshness from it). Every other packet,
        # Store & Forward heartbeat/history/stats included, is live
        # contact and updates as before.
        if (
            not parsed.from_id
            or parsed.from_id not in self._node_database
            or self._is_store_forward_text_replay(parsed)
        ):
            return None
        updates = self._contact_of(parsed)
        if not updates:
            return None
        node = self._node_database[parsed.from_id]
        # While the snapshot is unconfirmed, the record at a number can be
        # a provisional one a later dump record overwrote, naming a
        # different peer than the owner captured when live fields were
        # saved. A packet carrying no identity of its own cannot settle
        # which peer sent it, so its reception must not be published under
        # the provisional identity: keep it with the saved live fields for
        # recovery instead, and let the completed exchange name its owner.
        # An announcement identifies its sender, so it is not held back:
        # its own state replaces the record's user before any notify.
        owner_key = (
            self._unconfirmed_live_node_keys.get(parsed.from_id) if live and self._config_snapshot_unconfirmed else None
        )
        record_key = node.get("user", {}).get("publicKey")
        if (
            owner_key
            and record_key
            and owner_key != record_key
            and parsed.port_num != portnums_pb2.PortNum.NODEINFO_APP
        ):
            return parsed.from_id, updates, False, False
        is_new = bool(parsed.rx_time) or not updates.items() <= {"viaMqtt": False, **node}.items()
        if is_new:
            node.update(updates)
        return parsed.from_id, updates, is_new, True

    def _contact_of(self, packet: Packet[Any]) -> dict[str, Any]:
        """Return when a packet's sender was heard and, unless it is the gateway itself, how."""
        contact: dict[str, Any] = {"lastHeard": packet.rx_time} if packet.rx_time else {}
        is_gateway = self._connected_node_info is not None and packet.from_id == self._connected_node_info.my_node_num
        if packet.mesh_packet is not None and not is_gateway:
            contact.update(self._reception_of(packet.mesh_packet))
        return contact

    @staticmethod
    def _reception_of(packet: mesh_pb2.MeshPacket) -> dict[str, Any]:
        """
        Return how a packet reached the gateway, by the rules of NodeDB::updateFrom and getHopsAway in firmware.

        History that firmware 2.8 replays after connecting is marked as LoRa but has no RSSI. Its hops are limited to
        the gateway's own hop limit, so it says nothing about the reception.
        """
        measured = packet.HasField("rx_rssi")
        replayed = packet.transport_mechanism == mesh_pb2.MeshPacket.TransportMechanism.TRANSPORT_LORA and not measured
        if replayed or not packet.HasField("decoded"):
            return {}
        reception: dict[str, Any] = {"viaMqtt": packet.via_mqtt}
        if measured:
            reception["snr"] = packet.rx_snr
        hops_known = packet.hop_start or packet.decoded.HasField("bitfield")
        if hops_known and packet.hop_start >= packet.hop_limit:
            reception["hopsAway"] = packet.hop_start - packet.hop_limit
        return reception

    @staticmethod
    def _is_store_forward_text_replay(p: Packet[Any]) -> bool:
        if p.port_num != portnums_pb2.PortNum.STORE_FORWARD_APP:
            return False
        payload = p.app_payload
        return isinstance(payload, storeforward_pb2.StoreAndForward) and payload.rr in (
            storeforward_pb2.StoreAndForward.ROUTER_TEXT_DIRECT,
            storeforward_pb2.StoreAndForward.ROUTER_TEXT_BROADCAST,
        )

    def _get_or_create_node(self, node_num: int) -> MutableMapping[str, Any]:
        if node_num == self.BROADCAST_NUM:
            msg = "Broadcast Num is no valid node num"
            raise ValueError(msg)

        if node_num in self._node_database:
            return self._node_database[node_num]

        return self._create_db_node(node_num)

    @staticmethod
    def _presumptive_user(node_num: int) -> dict[str, Any]:
        presumptive_id = f"!{node_num:08x}"
        return {
            "id": presumptive_id,
            "longName": f"Meshtastic {presumptive_id[-4:]}",
            "shortName": f"{presumptive_id[-4:]}",
            "hwModel": "UNSET",
        }

    def _create_db_node(self, node_num: int, node_info: Mapping[str, Any] | None = None) -> MutableMapping[str, Any]:
        if node_info is None:
            # Create a minimal node db entry
            n = {"num": node_num, "user": self._presumptive_user(node_num)}
        else:
            n = {"num": node_num}
            n.update(node_info)

        self._node_database[node_num] = n
        user = n.get("user")
        if isinstance(user, Mapping) and user.get("publicKey"):
            self._peer_reading_owners[node_num] = user["publicKey"]

        return n

    async def node_info_stream(self) -> AsyncIterator[mesh_pb2.NodeInfo]:
        async for packet in self._listen():
            if packet.HasField("node_info"):
                yield packet.node_info

    async def packet_stream(self) -> AsyncIterator[mesh_pb2.MeshPacket]:
        async for packet in self._listen():
            if packet.HasField("packet"):
                yield packet.packet

    async def from_radio_stream(self) -> AsyncIterator[mesh_pb2.FromRadio]:
        async for packet in self._listen():
            yield packet

    async def forward_client_write(self, packet: bytes, to_radio: mesh_pb2.ToRadio) -> bool:
        """
        Forward another client's write (the TCP proxy's or the web client's) to the radio.

        It takes the same hold as Home Assistant's own writes: a client
        writing while a reconnect's identity check is still running would
        otherwise reach a replacement radio before it is refused, and be
        told the write succeeded.
        """
        await self._hold_outgoing_write()
        return await self._connection.forward(packet, to_radio)

    async def _listen(self) -> AsyncIterator[mesh_pb2.FromRadio]:
        with ClientApiConnectionPacketStreamListener() as listener:
            self._packet_stream_listeners.append(listener)
            try:
                async for packet in listener.packets():
                    yield packet
            finally:
                with contextlib.suppress(ValueError):
                    self._packet_stream_listeners.remove(listener)

    def _set_packet_loop_listening(self, *, listening: bool) -> None:
        if listening:
            self._packet_loop_listening.set()
        else:
            self._packet_loop_listening.clear()
        self._stream_ownership_changed.set()

    def _set_reconnect_active(self, *, active: bool) -> None:
        if active:
            self._reconnect_active.set()
        else:
            self._reconnect_active.clear()
        self._stream_ownership_changed.set()

    async def _note_packet_loop_listening(self) -> None:
        # listen() awaits this after registering the loop's stream listener
        self._set_packet_loop_listening(listening=True)

    async def _wait_for_reconnect_to_finish(self) -> None:
        while self._reconnect_active.is_set():
            self._stream_ownership_changed.clear()
            if not self._reconnect_active.is_set():
                break
            await self._stream_ownership_changed.wait()

    async def _pulse_identity_confirmation(self) -> None:
        async with self._identity_confirmation:
            self._identity_confirmation.notify_all()

    async def _hold_outgoing_write(self, *, only_during_exchange: bool = False) -> None:
        """
        Hold a write until the connected radio's identity is confirmed.

        Readiness alone does not prove the radio now on the transport: it
        stays set across a reconnect, whose staged exchange is only judged
        when it completes, so a write in that interval would go out through
        a replacement radio before it is refused. A startup exchange has
        not confirmed anything either. The write waits for the exchange
        that confirms the gateway, and fails if that gateway is refused
        instead of returning success for a text the wrong radio received.
        """
        if not getattr(self._connection, "is_connected", True) and not self.identity_refused:
            # no radio can receive the write, so it fails at once downstream
            # instead of holding through an outage
            return
        async with self._identity_confirmation:
            while (
                self.is_running
                and not self.identity_refused
                and (
                    self._reconnect_active.is_set()
                    or bool(self._pending_config_completions)
                    or (not only_during_exchange and not self._connected_node_ready.is_set())
                )
            ):
                await self._identity_confirmation.wait()
        if self.identity_refused:
            msg = "Gateway identity was refused"
            raise MeshGatewayIdentityError(msg)

    async def _wait_for_packet_loop_handover(self) -> None:
        """
        Wait until the packet loop is no longer consuming the stream.

        The reconnect exchange must not be sent while the loop's listener is
        still registered: the connection broadcasts every packet to every
        listener, so the loop would apply the exchange live next to the staging
        callback, unfinished records and all. The loop drops its session when
        it sees the reconnect take ownership; this waits for that drop. A loop
        that is not listening (it started this reconnect itself, it is between
        sessions, or there is no loop task) has nothing to hand over.
        """
        if asyncio.current_task() is self._packet_loop_task:
            return
        while self._packet_loop_listening.is_set():
            if self._packet_loop_task is not None and self._packet_loop_task.done():
                # the loop is gone; its listening flag is all that is left of it
                self._set_packet_loop_listening(listening=False)
                break
            self._stream_ownership_changed.clear()
            if not self._packet_loop_listening.is_set():
                break
            await self._stream_ownership_changed.wait()

    async def _next_packet_or_handover(
        self, stream: AsyncGenerator[mesh_pb2.FromRadio, None], *, may_drain: bool = True
    ) -> tuple[mesh_pb2.FromRadio | None, str | None]:
        """
        Return the next stream packet, or why this session is ending instead.

        A reconnect starting outside the packet loop takes ownership of the
        stream: the session ends as handed over rather than applying the
        exchange the reconnect is about to stage. A packet already queued in
        this session when ownership changes is still drained and delivered:
        the driver waits for this drop before sending its request, so a queued
        packet arrived before the exchange and cannot be part of it, and
        dropping it would lose live traffic (an MQTT proxy message among it)
        that nothing replays. The caller caps how many packets drain after a
        claim, so a busy stream cannot starve the waiting reconnect.
        """

        async def next_packet() -> mesh_pb2.FromRadio:
            return await anext(stream)

        packet_task = asyncio.create_task(next_packet())
        reconnect_task = asyncio.create_task(self._reconnect_active.wait())
        try:
            done, _pending = await asyncio.wait({packet_task, reconnect_task}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            packet_task.cancel()
            reconnect_task.cancel()
            # a packet task that already failed must not mask the cancellation
            # stop() is waiting on; its failure ends with the session either way
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await packet_task
            with contextlib.suppress(asyncio.CancelledError):
                await reconnect_task
            raise
        reconnect_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reconnect_task
        if packet_task not in done:
            if may_drain:
                # the claim won the race, but a packet queued before it takes a
                # few scheduler hops to surface through the listener; give it
                # those hops before deciding the session has nothing to drain
                try:
                    for _ in range(10):
                        if packet_task.done():
                            break
                        await asyncio.sleep(0)
                except BaseException:
                    packet_task.cancel()
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await packet_task
                    raise
            if not packet_task.done():
                packet_task.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await packet_task
                return None, "handed_over"
        try:
            return packet_task.result(), None
        except StopAsyncIteration:
            return None, "ended"
        except Exception:  # noqa: BLE001
            return None, "failed"

    async def _listen_while_running(self) -> AsyncGenerator[mesh_pb2.FromRadio, None]:
        # only allow one listener that performs reconnects
        async with self._listen_lock:
            if not self.is_running:
                raise ClientApiNotConnectedError

            while self.is_running:
                if self.identity_refused:
                    # terminal: park until stop() instead of reconnecting to the
                    # refused radio or spinning on its closed stream
                    await self._is_stopped.wait()
                    return
                if self._reconnect_active.is_set():
                    # a reconnect owns the stream and stages its exchange; the
                    # loop must not register a listener that would also receive
                    # (and live-apply) that exchange, so wait it out first
                    await self._wait_for_reconnect_to_finish()
                    continue

                stream = self._connection.listen(on_start=self._note_packet_loop_listening())
                outcome: str | None = "ended"
                drained_after_claim = 0
                try:
                    while self.is_running:
                        packet, outcome = await self._next_packet_or_handover(
                            stream, may_drain=drained_after_claim < _HANDOVER_DRAIN_MAX
                        )
                        if packet is None:
                            break
                        if self._reconnect_active.is_set():
                            drained_after_claim += 1
                        yield packet
                finally:
                    with contextlib.suppress(Exception):
                        await stream.aclose()
                    self._set_packet_loop_listening(listening=False)

                # however the session ended, a startup exchange waiting on it
                # lost the stream its completion would have arrived on
                self._fail_pending_config_completions()
                if outcome == "handed_over":
                    await self._wait_for_reconnect_to_finish()
                elif outcome == "failed":
                    await self._reconnect_while_running()

    async def _reconnect_while_running(self, *, force: bool = False) -> None:
        # Keep ownership across retry delays. A probe reconnecting during backoff
        # can report success while the packet loop is still asleep.
        if self.identity_refused:
            return
        in_progress = self._reconnect_lock.locked()
        async with self._reconnect_lock:
            if in_progress or self.identity_refused:
                return
            # claim the stream before touching the transport, and do not send
            # the config request until the packet loop has dropped its session:
            # staging is only sound while this callback is the sole consumer,
            # whoever started the reconnect
            self._set_reconnect_active(active=True)
            try:
                await self._wait_for_packet_loop_handover()
                await self._retry_connection(force=force)
            finally:
                self._set_reconnect_active(active=False)
                await self._pulse_identity_confirmation()

    async def _retry_connection(self, *, force: bool) -> None:
        force_reconnect = force
        reconnect_counter_max = 6
        reconnect_counter = -1
        if self.is_running:
            self._set_connection_state(ConnectionState.RECONNECTING)
        now = dt.datetime.now(tz=dt.UTC)
        self._previous_reconnects.append(now)
        recent_reconnects = [t for t in self._previous_reconnects if (now - t) <= dt.timedelta(seconds=30)]
        if len(recent_reconnects) >= reconnect_counter_max:
            backoff = float(random.randint(30, 60))  # noqa: S311
            self._logger.debug("Too many reconnects in last 30 seconds, waiting %.0f seconds", backoff)
            self._set_connection_state(ConnectionState.FAILED)
            await asyncio.sleep(backoff)
            force_reconnect = True

        while self.is_running and not self.identity_refused:
            if reconnect_counter < reconnect_counter_max:
                reconnect_counter += 1
            else:
                self._set_connection_state(ConnectionState.FAILED)
            reconnect_delay = float(random.randint(2**reconnect_counter, 2 ** (reconnect_counter + 1)))  # noqa: S311

            # staged per attempt and dropped with it: only a completed exchange
            # is committed, so a failed attempt cannot leave records behind
            exchange = _StagedReconnectExchange()
            try:
                self._logger.debug("Starting to reconnect")
                await asyncio.wait_for(self._connection.reconnect(force=force_reconnect), timeout=30)
                self._logger.debug("Reconnect connection succeeded, requesting config")

                # A broken stream can still report connected. If configuration fails,
                # the next attempt must reopen the transport.
                force_reconnect = True
                # The packet loop handed the stream over before this started, so
                # the exchange is staged here and committed below once it completes.
                configured = await asyncio.wait_for(
                    self._connection.request_config(
                        minimal=self.no_nodes,
                        on_packet=functools.partial(self._stage_reconnect_packet, exchange=exchange),
                    ),
                    timeout=_CONFIG_EXCHANGE_TIMEOUT_S,
                )
                # the identity decision binds to the connection this exchange came
                # from, checked before anything staged is committed or published;
                # a different radio is refused whole, never retried against
                if not self._staged_identity_matches(exchange, configured=configured):
                    await self._refuse_gateway_identity()
                    return
                if configured:
                    await self._commit_staged_reconnect_packets(exchange.packets)
            except asyncio.CancelledError:
                # stop() cancels whoever drives the reconnect; swallowing it
                # here would send a heartbeat driver back to its sleep/check
                # loop with is_running cleared, and stop() would wait on it
                # forever. The claim still clears in the caller's finally.
                self._logger.debug("Reconnecting cancelled", exc_info=True)
                raise
            except Exception:  # noqa: BLE001
                # with no further packet to rejudge on, a stale verdict
                # must not refuse the gateway a mid-exchange confirmation
                # just proved, nor retry against one it just ruled out
                self._rejudge_staged_identity_if_stale(exchange)
                if exchange.identity_mismatched:
                    await self._refuse_gateway_identity()
                    return
                self._logger.debug("Reconnecting failed, retrying in %.0f seconds", reconnect_delay)
            else:
                if configured:
                    self._connected_node_ready.set()
                    self._logger.debug("Reconnect finished")
                    self._set_connection_state(ConnectionState.CONNECTED)
                    return
                self._logger.debug("Configuration ended early, retrying in %.0f seconds", reconnect_delay)

            await asyncio.sleep(reconnect_delay)

    async def _restart_after_reboot(self) -> None:
        """Bring the interface back after the radio reported a reboot, retrying until it answers or stop() is called."""
        self._set_connection_state(ConnectionState.RECONNECTING)
        # subscribers of the packet streams outlive the restart, they do not resubscribe; a transport
        # that vanished with the reboot can refuse the disconnect, which must not end the restart
        try:
            await self._stop(close_packet_streams=False)
        except Exception:
            self._logger.debug("Stopping the rebooted radio's transport failed", exc_info=True)
        delay = _REBOOT_RESTART_RETRY_S
        while not self._stop_requested and not self.identity_refused:
            try:
                await self.start()
                # start() clears the node database and requests the config in the background
                ready = await asyncio.wait_for(self.connected_node_ready(), timeout=_REBOOT_CONFIG_TIMEOUT_S)
                if self.identity_refused:
                    return
                if not ready:
                    msg = "Rebooted radio did not become ready"
                    raise MeshInterfaceError(msg)  # noqa: TRY301
            except Exception:
                if self.identity_refused:
                    return
                self._logger.warning(
                    "Could not reconnect to the rebooted radio, retrying in %.0f seconds", delay, exc_info=True
                )
                self._set_connection_state(ConnectionState.FAILED)
                # drop a half-started attempt, the next start() opens the transport again
                try:
                    await self._stop(close_packet_streams=False)
                except Exception:
                    self._logger.debug("Stopping a half-started restart failed", exc_info=True)
                await asyncio.sleep(delay)
                delay = min(delay * 2, _REBOOT_RESTART_RETRY_MAX_S)
            else:
                self._set_connection_state(ConnectionState.CONNECTED)
                return

    async def _start_config(self) -> None:
        async with self._connected_node_config_lock:
            if self.identity_refused:
                return
            if self._connected_node_ready.is_set():
                # reconnect recovery completed an exchange while this waited for
                # the lock; checked here, with no await before the clear below,
                # so the recovered database cannot be cleared out from under it
                return
            if self._reconnect_active.is_set():
                # a reconnect claimed the stream after the caller checked; it owns
                # the exchange, and clearing the database here would discard the
                # last confirmed snapshot its staging is preserving. The caller
                # waits for it to finish and retries only if it did not recover.
                return
            self._connected_node_ready.clear()
            self._clear_config_snapshot()
            # the rebuild below is applied live by the packet loop and stays
            # unconfirmed until its completion response arrives; live fields
            # kept from an earlier unconfirmed rebuild were cleared with it
            self._config_snapshot_unconfirmed = True
            self._unconfirmed_live_nodes.clear()
            self._unconfirmed_live_node_keys.clear()

            # The packet loop is listening (start() waits for that) and applies
            # the exchange in stream order, so this only sends the request and
            # waits for the loop to reach the matching completion response.
            # Opening a second consumer for the exchange would give two writers
            # to the same database, unordered against each other.
            want_config_id = self._connection.next_want_config_id(self.no_nodes)
            completed: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
            self._pending_config_completions[want_config_id] = completed
            try:
                await self._connection.send_want_config(want_config_id)
                # bounded like the reconnect exchange: a loop that died or a
                # stream that stalls must not hold the config lock forever
                configured = await asyncio.wait_for(completed, timeout=_CONFIG_EXCHANGE_TIMEOUT_S)
            except TimeoutError:
                configured = False
                self._logger.debug("Config exchange timed out, node not ready")
            finally:
                self._pending_config_completions.pop(want_config_id, None)

            if self.identity_refused:
                # the packet loop identified and refused a different gateway
                # mid-exchange and failed this completion; the partial rebuild
                # is the refused radio's and is not served or retried
                self._node_database = {}
                self._peer_reading_owners.clear()
            elif configured and not self._gateway_identity_matches(*self._connected_gateway_identity(), pin=True):
                # readiness is the activation this exchange would publish, so the
                # identity decision is enforced here, on this connection; the
                # rebuilt database is the refused radio's and is not served
                self._node_database = {}
                self._peer_reading_owners.clear()
                await self._refuse_gateway_identity()
            elif configured:
                self._confirm_config_snapshot()
                self._connected_node_ready.set()
            else:
                # the stream ended before the exchange completed, so the node database just cleared
                # above is only partly rebuilt; signalling readiness would let the coordinator
                # replace its snapshot with the partial rebuild and strand the omitted nodes. The
                # snapshot stays marked unconfirmed, so whichever retry completes first -- this
                # exchange clearing it again, or a staged reconnect committing over it -- discards
                # the partial instead of publishing records only it reported.
                self._logger.debug("Config exchange did not complete, node not ready")
            await self._pulse_identity_confirmation()

    def _add_background_task(self, coro: Awaitable[Any], name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(cast("Coroutine[Any, Any, None]", coro), name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def send_time(self, node: int | None = None) -> None:
        now = dt.datetime.now(tz=dt.UTC)
        time_secs = int(now.timestamp())
        admin_message = admin_pb2.AdminMessage()
        admin_message.set_time_only = time_secs
        await self.send_admin_message_await_response(node=node, message=admin_message, expect_response=False)

    async def write_timezone_if_unset(self, zone: str, node: int | None = None) -> bool:
        # a zone already on the radio is the user's choice, and writing the device config restarts the radio
        async with self._device_config_lock:
            device_config = await self.request_device_config(node=node)
            if device_config.tzdef:
                return False

            tz_string = await asyncio.get_running_loop().run_in_executor(None, posix_tz_string, zone)
            if tz_string is None:
                return False

            device_config.tzdef = tz_string
            await self.write_device_config(device_config, node=node)
            return True

    async def request_connection_status(
        self,
        node: int | None = None,
        *,
        timeout: float = UNDEFINED,  # noqa: ASYNC109
    ) -> connection_status_pb2.DeviceConnectionStatus:
        admin_message = admin_pb2.AdminMessage()
        admin_message.get_device_connection_status_request = True

        response = await self.send_admin_message_await_response(
            node=node, message=admin_message, timeout=timeout, expect_response=True
        )
        return response.app_payload.get_device_connection_status_response

    async def request_device_config(self, node: int | None = None) -> config_pb2.Config.DeviceConfig:
        admin_message = admin_pb2.AdminMessage()
        admin_message.get_config_request = admin_pb2.AdminMessage.ConfigType.DEVICE_CONFIG

        response = await self.send_admin_message_await_response(node=node, message=admin_message)

        return response.app_payload.get_config_response.device

    async def write_device_config(self, lora: config_pb2.Config.DeviceConfig, node: int | None = None) -> None:
        admin_message = admin_pb2.AdminMessage()
        config = config_pb2.Config()
        config.device.CopyFrom(lora)
        admin_message.set_config.CopyFrom(config)

        await self.send_admin_message_await_response(node=node, message=admin_message, expect_response=False)

    async def request_lora_config(self, node: int | None = None) -> config_pb2.Config.LoRaConfig:
        admin_message = admin_pb2.AdminMessage()
        admin_message.get_config_request = admin_pb2.AdminMessage.ConfigType.LORA_CONFIG

        response = await self.send_admin_message_await_response(node=node, message=admin_message)

        return response.app_payload.get_config_response.lora

    async def write_lora_config(self, lora: config_pb2.Config.LoRaConfig, node: int | None = None) -> None:
        admin_message = admin_pb2.AdminMessage()
        config = config_pb2.Config()
        config.lora.CopyFrom(lora)
        admin_message.set_config.CopyFrom(config)

        await self.send_admin_message_await_response(node=node, message=admin_message, expect_response=False)

    async def _request_own(self, message: admin_pb2.AdminMessage, response: str) -> admin_pb2.AdminMessage:
        """Ask the own node for a setting. A connection that ended, or another response than this one, is an error."""
        answer = await self.send_admin_message_await_response(node=None, message=message)
        if answer is None:
            msg = "The connection ended before the node answered"
            raise MeshInterfaceRequestError(msg)
        reply = answer.app_payload
        # an absent response reads as an empty one, and written back it would reset every setting it holds
        if not isinstance(reply, admin_pb2.AdminMessage) or not reply.HasField(response):  # type: ignore[arg-type]
            raise MeshInterfaceRequestError(_UNEXPECTED_ANSWER)
        return reply

    @staticmethod
    @contextlib.contextmanager
    def _verifying() -> Iterator[None]:
        """Say about a failed read of what the node stored that the change itself was sent."""
        try:
            yield
        except MeshtasticError as e:  # also a connection that ended meanwhile
            msg = f"The node acknowledged the change, but it could not be verified: {e}"
            raise MeshInterfaceRequestError(msg) from e

    async def _write_own(self, message: admin_pb2.AdminMessage) -> None:
        """Send a change to the own node; an acknowledgement alone does not prove that it was stored."""
        answer = await self.send_admin_message_await_response(node=None, message=message, expect_response=False)
        if answer is None:
            msg = "The connection ended before the change was acknowledged"
            raise MeshInterfaceRequestError(msg)

    def max_long_name_bytes(self) -> int:
        """Bytes of a long name the own node keeps: 24 since firmware 2.8 (``clampLongName``), 39 before."""
        return 24 if self._firmware_limits_precision() else 39

    async def write_names(self, *, long_name: str | None = None, short_name: str | None = None) -> None:
        """
        Rename the own node; a name left out stays.

        ``AdminModule::handleSetOwner`` also takes over the licensed and unmessagable flags of the message, so the
        change starts from the user the node has now. It is read back, as the firmware can shorten a name. The node
        restarts a few seconds after a change (``saveChanges``).
        """
        request = admin_pb2.AdminMessage(get_owner_request=True)
        user = mesh_pb2.User()
        user.CopyFrom((await self._request_own(request, "get_owner_response")).get_owner_response)
        if long_name is not None:
            user.long_name = long_name
        if short_name is not None:
            user.short_name = short_name
        await self._write_own(admin_pb2.AdminMessage(set_owner=user))
        with self._verifying():
            stored = (await self._request_own(request, "get_owner_response")).get_owner_response
        assert self._connected_node_info is not None  # noqa: S101  # the node just answered
        node_id = self._connected_node_info.my_node_num
        # the node does not announce the change to its own client, so mirror it in the local node database
        # the flags the message also sets are absent from the stored user while they are off
        flags = ("isLicensed", "isUnmessagable")
        user_now = self._node_database.get(node_id, {}).get("user", {})
        known = {name: value for name, value in user_now.items() if name not in flags}
        await self._node_database_update(node_id, user={**known, **json_format.MessageToDict(stored)})
        if (stored.long_name, stored.short_name) != (user.long_name, user.short_name):
            msg = f'The node did not store the names as requested, it is now "{stored.long_name}" ({stored.short_name})'
            raise MeshInterfaceRequestError(msg)

    async def _request_own_config(
        self, config_type: admin_pb2.AdminMessage.ConfigType.ValueType, part: str
    ) -> config_pb2.Config:
        """Read a part of the own node's settings and refresh the local copy with it."""
        # get_config_request holds an enum whose default, DEVICE_CONFIG, still has to be sent
        request = admin_pb2.AdminMessage(get_config_request=config_type)
        config = (await self._request_own(request, "get_config_response")).get_config_response
        if not config.HasField(part):  # type: ignore[arg-type]
            raise MeshInterfaceRequestError(_UNEXPECTED_ANSWER)
        self._process_connected_node_config(config)
        return config

    async def write_role(self, role: config_pb2.Config.DeviceConfig.Role.ValueType) -> None:
        """
        Change the role of the own node, which restarts it.

        ``AdminModule::handleSetConfig`` replaces the whole device config, so the change starts from the one the node
        has now. It is read back, as the firmware can store another role than the requested one.
        """
        config_type = admin_pb2.AdminMessage.ConfigType.DEVICE_CONFIG
        config = config_pb2.Config()
        async with self._device_config_lock:
            config.device.CopyFrom((await self._request_own_config(config_type, "device")).device)
            config.device.role = role
            await self._write_own(admin_pb2.AdminMessage(set_config=config))
            with self._verifying():
                stored = (await self._request_own_config(config_type, "device")).device
        assert self._connected_node_info is not None  # noqa: S101  # the node just answered
        node_id = self._connected_node_info.my_node_num
        # the node does not announce the change to its own client, so mirror it in the local node database
        user = self._node_database.get(node_id, {}).get("user")
        if user:
            others = {name: value for name, value in user.items() if name != "role"}
            role_now = json_format.MessageToDict(mesh_pb2.User(role=stored.role))  # without the default role, CLIENT
            await self._node_database_update(node_id, user={**others, **role_now})
        if stored.role != role:
            name = config_pb2.Config.DeviceConfig.Role.Name(stored.role)
            msg = f"The node did not store the role as requested, it is now {name}"
            raise MeshInterfaceRequestError(msg)

    def lora_region_presets(self) -> mesh_pb2.LoRaRegionPresetMap | None:
        """Return the modem presets each region allows, which the node reports since firmware 2.8."""
        return self._lora_region_presets

    @property
    def may_be_renumbered(self) -> bool:
        """Whether a change was sent that can give the node another number, under which it has to be set up again."""
        return self._may_be_renumbered

    async def write_lora_settings(
        self,
        *,
        region: config_pb2.Config.LoRaConfig.RegionCode.ValueType | None = None,
        modem_preset: config_pb2.Config.LoRaConfig.ModemPreset.ValueType | None = None,
        hop_limit: int | None = None,
    ) -> None:
        """
        Change LoRa settings of the own node; one left out stays.

        ``AdminModule::handleSetConfig`` replaces the whole LoRa config, so the change starts from the one the node has
        now. It is read back, as the firmware corrects or drops what it does not allow. The first region gives a node
        with firmware 2.8 its key and with it another number (``NodeDB::ensurePkiIdentity``), under which this
        connection does not know it, see ``may_be_renumbered``.
        """
        config_type = admin_pb2.AdminMessage.ConfigType.LORA_CONFIG
        before = (await self._request_own_config(config_type, "lora")).lora
        config = config_pb2.Config()
        config.lora.CopyFrom(before)
        if region is not None:
            config.lora.region = region
        if modem_preset is not None:
            config.lora.modem_preset = modem_preset
            config.lora.use_preset = True
        if hop_limit is not None:
            config.lora.hop_limit = hop_limit
        wanted = (config.lora.region, config.lora.use_preset, config.lora.modem_preset)
        if wanted != (before.region, before.use_preset, before.modem_preset):
            # the slots depend on region and bandwidth (RadioInterface::frequencySlotCount), 0 lets the firmware choose
            config.lora.channel_num = 0
        is_first_region = before.region == config_pb2.Config.LoRaConfig.RegionCode.UNSET != config.lora.region
        if is_first_region and self._firmware_limits_precision():
            # known before it is sent, as the node can make the change without its acknowledgement arriving
            self._may_be_renumbered = True
            await self._write_own(admin_pb2.AdminMessage(set_config=config))
            return
        try:
            await self._write_own(admin_pb2.AdminMessage(set_config=config))
            with self._verifying():
                stored = (await self._request_own_config(config_type, "lora")).lora
        except MeshInterfaceRequestError:
            # The node can have made the change nonetheless. It reports its settings by itself only after a restart,
            # which not every change here needs, so ask once more for the ones in use.
            with contextlib.suppress(MeshtasticError):
                await self._request_own_config(config_type, "lora")
            raise
        if (stored.region, stored.use_preset, stored.modem_preset, stored.hop_limit) != (
            *wanted,
            config.lora.hop_limit,
        ):
            names = config_pb2.Config.LoRaConfig
            msg = (
                f"The node did not store the settings as requested, it now uses region "
                f"{names.RegionCode.Name(stored.region)}, modem preset {names.ModemPreset.Name(stored.modem_preset)} "
                f"and hop limit {stored.hop_limit}"
            )
            raise MeshInterfaceRequestError(msg)

    async def _write_remote_channel(
        self, channel: channel_pb2.Channel, node: int, admin_message: admin_pb2.AdminMessage
    ) -> channel_pb2.Channel:
        """Store a channel on another node and return it as that node stored it."""
        await self.send_admin_message_await_response(node=node, message=admin_message, expect_response=False)
        stored = await self.request_channel(channel.index, node=node)
        before = []
        if channel.index and stored.role != channel_pb2.Channel.Role.PRIMARY and not stored.settings.psk:
            # a secondary channel without a key uses the primary's, so the
            # remote primary decides whether this one is public or private
            before = [await self.request_channel(0, node=node)]
        if not self._has_stored(channel, stored, before, is_acknowledged=True):
            msg = f"The node did not store channel {channel.index} as requested"
            raise MeshInterfaceRequestError(msg)
        return stored

    async def write_channel(self, channel: channel_pb2.Channel, node: int | None = None) -> channel_pb2.Channel:
        """
        Store a channel on ``node`` (default: own node) and return it as the node stored it.

        The firmware applies it without a reboot, but sends no success reply for ``set_channel``
        (AdminModule::handleSetChannel only stores it), so the delivery acknowledgement alone does
        not prove the change was accepted: a rejected write can still be acknowledged. An
        acknowledged change is read back and compared before it counts as saved, and only the
        readback enters the local copy. When the own node does not confirm the change, the channel
        is read back too, and the change only fails if the node does not have it. A readback without
        an answer is repeated, in the background once the change has failed. Until the outcome is
        known, texts wait that would go out on a channel the change replaces.
        """
        admin_message = admin_pb2.AdminMessage()
        admin_message.set_channel.CopyFrom(channel)
        if node is not None:
            return await self._write_remote_channel(channel, node, admin_message)
        before = list(self._connected_node_channels or [])
        write = self._start_channel_write(channel)
        try:
            await self._send_channel_write(admin_message)
        except (MeshRoutingError, MeshGatewayIdentityError):
            self._settle_channel_write(channel.index, write)
            self._resolve_channel_write(channel.index, write)
            self._start_channel_confirmation(channel.index)
            raise
        except asyncio.CancelledError:
            self._start_channel_read_back(channel.index, write)
            raise
        except Exception:
            confirmed = await self._wait_for_channel_read_back(channel.index, write)
            if confirmed is None:
                raise
            is_stored = self._has_stored(channel, confirmed, before)
            self._confirm_channel_write(channel.index, write, confirmed)
            if not is_stored:
                raise
            self._logger.debug("Channel %s was changed, but its confirmation got lost", channel.index)
            return confirmed
        write.is_acknowledged = True
        if write.is_superseded:
            # a newer change of the slot superseded this one while it waited
            # for its acknowledgement, so nothing has confirmed this change;
            # it stays unresolved until a read settles the slot, and the
            # newer change's tracking is left untouched
            msg = f"Channel {channel.index} was superseded by a newer change before it was confirmed"
            raise MeshInterfaceRequestError(msg)
        if self._channel_writes.get(channel.index) is not write:
            # a read of the slot already settled this change while it waited
            # for its acknowledgement, but that read can predate the write
            # reaching the radio, so compare what it showed before reporting
            # the change saved; with no readback kept, nothing confirms it
            settled = write.read_back
            if settled is None or not self._has_stored(channel, settled, before, is_acknowledged=True):
                msg = f"The node did not store channel {channel.index} as requested"
                raise MeshInterfaceRequestError(msg)
            return settled
        # acknowledged: read the slot back before counting it saved, as the
        # acknowledgement can arrive even when the radio rejected the write
        stored = await self._read_acknowledged_channel(channel.index, write)
        is_stored = self._has_stored(channel, stored, before, is_acknowledged=True)
        self._confirm_channel_write(channel.index, write, stored)
        if not is_stored:
            msg = f"The node did not store channel {channel.index} as requested"
            raise MeshInterfaceRequestError(msg)
        return stored

    def _has_stored(
        self,
        channel: channel_pb2.Channel,
        stored: channel_pb2.Channel,
        before: list[channel_pb2.Channel],
        *,
        is_acknowledged: bool = False,
    ) -> bool:
        """
        Say whether ``stored`` is what the own node, with the channels ``before``, made of ``channel``.

        A limited position precision counts when the slot has changed, or when an acknowledged
        change on firmware that limits it reads back unchanged at the limit: older firmware keeps
        the requested precision, and a lost acknowledgement proves nothing, so an unchanged slot
        there means that the change got lost.
        """
        after = [*(c for c in before if c.index != channel.index), stored]
        _, key = self._channel_identity(channel.index, after) or ("", b"")
        expected = _as_stored(
            channel,
            limits_precision=(stored not in before or (is_acknowledged and self._firmware_limits_precision()))
            and _is_public_key(key)
            and stored.settings.module_settings.position_precision == _MAX_PUBLIC_POSITION_PRECISION,
            keeps_aead=key not in (b"", b"\x00") or stored.settings.use_aead,
        )
        # Channels::fixupChannel stores the full default key as its one-byte
        # index, but a radio may also return it exactly as it received it
        if {channel.settings.psk, stored.settings.psk} <= {_DEFAULT_PSK, b"\x01"}:
            expected.settings.psk = stored.settings.psk
        return _without_empty_settings(stored) == _without_empty_settings(expected)

    def _firmware_limits_precision(self) -> bool:
        """Say whether the gateway's firmware limits a public channel's position precision (2.8 and later)."""
        metadata = self._connected_node_metadata
        if metadata is None:
            return False
        parts = metadata.firmware_version.split(".")
        try:
            version = (int(parts[0]), int(parts[1]))
        except (IndexError, ValueError):
            return False
        return version >= (2, 8)

    async def _send_channel_write(self, message: admin_pb2.AdminMessage) -> None:
        """Send a change to the own node; a connection that ended without an answer has not confirmed it."""
        answer = await self.send_admin_message_await_response(node=None, message=message, expect_response=False)
        if answer is None:
            msg = "The connection ended before the change was acknowledged"
            raise MeshInterfaceRequestError(msg)

    def _start_channel_write(self, channel: channel_pb2.Channel) -> _ChannelWrite:
        before = self._connected_node_channels or []
        after = [*(c for c in before if c.index != channel.index), channel]
        replaces = {
            c.index for c in after if self._channel_identity(c.index, after) != self._channel_identity(c.index, before)
        }
        earlier = self._channel_writes.get(channel.index)
        if earlier is not None:
            replaces |= earlier.replaces
            earlier.is_superseded = True
            self._settle_channel_write(channel.index, earlier)
        self._channel_revisions[channel.index] += 1
        write = self._channel_writes[channel.index] = _ChannelWrite(replaces)
        self._unresolved_channel_writes.setdefault(channel.index, set()).add(write)
        return write

    def _settle_channel_write(self, index: int, write: _ChannelWrite) -> None:
        """End a change whose outcome is known; a newer change of the channel stays open."""
        write.settled.set()
        if self._channel_writes.get(index) is write:
            del self._channel_writes[index]

    def _is_channel_write_unresolved(self, index: int, write: _ChannelWrite) -> bool:
        return write in self._unresolved_channel_writes.get(index, set())

    def _resolve_channel_write(self, index: int, write: _ChannelWrite) -> None:
        """Mark one change's outcome known; other changes of the slot stay unresolved."""
        if (unresolved := self._unresolved_channel_writes.get(index)) is not None:
            unresolved.discard(write)
            if not unresolved:
                del self._unresolved_channel_writes[index]

    def _resolve_channel_slot(self, index: int) -> None:
        """Mark a slot confirmed by a read, settling every change still outstanding on it."""
        self._unresolved_channel_writes.pop(index, None)
        self._unconfirmed_channel_slots.discard(index)

    def _confirm_channel_write(self, index: int, write: _ChannelWrite, stored: channel_pb2.Channel) -> None:
        """
        Record what a read of the slot showed for a change whose outcome it settles.

        With no newer change open, the read confirms the slot itself, so it enters the
        local copy and every outstanding change is settled. With a newer change open,
        only this change is settled; the slot stays unresolved until the newer one is.
        """
        read_back = channel_pb2.Channel()
        read_back.CopyFrom(stored)
        write.read_back = read_back
        if self._channel_writes.get(index) is None and self._is_channel_write_unresolved(index, write):
            self._store_connected_node_channel(stored)
            self._resolve_channel_slot(index)
        else:
            self._resolve_channel_write(index, write)

    def _drop_channel_write(self, index: int) -> None:
        if (write := self._channel_writes.get(index)) is not None:
            write.is_dropped = True
            if write.is_acknowledged and self._is_channel_write_unresolved(index, write):
                self._unconfirmed_channel_slots.add(index)
            self._resolve_channel_write(index, write)
            self._settle_channel_write(index, write)

    def _channel_write_replacing(self, index: int) -> _ChannelWrite | None:
        return next((write for write in self._channel_writes.values() if index in write.replaces), None)

    def _start_channel_read_back(self, index: int, write: _ChannelWrite) -> asyncio.Task[channel_pb2.Channel | None]:
        """Read what a channel became, in a task of its own that also finishes when the change is cancelled."""
        return self._add_background_task(self._read_channel_back(index, write), name="channel-read-back")

    async def _read_acknowledged_channel(self, index: int, write: _ChannelWrite) -> channel_pb2.Channel:
        """Read an acknowledged change back; a read that fails is repeated like one after a lost confirmation."""
        try:
            async with asyncio.timeout(_CHANNEL_READ_TIMEOUT_S):
                return await self.request_channel(index)
        except asyncio.CancelledError:
            self._start_channel_read_back(index, write)
            raise
        except Exception as err:
            read_back = await self._wait_for_channel_read_back(index, write)
            if read_back is not None:
                return read_back
            if isinstance(err, TimeoutError):
                msg = f"Channel {index} could not be read back after the change"
                raise MeshInterfaceRequestError(msg) from err
            raise

    async def _wait_for_channel_read_back(self, index: int, write: _ChannelWrite) -> channel_pb2.Channel | None:
        """Read a channel back; without an answer in time, return None and go on reading in the background."""
        read_back = self._start_channel_read_back(index, write)
        done, _ = await asyncio.wait([read_back], timeout=_CHANNEL_READ_TIMEOUT_S)
        return read_back.result() if done and not read_back.cancelled() else None

    async def _read_channel_back(self, index: int, write: _ChannelWrite) -> channel_pb2.Channel | None:
        """
        Read what a channel became after an unconfirmed change, until the radio answers.

        The channels a reconnect reports can still be the old ones: firmware queues the change
        (``Router::enqueueReceivedMessage``), but not the config request. It queues a read of the channel too, so that
        one is answered after the change. A newer change of the channel ends this, as it has a read-back of its own.
        """
        if self._channel_writes.get(index) is not write:
            return None
        while self.is_running and not self.identity_refused:
            try:
                return await self.request_channel(index, timeout=_CHANNEL_READ_TIMEOUT_S)
            except Exception:
                self._logger.debug("Could not read channel %s back, trying again", index, exc_info=True)
            if self._channel_writes.get(index) is not write:
                return None
            await self._wait_before_channel_read()
            if self._channel_writes.get(index) is not write:
                return None
        self._drop_channel_write(index)
        return None

    async def _wait_before_channel_read(self) -> None:
        if self._connection.is_connected:
            await asyncio.sleep(_CHANNEL_READ_RETRY_S)
        else:
            await self._reconnect_while_running()

    def _start_channel_confirmation(self, index: int) -> None:
        """Read a slot that is still not confirmed after its changes ended, so that texts on it are sent again."""
        if (running := self._channel_confirmations.get(index)) is None or running.done():
            self._channel_confirmations[index] = self._add_background_task(
                self._confirm_channel_slot(index), name="channel-confirmation"
            )

    async def _confirm_channel_slot(self, index: int) -> None:
        """
        Read a slot until the radio answers.

        A change of the slot that is open reads it itself, and its outcome must not come from a read sent before it.
        """
        await self._connected_node_ready.wait()
        while self.is_running and not self.identity_refused:
            if (write := self._channel_writes.get(index)) is not None:
                await write.settled.wait()
            elif index in self._unconfirmed_channel_slots or index in self._unresolved_channel_writes:
                try:
                    await self.request_channel(index, timeout=_CHANNEL_READ_TIMEOUT_S)
                except Exception:
                    self._logger.debug("Could not read channel %s, trying again", index, exc_info=True)
                    await self._wait_before_channel_read()
            else:
                return

    async def request_channel(
        self,
        index: int,
        node: int | None = None,
        *,
        timeout: float = UNDEFINED,  # noqa: ASYNC109
    ) -> channel_pb2.Channel:
        """
        Read a channel back from ``node`` (default: own node) and refresh the local copy.

        The copy stays as it is when a change of the channel started meanwhile, even one that is finished by now, as the
        answer can be from before it.
        """
        write = self._channel_writes.get(index)
        revision = self._channel_revisions[index]
        admin_message = admin_pb2.AdminMessage()
        admin_message.get_channel_request = index + 1
        response = await self.send_admin_message_await_response(node=node, message=admin_message, timeout=timeout)
        channel = response.app_payload.get_channel_response
        if not response.app_payload.HasField("get_channel_response") or channel.index != index:
            msg = "Response did not identify the requested channel"
            raise MeshInterfaceRequestError(msg)
        is_current = self._channel_writes.get(index) is write and self._channel_revisions[index] == revision
        if node is None and is_current:
            self._store_connected_node_channel(channel)
            self._resolve_channel_slot(index)
        return channel

    def _store_connected_node_channel(self, channel: channel_pb2.Channel) -> None:
        if (write := self._channel_writes.get(channel.index)) is not None:
            read_back = channel_pb2.Channel()
            read_back.CopyFrom(channel)
            write.read_back = read_back
            self._settle_channel_write(channel.index, write)
        if self._connected_node_channels is None:
            return
        while len(self._connected_node_channels) <= channel.index:
            self._connected_node_channels.append(channel_pb2.Channel(index=len(self._connected_node_channels)))
        stored = channel_pb2.Channel()
        stored.CopyFrom(channel)
        self._connected_node_channels[channel.index] = stored

    async def set_favorite_node(self, node_id: int, *, favorite: bool = True, node: int | None = None) -> None:
        """Mark ``node_id`` as a favorite (or remove the mark) in the node database of ``node`` (default: own node)."""
        admin_message = admin_pb2.AdminMessage()
        if favorite:
            admin_message.set_favorite_node = node_id
        else:
            admin_message.remove_favorite_node = node_id

        await self.send_admin_message_await_response(node=node, message=admin_message, expect_response=False)

        if node is None:
            # the device does not announce the change, mirror it in the local copy of the node database (which
            # may not have the node yet, e.g. a sender only known from its messages)
            self._get_or_create_node(node_id)
            await self._node_database_update(node_id, isFavorite=favorite)

    async def set_ignored_node(self, node_id: int, *, ignored: bool = True, node: int | None = None) -> None:
        """Let ``node`` (default: own node) drop everything it receives from ``node_id``, or stop doing so."""
        admin_message = admin_pb2.AdminMessage()
        if ignored:
            admin_message.set_ignored_node = node_id
        else:
            admin_message.remove_ignored_node = node_id

        if node is not None:
            await self.send_admin_message_await_response(node=node, message=admin_message, expect_response=False)
            return

        notifications: list[str] = []
        answer = await self.send_admin_message_await_response(
            node=None,
            message=admin_message,
            expect_response=False,
            notification_callback=lambda notification: notifications.append(notification.message),
        )
        if answer is None:
            msg = "The connection ended before the gateway confirmed the change"
            raise MeshInterfaceRequestError(msg)
        # firmware 2.8 acknowledges a request it refuses, after a warning (``NodeDB::PROTECTED_CAP_WARN_FMT``)
        refusal = f"Can't ignore 0x{node_id:08x}"
        if refused := next((text for text in notifications if text.startswith(refusal)), None):
            raise MeshInterfaceRequestError(refused)

        # the device does not announce the change, mirror it in the local copy of the node database
        if ignored:
            self._forget_ignored_node_data(node_id)
        await self._node_database_update(node_id, isIgnored=ignored)

    def _forget_ignored_node_data(self, node_id: int) -> None:
        """Drop what the firmware deletes about a node it starts to ignore (``AdminModule``, ``set_ignored_node``)."""
        known = self._node_database.get(node_id)
        if known is None:
            return
        for name in ("position", "deviceMetrics"):
            known.pop(name, None)
        if self._firmware_limits_precision():
            known.pop("environmentMetrics", None)  # NodeDB::eraseNodeSatellites, which keeps the public key
        elif "user" in known:
            known["user"] = {name: value for name, value in known["user"].items() if name != "publicKey"}

    async def request_telemetry(
        self,
        node: int | MeshNode,
        telemetry_type: TelemetryType,
        timeout: float = UNDEFINED,  # noqa: ASYNC109
    ) -> telemetry_pb2.Telemetry:
        telemetry = telemetry_pb2.Telemetry()

        if telemetry_type == TelemetryType.DEVICE_METRICS:
            telemetry.device_metrics.CopyFrom(telemetry_pb2.DeviceMetrics())
        elif telemetry_type == TelemetryType.ENVIRONMENT_METRICS:
            telemetry.environment_metrics.CopyFrom(telemetry_pb2.EnvironmentMetrics())
        elif telemetry_type == TelemetryType.AIR_QUALITY_METRICS:
            telemetry.air_quality_metrics.CopyFrom(telemetry_pb2.AirQualityMetrics())
        elif telemetry_type == TelemetryType.POWER_METRICS:
            telemetry.power_metrics.CopyFrom(telemetry_pb2.PowerMetrics())
        else:
            msg = "Invalid telemetry type"
            raise ValueError(msg)

        response = await self._send_message_await_response(
            node=node.id if isinstance(node, MeshNode) else node,
            message=telemetry,
            port_num=portnums_pb2.PortNum.TELEMETRY_APP,
            want_response=True,
            timeout=timeout,
        )
        return response.app_payload

    async def request_position(
        self,
        node: int | MeshNode,
        timeout: float = UNDEFINED,  # noqa: ASYNC109
    ) -> telemetry_pb2.Telemetry:
        position = mesh_pb2.Position()
        response = await self._send_message_await_response(
            node=node.id if isinstance(node, MeshNode) else node,
            message=position,
            port_num=portnums_pb2.PortNum.POSITION_APP,
            want_response=True,
            timeout=timeout,
        )
        return response.app_payload

    async def _send_message_await_response(  # noqa: PLR0913
        self,
        node: int,
        message: Message | bytes,
        port_num: portnums_pb2.PortNum.ValueType,
        channel_index: int | None = None,
        from_node: int | None = None,
        *,
        want_response: bool = False,
        timeout: float = UNDEFINED,  # noqa: ASYNC109
        notification_callback: Callable[[mesh_pb2.ClientNotification], None] | None = None,
    ) -> Packet:
        await self._hold_outgoing_write()
        actual_timeout = (
            timeout if timeout is not UNDEFINED else (self._response_timeout if want_response else self._ack_timeout)
        )
        ack_received = asyncio.Event()
        error_queue: asyncio.Queue[MeshRoutingError] = asyncio.Queue()

        async def on_ack(packet: Packet[mesh_pb2.Routing]) -> None:
            ack_received.set()
            if packet.app_payload.error_reason != mesh_pb2.Routing.Error.NONE:
                error_queue.put_nowait(MeshRoutingError(packet.app_payload.error_reason))

        abort_on_error_task = asyncio.create_task(error_queue.get())
        send_packet_task = asyncio.create_task(
            self._connection.send_mesh_packet(
                to_node=node,
                message=message,
                port_num=port_num,
                priority=mesh_pb2.MeshPacket.Priority.RELIABLE,
                ack=True,
                want_response=want_response,
                channel_index=channel_index,
                from_node=from_node,
                ack_callback=on_ack,
                notification_callback=notification_callback,
            )
        )

        try:
            done, _ = await asyncio.wait(
                [abort_on_error_task, send_packet_task], timeout=actual_timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if abort_on_error_task in done:
                raise abort_on_error_task.result()
            if send_packet_task in done:
                return cast("Packet", send_packet_task.result())
            if not ack_received.is_set():
                msg = f"No acknowledgement received within {actual_timeout} seconds"
                raise MeshInterfaceRequestError(msg)
            msg = f"No response received within {actual_timeout} seconds"
            raise MeshInterfaceRequestError(msg)
        finally:  # also when the request itself is cancelled
            abort_on_error_task.cancel()
            send_packet_task.cancel()

    async def send_admin_message(
        self, node: int, message: admin_pb2.AdminMessage, *, ack: bool = True
    ) -> Packet | None:
        await self._hold_outgoing_write()
        return await self._connection.send_mesh_packet(
            channel_index=self._get_admin_channel_index(node=node),
            to_node=node,
            message=message,
            port_num=portnums_pb2.PortNum.ADMIN_APP,
            priority=MeshPacket.Priority.RELIABLE,
            want_response=ack,
            ack=ack,
        )

    async def send_admin_message_await_response(
        self,
        node: int | None,
        message: admin_pb2.AdminMessage,
        *,
        timeout: float = UNDEFINED,  # noqa: ASYNC109
        expect_response: bool = True,
        notification_callback: Callable[[mesh_pb2.ClientNotification], None] | None = None,
    ) -> Packet[admin_pb2.AdminMessage]:
        if node is None:
            if not await self.connected_node_ready():
                msg = "Gateway identity was refused"
                raise MeshGatewayIdentityError(msg)
            assert self._connected_node_info is not None  # noqa: S101  # dereferenced on the next line
            node = self._connected_node_info.my_node_num
        return await self._send_message_await_response(
            node=node,
            message=message,
            port_num=portnums_pb2.PortNum.ADMIN_APP,
            channel_index=self._get_admin_channel_index(node=node),
            want_response=expect_response,
            timeout=timeout,
            notification_callback=notification_callback,
        )

    def _get_admin_channel_index(self, node: int) -> int:
        assert self._connected_node_info is not None  # noqa: S101  # dereferenced on the next line
        if node == self._connected_node_info.my_node_num:
            return 0

        if self._node_database.get(self._connected_node_info.my_node_num, {}).get(
            "hasPKC", False
        ) and self._node_database.get(node, {}).get("hasPKC", False):
            return self.PKC_CHANNEL_INDEX

        for c in self._connected_node_channels or []:
            if c.settings and c.settings.name.lower() == "admin":
                return c.index
        return 0

    def _channel_identity(
        self, index: int, channels: list[channel_pb2.Channel] | None = None
    ) -> tuple[str, bytes] | None:
        """Return the name and key a channel uses on air: a secondary one without a key has that of the primary."""
        roles = channel_pb2.Channel.Role
        known = self._connected_node_channels if channels is None else channels
        enabled = [c for c in known or [] if c.role != roles.DISABLED]
        channel = next((c for c in enabled if c.index == index), None)
        if channel is None:
            return None
        primary_key = next((c.settings.psk for c in enabled if c.role == roles.PRIMARY), b"")
        return self.channel_id(channel), channel.settings.psk or primary_key

    async def _send_in_text_turn[T](self, index: int, send: Callable[[Callable[[], None]], Awaitable[T]]) -> T:
        """
        Send a text in its turn, after a reconnect confirmed the gateway and any change of its slot is known.

        Refuses the text when its slot got another channel meanwhile. ``send`` gets the function that ends the turn, as
        for the connection's ``text_turn``, and is called again when a change of the slot starts before the write.
        """
        known = self._connected_node_ready.is_set()
        before = self._channel_identity(index)
        is_held = False

        def check() -> None:
            nonlocal is_held
            if self._is_stopped.is_set():
                raise ClientApiNotConnectedError
            # a secondary channel without its own key uses the primary's, so
            # an unconfirmed primary slot blocks its texts too
            roles = channel_pb2.Channel.Role
            enabled = [c for c in self._connected_node_channels or [] if c.role != roles.DISABLED]
            channel = next((c for c in enabled if c.index == index), None)
            supplying = {index}
            if channel is not None and not channel.settings.psk:
                supplying.update(c.index for c in enabled if c.role == roles.PRIMARY)
            # a change still open holds the text below; one already superseded or
            # settled with its outcome unknown refuses it until a read confirms the slot
            is_unresolved = any(
                index in write.replaces
                for slot, writes in self._unresolved_channel_writes.items()
                for write in writes
                if self._channel_writes.get(slot) is not write
            )
            if supplying & self._unconfirmed_channel_slots or is_unresolved:
                msg = f"Channel #{index} is not confirmed after a change; the message was not sent"
                raise ValueError(msg)
            is_held = self._channel_write_replacing(index) is not None
            if is_held or self._channel_identity(index) != before:
                msg = f"Channel #{index} changed before the message was sent"
                raise ValueError(msg)

        while True:
            while (write := self._channel_write_replacing(index)) is not None:
                await write.settled.wait()
                if write.is_dropped:
                    raise ClientApiNotConnectedError
            is_held = False
            try:
                async with self._connection.text_turn(check) as end_turn:
                    await self._hold_outgoing_write()
                    if self._channel_write_replacing(index) is not None:
                        continue
                    if before is None and not known:
                        before = self._channel_identity(index)
                    check()
                    return await send(end_turn)
            except Exception:
                if not is_held:
                    raise

    async def send_text_message(  # noqa: PLR0913
        self,
        text: str,
        destination: MeshNode | MeshChannel | int | str | None = None,
        *,
        want_ack: bool = False,
        channel_index: int | None = None,
        priority: MeshPacket.Priority.ValueType | None = None,
        packet_id: int | None = None,
        reply_id: int | None = None,
        is_reaction: bool = False,
        hop_limit: int | None = None,
        on_message_sent: Callable[[Packet], Awaitable[None]] | None = None,
        on_ack: Callable[[Packet[mesh_pb2.Routing]], Awaitable[None]] | None = None,
        ack_from_recipient: bool = False,
    ) -> Packet | None:
        """
        Send a text message.

        ``reply_id`` is the id of the packet it answers; ``packet_id`` lets the caller choose the id of the new
        packet (see ``generate_packet_id``) to refer to it before it is acknowledged. ``ack_from_recipient`` waits
        for the recipient of a direct message to acknowledge it; ``on_ack`` is called for every acknowledgement,
        also for one that only shows that another node repeated the message. ``hop_limit`` sets how many
        hops this one message may travel; without it the radio's configured limit is used, and the radio's
        settings are left unchanged either way.
        """
        if isinstance(destination, MeshNode):
            to_node = destination.id
            channel_index = None
        elif isinstance(destination, MeshChannel):
            to_node = self.BROADCAST_NUM
            channel_index = destination.index
        elif isinstance(destination, str):
            if destination == self.BROADCAST_ADDR:
                to_node = self.BROADCAST_NUM
            else:
                if not destination.startswith("!"):
                    msg = "Not a valid user id"
                    raise ValueError(msg)
                to_node = int(destination[1:], 16)
        elif isinstance(destination, int):
            to_node = destination
        else:
            to_node = self.BROADCAST_NUM

        # 0 is the protobuf default for "not a reply", so it can't be the message a reaction refers to
        if is_reaction and not reply_id:
            msg = "reply_id is required when sending a reaction"
            raise ValueError(msg)

        async def send(end_turn: Callable[[], None]) -> Packet | None:
            async def out_callback(packet: Packet) -> None:
                end_turn()
                if on_message_sent is not None:
                    await on_message_sent(packet)

            if channel_index is not None:
                assert self._connected_node_channels is not None  # noqa: S101  # len() below would raise on None
                if len(self._connected_node_channels) <= channel_index:
                    msg = "Unavailable channel index"
                    raise ValueError(msg)

                channel = self._connected_node_channels[channel_index]
                if channel.role == channel_pb2.Channel.Role.DISABLED:
                    msg = f"Channel #{channel_index} is disabled"
                    raise ValueError(msg)

            assert self._connected_node_info is not None  # noqa: S101  # dereferenced on the next line
            own_node = self._connected_node_info.my_node_num
            has_recipient = to_node not in (self.BROADCAST_NUM, own_node)
            return await self._connection.send_mesh_packet(
                channel_index=channel_index,
                to_node=to_node,
                from_node=own_node,
                message=text.encode("utf-8"),
                port_num=portnums_pb2.PortNum.TEXT_MESSAGE_APP,
                priority=priority or (MeshPacket.Priority.RELIABLE if want_ack else MeshPacket.Priority.DEFAULT),
                want_response=False,
                ack=want_ack,
                hop_limit=min(
                    self._connected_node_local_config.lora.hop_limit if hop_limit is None else hop_limit,
                    self.MAX_HOP_LIMIT,
                ),
                packet_id=packet_id,
                reply_id=reply_id,
                emoji=is_reaction,
                out_callback=out_callback,
                ack_callback=on_ack,
                ack_from=to_node if ack_from_recipient and has_recipient else None,
            )

        return await self._send_in_text_turn(channel_index or 0, send)

    def is_write_interrupted(self, packet_id: int) -> bool:
        return self._connection.is_write_interrupted(packet_id)

    def generate_packet_id(self) -> int:
        return self._connection.generate_packet_id()

    async def _notify_node_update(self, node_id: int) -> None:
        node = self.find_node(node_id) or MeshNode.stub_node(node_id)
        node_info_packet = DatabaseNodeInfoPacket(self._get_or_create_node(node.id))
        for listener in list(self._app_listeners[portnums_pb2.PortNum.NODEINFO_APP]):
            self._add_background_task(
                listener(node, node_info_packet), name=f"app-listener-{portnums_pb2.PortNum.NODEINFO_APP}"
            )

    async def _node_database_update(self, node_id: int, **kwargs: Any) -> bool:
        if node_id not in self._node_database:
            return False

        self._node_database[node_id].update(**kwargs)
        await self._notify_node_update(node_id)
        return True

    async def request_traceroute(self, node: int | MeshNode, timeout: float = UNDEFINED) -> mesh_pb2.RouteDiscovery:  # noqa: ASYNC109
        route_discovery = mesh_pb2.RouteDiscovery()

        response = await self._send_message_await_response(
            node=node.id if isinstance(node, MeshNode) else node,
            message=route_discovery,
            port_num=portnums_pb2.PortNum.TRACEROUTE_APP,
            want_response=True,
            timeout=timeout,
        )

        return response.app_payload
