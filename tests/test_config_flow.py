# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Config flow: manual TCP setup, duplicate gateway, connection errors and reconfigure."""

from __future__ import annotations

import asyncio
import sys
from ipaddress import ip_address
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.helpers.service_info.usb import UsbServiceInfo
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
from pytest_homeassistant.common import MockConfigEntry

from custom_components import meshtastic as meshtastic_module
from custom_components.meshtastic.aiomeshtastic.connection import errors
from custom_components.meshtastic.aiomeshtastic.connection.errors import ClientApiPairingError
from custom_components.meshtastic.api import MeshtasticApiClientCommunicationError
from custom_components.meshtastic.config_flow import (
    CannotConnectError,
    PairingFailedError,
    validate_input_for_connection,
)
from custom_components.meshtastic.const import (
    CONF_CONNECTION_BLUETOOTH_ADDRESS,
    CONF_CONNECTION_BLUETOOTH_PIN,
    CONF_CONNECTION_SERIAL_PORT,
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    CONF_GATEWAY_NODE_NUM,
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NODE,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_TCP_PROXY,
    CONF_OPTION_WEB_CLIENT,
    DOMAIN,
    ConnectionType,
)

from .conftest import GATEWAY_KEY, GATEWAY_NUM, HOST, PEER_KEY, PEER_NUM, canonical, make_entry, make_node

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

BLUETOOTH_ADDRESS = "AA:BB:CC:DD:EE:FF"
NEW_HOST = "192.0.2.99"
OTHER_NUM = 0x33333333


def _setup_entry_patch() -> Any:
    return patch("custom_components.meshtastic.async_setup_entry", return_value=True)


async def _start_manual_tcp(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "manual_tcp"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual_tcp"
    return result["flow_id"]


async def _discover_app(hass: HomeAssistant, **config: Any) -> config_entries.ConfigFlowResult:
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_HASSIO},
        data=HassioServiceInfo(
            name="Mesh gateway",
            slug="local_mesh_gateway",
            uuid="a" * 32,
            config=config,
        ),
    )


@pytest.mark.parametrize(("config", "port"), [({}, 4403), ({"port": 4404, "host": NEW_HOST}, 4404)])
async def test_hassio_discovery_waits_for_confirmation(
    hass: HomeAssistant, validate_input: AsyncMock, config: dict, port: int
) -> None:
    result = await _discover_app(hass, **config)
    assert result["step_id"] == "hassio_confirm"
    assert result["description_placeholders"] == {
        "name": "Mesh gateway",
        "host": "local-mesh-gateway",
        "port": str(port),
    }
    validate_input.assert_not_awaited()

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "node"
    assert hass.config_entries.flow.async_get(result["flow_id"])["context"]["unique_id"] == str(GATEWAY_NUM)
    validate_input.assert_awaited_once()
    assert validate_input.await_args.args[1] == {
        CONF_CONNECTION_TYPE: "tcp",
        CONF_CONNECTION_TCP_HOST: "local-mesh-gateway",
        CONF_CONNECTION_TCP_PORT: port,
    }


async def test_hassio_retry(hass: HomeAssistant, validate_input: AsyncMock) -> None:
    result = await _discover_app(hass)
    validate_input.side_effect = CannotConnectError
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "hassio_confirm"
    assert result["errors"] == {"base": "cannot_connect"}

    validate_input.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "node"


async def test_hassio_updates_existing_tcp_gateway_after_confirmation(
    hass: HomeAssistant, entry: MockConfigEntry, validate_input: AsyncMock
) -> None:
    result = await _discover_app(hass, port=4404)
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST
    validate_input.assert_not_awaited()

    with _setup_entry_patch():
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()

    assert result["reason"] == "already_configured"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == "local-mesh-gateway"
    assert entry.data[CONF_CONNECTION_TCP_PORT] == 4404
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert (await _discover_app(hass, port=4404))["reason"] == "already_configured"
    validate_input.assert_awaited_once()


@pytest.mark.parametrize("key", [None, "b3RoZXI="])
async def test_hassio_requires_known_key(hass: HomeAssistant, validate_input: AsyncMock, key: str | None) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway", "public_key": GATEWAY_KEY}]})
    entry.add_to_hass(hass)
    other = make_node(GATEWAY_NUM, "Other", key)
    validate_input.return_value = (other, {GATEWAY_NUM: other})

    result = await _discover_app(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["reason"] == "different_device"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST


@pytest.mark.usefixtures("validate_input")
@pytest.mark.parametrize(
    "connection",
    [
        {CONF_CONNECTION_TYPE: "serial", CONF_CONNECTION_SERIAL_PORT: "/dev/ttyACM0"},
        {CONF_CONNECTION_TYPE: "bluetooth", CONF_CONNECTION_BLUETOOTH_ADDRESS: "AA:BB:CC:DD:EE:FF"},
    ],
)
async def test_hassio_preserves_non_tcp_connection(
    hass: HomeAssistant, entry: MockConfigEntry, connection: dict[str, str]
) -> None:
    hass.config_entries.async_update_entry(entry, data=connection)
    result = await _discover_app(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["reason"] == "already_configured"
    assert entry.data == connection


@pytest.mark.usefixtures("fake_client")
async def test_hassio_moved_and_renumbered_unselected_gateway(hass: HomeAssistant, validate_input: AsyncMock) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    renumbered = make_node(canonical(GATEWAY_KEY), "Gateway", GATEWAY_KEY)
    validate_input.return_value = (renumbered, {renumbered["num"]: renumbered})
    result = await _discover_app(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "gateway_renumbered"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_hassio_duplicate_during_node_selection(hass: HomeAssistant, validate_input: AsyncMock) -> None:
    result = await _discover_app(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "node"
    assert (await _discover_app(hass))["reason"] == "already_in_progress"
    assert (await _discover_app(hass, port=4404))["step_id"] == "hassio_confirm"
    validate_input.assert_awaited_once()


async def test_hassio_duplicate_discovery(hass: HomeAssistant, validate_input: AsyncMock) -> None:
    result = await _discover_app(hass)
    duplicate = await _discover_app(hass)
    assert duplicate["reason"] == "already_in_progress"
    hass.config_entries.flow.async_abort(result["flow_id"])

    entry = make_entry()
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_CONNECTION_TCP_HOST: "local-mesh-gateway"})
    assert (await _discover_app(hass))["reason"] == "already_configured"
    assert (await _discover_app(hass, port=4404))["step_id"] == "hassio_confirm"
    validate_input.assert_not_awaited()


@pytest.mark.parametrize("port", [0, 65536, "invalid"])
async def test_hassio_invalid_port(hass: HomeAssistant, validate_input: AsyncMock, port: int | str) -> None:
    result = await _discover_app(hass, port=port)
    assert result["reason"] == "invalid_discovery_port"
    validate_input.assert_not_awaited()


async def test_manual_tcp_flow_creates_entry_with_nodes_and_options(
    hass: HomeAssistant, validate_input: AsyncMock
) -> None:
    flow_id = await _start_manual_tcp(hass)
    connection = {CONF_CONNECTION_TCP_HOST: HOST, CONF_CONNECTION_TCP_PORT: 4403}

    result = await hass.config_entries.flow.async_configure(flow_id, connection)
    assert result["step_id"] == "node"
    validate_input.assert_awaited_once()
    assert validate_input.await_args.args[1] == {CONF_CONNECTION_TYPE: "tcp", **connection}

    # the first pick asks for another, so the node step comes back without the picked node on offer
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_OPTION_NODE: str(PEER_NUM), "add_another_node": True}
    )
    assert result["step_id"] == "node"
    assert str(PEER_NUM) not in str(result["data_schema"].schema[CONF_OPTION_NODE].config["options"])

    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_OPTION_NODE: str(GATEWAY_NUM)})
    assert result["step_id"] == "notify_platform"
    result = await hass.config_entries.flow.async_configure(flow_id, {"channels": False, "nodes": "selected"})
    assert result["step_id"] == "web_client"
    result = await hass.config_entries.flow.async_configure(flow_id, {"enable": False})
    assert result["step_id"] == "tcp_proxy"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"enable": False, "advertise_zeroconf": False, "port": 4403}
    )
    assert result["step_id"] == "chat"

    with _setup_entry_patch() as setup_entry:
        result = await hass.config_entries.flow.async_configure(flow_id, {"enable": False})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Gateway"
    # the confirmed gateway's key and number are carried into the entry,
    # so a renumber before the first setup is proven by the key instead
    # of going stale
    assert result["data"] == {
        CONF_CONNECTION_TYPE: "tcp",
        **connection,
        CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY,
        CONF_GATEWAY_NODE_NUM: GATEWAY_NUM,
    }
    # chat is off unless asked for; the other chat options keep their defaults
    assert result["options"].pop("chat")["enable"] is False
    assert result["options"] == {
        CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}, {"id": GATEWAY_NUM, "name": "Gateway"}],
        CONF_OPTION_NOTIFY_PLATFORM: {"channels": False, "nodes": "selected"},
        CONF_OPTION_WEB_CLIENT: {"enable": False},
        CONF_OPTION_TCP_PROXY: {"enable": False, "advertise_zeroconf": False, "port": 4403},
    }
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.unique_id == str(GATEWAY_NUM)
    setup_entry.assert_awaited_once()


@pytest.mark.usefixtures("validate_input")
async def test_duplicate_gateway_aborts_and_updates_the_connection(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    flow_id = await _start_manual_tcp(hass)

    with _setup_entry_patch():
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_CONNECTION_TCP_HOST: NEW_HOST, CONF_CONNECTION_TCP_PORT: 4403}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == NEW_HOST
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_cannot_connect_shows_the_form_again(hass: HomeAssistant, validate_input: AsyncMock) -> None:
    validate_input.side_effect = CannotConnectError
    flow_id = await _start_manual_tcp(hass)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_TCP_HOST: HOST, CONF_CONNECTION_TCP_PORT: 4403}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "manual_tcp"
    assert result["errors"] == {"base": "cannot_connect"}

    validate_input.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_TCP_HOST: HOST, CONF_CONNECTION_TCP_PORT: 4403}
    )
    assert result["step_id"] == "node"


def _suggested_input(result: config_entries.ConfigFlowResult) -> dict[str, Any]:
    return {str(key): key.default() for key in result["data_schema"].schema if key.default is not vol.UNDEFINED}


@pytest.mark.parametrize(
    ("step_id", "user_input"),
    [
        ("manual_tcp", {CONF_CONNECTION_TCP_HOST: NEW_HOST, CONF_CONNECTION_TCP_PORT: 4404}),
        ("manual_bluetooth", {CONF_CONNECTION_BLUETOOTH_ADDRESS: "00:11:22:33:FF:EE"}),
        ("manual_serial", {CONF_CONNECTION_SERIAL_PORT: "socket://192.0.2.99:18888"}),
    ],
)
async def test_failed_connection_keeps_the_input(
    hass: HomeAssistant, validate_input: AsyncMock, step_id: str, user_input: dict[str, Any]
) -> None:
    validate_input.side_effect = CannotConnectError
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": step_id})

    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)

    assert (result["step_id"], result["errors"]) == (step_id, {"base": "cannot_connect"})
    assert _suggested_input(result) == user_input


@pytest.mark.parametrize(
    ("source", "discovery", "user_input"),
    [
        (
            config_entries.SOURCE_USB,
            UsbServiceInfo(
                device="/dev/ttyACM0",
                vid="239A",
                pid="8029",
                serial_number="1",
                manufacturer="RAK",
                description="RAK4631",
            ),
            {CONF_CONNECTION_SERIAL_PORT: "/dev/ttyACM1"},
        ),
        (
            config_entries.SOURCE_ZEROCONF,
            ZeroconfServiceInfo(
                ip_address=ip_address(HOST),
                ip_addresses=[ip_address(HOST)],
                port=4403,
                hostname="meshtastic.local.",
                type="_meshtastic._tcp.local.",
                name="Meshtastic._meshtastic._tcp.local.",
                properties={},
            ),
            {CONF_CONNECTION_TCP_HOST: NEW_HOST, CONF_CONNECTION_TCP_PORT: 4404},
        ),
    ],
)
async def test_failed_connection_to_a_discovered_radio_shows_the_error(
    hass: HomeAssistant, validate_input: AsyncMock, source: str, discovery: Any, user_input: dict[str, Any]
) -> None:
    validate_input.side_effect = CannotConnectError
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": source}, data=discovery)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input)

    assert result["errors"] == {"base": "cannot_connect"}
    assert _suggested_input(result) == user_input


async def _bluetooth_form(hass: HomeAssistant, step_id: str, entry: MockConfigEntry) -> str:
    """Open a form that asks for a Bluetooth address and return its flow."""
    if step_id == "reconfigure_bluetooth":
        result = await entry.start_reconfigure_flow(hass)
    elif step_id == "discovery_bluetooth_confirm":
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_BLUETOOTH},
            data=SimpleNamespace(name="Radio_1111", address=BLUETOOTH_ADDRESS),
        )
    else:
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    if result["type"] is FlowResultType.MENU:
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": step_id})
    assert result["step_id"] == step_id
    return result["flow_id"]


BLUETOOTH_FORMS = pytest.mark.parametrize(
    "step_id", ["manual_bluetooth", "discovery_bluetooth_confirm", "reconfigure_bluetooth"]
)


@BLUETOOTH_FORMS
@pytest.mark.parametrize("pin", ["12345", "1234567", "12345a", "\uff11\uff12\uff13\uff14\uff15\uff16"])
async def test_a_malformed_pin_is_refused_before_connecting(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry, step_id: str, pin: str
) -> None:
    flow_id = await _bluetooth_form(hass, step_id, entry)
    address = "00:11:22:33:FF:EE"

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_BLUETOOTH_ADDRESS: address, CONF_CONNECTION_BLUETOOTH_PIN: pin}
    )

    assert (result["step_id"], result["errors"]) == (step_id, {CONF_CONNECTION_BLUETOOTH_PIN: "invalid_pin"})
    assert _suggested_input(result) == {CONF_CONNECTION_BLUETOOTH_ADDRESS: address}
    validate_input.assert_not_awaited()


@BLUETOOTH_FORMS
@pytest.mark.parametrize(
    ("typed", "stored"),
    [({CONF_CONNECTION_BLUETOOTH_PIN: " 012345 "}, "012345"), ({CONF_CONNECTION_BLUETOOTH_PIN: " "}, None), ({}, None)],
    ids=["pin", "blank", "none"],
)
async def test_an_entered_pin_is_used_to_pair_again(  # noqa: PLR0913
    hass: HomeAssistant,
    validate_input: AsyncMock,
    entry: MockConfigEntry,
    step_id: str,
    typed: dict[str, str],
    stored: str | None,
) -> None:
    flow_id = await _bluetooth_form(hass, step_id, entry)

    with _setup_entry_patch():
        await hass.config_entries.flow.async_configure(
            flow_id, {CONF_CONNECTION_BLUETOOTH_ADDRESS: BLUETOOTH_ADDRESS, **typed}
        )
        await hass.async_block_till_done()

    data = validate_input.await_args.args[1]
    assert (data[CONF_CONNECTION_BLUETOOTH_ADDRESS], data.get(CONF_CONNECTION_BLUETOOTH_PIN)) == (
        BLUETOOTH_ADDRESS,
        stored,
    )
    assert validate_input.await_args.kwargs["replace_bluetooth_bond"] is (stored is not None)


@BLUETOOTH_FORMS
async def test_a_refused_pin_shows_the_form_again_without_it(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry, step_id: str
) -> None:
    validate_input.side_effect = PairingFailedError
    flow_id = await _bluetooth_form(hass, step_id, entry)
    address = {CONF_CONNECTION_BLUETOOTH_ADDRESS: BLUETOOTH_ADDRESS}

    with _setup_entry_patch():
        result = await hass.config_entries.flow.async_configure(
            flow_id, {**address, CONF_CONNECTION_BLUETOOTH_PIN: "654321"}
        )

        assert (result["step_id"], result["errors"]) == (step_id, {"base": "pairing_failed"})
        assert _suggested_input(result) == address
        assert "654321" not in str(result["data_schema"].schema)

        # a field left empty the second time means no PIN, not the one refused before
        await hass.config_entries.flow.async_configure(flow_id, address)
        await hass.async_block_till_done()

    assert CONF_CONNECTION_BLUETOOTH_PIN not in validate_input.await_args.args[1]


@pytest.mark.usefixtures("validate_input")
async def test_reconfigure_replaces_or_removes_the_stored_pin(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    address = {CONF_CONNECTION_BLUETOOTH_ADDRESS: BLUETOOTH_ADDRESS}
    for typed in ({CONF_CONNECTION_BLUETOOTH_PIN: "123456"}, {CONF_CONNECTION_BLUETOOTH_PIN: "654321"}, {}):
        result = await entry.start_reconfigure_flow(hass)
        flow_id = result["flow_id"]
        await hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "reconfigure_bluetooth"})
        with _setup_entry_patch():
            result = await hass.config_entries.flow.async_configure(flow_id, {**address, **typed})
            await hass.async_block_till_done()

        assert result["reason"] == "reconfigure_successful"
        assert entry.data.get(CONF_CONNECTION_BLUETOOTH_PIN) == typed.get(CONF_CONNECTION_BLUETOOTH_PIN)


async def _submit_bluetooth_reconfigure(hass: HomeAssistant, entry: MockConfigEntry, **pin: str) -> Any:
    flow_id = await _bluetooth_form(hass, "reconfigure_bluetooth", entry)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_BLUETOOTH_ADDRESS: BLUETOOTH_ADDRESS, **pin}
    )
    await hass.async_block_till_done()
    return result


@pytest.mark.usefixtures("fake_client")
@pytest.mark.parametrize(
    ("pin", "outcome", "state_while_validating"),
    [
        ({CONF_CONNECTION_BLUETOOTH_PIN: "123456"}, None, ConfigEntryState.NOT_LOADED),
        ({CONF_CONNECTION_BLUETOOTH_PIN: "123456"}, PairingFailedError, ConfigEntryState.NOT_LOADED),
        ({CONF_CONNECTION_BLUETOOTH_PIN: "123456"}, "other-radio", ConfigEntryState.NOT_LOADED),
        ({}, None, ConfigEntryState.LOADED),
    ],
    ids=["paired", "refused", "other-radio", "no-pin"],
)
async def test_the_entry_leaves_the_radio_alone_while_the_form_pairs(  # noqa: PLR0913
    hass: HomeAssistant,
    validate_input: AsyncMock,
    entry: MockConfigEntry,
    pin: dict[str, str],
    outcome: Any,
    state_while_validating: ConfigEntryState,
) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    states = []

    async def validate(*_: Any, **__: Any) -> Any:
        states.append(entry.state)
        if outcome is PairingFailedError:
            raise outcome
        return (make_node(OTHER_NUM, "Other"), {}) if outcome else validate_input.return_value

    validate_input.side_effect = validate
    await _submit_bluetooth_reconfigure(hass, entry, **pin)

    assert states == [state_while_validating]
    # however it ended, the entry is running again
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.usefixtures("fake_client")
async def test_a_pin_entered_while_the_entry_is_starting_waits_for_it(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    flow_id = await _bluetooth_form(hass, "reconfigure_bluetooth", entry)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    async with entry.setup_lock:
        submit = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                flow_id,
                {CONF_CONNECTION_BLUETOOTH_ADDRESS: BLUETOOTH_ADDRESS, CONF_CONNECTION_BLUETOOTH_PIN: "123456"},
            )
        )
        for _ in range(5):
            await asyncio.sleep(0)
        validate_input.assert_not_awaited()
        entry.mock_state(hass, ConfigEntryState.SETUP_RETRY)

    result = await submit
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert entry.state is ConfigEntryState.LOADED


async def test_an_entry_that_cannot_be_unloaded_refuses_the_pin(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    entry.mock_state(hass, ConfigEntryState.FAILED_UNLOAD)

    result = await _submit_bluetooth_reconfigure(hass, entry, **{CONF_CONNECTION_BLUETOOTH_PIN: "123456"})

    assert result["errors"] == {"base": "reconfigure_not_possible"}
    validate_input.assert_not_awaited()


async def test_a_failed_unload_refuses_the_pin(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    with patch.object(hass.config_entries, "async_unload", return_value=False):
        result = await _submit_bluetooth_reconfigure(hass, entry, **{CONF_CONNECTION_BLUETOOTH_PIN: "123456"})

    assert result["errors"] == {"base": "reconfigure_not_possible"}
    validate_input.assert_not_awaited()


async def test_unexpected_error_is_reported_as_unknown(hass: HomeAssistant, validate_input: AsyncMock) -> None:
    validate_input.side_effect = RuntimeError
    flow_id = await _start_manual_tcp(hass)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_TCP_HOST: HOST, CONF_CONNECTION_TCP_PORT: 4403}
    )

    assert result["errors"] == {"base": "unknown"}


async def test_validate_input_maps_client_errors_to_cannot_connect(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.__aenter__.side_effect = MeshtasticApiClientCommunicationError
    with (
        patch("custom_components.meshtastic.config_flow.MeshtasticApiClient", return_value=client),
        pytest.raises(CannotConnectError),
    ):
        await validate_input_for_connection(
            hass, {CONF_CONNECTION_TYPE: "tcp", CONF_CONNECTION_TCP_HOST: HOST, CONF_CONNECTION_TCP_PORT: 4403}
        )


async def test_validate_input_pairs_with_the_pin_and_reports_a_refused_one(hass: HomeAssistant) -> None:
    device = SimpleNamespace(details={"path": "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"})
    pair_with_pin = AsyncMock(side_effect=ClientApiPairingError("refused"))
    # neither module can be imported everywhere: they need packages that are installed on Linux or with Bluetooth
    modules = {
        "homeassistant.components.bluetooth": SimpleNamespace(async_ble_device_from_address=lambda *_, **__: device),
        f"{errors.__package__}.bluez_pairing": SimpleNamespace(pair_with_pin=pair_with_pin),
    }
    data = {
        CONF_CONNECTION_TYPE: "bluetooth",
        CONF_CONNECTION_BLUETOOTH_ADDRESS: BLUETOOTH_ADDRESS,
        CONF_CONNECTION_BLUETOOTH_PIN: "123456",
    }

    with patch.dict(sys.modules, modules), pytest.raises(PairingFailedError):  # type: ignore[dict-item]
        await validate_input_for_connection(hass, data, replace_bluetooth_bond=True)

    pair_with_pin.assert_awaited_once_with(device.details["path"], "123456", replace_bond=True)


async def _reconfigure(hass: HomeAssistant, entry: MockConfigEntry, host: str) -> Any:
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "reconfigure_tcp"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure_tcp"
    with _setup_entry_patch():
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CONNECTION_TCP_HOST: host, CONF_CONNECTION_TCP_PORT: 4403}
        )
        await hass.async_block_till_done()
    return result


async def test_reconfigure_updates_the_connection_of_the_same_gateway(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == NEW_HOST
    assert validate_input.await_args.kwargs["no_nodes"] is True


async def test_reconfigure_keeps_a_gateway_that_was_renumbered_with_the_same_key(
    hass: HomeAssistant, validate_input: AsyncMock
) -> None:
    entry = make_entry({CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway", "public_key": GATEWAY_KEY}]})
    entry.add_to_hass(hass)
    renumbered = make_node(canonical(GATEWAY_KEY), "Gateway", GATEWAY_KEY)
    validate_input.return_value = (renumbered, {renumbered["num"]: renumbered})

    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == NEW_HOST
    # the confirmed renumber is persisted at once, not left for setup to
    # rediscover: a keyless gateway at the new number is judged against it
    assert entry.unique_id == str(canonical(GATEWAY_KEY))
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.data[CONF_GATEWAY_NODE_NUM] == canonical(GATEWAY_KEY)


async def test_reconfigure_to_another_device_aborts_without_changes(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    other = make_node(0x33333333, "Other", "b3RoZXI=")
    validate_input.return_value = (other, {other["num"]: other})

    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_device"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST


async def test_reconfigure_to_a_keyless_different_device_aborts_without_changes(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    other = make_node(0x33333333, "Other")
    validate_input.return_value = (other, {other["num"]: other})

    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_device"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_reconfigure_keeps_a_keyless_gateway_at_the_known_number(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    keyless = make_node(GATEWAY_NUM, "Gateway")
    validate_input.return_value = (keyless, {GATEWAY_NUM: keyless})

    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == NEW_HOST
    # the saved key survives a keyless confirmation, so setup still enforces it
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_reconfigure_cannot_connect_shows_the_form_again(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    validate_input.side_effect = CannotConnectError

    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST


@pytest.mark.parametrize(
    "user",
    [
        None,
        {},
        {"longName": "Known name"},
        {"id": "!12345678"},
        {"shortName": "Name"},
        {"longName": "Known name", "id": "!12345678", "shortName": "Name"},
    ],
)
async def test_partial_metadata_survives_setup_and_options_reload(
    hass: HomeAssistant, validate_input: AsyncMock, fake_client: Any, user: dict[str, str] | None
) -> None:
    """Create and load a gateway, then add a peer through options with partial metadata."""
    for node in fake_client.nodes.values():
        if user is None:
            node.pop("user")
        else:
            node["user"] = dict(user)
    validate_input.return_value = (fake_client.nodes[GATEWAY_NUM], fake_client.nodes)
    flow_id = await _start_manual_tcp(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_TCP_HOST: HOST, CONF_CONNECTION_TCP_PORT: 4403}
    )
    assert result["step_id"] == "node"
    selector_options = result["data_schema"].schema[CONF_OPTION_NODE].config["options"]
    name = (user or {}).get("longName") or "Unknown"
    user_id = (user or {}).get("id") or GATEWAY_NUM
    assert {"value": str(GATEWAY_NUM), "label": f"{name} ({user_id})"} in selector_options
    result = await hass.config_entries.flow.async_configure(flow_id, {CONF_OPTION_NODE: str(GATEWAY_NUM)})
    assert result["step_id"] == "notify_platform"
    await hass.config_entries.flow.async_configure(flow_id, {"channels": False, "nodes": "selected"})
    await hass.config_entries.flow.async_configure(flow_id, {"enable": False})
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"enable": False, "advertise_zeroconf": False, "port": 4403}
    )
    assert result["step_id"] == "chat"
    result = await hass.config_entries.flow.async_configure(flow_id, {"enable": False})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    expected_name = (user or {}).get("longName") or str(GATEWAY_NUM)
    assert result["title"] == expected_name
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.options[CONF_OPTION_FILTER_NODES] == [{"id": GATEWAY_NUM, "name": expected_name}]
    gateway = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(GATEWAY_NUM)), entry.entry_id)
    registry = er.async_get(hass)
    gateway_entity_id = registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}")
    assert gateway_entity_id is not None
    assert hass.states.get(gateway_entity_id) is not None
    assert registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{GATEWAY_NUM}") is not None
    assert gateway.name == expected_name
    assert gateway.serial_number == ((user or {}).get("id") or f"!{GATEWAY_NUM:08x}")

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_OPTION_FILTER_NODES: [str(GATEWAY_NUM)],
            CONF_OPTION_NODE: str(PEER_NUM),
            CONF_OPTION_NOTIFY_PLATFORM: dict(entry.options[CONF_OPTION_NOTIFY_PLATFORM]),
            CONF_OPTION_WEB_CLIENT: dict(entry.options[CONF_OPTION_WEB_CLIENT]),
            CONF_OPTION_TCP_PROXY: dict(entry.options[CONF_OPTION_TCP_PROXY]),
            "chat": dict(entry.options["chat"]),
        },
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.state is ConfigEntryState.LOADED
    peer_name = (user or {}).get("longName") or str(PEER_NUM)
    assert entry.options[CONF_OPTION_FILTER_NODES] == [
        {"id": GATEWAY_NUM, "name": expected_name},
        {"id": PEER_NUM, "name": peer_name},
    ]
    peer = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    assert peer.name == peer_name
    assert peer.serial_number == ((user or {}).get("id") or f"!{PEER_NUM:08x}")
    assert peer.via_device_id == gateway.id
    assert registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{PEER_NUM}") is not None


async def test_reconfigure_repairs_a_legacy_unique_id_from_the_gateway_entity_evidence(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    # a legacy entry with no numeric unique id is matched against the number
    # its gateway entity carries, and the confirmed number is persisted so
    # the reload setup judges a keyless gateway against it
    hass.config_entries.async_update_entry(
        entry, unique_id=None, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY}
    )
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}", config_entry=entry
    )
    keyless = make_node(GATEWAY_NUM, "Gateway")
    validate_input.return_value = (keyless, {GATEWAY_NUM: keyless})

    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == NEW_HOST
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_reconfigure_after_an_unproven_keyed_load_while_conflicted_does_not_persist_it(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry, fake_client: Any
) -> None:
    # a keyed gateway loads while gateway entities conflict and no key is
    # saved, but that load proves nothing: reconfigure must not take the
    # live gateway as the known identity, match it against itself, and
    # persist its number and key, locking the other conflicted number out
    other_num = 0x33333333
    hass.config_entries.async_update_entry(entry, unique_id=None)
    for num in (GATEWAY_NUM, other_num):
        er.async_get(hass).async_get_or_create(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{num}", config_entry=entry)
    fake_client.nodes[other_num] = make_node(other_num, "Gateway", PEER_KEY)
    fake_client.gateway_num = other_num
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data

    validate_input.return_value = (fake_client.nodes[other_num], fake_client.nodes)
    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_device"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data


async def test_reconfigure_after_an_unproven_keyed_load_at_a_different_number_does_not_persist_it(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry, fake_client: Any
) -> None:
    # a numeric unique id, no saved key and no gateway entities yet: a keyed
    # gateway at a different number loads unproven, and the gateway entities
    # platform setup would create at its number must not become the sole
    # entity evidence overriding the unique id, or reconfigure would take
    # the live gateway as proven, match it against itself, and persist its
    # number and key, locking the gateway at the known number out
    other_num = 0x33333333
    fake_client.nodes[other_num] = make_node(other_num, "Gateway", PEER_KEY)
    fake_client.gateway_num = other_num
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert er.async_get(hass).async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{other_num}") is None

    validate_input.return_value = (fake_client.nodes[other_num], fake_client.nodes)
    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_device"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST
    assert entry.unique_id == str(GATEWAY_NUM)
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data


async def test_reconfigure_after_a_saved_key_match_while_conflicted_still_succeeds(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry, fake_client: Any
) -> None:
    # the saved key is the recovery from conflicted evidence: a gateway
    # matching it loads, heals the entry, and reconfigures as itself
    other_num = 0x33333333
    hass.config_entries.async_update_entry(
        entry, unique_id=None, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY}
    )
    for num in (GATEWAY_NUM, other_num):
        er.async_get(hass).async_get_or_create(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{num}", config_entry=entry)
    fake_client.nodes[other_num] = make_node(other_num, "Gateway", GATEWAY_KEY)
    fake_client.gateway_num = other_num
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(other_num)

    validate_input.return_value = (fake_client.nodes[other_num], fake_client.nodes)
    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == NEW_HOST
    assert entry.unique_id == str(other_num)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


@pytest.mark.usefixtures("fake_client")
@pytest.mark.parametrize(
    ("gateway_num", "reason"),
    [(OTHER_NUM, "reconfigure_successful"), (GATEWAY_NUM, "different_device")],
)
async def test_reconfigure_after_a_loaded_same_key_renumber_judges_the_confirmed_number(
    hass: HomeAssistant,
    validate_input: AsyncMock,
    entry: MockConfigEntry,
    gateway_num: int,
    reason: str,
) -> None:
    # a same-key reconnect renumbers the loaded gateway and the pin
    # confirms the new number in entry data; the gateway snapshot setup
    # captured still names the retired number with the saved key.
    # Reconfigure must judge a keyless gateway against the confirmed
    # number: the original radio there is accepted, and a keyless radio
    # at the retired number is refused instead of overwriting the
    # confirmed number and unique id with the stale snapshot's
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
    pinned(OTHER_NUM, GATEWAY_KEY)
    await hass.async_block_till_done()
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_NODE_NUM] == OTHER_NUM
    # the pin moves the runtime snapshot with it...
    assert entry.runtime_data.gateway_node["num"] == OTHER_NUM
    # ...and even a snapshot left stale at the retired number must not
    # prove identity from its key alone
    entry.runtime_data.gateway_node = make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY)

    keyless = make_node(gateway_num, "Gateway")
    validate_input.return_value = (keyless, {gateway_num: keyless})
    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == reason
    assert entry.data[CONF_CONNECTION_TCP_HOST] == (NEW_HOST if reason == "reconfigure_successful" else HOST)
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_NODE_NUM] == OTHER_NUM
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_reconfigure_keeps_a_key_learned_while_validation_waits(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    # the running client learns the gateway's key while reconfigure is
    # awaiting validation, and the validation response is keyless at the
    # accepted number: the final write is built from the entry data as
    # it stands at the decision, so the learned key survives instead of
    # being dropped by a copy taken before the wait
    keyless = make_node(GATEWAY_NUM, "Gateway")

    async def learn_key_during_validation(*_args: object, **_kwargs: object) -> tuple[dict, dict]:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY, CONF_GATEWAY_NODE_NUM: GATEWAY_NUM},
        )
        return keyless, {GATEWAY_NUM: keyless}

    validate_input.side_effect = learn_key_during_validation
    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == NEW_HOST
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM


async def test_reconfigure_refuses_a_stale_result_after_a_renumber_during_validation(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry
) -> None:
    # validation read the gateway keyed at its old number, then the
    # running client proved a same-key renumber before the decision:
    # the stale result carries the saved key, but writing it would
    # restore the retired number over the confirmed one, so the
    # endpoint result is judged against the identity as it now stands
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    stale = make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY)

    async def pin_renumber_during_validation(*_args: object, **_kwargs: object) -> tuple[dict, dict]:
        hass.config_entries.async_update_entry(
            entry,
            unique_id=str(OTHER_NUM),
            data={**entry.data, CONF_GATEWAY_NODE_NUM: OTHER_NUM},
        )
        return stale, {GATEWAY_NUM: stale}

    validate_input.side_effect = pin_renumber_during_validation
    result = await _reconfigure(hass, entry, NEW_HOST)

    assert result["reason"] == "different_device"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_NODE_NUM] == OTHER_NUM


@pytest.mark.parametrize("key", [GATEWAY_KEY, None])
async def test_manual_readd_does_not_bind_a_legacy_entry_against_its_gateway_entity_evidence(
    hass: HomeAssistant, validate_input: AsyncMock, entry: MockConfigEntry, key: str | None
) -> None:
    # a legacy entry with no saved key whose numeric unique id disagrees
    # with its sole gateway entity number: startup and reconfigure treat
    # the entity number as the known gateway, so manually re-adding a
    # radio at the unique id's number must not write its endpoint, key
    # and number over the entry and install it as the identity setup
    # then treats as authoritative
    er.async_get(hass).async_get_or_create(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{OTHER_NUM}", config_entry=entry)
    gateway = make_node(GATEWAY_NUM, "Gateway", key)
    validate_input.return_value = (gateway, {GATEWAY_NUM: gateway})

    flow_id = await _start_manual_tcp(hass)
    with _setup_entry_patch():
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_CONNECTION_TCP_HOST: NEW_HOST, CONF_CONNECTION_TCP_PORT: 4403}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "different_device"
    assert entry.data[CONF_CONNECTION_TCP_HOST] == HOST
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert CONF_GATEWAY_NODE_NUM not in entry.data
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_adding_a_known_gateway_over_another_connection_keeps_its_connection(
    hass: HomeAssistant, validate_input: AsyncMock
) -> None:
    data = {CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value, CONF_CONNECTION_SERIAL_PORT: "/dev/ttyUSB0"}
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, minor_version=2, unique_id=str(GATEWAY_NUM), data=data, options={"nodes": []}
    )
    entry.add_to_hass(hass)
    flow_id = await _start_manual_tcp(hass)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_TCP_HOST: NEW_HOST, CONF_CONNECTION_TCP_PORT: 4403}
    )

    validate_input.assert_awaited_once()
    assert result["reason"] == "already_configured"
    assert entry.data == {**data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY, CONF_GATEWAY_NODE_NUM: GATEWAY_NUM}


@pytest.mark.parametrize(
    ("manufacturer", "description", "name"),
    [
        ("Espressif", "CP2102", "Espressif CP2102"),
        ("Espressif", None, "Espressif"),
        (None, "CP2102", "CP2102"),
        (None, None, "USB"),
    ],
)
async def test_usb_discovery_names_the_device_from_what_it_tells(
    hass: HomeAssistant, manufacturer: str | None, description: str | None, name: str
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_USB},
        data=UsbServiceInfo(
            device="/dev/ttyUSB0",
            vid="10C4",
            pid="EA60",
            serial_number=None,
            manufacturer=manufacturer,
            description=description,
        ),
    )

    assert result["type"] is FlowResultType.FORM
    flow = hass.config_entries.flow.async_progress()[0]
    assert flow["context"]["title_placeholders"] == {"name": f"{name} (/dev/ttyUSB0)"}


@pytest.mark.parametrize("known", [{GATEWAY_NUM}, set()], ids=["one-node", "no-nodes"])
async def test_setup_continues_when_no_node_is_left_to_add(
    hass: HomeAssistant, validate_input: AsyncMock, nodes: dict[int, dict[str, Any]], known: set[int]
) -> None:
    validate_input.return_value = (nodes[GATEWAY_NUM], {num: node for num, node in nodes.items() if num in known})
    flow_id = await _start_manual_tcp(hass)

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_CONNECTION_TCP_HOST: HOST, CONF_CONNECTION_TCP_PORT: 4403}
    )
    if known:
        assert result["step_id"] == "node"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_OPTION_NODE: str(GATEWAY_NUM), "add_another_node": True}
        )

    assert result["step_id"] == "notify_platform"
