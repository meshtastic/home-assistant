# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import re
import socket
from contextlib import suppress
from copy import deepcopy
from typing import TYPE_CHECKING

import homeassistant.helpers.config_validation as cv
import probatio as vol
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, IntegrationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import CONF_OPTION_WEB_CLIENT, CURRENT_CONFIG_VERSION_MINOR
from .aiomeshtastic import TcpConnection
from .aiomeshtastic.connection.errors import ClientApiPairingError
from .api import (
    MeshtasticApiClient,
)
from .const import (
    CONF_CONNECTION_BLUETOOTH_ADDRESS,
    CONF_CONNECTION_BLUETOOTH_PIN,
    CONF_CONNECTION_SERIAL_PORT,
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    CONF_GATEWAY_NODE_NUM,
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_ADD_ANOTHER_NODE,
    CONF_OPTION_CHAT,
    CONF_OPTION_CHAT_CHANNEL_MANAGEMENT,
    CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_ADMIN,
    CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_ALL,
    CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_DEFAULT,
    CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_OFF,
    CONF_OPTION_CHAT_ENABLE,
    CONF_OPTION_CHAT_ENABLE_DEFAULT,
    CONF_OPTION_CHAT_HISTORY_SIZE,
    CONF_OPTION_CHAT_HISTORY_SIZE_DEFAULT,
    CONF_OPTION_CHAT_HISTORY_SIZE_MAX,
    CONF_OPTION_CHAT_HISTORY_SIZE_MIN,
    CONF_OPTION_CHAT_PREFIX_SENDER,
    CONF_OPTION_CHAT_PREFIX_SENDER_DEFAULT,
    CONF_OPTION_CHAT_REQUIRE_ADMIN,
    CONF_OPTION_CHAT_REQUIRE_ADMIN_DEFAULT,
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NODE,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_CHANNELS,
    CONF_OPTION_NOTIFY_PLATFORM_CHANNELS_DEFAULT,
    CONF_OPTION_NOTIFY_PLATFORM_NODES,
    CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT,
    CONF_OPTION_TCP_PROXY,
    CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF,
    CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF_DEFAULT,
    CONF_OPTION_TCP_PROXY_ENABLE,
    CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT,
    CONF_OPTION_TCP_PROXY_PASSWORD,
    CONF_OPTION_TCP_PROXY_PORT,
    CONF_OPTION_TCP_PROXY_PORT_DEFAULT,
    CONF_OPTION_WEB_CLIENT_ENABLE,
    CONF_OPTION_WEB_CLIENT_ENABLE_DEFAULT,
    CURRENT_CONFIG_VERSION_MAJOR,
    DOMAIN,
    LOGGER,
    ZEROCONF_PROXY_PROPERTY,
    ConfigOptionNotifyPlatformNodes,
    ConnectionType,
)
from .meshtastic_tcp.auth import PASSWORD_MAX_BYTES, PASSWORD_MIN_BYTES
from .renumber import (
    gateway_entity_nums,
    gateway_evidence_conflicted,
    is_same_gateway,
    known_gateway_node_num,
    node_public_key,
)

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Iterable, Mapping
    from typing import Any, Self

    from habluetooth import BluetoothServiceInfo
    from homeassistant.components.usb import UsbServiceInfo
    from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.service_info.hassio import HassioServiceInfo
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

_LOGGER = LOGGER.getChild(__name__)

_PORT_PROBE_TIMEOUT_SECONDS = 2
# stands for the stored proxy password in forms
_PASSWORD_UNCHANGED = "__**password_not_changed**__"  # noqa: S105

CONNECTION_DATA_KEYS = (
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_SERIAL_PORT,
    CONF_CONNECTION_BLUETOOTH_ADDRESS,
    CONF_CONNECTION_BLUETOOTH_PIN,
)

_BLUETOOTH_PIN = re.compile(r"[0-9]{6}")


def _step_user_data_connection_tcp_schema_factory(host: str | None = "", port: int | None = None) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_CONNECTION_TCP_HOST, default=host): cv.string,
            vol.Required(CONF_CONNECTION_TCP_PORT, default=port or TcpConnection.DEFAULT_TCP_PORT): cv.port,
        }
    )


def _step_user_data_connection_bluetooth_schema_factory(address: str | None = "") -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_CONNECTION_BLUETOOTH_ADDRESS, default=address): cv.string,
            # a stored PIN is never sent back to the form
            vol.Optional(CONF_CONNECTION_BLUETOOTH_PIN): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
            ),
        }
    )


def _read_bluetooth_input(errors: dict[str, str], user_input: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the Bluetooth form's input without an empty PIN, and set an error for a malformed one."""
    if user_input is None:
        return None
    if not (pin := user_input.get(CONF_CONNECTION_BLUETOOTH_PIN, "").strip()):
        return {key: value for key, value in user_input.items() if key != CONF_CONNECTION_BLUETOOTH_PIN}
    if not _BLUETOOTH_PIN.fullmatch(pin):
        errors[CONF_CONNECTION_BLUETOOTH_PIN] = "invalid_pin"
    return {**user_input, CONF_CONNECTION_BLUETOOTH_PIN: pin}


def _step_user_data_connection_serial_schema_factory(device: str | None = "") -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_CONNECTION_SERIAL_PORT, default=device): cv.string,
        }
    )


NODE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_OPTION_NODE): cv.string,
        vol.Optional(CONF_OPTION_ADD_ANOTHER_NODE): cv.boolean,
    }
)


def _build_add_node_schema(
    options: Mapping[str, Any],
    nodes: Mapping[int, Any],
    node_selection_required: bool = True,  # noqa: FBT001, FBT002
) -> vol.Schema:
    """Offer unselected nodes with fallback labels for missing user metadata."""
    already_selected_node_nums = [el["id"] for el in options[CONF_OPTION_FILTER_NODES]]
    selectable_nodes = {
        node_id: node_info for node_id, node_info in nodes.items() if node_id not in already_selected_node_nums
    }
    if not selectable_nodes:
        return vol.Schema({})

    selector_options = [
        SelectOptionDict(
            value=str(node_id),
            label=(
                f"{node_info.get('user', {}).get('longName') or 'Unknown'} "
                f"({node_info.get('user', {}).get('id') or node_id})"
            ),
        )
        for node_id, node_info in sorted(
            selectable_nodes.items(),
            key=lambda el: el[1].get("isFavorite", False),
            reverse=True,
        )
    ]

    return vol.Schema(
        {
            vol.Required(CONF_OPTION_NODE)
            if node_selection_required
            else vol.Optional(CONF_OPTION_NODE): SelectSelector(SelectSelectorConfig(options=selector_options)),
            vol.Optional(CONF_OPTION_ADD_ANOTHER_NODE): cv.boolean,
        }
    )


def _build_notify_platform_schema(
    options: dict[str, Any],
) -> vol.Schema:
    node_selector = SelectSelector(
        SelectSelectorConfig(
            options=[str(v) for v in ConfigOptionNotifyPlatformNodes],
            translation_key="option_notify_platform_node_selector",
        )
    )

    return vol.Schema(
        {
            vol.Required(
                CONF_OPTION_NOTIFY_PLATFORM_CHANNELS,
                default=options.get(CONF_OPTION_NOTIFY_PLATFORM_CHANNELS, CONF_OPTION_NOTIFY_PLATFORM_CHANNELS_DEFAULT),
            ): cv.boolean,
            vol.Required(
                CONF_OPTION_NOTIFY_PLATFORM_NODES,
                default=options.get(CONF_OPTION_NOTIFY_PLATFORM_NODES, CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT),
            ): node_selector,
        }
    )


def _build_meshtastic_web_schema(
    options: dict[str, Any],
) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_OPTION_WEB_CLIENT_ENABLE,
                default=options.get(CONF_OPTION_WEB_CLIENT_ENABLE, CONF_OPTION_WEB_CLIENT_ENABLE_DEFAULT),
            ): cv.boolean
        }
    )


def _resolve_proxy_password(proxy: dict[str, Any], kept: str | None) -> tuple[dict[str, Any], str | None]:
    """Return the proxy options with the password an unchanged field stands for, and the error in the field, if any."""
    password = proxy.get(CONF_OPTION_TCP_PROXY_PASSWORD)
    proxy = {key: value for key, value in proxy.items() if key != CONF_OPTION_TCP_PROXY_PASSWORD}
    if not password:
        return proxy, None
    if password == _PASSWORD_UNCHANGED:
        if not kept:
            # saving without one would leave the proxy open behind a field that looks filled in
            return proxy, "password_missing"
        password = kept
    valid = PASSWORD_MIN_BYTES <= len(password.encode()) <= PASSWORD_MAX_BYTES
    return {**proxy, CONF_OPTION_TCP_PROXY_PASSWORD: password}, None if valid else "password_length"


def _build_meshtastic_tcp_schema(
    options: dict[str, Any],
) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_OPTION_TCP_PROXY_ENABLE,
                default=options.get(CONF_OPTION_TCP_PROXY_ENABLE, CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT),
            ): cv.boolean,
            vol.Required(
                CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF,
                default=options.get(
                    CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF,
                    CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF_DEFAULT,
                ),
            ): cv.boolean,
            vol.Required(
                CONF_OPTION_TCP_PROXY_PORT,
                # a stored 0 predates cv.port and already means the default
                # port to the server; show that effective port, not 0
                default=options.get(CONF_OPTION_TCP_PROXY_PORT) or CONF_OPTION_TCP_PROXY_PORT_DEFAULT,
            ): cv.port,
            vol.Optional(
                CONF_OPTION_TCP_PROXY_PASSWORD,
                # a placeholder, so the stored password is not sent to the browser
                description={
                    "suggested_value": _PASSWORD_UNCHANGED if options.get(CONF_OPTION_TCP_PROXY_PASSWORD) else ""
                },
            ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="new-password")),
        }
    )


def _build_chat_schema(
    options: dict[str, Any],
) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(
                CONF_OPTION_CHAT_ENABLE,
                default=options.get(CONF_OPTION_CHAT_ENABLE, CONF_OPTION_CHAT_ENABLE_DEFAULT),
            ): cv.boolean,
            vol.Required(
                CONF_OPTION_CHAT_REQUIRE_ADMIN,
                default=options.get(CONF_OPTION_CHAT_REQUIRE_ADMIN, CONF_OPTION_CHAT_REQUIRE_ADMIN_DEFAULT),
            ): cv.boolean,
            vol.Required(
                CONF_OPTION_CHAT_PREFIX_SENDER,
                default=options.get(CONF_OPTION_CHAT_PREFIX_SENDER, CONF_OPTION_CHAT_PREFIX_SENDER_DEFAULT),
            ): cv.boolean,
            vol.Required(
                CONF_OPTION_CHAT_HISTORY_SIZE,
                default=options.get(CONF_OPTION_CHAT_HISTORY_SIZE, CONF_OPTION_CHAT_HISTORY_SIZE_DEFAULT),
            ): vol.All(
                vol.Coerce(int),
                vol.Range(min=CONF_OPTION_CHAT_HISTORY_SIZE_MIN, max=CONF_OPTION_CHAT_HISTORY_SIZE_MAX),
            ),
            vol.Required(
                CONF_OPTION_CHAT_CHANNEL_MANAGEMENT,
                default=options.get(CONF_OPTION_CHAT_CHANNEL_MANAGEMENT, CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_DEFAULT),
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_OFF,
                        CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_ADMIN,
                        CONF_OPTION_CHAT_CHANNEL_MANAGEMENT_ALL,
                    ],
                    translation_key="chat_channel_management",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }
    )


async def validate_input_for_connection(
    hass: HomeAssistant, data: Mapping[str, Any], *, no_nodes: bool = False, replace_bluetooth_bond: bool = False
) -> tuple[Mapping[str, Any], Mapping[int, Mapping[str, Any]]]:
    try:
        async with MeshtasticApiClient(
            data,
            hass=hass,
            config_entry_id=None,
            no_nodes=no_nodes,
            replace_bluetooth_bond=replace_bluetooth_bond,
        ) as client:
            gateway_node = await client.async_get_own_node()
            nodes = await client.async_get_all_nodes()
            return gateway_node, nodes
    except IntegrationError as e:
        _LOGGER.warning("Failed to connect to meshtastic device", exc_info=True)
        if isinstance(e.__cause__, ClientApiPairingError):
            raise PairingFailedError from e
        raise CannotConnectError from e


async def validate_tcp_proxy_port(hass: HomeAssistant, config_entry: ConfigEntry | None, data: dict[str, Any]) -> bool:
    if not data.get(CONF_OPTION_TCP_PROXY, {}).get(CONF_OPTION_TCP_PROXY_ENABLE, CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT):
        return True

    if config_entry is None:
        other_active_entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
    else:
        other_active_entries = [
            e
            for e in hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
            if e.entry_id != config_entry.entry_id
        ]
    other_tcp_proxies = [e.options.get(CONF_OPTION_TCP_PROXY, {}) for e in other_active_entries]

    # a stored 0 predates cv.port and already means the default port to
    # the server, so conflicts and changes are judged on effective ports
    other_ports = {
        c.get(CONF_OPTION_TCP_PROXY_PORT) or CONF_OPTION_TCP_PROXY_PORT_DEFAULT
        for c in other_tcp_proxies
        if c.get(CONF_OPTION_TCP_PROXY_ENABLE, CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT)
    }

    port = data[CONF_OPTION_TCP_PROXY].get(CONF_OPTION_TCP_PROXY_PORT) or CONF_OPTION_TCP_PROXY_PORT_DEFAULT
    if port in other_ports:
        return False

    port_changed = config_entry is None or port != (
        config_entry.options.get(CONF_OPTION_TCP_PROXY, {}).get(CONF_OPTION_TCP_PROXY_PORT)
        or CONF_OPTION_TCP_PROXY_PORT_DEFAULT
    )
    if port_changed:
        try:
            return not await hass.async_add_executor_job(_is_local_port_in_use, port)
        except Exception:
            _LOGGER.debug("Failed to validate tcp proxy port", exc_info=True)
            return False

    return True


def _is_local_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(_PORT_PROBE_TIMEOUT_SECONDS)
        return s.connect_ex(("localhost", port)) == 0


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = CURRENT_CONFIG_VERSION_MAJOR
    MINOR_VERSION = CURRENT_CONFIG_VERSION_MINOR

    def __init__(self) -> None:
        self._bluetooth_discovery_info: BluetoothServiceInfo | None = None
        self._zeroconf_discovery_info: ZeroconfServiceInfo | None = None
        self._usb_discovery_info: UsbServiceInfo | None = None
        self.user_input_from_step_user: dict | None = None
        self.data: dict[str, Any] = {}
        self.options: dict[str, Any] = {}
        self.nodes: Mapping[int, Mapping[str, Any]]

        self._load_nodes_task: asyncio.Task | None = None

    async def _handle_connection_user_input(
        self, errors: dict[str, str], user_input: dict[str, Any] | None = None, *, no_full_load: bool = False
    ) -> ConfigFlowResult | None:
        try:
            assert user_input is not None  # noqa: S101 - data.update(None) below would raise
            # an earlier attempt's PIN must not outlive the field being cleared
            self.data.pop(CONF_CONNECTION_BLUETOOTH_PIN, None)
            self.data.update(user_input)
            gateway_node, nodes = await validate_input_for_connection(
                self.hass,
                dict(self.data),
                no_nodes=no_full_load,
                replace_bluetooth_bond=CONF_CONNECTION_BLUETOOTH_PIN in user_input,
            )
        except CannotConnectError as e:
            errors["base"] = e.form_error
        except Exception:
            _LOGGER.warning("Unexpected exception", exc_info=True)
            errors["base"] = "unknown"
        else:
            # Checks that the device is actually unique, otherwise abort
            entry = await self.async_set_unique_id(str(gateway_node["num"]))
            # carry the confirmed gateway's key and number into the entry,
            # as reconfigure and the Supervisor move already do: a renumber
            # between this validation and the first setup is then proven
            # by the key, instead of leaving the unique id stale, and the
            # stored number survives a later renumber onto a number
            # another entry owns as its unique id
            self.data[CONF_GATEWAY_NODE_NUM] = gateway_node["num"]
            if key := node_public_key(gateway_node):
                self.data[CONF_GATEWAY_PUBLIC_KEY] = key
            else:
                self.data.pop(CONF_GATEWAY_PUBLIC_KEY, None)
            if self.source == config_entries.SOURCE_HASSIO:
                updates = self._supervisor_connection_updates(entry, gateway_node)
            elif entry is not None:
                # the duplicate entry is selected by unique id alone, but
                # that number is not always the entry's strongest identity
                # evidence: a legacy entry with no saved key can have a
                # numeric unique id that disagrees with its sole gateway
                # entity number, which startup and reconfigure treat as
                # the known gateway. Binding this validated endpoint, key
                # and number to the entry without the same continuity
                # check would install a radio the entry's own rules do
                # not recognize as its authoritative identity, so refuse
                # before the duplicate flow changes identity or endpoint
                known_num, known_key = _known_gateway_identity(self.hass, entry)
                if not is_same_gateway(known_num, known_key, gateway_node):
                    raise data_entry_flow.AbortFlow(reason="different_device")
                if key and entry.data.get(CONF_GATEWAY_PUBLIC_KEY) in (None, key):
                    # re-adding the same gateway repairs a missing saved key; a
                    # different key at the same number never overwrites the saved one
                    updates = {**user_input, CONF_GATEWAY_PUBLIC_KEY: key, CONF_GATEWAY_NODE_NUM: gateway_node["num"]}
                else:
                    updates = user_input
            else:
                updates = user_input
            if (
                entry is not None
                and self.source != config_entries.SOURCE_HASSIO
                and entry.data.get(CONF_CONNECTION_TYPE) != self.data[CONF_CONNECTION_TYPE]
            ):
                updates = {key: value for key, value in (updates or {}).items() if key not in CONNECTION_DATA_KEYS}
            self._abort_if_unique_id_configured(updates=updates)

            self.gateway_node = gateway_node
            self.nodes = nodes
            self.options = {CONF_OPTION_FILTER_NODES: []}

            # Now call the second step but set user_input to None for the first time to force data entry in step 2
            return await self.async_step_node(user_input=None, load_nodes=no_full_load)

        return None

    async def async_step_user(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["manual_tcp", "manual_bluetooth", "manual_serial"])

    async def async_step_manual_tcp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self.data[CONF_CONNECTION_TYPE] = ConnectionType.TCP.value
        errors: dict[str, str] = {}
        if user_input is not None:
            res = await self._handle_connection_user_input(errors, user_input)
            if res is not None:
                return res

        # Show the form for step 1 with the user/host/pass as defined in STEP_USER_DATA_SCHEMA
        return self.async_show_form(
            step_id="manual_tcp",
            data_schema=_step_user_data_connection_tcp_schema_factory(
                self.data.get(CONF_CONNECTION_TCP_HOST), self.data.get(CONF_CONNECTION_TCP_PORT)
            ),
            errors=errors,
        )

    async def async_step_manual_bluetooth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self.data[CONF_CONNECTION_TYPE] = ConnectionType.BLUETOOTH.value
        errors: dict[str, str] = {}
        user_input = _read_bluetooth_input(errors, user_input)
        if user_input is not None and not errors:
            res = await self._handle_connection_user_input(errors, user_input)
            if res is not None:
                return res

        return self.async_show_form(
            step_id="manual_bluetooth",
            data_schema=_step_user_data_connection_bluetooth_schema_factory(
                (user_input or self.data).get(CONF_CONNECTION_BLUETOOTH_ADDRESS)
            ),
            errors=errors,
        )

    async def async_step_manual_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        self.data[CONF_CONNECTION_TYPE] = ConnectionType.SERIAL.value
        errors: dict[str, str] = {}
        if user_input is not None:
            res = await self._handle_connection_user_input(errors, user_input)
            if res is not None:
                return res

        return self.async_show_form(
            step_id="manual_serial",
            data_schema=_step_user_data_connection_serial_schema_factory(self.data.get(CONF_CONNECTION_SERIAL_PORT)),
            errors=errors,
        )

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfo) -> ConfigFlowResult:
        self._bluetooth_discovery_info = discovery_info

        self.data = {
            CONF_CONNECTION_TYPE: ConnectionType.BLUETOOTH.value,
            CONF_CONNECTION_BLUETOOTH_ADDRESS: self._bluetooth_discovery_info.address,
        }

        all_entries = self.hass.config_entries.async_entries(DOMAIN, include_disabled=True, include_ignore=True)
        matching_entry = next(
            (
                c
                for c in all_entries
                if c.data.get(CONF_CONNECTION_TYPE) == self.data[CONF_CONNECTION_TYPE]
                and c.data.get(CONF_CONNECTION_BLUETOOTH_ADDRESS) == self.data[CONF_CONNECTION_BLUETOOTH_ADDRESS]
            ),
            None,
        )
        if matching_entry:
            # extract unique id from existing config entry (so that we don't need to connect to node to get node id
            # and might be interrupting the connection)
            await self.async_set_unique_id(matching_entry.unique_id)
        else:
            await self.async_set_unique_id(discovery_info.address)

        self._abort_if_unique_id_configured()

        return await self.async_step_discovery_bluetooth_confirm()

    async def async_step_discovery_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._bluetooth_discovery_info is not None  # noqa: S101 - dereferenced on the next line
        title = f"{self._bluetooth_discovery_info.name} ({self._bluetooth_discovery_info.address})"
        errors: dict[str, str] = {}

        self.context["title_placeholders"] = {
            "name": title,
        }

        user_input = _read_bluetooth_input(errors, user_input)
        if user_input is not None and not errors:
            res = await self._handle_connection_user_input(errors, user_input)
            if res is not None:
                return res

        return self.async_show_form(
            step_id="discovery_bluetooth_confirm",
            data_schema=_step_user_data_connection_bluetooth_schema_factory(
                (user_input or self.data).get(CONF_CONNECTION_BLUETOOTH_ADDRESS)
            ),
            description_placeholders=self.context["title_placeholders"],
            errors=errors,
        )

    def is_matching(self, other_flow: Self) -> bool:
        """Keep matching the app endpoint after the unique ID becomes the node number."""
        # a flow that already validated carries the gateway's key and
        # number in its data; the endpoint is what makes two discovery
        # flows the same
        identity_keys = {CONF_GATEWAY_PUBLIC_KEY, CONF_GATEWAY_NODE_NUM}
        endpoint = {k: v for k, v in self.data.items() if k not in identity_keys}
        other_endpoint = {k: v for k, v in other_flow.data.items() if k not in identity_keys}
        return self.source == other_flow.source == config_entries.SOURCE_HASSIO and endpoint == other_endpoint

    def _supervisor_connection_updates(
        self, entry: ConfigEntry | None, gateway: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        """Only move an existing TCP entry after confirming its identity."""
        key = node_public_key(gateway)
        if entry is None:
            # When both the number and address changed, let the user select the entry to move.
            if key and any(
                candidate.data.get(CONF_CONNECTION_TYPE) == ConnectionType.TCP.value
                and _known_gateway_identity(self.hass, candidate)[1] == key
                for candidate in self._async_current_entries()
            ):
                raise data_entry_flow.AbortFlow(reason="gateway_renumbered")
            return None

        if entry.data.get(CONF_CONNECTION_TYPE) != ConnectionType.TCP.value:
            return None
        known_num, known_key = _known_gateway_identity(self.hass, entry)
        if (known_key and key != known_key) or (not known_key and known_num != gateway["num"]):
            raise data_entry_flow.AbortFlow(reason="different_device")
        # The confirmation form has no fields. Use the validated endpoint, and carry the
        # confirmed identity into setup so a gateway swapped in afterwards is refused there.
        return {**self.data, CONF_GATEWAY_PUBLIC_KEY: key} if key else self.data

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        """Offer the TCP gateway served by a Supervisor app."""
        # Supervisor assigns the internal hostname. Ignore any host in the app's payload.
        host = discovery_info.slug.replace("_", "-")
        try:
            port = cv.port(discovery_info.config.get(CONF_PORT, TcpConnection.DEFAULT_TCP_PORT))
        except vol.Invalid:
            return self.async_abort(reason="invalid_discovery_port")

        self.data = {
            CONF_CONNECTION_TYPE: ConnectionType.TCP.value,
            CONF_CONNECTION_TCP_HOST: host,
            CONF_CONNECTION_TCP_PORT: port,
        }
        self.context["title_placeholders"] = {"name": discovery_info.name}

        if self.hass.config_entries.flow.async_has_matching_flow(self):
            return self.async_abort(reason="already_in_progress", translation_domain="homeassistant")

        # Use the endpoint until confirmation gives us the gateway's node number.
        await self.async_set_unique_id(f"{host}:{port}")
        self._abort_if_unique_id_configured()
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Wait for confirmation before taking the radio's single client connection."""
        # A manual setup may have finished while the discovery card was open.
        self._async_abort_entries_match(self.data)
        errors: dict[str, str] = {}
        if user_input is not None:
            result = await self._handle_connection_user_input(errors, user_input)
            if result is not None:
                return result

        return self.async_show_form(
            step_id="hassio_confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "name": self.context["title_placeholders"]["name"],
                "host": self.data[CONF_CONNECTION_TCP_HOST],
                "port": str(self.data[CONF_CONNECTION_TCP_PORT]),
            },
            errors=errors,
        )

    async def async_step_zeroconf(self, discovery_info: ZeroconfServiceInfo) -> ConfigFlowResult:
        self._zeroconf_discovery_info = discovery_info
        if discovery_info.type == "_http._tcp.local." and discovery_info.name != "Meshtastic._http._tcp.local.":
            return self.async_abort(reason="not_meshtastic_device")

        # A TCP proxy advertises itself like a radio so apps can find it;
        # it is not a new gateway, including another instance's proxy.
        if discovery_info.properties.get(ZEROCONF_PROXY_PROPERTY):
            return self.async_abort(reason="not_meshtastic_device")

        if discovery_info.type == "_meshtastic._tcp.local.":
            port = discovery_info.port or TcpConnection.DEFAULT_TCP_PORT
        else:
            port = TcpConnection.DEFAULT_TCP_PORT

        self.data = {
            CONF_CONNECTION_TYPE: ConnectionType.TCP.value,
            CONF_CONNECTION_TCP_HOST: discovery_info.host,
            CONF_CONNECTION_TCP_PORT: port,
        }

        all_entries = self.hass.config_entries.async_entries(DOMAIN, include_disabled=True, include_ignore=True)
        matching_entry = next(
            (
                c
                for c in all_entries
                if c.data.get(CONF_CONNECTION_TYPE) == self.data[CONF_CONNECTION_TYPE]
                and c.data.get(CONF_CONNECTION_TCP_HOST) == self.data[CONF_CONNECTION_TCP_HOST]
            ),
            None,
        )
        if matching_entry:
            # extract unique id from existing config entry (so that we don't need to connect to node to get node id
            # and might be interrupting the connection)
            await self.async_set_unique_id(matching_entry.unique_id)
        else:
            await self.async_set_unique_id(discovery_info.host)

        self._abort_if_unique_id_configured()

        return await self.async_step_discovery_zeroconf_confirm()

    async def async_step_discovery_zeroconf_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._zeroconf_discovery_info is not None  # noqa: S101 - dereferenced on the next line
        title = self._zeroconf_discovery_info.host
        errors: dict[str, str] = {}

        self.context["title_placeholders"] = {
            "name": title,
        }

        if user_input is not None:
            res = await self._handle_connection_user_input(errors, user_input)
            if res is not None:
                return res

        return self.async_show_form(
            step_id="discovery_zeroconf_confirm",
            data_schema=_step_user_data_connection_tcp_schema_factory(
                host=self.data.get(CONF_CONNECTION_TCP_HOST, ""),
                port=self.data.get(CONF_CONNECTION_TCP_PORT, None),
            ),
            description_placeholders=self.context["title_placeholders"],
            errors=errors,
        )

    async def async_step_usb(self, discovery_info: UsbServiceInfo) -> ConfigFlowResult:
        self._usb_discovery_info = discovery_info

        self.data = {
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_SERIAL_PORT: discovery_info.device,
        }

        all_entries = self.hass.config_entries.async_entries(DOMAIN, include_disabled=True, include_ignore=True)
        matching_entry = next(
            (
                c
                for c in all_entries
                if c.data.get(CONF_CONNECTION_TYPE) == self.data[CONF_CONNECTION_TYPE]
                and (c.data.get(CONF_CONNECTION_SERIAL_PORT) == self.data[CONF_CONNECTION_SERIAL_PORT])
            ),
            None,
        )
        if matching_entry:
            # extract unique id from existing config entry (so that we don't need to connect to node to get node id
            # and might be interrupting the connection)
            await self.async_set_unique_id(matching_entry.unique_id)
        else:
            await self.async_set_unique_id(discovery_info.device)

        self._abort_if_unique_id_configured()

        return await self.async_step_discovery_usb_confirm()

    async def async_step_discovery_usb_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._usb_discovery_info is not None  # noqa: S101 - dereferenced on the next line
        names = (self._usb_discovery_info.manufacturer, self._usb_discovery_info.description)
        device_name = " ".join(name for name in names if name) or "USB"
        title = f"{device_name} ({self._usb_discovery_info.device})"
        errors: dict[str, str] = {}

        self.context["title_placeholders"] = {
            "name": title,
        }

        if user_input is not None:
            res = await self._handle_connection_user_input(errors, user_input)
            if res is not None:
                return res

        return self.async_show_form(
            step_id="discovery_usb_confirm",
            data_schema=_step_user_data_connection_serial_schema_factory(
                device=self.data.get(CONF_CONNECTION_SERIAL_PORT, ""),
            ),
            description_placeholders=self.context["title_placeholders"],
            errors=errors,
        )

    async def async_step_node(
        self, user_input: dict[str, Any] | None = None, *, load_nodes: bool = False
    ) -> ConfigFlowResult:
        """Save a selected node with its name or number, then continue configuration."""
        errors: dict[str, str] = {}
        if user_input is not None:
            node_id = int(user_input[CONF_OPTION_NODE])
            if node_id not in self.nodes:
                errors["base"] = "invalid_node"

            if not errors:
                self.options[CONF_OPTION_FILTER_NODES].append(
                    {
                        "id": node_id,
                        "name": (self.nodes[node_id].get("user", {}).get("longName") or str(node_id)),
                    }
                )
                if not user_input.get(CONF_OPTION_ADD_ANOTHER_NODE, False):
                    return await self.async_step_notify_platform()
        elif load_nodes:
            _, self.nodes = await validate_input_for_connection(self.hass, self.data, no_nodes=False)

        schema = _build_add_node_schema(self.options, self.nodes)
        if not schema.schema:
            return await self.async_step_notify_platform()
        return self.async_show_form(step_id="node", data_schema=schema, errors=errors)

    async def async_step_notify_platform(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self.options[CONF_OPTION_NOTIFY_PLATFORM] = user_input
            return await self.async_step_web_client()

        schema = _build_notify_platform_schema(user_input or {})
        return self.async_show_form(step_id="notify_platform", data_schema=schema, errors=errors)

    async def async_step_web_client(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self.options[CONF_OPTION_WEB_CLIENT] = user_input
            return await self.async_step_tcp_proxy()

        schema = _build_meshtastic_web_schema(user_input or {})
        return self.async_show_form(step_id="web_client", data_schema=schema, errors=errors)

    async def async_step_tcp_proxy(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            kept = self.options.get(CONF_OPTION_TCP_PROXY, {}).get(CONF_OPTION_TCP_PROXY_PASSWORD)
            user_input, password_error = _resolve_proxy_password(user_input, kept)
            # kept for a form shown again, which only carries the placeholder
            self.options[CONF_OPTION_TCP_PROXY] = user_input
            if password_error:
                errors[CONF_OPTION_TCP_PROXY_PASSWORD] = password_error
            if not await validate_tcp_proxy_port(self.hass, None, {CONF_OPTION_TCP_PROXY: user_input}):
                errors[CONF_OPTION_TCP_PROXY_PORT] = "port_in_use"

            if not errors:
                return await self.async_step_chat()

        schema = _build_meshtastic_tcp_schema(user_input or {})
        return self.async_show_form(step_id="tcp_proxy", data_schema=schema, errors=errors)

    async def async_step_chat(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self.options[CONF_OPTION_CHAT] = user_input
            return await self._finish_steps()

        schema = _build_chat_schema(user_input or {})
        return self.async_show_form(step_id="chat", data_schema=schema, errors={})

    async def _finish_steps(self) -> ConfigFlowResult:
        """Create the gateway entry with its available name or node number."""
        return self.async_create_entry(
            title=self.gateway_node.get("user", {}).get("longName") or str(self.gateway_node["num"]),
            data=self.data,
            options=self.options,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowHandler:  # noqa: ARG004
        return OptionsFlowHandler()

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["reconfigure_tcp", "reconfigure_bluetooth", "reconfigure_serial"],
        )

    async def async_step_reconfigure_tcp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_reconfigure_connection(
            ConnectionType.TCP,
            "reconfigure_tcp",
            lambda d: _step_user_data_connection_tcp_schema_factory(
                d.get(CONF_CONNECTION_TCP_HOST, ""), d.get(CONF_CONNECTION_TCP_PORT)
            ),
            user_input,
        )

    async def async_step_reconfigure_bluetooth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        user_input = _read_bluetooth_input(errors, user_input)
        entry = self._get_reconfigure_entry()
        unloaded = False
        if not errors and user_input and CONF_CONNECTION_BLUETOOTH_PIN in user_input:
            # the entry's own client keeps reconnecting without this PIN, and BlueZ cannot pair in the middle of that
            async with entry.setup_lock:
                pass  # a setup in progress cannot be unloaded; it gives up by itself when the radio wants a PIN
            with suppress(config_entries.OperationNotAllowed):
                unloaded = await self.hass.config_entries.async_unload(entry.entry_id)
            if not unloaded:
                errors["base"] = "reconfigure_not_possible"
        result: ConfigFlowResult | None = None
        try:
            result = await self._async_reconfigure_connection(
                ConnectionType.BLUETOOTH,
                "reconfigure_bluetooth",
                lambda d: _step_user_data_connection_bluetooth_schema_factory(
                    d.get(CONF_CONNECTION_BLUETOOTH_ADDRESS, "")
                ),
                user_input,
                errors,
            )
        finally:
            if unloaded and (result is None or result.get("reason") != "reconfigure_successful"):
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return result

    async def async_step_reconfigure_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_reconfigure_connection(
            ConnectionType.SERIAL,
            "reconfigure_serial",
            lambda d: _step_user_data_connection_serial_schema_factory(d.get(CONF_CONNECTION_SERIAL_PORT, "")),
            user_input,
        )

    async def _async_reconfigure_connection(
        self,
        connection_type: ConnectionType,
        step_id: str,
        schema_factory: Callable[[Mapping[str, Any]], vol.Schema],
        user_input: dict[str, Any] | None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        errors = {} if errors is None else errors
        if user_input is not None and not errors:
            known_before = _known_gateway_identity(self.hass, entry)
            # stale keys of the previous connection type must not survive a switch
            validation_data = {k: v for k, v in entry.data.items() if k not in CONNECTION_DATA_KEYS}
            validation_data |= {CONF_CONNECTION_TYPE: connection_type.value, **user_input}
            try:
                # the entry's own client may hold the only API connection, so this can fail until it is released
                gateway_node, _ = await validate_input_for_connection(
                    self.hass,
                    validation_data,
                    no_nodes=True,
                    replace_bluetooth_bond=CONF_CONNECTION_BLUETOOTH_PIN in user_input,
                )
                if not gateway_node.get("num"):
                    raise CannotConnectError  # noqa: TRY301
            except CannotConnectError as e:
                errors["base"] = e.form_error
            except Exception:
                _LOGGER.warning("Unexpected exception", exc_info=True)
                errors["base"] = "unknown"
            else:
                # the authoritative identity and the entry data it is
                # written into are taken together here, at the final
                # decision, not copied before the validation wait: the
                # running client can learn a key, or prove a renumber,
                # while validation is in flight, and a write built from
                # the earlier copy would drop the learned key or restore
                # the retired number over the confirmed one. An endpoint
                # result read before such a change is stale evidence for
                # the new identity, so when the known identity moved
                # during the wait the result must also sit at the number
                # now known, not merely carry its key from before the
                # renumber; a key learned at the same number still
                # confirms a keyless result there, and the rebuilt data
                # below keeps that key
                known_num, known_key = _known_gateway_identity(self.hass, entry)
                if not is_same_gateway(known_num, known_key, gateway_node) or (
                    (known_num, known_key) != known_before
                    and known_num is not None
                    and gateway_node["num"] != known_num
                ):
                    return self.async_abort(reason="different_device")
                new_data = {k: v for k, v in entry.data.items() if k not in CONNECTION_DATA_KEYS}
                new_data |= {CONF_CONNECTION_TYPE: connection_type.value, **user_input}
                # carry the confirmed identity into setup, as the Supervisor
                # move does: the key, the number stored with the entry, and
                # the number as the unique id, so a legacy or stale unique
                # id is repaired by the confirmation itself instead of
                # leaving the reload setup to judge a keyless gateway
                # against no number, or the wrong one. The stored number
                # is written even when another entry owns the number as
                # its unique id and this entry's unique id cannot move:
                # the explicit confirmation still wins over historical
                # gateway entities on the next load
                new_data[CONF_GATEWAY_NODE_NUM] = gateway_node["num"]
                if key := node_public_key(gateway_node):
                    new_data[CONF_GATEWAY_PUBLIC_KEY] = key
                unique_id = str(gateway_node["num"])
                if any(
                    other.entry_id != entry.entry_id and other.unique_id == unique_id
                    for other in self._async_current_entries(include_ignore=True)
                ):
                    return self.async_update_reload_and_abort(entry, data=new_data)
                return self.async_update_reload_and_abort(entry, data=new_data, unique_id=unique_id)

        return self.async_show_form(
            step_id=step_id,
            data_schema=schema_factory(user_input or entry.data),
            errors=errors,
        )


def _known_gateway_identity(hass: HomeAssistant, entry: ConfigEntry) -> tuple[int | None, str | None]:
    """
    Return the gateway node number and public key the entry can prove, where known.

    The live runtime gateway only counts when persisted evidence proves it:
    its key matches the saved key at a number the persisted evidence does
    not contradict, it sits at the known number, or nothing was expected
    yet and it is the first gateway. The runtime gateway is the snapshot
    setup captured, so after a same-key renumber pin, or a reconfigure
    confirming a new number while the entry stays loaded, its key can
    match the saved key at the retired number: proving identity from
    that key alone would refuse the original radio keyless at its
    confirmed number, and let a keyless radio at the retired number
    overwrite the confirmed number and unique id. An unproven load (a
    keyed gateway while gateway entities conflict with no saved key to
    match, or at a different number than the known one) must not become
    the known identity here either, or reconfigure would match it
    against itself and persist its number and key, locking the proven
    gateway out.
    """
    # a legacy or stale unique id is not the only trace: the gateway's
    # entities and device carry the number it last reported at setup
    persisted_num = known_gateway_node_num(hass, entry)
    saved_key = entry.data.get(CONF_GATEWAY_PUBLIC_KEY)
    entity_nums = gateway_entity_nums(
        entry.entry_id,
        (e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)),
    )
    evidence_conflicted = gateway_evidence_conflicted(entity_nums, persisted_num)
    runtime_data = getattr(entry, "runtime_data", None)
    live_node = runtime_data.gateway_node if runtime_data else None
    live_num = live_node.get("num") if live_node else None
    live_key = node_public_key(live_node)
    live_proven = live_num is not None and (
        (saved_key is not None and live_key == saved_key and persisted_num in (None, live_num))
        or (saved_key is not None and not live_key and not evidence_conflicted and persisted_num in (None, live_num))
        or (saved_key is None and persisted_num is not None and live_num == persisted_num)
        or (saved_key is None and persisted_num is None and not evidence_conflicted)
    )
    if live_proven:
        return live_num, live_key or saved_key
    known_key = saved_key
    if known_key is None and persisted_num is not None:
        known_key = next(
            (
                el.get("public_key")
                for el in entry.options.get(CONF_OPTION_FILTER_NODES, [])
                if el["id"] == persisted_num
            ),
            None,
        )
    return persisted_num, known_key


class CannotConnectError(HomeAssistantError):
    form_error = "cannot_connect"


class PairingFailedError(CannotConnectError):
    """The radio did not pair with the PIN that was entered."""

    form_error = "pairing_failed"


def _find_picked_node(picked: dict[str, Any], nodes: Mapping[int, Mapping[str, Any]]) -> dict[str, Any] | None:
    """Return the options entry for a picked node, or None if the radio lists no node or another one there."""
    node = nodes.get(picked["id"])
    if node is None:
        return None
    key, picked_key = node_public_key(node), picked.get("public_key")
    if key and picked_key and key != picked_key:
        return None
    name = node.get("user", {}).get("longName") or str(picked["id"])
    return {**picked, "name": name} | ({"public_key": key} if key else {})


def _node_keys(nodes: Iterable[Mapping[str, Any]]) -> set[str]:
    """Return the known public keys of the given options entries."""
    return {el["public_key"] for el in nodes if el.get("public_key")}


class OptionsFlowHandler(config_entries.OptionsFlow):
    def __init__(self) -> None:
        """Initialize options flow."""
        self.options: dict[str, Any] = {}
        self.nodes: Mapping[int, Mapping[str, Any]] | None = None
        self.saved_nodes: dict[int, dict[str, Any]] = {}
        self.picked_nodes: dict[int, dict[str, Any]] = {}
        self.typed_password: str | None = None
        self.seen_password: str | None = None

    def _use_saved_nodes(self) -> None:
        """Start from the saved selection, which setup may change while the form is open."""
        nodes = deepcopy(list(self.config_entry.options.get(CONF_OPTION_FILTER_NODES, [])))
        self.options = {**self.options, CONF_OPTION_FILTER_NODES: nodes}
        self.saved_nodes = {el["id"]: el for el in nodes}

    def _use_node_edits(
        self,
        previous_nodes: Mapping[int, dict[str, Any]],
        kept: Mapping[int, dict[str, Any]],
        dropped: list[dict[str, Any]],
        picked: Mapping[int, dict[str, Any]],
    ) -> None:
        """Apply the nodes kept, dropped and picked in the form to the nodes saved now."""
        self._use_saved_nodes()
        dropped_ids = {el["id"] for el in dropped}
        dropped_keys = _node_keys(dropped) - _node_keys(kept.values()) - _node_keys(picked.values())
        added_elsewhere = {
            node_id: el
            for node_id, el in self.saved_nodes.items()
            if node_id not in previous_nodes and node_id not in dropped_ids and el.get("public_key") not in dropped_keys
        }
        self.picked_nodes = {
            node_id: el
            for node_id, el in picked.items()
            if node_id not in added_elsewhere and el.get("public_key") not in _node_keys(added_elsewhere.values())
        }
        self.options[CONF_OPTION_FILTER_NODES] = [
            el
            for node_id, el in self.saved_nodes.items()
            if node_id not in self.picked_nodes and (node_id in kept or node_id in added_elsewhere)
        ] + list(self.picked_nodes.values())

    def _saved_proxy_password(self) -> str | None:
        return self.config_entry.options.get(CONF_OPTION_TCP_PROXY, {}).get(CONF_OPTION_TCP_PROXY_PASSWORD)

    def _with_proxy_password(self, user_input: dict[str, Any], errors: dict[str, str]) -> dict[str, Any]:
        """Fill in the password; another form may have saved a different one since this one was shown."""
        if CONF_OPTION_TCP_PROXY not in user_input:
            return user_input
        proxy = user_input[CONF_OPTION_TCP_PROXY]
        saved = self._saved_proxy_password()
        password = proxy.get(CONF_OPTION_TCP_PROXY_PASSWORD)
        if password != _PASSWORD_UNCHANGED:
            # the form only shows the placeholder again, so remember what was typed
            self.typed_password = password

        proxy, error = _resolve_proxy_password(proxy, self.typed_password or saved)
        if not password and saved and saved != self.seen_password:
            # set after this form was shown, so nobody asked for it to be removed
            proxy, error = {**proxy, CONF_OPTION_TCP_PROXY_PASSWORD: saved}, "password_changed"
        if error:
            errors["base"] = "option_invalid"
            errors["tcp_proxy"] = error
        return {**user_input, CONF_OPTION_TCP_PROXY: proxy}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Edit selected nodes and gateway options using available node metadata."""
        errors: dict[str, str] = {}
        if CONF_OPTION_FILTER_NODES not in self.options:
            self._use_saved_nodes()
        previous_options, previous_nodes, previous_picks = self.options, self.saved_nodes, self.picked_nodes

        # runtime_data is unset on an entry that never loaded, and None after a failed setup
        runtime_data = getattr(self.config_entry, "runtime_data", None)
        if runtime_data and runtime_data.client:
            self.nodes = await runtime_data.client.async_get_all_nodes()

        if self.nodes is None:
            try:
                _, self.nodes = await validate_input_for_connection(self.hass, self.config_entry.data)
            except CannotConnectError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.warning("Unexpected exception", exc_info=True)
                errors["base"] = "unknown"

        if errors:
            return self.async_show_form(step_id="init", errors=errors)

        assert self.nodes is not None  # noqa: S101 - dereferenced below; errors is set whenever it stayed None

        all_nodes = {str(k): v.get("user", {}).get("longName") or str(k) for k, v in self.nodes.items()}

        if user_input is not None:
            selected = {int(node_id) for node_id in user_input[CONF_OPTION_FILTER_NODES]}
            picks = {node_id: el for node_id, el in previous_picks.items() if node_id in selected}
            if new_node_id := int(user_input.get(CONF_OPTION_NODE) or 0):
                picks[new_node_id] = {"id": new_node_id}
            picked = {node_id: el for node_id, pick in picks.items() if (el := _find_picked_node(pick, self.nodes))}
            kept = {k: el for k, el in previous_nodes.items() if k in selected and k not in picks}
            picked_keys = _node_keys(picks.values())
            dropped = [
                *(el for k, el in previous_nodes.items() if k not in kept and el.get("public_key") not in picked_keys),
                *(el for node_id, el in previous_picks.items() if node_id not in picks),
            ]

            add_another_node = user_input.get(CONF_OPTION_ADD_ANOTHER_NODE, False)
            if not add_another_node and not await validate_tcp_proxy_port(self.hass, self.config_entry, user_input):
                errors["base"] = "option_invalid"
                errors["tcp_proxy"] = "port_in_use"
            # after the last await, so a password saved meanwhile counts
            user_input = self._with_proxy_password(user_input, errors)
            if len(picked) < len(picks):
                errors["base"] = "invalid_node"

            sections = (
                CONF_OPTION_NOTIFY_PLATFORM,
                CONF_OPTION_WEB_CLIENT,
                CONF_OPTION_TCP_PROXY,
                CONF_OPTION_CHAT,
            )
            self.options = {**previous_options, **{key: user_input[key] for key in sections if key in user_input}}

            self._use_node_edits(previous_nodes, kept, dropped, picked)
            if self.saved_nodes.keys() != previous_nodes.keys():
                errors["base"] = "nodes_changed"

            if not errors and not add_another_node:
                return self.async_create_entry(title="", data=self.options)

        already_selected_node_ids = [el["id"] for el in self.options[CONF_OPTION_FILTER_NODES]]
        selected_nodes = {
            str(node_id): all_nodes.get(str(node_id), f"Unknown (id: {node_id})")
            for node_id in already_selected_node_ids
        }

        notify_options = (
            self.options[CONF_OPTION_NOTIFY_PLATFORM]
            if CONF_OPTION_NOTIFY_PLATFORM in self.options
            else self.config_entry.options.get(CONF_OPTION_NOTIFY_PLATFORM, {})
        )
        webclient_options = (
            self.options[CONF_OPTION_WEB_CLIENT]
            if CONF_OPTION_WEB_CLIENT in self.options
            else self.config_entry.options.get(CONF_OPTION_WEB_CLIENT, {})
        )
        tcp_proxy_options = (
            self.options[CONF_OPTION_TCP_PROXY]
            if CONF_OPTION_TCP_PROXY in self.options
            else self.config_entry.options.get(CONF_OPTION_TCP_PROXY, {})
        )
        self.seen_password = self._saved_proxy_password()
        chat_options = (
            self.options[CONF_OPTION_CHAT]
            if CONF_OPTION_CHAT in self.options
            else self.config_entry.options.get(CONF_OPTION_CHAT, {})
        )
        options_schema = vol.Schema(
            {
                vol.Required(CONF_OPTION_FILTER_NODES, default=list(selected_nodes.keys())): cv.multi_select(
                    selected_nodes
                ),
                **_build_add_node_schema(
                    self.options,
                    self.nodes,
                    node_selection_required=False,
                ).schema,
                vol.Required(CONF_OPTION_NOTIFY_PLATFORM): data_entry_flow.section(
                    _build_notify_platform_schema(notify_options), {"collapsed": True}
                ),
                vol.Required(CONF_OPTION_WEB_CLIENT): data_entry_flow.section(
                    _build_meshtastic_web_schema(webclient_options), {"collapsed": True}
                ),
                vol.Required(CONF_OPTION_TCP_PROXY): data_entry_flow.section(
                    _build_meshtastic_tcp_schema(tcp_proxy_options), {"collapsed": "tcp_proxy" not in errors}
                ),
                vol.Required(CONF_OPTION_CHAT): data_entry_flow.section(
                    _build_chat_schema(chat_options), {"collapsed": True}
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=options_schema, errors=errors)
