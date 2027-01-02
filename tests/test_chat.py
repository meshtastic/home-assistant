# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import probatio as vol
import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import storage
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from pytest_homeassistant.common import MockConfigEntry, async_capture_events

from custom_components.meshtastic.aiomeshtastic.connection import ClientApiConnection
from custom_components.meshtastic.aiomeshtastic.errors import MeshRoutingError, MeshtasticError
from custom_components.meshtastic.aiomeshtastic.interface import MeshInterface, MeshNode, TelemetryType
from custom_components.meshtastic.aiomeshtastic.protobuf import (
    admin_pb2,
    apponly_pb2,
    channel_pb2,
    config_pb2,
    localonly_pb2,
    mesh_pb2,
)
from custom_components.meshtastic.api import (
    EVENT_MESHTASTIC_API_TEXT_MESSAGE,
    MeshtasticApiClient,
    MeshtasticApiClientError,
)
from custom_components.meshtastic.chat import (
    DATA_CHAT,
    DATA_CHAT_FINGERPRINT_SECRET,
    DATA_CHAT_FINGERPRINT_SECRET_UNSAVED,
    SIGNAL_CHAT_UPDATE,
    MeshtasticChat,
    MessageStatus,
    _error_text,
    async_setup_chat,
    async_unload_chat,
    bearing,
    precision_to_meters,
    short_user_name,
)
from custom_components.meshtastic.const import (
    CHAT_CHANNEL_NAME_MAX_BYTES,
    CHAT_FINGERPRINT_STORAGE_KEY,
    CHAT_MAX_TEXT_BYTES,
    DOMAIN,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.typing import WebSocketGenerator

    ChatSetup = tuple[MockConfigEntry, MeshtasticChat, "FakeClient"]

GATEWAY = 0x4904
ANNA = 0xA1B2C3D4
RELAY = 0x11111111
BROADCAST = 0xFFFFFFFF


class FakeClient:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.sent_ids: list[tuple[int | None, int | None]] = []  # (packet id, reply id) of what was sent
        self.interrupted_writes: set[int] = set()
        self._packet_id = 1000
        self.ack: tuple[int | None, str | None] | Exception = (GATEWAY, "NONE")
        self.send_error: Exception | None = None
        self.favorites: set[int] = {ANNA}
        self.favorite_calls: list[tuple[int, bool]] = []
        self.ignored: set[int] = set()
        self.ignored_calls: list[tuple[int, bool]] = []
        self.requests: list[tuple[str, int, str | None]] = []
        self.request_error: Exception | None = None
        self.channels: dict[int, dict[str, Any]] = {
            0: self._channel(0, "PRIMARY", "", "AQ=="),
            1: self._channel(1, "SECONDARY", "SOSPrivate", "c2VjcmV0c2VjcmV0c2VjcmV0MTI="),
            2: self._channel(2, "DISABLED", "", ""),
        }
        self.written_channels: list[dict[str, Any]] = []
        self.changed_on_radio: dict[int, dict[str, Any]] = {}  # by another client, not known here yet
        self.hop_limit = 3
        self.preset_name = "LongFast"
        self.metadata = {"firmwareVersion": "2.7.26.abcdef", "hwModel": "HELTEC_V3", "role": "CLIENT"}

    @staticmethod
    def _channel(index: int, role: str, name: str, psk: str, **module_settings: Any) -> dict[str, Any]:
        settings = {"name": name, "psk": psk, "uplinkEnabled": False, "downlinkEnabled": False}
        if module_settings:
            settings["moduleSettings"] = module_settings
        return {"index": index, "role": role, "settings": settings}

    def get_node_info(self, node_id: int) -> MeshNode | None:
        if node_id == ANNA:
            return MeshNode(id=ANNA, user_id="!a1b2c3d4", short_name="ANNA", long_name="Anna Hiking")
        if node_id == GATEWAY:
            return MeshNode(id=GATEWAY, user_id="!00004904", short_name="4904", long_name="Home Gateway")
        return None

    def is_write_interrupted(self, packet_id: int) -> bool:
        return packet_id in self.interrupted_writes

    def new_packet_id(self) -> int:
        self._packet_id += 1
        return self._packet_id

    async def send_text_with_ack(  # noqa: PLR0913
        self,
        text: str,
        destination_id: int,
        *,
        channel_index: int | None = None,
        ack_timeout: float = 60,
        packet_id: int | None = None,
        reply_id: int | None = None,
        hop_limit: int | None = None,
        on_sent: Callable[[], None] | None = None,
    ) -> tuple[int | None, str | None]:
        self.sent.append(
            {
                "text": text,
                "to": destination_id,
                "channel": channel_index,
                "timeout": ack_timeout,
                "hop_limit": hop_limit,
            }
        )
        self.sent_ids.append((packet_id, reply_id))
        if isinstance(self.ack, Exception):
            raise self.ack
        if on_sent is not None:
            on_sent()
        return self.ack

    async def send_text(  # noqa: PLR0913
        self,
        text: str,
        destination_id: int | str = BROADCAST,
        *,
        channel_index: int | None = None,
        want_ack: bool = False,
        packet_id: int | None = None,
        reply_id: int | None = None,
        is_reaction: bool = False,  # noqa: ARG002
        accept_repeat: bool = False,  # noqa: ARG002
        hop_limit: int | None = None,
    ) -> bool:
        self.sent.append(
            {"text": text, "to": destination_id, "channel": channel_index, "ack": want_ack, "hop_limit": hop_limit}
        )
        self.sent_ids.append((packet_id, reply_id))
        if self.send_error is not None:
            raise self.send_error
        return True

    async def async_get_channels(self) -> list[dict[str, Any]]:
        return [self.channels[i] for i in sorted(self.channels)]

    async def async_read_channel(self, index: int) -> None:
        if self.request_error is not None:
            raise self.request_error
        if index in self.changed_on_radio:
            self.channels[index] = self.changed_on_radio.pop(index)

    async def async_get_channel_ids(self) -> dict[int, str]:
        return {i: channel["settings"]["name"] or self.preset_name for i, channel in self.channels.items()}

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
    ) -> dict[str, Any]:
        if isinstance(self.request_error, Exception):
            raise self.request_error
        stored = self._channel(
            index,
            role,
            name,
            base64.b64encode(psk).decode(),
            positionPrecision=position_precision,
        )
        stored["settings"]["uplinkEnabled"] = uplink_enabled
        stored["settings"]["downlinkEnabled"] = downlink_enabled
        self.channels[index] = stored
        self.written_channels.append({"index": index, "role": role, "name": name, "psk": psk})
        return stored

    def channel_url(self, indexes: list[int] | None = None, *, add: bool = False, lora: bool = True) -> str | None:
        enabled = [i for i in sorted(self.channels) if self.channels[i]["role"] != "DISABLED"]
        if indexes is not None:
            enabled = [i for i in enabled if i in indexes]
        if not enabled:
            return None
        url = f"https://meshtastic.org/e/{'?add=true' if add else ''}#" + "-".join(
            f"{i}{self.channels[i]['settings']['name']}" for i in enabled
        )
        return f"{url}-hops{self.hop_limit}" if lora else url

    async def async_get_all_nodes(self) -> dict[int, dict[str, Any]]:
        return {
            GATEWAY: {
                "num": GATEWAY,
                "user": {"id": "!00004904", "longName": "Home Gateway", "shortName": "4904", "hwModel": "HELTEC_V3"},
                "position": {"latitudeI": 470000000, "longitudeI": 80000000, "latitude": 47.0, "longitude": 8.0},
                "isFavorite": True,  # the firmware says so of its own node
            },
            ANNA: {
                "num": ANNA,
                "user": {
                    "id": "!a1b2c3d4",
                    "longName": "Anna Hiking",
                    "shortName": "ANNA",
                    "publicKey": "abc",
                    "hwModel": "T_ECHO",
                    "role": "CLIENT",
                },
                "lastHeard": 1700000000,
                "hopsAway": 1,
                "snr": 6.5,
                "isFavorite": ANNA in self.favorites,
                "isIgnored": ANNA in self.ignored,
                "deviceMetrics": {"batteryLevel": 81, "voltage": 3.9, "channelUtilization": 4.2, "uptimeSeconds": 3600},
                "position": {
                    "latitudeI": 470100000,
                    "longitudeI": 80000000,
                    "latitude": 47.01,
                    "longitude": 8.0,
                    "altitude": 500,
                    "time": 1700000000,
                    "precisionBits": 13,
                },
            },
        }

    def get_peer_reading_owners(self) -> dict[int, str]:
        return {ANNA: "abc"}

    async def async_get_node_local_config(self) -> dict[str, Any]:
        return {"lora": {"region": "EU_868", "modemPreset": "LONG_FAST", "hopLimit": self.hop_limit}}

    max_long_name_bytes = 39

    def get_own_node(self) -> dict[str, Any]:
        return {}

    async def async_get_node_module_config(self) -> dict[str, Any]:
        return {"mqtt": {"enabled": True, "address": "mqtt.example.org"}, "storeForward": {"enabled": False}}

    async def async_set_favorite(self, node: int, *, favorite: bool) -> None:
        self.favorite_calls.append((node, favorite))
        if isinstance(self.request_error, Exception):
            raise self.request_error
        if favorite:
            self.favorites.add(node)
        else:
            self.favorites.discard(node)

    async def async_set_ignored(self, node: int, *, ignored: bool) -> None:
        self.ignored_calls.append((node, ignored))
        if isinstance(self.request_error, Exception):
            raise self.request_error
        if ignored:
            self.ignored.add(node)
        else:
            self.ignored.discard(node)

    async def request_telemetry(self, node: int, telemetry_type: Any) -> dict[str, Any]:
        self.requests.append(("telemetry", node, str(telemetry_type)))
        if isinstance(self.request_error, Exception):
            raise self.request_error
        return {"deviceMetrics": {"batteryLevel": 77, "voltage": 3.8}}

    async def request_position(self, node: int) -> dict[str, Any]:
        self.requests.append(("position", node, None))
        if isinstance(self.request_error, Exception):
            raise self.request_error
        return {"latitudeI": 470200000, "longitudeI": 80100000, "time": 1700000100}

    async def request_traceroute(self, node: int) -> dict[str, Any]:
        self.requests.append(("traceroute", node, None))
        if isinstance(self.request_error, Exception):
            raise self.request_error
        return {"route": [RELAY], "snrTowards": [24, -8], "routeBack": [], "snrBack": [-10]}


def _make_entry(hass: HomeAssistant, client: FakeClient, **chat_options: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Home Gateway",
        data={},
        options={"chat": {"enable": True, **chat_options}},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(
        client=client,
        coordinator=SimpleNamespace(
            gateway_available=True, link_generation=0, async_add_listener=lambda _listener: lambda: None
        ),
        gateway_node={"num": GATEWAY, "user": {"id": "!00004904", "longName": "Home Gateway", "shortName": "4904"}},
    )
    return entry


def _fire_text(  # noqa: PLR0913
    hass: HomeAssistant,
    entry: MockConfigEntry,
    *,
    to_node: int | None = None,
    channel: int | None = None,
    message_id: int = 1,
    text: str = "hi",
    signal: dict[str, Any] | None = None,
) -> None:
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_TEXT_MESSAGE,
        {
            "config_entry_id": entry.entry_id,
            "node": ANNA,
            "data": {
                "from": ANNA,
                "to": {"node": to_node, "channel": channel},
                "gateway": GATEWAY,
                "message": text,
                **(signal or {}),
            },
            "message_id": message_id,
        },
    )


@pytest.fixture
async def chat_setup(hass: HomeAssistant) -> AsyncGenerator[ChatSetup]:
    client = FakeClient()
    entry = _make_entry(hass, client)
    chat = await async_setup_chat(hass, entry)
    yield entry, chat, client
    await async_unload_chat(hass, entry)


def test_short_user_name() -> None:
    assert short_user_name("Steve Smith") == "Steve S."
    assert short_user_name("Anna Maria Muster") == "Anna M."
    assert short_user_name("Steve") == "Steve"
    assert short_user_name(None) is None


async def test_receive_channel_and_direct_messages(hass: HomeAssistant, chat_setup: ChatSetup) -> None:
    entry, chat, _ = chat_setup

    _fire_text(hass, entry, channel=1, message_id=10, text="on channel")
    _fire_text(hass, entry, channel=1, message_id=10, text="on channel")  # duplicate
    _fire_text(hass, entry, to_node=GATEWAY, message_id=11, text="direct")
    _fire_text(hass, entry, to_node=0x12345678, message_id=12, text="not for us")
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_TEXT_MESSAGE,
        {"config_entry_id": "other", "data": {"from": ANNA, "to": {"channel": 1}, "message": "x"}},
    )
    await hass.async_block_till_done()

    channel = chat.history("channel:1")
    assert [m["text"] for m in channel] == ["on channel"]
    assert channel[0]["from_name"] == "Anna Hiking"
    assert channel[0]["from_short"] == "ANNA"
    assert channel[0]["direction"] == "in"

    direct = chat.history(f"node:{ANNA}")
    assert [m["text"] for m in direct] == ["direct"]
    assert set(chat.summaries()) == {"channel:1", f"node:{ANNA}"}
    # messages without signal data (older events, bridges) store None
    assert (channel[0]["snr"], channel[0]["rssi"], channel[0]["hops"]) == (None, None, None)

    _fire_text(
        hass, entry, channel=1, message_id=13, text="heard", signal={"rx_snr": 1.25, "rx_rssi": -103, "hops_away": 1}
    )
    await hass.async_block_till_done()
    heard = chat.history("channel:1")[-1]
    assert (heard["snr"], heard["rssi"], heard["hops"]) == (1.25, -103, 1)

    activity = chat.node_activity(ANNA)
    assert activity == {"direct": 1, "channels": 2, "total": 3, "last_ts": heard["ts"]}
    assert (await chat.async_node_details(ANNA))["activity"] == activity
    assert chat.node_activity(0x12345678) == {"direct": 0, "channels": 0, "total": 0, "last_ts": None}


async def test_summary_keeps_latest_incoming_after_a_reply(hass: HomeAssistant, chat_setup: ChatSetup) -> None:
    # a browser that never loaded the history judges unread from the summary alone,
    # so an outgoing reply must not replace the incoming message waiting to be read
    entry, chat, _ = chat_setup

    await chat.async_send("channel:1", "outgoing only")
    await hass.async_block_till_done()
    assert chat.summaries()["channel:1"]["last_in_ts"] is None

    _fire_text(hass, entry, channel=1, message_id=20, text="waiting")
    await hass.async_block_till_done()
    incoming = chat.history("channel:1")[-1]
    assert chat.summaries()["channel:1"]["last_in_ts"] == incoming["ts"]

    await chat.async_send("channel:1", "reply from another client")
    await hass.async_block_till_done()
    summary = chat.summaries()["channel:1"]
    assert summary["direction"] == "out"
    assert summary["last_in_ts"] == incoming["ts"]


async def test_live_update_clears_latest_incoming_when_history_trims_it(hass: HomeAssistant) -> None:
    # a browser that never opened the conversation keeps the unread dot from the
    # live updates alone, so an update must say when trimming pushed the only
    # incoming message out of stored history instead of leaving the dot behind
    client = FakeClient()
    entry = _make_entry(hass, client, history_size=10)
    chat = await async_setup_chat(hass, entry)
    updates: list[dict[str, Any]] = []
    remove = async_dispatcher_connect(hass, SIGNAL_CHAT_UPDATE, updates.append)
    try:
        _fire_text(hass, entry, channel=1, message_id=30, text="waiting")
        await hass.async_block_till_done()
        incoming = chat.history("channel:1")[-1]
        assert updates[-1]["last_in_ts"] == incoming["ts"]
        assert chat.summaries()["channel:1"]["last_in_ts"] == incoming["ts"]

        for i in range(9):
            await chat.async_send("channel:1", f"reply {i}")
        await hass.async_block_till_done()
        # the incoming message is still stored, so the dot stays
        assert updates[-1]["last_in_ts"] == incoming["ts"]
        assert chat.summaries()["channel:1"]["last_in_ts"] == incoming["ts"]

        await chat.async_send("channel:1", "reply 9")
        await hass.async_block_till_done()
        # the tenth reply trimmed the only incoming message out of history
        assert [m["direction"] for m in chat.history("channel:1")] == ["out"] * 10
        assert updates[-1]["last_in_ts"] is None
        assert chat.summaries()["channel:1"]["last_in_ts"] is None
        assert chat.summaries()["channel:1"]["count"] == 10

        _fire_text(hass, entry, channel=1, message_id=31, text="again")
        await hass.async_block_till_done()
        assert updates[-1]["last_in_ts"] == chat.history("channel:1")[-1]["ts"]
    finally:
        remove()
        await async_unload_chat(hass, entry)


async def test_live_update_reports_the_stored_count(hass: HomeAssistant) -> None:
    # a browser reconnecting after the history limit was raised still holds the old
    # limit, so the update must carry the stored count for the panel to use as-is
    # instead of capping its estimate and hiding older messages
    client = FakeClient()
    entry = _make_entry(hass, client, history_size=500)
    chat = await async_setup_chat(hass, entry)
    updates: list[dict[str, Any]] = []
    remove = async_dispatcher_connect(hass, SIGNAL_CHAT_UPDATE, updates.append)
    try:
        for i in range(250):
            await chat.async_send("channel:1", f"reply {i}")
        await hass.async_block_till_done()
        assert updates[-1]["count"] == 250
        assert chat.summaries()["channel:1"]["count"] == 250

        _fire_text(hass, entry, channel=1, message_id=40, text="again")
        await hass.async_block_till_done()
        assert updates[-1]["count"] == 251
        assert updates[-1]["last_in_ts"] == chat.history("channel:1")[-1]["ts"]
    finally:
        remove()
        await async_unload_chat(hass, entry)


@pytest.mark.parametrize(
    ("conversation", "ack", "expected_status", "expected_to", "expected_channel"),
    [
        ("channel:1", (GATEWAY, "NONE"), MessageStatus.SENT, BROADCAST, 1),
        (f"node:{ANNA}", (ANNA, "NONE"), MessageStatus.DELIVERED, ANNA, None),
        (f"node:{ANNA}", (GATEWAY, "NONE"), MessageStatus.SENT, ANNA, None),
        (f"node:{ANNA}", (GATEWAY, "MAX_RETRANSMIT"), MessageStatus.FAILED, ANNA, None),
        (f"node:{ANNA}", (None, None), MessageStatus.NO_ACK, ANNA, None),
        ("channel:1", MeshtasticApiClientError("boom"), MessageStatus.FAILED, BROADCAST, 1),
    ],
)
async def test_send_status(  # noqa: PLR0913
    hass: HomeAssistant,
    chat_setup: ChatSetup,
    conversation: str,
    ack: tuple[int | None, str | None] | Exception,
    expected_status: MessageStatus,
    expected_to: int,
    expected_channel: int | None,
) -> None:
    _, chat, client = chat_setup
    client.ack = ack

    message = await chat.async_send(conversation, "  hello  ")
    assert message["direction"] == "out"
    await hass.async_block_till_done()

    stored = chat.history(conversation)[-1]
    assert stored["id"] == message["id"]
    assert stored["status"] == expected_status
    assert client.sent[-1]["text"] == "hello"
    assert client.sent[-1]["to"] == expected_to
    assert client.sent[-1]["channel"] == expected_channel


async def test_send_on_behalf_of_someone_else(hass: HomeAssistant, chat_setup: ChatSetup) -> None:
    entry, chat, client = chat_setup
    events = async_capture_events(hass, "meshtastic_chat_message_sent")

    await chat.async_send("channel:1", "hello from telegram", sent_by="Telegram: Alice")
    await hass.async_block_till_done()
    assert client.sent[-1]["text"] == "hello from telegram"
    stored = chat.history("channel:1")[-1]
    assert stored["sent_by"] == "Telegram: Alice"

    # sent messages are announced once their delivery is settled, so bridges can mirror them
    assert [e.data for e in events] == [
        {
            "config_entry_id": entry.entry_id,
            "gateway": GATEWAY,
            "message_id": stored["id"],
            "to": {"node": None, "channel": 1},
            "message": "hello from telegram",
            "prefix": None,
            "sent_by": "Telegram: Alice",
            "status": "sent",
        }
    ]

    client.ack = MeshtasticApiClientError("boom")
    await chat.async_send(f"node:{ANNA}", "lost")
    await hass.async_block_till_done()
    assert len(events) == 1  # failed sends are not announced

    client.ack = (ANNA, "NONE")
    await chat.async_send(f"node:{ANNA}", "direct")
    await hass.async_block_till_done()
    assert events[-1].data["to"] == {"node": ANNA, "channel": None}
    assert events[-1].data["sent_by"] is None
    assert events[-1].data["status"] == "delivered"


async def test_send_prefix_and_limits(hass: HomeAssistant) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, prefix_sender=True)
    chat = await async_setup_chat(hass, entry)
    user = SimpleNamespace(name="Steve Smith", is_admin=True)

    events = async_capture_events(hass, "meshtastic_chat_message_sent")
    await chat.async_send("channel:1", "on my way", user)
    await hass.async_block_till_done()
    assert client.sent[-1]["text"] == "Steve S.: on my way"
    assert chat.history("channel:1")[-1]["sent_by"] == "Steve Smith"
    # the applied prefix is part of the event so bridges can show the sender once
    assert events[-1].data["prefix"] == "Steve S."
    assert events[-1].data["message"] == "Steve S.: on my way"

    with pytest.raises(vol.Invalid, match="longer than"):
        await chat.async_send("channel:1", "x" * CHAT_MAX_TEXT_BYTES, user)
    with pytest.raises(vol.Invalid, match="empty"):
        await chat.async_send("channel:1", "   ")
    with pytest.raises(vol.Invalid, match="Invalid conversation"):
        await chat.async_send("bogus:1", "hello")

    await async_unload_chat(hass, entry)


async def test_history_is_persisted_and_trimmed(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, history_size=10)
    await async_setup_chat(hass, entry)
    for i in range(15):
        _fire_text(hass, entry, channel=1, message_id=100 + i, text=f"m{i}")
    await hass.async_block_till_done()
    await async_unload_chat(hass, entry)

    stored = hass_storage[f"{DOMAIN}.chat.{entry.entry_id}"]["data"]["conversations"]["channel:1"]
    assert [m["text"] for m in stored] == [f"m{i}" for i in range(5, 15)]

    chat = await async_setup_chat(hass, entry)
    assert [m["text"] for m in chat.history("channel:1", limit=3)] == ["m12", "m13", "m14"]
    await async_unload_chat(hass, entry)

    await MeshtasticChat.async_remove_store(hass, entry.entry_id)
    assert f"{DOMAIN}.chat.{entry.entry_id}" not in hass_storage


@pytest.mark.parametrize(("is_sent", "status"), [(True, MessageStatus.NO_ACK), (False, MessageStatus.FAILED)])
async def test_pending_send_is_settled_on_unload(hass: HomeAssistant, status: MessageStatus, *, is_sent: bool) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client)
    chat = await async_setup_chat(hass, entry)
    started = asyncio.Event()

    async def never_acked(*_args: Any, on_sent: Any, **_kwargs: Any) -> tuple[int | None, str | None]:
        if is_sent:
            on_sent()
        started.set()
        await asyncio.sleep(3600)
        return None, None

    client.send_text_with_ack = never_acked
    await chat.async_send("channel:1", "hello")
    await started.wait()
    await async_unload_chat(hass, entry)
    assert chat.history("channel:1")[-1]["status"] == status


@pytest.mark.parametrize("want_ack", [True, False])
async def test_a_message_stopped_while_the_radio_takes_it_counts_as_sent(
    hass: HomeAssistant, *, want_ack: bool
) -> None:
    """The radio may have it, so nobody should be told to send it again."""
    client = FakeClient()
    entry = _make_entry(hass, client)
    chat = await async_setup_chat(hass, entry)
    started = asyncio.Event()

    async def interrupted_write(*_args: Any, packet_id: int, **_kwargs: Any) -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        finally:
            client.interrupted_writes.add(packet_id)

    client.send_text_with_ack = interrupted_write
    client.send_text = interrupted_write
    send = hass.async_create_task(chat.async_send("channel:1", "hello", want_ack=want_ack, raise_on_error=True))
    await started.wait()
    await async_unload_chat(hass, entry)

    await send
    stored = chat.history("channel:1")[-1]
    assert (stored["status"], stored.get("error")) == (MessageStatus.NO_ACK, None)


@pytest.mark.parametrize("want_ack", [True, False])
async def test_a_timeout_while_the_radio_takes_the_message_counts_as_sent(
    chat_setup: ChatSetup, *, want_ack: bool
) -> None:
    _, chat, client = chat_setup

    async def write_timed_out(*_args: Any, packet_id: int, **_kwargs: Any) -> Any:
        client.interrupted_writes.add(packet_id)
        return (None, None) if want_ack else False

    client.send_text_with_ack = write_timed_out
    client.send_text = write_timed_out
    await chat.async_send("channel:1", "hello", want_ack=want_ack, raise_on_error=True)
    await asyncio.sleep(0)

    stored = chat.history("channel:1")[-1]
    assert (stored["status"], stored.get("error")) == (MessageStatus.NO_ACK, None)


async def test_a_connection_lost_after_the_message_was_sent_is_a_missing_acknowledgement(
    hass: HomeAssistant, chat_setup: ChatSetup
) -> None:
    _, chat, client = chat_setup
    events = async_capture_events(hass, "meshtastic_chat_message_sent")

    async def connection_lost(*_args: Any, on_sent: Any, **_kwargs: Any) -> tuple[int | None, str | None]:
        on_sent()
        msg = "connection lost"
        raise MeshtasticApiClientError(msg)

    client.send_text_with_ack = connection_lost
    await chat.async_send("channel:1", "hello")
    await hass.async_block_till_done()

    stored = chat.history("channel:1")[-1]
    assert (stored["status"], stored.get("error")) == (MessageStatus.NO_ACK, None)
    assert [event.data["status"] for event in events] == [MessageStatus.NO_ACK]


async def test_websocket_api(hass: HomeAssistant, hass_ws_client: WebSocketGenerator, chat_setup: ChatSetup) -> None:
    entry, _, client = chat_setup
    ws = await hass_ws_client(hass)

    await ws.send_json({"id": 1, "type": "meshtastic/chat/subscribe"})
    assert (await ws.receive_json())["success"]

    await ws.send_json({"id": 2, "type": "meshtastic/chat/gateways"})
    response = await ws.receive_json()
    assert response["success"]
    gateway = response["result"][0]
    assert gateway["entry_id"] == entry.entry_id
    assert gateway["gateway"]["long_name"] == "Home Gateway"
    assert [(c["index"], c["name"], c["public"]) for c in gateway["channels"]] == [
        (0, "Primary", True),
        (1, "SOSPrivate", False),
    ]
    assert [n["num"] for n in gateway["nodes"]] == [ANNA]
    assert gateway["nodes"][0]["favorite"] is True
    assert gateway["max_bytes"] == CHAT_MAX_TEXT_BYTES
    assert gateway["channel_name_max_bytes"] == CHAT_CHANNEL_NAME_MAX_BYTES

    _fire_text(hass, entry, channel=1, message_id=5, text="hello from anna")
    event = await ws.receive_json()
    assert event["id"] == 1
    assert event["event"]["kind"] == "message"
    assert event["event"]["conversation"] == "channel:1"
    assert event["event"]["message"]["text"] == "hello from anna"

    await ws.send_json(
        {"id": 3, "type": "meshtastic/chat/send", "entry_id": entry.entry_id, "conversation": "channel:1", "text": "hi"}
    )
    messages = [await ws.receive_json() for _ in range(3)]
    result = next(m for m in messages if m.get("id") == 3)
    assert result["success"]
    kinds = [m["event"]["kind"] for m in messages if m.get("type") == "event"]
    assert kinds == ["message", "update"]
    assert client.sent[-1]["text"] == "hi"

    await ws.send_json(
        {"id": 4, "type": "meshtastic/chat/history", "entry_id": entry.entry_id, "conversation": "channel:1"}
    )
    response = await ws.receive_json()
    assert [m["text"] for m in response["result"]] == ["hello from anna", "hi"]

    await ws.send_json(
        {"id": 5, "type": "meshtastic/chat/send", "entry_id": entry.entry_id, "conversation": "channel:1", "text": ""}
    )
    response = await ws.receive_json()
    assert not response["success"]

    await ws.send_json(
        {"id": 6, "type": "meshtastic/chat/clear", "entry_id": entry.entry_id, "conversation": "channel:1"}
    )
    messages = [await ws.receive_json() for _ in range(2)]
    assert next(m for m in messages if m.get("id") == 6)["success"]
    assert hass.data[DATA_CHAT][entry.entry_id].history("channel:1") == []


async def test_websocket_requires_admin(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str, chat_setup: ChatSetup
) -> None:
    entry, _, _ = chat_setup
    ws = await hass_ws_client(hass, hass_read_only_access_token)

    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    assert (await ws.receive_json())["result"] == []

    await ws.send_json(
        {"id": 2, "type": "meshtastic/chat/send", "entry_id": entry.entry_id, "conversation": "channel:1", "text": "x"}
    )
    response = await ws.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_found"


async def test_websocket_non_admin_allowed(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str
) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, require_admin=False)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass, hass_read_only_access_token)

    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    result = (await ws.receive_json())["result"]
    assert [g["entry_id"] for g in result] == [entry.entry_id]
    assert result[0]["can_clear"] is False

    await ws.send_json(
        {"id": 2, "type": "meshtastic/chat/clear", "entry_id": entry.entry_id, "conversation": "channel:1"}
    )
    response = await ws.receive_json()
    assert response["error"]["code"] == "unauthorized"
    await async_unload_chat(hass, entry)


async def test_websocket_tells_how_many_messages_are_kept(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """The panel trims what it shows to the same limit as the stored history."""
    entry = _make_entry(hass, FakeClient(), history_size=10)
    await async_setup_chat(hass, entry)
    for number in range(1, 12):
        _fire_text(hass, entry, channel=1, message_id=number, text=str(number))
    await hass.async_block_till_done()
    ws = await hass_ws_client(hass)

    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    gateway = (await ws.receive_json())["result"][0]
    assert gateway["history_size"] == 10
    assert gateway["conversations"]["channel:1"]["count"] == 10

    await ws.send_json(
        {"id": 2, "type": "meshtastic/chat/history", "entry_id": entry.entry_id, "conversation": "channel:1"}
    )
    assert [m["text"] for m in (await ws.receive_json())["result"]] == [str(number) for number in range(2, 12)]
    await async_unload_chat(hass, entry)


def test_position_helpers() -> None:
    assert precision_to_meters(None) is None
    assert precision_to_meters(0) is None
    assert precision_to_meters(13) == 2918
    assert precision_to_meters(24) == 1
    assert precision_to_meters(32) == 0  # full precision
    assert bearing(47.0, 8.0, 47.01, 8.0) == pytest.approx(0.0)
    assert bearing(47.0, 8.0, 47.0, 8.01) == pytest.approx(90.0, abs=0.1)
    assert bearing(47.0, 8.0, 46.99, 8.0) == pytest.approx(180.0)


async def test_node_details(hass: HomeAssistant, chat_setup: ChatSetup) -> None:
    entry, chat, _ = chat_setup
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(ANNA))}, name="Anna Hiking"
    )

    details = await chat.async_node_details(ANNA)
    assert details["long_name"] == "Anna Hiking"
    assert details["user_id"] == "!a1b2c3d4"
    assert details["hw_model"] == "T_ECHO"
    assert details["role"] == "CLIENT"
    assert details["favorite"] is True
    assert details["has_public_key"] is True
    assert details["battery_level"] == 81
    assert details["uptime_seconds"] == 3600
    assert details["device_id"] == device.id
    assert details["gateway_position"] == {
        "num": GATEWAY,
        "short_name": "4904",
        "long_name": "Home Gateway",
        "latitude": 47.0,
        "longitude": 8.0,
        "accuracy": None,
    }
    assert details["is_gateway"] is False
    position = details["position"]
    assert position["latitude"] == 47.01
    assert position["altitude"] == 500
    assert position["accuracy"] == 2918
    assert position["distance"] == pytest.approx(1112, abs=2)
    assert position["bearing"] == 0

    gateway = await chat.async_node_details(GATEWAY)
    assert gateway["is_gateway"] is True
    assert gateway["favorite"] is False
    assert gateway["position"]["distance"] == 0

    with pytest.raises(vol.Invalid, match="Unknown node"):
        await chat.async_node_details(0x22222222)


async def test_node_requests(chat_setup: ChatSetup) -> None:
    _, chat, client = chat_setup

    telemetry = await chat.async_node_request(ANNA, "telemetry")
    assert telemetry == {"deviceMetrics": {"batteryLevel": 77, "voltage": 3.8}}
    assert client.requests[-1] == ("telemetry", ANNA, "device_metrics")
    await chat.async_node_request(ANNA, "telemetry", "environment_metrics")
    assert client.requests[-1] == ("telemetry", ANNA, "environment_metrics")

    position = await chat.async_node_request(ANNA, "position")
    assert position["latitude"] == pytest.approx(47.02)
    assert position["longitude"] == pytest.approx(8.01)

    traceroute = await chat.async_node_request(ANNA, "traceroute")
    assert traceroute["route"] == [RELAY]
    # every hop gets a name so the panel can draw the route
    assert traceroute["nodes"][str(RELAY)]["long_name"] == "Meshtastic 1111"
    assert traceroute["nodes"][str(ANNA)]["short_name"] == "ANNA"
    assert traceroute["nodes"][str(GATEWAY)]["long_name"] == "Home Gateway"

    with pytest.raises(vol.Invalid, match="Unknown request"):
        await chat.async_node_request(ANNA, "reboot")


async def test_channel_details_and_activity(hass: HomeAssistant, chat_setup: ChatSetup) -> None:
    entry, chat, _ = chat_setup
    _fire_text(hass, entry, channel=1, message_id=1, text="first")
    _fire_text(hass, entry, channel=1, message_id=2, text="second")
    await hass.async_block_till_done()
    await chat.async_send("channel:1", "reply")
    await hass.async_block_till_done()

    details = await chat.async_channel_details(1)
    assert details["name"] == "SOSPrivate"
    assert details["role"] == "SECONDARY"
    assert details["public"] is False
    assert details["key_bytes"] == 20
    assert details["uplink_enabled"] is False
    assert details["gateway"] == {
        "region": "EU_868",
        "modem_preset": "LONG_FAST",
        "hop_limit": 3,
        "mqtt_enabled": True,
        "mqtt_address": "mqtt.example.org",
        "mqtt_encryption_enabled": False,
        "store_forward_enabled": False,
    }
    activity = details["activity"]
    assert (activity["messages"], activity["received"], activity["sent"]) == (3, 2, 1)
    assert activity["first_ts"] <= activity["last_ts"]
    assert [(n["num"], n["count"], n["long_name"]) for n in activity["nodes"]] == [(ANNA, 2, "Anna Hiking")]

    primary = await chat.async_channel_details(0)
    assert primary["name"] == "Primary"
    assert primary["public"] is True
    assert primary["key_bytes"] == 1
    assert primary["activity"]["messages"] == 0
    # the share links carry the key: only on request
    assert primary["url"] is None
    assert primary["url_all"] is None
    shared = await chat.async_channel_details(0, share_urls=True)
    assert shared["url"].startswith("https://meshtastic.org/e/?add=true#")
    assert shared["url_all"].startswith("https://meshtastic.org/e/#")

    with pytest.raises(vol.Invalid, match="Unknown channel"):
        await chat.async_channel_details(2)  # disabled


async def test_websocket_details_and_favorites(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, chat_setup: ChatSetup
) -> None:
    entry, _, client = chat_setup
    ws = await hass_ws_client(hass)

    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    gateway = (await ws.receive_json())["result"][0]
    assert gateway["can_favorite"] is True
    assert gateway["nodes"][0]["hw_model"] == "T_ECHO"
    assert gateway["nodes"][0]["battery_level"] == 81
    assert gateway["nodes"][0]["has_position"] is True

    await ws.send_json({"id": 2, "type": "meshtastic/chat/node", "entry_id": entry.entry_id, "node_id": ANNA})
    response = await ws.receive_json()
    assert response["success"]
    assert response["result"]["long_name"] == "Anna Hiking"
    assert response["result"]["position"]["bearing"] == 0

    await ws.send_json({"id": 3, "type": "meshtastic/chat/node", "entry_id": entry.entry_id, "node_id": 12345})
    response = await ws.receive_json()
    assert response["error"]["code"] == "not_found"

    await ws.send_json(
        {
            "id": 4,
            "type": "meshtastic/chat/node/request",
            "entry_id": entry.entry_id,
            "node_id": ANNA,
            "request": "traceroute",
        }
    )
    response = await ws.receive_json()
    assert response["success"]
    assert response["result"]["request"] == "traceroute"
    assert response["result"]["result"]["route"] == [RELAY]
    assert response["result"]["node"]["long_name"] == "Anna Hiking"

    client.request_error = MeshtasticApiClientError("No response for device_metrics")
    await ws.send_json(
        {
            "id": 5,
            "type": "meshtastic/chat/node/request",
            "entry_id": entry.entry_id,
            "node_id": ANNA,
            "request": "telemetry",
            "telemetry_type": "device_metrics",
        }
    )
    response = await ws.receive_json()
    assert not response["success"]
    assert response["error"]["message"] == "No response for device_metrics"
    client.request_error = None

    await ws.send_json(
        {"id": 6, "type": "meshtastic/chat/favorite", "entry_id": entry.entry_id, "node_id": ANNA, "favorite": False}
    )
    response = await ws.receive_json()
    assert response["success"]
    assert response["result"] == {"node_id": ANNA, "favorite": False}
    assert client.favorite_calls == [(ANNA, False)]

    await ws.send_json({"id": 7, "type": "meshtastic/chat/gateways"})
    gateway = (await ws.receive_json())["result"][0]
    assert gateway["nodes"][0]["favorite"] is False

    client.request_error = MeshtasticApiClientError("No acknowledgement received")
    await ws.send_json(
        {"id": 8, "type": "meshtastic/chat/favorite", "entry_id": entry.entry_id, "node_id": ANNA, "favorite": True}
    )
    response = await ws.receive_json()
    assert not response["success"]
    assert response["error"]["message"] == "No acknowledgement received"

    await ws.send_json({"id": 9, "type": "meshtastic/chat/channel", "entry_id": entry.entry_id, "index": 0})
    response = await ws.receive_json()
    assert response["success"]
    assert response["result"]["name"] == "Primary"

    await ws.send_json({"id": 10, "type": "meshtastic/chat/channel", "entry_id": entry.entry_id, "index": 7})
    response = await ws.receive_json()
    assert response["error"]["code"] == "not_found"


async def test_websocket_favorite_requires_admin(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str
) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, require_admin=False)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass, hass_read_only_access_token)

    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    result = (await ws.receive_json())["result"]
    assert result[0]["can_favorite"] is False

    # details and requests follow the gateway's "require admin" option, favourites are always admin only
    await ws.send_json({"id": 2, "type": "meshtastic/chat/node", "entry_id": entry.entry_id, "node_id": ANNA})
    assert (await ws.receive_json())["success"]

    await ws.send_json(
        {"id": 3, "type": "meshtastic/chat/favorite", "entry_id": entry.entry_id, "node_id": ANNA, "favorite": False}
    )
    response = await ws.receive_json()
    assert response["error"]["code"] == "unauthorized"
    assert client.favorite_calls == []
    await async_unload_chat(hass, entry)


async def test_websocket_ignore(hass: HomeAssistant, hass_ws_client: WebSocketGenerator, chat_setup: ChatSetup) -> None:
    entry, _, client = chat_setup
    ws = await hass_ws_client(hass)

    async def ignore(node_id: int, *, ignored: bool) -> dict[str, Any]:
        await ws.send_json_auto_id(
            {"type": "meshtastic/chat/ignore", "entry_id": entry.entry_id, "node_id": node_id, "ignored": ignored}
        )
        return await ws.receive_json()

    async def shown() -> tuple[bool, bool]:
        await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
        gateway = (await ws.receive_json())["result"][0]
        assert gateway["can_ignore"] is True
        await ws.send_json_auto_id({"type": "meshtastic/chat/node", "entry_id": entry.entry_id, "node_id": ANNA})
        return gateway["nodes"][0]["ignored"], (await ws.receive_json())["result"]["ignored"]

    assert await shown() == (False, False)
    assert (await ignore(ANNA, ignored=True))["result"] == {"node_id": ANNA, "ignored": True}
    assert await shown() == (True, True)
    assert (await ignore(ANNA, ignored=False))["success"]
    assert await shown() == (False, False)
    assert client.ignored_calls == [(ANNA, True), (ANNA, False)]

    client.request_error = MeshtasticApiClientError("No acknowledgement received")
    assert (await ignore(ANNA, ignored=True))["error"]["message"] == "No acknowledgement received"
    assert await shown() == (False, False)

    # the gateway itself, and a node it does not know: firmware would acknowledge that and do nothing
    client.ignored_calls.clear()
    for node_id in (GATEWAY, 12345):
        assert (await ignore(node_id, ignored=True))["error"]["code"] == "invalid_format"
    assert client.ignored_calls == []


async def test_websocket_ignore_requires_admin(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str
) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, require_admin=False)
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass, hass_read_only_access_token)

    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    assert (await ws.receive_json())["result"][0]["can_ignore"] is False

    await ws.send_json(
        {"id": 2, "type": "meshtastic/chat/ignore", "entry_id": entry.entry_id, "node_id": ANNA, "ignored": True}
    )
    assert (await ws.receive_json())["error"]["code"] == "unauthorized"
    assert client.ignored_calls == []
    await async_unload_chat(hass, entry)


async def test_interface_set_ignored_node() -> None:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._node_database[ANNA] = {"num": ANNA, "user": {"id": "!a1b2c3d4"}}
    interface.send_admin_message_await_response = AsyncMock()

    for ignored, field in ((True, "set_ignored_node"), (False, "remove_ignored_node")):
        await interface.set_ignored_node(ANNA, ignored=ignored)
        call = interface.send_admin_message_await_response.call_args
        assert (call.kwargs["node"], call.kwargs["expect_response"]) == (None, False)
        assert call.kwargs["message"].WhichOneof("payload_variant") == field
        assert getattr(call.kwargs["message"], field) == ANNA
        assert interface.nodes()[ANNA]["isIgnored"] is ignored


async def test_interface_set_favorite_node() -> None:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._node_database[ANNA] = {
        "num": ANNA,
        "user": {"id": "!a1b2c3d4", "longName": "Anna Hiking", "shortName": "ANNA"},
    }
    interface.send_admin_message_await_response = AsyncMock()

    await interface.set_favorite_node(ANNA, favorite=True)
    call = interface.send_admin_message_await_response.call_args
    assert call.kwargs["node"] is None
    assert call.kwargs["expect_response"] is False
    assert call.kwargs["message"].set_favorite_node == ANNA
    assert interface.nodes()[ANNA]["isFavorite"] is True

    await interface.set_favorite_node(ANNA, favorite=False)
    message = interface.send_admin_message_await_response.call_args.kwargs["message"]
    assert message.WhichOneof("payload_variant") == "remove_favorite_node"
    assert message.remove_favorite_node == ANNA
    assert interface.nodes()[ANNA]["isFavorite"] is False

    # a node the local database does not know yet (only seen through its messages) gets a record
    await interface.set_favorite_node(RELAY, favorite=True)
    assert interface.nodes()[RELAY]["isFavorite"] is True
    assert interface.nodes()[RELAY]["user"]["id"] == "!11111111"


async def test_api_client_set_favorite_wraps_errors() -> None:
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(set_favorite_node=AsyncMock(side_effect=MeshtasticError("no ack")))
    with pytest.raises(MeshtasticApiClientError) as raised:
        await client.async_set_favorite(ANNA, favorite=True)
    assert raised.value.translation_key == "request_failed"
    assert raised.value.translation_placeholders == {"error": "no ack"}
    assert _error_text(raised.value) == "no ack"
    client._interface.set_favorite_node.assert_awaited_once_with(ANNA, favorite=True)


async def test_set_channel(chat_setup: ChatSetup) -> None:
    _, chat, client = chat_setup
    user = SimpleNamespace(name="Steve Smith", is_admin=True)

    async def set_channel(index: int, **changes: Any) -> dict[str, Any]:
        expected_url = client.channel_url([index], lora=False)
        return await chat.async_set_channel(index, expected_url=expected_url, **changes)

    # a free slot becomes a secondary channel with a fresh 256 bit key
    created = await set_channel(3, name="Hikers", user=user)
    assert (created["index"], created["role"], created["name"]) == (3, "SECONDARY", "Hikers")
    assert created["key_bytes"] == 32
    assert created["public"] is False
    assert created["url"].startswith("https://meshtastic.org/e/?add=true#")
    assert client.written_channels[-1]["role"] == "SECONDARY"
    first_key = client.written_channels[-1]["psk"]
    assert len(first_key) == 32

    # renaming keeps the key
    renamed = await set_channel(3, name="Hikers2")
    assert renamed["name"] == "Hikers2"
    assert client.written_channels[-1]["psk"] == first_key

    # key choices
    assert (await set_channel(3, key="default"))["public"] is True
    assert client.written_channels[-1]["psk"] == b"\x01"
    await set_channel(3, key="none")
    assert client.written_channels[-1]["psk"] == b""
    await set_channel(3, key="random128")
    assert len(client.written_channels[-1]["psk"]) == 16
    await set_channel(3, key=base64.b64encode(b"k" * 16).decode())
    assert client.written_channels[-1]["psk"] == b"k" * 16

    # flags and position precision
    flags = await set_channel(3, uplink_enabled=True, position_precision=13)
    assert flags["uplink_enabled"] is True
    assert flags["downlink_enabled"] is False
    assert flags["position_precision_bits"] == 13
    assert flags["position_precision"] == 2918

    # disabling frees the slot again
    disabled = await set_channel(3, role="DISABLED")
    assert disabled == {"index": 3, "role": "DISABLED", "conversation": "channel:3"}
    targets = await chat.async_targets()
    assert targets["free_channel_indexes"] == [2, 3, 4, 5, 6, 7]

    # the primary channel can be renamed and its flags changed, but it keeps its role and key
    primary = await set_channel(0, name="Main", uplink_enabled=True)
    assert primary["name"] == "Main"
    assert client.written_channels[-1]["role"] == "PRIMARY"
    assert client.written_channels[-1]["psk"] == b"\x01"

    with pytest.raises(vol.Invalid, match="primary channel cannot be disabled"):
        await set_channel(0, role="DISABLED")
    with pytest.raises(vol.Invalid, match="key of the primary channel"):
        await set_channel(0, key="random")
    with pytest.raises(vol.Invalid, match="Only channel 0"):
        await set_channel(1, role="PRIMARY")
    with pytest.raises(vol.Invalid, match="limited to 11 bytes"):
        await set_channel(1, name="x" * 12)
    with pytest.raises(vol.Invalid, match="not valid base64"):
        await set_channel(1, key="!!!")
    with pytest.raises(vol.Invalid, match="A key must be"):
        await set_channel(1, key=base64.b64encode(b"short").decode())
    with pytest.raises(vol.Invalid, match="between 0 and 7"):
        await set_channel(8)


async def _set_channel(chat: MeshtasticChat, index: int, **changes: Any) -> dict[str, Any]:
    expected_url = chat.entry.runtime_data.client.channel_url([index], lora=False)
    return await chat.async_set_channel(index, expected_url=expected_url, **changes)


async def test_a_replaced_channel_gets_another_fingerprint(hass: HomeAssistant) -> None:
    """The panel keeps unsent text per slot and must not offer it to the channel that takes the slot next."""
    chat = await async_setup_chat(hass, _make_entry(hass, FakeClient()))

    async def fingerprint() -> str:
        return next(c["fingerprint"] for c in (await chat.async_targets())["channels"] if c["index"] == 3)

    await _set_channel(chat, 3, name="Hikers", key=base64.b64encode(b"k" * 16).decode())
    first = await fingerprint()

    await _set_channel(chat, 3, uplink_enabled=True, position_precision=13)
    assert await fingerprint() == first

    await _set_channel(chat, 3, role="DISABLED")
    await _set_channel(chat, 3, name="Hikers", key=base64.b64encode(b"q" * 16).decode())
    second = await fingerprint()
    assert second != first

    await _set_channel(chat, 3, name="Climbers")
    assert await fingerprint() not in (first, second)


@pytest.mark.parametrize("replacement", [("SECONDARY", "Forest"), ("DISABLED", "")])
async def test_a_text_is_not_sent_to_the_channel_that_took_the_slot(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, chat_setup: ChatSetup, replacement: tuple[str, str]
) -> None:
    entry, chat, client = chat_setup
    ws = await hass_ws_client(hass)
    shown = next(c for c in (await chat.async_targets())["channels"] if c["index"] == 1)
    request = {
        "type": "meshtastic/chat/send",
        "entry_id": entry.entry_id,
        "conversation": "channel:1",
        "text": "for the channel shown",
        "fingerprint": shown["fingerprint"],
    }

    await ws.send_json({"id": 1, **request})
    assert (await ws.receive_json())["success"]
    await hass.async_block_till_done()

    role, name = replacement
    client.channels[1] = client._channel(1, role, name, "Zm9yZXN0Zm9yZXN0Zm9yZXM=")
    await ws.send_json({"id": 2, **request})
    response = await ws.receive_json()
    await hass.async_block_till_done()

    assert not response["success"]
    assert response["error"]["code"] == "channel_changed"
    assert len(client.sent) == 1
    assert len(chat.history("channel:1")) == 1


async def test_a_text_is_not_sent_when_its_channel_cannot_be_checked(
    monkeypatch: pytest.MonkeyPatch, hass: HomeAssistant, hass_ws_client: WebSocketGenerator, chat_setup: ChatSetup
) -> None:
    entry, chat, client = chat_setup
    ws = await hass_ws_client(hass)
    monkeypatch.setattr(client, "async_get_channels", AsyncMock(side_effect=MeshtasticApiClientError("not ready")))

    await ws.send_json(
        {
            "id": 1,
            "type": "meshtastic/chat/send",
            "entry_id": entry.entry_id,
            "conversation": "channel:1",
            "text": "hi",
            "fingerprint": "x",
        }
    )
    response = await ws.receive_json()

    assert response["error"] == {"code": "unknown_error", "message": "not ready"}
    assert client.sent == []
    assert chat.history("channel:1") == []


async def test_the_fingerprint_follows_what_a_channel_takes_from_the_radio(hass: HomeAssistant) -> None:
    """A channel without a key uses the primary channel's, and one without a name is named after the modem preset."""
    client = FakeClient()
    client.channels[1] = client._channel(1, "SECONDARY", "Hikers", "")
    client.channels[2] = client._channel(2, "SECONDARY", "", base64.b64encode(b"k" * 16).decode())
    chat = await async_setup_chat(hass, _make_entry(hass, client))

    async def fingerprints() -> list[str]:
        return [channel["fingerprint"] for channel in (await chat.async_targets())["channels"]]

    primary, no_key, no_name = await fingerprints()

    client.channels[1]["settings"]["psk"] = client.channels[0]["settings"]["psk"]
    client.channels[2]["settings"]["name"] = "LongFast"
    assert await fingerprints() == [primary, no_key, no_name]
    client.channels[1]["settings"]["psk"] = ""
    client.channels[2]["settings"]["name"] = ""

    client.channels[0]["settings"]["psk"] = base64.b64encode(b"p" * 16).decode()
    new_primary, other_key, same = await fingerprints()
    assert new_primary != primary
    assert other_key != no_key
    assert same == no_name

    client.preset_name = "MediumFast"
    assert (await fingerprints())[1] == other_key
    assert (await fingerprints())[2] != no_name


async def test_channels_with_the_same_name_and_key_get_different_fingerprints(hass: HomeAssistant) -> None:
    """Chat users must not learn from it that private channels with the same name share a key."""
    fingerprints = set()
    for _ in range(2):
        chat = await async_setup_chat(hass, _make_entry(hass, FakeClient()))
        for index in (3, 4):
            await _set_channel(chat, index, name="Hikers", key=base64.b64encode(b"k" * 16).decode())
        channels = (await chat.async_targets())["channels"]
        fingerprints |= {c["fingerprint"] for c in channels if c["index"] in (3, 4)}

    assert len(fingerprints) == 4


async def test_fingerprints_use_a_private_value_of_the_installation(
    hass: HomeAssistant, hass_storage: dict[str, Any], hass_ws_client: WebSocketGenerator
) -> None:
    """The same channels get the same fingerprints after a restart, and others on another installation."""
    entry = _make_entry(hass, FakeClient(), require_admin=False)

    async def fingerprints() -> list[str]:
        chat = await async_setup_chat(hass, entry)
        return [channel["fingerprint"] for channel in (await chat.async_targets())["channels"]]

    first = await fingerprints()
    secret = hass_storage[CHAT_FINGERPRINT_STORAGE_KEY]["data"]["secret"]
    assert len(bytes.fromhex(secret)) == 32

    del hass.data[DATA_CHAT_FINGERPRINT_SECRET]  # as after a restart
    assert await fingerprints() == first

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
    assert secret not in json.dumps(await ws.receive_json())

    del hass.data[DATA_CHAT_FINGERPRINT_SECRET]
    del hass_storage[CHAT_FINGERPRINT_STORAGE_KEY]
    assert not set(await fingerprints()) & set(first)
    await async_unload_chat(hass, entry)


async def test_a_failed_first_fingerprint_write_is_retried_on_reload(
    hass: HomeAssistant, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient first-write failure must not change an unchanged channel's fingerprint after a restart."""
    entry = _make_entry(hass, FakeClient())

    async def fingerprints() -> list[str]:
        chat = await async_setup_chat(hass, entry)
        return [channel["fingerprint"] for channel in (await chat.async_targets())["channels"]]

    original_write = storage._FileStoreIO.async_write

    async def failing_write(self: storage._FileStoreIO, mode: str, json_data: str | bytes) -> None:
        if self._key == CHAT_FINGERPRINT_STORAGE_KEY:
            msg = "disk"
            raise WriteError(msg)
        await original_write(self, mode, json_data)

    with monkeypatch.context() as patched:
        patched.setattr(storage._FileStoreIO, "async_write", failing_write)
        first = await fingerprints()
        assert CHAT_FINGERPRINT_STORAGE_KEY not in hass_storage

        await async_unload_chat(hass, entry)  # still failing: the same value is kept, not a new one
        assert await fingerprints() == first
        assert CHAT_FINGERPRINT_STORAGE_KEY not in hass_storage

    await async_unload_chat(hass, entry)  # storage has recovered; reloading the gateway retries the save
    assert await fingerprints() == first
    assert hass_storage[CHAT_FINGERPRINT_STORAGE_KEY]["data"]["secret"]
    assert DATA_CHAT_FINGERPRINT_SECRET_UNSAVED not in hass.data

    del hass.data[DATA_CHAT_FINGERPRINT_SECRET]  # as after a restart
    assert await fingerprints() == first
    await async_unload_chat(hass, entry)


async def test_gateways_set_up_together_share_the_private_value(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    entries = [_make_entry(hass, FakeClient()) for _ in range(3)]
    chats = await asyncio.gather(*(async_setup_chat(hass, entry) for entry in entries))

    stored = bytes.fromhex(hass_storage[CHAT_FINGERPRINT_STORAGE_KEY]["data"]["secret"])
    assert {chat._fingerprint_secret for chat in chats} == {stored}
    for entry in entries:
        await async_unload_chat(hass, entry)


async def test_the_private_value_is_loaded_again_after_an_error(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _make_entry(hass, FakeClient())
    with monkeypatch.context() as patched:
        patched.setattr(Store, "async_load", AsyncMock(side_effect=HomeAssistantError("disk")))
        with pytest.raises(HomeAssistantError):
            await async_setup_chat(hass, entry)

    chat = await async_setup_chat(hass, entry)
    assert chat._fingerprint_secret
    await async_unload_chat(hass, entry)


@pytest.mark.parametrize(
    ("level", "admin_allowed", "user_allowed"),
    [("off", False, False), ("admin", True, False), ("all", True, True)],
)
async def test_websocket_channel_set_permissions(  # noqa: PLR0913
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
    *,
    level: str,
    admin_allowed: bool,
    user_allowed: bool,
) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, require_admin=False, channel_management=level)
    await async_setup_chat(hass, entry)

    for token, allowed in ((None, admin_allowed), (hass_read_only_access_token, user_allowed)):
        ws = await hass_ws_client(hass, token) if token else await hass_ws_client(hass)
        await ws.send_json({"id": 1, "type": "meshtastic/chat/gateways"})
        gateway = (await ws.receive_json())["result"][0]
        assert gateway["can_manage_channels"] is allowed
        assert gateway["free_channel_indexes"] == [2, 3, 4, 5, 6, 7]

        # the channel's share link (it contains the key) follows the same permission
        await ws.send_json({"id": 2, "type": "meshtastic/chat/channel", "entry_id": entry.entry_id, "index": 1})
        details = (await ws.receive_json())["result"]
        assert (details["url"] is not None) is allowed
        assert (details["settings_url"] is not None) is allowed

        change = {"type": "meshtastic/chat/channel/set", "entry_id": entry.entry_id}
        await ws.send_json({"id": 3, **change, "index": 2, "name": "New", "expected_url": None})
        response = await ws.receive_json()
        if allowed:
            assert response["success"]
            assert response["result"]["name"] == "New"
            client.channels[2] = FakeClient._channel(2, "DISABLED", "", "")
        else:
            assert response["error"]["code"] == "unauthorized"

    if admin_allowed:
        ws = await hass_ws_client(hass)
        change |= {"index": 1, "expected_url": client.channel_url([1], lora=False)}
        await ws.send_json({"id": 3, **change, "key": "!!!"})
        response = await ws.receive_json()
        assert response["error"]["code"] == "invalid_format"

        client.request_error = MeshtasticApiClientError("No acknowledgement received")
        await ws.send_json({"id": 4, **change, "name": "X"})
        response = await ws.receive_json()
        assert response["error"]["code"] == "unknown_error"
        assert response["error"]["message"] == "No acknowledgement received"
    await async_unload_chat(hass, entry)


async def test_websocket_channel_set_refuses_a_replaced_channel(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, require_admin=False, channel_management="admin")
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "meshtastic/chat/channel", "entry_id": entry.entry_id, "index": 1})
    opened = (await ws.receive_json())["result"]["settings_url"]

    # both slots are taken by another channel while the editor and the new channel form stay open
    client.channels[1] = FakeClient._channel(1, "SECONDARY", "New", "AQ==")
    client.channels[2] = FakeClient._channel(2, "SECONDARY", "Taken", "AQ==")
    stale = [
        {"index": 1, "role": "DISABLED", "expected_url": opened},
        {"index": 1, "name": "Old2", "expected_url": opened},
        {"index": 2, "role": "SECONDARY", "name": "Mine", "expected_url": None},
    ]
    command = {"type": "meshtastic/chat/channel/set", "entry_id": entry.entry_id}
    for message_id, change in enumerate(stale, 2):
        await ws.send_json({"id": message_id, **command, **change})
        response = await ws.receive_json()
        assert response["error"]["code"] == "invalid_format"
        assert "changed since it was opened" in response["error"]["message"]
    # a panel from before this check does not say which channel it shows
    await ws.send_json({"id": 5, **command, "index": 1, "role": "DISABLED"})
    error = (await ws.receive_json())["error"]
    assert error["code"] == "invalid_format"
    assert "expected_url" in error["message"]
    assert client.written_channels == []

    await ws.send_json({"id": 6, "type": "meshtastic/chat/channel", "entry_id": entry.entry_id, "index": 1})
    current = (await ws.receive_json())["result"]["settings_url"]
    client.hop_limit = 2  # a setting of the gateway, not of the channel
    await ws.send_json({"id": 7, **command, "index": 1, "role": "DISABLED", "expected_url": current})
    assert (await ws.receive_json())["success"]
    await ws.send_json({"id": 8, **command, "index": 1, "name": "Mine", "expected_url": None})
    assert (await ws.receive_json())["success"]
    await async_unload_chat(hass, entry)


@pytest.mark.parametrize(
    ("index", "on_radio", "change"),
    [
        (1, ("SECONDARY", "New", "AQ=="), {"name": "Old2"}),
        (1, ("SECONDARY", "New", "AQ=="), {"role": "DISABLED"}),
        (1, ("DISABLED", "", ""), {"uplink_enabled": True}),
        (2, ("SECONDARY", "Taken", "AQ=="), {"role": "SECONDARY", "name": "Mine"}),
    ],
    ids=["change", "disable", "change-of-a-deleted-one", "new-in-a-taken-slot"],
)
async def test_a_channel_changed_only_on_the_radio_is_not_overwritten(
    chat_setup: ChatSetup, index: int, on_radio: tuple[str, str, str], change: dict[str, Any]
) -> None:
    _, chat, client = chat_setup
    opened = client.channel_url([index], lora=False)
    client.changed_on_radio[index] = FakeClient._channel(index, *on_radio)

    with pytest.raises(vol.Invalid, match="changed since it was opened"):
        await chat.async_set_channel(index, expected_url=opened, **change)
    assert client.written_channels == []

    await chat.async_set_channel(index, expected_url=client.channel_url([index], lora=False), name="Again")
    assert [c["name"] for c in client.written_channels] == ["Again"]


async def test_a_channel_that_cannot_be_read_is_not_written(chat_setup: ChatSetup) -> None:
    _, chat, client = chat_setup
    client.request_error = MeshtasticApiClientError("No answer")
    write = client.async_write_channel = AsyncMock()

    with pytest.raises(MeshtasticApiClientError, match="No answer"):
        await chat.async_set_channel(1, expected_url=client.channel_url([1], lora=False), name="New")
    write.assert_not_awaited()


async def test_websocket_channel_set_checks_after_a_running_change(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    client = FakeClient()
    entry = _make_entry(hass, client, require_admin=False, channel_management="admin")
    await async_setup_chat(hass, entry)
    ws = await hass_ws_client(hass)
    writing, finish, write = asyncio.Event(), asyncio.Event(), client.async_write_channel

    async def slow_write(*args: Any, **kwargs: Any) -> dict[str, Any]:
        writing.set()
        await finish.wait()
        return await write(*args, **kwargs)

    client.async_write_channel = slow_write
    opened = client.channel_url([1], lora=False)
    change = {"type": "meshtastic/chat/channel/set", "entry_id": entry.entry_id, "index": 1, "expected_url": opened}
    await ws.send_json({"id": 1, **change, "name": "New"})
    await writing.wait()
    await ws.send_json({"id": 2, **change, "role": "DISABLED"})
    await ws.send_json({"id": 3, "type": "ping"})
    assert (await ws.receive_json())["type"] == "pong"  # the second change has started by now
    finish.set()
    responses = {r["id"]: r for r in [await ws.receive_json(), await ws.receive_json()]}
    assert responses[1]["success"]
    assert "changed since it was opened" in responses[2]["error"]["message"]
    assert [c["name"] for c in client.written_channels] == ["New"]
    await async_unload_chat(hass, entry)


async def test_channel_details_url_belongs_to_the_settings(chat_setup: ChatSetup) -> None:
    _, chat, client = chat_setup
    opened = client.channel_url([1], lora=False)
    get_config = client.async_get_node_local_config

    async def replace_channel() -> dict[str, Any]:
        client.channels[1] = FakeClient._channel(1, "SECONDARY", "New", "AQ==")
        return await get_config()

    client.async_get_node_local_config = replace_channel
    details = await chat.async_channel_details(1, share_urls=True)
    assert details["name"] == "SOSPrivate"
    assert details["settings_url"] == opened


async def test_interface_write_and_request_channel() -> None:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._connected_node_channels = [channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY)]
    interface._connected_node_ready.set()
    channel = channel_pb2.Channel(index=3, role=channel_pb2.Channel.Role.SECONDARY)
    channel.settings.name = "Hikers"
    channel.settings.psk = b"k" * 32
    response = SimpleNamespace(app_payload=admin_pb2.AdminMessage())
    response.app_payload.get_channel_response.CopyFrom(channel)
    interface.send_admin_message_await_response = AsyncMock(return_value=response)

    await interface.write_channel(channel)
    call = interface.send_admin_message_await_response.call_args_list[0]
    assert call.kwargs["node"] is None
    assert call.kwargs["expect_response"] is False
    assert call.kwargs["message"].set_channel.settings.name == "Hikers"
    channels = interface.connected_node_channels()
    assert [c.index for c in channels] == [0, 1, 2, 3]
    assert channels[1].role == channel_pb2.Channel.Role.DISABLED
    assert channels[3].settings.name == "Hikers"

    read = await interface.request_channel(3)
    assert interface.send_admin_message_await_response.call_args.kwargs["message"].get_channel_request == 4
    assert read.settings.psk == b"k" * 32


async def test_api_client_channel_url_and_write() -> None:
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._logger = MagicMock()
    primary = channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY)
    primary.settings.psk = b"\x01"
    second = channel_pb2.Channel(index=1, role=channel_pb2.Channel.Role.SECONDARY)
    second.settings.name = "SOS"
    second.settings.psk = b"s" * 16
    local_config = localonly_pb2.LocalConfig()
    local_config.lora.region = config_pb2.Config.LoRaConfig.RegionCode.EU_868
    client._interface = SimpleNamespace(
        connected_node_channels=lambda: [primary, second, channel_pb2.Channel(index=2)],
        connected_node_local_config=lambda: local_config,
        write_channel=AsyncMock(side_effect=MeshtasticError("timeout")),
    )

    def decode(url: str) -> apponly_pb2.ChannelSet:
        encoded = url.split("#", 1)[1]
        return apponly_pb2.ChannelSet.FromString(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))

    url = client.channel_url()
    assert url.startswith("https://meshtastic.org/e/#")
    channel_set = decode(url)
    assert [s.name for s in channel_set.settings] == ["", "SOS"]
    assert channel_set.lora_config.region == config_pb2.Config.LoRaConfig.RegionCode.EU_868

    url_add = client.channel_url([1], add=True)
    assert url_add.startswith("https://meshtastic.org/e/?add=true#")
    assert [s.name for s in decode(url_add).settings] == ["SOS"]
    assert client.channel_url([2]) is None

    settings_url = client.channel_url([1], lora=False)
    local_config.lora.hop_limit = 2
    assert client.channel_url([1], lora=False) == settings_url
    second.settings.psk = b"t" * 16
    assert client.channel_url([1], lora=False) != settings_url

    # the write could not be confirmed by reading it back, so it is not reported as saved
    with pytest.raises(MeshtasticApiClientError):
        await client.async_write_channel(
            3,
            role="SECONDARY",
            name="New",
            psk=b"k" * 32,
            uplink_enabled=True,
            downlink_enabled=False,
            position_precision=13,
        )
    written = client._interface.write_channel.call_args.args[0]
    assert written.index == 3
    assert written.role == channel_pb2.Channel.Role.SECONDARY
    assert written.settings.uplink_enabled is True
    assert written.settings.module_settings.position_precision == 13


async def test_gateway_details_and_map(hass: HomeAssistant, chat_setup: ChatSetup) -> None:
    entry, chat, _ = chat_setup

    details = await chat.async_node_details(GATEWAY)
    assert details["is_gateway"] is True
    roles = {role.pop("value"): role for role in details["gateway_info"].pop("roles")}
    assert roles["ROUTER"]["role_label"] == "Router"
    assert "exceptional" in roles["ROUTER"]["role_description"]
    assert not {"REPEATER", "ROUTER_CLIENT"} & set(roles)  # deprecated
    assert details["gateway_info"] == {
        "firmware_version": "2.7.26.abcdef",
        "long_name_max_bytes": 39,
        "short_name_max_bytes": 4,
        "hw_model": "HELTEC_V3",
        "role": "CLIENT",
        "region": "EU_868",
        "modem_preset": "LONG_FAST",
        "hop_limit": 3,
        "tx_power": None,
        "tx_enabled": True,
        "mqtt_enabled": True,
        "channels": 2,
        "nodes_known": 2,
        "messages_today": 0,
        "messages_total": 0,
        "title": "Home Gateway",
    }
    assert details["activity"] is None
    _fire_text(hass, entry, channel=1, message_id=1, text="today")
    await hass.async_block_till_done()
    info = (await chat.async_node_details(GATEWAY))["gateway_info"]
    assert (info["messages_today"], info["messages_total"]) == (1, 1)
    assert (await chat.async_node_details(ANNA))["gateway_info"] is None

    nodes = await chat.async_map_nodes()
    assert nodes["nodes_known"] == 2
    assert [(n["num"], n["is_gateway"]) for n in nodes["nodes"]] == [(GATEWAY, True), (ANNA, False)]
    assert nodes["nodes"][1]["position"]["distance"] == pytest.approx(1112, abs=2)
    # the map draws the accuracy of a shared position as a circle around the marker
    assert nodes["nodes"][1]["position"]["accuracy"] == 2918


async def test_websocket_map(hass: HomeAssistant, hass_ws_client: WebSocketGenerator, chat_setup: ChatSetup) -> None:
    entry, _, _ = chat_setup
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "meshtastic/chat/map", "entry_id": entry.entry_id})
    response = await ws.receive_json()
    assert response["success"]
    assert [n["short_name"] for n in response["result"]["nodes"]] == ["4904", "ANNA"]


async def test_api_text_message_event_carries_the_signal() -> None:
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._hass = MagicMock()
    client._config_entry_id = "e1"
    node = MeshNode(id=ANNA, user_id="!a1b2c3d4", short_name="ANNA", long_name="Anna Hiking")
    client._interface = SimpleNamespace(connected_node=lambda: {"num": GATEWAY}, find_node=lambda **_kwargs: node)
    client._store_forward_seen = {}

    def packet(reply_id: int = 0, **mesh: Any) -> SimpleNamespace:
        return SimpleNamespace(
            from_id=ANNA,
            to_id=BROADCAST,
            channel_index=1,
            app_payload="hello",
            data=SimpleNamespace(reply_id=reply_id),
            mesh_packet=SimpleNamespace(
                **{
                    "id": 42,
                    "rx_snr": 0.0,
                    "rx_rssi": 0,
                    "hop_start": 0,
                    "hop_limit": 0,
                    "via_mqtt": False,
                    "xeddsa_signed": False,
                    "decoded": SimpleNamespace(reply_id=reply_id, emoji=0),
                    **mesh,
                }
            ),
        )

    await client._on_text_message(node, packet(rx_snr=1.25, rx_rssi=-103, hop_start=3, hop_limit=2))
    event = client._hass.bus.async_fire.call_args.args[1]
    assert event["data"]["to"] == {"node": None, "channel": 1}
    assert (event["data"]["rx_snr"], event["data"]["rx_rssi"], event["data"]["hops_away"]) == (1.25, -103, 1)
    assert event["message_id"] == 42

    # a packet from firmware that does not report the hops (hop_start 0) has an unknown hop count
    await client._on_text_message(node, packet())
    event = client._hass.bus.async_fire.call_args.args[1]
    assert event["data"]["hops_away"] is None
    assert event["data"]["reply_id"] is None

    # a reply names the packet it answers
    await client._on_text_message(node, packet(reply_id=777))
    event = client._hass.bus.async_fire.call_args.args[1]
    assert event["data"]["reply_id"] == 777


async def test_interface_sends_a_reply_with_its_own_packet_id() -> None:
    interface = MeshInterface(connection=MagicMock())
    interface._connected_node_info = SimpleNamespace(my_node_num=GATEWAY)
    interface._connection.send_mesh_packet = AsyncMock(return_value=None)

    await interface.send_text_message("agreed", ANNA, packet_id=555, reply_id=321)
    kwargs = interface._connection.send_mesh_packet.call_args.kwargs
    assert (kwargs["packet_id"], kwargs["reply_id"], kwargs["message"]) == (555, 321, b"agreed")

    interface._connection.generate_packet_id = lambda: 99
    assert interface.generate_packet_id() == 99


async def test_connection_marks_the_packet_as_a_reply() -> None:
    sent = []

    class Connection(ClientApiConnection):
        async def send_packet(self, to_radio: Any) -> bool:
            sent.append(to_radio.packet)
            return True

    connection = Connection.__new__(Connection)
    connection._current_packet_id = None
    await connection.send_mesh_packet(ANNA, b"hi", packet_id=555, reply_id=321)
    assert (sent[-1].id, sent[-1].decoded.reply_id) == (555, 321)

    await connection.send_mesh_packet(ANNA, b"hi")
    assert sent[-1].id != 555
    assert sent[-1].decoded.reply_id == 0


@pytest.mark.parametrize(("configured", "sent_with"), [(5, 5), (0, 0), (9, 7)])
async def test_message_without_acknowledgement_uses_the_hop_limit_of_the_radio(configured: int, sent_with: int) -> None:
    """Firmware fills in a missing limit only when an acknowledgement is requested; else no node would relay it."""
    sent: list[mesh_pb2.MeshPacket] = []

    class Connection(ClientApiConnection):
        async def send_packet(self, to_radio: mesh_pb2.ToRadio) -> bool:
            sent.append(to_radio.packet)
            return True

    interface = MeshInterface(connection=Connection())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._connected_node_local_config.lora.hop_limit = configured

    await interface.send_text_message("hi")
    assert (sent[-1].want_ack, sent[-1].hop_limit) == (False, sent_with)


@pytest.mark.parametrize(("requested", "sent_with"), [(0, 0), (5, 5), (7, 7), (9, 7)])
async def test_a_requested_hop_limit_is_used_for_that_message_only(requested: int, sent_with: int) -> None:
    """A reply can ask for more hops than the radio is set to, without changing the radio's setting."""
    sent: list[mesh_pb2.MeshPacket] = []

    class Connection(ClientApiConnection):
        async def send_packet(self, to_radio: mesh_pb2.ToRadio) -> bool:
            sent.append(to_radio.packet)
            return True

    interface = MeshInterface(connection=Connection())
    interface._connected_node_info = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY)
    interface._connected_node_local_config.lora.hop_limit = 3

    await interface.send_text_message("hi", hop_limit=requested)
    assert sent[-1].hop_limit == sent_with
    assert interface._connected_node_local_config.lora.hop_limit == 3

    await interface.send_text_message("hi again")
    assert sent[-1].hop_limit == 3


async def test_older_messages_are_found_after_the_clock_was_set_back(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = _make_entry(hass, FakeClient())
    chat = await async_setup_chat(hass, entry)
    times = [500, 501, 502, 100, 101]
    chat._conversations["channel:1"] = [{"id": f"m{i}", "ts": ts, "text": str(i)} for i, ts in enumerate(times)]
    ws = await hass_ws_client(hass)

    async def page(**which: Any) -> list[str]:
        await ws.send_json_auto_id(
            {
                "type": "meshtastic/chat/history",
                "entry_id": entry.entry_id,
                "conversation": "channel:1",
                "limit": 2,
                **which,
            }
        )
        return [m["id"] for m in (await ws.receive_json())["result"]]

    assert await page() == ["m3", "m4"]
    assert await page(before_id="m3") == ["m1", "m2"]
    assert await page(before_id="m1") == ["m0"]
    assert await page(before_id="m0") == []
    assert await page(before_id="trimmed") == []
    # a panel from before this asks by time
    assert await page(before=101) == ["m3"]
    await async_unload_chat(hass, entry)


async def test_panels_hear_of_a_restart_too_short_to_be_unavailable(hass: HomeAssistant) -> None:
    """The node can have other settings afterwards, which an open panel has to read again."""
    entry = _make_entry(hass, FakeClient())
    chat = await async_setup_chat(hass, entry)
    updates: list[dict[str, Any]] = []
    unsubscribe = async_dispatcher_connect(hass, SIGNAL_CHAT_UPDATE, updates.append)

    chat._on_coordinator_update()  # node data only
    await hass.async_block_till_done()
    assert updates == []

    entry.runtime_data.coordinator.link_generation += 1
    chat._on_coordinator_update()
    chat._on_coordinator_update()
    await hass.async_block_till_done()
    assert updates == [{"entry_id": entry.entry_id, "kind": "gateway", "available": True}]
    unsubscribe()
    await async_unload_chat(hass, entry)


async def test_reply_is_sent_with_the_packet_id_and_kept_with_the_quote(
    hass: HomeAssistant, chat_setup: ChatSetup
) -> None:
    entry, chat, client = chat_setup
    _fire_text(hass, entry, channel=1, message_id=7001, text="Who is up for a hike on Saturday afternoon?")
    await hass.async_block_till_done()
    original = chat.history("channel:1")[-1]

    message = await chat.async_send("channel:1", "Count me in", reply_to=original["id"])
    await hass.async_block_till_done()
    assert message["reply_to"] == 7001
    assert message["reply_preview"] == {
        "id": original["id"],
        "from": ANNA,
        "name": "Anna Hiking",
        "text": "Who is up for a hike on Saturday afternoon?",
    }
    assert client.sent_ids[-1] == (message["packet_id"], 7001)
    assert message["packet_id"] is not None

    # replying to our own message works as soon as it is sent: its packet id was chosen up front
    again = await chat.async_send("channel:1", "Meet at 2", reply_to=message["id"])
    await hass.async_block_till_done()
    assert client.sent_ids[-1] == (again["packet_id"], message["packet_id"])
    assert again["reply_preview"]["text"] == "Count me in"

    # a message of another conversation, an unknown one or one without a packet id cannot be answered
    for reply_to in ("nope", original["id"]):
        with pytest.raises(vol.Invalid, match="not available"):
            await chat.async_send("channel:0", "x", reply_to=reply_to)
    chat._conversations["channel:1"][0]["packet_id"] = None
    with pytest.raises(vol.Invalid, match="not available"):
        await chat.async_send("channel:1", "x", reply_to=chat.history("channel:1")[0]["id"])


async def test_received_reply_is_linked_to_the_quoted_message(hass: HomeAssistant, chat_setup: ChatSetup) -> None:
    entry, chat, _ = chat_setup
    _fire_text(hass, entry, channel=1, message_id=7001, text="x" * 120)
    for message_id, text, reply_id in ((7002, "agreed", 7001), (7003, "late", 1)):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_TEXT_MESSAGE,
            {
                "config_entry_id": entry.entry_id,
                "message_id": message_id,
                "data": {"from": RELAY, "to": {"node": None, "channel": 1}, "message": text, "reply_id": reply_id},
            },
        )
    await hass.async_block_till_done()
    first, reply, unknown = chat.history("channel:1")
    assert first["reply_to"] is None
    assert first["reply_preview"] is None
    assert reply["reply_to"] == 7001
    assert reply["reply_preview"]["name"] == "Anna Hiking"
    assert reply["reply_preview"]["text"] == "x" * 80  # the quote is shortened
    # the original is not in the history any more: the reply still knows what it answers
    assert unknown["reply_to"] == 1
    assert unknown["reply_preview"] is None


async def test_websocket_send_a_reply(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, chat_setup: ChatSetup
) -> None:
    entry, chat, _ = chat_setup
    ws = await hass_ws_client(hass)
    _fire_text(hass, entry, channel=1, message_id=7001, text="question")
    await hass.async_block_till_done()
    original = chat.history("channel:1")[-1]

    request = {
        "type": "meshtastic/chat/send",
        "entry_id": entry.entry_id,
        "conversation": "channel:1",
        "text": "answer",
    }
    await ws.send_json({"id": 1, **request, "reply_to": original["id"]})
    response = await ws.receive_json()
    assert response["success"]
    assert response["result"]["reply_to"] == 7001
    assert response["result"]["reply_preview"]["text"] == "question"

    await ws.send_json({"id": 2, **request, "reply_to": "nope"})
    response = await ws.receive_json()
    assert not response["success"]
    assert "not available" in response["error"]["message"]


async def test_gateway_position_accuracy_follows_its_primary_channel(chat_setup: ChatSetup) -> None:
    _, chat, client = chat_setup
    # no precision on the channel: nothing to draw (an exact position)
    assert (await chat.async_node_details(GATEWAY))["position"]["accuracy"] is None
    assert (await chat.async_node_details(ANNA))["gateway_position"]["accuracy"] is None

    # what the mesh sees of the gateway is limited by the position precision of its primary channel
    client.channels[0]["settings"]["moduleSettings"] = {"positionPrecision": 13}
    assert (await chat.async_node_details(GATEWAY))["position"]["accuracy"] == 2918
    assert (await chat.async_node_details(ANNA))["gateway_position"]["accuracy"] == 2918
    nodes = {n["num"]: n for n in (await chat.async_map_nodes())["nodes"]}
    assert nodes[GATEWAY]["position"]["accuracy"] == 2918
    assert nodes[ANNA]["position"]["accuracy"] == 2918  # its own precision bits, not the gateway's

    # full precision is exact, and a channel that shares no position leaves nothing to draw either
    client.channels[0]["settings"]["moduleSettings"] = {"positionPrecision": 32}
    assert (await chat.async_node_details(GATEWAY))["position"]["accuracy"] == 0
    client.channels[0]["settings"]["moduleSettings"] = {"positionPrecision": 0}
    assert (await chat.async_node_details(GATEWAY))["position"]["accuracy"] is None


def test_routing_error_names_the_error_and_says_what_it_means() -> None:
    message = str(MeshRoutingError(5))
    assert message.startswith("Routing error: MAX_RETRANSMIT (")
    assert "out of range" in message
    # an error without an explanation (or one this version does not know) still names itself
    assert str(MeshRoutingError(0)) == "Routing error: NONE"
    assert str(MeshRoutingError(99)) == "Routing error: 99"


async def test_api_client_telemetry_failure_names_the_routing_error() -> None:
    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(request_telemetry=AsyncMock(side_effect=MeshRoutingError(5)))
    with pytest.raises(MeshtasticApiClientError) as raised:
        await client.request_telemetry(ANNA, TelemetryType.DEVICE_METRICS)
    assert raised.value.translation_key == "no_telemetry_response"
    assert raised.value.translation_placeholders == {"telemetry_type": str(TelemetryType.DEVICE_METRICS)}
    # the chat shows what went wrong, not the translation key
    assert _error_text(raised.value).startswith("Routing error: MAX_RETRANSMIT")
