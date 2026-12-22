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
from homeassistant.exceptions import ConfigEntryNotReady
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
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_NODES,
    CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT,
    CONF_OPTION_TCP_PROXY,
    CONF_OPTION_TCP_PROXY_ENABLE,
    CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT,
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
    async_load_notify_node_state,
    async_remove_notify_node_keys,
    async_save_notify_node_keys,
    canonical_node_num,
    find_renumbered_nodes,
    node_public_key,
    notify_node_num,
    rewrite_unique_id,
    stale_renumbered_nums,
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


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> bool:
    coordinator = MeshtasticDataUpdateCoordinator(hass=hass, config_entry=entry)

    client = MeshtasticApiClient(entry.data, hass=hass, config_entry_id=entry.entry_id)

    try:
        await client.connect()
    except Exception as e:
        raise ConfigEntryNotReady from e

    try:
        await _async_setup_connected_entry(hass, entry, client, coordinator)
    except BaseException as e:
        # unload never runs for a failed setup, and many radios accept only one API connection;
        # the options flow must not pick up the stopped client either
        entry.runtime_data = None  # type: ignore[assignment]  # cleared so the options flow skips the stopped client
        with contextlib.suppress(Exception):
            await client.disconnect()
        # a retry must not find the entity platform of the failed attempt still registered
        with contextlib.suppress(ValueError):
            await hass.data[DATA_COMPONENT].async_unload_entry(entry)
        # the radio stopped answering mid-setup (a reboot, a slow node DB): retry, as a failed connect does
        if isinstance(e, MeshtasticApiClientError):
            raise ConfigEntryNotReady from e
        raise

    return True


async def _async_setup_connected_entry(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    client: MeshtasticApiClient,
    coordinator: MeshtasticDataUpdateCoordinator,
) -> None:
    gateway_node = await client.async_get_own_node()
    keep_device_nums = await _async_follow_renumbered_nodes(hass, entry, client, gateway_node)
    entry.runtime_data = MeshtasticData(
        client=client,
        integration=async_get_loaded_integration(hass, entry.domain),
        coordinator=coordinator,
        gateway_node=gateway_node,
    )

    entry.async_on_unload(client.add_connection_state_listener(coordinator.async_connection_state_changed))
    if client.connection_state != ConnectionState.CONNECTED:
        coordinator.async_connection_state_changed(client.connection_state)

    if entry.state == ConfigEntryState.SETUP_IN_PROGRESS:
        await coordinator.async_config_entry_first_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    await _setup_meshtastic_devices(hass, entry, client, keep_device_nums)
    # the devices exist first, so the platform's entities attach to them
    await hass.data[DATA_COMPONENT].async_setup_entry(entry)

    await services.async_register_gateway(hass, entry)

    # listeners
    cancel_message_logger = await async_setup_message_logger(hass, entry)
    _remove_listeners[entry.entry_id].append(cancel_message_logger)

    if entry.options.get(CONF_OPTION_WEB_CLIENT, {}).get(
        CONF_OPTION_WEB_CLIENT_ENABLE, CONF_OPTION_WEB_CLIENT_ENABLE_DEFAULT
    ):
        await async_setup_meshtastic_web(hass)

    if entry.options.get(CONF_OPTION_TCP_PROXY, {}).get(
        CONF_OPTION_TCP_PROXY_ENABLE, CONF_OPTION_TCP_PROXY_ENABLE_DEFAULT
    ):
        await async_setup_tcp_proxy(hass, entry)

    if chat_enabled(entry):
        await async_setup_meshtastic_chat(hass, entry)


def _rewrite_renumbered_unique_ids(  # noqa: PLR0913
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    entries: list[RegistryEntry],
    entity_registry: EntityRegistry,
    followed: Mapping[int, int],
    gateway_refused: Mapping[int, int],
    owned_notify_nums: set[int],
    moved_notify_sources: set[int] | None = None,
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
        if notify_num is not None and unique_id in node_unique_ids and notify_num in (moved_notify_sources or set()):
            # a live move already took this number's notify entity to the new number;
            # any entity here now is a successor radio's, and only the device, the
            # other entities and the selection migrate by the retained mapping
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


async def _async_follow_renumbered_nodes(  # noqa: PLR0912, PLR0915
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    client: MeshtasticApiClient,
    gateway_node: Mapping[str, Any],
) -> set[int]:
    """Move devices and entities to renumbered node numbers; return device numbers device setup must keep."""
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
    stored_notify_keys, stored_moved = await async_load_notify_node_state(hass, entry.entry_id)
    notify_by_num, owned_notify_nums = _notify_entities_by_num(hass, entry)
    # stores written before live-move mappings were kept apart hold the moved peer's
    # key at both numbers; where the database now holds a different radio at the old
    # number, that old entry is the mapping, not the identity of the entity there
    for num, key in list(stored_notify_keys.items()):
        canonical = canonical_node_num(key)
        db_key = node_public_key(nodes.get(num))
        if (
            canonical is not None
            and canonical != num
            and stored_notify_keys.get(canonical) == key
            and db_key is not None
            and db_key != key
            and num not in stored_moved
        ):
            stored_moved[num] = (key, canonical)
            del stored_notify_keys[num]
    known_keys: dict[int, str | None] = {el["id"]: el.get("public_key") for el in filter_nodes}
    for num, (key, _new_num) in stored_moved.items():
        if known_keys.get(num) is None:
            known_keys[num] = key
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
    gateway_prefix = f"{entry.entry_id}_{MeshtasticDeviceClass.GATEWAY}_"
    old_gateway_num = next(
        (
            int(e.unique_id[len(gateway_prefix) :].split("_")[0])
            for e in entries
            if e.unique_id.startswith(gateway_prefix)
        ),
        None,
    )
    if old_gateway_num is not None and _is_gateway_renumber(old_gateway_num, gateway_node, filter_nodes, nodes):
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
        hass, entry, entries, entity_registry, followed, gateway_refused, owned_notify_nums, set(stored_moved)
    )
    # a live-move mapping is spent once setup migrates by it; it is kept while the
    # move is refused, or while a selection or device at the old number still waits
    # for the peer to reappear at its new number. With nothing left to migrate it
    # goes, so a successor at the old number inherits nothing
    retained_moved = {
        num: mapping
        for num, mapping in stored_moved.items()
        if num not in followed
        and (
            num in renumbered
            or num in selected_nums
            or device_registry.async_get_device_by_identifier((DOMAIN, str(num)), entry.entry_id) is not None
        )
    }
    refused = {old: new for old, new in renumbered.items() if old not in followed and old != old_gateway_num}

    # keep each selected node's key so a later renumber is followed even after the radio forgets the old entry
    new_filter_nodes = []
    for el in filter_nodes:
        num = followed.get(el["id"], el["id"])
        detected = renumbered.get(el["id"])
        if detected is not None and el["id"] not in followed:
            # refused: keep the detected node's key, not the key of whatever radio now
            # sits at the old number, or the refusal cannot be found again on reload
            selected_key: str | None = node_public_key(nodes.get(detected)) or el.get("public_key")
        elif num == el["id"] and (el.get("public_key") or stored_notify_keys.get(num)):
            # a different key at an unmoved number is a different radio: keep the recorded
            # identity instead of linking the selection to the replacement
            selected_key = el.get("public_key") or stored_notify_keys.get(num)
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
    if old_gateway_num in renumbered and entry.unique_id == str(old_gateway_num):
        updates["unique_id"] = str(gateway_num)
    # A gateway need not be selected for import. Keep its identity available while offline.
    gateway_key = node_public_key(gateway_node)
    if (
        gateway_key
        and entry.data.get(CONF_CONNECTION_TYPE) == ConnectionType.TCP.value
        and updates.get("unique_id", entry.unique_id) == str(gateway_num)
        and entry.data.get(CONF_GATEWAY_PUBLIC_KEY) != gateway_key
    ):
        updates["data"] = {**entry.data, CONF_GATEWAY_PUBLIC_KEY: gateway_key}
    if updates:
        hass.config_entries.async_update_entry(entry, **updates)

    await _async_keep_notify_node_keys(
        hass,
        entry,
        nodes,
        stored_notify_keys,
        followed,
        {cast("int", el["id"]) for el in new_filter_nodes},
        {cast("int", el["id"]): el["public_key"] for el in new_filter_nodes if el.get("public_key")},
        moved_notify_nums,
        retained_moved,
        stored_moved,
        refused,
    )
    return keep_device_nums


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
    retained_moved: Mapping[int, tuple[str, int]],
    stored_moved: Mapping[int, tuple[str, int]],
    refused: Mapping[int, int],
) -> None:
    """Keep the public key of every node with a notify entity, so its renumber can be followed."""
    notify_by_num, notify_entity_nums = _notify_entities_by_num(hass, entry)
    other_owned_nums = set(notify_by_num) - notify_entity_nums
    notify_mode = entry.options.get(CONF_OPTION_NOTIFY_PLATFORM, {}).get(
        CONF_OPTION_NOTIFY_PLATFORM_NODES, CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT
    )

    keys: dict[int, str] = {}
    for num, key in stored_keys.items():
        if num in stored_moved and stored_moved[num][0] == key:
            # the live-move mapping carries this key now; an identity entry at the
            # old number would authorize moving a successor's entity there
            continue
        mapped = followed.get(num, num)
        if num in stored_moved:
            # this identity is a successor radio's at the vacated number; the
            # mapping migrating the device and selection must not carry it along
            mapped = num
        # an unmoved number keeps its recorded key: a different key there is a
        # different radio, and recording it would link it to the existing entity.
        # The same goes for a notify entity the rewrite could not move because its
        # destination id was taken: it stays at the old number, so its key does too
        if mapped != num and num in notify_by_num and num not in moved_notify_nums:
            mapped = num
        keys[mapped] = (
            key if mapped == num else node_public_key(nodes.get(mapped)) or node_public_key(nodes.get(num)) or key
        )
    # a missing key is seeded from the retained filter key, never from the node DB
    # for an entity that already exists: that entity may predate kept keys, and the
    # radio the DB now lists at its number may be a replacement whose later renumber
    # would then carry the existing automation to it. The DB key is only recorded
    # for a number with no entity yet, whose entity the platform setup that follows
    # creates for that very radio. A saved key, already in keys above, always wins
    for num in notify_entity_nums:
        if num not in keys and (entity_key := selected_keys.get(num)):
            keys[num] = entity_key
    stale_nums = stale_renumbered_nums(nodes)
    # a refused move keeps its key at the old number, where its entity stays, and
    # setup must not seed the canonical number either: a key recorded there for an
    # entity setup itself would create turns a temporary device collision into a
    # permanent notify collision that blocks the retry
    refused_targets = {
        new
        for old, new in refused.items()
        if old in notify_entity_nums and new not in notify_by_num and notify_mode == ConfigOptionNotifyPlatformNodes.ALL
    }
    for old, new in refused.items():
        if old in notify_entity_nums and new not in notify_by_num:
            if old not in keys and (refused_key := node_public_key(nodes.get(new)) or node_public_key(nodes.get(old))):
                keys[old] = refused_key
            if new in refused_targets and keys.get(new) == keys.get(old):
                del keys[new]
    if notify_mode == ConfigOptionNotifyPlatformNodes.ALL:
        # every node in the DB gets a notify entity from the platform setup that follows,
        # except a stale pre-renumber entry the DB still holds next to its canonical twin
        for num, node in nodes.items():
            if (
                num not in keys
                and num not in stale_nums
                and num not in refused_targets
                and (node_key := selected_keys.get(num) or (None if num in notify_by_num else node_public_key(node)))
            ):
                keys[num] = node_key
    elif notify_mode == ConfigOptionNotifyPlatformNodes.SELECTED:
        for num in selected_nums:
            if num not in keys and (
                selected_key := selected_keys.get(num)
                or (None if num in notify_by_num else node_public_key(nodes.get(num)))
            ):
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

    if keys != dict(stored_keys) or dict(retained_moved) != dict(stored_moved):
        await async_save_notify_node_keys(hass, entry.entry_id, keys, moved=retained_moved)


def _is_gateway_renumber(
    old_num: int,
    gateway_node: Mapping[str, Any],
    filter_nodes: list[dict[str, Any]],
    nodes: Mapping[int, Mapping[str, Any]],
) -> bool:
    # a swapped port or reused address puts another radio behind the same connection, so its number changing
    # is only a renumber when the key is the old gateway's, or, with no old key known, the firmware 2.8 one
    new_num = gateway_node.get("num")
    if new_num is None or new_num == old_num:
        return False
    new_key = node_public_key(gateway_node)
    old_key = next((el.get("public_key") for el in filter_nodes if el["id"] == old_num), None) or node_public_key(
        nodes.get(old_num)
    )
    same = old_key == new_key if old_key else new_key is not None and canonical_node_num(new_key) == new_num
    if not same:
        LOGGER.warning(
            "Gateway changed from node %s to %s with another key; treating it as a new radio", old_num, new_num
        )
    return same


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
) -> Mapping[str, Any]:
    gateway_node = await client.async_get_own_node()
    nodes = await client.async_get_all_nodes()
    device_registry = dr.async_get(hass)
    filter_nodes = entry.options.get(CONF_OPTION_FILTER_NODES, [])
    filter_node_nums = [el["id"] for el in filter_nodes]
    device_hardware_names = await fetch_meshtastic_hardware_names(hass)
    # the gateway always gets its device set up, selected or not, and goes first
    # so selected peers can point at it as their via device
    gateway_node_id = cast("int", gateway_node["num"])
    await _setup_meshtastic_device(
        client,
        device_hardware_names,
        device_registry,
        entry,
        gateway_node,
        nodes.get(gateway_node_id, gateway_node),
        gateway_node_id,
    )
    if gateway_node_id not in filter_node_nums and gateway_node_id not in (keep_device_nums or set()):
        # a refused renumber keeps the destination device and its entities, so the
        # unselected-gateway cleanup must not delete the destination's node entities
        _remove_gateway_node_entities(hass, entry, gateway_node_id)
    for node_id, node in nodes.items():
        if node_id == gateway_node_id:
            continue
        if node_id in filter_node_nums:
            await _setup_meshtastic_device(
                client, device_hardware_names, device_registry, entry, gateway_node, node, node_id
            )
        elif node_id not in (keep_device_nums or set()):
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
) -> None:
    """Register a selected node, using stable identifiers when user metadata is incomplete."""
    gateway_node_id = cast("int", gateway_node["num"])
    user = node.get("user", {})
    mac_address = base64.b64decode(user["macaddr"]).hex(":") if "macaddr" in user else None
    connections = set()
    if mac_address:
        connections.add((dr.CONNECTION_NETWORK_MAC, mac_address))
    hops_away = node.get("hopsAway", 99)
    snr = node.get("snr", 0)
    existing_device = device_registry.async_get_device_by_identifier((DOMAIN, str(node_id)), entry.entry_id)
    # None clears the via device (the gateway has none); Undefined keeps it while the gateway device is unregistered
    via_device_id = None
    if gateway_node_id != node_id:
        gateway_device = device_registry.async_get_device_by_identifier((DOMAIN, str(gateway_node_id)), entry.entry_id)
        via_device_id = gateway_device.id if gateway_device is not None else Undefined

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
        via_device_id=via_device_id,
        sw_version=client.metadata.get("firmwareVersion")
        if gateway_node["num"] == node_id and client.metadata
        else None,
    )
    try:
        device_registry.async_update_device(
            d.id,
            new_connections=connections,
            via_device_id=via_device_id,
        )
    except DeviceConnectionCollisionError as e:
        LOGGER.debug("Conflict with other device connections, only using meshtastic connections. %s", e)
        own_connections = {(k, v) for k, v in connections if k == DOMAIN}
        device_registry.async_update_device(
            d.id,
            new_connections=own_connections,
            via_device_id=via_device_id,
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

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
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

        await async_unload_tcp_proxy(hass, entry)

        await async_unload_meshtastic_chat(hass, entry)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: MeshtasticConfigEntry) -> None:
    await MeshtasticChat.async_remove_store(hass, entry.entry_id)
    await async_remove_notify_node_keys(hass, entry.entry_id)


async def async_reload_entry(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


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
