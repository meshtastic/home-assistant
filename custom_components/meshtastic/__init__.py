# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

"""
Custom integration to integrate Meshtastic with Home Assistant.

For more details about this integration, please refer to
https://github.com/meshtastic/home-assistant
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
from collections import defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_HOST,
    CONF_PORT,
    Platform,
)
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceConnectionCollisionError
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.typing import ConfigType, Undefined
from homeassistant.loader import async_get_loaded_integration

from . import frontend, meshtastic_web, services
from .aiomeshtastic.interface import ConnectionState
from .api import (
    MeshtasticApiClient,
    MeshtasticApiClientError,
    MeshtasticApiClientIdentityError,
)
from .chat import (
    MeshtasticChat,
    all_chats_require_admin,
    any_chat_loaded,
    async_setup_chat,
    async_unload_chat,
    chat_enabled,
)
from .const import (
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_CONNECTION_TYPE,
    CONF_GATEWAY_NODE_NUM,
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_NODES,
    CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT,
    CONF_OPTION_WEB_CLIENT,
    CONF_OPTION_WEB_CLIENT_ENABLE,
    CONF_OPTION_WEB_CLIENT_ENABLE_DEFAULT,
    CURRENT_CONFIG_VERSION_MAJOR,
    CURRENT_CONFIG_VERSION_MINOR,
    DOMAIN,
    LOGGER,
    ConfigOptionNotifyPlatformNodes,
    ConnectionType,
)
from .coordinator import MeshtasticDataUpdateCoordinator
from .data import (
    DATA_COMPONENT,
    DATA_WEB_PANEL_LOADED,
    DATA_WEB_ROUTES_REGISTERED,
    MeshtasticConfigEntry,
    MeshtasticData,
)
from .entity import MeshtasticDeviceClass, MeshtasticEntity
from .helpers import fetch_meshtastic_hardware_names
from .logbook import async_setup_message_logger
from .meshtastic_tcp import async_setup_tcp_proxy, async_unload_tcp_proxy
from .renumber import (
    async_load_notify_node_keys,
    async_remove_notify_node_keys,
    async_save_notify_node_keys,
    canonical_node_num,
    find_renumbered_nodes,
    gateway_entity_nums,
    gateway_evidence_conflicted,
    known_gateway_node_num,
    node_public_key,
    notify_node_num,
    rewrite_unique_id,
    stale_renumbered_nums,
    stored_gateway_node_num,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, MutableMapping

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceRegistry
    from homeassistant.helpers.entity_registry import EntityRegistry, RegistryEntry

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.DEVICE_TRACKER, Platform.NOTIFY]

ENTITY_ID_FORMAT = DOMAIN + ".{}"
PLATFORM_SCHEMA = cv.PLATFORM_SCHEMA
PLATFORM_SCHEMA_BASE = cv.PLATFORM_SCHEMA_BASE
SCAN_INTERVAL = dt.timedelta(hours=1)


_remove_listeners: MutableMapping[str, list[Callable[[], None]]] = defaultdict(list)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    component = hass.data[DATA_COMPONENT] = EntityComponent[MeshtasticEntity](LOGGER, DOMAIN, hass, SCAN_INTERVAL)

    await component.async_setup(config)
    await services.async_setup_services(hass)

    return True


async def async_setup_meshtastic_web(hass: HomeAssistant) -> bool:
    if hass.data.get(DATA_WEB_PANEL_LOADED, False):
        return True

    try:
        # routes cannot be removed from the HTTP server, so they are registered once and stay
        if not hass.data.get(DATA_WEB_ROUTES_REGISTERED, False):
            hass.data[DATA_WEB_ROUTES_REGISTERED] = await meshtastic_web.async_setup(hass)
        await frontend.async_register_frontend(hass)
        hass.data[DATA_WEB_PANEL_LOADED] = True
    except Exception:  # noqa: BLE001
        LOGGER.warning("Failed to setup frontend", exc_info=True)
        return False
    else:
        return True


async def async_unload_meshtastic_web(hass: HomeAssistant) -> bool:
    if not hass.data.get(DATA_WEB_PANEL_LOADED, False):
        return True

    try:
        await frontend.async_unregister_frontend(hass)
        hass.data[DATA_WEB_PANEL_LOADED] = False
    except Exception:  # noqa: BLE001
        LOGGER.warning("Failed to unload frontend", exc_info=True)
        return False
    else:
        return True


def _is_known_gateway(
    known_num: int | None,
    saved_key: str | None,
    gateway_node: Mapping[str, Any],
    *,
    evidence_conflicted: bool = False,
) -> bool:
    # The key outranks the number, so a same-key renumber is the same gateway.
    # A gateway reporting no key falls back to the known number. With no saved
    # identity at all (first setup), or no known number to compare a keyless
    # gateway against, there is nothing to refuse it on, unless the persisted
    # evidence conflicts between two numbers and proves neither: a keyless
    # gateway at either is then refused, and only a key matching the saved
    # key proves the gateway. An exchange that never identified the gateway
    # satisfies no expected identity.
    if gateway_node.get("num") is None:
        return known_num is None and not saved_key and not evidence_conflicted
    connected_key = node_public_key(gateway_node)
    if connected_key and saved_key:
        return connected_key == saved_key
    if connected_key:
        return True
    if known_num is None:
        return not evidence_conflicted
    return gateway_node.get("num") == known_num


class _PersistedGatewayIdentity:
    """
    Persist a gateway identity the live client proved after setup.

    An entry with a known number but no saved key (a serial entry whose
    gateway first reported no key, say) learns the key when the gateway
    reconnects keyed at that number, and a same-key renumber on reconnect
    moves the client's known number. Persisting both with the entry is
    what makes a reload judge by the same identity the live client
    enforced, instead of forgetting it and attaching a replacement, or
    refusing the renumbered gateway when it later reports no key. The
    number is stored with the entry independently of its unique id,
    which another entry may own, and a pin landing while setup is still
    running moves the runtime proven number and gateway snapshot with
    it, so the entity platform creates the gateway entities at the
    number the gateway actually renumbered to instead of comparing the
    current radio against setup's stale proof and adding none, and
    reconfigure judges a keyless gateway against the number the pin
    confirmed instead of the snapshot setup captured. Pins are also
    tracked independently of setup's own verdict: a pin landing while
    the renumber follow is awaiting its stores is a newer verified
    connection generation than the snapshot that follow started from,
    so setup retries the follow from the pinned gateway instead of
    committing registry changes for the stale one, or finishing with
    no proof when the pin proved the original gateway after an
    unproven load. The update must not reload the entry it was learned
    under, so the reload listener below skips exactly the updates this
    class makes; any other update still reloads as before.
    """

    def __init__(self, hass: HomeAssistant, entry: MeshtasticConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._reload_suppressions = 0
        self._pinned_identity: tuple[int, str | None] | None = None
        self._pin_count = 0

    @property
    def pin_count(self) -> int:
        """How many distinct proven pins have landed; setup retries when this moves under it."""
        return self._pin_count

    def persist(self, node_num: int, public_key: str | None) -> None:
        # the number the persisted identity names, where it names one: the
        # stored confirmed number, or a numeric unique id from before it
        # was stored. A legacy entry with neither has no contrary number
        # here; its known number is preserved in storage when a heuristic
        # renumber moves its gateway entities, before they can prove an
        # arrival on a later load
        identity_num = stored_gateway_node_num(self._entry)
        if identity_num is None and self._entry.unique_id is not None and self._entry.unique_id.isdigit():
            identity_num = int(self._entry.unique_id)
        if (
            public_key
            and not self._entry.data.get(CONF_GATEWAY_PUBLIC_KEY)
            and identity_num is not None
            and identity_num != node_num
            and canonical_node_num(public_key) == node_num
        ):
            # the client proved this pin by number alone, but the number is
            # only the one the arriving key derives and the persisted
            # identity still names another: a canonical renumber followed
            # on the heuristic must not become durable identity on a later
            # load either, or the original gateway is refused when it returns
            return
        saved_key = self._entry.data.get(CONF_GATEWAY_PUBLIC_KEY)
        if public_key and saved_key and saved_key != public_key:
            # a different key is already saved; a learned identity never
            # overwrites the entry's persisted key
            LOGGER.warning("Gateway key learned after setup does not match the saved key; not persisting it")
            return
        # the pin is proven, so setup steps still to run (device setup,
        # the gateway entity platform) judge the current radio against
        # it, not against the number setup proved before the renumber.
        # The same pin reported again is not a newer generation, so it
        # does not make setup retry a follow that already judged it
        if (node_num, public_key) != self._pinned_identity:
            self._pinned_identity = (node_num, public_key)
            self._pin_count += 1
        runtime_data = getattr(self._entry, "runtime_data", None)
        if runtime_data is not None:
            runtime_data.proven_gateway_num = node_num
            runtime_data.gateway_node = self._pinned_gateway_snapshot(runtime_data.gateway_node, node_num, public_key)
        updates: dict[str, Any] = {}
        data_updates: dict[str, Any] = {}
        if public_key and saved_key != public_key:
            data_updates[CONF_GATEWAY_PUBLIC_KEY] = public_key
        if stored_gateway_node_num(self._entry) != node_num:
            # stored even when the unique id cannot move to it, so a
            # keyless reload is judged against the confirmed number
            data_updates[CONF_GATEWAY_NODE_NUM] = node_num
        if data_updates:
            updates["data"] = {**self._entry.data, **data_updates}
        if self._entry.unique_id != str(node_num):
            if any(
                other.entry_id != self._entry.entry_id and other.unique_id == str(node_num)
                for other in self._hass.config_entries.async_entries(DOMAIN, include_ignore=True, include_disabled=True)
            ):
                LOGGER.warning(
                    "Gateway node %s already belongs to another entry; not persisting it as this entry's unique id",
                    node_num,
                )
            else:
                updates["unique_id"] = str(node_num)
        if not updates:
            return
        self._reload_suppressions += 1
        self._hass.config_entries.async_update_entry(self._entry, **updates)

    @staticmethod
    def _pinned_gateway_snapshot(
        old_node: Mapping[str, Any], node_num: int, public_key: str | None
    ) -> Mapping[str, Any]:
        # the gateway snapshot setup captured is stale after a renumber:
        # move it with the pin, or consumers reading the gateway number
        # from it (reconfigure's known identity, the gateway flag on node
        # entities, chat) keep judging by the retired number. The
        # snapshot's metadata only carries over when it is the same
        # radio's (same number, or the pinned key); a pin proving the
        # original gateway after an unproven load replaces the arrival's
        # snapshot with only the facts the pin proved, instead of
        # relabelling the arrival
        same_radio = old_node.get("num") == node_num or (
            public_key is not None and node_public_key(old_node) == public_key
        )
        user: dict[str, Any] = {**(old_node.get("user") or {})} if same_radio else {}
        user["id"] = f"!{node_num:08x}"
        if public_key:
            user["publicKey"] = public_key
        return {**old_node, "num": node_num, "user": user} if same_radio else {"num": node_num, "user": user}

    def clear_reload_suppression(self) -> None:
        # updates made before the reload listener is registered fired no
        # listener, so their suppression must not swallow a later update
        self._reload_suppressions = 0

    async def async_reload_entry(self, hass: HomeAssistant, entry: MeshtasticConfigEntry) -> None:
        if self._reload_suppressions:
            self._reload_suppressions -= 1
            return
        await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> bool:
    coordinator = MeshtasticDataUpdateCoordinator(hass=hass, config_entry=entry)

    # the saved identity is enforced by the client on every connection it
    # activates, not just compared once here: a reconnect to a different
    # radio at the same endpoint is refused before it can publish. The known
    # node number goes along so a replacement reporting no public key is
    # still judged, by number, instead of loading under this entry. The
    # number is derived from every persisted trace of the gateway (unique
    # id, gateway entities, device), so a legacy or stale unique id does
    # not leave the entry with no number, or the wrong one, to judge by.
    # Gateway entities at two numbers with nothing resolving them know no
    # number and prove neither, so the conflict goes along too: a keyless
    # gateway at either number is refused instead of becoming the identity
    known_num = known_gateway_node_num(hass, entry)
    entity_nums = gateway_entity_nums(
        entry.entry_id,
        (e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)),
    )
    evidence_conflicted = gateway_evidence_conflicted(entity_nums, known_num)
    persisted_identity = _PersistedGatewayIdentity(hass, entry)
    client = MeshtasticApiClient(
        entry.data,
        hass=hass,
        config_entry_id=entry.entry_id,
        expected_gateway_public_key=entry.data.get(CONF_GATEWAY_PUBLIC_KEY),
        expected_gateway_node_num=known_num,
        gateway_identity_conflicted=evidence_conflicted,
        on_gateway_identity_pinned=persisted_identity.persist,
        # Mesh Chat and the message logger subscribe late in setup, so events that
        # name the gateway are held until then: a startup message still reaches them
        hold_events_until_released=True,
    )

    try:
        await client.connect()
    except MeshtasticApiClientIdentityError as e:
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="different_gateway") from e
    except Exception as e:
        raise ConfigEntryNotReady from e

    try:
        await _async_setup_connected_entry(
            hass,
            entry,
            client,
            coordinator,
            known_num,
            persisted_identity,
            evidence_conflicted=evidence_conflicted,
        )
    except BaseException as e:
        # unload never runs for a failed setup, and many radios accept only one API connection;
        # the options flow must not pick up the stopped client either
        entry.runtime_data = None  # type: ignore[assignment]  # cleared so the options flow skips the stopped client
        # unload never runs either, so a proxy bound before the failure
        # (or its advertisement) must not outlive the attempt: the old
        # listener would hold the port against the retry
        with contextlib.suppress(Exception):
            await async_unload_tcp_proxy(hass, entry)
        # a chat registered before the failure (the final identity check sits
        # after chat setup) must not keep answering for a failed entry either
        with contextlib.suppress(Exception):
            await async_unload_meshtastic_chat(hass, entry)
        with contextlib.suppress(Exception):
            await client.disconnect()
        # platforms forwarded before the failure must not stay live either:
        # their entities would keep answering for a failed entry, and a
        # retry would forward onto the still-registered platforms
        with contextlib.suppress(Exception):
            await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        # gateway handlers and listeners registered before the failure must not
        # outlive it either: they would keep answering on the stopped client
        with contextlib.suppress(Exception):
            await services.async_unregister_gateway(entry)
        for remove_listener in _remove_listeners.pop(entry.entry_id, []):
            with contextlib.suppress(Exception):
                remove_listener()
        # a retry must not find the entity platform of the failed attempt still registered
        with contextlib.suppress(ValueError):
            await hass.data[DATA_COMPONENT].async_unload_entry(entry)
        # a refusal can also surface wrapped as a retryable error (the
        # coordinator's first refresh converts client errors); it is not retryable
        if isinstance(e, MeshtasticApiClientIdentityError) or client.identity_refused:
            raise ConfigEntryError(translation_domain=DOMAIN, translation_key="different_gateway") from e
        # the radio stopped answering mid-setup (a reboot, a slow node DB): retry, as a failed connect does
        if isinstance(e, MeshtasticApiClientError):
            raise ConfigEntryNotReady from e
        raise

    return True


async def _async_setup_connected_entry(  # noqa: PLR0913
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    client: MeshtasticApiClient,
    coordinator: MeshtasticDataUpdateCoordinator,
    known_num: int | None,
    persisted_identity: _PersistedGatewayIdentity,
    *,
    evidence_conflicted: bool = False,
) -> None:
    # a proven pin landing while this snapshot is read, or while the
    # renumber follow awaits its stores, is a newer verified generation
    # than the snapshot: the follow retries from the pinned gateway, so
    # its registry changes and proof describe the same connection
    pin_count = persisted_identity.pin_count
    gateway_node = await client.async_get_own_node()
    if not _is_known_gateway(
        known_num,
        entry.data.get(CONF_GATEWAY_PUBLIC_KEY),
        gateway_node,
        evidence_conflicted=evidence_conflicted,
    ):
        # The endpoint now serves a different radio than the one this entry was confirmed
        # for; attaching it would overwrite the saved identity and follow the replacement.
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="different_gateway")
    (
        keep_device_nums,
        keep_evidence_device_nums,
        proven_gateway_num,
        gateway_node,
    ) = await _async_follow_renumbered_nodes(hass, entry, client, gateway_node, persisted_identity, pin_count)
    _raise_if_gateway_identity_refused(client)
    if proven_gateway_num is not None:
        # a proven reconnect pin landing after the follow's verdict but
        # before the runtime data exists moved the client's expected
        # number past the captured proof, and the pin callback had no
        # runtime proven number to move yet: adopt the client's pin, or
        # device and entity setup judge the renumbered radio against
        # the stale number and create nothing for it. The follow
        # confirmed a proven identity with the client, so its expected
        # number is that proof or a newer proven pin, never an unproven
        # arrival
        pinned_num, _pinned_key = client.expected_gateway_identity
        if pinned_num is not None:
            proven_gateway_num = pinned_num
    entry.runtime_data = MeshtasticData(
        client=client,
        integration=async_get_loaded_integration(hass, entry.domain),
        coordinator=coordinator,
        gateway_node=gateway_node,
        proven_gateway_num=proven_gateway_num,
    )

    entry.async_on_unload(client.add_connection_state_listener(coordinator.async_connection_state_changed))
    if client.connection_state != ConnectionState.CONNECTED:
        coordinator.async_connection_state_changed(client.connection_state)

    if entry.state == ConfigEntryState.SETUP_IN_PROGRESS:
        await coordinator.async_config_entry_first_refresh()
    _raise_if_gateway_identity_refused(client)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    persisted_identity.clear_reload_suppression()
    entry.async_on_unload(entry.add_update_listener(persisted_identity.async_reload_entry))

    await _setup_meshtastic_devices(
        hass,
        entry,
        client,
        keep_device_nums,
        keep_evidence_device_nums=keep_evidence_device_nums,
    )
    # the devices exist first, so the platform's entities attach to them
    await hass.data[DATA_COMPONENT].async_setup_entry(entry)

    _raise_if_gateway_identity_refused(client)
    await services.async_register_gateway(hass, entry)

    # listeners
    cancel_message_logger = await async_setup_message_logger(hass, entry)
    _remove_listeners[entry.entry_id].append(cancel_message_logger)

    if entry.options.get(CONF_OPTION_WEB_CLIENT, {}).get(
        CONF_OPTION_WEB_CLIENT_ENABLE, CONF_OPTION_WEB_CLIENT_ENABLE_DEFAULT
    ):
        await async_setup_meshtastic_web(hass)

    # Always, not only when the proxy is enabled: setup is also where a
    # zeroconf record whose withdrawal failed gets retried, including on
    # the reload that turned the proxy or advertising off.
    await async_setup_tcp_proxy(hass, entry)

    if chat_enabled(entry):
        await async_setup_meshtastic_chat(hass, entry)

    # last, with no await after it: a refusal during any setup step above
    # fails the entry instead of registering the replacement as this gateway
    _raise_if_gateway_identity_refused(client)
    # every consumer of the gateway events (the message logger, Mesh Chat and the
    # platforms) is subscribed from here on: release the startup packets held for them
    client.release_startup_events()


def _raise_if_gateway_identity_refused(client: MeshtasticApiClient) -> None:
    if client.identity_refused:
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="different_gateway")


def _rewrite_renumbered_unique_ids(  # noqa: PLR0913
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    entries: list[RegistryEntry],
    entity_registry: EntityRegistry,
    followed: Mapping[int, int],
    gateway_refused: Mapping[int, int],
    owned_notify_nums: set[int],
) -> set[int]:
    """Rewrite renumbered unique ids; return the old numbers whose notify entity actually moved."""
    moved_notify_nums: set[int] = set()
    if not followed and not gateway_refused:
        return moved_notify_nums
    node_unique_ids = {f"meshtastic_node_{old}": f"meshtastic_node_{new}" for old, new in followed.items()}
    gateway_prefixes = tuple(
        f"{entry.entry_id}_{cls}_{old}" for cls in MeshtasticDeviceClass for old in gateway_refused
    )
    candidates = {
        e.entity_id: e
        for e in list(entries)
        + [e for e in entity_registry.entities.values() if e.platform == DOMAIN and e.unique_id in node_unique_ids]
    }
    for registry_entry in candidates.values():
        unique_id = registry_entry.unique_id
        notify_num = notify_node_num(unique_id)
        if notify_num is not None and unique_id in node_unique_ids and notify_num not in owned_notify_nums:
            # another gateway's notify entity is never moved by this entry
            continue
        if unique_id in node_unique_ids:
            new_unique_id = node_unique_ids[unique_id]
        elif any(unique_id == prefix or unique_id.startswith(f"{prefix}_") for prefix in gateway_prefixes):
            new_unique_id = rewrite_unique_id(unique_id, gateway_refused)
        else:
            new_unique_id = rewrite_unique_id(unique_id, followed)
        if new_unique_id == unique_id or entity_registry.async_get_entity_id(
            registry_entry.domain, registry_entry.platform, new_unique_id
        ):
            continue
        entity_registry.async_update_entity(registry_entry.entity_id, new_unique_id=new_unique_id)
        if notify_num is not None and unique_id in node_unique_ids:
            moved_notify_nums.add(notify_num)
            # the entity may still be live from before this setup; retarget it now
            # instead of leaving it sending to the old number until it is re-added
            _retarget_live_notify_entity(hass, registry_entry.entity_id, followed[notify_num])
    return moved_notify_nums


def _notify_entities_by_num(
    hass: HomeAssistant, entry: MeshtasticConfigEntry
) -> tuple[dict[int, er.RegistryEntry], set[int]]:
    """
    Return the global notify entities by node number, and the numbers this entry may move.

    A notify entity belongs to the entry that created it. Another entry may only move it when
    that entry is gone: two gateways can hold different peers at the same number, and one
    gateway's evidence must not retarget the other's entity. A peer shared by two gateways is
    a known gap; its notify entity is not followed across gateways.
    """
    entity_registry = er.async_get(hass)
    by_num = {
        num: e
        for e in entity_registry.entities.values()
        if e.platform == DOMAIN and (num := notify_node_num(e.unique_id)) is not None
    }
    owned = {
        num
        for num, e in by_num.items()
        if e.config_entry_id in (None, entry.entry_id) or hass.config_entries.async_get_entry(e.config_entry_id) is None
    }
    return by_num, owned


async def _async_follow_renumbered_nodes(  # noqa: PLR0913
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    client: MeshtasticApiClient,
    gateway_node: Mapping[str, Any],
    persisted_identity: _PersistedGatewayIdentity,
    pin_count: int,
) -> tuple[set[int], set[int], int | None, Mapping[str, Any]]:
    """
    Move devices and entities to renumbered node numbers.

    Returns the device numbers device setup must keep, the numbers whose
    devices carry gateway identity evidence an unproven load must not
    remove, the gateway number setup proved (None for an unproven
    load), which gates gateway entity and device creation on that load,
    and the gateway snapshot that verdict was judged from. A proven pin
    landing while an attempt awaits (the node DB, the notify-key store,
    or its save at the end) is a newer verified generation than that
    attempt's snapshot: the attempt is retried from the pinned gateway
    instead of committing registry changes for the stale one, or
    returning no proof when the pin proved the original gateway after
    an unproven load and the gateway platform would then omit its
    entities until another setup.
    """
    while True:
        (
            keep_device_nums,
            keep_evidence_device_nums,
            proven_gateway_num,
            gateway_node,
            retry,
        ) = await _async_follow_renumbered_nodes_once(hass, entry, client, gateway_node, persisted_identity, pin_count)
        if not retry:
            return keep_device_nums, keep_evidence_device_nums, proven_gateway_num, gateway_node
        # the baseline for the next attempt is taken before the fresh
        # snapshot is read, so a pin landing during that read is caught
        # by the attempt's own check instead of being judged as its
        # starting generation
        pin_count = persisted_identity.pin_count
        gateway_node = await client.async_get_own_node()


async def _async_follow_renumbered_nodes_once(  # noqa: C901, PLR0912, PLR0913, PLR0915
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    client: MeshtasticApiClient,
    gateway_node: Mapping[str, Any],
    persisted_identity: _PersistedGatewayIdentity,
    pin_count: int,
) -> tuple[set[int], set[int], int | None, Mapping[str, Any], bool]:
    """One renumber-follow attempt; the last value asks the caller to retry on a newer pin."""
    # the gateway snapshot was read before this ran; if a reconnect proves
    # a newer identity while setup awaits below, the snapshot is stale and
    # must not be persisted or confirmed over the newer pin
    identity_version = client.gateway_identity_version
    nodes = await client.async_get_all_nodes()
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    entries = er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    filter_nodes = entry.options.get(CONF_OPTION_FILTER_NODES, [])
    selected_nums = {el["id"] for el in filter_nodes}

    # notify entities are global and default to every node, selected or not, so their nodes are
    # followed too: by the key kept for them, or, for entities from before keys were kept, by the
    # old node DB entry the radio may still hold. Only this entry's own notify entities start
    # a follow here; another gateway's entity is never moved by this entry
    stored_notify_keys = await async_load_notify_node_keys(hass, entry.entry_id)
    if persisted_identity.pin_count != pin_count:
        # a proven pin landed while this attempt awaited, before anything
        # was committed: retry from the pinned gateway, or the registry
        # rewrite below moves devices and entities for the stale snapshot
        # and the newer pin is adopted for entry data alone
        return set(), set(), None, gateway_node, True
    notify_by_num, owned_notify_nums = _notify_entities_by_num(hass, entry)
    known_keys: dict[int, str | None] = {el["id"]: el.get("public_key") for el in filter_nodes}
    for num, key in stored_notify_keys.items():
        # a node selected without a stored filter key still has its saved notify key; a saved
        # key for another gateway's notify entity is not this entry's evidence, though
        if known_keys.get(num) is None and (
            num in selected_nums or num in owned_notify_nums or num not in notify_by_num
        ):
            known_keys[num] = key
    for num in owned_notify_nums:
        known_keys.setdefault(num, None)

    renumbered = find_renumbered_nodes(known_keys, nodes)

    # the gateway is this entry's own connection, so continuity holds whatever its key does
    gateway_num = gateway_node.get("num")
    # the gateway's own entities carry the number it reported at the last
    # setup; with none yet (a renumber between validation and the first
    # setup, or gateway entities deleted since), the known number derived
    # from the unique id, device or selected nodes is the old number a
    # renumber is judged from, so the follow does not depend on entities
    # already existing
    entity_nums = gateway_entity_nums(entry.entry_id, (e.unique_id for e in entries))
    known_num = known_gateway_node_num(hass, entry)
    if len(entity_nums) == 1:
        old_gateway_num: int | None = next(iter(entity_nums))
    elif known_num is not None and (not entity_nums or known_num in entity_nums):
        old_gateway_num = known_num
    else:
        old_gateway_num = None
    gateway_renumber_proven = False
    gateway_renumber_heuristic = False
    if old_gateway_num is not None:
        is_renumber, gateway_renumber_proven = _is_gateway_renumber(
            old_gateway_num, gateway_node, filter_nodes, nodes, entry.data.get(CONF_GATEWAY_PUBLIC_KEY)
        )
        gateway_renumber_heuristic = is_renumber and not gateway_renumber_proven
        if is_renumber:
            renumbered[old_gateway_num] = gateway_node["num"]

    # a renumber onto a number that already has a device in this entry is not merged: entities
    # and the stored filter id stay on the old number with its device, instead of pointing at
    # the new one while the old device is left behind (the entry still follows the gateway)
    followed: dict[int, int] = {}
    keep_device_nums: set[int] = set()
    for old_num, new_num in renumbered.items():
        device = device_registry.async_get_device_by_identifier((DOMAIN, str(old_num)), entry.entry_id)
        # an occupied destination is refused even when the old device is absent: an unselected
        # node can hold only a notify entity and its saved key, and following it would rewrite
        # that entity while device setup removes the destination device as unselected. A
        # selected node or the gateway with a device already at its new number is the same
        # node's device, though, and its follow stays coherent
        if device_registry.async_get_device_by_identifier((DOMAIN, str(new_num)), entry.entry_id) is not None and (
            device is not None or (old_num not in selected_nums and old_num != old_gateway_num)
        ):
            LOGGER.warning("Node %s renumbered to %s, which already has a device; not merging", old_num, new_num)
            # neither device is merged or removed: device setup would otherwise drop the new
            # number's device as unselected, since the filter still holds the old number
            keep_device_nums.update({old_num, new_num})
            continue
        if device is not None:
            device_registry.async_update_device(device.id, new_identifiers={(DOMAIN, str(new_num))})
        followed[old_num] = new_num
        LOGGER.info("Node %s renumbered to %s, moved its device and entities", old_num, new_num)

    # the entry follows the gateway's number even when its device move is refused, so the
    # gateway, channel and messages entities follow too; node entities stay where they are
    gateway_refused = (
        {old_gateway_num: renumbered[old_gateway_num]}
        if old_gateway_num is not None and old_gateway_num in renumbered and old_gateway_num not in followed
        else {}
    )
    moved_notify_nums = _rewrite_renumbered_unique_ids(
        hass, entry, entries, entity_registry, followed, gateway_refused, owned_notify_nums
    )
    # keep each selected node's key so a later renumber is followed even after the radio forgets the old entry
    new_filter_nodes = []
    for el in filter_nodes:
        num = followed.get(el["id"], el["id"])
        detected = renumbered.get(el["id"])
        if detected is not None and el["id"] not in followed:
            # refused: keep the detected node's key, not the key of whatever radio now
            # sits at the old number, or the refusal cannot be found again on reload
            selected_key: str | None = node_public_key(nodes.get(detected)) or el.get("public_key")
        else:
            selected_key = (
                node_public_key(nodes.get(num))
                or node_public_key(nodes.get(renumbered.get(el["id"], el["id"])))
                or el.get("public_key")
            )
        new_filter_nodes.append({**el, "id": num} | ({"public_key": selected_key} if selected_key else {}))

    updates: dict[str, Any] = {}
    if new_filter_nodes != filter_nodes:
        updates["options"] = {**entry.options, CONF_OPTION_FILTER_NODES: new_filter_nodes}
    # Repair the persisted identity on an accepted setup, so the known
    # number is never absent or stale forever: a legacy unique id (an
    # endpoint, or none) is backfilled from the gateway the evidence
    # already pointed at, a proven renumber is followed even when the
    # unique id was not the old number, and a first gateway with no saved
    # identity at all becomes the persisted one. A gateway the evidence
    # does not tie to this entry (another radio behind the connection,
    # accepted only because no key was saved to refuse it on) repairs
    # nothing: its number must not become this entry's identity. Gateway
    # entities at two numbers tie the gateway to neither, so membership
    # proves identity only when a single entity number stands, and the
    # first-gateway branch never fires while the evidence conflicts: the
    # first arrival must not become the persisted identity and lock the
    # gateway at the other number out. A key matching the saved key still
    # proves the gateway and repairs the entry. A keyless gateway with a
    # saved key but no known number is proven too, while the evidence does
    # not conflict: the saved key already refuses a keyed replacement, so
    # pinning the first number observed (unique id and gateway entities)
    # is what refuses a later keyless swap, even where an orphan
    # via-device-less peer device leaves the device fallback unable to
    # resolve the number on its own. A renumber followed only on the
    # canonical-number heuristic, with no old key to match, proves
    # nothing here either: its key and number are not persisted and the
    # client is not confirmed to it, so the original gateway is not
    # refused when it returns. The move itself still rewrites the
    # gateway entities to the arrival's number, though, so the number
    # that was known before the move is preserved in storage: on a
    # legacy entry with no numeric unique id the moved entities would
    # otherwise be the only evidence left, and the next load would read
    # them as proof of the arrival and persist its key. Preserving the
    # pre-move number adds no new proof -- it is the number the evidence
    # already pointed at -- it only stops the heuristic move erasing it
    gateway_key = node_public_key(gateway_node)
    saved_key = entry.data.get(CONF_GATEWAY_PUBLIC_KEY)
    evidence_conflicted = gateway_evidence_conflicted(entity_nums, known_num)
    # the number the persisted identity names, where it names one: the
    # stored confirmed number, or a numeric unique id from before it was
    # stored
    identity_num = stored_gateway_node_num(entry)
    if identity_num is None and entry.unique_id and entry.unique_id.isdigit():
        identity_num = int(entry.unique_id)
    # a keyed gateway at the known/entity number while the persisted
    # identity names another number is not proof either: that is exactly
    # the state a canonical renumber followed on the heuristic leaves
    # behind, and persisting on the next load would undo not persisting
    # on the first. A keyless gateway there still repairs the stale
    # unique id by number
    number_evidence_proves = identity_num is None or gateway_num == identity_num or not gateway_key
    identity_proven = gateway_num is not None and (
        (gateway_num == known_num and number_evidence_proves)
        or (len(entity_nums) == 1 and gateway_num in entity_nums and number_evidence_proves)
        or (gateway_renumber_proven and old_gateway_num is not None and renumbered.get(old_gateway_num) == gateway_num)
        or (saved_key is not None and gateway_key == saved_key)
        or (known_num is None and not evidence_conflicted and (not saved_key or not gateway_key))
    )
    if client.gateway_identity_version != identity_version:
        # a reconnect proved a newer identity while setup was awaiting:
        # persist and confirm that pin, never the stale snapshot, or a
        # keyless reconnect at the newer number is refused by the old one
        pinned_num, pinned_key = client.expected_gateway_identity
        if pinned_num is not None and (pinned_num, pinned_key) != (gateway_num, gateway_key):
            gateway_num, gateway_key = pinned_num, pinned_key
            identity_proven = True
    if identity_proven and entry.unique_id != str(gateway_num):
        if any(
            other.entry_id != entry.entry_id and other.unique_id == str(gateway_num)
            for other in hass.config_entries.async_entries(DOMAIN, include_ignore=True, include_disabled=True)
        ):
            LOGGER.warning(
                "Gateway node %s already belongs to another entry; not repairing this entry's unique id",
                gateway_num,
            )
        else:
            updates["unique_id"] = str(gateway_num)
    # A gateway need not be selected for import. Keep its identity available
    # while offline, whatever the connection type: the number alone is the
    # fallback for a keyless gateway, the key is what proves a renumber.
    # Only a proven gateway has its key saved, so a replacement never
    # overwrites the saved key; a proven gateway's key is saved even when
    # its number could not become the unique id, so a reload still verifies
    # the key instead of attaching a replacement. Its number is stored
    # alongside the key for the same reason: when another entry owns the
    # new number, the unique id stays at the old one while the entities
    # move, and without the stored number a keyless reload would judge
    # the confirmed gateway against the stale unique id and refuse it.
    # An unproven heuristic renumber stores only the pre-move known
    # number, and only while no confirmed number is stored yet, so a
    # chain of heuristic moves never overwrites the original with an
    # arrival's number
    data_updates: dict[str, Any] = {}
    if identity_proven and gateway_num is not None and stored_gateway_node_num(entry) != gateway_num:
        data_updates[CONF_GATEWAY_NODE_NUM] = gateway_num
    elif (
        gateway_renumber_heuristic
        and old_gateway_num is not None
        and old_gateway_num == known_num
        and stored_gateway_node_num(entry) is None
    ):
        data_updates[CONF_GATEWAY_NODE_NUM] = old_gateway_num
    if gateway_key and identity_proven and entry.data.get(CONF_GATEWAY_PUBLIC_KEY) != gateway_key:
        data_updates[CONF_GATEWAY_PUBLIC_KEY] = gateway_key
    if data_updates:
        updates["data"] = {**entry.data, **data_updates}
    if updates:
        hass.config_entries.async_update_entry(entry, **updates)
    if identity_proven and gateway_num is not None:
        # setup proved (and persisted) this identity, including a renumber
        # the client alone could not prove: reconnects are judged against
        # it from here, not against the number the client started with
        client.confirm_gateway_identity(gateway_num, gateway_key)
    # an unproven load must leave no proof behind: device setup must not
    # remove the devices at the evidence numbers as unselected, or the
    # gateway entities attached to them leave the registry with them, the
    # evidence collapses to the arrival's number, and the next keyless load
    # backfills the arrival as the entry's identity. Creating gateway
    # entities at the arrival's number is the same collapse from the other
    # side, so the verdict goes to the meshtastic platform too: with no
    # gateway entities standing yet, sole entities created for an unproven
    # arrival would override the numeric unique id and make the arrival
    # the known number, locking the gateway at the known number out. The
    # verdict goes to device setup as well: where the known number rests
    # only on the lone via-device-less gateway device, creating a gateway
    # device for the arrival (or a selected node's device, or rewiring the
    # known device to point via the arrival's) destroys that evidence just
    # the same, so an unproven load creates no devices and rewires none
    keep_evidence_device_nums = (
        set() if identity_proven else entity_nums | ({known_num} if known_num is not None else set())
    )
    proven_gateway_num = gateway_num if identity_proven and gateway_num is not None else None

    pin_count = persisted_identity.pin_count
    await _async_keep_notify_node_keys(
        hass,
        entry,
        nodes,
        stored_notify_keys,
        followed,
        {cast("int", el["id"]) for el in new_filter_nodes},
        {cast("int", el["id"]): el["public_key"] for el in new_filter_nodes if el.get("public_key")},
        moved_notify_nums,
    )
    # a pin landing during the save is newer than this attempt's verdict,
    # including a pin proving the original gateway after an unproven
    # load captured no proof: retry, so the returned proof and registry
    # describe the pinned gateway instead of the stale snapshot
    return (
        keep_device_nums,
        keep_evidence_device_nums,
        proven_gateway_num,
        gateway_node,
        persisted_identity.pin_count != pin_count,
    )


def _retarget_live_notify_entity(hass: HomeAssistant, entity_id: str, new_num: int) -> None:
    for platform in entity_platform.async_get_platforms(hass, DOMAIN):
        if platform.domain != "notify":
            continue
        entity = platform.domain_entities.get(entity_id)
        if entity is not None and hasattr(entity, "retarget_node"):
            entity.retarget_node(new_num)


async def _async_keep_notify_node_keys(  # noqa: PLR0912, PLR0913
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    nodes: Mapping[int, Mapping[str, Any]],
    stored_keys: Mapping[int, str],
    followed: Mapping[int, int],
    selected_nums: set[int],
    selected_keys: Mapping[int, str],
    moved_notify_nums: set[int],
) -> None:
    """Keep the public key of every node with a notify entity, so its renumber can be followed."""
    notify_by_num, notify_entity_nums = _notify_entities_by_num(hass, entry)
    other_owned_nums = set(notify_by_num) - notify_entity_nums
    notify_mode = entry.options.get(CONF_OPTION_NOTIFY_PLATFORM, {}).get(
        CONF_OPTION_NOTIFY_PLATFORM_NODES, CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT
    )

    keys: dict[int, str] = {}
    for num, key in stored_keys.items():
        mapped = followed.get(num, num)
        # a notify entity the rewrite could not move because its destination id was
        # taken stays at the old number, so its key does too
        if mapped != num and num in notify_by_num and num not in moved_notify_nums:
            mapped = num
        keys[mapped] = (
            key if mapped == num else node_public_key(nodes.get(mapped)) or node_public_key(nodes.get(num)) or key
        )
    # record the key for every notify node at setup, including an entity that already
    # existed before keys were kept (an upgrade): without it, that node renumbering
    # while HA is running would leave the old entity dead next to a duplicate
    for num in notify_entity_nums:
        if entity_key := node_public_key(nodes.get(num)) or selected_keys.get(num):
            keys[num] = entity_key
    stale_nums = stale_renumbered_nums(nodes)
    if notify_mode == ConfigOptionNotifyPlatformNodes.ALL:
        # every node in the DB gets a notify entity from the platform setup that follows,
        # except a stale pre-renumber entry the DB still holds next to its canonical twin
        for num, node in nodes.items():
            if num not in stale_nums and (node_key := node_public_key(node) or selected_keys.get(num)):
                keys[num] = node_key
    elif notify_mode == ConfigOptionNotifyPlatformNodes.SELECTED:
        for num in selected_nums:
            if selected_key := node_public_key(nodes.get(num)) or selected_keys.get(num):
                keys[num] = selected_key

    # a key is only worth keeping while its notify entity exists, or the platform will recreate
    # that entity from the node DB; anything else is a node the mesh and the registry both forgot.
    # Another gateway's notify entity is that gateway's to record, not this entry's
    if notify_mode == ConfigOptionNotifyPlatformNodes.ALL:
        keep = notify_entity_nums | (set(nodes) - stale_nums - other_owned_nums)
    elif notify_mode == ConfigOptionNotifyPlatformNodes.SELECTED:
        keep = notify_entity_nums | selected_nums
    else:
        keep = notify_entity_nums
    keys = {num: key for num, key in keys.items() if num in keep}

    if keys != dict(stored_keys):
        await async_save_notify_node_keys(hass, entry.entry_id, keys)


def _is_gateway_renumber(
    old_num: int,
    gateway_node: Mapping[str, Any],
    filter_nodes: list[dict[str, Any]],
    nodes: Mapping[int, Mapping[str, Any]],
    saved_key: str | None,
) -> tuple[bool, bool]:
    # Returns (is_renumber, proven): a swapped port or reused address puts
    # another radio behind the same connection, so its number changing is
    # only a renumber when the key is the old gateway's, or, with no old
    # key known, the firmware 2.8 one. The canonical-number heuristic
    # follows the registry, as it always has, but it is not proof: any
    # keyed radio reports its own canonical number, so persisting that
    # key would make a replacement the entry's durable owner and refuse
    # the original when it returns. Only an old key matching the new one
    # proves the renumber. The saved key is the old gateway's key even
    # when it was never selected for import and the radio has forgotten
    # its old number
    new_num = gateway_node.get("num")
    if new_num is None or new_num == old_num:
        return False, False
    new_key = node_public_key(gateway_node)
    old_key = (
        saved_key
        or next((el.get("public_key") for el in filter_nodes if el["id"] == old_num), None)
        or node_public_key(nodes.get(old_num))
    )
    proven = bool(old_key) and old_key == new_key
    same = proven if old_key else new_key is not None and canonical_node_num(new_key) == new_num
    if not same:
        LOGGER.warning(
            "Gateway changed from node %s to %s with another key; treating it as a new radio", old_num, new_num
        )
    return same, proven


async def async_setup_meshtastic_chat(hass: HomeAssistant, entry: MeshtasticConfigEntry) -> bool:
    try:
        await async_setup_chat(hass, entry)
        await frontend.async_register_chat_frontend(hass, require_admin=all_chats_require_admin)
    except:  # noqa: E722
        LOGGER.warning("Failed to setup chat", exc_info=True)
        return False
    else:
        return True


async def async_unload_meshtastic_chat(hass: HomeAssistant, entry: MeshtasticConfigEntry) -> bool:
    try:
        await async_unload_chat(hass, entry)
        if any_chat_loaded(hass):
            await frontend.async_register_chat_frontend(hass, require_admin=all_chats_require_admin)
        else:
            await frontend.async_unregister_chat_frontend(hass)
    except:  # noqa: E722
        LOGGER.warning("Failed to unload chat", exc_info=True)
        return False
    else:
        return True


async def _setup_meshtastic_devices(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    client: MeshtasticApiClient,
    keep_device_nums: set[int] | None = None,
    *,
    keep_evidence_device_nums: set[int] | None = None,
) -> Mapping[str, Any]:
    # the proof is read from the runtime data after the radio, never
    # passed in by value before awaiting it: a same-key renumber proved
    # on a reconnect while these reads are in flight moves the runtime
    # proven number, and comparing the renumbered radio against the
    # number setup proved before it would take the unproven path,
    # skipping missing selected-peer devices and leaving via-device
    # links on the old gateway even though setup succeeds. A pin
    # landing after the radio was read is the same mismatch from the
    # other side, so the reads retry until the identity generation
    # holds still across them and the decisions below judge the same
    # verified connection the entity platform will read
    device_hardware_names: Mapping[str, str] | None = None
    while True:
        identity_version = client.gateway_identity_version
        gateway_node = await client.async_get_own_node()
        nodes = await client.async_get_all_nodes()
        if device_hardware_names is None:
            device_hardware_names = await fetch_meshtastic_hardware_names(hass)
        if client.gateway_identity_version == identity_version:
            break
    device_registry = dr.async_get(hass)
    filter_nodes = entry.options.get(CONF_OPTION_FILTER_NODES, [])
    filter_node_nums = [el["id"] for el in filter_nodes]
    # the gateway always gets its device set up, selected or not, and goes first
    # so selected peers can point at it as their via device. An unproven load
    # creates no devices and rewires no via device, though: devices are
    # identity evidence (a lone via-device-less device is the known gateway
    # number), so a new gateway or selected-peer device, or the known device
    # rewired to point via the arrival's, would collapse that evidence and
    # let the arrival take over on the next keyless setup. Devices already
    # standing (the conflicted arrival's, a selected peer's) are refreshed
    # in place with their via device untouched, so their entities attach as
    # before; a selected node with no device yet loads its entities without
    # one until a proven load creates it
    gateway_node_id = cast("int", gateway_node["num"])
    runtime_data = getattr(entry, "runtime_data", None)
    gateway_proven = runtime_data is not None and runtime_data.proven_gateway_num == gateway_node_id

    def device_standing(node_id: int) -> bool:
        return device_registry.async_get_device_by_identifier((DOMAIN, str(node_id)), entry.entry_id) is not None

    if gateway_proven or device_standing(gateway_node_id):
        await _setup_meshtastic_device(
            client,
            device_hardware_names,
            device_registry,
            entry,
            gateway_node,
            nodes.get(gateway_node_id, gateway_node),
            gateway_node_id,
            via_device_id=None if gateway_proven else Undefined,
        )
    if gateway_node_id not in filter_node_nums and gateway_node_id not in (keep_device_nums or set()):
        # a refused renumber keeps the destination device and its entities, so the
        # unselected-gateway cleanup must not delete the destination's node entities
        _remove_gateway_node_entities(hass, entry, gateway_node_id)
    for node_id, node in nodes.items():
        if node_id == gateway_node_id:
            continue
        if node_id in filter_node_nums:
            if gateway_proven or device_standing(node_id):
                await _setup_meshtastic_device(
                    client,
                    device_hardware_names,
                    device_registry,
                    entry,
                    gateway_node,
                    node,
                    node_id,
                    via_device_id=None if gateway_proven else Undefined,
                )
        elif node_id not in (keep_device_nums or set()) and node_id not in (keep_evidence_device_nums or set()):
            await _remove_meshtastic_device(device_registry, entry, node_id)
    return gateway_node


def _remove_gateway_node_entities(hass: HomeAssistant, entry: MeshtasticConfigEntry, gateway_node_id: int) -> None:
    """Drop the gateway's node entities when it is not selected, keeping gateway/channel/messages."""
    entity_registry = er.async_get(hass)
    prefixes = tuple(
        f"{entry.entry_id}_{platform}_{gateway_node_id}_"
        for platform in (Platform.SENSOR, Platform.BINARY_SENSOR, Platform.DEVICE_TRACKER, Platform.TEXT)
    )
    for registry_entry in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        if registry_entry.unique_id.startswith(prefixes):
            entity_registry.async_remove(registry_entry.entity_id)


async def _remove_meshtastic_device(
    device_registry: DeviceRegistry, entry: MeshtasticConfigEntry, node_id: int
) -> None:
    device = device_registry.async_get_device_by_identifier((DOMAIN, str(node_id)), entry.entry_id)
    if device:
        device_registry.async_remove_device(device.id)


async def _setup_meshtastic_device(  # noqa: PLR0913
    client: MeshtasticApiClient,
    device_hardware_names: Mapping[str, str],
    device_registry: DeviceRegistry,
    entry: MeshtasticConfigEntry,
    gateway_node: Mapping[str, Any],
    node: Mapping[str, Any],
    node_id: int,
    *,
    via_device_id: Undefined | None = None,
) -> None:
    """
    Register a selected node, using stable identifiers when user metadata is incomplete.

    A via_device_id of Undefined keeps the device's standing via device
    instead of pointing it at the loaded gateway: an unproven load must
    not rewire device identity evidence around the arrival.
    """
    gateway_node_id = cast("int", gateway_node["num"])
    user = node.get("user", {})
    mac_address = base64.b64decode(user["macaddr"]).hex(":") if "macaddr" in user else None
    connections = set()
    if mac_address:
        connections.add((dr.CONNECTION_NETWORK_MAC, mac_address))
    hops_away = node.get("hopsAway", 99)
    snr = node.get("snr", 0)
    existing_device = device_registry.async_get_device_by_identifier((DOMAIN, str(node_id)), entry.entry_id)
    if via_device_id is None:
        # None clears the via device (the gateway has none); Undefined keeps
        # it while the gateway device is unregistered
        resolved_via_device_id: str | Undefined | None = None
        if gateway_node_id != node_id:
            gateway_device = device_registry.async_get_device_by_identifier(
                (DOMAIN, str(gateway_node_id)), entry.entry_id
            )
            resolved_via_device_id = gateway_device.id if gateway_device is not None else Undefined
    else:
        resolved_via_device_id = via_device_id

    if existing_device:
        connections.update(existing_device.connections)

    # remove our own entry
    connections = {
        (k, v) for k, v in connections if k != DOMAIN or (k == DOMAIN and not v.startswith(f"{gateway_node_id}/"))
    }

    # add our own entry with updated data
    if gateway_node_id != node_id:
        connections.add((DOMAIN, f"{gateway_node_id}/{node_id}/{hops_away}/{snr}"))

    # MessageToDict omits hwModel for UNSET and placeholder nodes spell it out; keep any known model
    hw_model = user.get("hwModel")
    known = hw_model not in (None, "UNSET")
    d = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, str(node_id))},
        name=user.get("longName") or str(node_id),
        model=device_hardware_names.get(hw_model) if known else Undefined,
        model_id=str(hw_model) if known else Undefined,
        serial_number=user.get("id") or f"!{node_id:08x}",
        via_device_id=resolved_via_device_id,
        sw_version=client.metadata.get("firmwareVersion")
        if gateway_node["num"] == node_id and client.metadata
        else None,
    )
    try:
        device_registry.async_update_device(
            d.id,
            new_connections=connections,
            via_device_id=resolved_via_device_id,
        )
    except DeviceConnectionCollisionError as e:
        LOGGER.debug("Conflict with other device connections, only using meshtastic connections. %s", e)
        own_connections = {(k, v) for k, v in connections if k == DOMAIN}
        device_registry.async_update_device(
            d.id,
            new_connections=own_connections,
            via_device_id=resolved_via_device_id,
        )


async def async_unload_entry(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> bool:
    # ensure that we disconnect first to prevent later issues with duplicate connection in case of errors
    try:
        if entry.runtime_data and entry.runtime_data.client:
            await entry.runtime_data.client.disconnect()
    except Exception:  # noqa: BLE001
        LOGGER.warning("Failed to disconnect client during unload of entry", exc_info=True)

    try:
        unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    finally:
        # the radio is already disconnected above, so the proxy cannot serve
        # its gateway whatever the platforms did: withdraw its advertisement
        # and stop it even when platform unload fails or raises, or clients
        # keep discovering a dead endpoint
        await async_unload_tcp_proxy(hass, entry)
    if unload_ok:
        await hass.data[DATA_COMPONENT].async_unload_entry(entry)

        await services.async_unregister_gateway(entry)

        for remove_listener in _remove_listeners.pop(entry.entry_id, []):
            remove_listener()

        active_entries = hass.config_entries.async_entries(DOMAIN, include_ignore=False, include_disabled=False)
        any_web_client_enabled = any(
            e.options.get(CONF_OPTION_WEB_CLIENT, {}).get(
                CONF_OPTION_WEB_CLIENT_ENABLE, CONF_OPTION_WEB_CLIENT_ENABLE_DEFAULT
            )
            for e in active_entries
        )

        if not any_web_client_enabled:
            await async_unload_meshtastic_web(hass)

        await async_unload_meshtastic_chat(hass, entry)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: MeshtasticConfigEntry) -> None:
    # Last chance to withdraw a zeroconf record whose goodbye failed on
    # unload: after removal nothing retries it, and it would keep
    # pointing clients at the entry's old port until Home Assistant
    # restarts. Also stops a proxy server if one is somehow still bound.
    # Removal must not fail on discovery cleanup, so suppress errors here;
    # the withdrawal itself already logs and keeps its handle on failure.
    with contextlib.suppress(Exception):
        await async_unload_tcp_proxy(hass, entry)
    await MeshtasticChat.async_remove_store(hass, entry.entry_id)
    await async_remove_notify_node_keys(hass, entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant,  # noqa: ARG001
    entry: MeshtasticConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow deleting a node device unless it is the gateway or a node the entry still selects."""
    kept_nodes = {str(el["id"]) for el in entry.options.get(CONF_OPTION_FILTER_NODES, [])}
    if entry.runtime_data is not None:
        kept_nodes.add(str(entry.runtime_data.gateway_node["num"]))
    elif entry.unique_id is not None:
        kept_nodes.add(entry.unique_id)

    return not any(domain == DOMAIN and node in kept_nodes for domain, node in device_entry.identifiers)


async def async_migrate_entry(hass: HomeAssistant, config_entry: MeshtasticConfigEntry) -> bool:
    LOGGER.debug("Migrating configuration from version %s.%s", config_entry.version, config_entry.minor_version)

    if config_entry.version > CURRENT_CONFIG_VERSION_MAJOR:
        # This means the user has downgraded from a future version
        return False

    if config_entry.version == 1:
        new_data = {**config_entry.data}
        if config_entry.minor_version < 2:  # noqa: PLR2004
            new_data.update(
                {
                    CONF_CONNECTION_TYPE: ConnectionType.TCP.value,
                    CONF_CONNECTION_TCP_HOST: new_data.pop(CONF_HOST),
                    CONF_CONNECTION_TCP_PORT: new_data.pop(CONF_PORT),
                }
            )

        hass.config_entries.async_update_entry(
            config_entry,
            data=new_data,
            minor_version=CURRENT_CONFIG_VERSION_MINOR,
            version=CURRENT_CONFIG_VERSION_MAJOR,
        )

    LOGGER.debug(
        "Migration to configuration version %s.%s successful", config_entry.version, config_entry.minor_version
    )

    return True
