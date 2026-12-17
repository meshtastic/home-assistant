# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from typing import Any

from homeassistant.components import network, zeroconf
from homeassistant.core import HomeAssistant
from zeroconf.asyncio import AsyncServiceInfo

from ..const import (  # noqa: TID252
    CONF_OPTION_TCP_PROXY,
    CONF_OPTION_TCP_PROXY_ENABLE,
    CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT,
    CONF_OPTION_TCP_PROXY_PORT,
    CONF_OPTION_TCP_PROXY_PORT_DEFAULT,
    LOGGER,
    ZEROCONF_PROXY_PROPERTY,
    ZEROCONF_SERVICE_TYPE,
)
from ..data import MeshtasticConfigEntry  # noqa: TID252
from .server import MeshtasticTcpProxy

_LOGGER = LOGGER.getChild(__name__)

_servers: dict[str, MeshtasticTcpProxy] = {}
_advertisements: dict[str, AsyncServiceInfo] = {}


def _gateway_identity(entry: MeshtasticConfigEntry) -> tuple[str, dict[str, str]]:
    """Instance label and TXT properties identifying the proxied gateway."""
    gateway_node: Any = getattr(entry.runtime_data, "gateway_node", None) or {}
    user: Any = gateway_node.get("user") or {}
    node_id = user.get("id")
    if not node_id and isinstance(gateway_node.get("num"), int):
        node_id = f"!{gateway_node['num']:08x}"
    short_name = user.get("shortName")

    properties = {ZEROCONF_PROXY_PROPERTY: "1"}
    if node_id:
        properties["id"] = str(node_id)
    if short_name:
        properties["shortname"] = str(short_name)

    # The node id keeps instance names unique across gateway entries (and
    # across Home Assistant instances proxying different radios); the entry
    # id covers a gateway whose identity is not known yet. Dots would split
    # the instance name into extra DNS labels, so they cannot stay.
    label_parts = ["Meshtastic Proxy"]
    if short_name:
        label_parts.append(str(short_name))
    label_parts.append(f"({node_id or entry.entry_id[:8]})")
    label = " ".join(label_parts).replace(".", " ")
    return label, properties


async def _async_advertise_proxy(hass: HomeAssistant, entry: MeshtasticConfigEntry, port: int) -> None:
    """Advertise a running proxy over zeroconf; failure only loses discovery."""
    try:
        label, properties = _gateway_identity(entry)
        addresses = await network.async_get_announce_addresses(hass)
        info = AsyncServiceInfo(
            type_=ZEROCONF_SERVICE_TYPE,
            name=f"{label}.{ZEROCONF_SERVICE_TYPE}",
            port=port,
            parsed_addresses=addresses or None,
            properties=properties,
        )
        aiozc = await zeroconf.async_get_async_instance(hass)
        await aiozc.async_register_service(info, allow_name_change=True)
    except Exception as e:  # noqa: BLE001 - discovery must never break the proxy
        _LOGGER.warning("Failed to advertise tcp proxy over zeroconf: %s", e)
        return
    _advertisements[entry.entry_id] = info
    _LOGGER.debug("Advertising tcp proxy as %s on port %s", info.name, port)


async def _async_withdraw_proxy(hass: HomeAssistant, entry: MeshtasticConfigEntry) -> None:
    info = _advertisements.pop(entry.entry_id, None)
    if info is None:
        return
    try:
        aiozc = await zeroconf.async_get_async_instance(hass)
        await aiozc.async_unregister_service(info)
    except Exception as e:  # noqa: BLE001 - unloading must not fail on discovery
        _LOGGER.warning("Failed to withdraw tcp proxy zeroconf advertisement: %s", e)


async def async_setup_tcp_proxy(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> bool:
    tcp_proxy_config = entry.options.get(CONF_OPTION_TCP_PROXY, {})
    if tcp_proxy_config.get(CONF_OPTION_TCP_PROXY_ENABLE, CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT) is False:
        return False

    tcp_proxy_port = tcp_proxy_config.get(CONF_OPTION_TCP_PROXY_PORT, CONF_OPTION_TCP_PROXY_PORT_DEFAULT)
    server = MeshtasticTcpProxy(entry.runtime_data.client._interface, port=tcp_proxy_port)  # noqa: SLF001
    try:
        await server.start()
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Failed to start tcp proxy server: %s", e)
        return False
    _servers[entry.entry_id] = server
    await _async_advertise_proxy(hass, entry, tcp_proxy_port)

    return True


async def async_unload_tcp_proxy(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> bool:
    await _async_withdraw_proxy(hass, entry)
    server = _servers.pop(entry.entry_id, None)
    if server:
        await server.stop()
        return True

    return False
