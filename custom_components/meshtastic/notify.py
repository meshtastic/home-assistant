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
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_platform
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send

from .aiomeshtastic.interface import ConnectionState
from .api import (
    ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID,
    ATTR_EVENT_MESHTASTIC_API_DATA,
    ATTR_EVENT_MESHTASTIC_API_NODE,
    EVENT_MESHTASTIC_API_NODE_UPDATED,
    MeshtasticApiNoAckError,
)
from .channel_identity import ChannelIdentity, async_current_channel_index, channel_identities
from .const import (
    ATTR_SERVICE_DATA_ACCEPT_REPEAT,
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

SIGNAL_NOTIFY_GATEWAY_UNLOADED = f"{DOMAIN}_notify_gateway_unloaded"


@callback
def _on_other_gateway_unloaded(
    hass: HomeAssistant, config_entry: MeshtasticConfigEntry, add_missing_entities: Callable[[], None]
) -> None:
    """Call add_missing_entities when a gateway has unloaded and taken the entities it shared with it."""

    @callback
    def _gateway_unloaded() -> None:
        if config_entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS):
            add_missing_entities()

    config_entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NOTIFY_GATEWAY_UNLOADED, _gateway_unloaded))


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

    @callback
    def _announce_unload() -> None:
        """Run after the routes of this gateway are gone: unload callbacks run last in, first out."""
        async_dispatcher_send(hass, SIGNAL_NOTIFY_GATEWAY_UNLOADED)

    config_entry.async_on_unload(_announce_unload)

    # keep each notify node's public key, so a firmware 2.8 renumber can be followed at the next
    # setup even for nodes this entry does not select. With notify on all, every new node on the
    # mesh records one, so the writes batch behind a delayed save instead of rewriting the whole
    # store per node; unloading flushes what is still pending, and Home Assistant's final write
    # covers a stop inside the delay
    notify_node_keys = await async_load_notify_node_keys(hass, config_entry.entry_id)
    notify_node_key_store_instance = notify_node_key_store(hass, config_entry.entry_id)
    notify_node_keys_dirty = False

    @callback
    def record_notify_node_keys(new_keys: Mapping[int, str]) -> None:
        nonlocal notify_node_keys_dirty
        changed = {num: key for num, key in new_keys.items() if notify_node_keys.get(num) != key}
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

    await _add_node_entities(config_entry, platform, entity_registry, async_add_entities)
    await _add_channel_entities(hass, config_entry, platform, entity_registry, async_add_entities)

    should_create_node = _create_node_entity_filter_factory(config_entry)
    # targets a live move brought here stay eligible for updates even when only the
    # old number is selected
    moved_targets: set[int] = set()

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
    def _move_notify_entity(old_num: int, node_id: int, long_name: str) -> bool:
        """Move this entry's notify entity at a renumbered peer's old number onto its new one."""
        entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{old_num}")
        if entity_id is None or entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node_id}"):
            return False
        entity_registry.async_update_entity(entity_id, new_unique_id=f"meshtastic_node_{node_id}")
        moved_targets.add(node_id)
        # only the notify entity moves live: the selection stays put, and the key is
        # kept at the old number as well as the new one, so the next setup still
        # migrates the device, the other entities and the selection together instead
        # of recreating them under new ids; setup then drops the old entry
        if key := notify_node_keys.get(old_num):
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
        # would orphan the old entity and block the move at the next setup. The destination
        # must be the key's canonical number, as at setup: a retained alias record carrying
        # the same key must not retarget the automation back, and neither may a number this
        # entry would not create a notify entity for at either end. A destination that already
        # has a device is the collision setup would refuse, so the live path refuses it too:
        # nothing answers at the old number, so no old target is kept live for it
        if (
            key
            and canonical_node_num(key) == node_id
            and not entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node_id}")
        ):
            for old_num, stored_key in list(notify_node_keys.items()):
                if stored_key != key or old_num == node_id:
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
                    continue
                # another gateway's entity is never moved by this entry: a peer shared by
                # two gateways is a known gap, not followed across gateways
                if _notify_owned_by_other(hass, config_entry, entity_registry, old_num):
                    continue
                if _move_notify_entity(old_num, node_id, long_name):
                    if should_create_node(node_id):
                        _add_or_update_node_entity(node_id, long_name)
                    return

        if not should_create_node(node_id) and node_id not in moved_targets:
            return

        # a stale pre-renumber DB entry must not recreate the old entity once the canonical
        # number has one; it targets a number the node no longer answers on
        canonical = canonical_node_num(key)
        if (
            canonical is not None
            and canonical != node_id
            and entity_registry.async_get_entity_id(
                platform.domain, platform.platform_name, f"meshtastic_node_{canonical}"
            )
            # only on matching-key evidence: a missing recorded key proves nothing, as the
            # entity at the canonical number may be another gateway's, for a different radio
            and notify_node_keys.get(canonical) == key
        ):
            return

        if key and not _notify_owned_by_other(hass, config_entry, entity_registry, node_id):
            record_notify_node_keys({node_id: key})

        _add_or_update_node_entity(node_id, long_name)

    config_entry.async_on_unload(hass.bus.async_listen(EVENT_MESHTASTIC_API_NODE_UPDATED, _api_node_updated))

    @callback
    def _add_missing_node_entities() -> None:
        nodes = config_entry.runtime_data.client.get_nodes_view()
        stale_nums = stale_renumbered_nums(nodes)
        for node_id, node_info in nodes.items():
            if node_id in stale_nums or not (should_create_node(node_id) or node_id in moved_targets):
                continue
            entity_id = entity_registry.async_get_entity_id("notify", DOMAIN, f"meshtastic_node_{node_id}")
            if entity_id in platform.domain_entities:
                continue
            if key := node_public_key(node_info):
                record_notify_node_keys({node_id: key})
            _add_or_update_node_entity(node_id, node_info.get("user", {}).get("longName") or str(node_id))

    _on_other_gateway_unloaded(hass, config_entry, _add_missing_node_entities)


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
async def _add_node_entities(
    config_entry: MeshtasticConfigEntry,
    platform: EntityPlatform,
    entity_registry: EntityRegistry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add selected node notification entities using node numbers for missing names."""
    should_create_node = _create_node_entity_filter_factory(config_entry)
    nodes = await config_entry.runtime_data.client.async_get_all_nodes()

    # a stale pre-renumber DB entry next to its canonical twin gets no entity of its own:
    # the renumber follow already moved the old entity onto the canonical number, and
    # nothing answers at the old number. Node keys need no recording here: setup
    # already kept every notify node's key before the platforms loaded
    stale_nums = stale_renumbered_nums(nodes)
    entities = [
        MeshtasticNodeNotify(node_id=node_id, entity_name=node_info.get("user", {}).get("longName") or str(node_id))
        for node_id, node_info in nodes.items()
        if node_id not in stale_nums and should_create_node(node_id)
    ]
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

    def _create_entities(
        channels: list[Mapping[str, Any]], channel_ids: Mapping[int, str]
    ) -> list[MeshtasticChannelNotify]:
        return [
            MeshtasticChannelNotify(channel, channel_ids[channel["index"]], gateway_node_id=gateway["num"])
            for channel in channels
            if channel["role"] != "DISABLED"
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
    _migrate_legacy_channel_unique_ids(entity_registry, channels, _create_entities(channels, channel_ids))

    @callback
    def _add_or_update_entities(entities: list[MeshtasticChannelNotify]) -> None:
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

    _add_or_update_entities(_create_entities(channels, channel_ids))

    client = config_entry.runtime_data.client
    latest = (channels, channel_ids)
    refresh_pending = False

    @callback
    def _refresh_entities() -> None:
        """
        Add the channels the gateway has now, or the last ones known when it is not connected.

        Without waiting for it: entities that still belong to a disabled gateway get disabled right after its unload.
        """
        nonlocal latest, refresh_pending
        current = client.get_channels()
        refresh_pending = current is None or client.connection_state != ConnectionState.CONNECTED
        latest = current or latest
        entities = _create_entities(*latest)
        unique_ids = {e.unique_id for e in entities}
        for existing in platform.domain_entities.values():
            if isinstance(existing, MeshtasticChannelNotify) and existing.unique_id not in unique_ids:
                existing.remove_gateway(gateway["num"])
        _add_or_update_entities(entities)

    @callback
    def _refresh_when_connected() -> None:
        if refresh_pending and client.connection_state == ConnectionState.CONNECTED and client.get_channels():
            _refresh_entities()

    config_entry.async_on_unload(config_entry.runtime_data.coordinator.async_add_listener(_refresh_when_connected))
    _on_other_gateway_unloaded(hass, config_entry, _refresh_entities)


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
            ATTR_SERVICE_DATA_ACCEPT_REPEAT: True,
        }

        try:
            await self.hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, service_data, blocking=True)
        except MeshtasticApiNoAckError as e:
            LOGGER.info("Message to node %s: %s", self._node_id, e)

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
        self._attr_extra_state_attributes = {"gateways": {gateway_node_id: channel["index"]}}
        self._identities: dict[int, ChannelIdentity | None] = {
            gateway_node_id: channel_identities([channel]).get(channel["index"])
        }

    async def async_send_message(self, message: str, title: str | None = None) -> None:  # noqa: ARG002
        if not self.gateways:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_available")

        gone: HomeAssistantError | None = None
        for gateway_node_id in list(self.gateways):
            if (gateway_node_channel_index := self.gateways.get(gateway_node_id)) is None:
                continue
            try:
                service_data = {
                    ATTR_SERVICE_SEND_TEXT_DATA_TEXT: message,
                    ATTR_SERVICE_DATA_FROM: gateway_node_id,
                    ATTR_SERVICE_DATA_CHANNEL: await self._current_index(gateway_node_id, gateway_node_channel_index),
                    ATTR_SERVICE_DATA_ACK: True,
                }
                await self.hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, service_data, blocking=True)
            except MeshtasticApiNoAckError as e:
                LOGGER.info("Message to channel through gateway %s: %s", gateway_node_id, e)
                return
            except HomeAssistantError as err:
                LOGGER.info("Failed to send to channel, trying next gateway", exc_info=True)
                if err.translation_key == "channel_gone":
                    gone = err
            else:
                return

        raise gone or ServiceValidationError(translation_domain=DOMAIN, translation_key="channel_send_failed")

    async def _current_index(self, gateway_node_id: int, channel_index: int) -> int:
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.state not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS):
                continue
            data = getattr(entry, "runtime_data", None)
            if data is not None and data.channels_gateway_num == gateway_node_id:
                return await async_current_channel_index(entry, channel_index, self._identities.get(gateway_node_id))
        return channel_index

    @property
    def suggested_object_id(self) -> str | None:
        return f"mesh {self._attr_name}"

    def add_gateway(self, gateway_node_id: int, channel_index: int, identity: ChannelIdentity | None = None) -> None:
        self._identities[gateway_node_id] = identity
        self._set_gateways({**self.gateways, gateway_node_id: channel_index})

    def remove_gateway(self, gateway_node_id: int) -> None:
        self._identities.pop(gateway_node_id, None)
        self._set_gateways({num: index for num, index in self.gateways.items() if num != gateway_node_id})

    def _set_gateways(self, gateways: dict[int, int]) -> None:
        """Replace the mapping: the state holds the old one, so changing it in place would hide the change."""
        if gateways == self.gateways:
            return
        self._attr_extra_state_attributes = {"gateways": gateways}
        if self.hass is not None:
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return bool(self.gateways)

    @property
    def gateways(self) -> Mapping[int, int]:
        return MappingProxyType(self._attr_extra_state_attributes["gateways"])

    def update_from(self, entity: MeshtasticChannelNotify) -> None:
        if entity._global_channel_id != self._global_channel_id:
            return

        for gateway_node_id, channel_index in entity.gateways.items():
            self.add_gateway(gateway_node_id, channel_index, entity._identities.get(gateway_node_id))
