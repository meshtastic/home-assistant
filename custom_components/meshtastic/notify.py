# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import base64
import hashlib
from collections import Counter
from copy import deepcopy
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er

from .api import (
    ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID,
    ATTR_EVENT_MESHTASTIC_API_DATA,
    ATTR_EVENT_MESHTASTIC_API_NODE,
    EVENT_MESHTASTIC_API_NODE_UPDATED,
)
from .const import (
    ATTR_SERVICE_DATA_ACK,
    ATTR_SERVICE_DATA_CHANNEL,
    ATTR_SERVICE_DATA_FROM,
    ATTR_SERVICE_DATA_TO,
    ATTR_SERVICE_SEND_TEXT_DATA_TEXT,
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_CHANNELS,
    CONF_OPTION_NOTIFY_PLATFORM_CHANNELS_DEFAULT,
    CONF_OPTION_NOTIFY_PLATFORM_NODES,
    CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT,
    DOMAIN,
    LOGGER,
    SERVICE_SEND_TEXT,
    ConfigOptionNotifyPlatformNodes,
)
from .renumber import (
    async_load_notify_node_keys,
    async_owner_notify_node_keys,
    async_save_notify_node_keys,
    canonical_node_num,
    delay_save_notify_node_keys,
    node_public_key,
    notify_node_key_store,
    stale_renumbered_nums,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from homeassistant.core import Event, HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback, EntityPlatform
    from homeassistant.helpers.entity_registry import EntityRegistry

    from .data import MeshtasticConfigEntry


PARALLEL_UPDATES = 1


def _create_node_entity_filter_factory(config_entry: MeshtasticConfigEntry) -> Callable[[int], bool]:
    create_nodes = config_entry.options.get(CONF_OPTION_NOTIFY_PLATFORM, {}).get(
        CONF_OPTION_NOTIFY_PLATFORM_NODES, CONF_OPTION_NOTIFY_PLATFORM_NODES_DEFAULT
    )
    if create_nodes == ConfigOptionNotifyPlatformNodes.NONE:
        return lambda _: False

    if create_nodes == ConfigOptionNotifyPlatformNodes.ALL:
        return lambda _: True

    if create_nodes == ConfigOptionNotifyPlatformNodes.SELECTED:
        filter_nodes = config_entry.options.get(CONF_OPTION_FILTER_NODES, [])
        filter_node_nums = [el["id"] for el in filter_nodes]
        return lambda node_id: node_id in filter_node_nums

    raise ValueError


async def async_setup_entry(  # noqa: C901, PLR0915
    hass: HomeAssistant,
    config_entry: MeshtasticConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    entity_registry = er.async_get(hass)
    platform = entity_platform.async_get_current_platform()

    # keep each notify node's public key, so a firmware 2.8 renumber can be followed at the next
    # setup even for nodes this entry does not select. With notify on all, every new node on the
    # mesh records one, so the writes batch behind a delayed save instead of rewriting the whole
    # store per node; unloading flushes what is still pending, and Home Assistant's final write
    # covers a stop inside the delay
    notify_node_keys = await async_load_notify_node_keys(hass, config_entry.entry_id)
    if config_entry.runtime_data is not None:
        # the same dict, so another gateway authorizing a shared move sees keys still
        # pending their batched save, not only what has reached the store
        config_entry.runtime_data.notify_node_keys = notify_node_keys
    notify_node_key_store_instance = notify_node_key_store(hass, config_entry.entry_id)
    notify_node_keys_dirty = False

    @callback
    def record_notify_node_keys(new_keys: Mapping[int, str]) -> None:
        nonlocal notify_node_keys_dirty
        # a different key at a known number is a different radio, not this entity's peer:
        # recording it would carry the existing automation to the replacement on renumber
        changed = {num: key for num, key in new_keys.items() if num not in notify_node_keys}
        if changed:
            notify_node_keys.update(changed)
            notify_node_keys_dirty = True
            delay_save_notify_node_keys(notify_node_key_store_instance, notify_node_keys)

    async def _flush_notify_node_keys() -> None:
        nonlocal notify_node_keys_dirty
        if notify_node_keys_dirty:
            notify_node_keys_dirty = False
            await async_save_notify_node_keys(
                hass, config_entry.entry_id, notify_node_keys, store=notify_node_key_store_instance
            )

    config_entry.async_on_unload(_flush_notify_node_keys)

    await _add_node_entities(hass, config_entry, platform, entity_registry, async_add_entities, record_notify_node_keys)
    await _add_channel_entities(hass, config_entry, platform, entity_registry, async_add_entities)

    should_create_node = _create_node_entity_filter_factory(config_entry)
    refused_renumbers = config_entry.runtime_data.refused_renumbers if config_entry.runtime_data else {}

    @callback
    def _add_or_update_node_entity(node_id: int, long_name: str) -> None:
        entity = MeshtasticNodeNotify(node_id=node_id, entity_name=long_name)
        registered_entity_id = entity_registry.async_get_entity_id(
            platform.domain, platform.platform_name, cast("str", entity.unique_id)
        )
        if registered_entity_id is None or registered_entity_id not in platform.domain_entities:
            _async_name_node_entities(entity_registry, platform, [entity], {})
            async_add_entities([entity])
        else:
            existing_entity = cast("MeshtasticNodeNotify", platform.domain_entities[registered_entity_id])
            if existing_entity.base_name != entity.base_name:
                previous = existing_entity.base_name
                existing_entity.update_from(entity)
                _async_name_node_entities(entity_registry, platform, [], {node_id: previous})

    @callback
    def _move_notify_entity(
        old_num: int,
        node_id: int,
        long_name: str,
        *,
        expected_entity_id: str | None = None,
        expected_owner_id: str | None = None,
    ) -> bool:
        """Move the notify entity at a renumbered peer's old number onto its new one, in place."""
        entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{old_num}")
        if entity_id is None or entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node_id}"):
            return False
        if expected_entity_id is not None:
            # a deferred move was authorized for one exact registry record: if that record
            # is gone and a different peer's entity now occupies the old number, the
            # authorization must not rewrite its successor
            registry_entry = entity_registry.async_get(entity_id)
            if (
                entity_id != expected_entity_id
                or registry_entry is None
                or registry_entry.unique_id != f"meshtastic_node_{old_num}"
                or registry_entry.config_entry_id != expected_owner_id
            ):
                return False
        entity_registry.async_update_entity(entity_id, new_unique_id=f"meshtastic_node_{node_id}")
        # the selection follows a live move too, or the next setup instantiates neither number
        filter_nodes = config_entry.options.get(CONF_OPTION_FILTER_NODES, [])
        moved_key = notify_node_keys.get(old_num)
        new_filter_nodes = [
            {**el, "id": node_id} if el["id"] == old_num and el.get("public_key") in (None, moved_key) else el
            for el in filter_nodes
        ]
        if new_filter_nodes != filter_nodes:
            hass.config_entries.async_update_entry(
                config_entry, options={**config_entry.options, CONF_OPTION_FILTER_NODES: new_filter_nodes}
            )
        # the kept key follows the move, so the next setup does not try to move it again
        if key := notify_node_keys.pop(old_num, None):
            notify_node_keys.pop(node_id, None)
            record_notify_node_keys({node_id: key})
        live_entity = platform.domain_entities.get(entity_id)
        if isinstance(live_entity, MeshtasticNodeNotify):
            previous = live_entity.base_name
            live_entity.retarget_node(node_id)
            live_entity.update_from(MeshtasticNodeNotify(node_id=node_id, entity_name=long_name))
            _async_name_node_entities(
                entity_registry, platform, [], {node_id: previous} if previous != live_entity.base_name else {}
            )
        return True

    async def _async_move_shared_notify_entity(  # noqa: PLR0913
        old_num: int, node_id: int, long_name: str, key: str, entity_id: str, owner_id: str | None
    ) -> None:
        # another gateway's entity moves only when its own entry recorded the same key for the
        # old number: that is the shared peer, not a different peer at the same number. The
        # record and owner were captured when the update arrived; the write below revalidates
        # that exact record, so an overlapping change cannot redirect it onto a successor.
        # The loaded owner's pending keys count, not only its persisted store
        owner_keys = await async_owner_notify_node_keys(hass, owner_id) if owner_id else {}
        owner = hass.config_entries.async_get_entry(owner_id) if owner_id else None
        owner_refused = getattr(getattr(owner, "runtime_data", None), "refused_renumbers", {}) if owner else {}
        owner_collision = owner is not None and (
            owner_refused.get(old_num) == node_id
            or dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(node_id)), owner.entry_id) is not None
        )
        if (
            not owner_collision
            and owner_keys.get(old_num) == key
            and _move_notify_entity(
                old_num, node_id, long_name, expected_entity_id=entity_id, expected_owner_id=owner_id
            )
        ):
            # the owner's recovery record follows its entity, or its next reload can
            # discard the old-number key and lose the evidence for the moved entity
            if owner is not None:
                live_keys = getattr(getattr(owner, "runtime_data", None), "notify_node_keys", None)
                if isinstance(live_keys, dict):
                    live_keys.pop(old_num, None)
                    live_keys[node_id] = key
                    delay_save_notify_node_keys(notify_node_key_store(hass, owner.entry_id), live_keys)
                else:
                    owner_keys.pop(old_num, None)
                    owner_keys[node_id] = key
                    await async_save_notify_node_keys(hass, owner.entry_id, owner_keys)
                owner_filter = owner.options.get(CONF_OPTION_FILTER_NODES, [])
                new_owner_filter = [
                    {**el, "id": node_id} if el["id"] == old_num and el.get("public_key") in (None, key) else el
                    for el in owner_filter
                ]
                if new_owner_filter != owner_filter:
                    hass.config_entries.async_update_entry(
                        owner, options={**owner.options, CONF_OPTION_FILTER_NODES: new_owner_filter}
                    )
            if should_create_node(node_id):
                _add_or_update_node_entity(node_id, long_name)
        elif should_create_node(node_id):
            _add_or_update_node_entity(node_id, long_name)

    @callback
    def _api_node_updated(event: Event) -> None:  # noqa: PLR0912
        event_data = cast("dict[str, Any]", deepcopy(event.data))
        config_entry_id = event_data.pop(ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID, None)
        if config_entry_id != config_entry.entry_id:
            return
        node_id = cast("int", event_data.get(ATTR_EVENT_MESHTASTIC_API_NODE, None))
        node_info = cast("dict[str, Any]", event_data.get(ATTR_EVENT_MESHTASTIC_API_DATA, None))

        if "user" not in node_info or "longName" not in node_info["user"]:
            return
        long_name = f"{node_info['user']['longName']}"
        key = node_public_key(node_info)

        # a peer that renumbered while HA is running arrives at its new number with the key kept
        # for the old one: move that entity instead of adding a second at the new number, which
        # would orphan the old entity and block the move at the next setup. A refused renumber
        # never moved, so its old target stays where it is. The destination must be the key's
        # canonical number, as at setup: a retained alias record carrying the same key must not
        # retarget the automation back, and neither may a number this entry would not create a
        # notify entity for at either end. A destination that already has a device is the
        # collision setup would refuse, so the live path refuses it too and records the refusal
        if (
            key
            and canonical_node_num(key) == node_id
            and not entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node_id}")
        ):
            for old_num, stored_key in list(notify_node_keys.items()):
                if stored_key != key or old_num == node_id or refused_renumbers.get(old_num) == node_id:
                    continue
                if not (should_create_node(node_id) or should_create_node(old_num)):
                    continue
                old_entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{old_num}")
                if not old_entity_id:
                    continue
                if (
                    dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(node_id)), config_entry.entry_id)
                    is not None
                ):
                    cast("dict[int, int]", refused_renumbers)[old_num] = node_id
                    continue
                if _notify_owned_by_other(hass, config_entry, entity_registry, old_num):
                    registry_entry = entity_registry.async_get(old_entity_id)
                    config_entry.async_create_background_task(
                        hass,
                        _async_move_shared_notify_entity(
                            old_num,
                            node_id,
                            long_name,
                            key,
                            old_entity_id,
                            registry_entry.config_entry_id if registry_entry else None,
                        ),
                        name="meshtastic notify renumber move",
                    )
                    return
                if _move_notify_entity(old_num, node_id, long_name):
                    if should_create_node(node_id):
                        _add_or_update_node_entity(node_id, long_name)
                    return

        if not should_create_node(node_id):
            return

        # a stale pre-renumber DB entry must not recreate the old entity once the canonical
        # number has one; it targets a number the node no longer answers on. A refused renumber
        # is the exception: the move never happened, so the old selected target stays the live one
        canonical = canonical_node_num(key)
        refused = refused_renumbers.get(node_id)
        if (
            canonical is not None
            and canonical != node_id
            and not (refused == canonical and should_create_node(node_id) and not should_create_node(canonical))
            # an old entity still registered next to the canonical one was never adopted by
            # the rewrite (its destination was occupied): suppressing it would strand the
            # automation on an entity nothing instantiates
            and not entity_registry.async_get_entity_id(
                platform.domain, platform.platform_name, f"meshtastic_node_{node_id}"
            )
            and (
                entity_registry.async_get_entity_id(
                    platform.domain, platform.platform_name, f"meshtastic_node_{canonical}"
                )
            )
        ):
            return

        if (
            key
            and notify_node_keys.get(node_id) != key
            and not _notify_owned_by_other(hass, config_entry, entity_registry, node_id)
        ):
            record_notify_node_keys({node_id: key})

        _add_or_update_node_entity(node_id, long_name)

    config_entry.async_on_unload(hass.bus.async_listen(EVENT_MESHTASTIC_API_NODE_UPDATED, _api_node_updated))


def _notify_owned_by_other(
    hass: HomeAssistant, config_entry: MeshtasticConfigEntry, entity_registry: EntityRegistry, node_id: int
) -> bool:
    """
    Whether the global notify entity for a number belongs to another, still-existing entry.

    Its key is that entry's to record: two gateways can hold different peers at one number.
    """
    entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node_id}")
    if entity_id is None or (registry_entry := entity_registry.async_get(entity_id)) is None:
        return False
    owner_id = registry_entry.config_entry_id
    return owner_id not in (None, config_entry.entry_id) and hass.config_entries.async_get_entry(owner_id) is not None


@callback
def _async_name_node_entities(
    entity_registry: EntityRegistry,
    platform: EntityPlatform,
    new_entities: list[MeshtasticNodeNotify],
    renamed: dict[int, str],
) -> None:
    """
    Name node entities so that no two share a name: nodes with the same long name carry their node id.

    Long names on a public mesh are neither unique nor ours to change, and anything that picks a target by name
    (an input_select filled from these entities, for one) cannot cope with two alike.

    The names set here are the entities' own. The registry's `name` belongs to the user and is never written;
    earlier versions did store node names there, so those are cleared. `renamed` holds the previous base name of
    each node whose long name just changed.
    """
    entities = {e.node_id: e for e in platform.domain_entities.values() if isinstance(e, MeshtasticNodeNotify)}
    for entity in new_entities:
        entities.setdefault(entity.node_id, entity)
    with_id = {e.node_id: f"{e.base_name} (!{e.node_id:08x})" for e in entities.values()}
    names = {e.node_id: e.base_name for e in entities.values()}
    # repeated because a long name can itself read like another node's name with its id
    while True:
        counts = Counter(names.values())
        alike = [n for n, name in names.items() if counts[name] > 1 and name != with_id[n]]
        if not alike:
            break
        names.update({n: with_id[n] for n in alike})

    for entity in entities.values():
        name = names[entity.node_id]
        changed = name != entity.name
        entity.set_display_name(name)

        entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, cast("str", entity.unique_id))
        if entity_id is None or (entry := entity_registry.async_get(entity_id)) is None:
            continue
        stored_by_us = [entity.base_name, with_id[entity.node_id]]
        if (previous := renamed.get(entity.node_id)) is not None:
            stored_by_us += [previous, f"{previous} (!{entity.node_id:08x})"]
        changes: dict[str, Any] = {}
        if entry.name in stored_by_us:
            changes["name"] = None
        # settings pages show the registry's copy, which is otherwise only refreshed when the entity is added
        if entity.hass is not None and entry.original_name != name:
            changes["original_name"] = name
        if changes:
            entity_registry.async_update_entity(entity_id, **changes)
        if changed and entity.hass is not None:
            entity.async_write_ha_state()


@callback
async def _add_node_entities(  # noqa: PLR0913
    hass: HomeAssistant,
    config_entry: MeshtasticConfigEntry,
    platform: EntityPlatform,
    entity_registry: EntityRegistry,
    async_add_entities: AddEntitiesCallback,
    record_notify_node_keys: Callable[[Mapping[int, str]], None],
) -> None:
    """Add selected node notification entities using node numbers for missing names."""
    should_create_node = _create_node_entity_filter_factory(config_entry)
    nodes = await config_entry.runtime_data.client.async_get_all_nodes()
    refused_renumbers = config_entry.runtime_data.refused_renumbers

    # a stale pre-renumber DB entry next to its canonical twin gets no entity of its own:
    # the renumber follow already moved the old entity onto the canonical number. When the
    # move was refused and only the old number is selected, the old target is the live one:
    # excluding it as stale would activate neither number, on every reload
    def _notify_registered(num: int) -> bool:
        return (
            entity_registry.async_get_entity_id(platform.domain, platform.platform_name, f"meshtastic_node_{num}")
            is not None
        )

    stale_nums = {
        num
        for num in stale_renumbered_nums(nodes)
        if not (num in refused_renumbers and should_create_node(num) and not should_create_node(refused_renumbers[num]))
        # both numbers registered means the rewrite never adopted the old entity (the
        # canonical id was already taken): suppressing the old number would leave its
        # automation with no live target, on every reload
        and not (
            _notify_registered(num)
            and (canonical := canonical_node_num(node_public_key(nodes.get(num)))) is not None
            and _notify_registered(canonical)
        )
    }
    record_notify_node_keys(
        {
            node_id: key
            for node_id, node_info in nodes.items()
            if node_id not in stale_nums
            and should_create_node(node_id)
            and not _notify_owned_by_other(hass, config_entry, entity_registry, node_id)
            and (key := node_public_key(node_info))
        }
    )
    entities = [
        MeshtasticNodeNotify(node_id=node_id, entity_name=node_info.get("user", {}).get("longName") or str(node_id))
        for node_id, node_info in nodes.items()
        if node_id not in stale_nums and should_create_node(node_id)
    ]
    # a refused renumber whose old number the radio has forgotten still has its entity and
    # its automation: instantiate the old target instead of neither, when the new number
    # is not itself an eligible live target
    filter_names = {el["id"]: el.get("name") for el in config_entry.options.get(CONF_OPTION_FILTER_NODES, [])}
    for old_num, new_num in refused_renumbers.items():
        if old_num in nodes or not should_create_node(old_num):
            continue
        if should_create_node(new_num) and new_num in nodes:
            continue
        name = filter_names.get(old_num)
        if not name:
            old_entity_id = entity_registry.async_get_entity_id(
                platform.domain, platform.platform_name, f"meshtastic_node_{old_num}"
            )
            registry_entry = entity_registry.async_get(old_entity_id) if old_entity_id else None
            original = registry_entry.original_name if registry_entry else None
            name = original.removeprefix("Node ") if original else str(old_num)
        entities.append(MeshtasticNodeNotify(node_id=old_num, entity_name=name))
    new_entities = []
    renamed = {}
    for e in entities:
        registered_entity_id = entity_registry.async_get_entity_id(
            platform.domain, platform.platform_name, cast("str", e.unique_id)
        )
        if registered_entity_id is None or registered_entity_id not in platform.domain_entities:
            new_entities.append(e)
        else:
            existing_entity = cast("MeshtasticNodeNotify", platform.domain_entities[registered_entity_id])
            if existing_entity.base_name != e.base_name:
                renamed[e.node_id] = existing_entity.base_name
                existing_entity.update_from(e)
    _async_name_node_entities(entity_registry, platform, new_entities, renamed)
    if new_entities:
        async_add_entities(new_entities)


CHANNEL_UNIQUE_ID_PREFIX = "meshtastic_channel_"


def _legacy_channel_global_id(channel: Mapping[str, Any]) -> str:
    """Identify a channel by its key alone: the id used before channels were told apart by name."""
    h = hashlib.blake2b(key=b"global_channel_id", digest_size=16)
    h.update(base64.b64decode(channel["settings"]["psk"]))
    return base64.b32encode(h.digest()).decode().rstrip("=")


def _channel_name(channel: Mapping[str, Any]) -> str:
    """Name a channel for the entity: its own name, else the one its key and role stand for."""
    settings = channel["settings"]
    if settings["name"]:
        return settings["name"]
    if settings["psk"] == "AQ==":
        return "Primary Default"
    return "Primary" if channel["role"] == "PRIMARY" else "Secondary"


def _channel_global_id(channel: Mapping[str, Any], channel_id: str) -> str:
    """
    Identify a channel by its key and its firmware channel id: its name, or the modem preset's when it has none.

    The gateway is not part of the id, so one channel on several gateways is one entity.
    """
    h = hashlib.blake2b(key=b"global_channel_id_v2", digest_size=16)
    h.update(base64.b64decode(channel["settings"]["psk"]))
    h.update(b"\0")
    h.update(channel_id.encode())
    return base64.b32encode(h.digest()).decode().rstrip("=")


@callback
def _migrate_legacy_channel_unique_ids(
    entity_registry: EntityRegistry,
    channels: list[Mapping[str, Any]],
    entities: list[MeshtasticChannelNotify],
) -> None:
    """
    Move registry entries that carry a key-only unique id onto the key and name id, in place.

    Channels sharing a key used to share one entry, so which channel an entry stands for is read from its
    stored name, never from the channel order. An entry whose name matches no channel is left alone, as
    for any renamed channel, and the channels get new entities.
    """
    by_legacy_id: dict[str, list[MeshtasticChannelNotify]] = {}
    for channel, entity in zip(channels, entities, strict=True):
        by_legacy_id.setdefault(_legacy_channel_global_id(channel), []).append(entity)

    for legacy_id, group in by_legacy_id.items():
        legacy_entity_id = entity_registry.async_get_entity_id(
            "notify", DOMAIN, f"{CHANNEL_UNIQUE_ID_PREFIX}{legacy_id}"
        )
        if legacy_entity_id is None or (legacy_entry := entity_registry.async_get(legacy_entity_id)) is None:
            continue

        target = next((e for e in group if e.name == legacy_entry.original_name), None)
        if target is None or entity_registry.async_get_entity_id("notify", DOMAIN, cast("str", target.unique_id)):
            continue

        entity_registry.async_update_entity(legacy_entity_id, new_unique_id=cast("str", target.unique_id))


async def _add_channel_entities(
    hass: HomeAssistant,
    config_entry: MeshtasticConfigEntry,
    platform: EntityPlatform,
    entity_registry: EntityRegistry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    if not (
        config_entry.options.get(CONF_OPTION_NOTIFY_PLATFORM, {}).get(
            CONF_OPTION_NOTIFY_PLATFORM_CHANNELS, CONF_OPTION_NOTIFY_PLATFORM_CHANNELS_DEFAULT
        )
    ):
        return

    gateway = await config_entry.runtime_data.client.async_get_own_node()
    channels = [
        channel
        for channel in await config_entry.runtime_data.client.async_get_channels()
        if channel["role"] != "DISABLED"
    ]
    channel_ids = await config_entry.runtime_data.client.async_get_channel_ids()
    entities = [
        MeshtasticChannelNotify(channel, channel_ids[channel["index"]], gateway_node_id=gateway["num"])
        for channel in channels
    ]
    platform = entity_platform.async_get_current_platform()
    entity_registry = er.async_get(hass)

    @callback
    def _remove_gateway_routes() -> None:
        for existing in platform.domain_entities.values():
            if isinstance(existing, MeshtasticChannelNotify):
                existing.remove_gateway(gateway["num"])

    # A gateway that unloads or reloads may come back with other channels, so it takes its routes off entities of
    # other gateways and the channels it has then add theirs back.
    config_entry.async_on_unload(_remove_gateway_routes)
    _migrate_legacy_channel_unique_ids(entity_registry, channels, entities)
    new_entities = []
    for e in entities:
        registered_entity_id = entity_registry.async_get_entity_id(
            platform.domain, platform.platform_name, cast("str", e.unique_id)
        )
        if registered_entity_id is None or registered_entity_id not in platform.domain_entities:
            new_entities.append(e)
        else:
            existing_entity = cast("MeshtasticChannelNotify", platform.domain_entities[registered_entity_id])
            existing_entity.update_from(e)

    if new_entities:
        async_add_entities(new_entities)


class MeshtasticNodeNotify(NotifyEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "mesh_node"

    def __init__(
        self,
        node_id: int,
        entity_name: str | None,
        device_info: DeviceInfo | None = None,
        supported_features: NotifyEntityFeature | None = None,
    ) -> None:
        self._node_id = node_id
        self._attr_unique_id = f"meshtastic_node_{node_id}"
        self._attr_supported_features = supported_features if supported_features is not None else NotifyEntityFeature(0)
        self._attr_device_info = device_info
        self.base_name = f"Node {entity_name}"
        self._attr_name = self.base_name
        self._attr_extra_state_attributes = {"node_id": node_id, "user_id": f"!{node_id:08x}"}

    async def async_send_message(self, message: str, title: str | None = None) -> None:  # noqa: ARG002
        service_data = {
            ATTR_SERVICE_SEND_TEXT_DATA_TEXT: message,
            ATTR_SERVICE_DATA_TO: str(self._node_id),
            ATTR_SERVICE_DATA_ACK: True,
        }

        await self.hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, service_data, blocking=True)

    def update_from(self, entity: MeshtasticNodeNotify) -> None:
        if entity._node_id != self._node_id:
            return

        self.base_name = entity.base_name

    @property
    def node_id(self) -> int:
        return self._node_id

    def set_display_name(self, name: str) -> None:
        self._attr_name = name

    def retarget_node(self, node_id: int) -> None:
        """Follow a renumber in place: the registry entry already moved to the new number."""
        if node_id == self._node_id:
            return
        self._node_id = node_id
        self._attr_unique_id = f"meshtastic_node_{node_id}"
        self._attr_extra_state_attributes = {"node_id": node_id, "user_id": f"!{node_id:08x}"}
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def suggested_object_id(self) -> str | None:
        # without the node id: that only tells display names apart, and entity ids are already made unique
        return f"mesh {self.base_name}"


class MeshtasticChannelNotify(NotifyEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "mesh_channel"

    def __init__(
        self,
        channel: Mapping[str, Any],
        channel_id: str,
        gateway_node_id: int,
        device_info: DeviceInfo | None = None,
        supported_features: NotifyEntityFeature | None = None,
    ) -> None:
        global_channel_id = _channel_global_id(channel, channel_id)
        self._global_channel_id = global_channel_id
        self._attr_unique_id = f"{CHANNEL_UNIQUE_ID_PREFIX}{global_channel_id}"
        self._attr_supported_features = supported_features if supported_features is not None else NotifyEntityFeature(0)
        self._attr_device_info = device_info

        self._attr_name = f"Channel {_channel_name(channel)}"
        self._attr_extra_state_attributes = {}
        self.add_gateway(gateway_node_id, channel["index"])

    async def async_send_message(self, message: str, title: str | None = None) -> None:  # noqa: ARG002
        if not self.gateways:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_available")

        for gateway_node_id in list(self.gateways):
            if (gateway_node_channel_index := self.gateways.get(gateway_node_id)) is None:
                continue
            service_data = {
                ATTR_SERVICE_SEND_TEXT_DATA_TEXT: message,
                ATTR_SERVICE_DATA_FROM: gateway_node_id,
                ATTR_SERVICE_DATA_CHANNEL: gateway_node_channel_index,
                ATTR_SERVICE_DATA_ACK: True,
            }
            try:
                await self.hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, service_data, blocking=True)
            except HomeAssistantError:
                LOGGER.info("Failed to send to channel, trying next gateway", exc_info=True)
            else:
                return

        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="channel_send_failed")

    @property
    def suggested_object_id(self) -> str | None:
        return f"mesh {self._attr_name}"

    def add_gateway(self, gateway_node_id: int, channel_index: int) -> None:
        if "gateways" not in self._attr_extra_state_attributes:
            self._attr_extra_state_attributes["gateways"] = {}

        self._attr_extra_state_attributes["gateways"][gateway_node_id] = channel_index

    def remove_gateway(self, gateway_node_id: int) -> None:
        self._attr_extra_state_attributes.get("gateways", {}).pop(gateway_node_id, None)

    @property
    def gateways(self) -> Mapping[int, int]:
        return MappingProxyType(self._attr_extra_state_attributes.get("gateways", {}))

    def update_from(self, entity: MeshtasticChannelNotify) -> None:
        if entity._global_channel_id != self._global_channel_id:
            return

        for gateway_node_id, channel_index in entity.gateways.items():
            self.add_gateway(gateway_node_id, channel_index)
