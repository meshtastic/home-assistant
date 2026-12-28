# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import pathlib
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import probatio as vol
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_capture_events, async_fire_time_changed

from custom_components.meshtastic.aiomeshtastic.interface import ConnectionState
from custom_components.meshtastic.api import MeshtasticApiClientError
from custom_components.meshtastic.chat import DATA_CHAT, SIGNAL_CHAT_UPDATE
from custom_components.meshtastic.const import CHAT_SENT_BY_MAX_LENGTH, DOMAIN
from custom_components.meshtastic.coordinator import GATEWAY_LINK_GRACE_PERIOD
from custom_components.meshtastic.frontend import CHAT_PANEL_URL_PATH
from custom_components.meshtastic.ha_frontend import locate_dir

from .test_chat import ANNA, BROADCAST, GATEWAY, FakeClient

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.typing import ClientSessionGenerator, WebSocketGenerator


class FakeApiClient(FakeClient):
    def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ARG002
        super().__init__()
        self.metadata = {}
        self.connection_state = ConnectionState.CONNECTED
        self.state_listeners: list[Callable[[ConnectionState], None]] = []
        self.gateway_identity_version = 0
        self.expected_gateway_identity: tuple[int | None, str | None] = (GATEWAY, None)

    identity_refused = False

    def add_connection_state_listener(self, listener: Callable[[ConnectionState], None]) -> Callable[[], None]:
        self.state_listeners.append(listener)
        return lambda: self.state_listeners.remove(listener)

    def confirm_gateway_identity(self, node_num: int, public_key: str | None) -> None:
        self.confirmed_identity = (node_num, public_key)
        if self.expected_gateway_identity != (node_num, public_key):
            self.expected_gateway_identity = (node_num, public_key)
            self.gateway_identity_version += 1

    def set_connection_state(self, state: ConnectionState) -> None:
        self.connection_state = state
        for listener in list(self.state_listeners):
            listener(state)

    async def connect(self) -> None:
        return

    async def disconnect(self) -> None:
        # yield like a real connection does
        await asyncio.sleep(0)

    def get_own_node(self) -> dict[str, Any]:
        return {"num": GATEWAY, "user": {"id": "!00004904", "longName": "Home Gateway", "shortName": "4904"}}

    async def async_get_own_node(self) -> dict[str, Any]:
        return self.get_own_node()

    async def async_get_node_local_config(self) -> dict[str, Any]:
        return {}

    async def async_get_node_module_config(self) -> dict[str, Any]:
        return {}


def _entry(options: dict[str, Any]) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Home Gateway",
        version=1,
        minor_version=2,
        data={"connection_type": "tcp", "tcp_host": "gateway.local", "tcp_port": 4403},
        options={
            "nodes": [],
            "notify_platform": {"channels": False, "nodes": "none"},
            "web_client": {"enable": False},
            "tcp_proxy": {"enable": False},
            **options,
        },
    )


@pytest.fixture
def fake_api() -> Generator[None]:
    with (
        patch("custom_components.meshtastic.MeshtasticApiClient", FakeApiClient),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
        patch("custom_components.meshtastic.frontend._async_register_static_path", AsyncMock()),
    ):
        yield


@pytest.mark.usefixtures("fake_api")
async def test_chat_panel_follows_options(hass: HomeAssistant) -> None:
    entry = _entry({"chat": {"enable": True, "require_admin": False}})
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    assert entry.entry_id in hass.data[DATA_CHAT]
    panel = hass.data["frontend_panels"][CHAT_PANEL_URL_PATH]
    assert panel.require_admin is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.entry_id not in hass.data.get(DATA_CHAT, {})
    assert CHAT_PANEL_URL_PATH not in hass.data.get("frontend_panels", {})


@pytest.mark.usefixtures("fake_api")
async def test_chat_panel_admin_only_while_any_gateway_requires_it(hass: HomeAssistant) -> None:
    open_entry = _entry({"chat": {"enable": True, "require_admin": False}})
    admin_entry = _entry({"chat": {"enable": True, "require_admin": True}})
    open_entry.add_to_hass(hass)
    admin_entry.add_to_hass(hass)

    # setting up the domain sets up both gateways
    assert await hass.config_entries.async_setup(open_entry.entry_id)
    await hass.async_block_till_done()
    assert set(hass.data[DATA_CHAT]) == {open_entry.entry_id, admin_entry.entry_id}
    # the panel is visible to non admins as long as one gateway allows it; the API filters per gateway
    assert hass.data["frontend_panels"][CHAT_PANEL_URL_PATH].require_admin is False

    assert await hass.config_entries.async_unload(open_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.data["frontend_panels"][CHAT_PANEL_URL_PATH].require_admin is True

    assert await hass.config_entries.async_unload(admin_entry.entry_id)
    await hass.async_block_till_done()
    assert CHAT_PANEL_URL_PATH not in hass.data.get("frontend_panels", {})


@pytest.mark.usefixtures("fake_api")
async def test_chat_disabled_by_default(hass: HomeAssistant) -> None:
    entry = _entry({})
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.data.get(DATA_CHAT)
    assert CHAT_PANEL_URL_PATH not in hass.data.get("frontend_panels", {})

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_options_flow_enables_chat(hass: HomeAssistant) -> None:
    entry = _entry({})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    assert "chat" in result["data_schema"].schema

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "nodes": [],
            "notify_platform": {"channels": False, "nodes": "none"},
            "web_client": {"enable": False},
            "tcp_proxy": {"enable": False, "port": 4403},
            "chat": {"enable": True, "require_admin": True, "prefix_sender": True, "history_size": 50},
        },
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    assert entry.options["chat"] == {
        "enable": True,
        "require_admin": True,
        "prefix_sender": True,
        "history_size": 50,
        "channel_management": "off",
    }
    assert entry.entry_id in hass.data[DATA_CHAT]
    assert CHAT_PANEL_URL_PATH in hass.data["frontend_panels"]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_send_text_action_is_kept_in_chat_history(hass: HomeAssistant) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = entry.runtime_data.client
    chat = hass.data[DATA_CHAT][entry.entry_id]

    await hass.services.async_call(
        DOMAIN,
        "send_text",
        {"text": "hello", "channel": "1", "ack": True, "sent_by": "Telegram: Alice", "hop_limit": 5},
        blocking=True,
    )
    await hass.async_block_till_done()
    message = chat.history("channel:1")[-1]
    assert message["direction"] == "out"
    assert message["text"] == "hello"
    assert message["sent_by"] == "Telegram: Alice"
    assert client.sent[-1] == {"text": "hello", "to": BROADCAST, "channel": 1, "timeout": 60, "hop_limit": 5}

    await hass.services.async_call(DOMAIN, "send_text", {"text": "direct", "to": str(ANNA), "ack": True}, blocking=True)
    await hass.async_block_till_done()
    assert chat.history(f"node:{ANNA}")[-1]["sent_by"] is None
    assert client.sent[-1]["to"] == ANNA
    assert client.sent[-1]["channel"] is None

    # a direct message on an explicit channel keeps that channel
    await hass.services.async_call(
        DOMAIN, "send_text", {"text": "direct on 2", "to": str(ANNA), "channel": "2", "ack": True}, blocking=True
    )
    await hass.async_block_till_done()
    assert client.sent[-1] == {"text": "direct on 2", "to": ANNA, "channel": 2, "timeout": 60, "hop_limit": None}
    assert chat.history(f"node:{ANNA}")[-1]["text"] == "direct on 2"

    # without a channel the primary channel is used
    await hass.services.async_call(DOMAIN, "send_text", {"text": "primary", "ack": True}, blocking=True)
    await hass.async_block_till_done()
    assert chat.history("channel:0")[-1]["text"] == "primary"

    # the broadcast address can also be written as a user id
    await hass.services.async_call(
        DOMAIN, "send_text", {"text": "everyone", "to": "!ffffffff", "channel": "1", "ack": True}, blocking=True
    )
    await hass.async_block_till_done()
    assert client.sent[-1] == {"text": "everyone", "to": BROADCAST, "channel": 1, "timeout": 60, "hop_limit": None}
    assert chat.history("channel:1")[-1]["text"] == "everyone"

    # without ack (the default of the action) the message is sent once, without delivery tracking
    await hass.services.async_call(
        DOMAIN, "send_text", {"text": "fire and forget", "to": str(ANNA), "channel": "2", "ack": False}, blocking=True
    )
    await hass.async_block_till_done()
    assert client.sent[-1] == {"text": "fire and forget", "to": ANNA, "channel": 2, "ack": False, "hop_limit": None}
    assert client.sent_ids[-1][0] == chat.history(f"node:{ANNA}")[-1]["packet_id"]
    assert chat.history(f"node:{ANNA}")[-1]["status"] == "sent"
    await hass.services.async_call(DOMAIN, "send_text", {"text": "default"}, blocking=True)
    await hass.async_block_till_done()
    assert client.sent[-1]["ack"] is False
    assert chat.history("channel:0")[-1]["status"] == "sent"

    with pytest.raises(ServiceValidationError, match="longer than"):
        await hass.services.async_call(DOMAIN, "send_text", {"text": "x" * 201}, blocking=True)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
@pytest.mark.parametrize("ack", [True, False])
async def test_send_text_action_raises_when_the_chat_cannot_send(hass: HomeAssistant, *, ack: bool) -> None:
    """Like sending without the chat, a failed send fails the action; the chat keeps the failed message."""
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = entry.runtime_data.client
    chat = hass.data[DATA_CHAT][entry.entry_id]
    client.ack = MeshtasticApiClientError("radio unreachable")
    client.send_error = MeshtasticApiClientError("radio unreachable")

    with pytest.raises(MeshtasticApiClientError, match="radio unreachable"):
        await hass.services.async_call(DOMAIN, "send_text", {"text": "lost", "ack": ack}, blocking=True)
    await hass.async_block_till_done()
    message = chat.history("channel:0")[-1]
    assert message["text"] == "lost"
    assert message["status"] == "failed"
    assert message["error"] == "radio unreachable"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
@pytest.mark.parametrize("ack", [True, False])
async def test_send_text_action_fails_when_the_radio_took_no_chat_message(hass: HomeAssistant, *, ack: bool) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.client.send_text = AsyncMock(return_value=False)
    entry.runtime_data.client.send_text_with_ack = AsyncMock(return_value=(None, None))
    sent_events = async_capture_events(hass, "meshtastic_chat_message_sent")

    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(DOMAIN, "send_text", {"text": "lost", "ack": ack}, blocking=True)
    await hass.async_block_till_done()

    assert error.value.translation_key == "message_not_sent"
    assert hass.data[DATA_CHAT][entry.entry_id].history("channel:0")[-1]["status"] == "failed"
    assert not sent_events

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
@pytest.mark.parametrize("ack", [True, False])
async def test_send_text_action_fails_when_the_chat_stops_before_the_message_is_sent(
    hass: HomeAssistant, *, ack: bool
) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    started = asyncio.Event()

    async def wait_for_the_radio(*_args: Any, **_kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    entry.runtime_data.client.send_text = entry.runtime_data.client.send_text_with_ack = wait_for_the_radio
    call = hass.async_create_task(
        hass.services.async_call(DOMAIN, "send_text", {"text": "lost", "ack": ack}, blocking=True)
    )
    await started.wait()
    assert await hass.config_entries.async_unload(entry.entry_id)

    with pytest.raises(HomeAssistantError) as error:
        await call
    assert error.value.translation_key == "message_not_sent"


@pytest.mark.usefixtures("fake_api")
async def test_send_text_replies_and_reactions_bypass_the_chat_history(hass: HomeAssistant) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = entry.runtime_data.client
    chat = hass.data[DATA_CHAT][entry.entry_id]

    await hass.services.async_call(
        DOMAIN, "send_text", {"text": "👍", "channel": "1", "reply_id": 42, "is_reaction": True}, blocking=True
    )
    await hass.async_block_till_done()
    assert client.sent[-1] == {"text": "👍", "to": "^all", "channel": 1, "ack": False, "hop_limit": None}
    assert chat.history("channel:1") == []

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_send_text_action_without_chat(hass: HomeAssistant) -> None:
    entry = _entry({})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = entry.runtime_data.client

    await hass.services.async_call(DOMAIN, "send_text", {"text": "hello", "channel": "1", "ack": True}, blocking=True)
    assert client.sent[-1] == {"text": "hello", "to": "^all", "channel": 1, "ack": True, "hop_limit": None}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_options_form_renders_through_http_api(hass: HomeAssistant, hass_client: ClientSessionGenerator) -> None:
    """Fetch the options form the way the frontend does: it rejects some selectors that unit tests accept."""
    assert await async_setup_component(hass, "config", {})
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_client()
    response = await client.post("/api/config/config_entries/options/flow", json={"handler": entry.entry_id})
    assert response.status == 200
    form = await response.json()
    assert form["type"] == "form"
    chat_section = next(field for field in form["data_schema"] if field["name"] == "chat")
    management = next(field for field in chat_section["schema"] if field["name"] == "channel_management")
    assert management["selector"]["select"]["options"] == ["off", "admin", "all"]
    assert management["default"] == "off"

    # the chosen level ends up in the options and the chat picks it up
    response = await client.post(
        f"/api/config/config_entries/options/flow/{form['flow_id']}",
        json={
            "nodes": [],
            "notify_platform": {"channels": False, "nodes": "none"},
            "web_client": {"enable": False},
            "tcp_proxy": {"enable": False, "port": 4403},
            "chat": {
                "enable": True,
                "require_admin": True,
                "prefix_sender": False,
                "history_size": 200,
                "channel_management": "admin",
            },
        },
    )
    assert response.status == 200
    assert (await response.json())["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options["chat"]["channel_management"] == "admin"
    assert hass.data[DATA_CHAT][entry.entry_id].channel_management == "admin"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_send_text_action_limits_the_sent_by_label(hass: HomeAssistant) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "send_text", {"text": "hello", "sent_by": "x" * (CHAT_SENT_BY_MAX_LENGTH + 1)}, blocking=True
        )


def test_panel_ships_the_style_sheets_it_loads() -> None:
    frontend = pathlib.Path(locate_dir())
    script = (frontend / "chat-panel.js").read_text(encoding="utf-8")
    style_sheets = re.findall(r'loadStyleSheet\("([^"]+)"\)', script)
    assert style_sheets
    for name in style_sheets:
        assert (frontend / name).is_file(), name
    # styles live in the style sheets: the script only sets the values it computes (textarea height, tooltip place)
    assert "cssText" not in script
    assert "<style" not in script
    assert re.findall(r"\.style\.(\w+)", script) == ["height", "height", "left", "top"]
    # Home Assistant's frontend patches the form collections: iterating form.elements throws there
    assert ".elements" not in script


def _tracker_unique_ids(hass: HomeAssistant) -> set[str]:
    entities = er.async_get(hass).entities.values()
    return {e.unique_id for e in entities if e.platform == DOMAIN and e.domain == "device_tracker"}


@pytest.mark.usefixtures("fake_api")
async def test_selected_node_gets_a_tracker_and_a_device(hass: HomeAssistant) -> None:
    entry = _entry({"chat": {"enable": True}, "nodes": [{"id": ANNA, "name": "Anna Hiking"}]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert f"{entry.entry_id}_device_tracker_{ANNA}_node_position" in _tracker_unique_ids(hass)
    details = await hass.data[DATA_CHAT][entry.entry_id].async_node_details(ANNA)
    assert details["device_id"] is not None


@pytest.mark.usefixtures("fake_api")
async def test_node_added_in_the_options_gets_its_tracker(hass: HomeAssistant) -> None:
    """Selecting a node under Configure creates its device and tracker right away, without a restart."""
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert f"{entry.entry_id}_device_tracker_{ANNA}_node_position" not in _tracker_unique_ids(hass)

    hass.config_entries.async_update_entry(entry, options={**entry.options, "nodes": [{"id": ANNA, "name": "Anna"}]})
    await hass.async_block_till_done()

    assert f"{entry.entry_id}_device_tracker_{ANNA}_node_position" in _tracker_unique_ids(hass)
    details = await hass.data[DATA_CHAT][entry.entry_id].async_node_details(ANNA)
    assert details["device_id"] is not None


@pytest.mark.usefixtures("fake_api")
async def test_chat_gateway_is_unavailable_while_the_radio_is_off(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """The cached node database still answers then, so only the state of the link tells."""
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = entry.runtime_data.client
    ws = await hass_ws_client(hass)

    async def gateway() -> dict[str, Any]:
        await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
        return (await ws.receive_json())["result"][0]

    client.set_connection_state(ConnectionState.RECONNECTING)
    assert (await gateway())["available"] is True  # a drop that recovers right away is not reported

    async_fire_time_changed(hass, dt_util.utcnow() + GATEWAY_LINK_GRACE_PERIOD)
    await hass.async_block_till_done()
    offline = await gateway()
    assert offline["available"] is False
    assert [node["num"] for node in offline["nodes"]] == [ANNA]  # its conversations stay in the list

    client.set_connection_state(ConnectionState.CONNECTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (await gateway())["available"] is True

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_chat_announces_when_the_gateway_goes_and_returns(hass: HomeAssistant) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = entry.runtime_data.client
    updates: list[dict[str, Any]] = []

    @callback
    def record(update: dict[str, Any]) -> None:
        updates.append(update)

    remove = async_dispatcher_connect(hass, SIGNAL_CHAT_UPDATE, record)
    gone = {"entry_id": entry.entry_id, "kind": "gateway", "available": False}
    returned = {"entry_id": entry.entry_id, "kind": "gateway", "available": True}

    client.set_connection_state(ConnectionState.RECONNECTING)
    async_fire_time_changed(hass, dt_util.utcnow() + GATEWAY_LINK_GRACE_PERIOD)
    await hass.async_block_till_done()
    assert updates == [gone]

    client.set_connection_state(ConnectionState.CONNECTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert updates == [gone, returned]

    # node updates reach the same listeners but change nothing here
    entry.runtime_data.coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert updates == [gone, returned]

    remove()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_chat_announces_the_gateway_when_its_entry_is_reloaded(hass: HomeAssistant) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.client.set_connection_state(ConnectionState.RECONNECTING)
    async_fire_time_changed(hass, dt_util.utcnow() + GATEWAY_LINK_GRACE_PERIOD)
    await hass.async_block_till_done()
    updates: list[tuple[dict[str, Any], bool]] = []

    @callback
    def record(update: dict[str, Any]) -> None:
        updates.append((update, entry.entry_id in hass.data[DATA_CHAT]))

    remove = async_dispatcher_connect(hass, SIGNAL_CHAT_UPDATE, record)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert updates == [({"entry_id": entry.entry_id, "kind": "gateway", "available": True}, True)]

    remove()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_chat_gateways_report_the_link_as_it_is_when_they_answer(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """A gateway that is slow to load its targets must not hold back an outdated state of another one."""
    first = _entry({"chat": {"enable": True}})
    slow = _entry({"chat": {"enable": True}})
    first.add_to_hass(hass)
    slow.add_to_hass(hass)
    # setting up the domain sets up both gateways
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    loading = asyncio.Event()
    loaded = asyncio.Event()

    async def get_channels() -> list[dict[str, Any]]:
        loading.set()
        await loaded.wait()
        return []

    ws = await hass_ws_client(hass)
    with patch.object(slow.runtime_data.client, "async_get_channels", get_channels):
        await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
        await asyncio.wait_for(loading.wait(), timeout=5)
        first.runtime_data.client.set_connection_state(ConnectionState.RECONNECTING)
        async_fire_time_changed(hass, dt_util.utcnow() + GATEWAY_LINK_GRACE_PERIOD)
        await asyncio.sleep(0)
        assert first.runtime_data.coordinator.gateway_available is False
        loaded.set()
        result = (await ws.receive_json())["result"]

    assert {g["entry_id"]: g["connected"] for g in result} == {first.entry_id: False, slow.entry_id: True}

    assert await hass.config_entries.async_unload(first.entry_id)
    assert await hass.config_entries.async_unload(slow.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_chat_gateway_with_a_link_is_available_when_its_targets_fail_to_load(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """A load that failed while the radio was starting must not report it as gone once it is back."""
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    ws = await hass_ws_client(hass)

    async def gateway() -> dict[str, Any]:
        await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
        return (await ws.receive_json())["result"][0]

    with patch.object(entry.runtime_data.client, "async_get_channels", side_effect=RuntimeError("not ready")):
        failed = await gateway()
    assert (failed["connected"], failed["targets_loaded"], failed["channels"]) == (True, False, [])
    assert failed["available"] is False

    loaded = await gateway()
    assert (loaded["connected"], loaded["targets_loaded"], loaded["available"]) == (True, True, True)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
@pytest.mark.parametrize("unloaded", [0, 1], ids=["already-listed", "still-loading"])
async def test_chat_gateways_leaves_out_a_gateway_unloaded_meanwhile(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, unloaded: int
) -> None:
    entries = [_entry({"chat": {"enable": True}}), _entry({"chat": {"enable": True}})]
    for entry in entries:
        entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entries[0].entry_id)
    await hass.async_block_till_done()
    order = [hass.data[DATA_CHAT][entry_id].entry for entry_id in hass.data[DATA_CHAT]]
    gone, kept = order[unloaded], order[1 - unloaded]
    loading = asyncio.Event()
    loaded = asyncio.Event()

    async def get_channels() -> list[dict[str, Any]]:
        loading.set()
        await loaded.wait()
        return []

    ws = await hass_ws_client(hass)
    with patch.object(order[1].runtime_data.client, "async_get_channels", get_channels):
        await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
        await asyncio.wait_for(loading.wait(), timeout=5)
        assert await hass.config_entries.async_unload(gone.entry_id)
        loaded.set()
        response = await ws.receive_json()

    assert response["success"], response
    assert [(g["entry_id"], g["available"]) for g in response["result"]] == [(kept.entry_id, True)]

    assert await hass.config_entries.async_unload(kept.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_chat_gateways_do_not_wait_for_one_that_is_restarting(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    for _ in range(2):
        _entry({"chat": {"enable": True}}).add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    restarting, ready = [chat.entry for chat in hass.data[DATA_CHAT].values()]

    async def get_channels() -> list[dict[str, Any]]:
        await asyncio.Event().wait()
        return []

    ws = await hass_ws_client(hass)
    with (
        patch("custom_components.meshtastic.chat.CHAT_TARGETS_TIMEOUT", 0.01),
        patch.object(restarting.runtime_data.client, "async_get_channels", get_channels),
    ):
        await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
        result = (await asyncio.wait_for(ws.receive_json(), timeout=2))["result"]

    assert {gateway["entry_id"]: gateway["targets_loaded"] for gateway in result} == {
        restarting.entry_id: False,
        ready.entry_id: True,
    }

    for entry in (restarting, ready):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_chat_gateways_leaves_out_a_gateway_made_admin_only_meanwhile(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str
) -> None:
    for _ in range(2):
        _entry({"chat": {"enable": True, "require_admin": False}}).add_to_hass(hass)
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    listed, pending = [chat.entry for chat in hass.data[DATA_CHAT].values()]
    loading = asyncio.Event()
    loaded = asyncio.Event()

    async def get_channels() -> list[dict[str, Any]]:
        loading.set()
        await loaded.wait()
        return []

    ws = await hass_ws_client(hass, hass_read_only_access_token)
    with patch.object(pending.runtime_data.client, "async_get_channels", get_channels):
        await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
        await asyncio.wait_for(loading.wait(), timeout=5)
        hass.config_entries.async_update_entry(
            listed, options={**listed.options, "chat": {"enable": True, "require_admin": True}}
        )
        await hass.config_entries.async_reload(listed.entry_id)
        assert hass.data[DATA_CHAT][listed.entry_id].requires_admin
        loaded.set()
        result = (await ws.receive_json())["result"]

    assert [gateway["entry_id"] for gateway in result] == [pending.entry_id]

    for entry in (listed, pending):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.usefixtures("fake_api")
async def test_chat_gateway_is_available_after_a_reconnect_whose_node_refresh_failed(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = _entry({"chat": {"enable": True}})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = entry.runtime_data.client
    client.set_connection_state(ConnectionState.RECONNECTING)
    async_fire_time_changed(hass, dt_util.utcnow() + GATEWAY_LINK_GRACE_PERIOD)
    await hass.async_block_till_done()
    updates: list[dict[str, Any]] = []

    @callback
    def record(update: dict[str, Any]) -> None:
        updates.append(update)

    remove = async_dispatcher_connect(hass, SIGNAL_CHAT_UPDATE, record)
    with patch.object(client, "async_get_all_nodes", side_effect=MeshtasticApiClientError("not ready")):
        client.set_connection_state(ConnectionState.CONNECTED)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert not entry.runtime_data.coordinator.last_update_success
    assert updates == [{"entry_id": entry.entry_id, "kind": "gateway", "available": True}]
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "meshtastic/chat/gateways"})
    gateway = (await ws.receive_json())["result"][0]
    assert (gateway["available"], gateway["targets_loaded"]) == (True, True)

    remove()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
