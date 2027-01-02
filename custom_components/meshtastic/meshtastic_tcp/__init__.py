# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

import asyncio
import contextlib
import hashlib
from typing import Any

from homeassistant.components import network, zeroconf
from homeassistant.core import HomeAssistant
from zeroconf.asyncio import AsyncServiceInfo

from ..const import (  # noqa: TID252
    CONF_OPTION_TCP_PROXY,
    CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF,
    CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF_DEFAULT,
    CONF_OPTION_TCP_PROXY_ENABLE,
    CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT,
    CONF_OPTION_TCP_PROXY_PASSWORD,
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
_announcements: dict[str, asyncio.Task[None]] = {}
# entries whose proxy listener died from a terminal forwarding failure.
# Set synchronously by the failure callback, because registration may
# still be in flight then: the withdrawal it schedules finds no stored
# handle yet, so the in-flight advertisement checks this flag instead
# of leaving a record pointing at the dead listener. Cleared on setup,
# when a fresh proxy replaces the failed one.
_failed_proxies: set[str] = set()


def _entry_id_hash(entry_id: str) -> str:
    """
    Return a stable stand-in for the entry id that is safe to broadcast.

    The SRV target and the fallback instance label need a value that is
    distinct per entry, but the entry id itself is a stable Home
    Assistant-internal identifier with no reason to be on the LAN, and
    its first characters are a ULID timestamp prefix that repeats
    between hosts. A truncated hash is distinct in practice (128 bits)
    and reveals nothing about the id.
    """
    return hashlib.sha256(entry_id.encode()).hexdigest()[:32]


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
        # The apps build the display name from the shortname and id TXT
        # records, so an unmarked shortname reads exactly like the radio
        # itself (DUBM_e984 either way). Prefixing the shortname marks
        # the proxy in that display while the id stays the gateway's.
        properties["shortname"] = f"HA Proxy {short_name}"

    # The node id keeps instance names unique across gateway entries (and
    # across Home Assistant instances proxying different radios); a hash
    # of the entry id covers a gateway whose identity is not known yet,
    # without broadcasting the id itself. Dots would split the instance
    # name into extra DNS labels, so they cannot stay.
    label_parts = ["Meshtastic Proxy"]
    if short_name:
        label_parts.append(str(short_name))
    label_parts.append(f"({node_id or _entry_id_hash(entry.entry_id)[:8]})")
    label = " ".join(label_parts).replace(".", " ")
    return label, properties


async def _async_advertise_proxy(hass: HomeAssistant, entry: MeshtasticConfigEntry, port: int) -> None:
    """Advertise a running proxy over zeroconf; failure only loses discovery."""
    if entry.entry_id in _advertisements:
        # a previous record could not be withdrawn; retry before publishing
        # a new one, or its handle would be lost under the new record
        await _async_withdraw_proxy(hass, entry.entry_id)
        if entry.entry_id in _advertisements:
            _LOGGER.warning("Not advertising tcp proxy: previous zeroconf record could not be withdrawn")
            return
    try:
        label, properties = _gateway_identity(entry)
        addresses = await network.async_get_announce_addresses(hass)
        info = AsyncServiceInfo(
            type_=ZEROCONF_SERVICE_TYPE,
            name=f"{label}.{ZEROCONF_SERVICE_TYPE}",
            port=port,
            parsed_addresses=addresses or None,
            properties=properties,
            # distinct SRV target per entry: allow_name_change renames the
            # instance on collision but not the target, so two Home
            # Assistant instances proxying one gateway would otherwise
            # publish conflicting address records for the same target.
            # A hash of the entry id, not the id or a prefix of it: see
            # _entry_id_hash.
            server=f"meshtastic-proxy-{_entry_id_hash(entry.entry_id)}.local.",
        )
        aiozc = await zeroconf.async_get_async_instance(hass)
        if entry.entry_id in _failed_proxies:
            # the listener died while gathering addresses; never publish
            _LOGGER.debug("Not advertising tcp proxy: proxy failed during startup")
            return
        # registration returns the announcement task; retain the handle
        # before awaiting it, so cancellation during the announcements
        # still has a record to withdraw instead of orphaning it
        announcement = asyncio.ensure_future(await aiozc.async_register_service(info, allow_name_change=True))
        _advertisements[entry.entry_id] = info
        _announcements[entry.entry_id] = announcement
        try:
            # await it so an immediate unload cannot goodbye before the
            # broadcasts land
            await announcement
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.shield(_async_withdraw_proxy(hass, entry.entry_id))
            raise
        finally:
            if _announcements.get(entry.entry_id) is announcement:
                del _announcements[entry.entry_id]
    except Exception as e:  # noqa: BLE001 - discovery must never break the proxy
        _LOGGER.warning("Failed to advertise tcp proxy over zeroconf: %s", e)
        return
    if entry.entry_id in _failed_proxies:
        # the listener died while registration was in flight, so the
        # withdrawal the failure scheduled found no handle and returned;
        # withdraw the record just published instead of leaving it
        # directing clients at a dead endpoint. The handle stays stored
        # if withdrawal fails, so a later unload or setup can retry.
        _LOGGER.debug("Withdrawing tcp proxy advertisement: proxy failed during registration")
        await _async_withdraw_proxy(hass, entry.entry_id)
        return
    _LOGGER.debug("Advertising tcp proxy as %s on port %s", info.name, port)


async def _async_withdraw_proxy(hass: HomeAssistant, entry_id: str) -> None:
    info = _advertisements.get(entry_id)
    if info is None:
        return
    announcement = _announcements.get(entry_id)
    if announcement is not None and not announcement.done():
        # Serialize with pending announcements: a goodbye sent while the
        # announcement broadcasts are still in flight can be followed by
        # a late positive-TTL record re-advertising a dead listener.
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.shield(announcement)
    try:
        aiozc = await zeroconf.async_get_async_instance(hass)
        # unregistration returns the goodbye task; await it so withdrawal
        # is acknowledged before the handle is dropped
        await (await aiozc.async_unregister_service(info))
    except Exception as e:  # noqa: BLE001 - unloading must not fail on discovery
        # keep the handle so a later unload or setup can retry removal
        _LOGGER.warning("Failed to withdraw tcp proxy zeroconf advertisement: %s", e)
        return
    if _advertisements.get(entry_id) is info:
        del _advertisements[entry_id]


async def async_setup_tcp_proxy(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> bool:
    tcp_proxy_config = entry.options.get(CONF_OPTION_TCP_PROXY, {})
    advertise = tcp_proxy_config.get(
        CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF,
        CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF_DEFAULT,
    )
    if tcp_proxy_config.get(CONF_OPTION_TCP_PROXY_ENABLE, CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT) is False:
        # A record whose withdrawal failed on unload is still out there
        # pointing at this entry's old port. Setup runs on every reload,
        # including the one that turned the proxy off, so retry the
        # goodbye here instead of leaving the stale record until a
        # successor happens to take the port or Home Assistant restarts.
        if entry.entry_id in _advertisements:
            await _async_withdraw_proxy(hass, entry.entry_id)
        return False

    # A stored 0 predates cv.port validation in the config flow, and the
    # server already treats 0 as the default port. Normalize here, the
    # one place the stored port is read for setup, so the listener, the
    # stale-record checks and the advertisement all name the same port
    # instead of advertising port 0 while listening on the default.
    tcp_proxy_port = tcp_proxy_config.get(CONF_OPTION_TCP_PROXY_PORT) or CONF_OPTION_TCP_PROXY_PORT_DEFAULT

    if not advertise and entry.entry_id in _advertisements:
        # Same stale record, advertising now off: retry the withdrawal
        # before binding. While it stands on this port, starting the
        # proxy would make the advertisement live again with the toggle
        # off, so refuse the port until the goodbye lands, as with a
        # successor below. On a different port it cannot revive this
        # listener, and the handle stays for the next retry.
        await _async_withdraw_proxy(hass, entry.entry_id)
        stale = _advertisements.get(entry.entry_id)
        if stale is not None and stale.port == tcp_proxy_port:
            _LOGGER.warning(
                "Not starting tcp proxy on port %s: its previous zeroconf record "
                "could not be withdrawn and advertising is off",
                tcp_proxy_port,
            )
            return False

    # A previous gateway's record that could not be withdrawn still
    # advertises its identity on this port; binding it for another
    # gateway would let a client following that listing reach (and
    # command) the successor. Retry the withdrawal, and refuse the
    # port while the stale record stands.
    for other_id, info in list(_advertisements.items()):
        if (
            other_id == entry.entry_id
            or (other_id in _servers and other_id not in _failed_proxies)
            or info.port != tcp_proxy_port
        ):
            continue
        await _async_withdraw_proxy(hass, other_id)
        if other_id in _advertisements:
            _LOGGER.warning(
                "Not starting tcp proxy on port %s: a previous gateway's zeroconf "
                "record for that port could not be withdrawn",
                tcp_proxy_port,
            )
            return False

    # a fresh proxy replaces any failed one from a previous setup
    _failed_proxies.discard(entry.entry_id)

    def _on_proxy_failure() -> None:
        # terminal forwarding failure closed the listener; withdraw the
        # discovery record instead of directing clients at a dead
        # endpoint. Mark the failure synchronously first: registration
        # may still be in flight, and the scheduled withdrawal would
        # find no stored handle yet.
        _failed_proxies.add(entry.entry_id)
        hass.async_create_task(_async_withdraw_proxy(hass, entry.entry_id))

    interface = entry.runtime_data.client._interface  # noqa: SLF001
    server = MeshtasticTcpProxy(
        interface,
        port=tcp_proxy_port,
        on_failure=_on_proxy_failure,
        password=tcp_proxy_config.get(CONF_OPTION_TCP_PROXY_PASSWORD),
    )
    try:
        await server.start()
    except Exception as e:  # noqa: BLE001
        _LOGGER.warning("Failed to start tcp proxy server: %s", e)
        return False
    except BaseException:
        # cancelled after binding: a failed setup never runs unload, so
        # release the port here or a same-port retry cannot bind
        with contextlib.suppress(Exception):
            await asyncio.shield(server.stop())
        raise
    _servers[entry.entry_id] = server
    # Advertising is opt-in, off by default: the proxy has no password by default,
    # and released versions of this integration do not check the ha_proxy
    # marker, so other Home Assistant installs would offer an advertised
    # proxy as a new gateway. Only advertise when explicitly enabled.
    if advertise:
        try:
            await _async_advertise_proxy(hass, entry, tcp_proxy_port)
        except BaseException:
            # cancellation while gathering announcement addresses bypasses
            # the discovery error handler; withdraw and stop the bound
            # listener, shielded so the cleanup itself completes
            with contextlib.suppress(Exception):
                await asyncio.shield(async_unload_tcp_proxy(hass, entry))
            raise

    return True


async def async_unload_tcp_proxy(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> bool:
    server = None
    try:
        await _async_withdraw_proxy(hass, entry.entry_id)
    finally:
        # cancellation during the goodbye must not leave the listener bound
        server = _servers.pop(entry.entry_id, None)
        if server:
            await asyncio.shield(server.stop())
    return server is not None
