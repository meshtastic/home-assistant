# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import asyncio
import base64
import hashlib
from copy import deepcopy
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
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
    async_save_notify_node_keys,
    canonical_node_num,
    node_public_key,
    stale_renumbered_nums,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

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


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeshtasticConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    entity_registry = er.async_get(hass)
    platform = entity_platform.async_get_current_platform()

    # keep each notify node's public key, so a firmware 2.8 renumber can be followed at the next
    # setup even for nodes this entry does not select
    notify_node_keys = await async_load_notify_node_keys(hass, config_entry.entry_id)
    notify_node_keys_lock = asyncio.Lock()

    async def record_notify_node_keys(new_keys: Mapping[int, str]) -> None:
        async with notify_node_keys_lock:
            changed = {num: key for num, key in new_keys.items() if notify_node_keys.get(num) != key}
            if changed:
                notify_node_keys.update(changed)
                await async_save_notify_node_keys(hass, config_entry.entry_id, notify_node_keys)

    await _add_node_entities(hass, config_entry, platform, entity_registry, async_add_entities, record_notify_node_keys)
    await _add_channel_entities(hass, config_entry, platform, entity_registry, async_add_entities)

    should_create_node = _create_node_entity_filter_factory(config_entry)
    refused_renumbers = config_entry.runtime_data.refused_renumbers if config_entry.runtime_data else {}

    @callback
    def _api_node_updated(event: Event) -> None:
        event_data = cast("dict[str, Any]", deepcopy(event.data))
        config_entry_id = event_data.pop(ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID, None)
        if config_entry_id != config_entry.entry_id:
            return
        node_id = cast("int", event_data.get(ATTR_EVENT_MESHTASTIC_API_NODE, None))
        node_info = cast("dict[str, Any]", event_data.get(ATTR_EVENT_MESHTASTIC_API_DATA, None))

        if not should_create_node(node_id):
            return

        if "user" not in node_info or "longName" not in node_info["user"]:
            return

        # a stale pre-renumber DB entry must not recreate the old entity once the canonical
        # number has one; it targets a number the node no longer answers on. A refused renumber
        # is the exception: the move never happened, so the old selected target stays the live one
        key = node_public_key(node_info)
        canonical = canonical_node_num(key)
        refused = refused_renumbers.get(node_id)
        if (
            canonical is not None
            and canonical != node_id
            and not (refused == canonical and should_create_node(node_id) and not should_create_node(canonical))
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
            config_entry.async_create_background_task(
                hass, record_notify_node_keys({node_id: key}), name="meshtastic notify node key"
            )

        entity = MeshtasticNodeNotify(node_id=node_id, entity_name=f"{node_info['user']['longName']}")
        registered_entity_id = entity_registry.async_get_entity_id(
            platform.domain, platform.platform_name, cast("str", entity.unique_id)
        )
        if registered_entity_id is None or registered_entity_id not in platform.domain_entities:
            async_add_entities([entity])
        else:
            existing_entity = cast("MeshtasticNodeNotify", platform.domain_entities[registered_entity_id])
            if existing_entity.name != entity.name:
                existing_entity.update_from(entity)
                entity_registry.async_update_entity(registered_entity_id, name=entity.name)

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
async def _add_node_entities(  # noqa: PLR0913
    hass: HomeAssistant,
    config_entry: MeshtasticConfigEntry,
    platform: EntityPlatform,
    entity_registry: EntityRegistry,
    async_add_entities: AddEntitiesCallback,
    record_notify_node_keys: Callable[[Mapping[int, str]], Awaitable[None]],
) -> None:
    """Add selected node notification entities using node numbers for missing names."""
    should_create_node = _create_node_entity_filter_factory(config_entry)
    nodes = await config_entry.runtime_data.client.async_get_all_nodes()
    refused_renumbers = config_entry.runtime_data.refused_renumbers
    # a stale pre-renumber DB entry next to its canonical twin gets no entity of its own:
    # the renumber follow already moved the old entity onto the canonical number. When the
    # move was refused and only the old number is selected, the old target is the live one:
    # excluding it as stale would activate neither number, on every reload
    stale_nums = {
        num
        for num in stale_renumbered_nums(nodes)
        if not (num in refused_renumbers and should_create_node(num) and not should_create_node(refused_renumbers[num]))
    }
    await record_notify_node_keys(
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
    new_entities = []
    for e in entities:
        registered_entity_id = entity_registry.async_get_entity_id(
            platform.domain, platform.platform_name, cast("str", e.unique_id)
        )
        if registered_entity_id is None or registered_entity_id not in platform.domain_entities:
            new_entities.append(e)
        else:
            existing_entity = cast("MeshtasticNodeNotify", platform.domain_entities[registered_entity_id])
            if existing_entity.name != e.name:
                existing_entity.update_from(e)
                entity_registry.async_update_entity(registered_entity_id, name=e.name)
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
        self._attr_name = f"Node {entity_name}"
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

        self._attr_name = entity._attr_name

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
        return f"mesh {self._attr_name}"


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
