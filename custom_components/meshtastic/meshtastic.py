# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

"""
The `meshtastic` entity platform: the gateway, its channels and its direct messages.

`EntityComponent.async_setup_entry` loads this module, so the entities are added through a platform bound to
the config entry and HA attaches them and their devices to it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.logbook import DOMAIN as LOGBOOK_DOMAIN
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .channel_identity import async_channels_on_air, async_follow_moved_channels, channel_identities
from .const import DOMAIN
from .entity import GatewayChannelEntity, GatewayDirectMessageEntity, GatewayEntity
from .field_metadata import without_sensitive_channel, without_sensitive_local_config, without_sensitive_module_config
from .renumber import gateway_entity_nums

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .data import MeshtasticConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: MeshtasticConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create gateway and channel entities even when gateway user metadata is incomplete."""
    client = config_entry.runtime_data.client
    # Gateway, channel and messages entities are persisted identity
    # evidence: their number is read back as the known gateway number, and
    # a sole entity number overrides a numeric unique id when no key is
    # saved. An unproven load (a keyed gateway at a different number with
    # no saved key, say) must not create them at its number, or the arrival
    # becomes the known number and the gateway at the known number is
    # locked out. Entities already standing at this number are only
    # re-added, leaving no new evidence, so they still load live; when
    # their device is gone they re-add without one, because recreating it
    # would leave a new via-device-less device behind as evidence. A
    # same-key renumber pinned on a reconnect after setup captured its
    # proof but before this platform reads the radio moves the runtime
    # proven number with the pin, so the verified gateway still gets its
    # entities at the new number instead of finishing setup with none.
    # A pin landing while this platform reads the radio or its config is
    # a newer verified generation than the snapshot in hand, so the reads
    # retry from the pinned gateway instead of committing entities for
    # the stale number, or omitting the pinned gateway's entities when
    # the snapshot was an unproven arrival the pin superseded
    while True:
        proven_before = config_entry.runtime_data.proven_gateway_num
        gateway_node = await client.async_get_own_node()
        gateway_num = gateway_node.get("num")
        if gateway_num is None:
            return
        proven_gateway_num = config_entry.runtime_data.proven_gateway_num
        if proven_gateway_num not in (proven_before, gateway_num):
            continue
        unproven = gateway_num != proven_gateway_num
        if unproven and gateway_num not in gateway_entity_nums(
            config_entry.entry_id,
            (e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), config_entry.entry_id)),
        ):
            return
        local_config = await client.async_get_node_local_config()
        module_config = await client.async_get_node_module_config()
        channels = await client.async_get_channels()
        channels_on_air = await async_channels_on_air(client, channels)
        if config_entry.runtime_data.proven_gateway_num == proven_gateway_num:
            break

    identities = channel_identities(channels)
    config_entry.runtime_data.channels = identities
    config_entry.runtime_data.channels_on_air = channels_on_air
    config_entry.runtime_data.channels_gateway_num = gateway_num
    if not unproven:
        async_follow_moved_channels(hass, config_entry.entry_id, gateway_num, identities)

    gateway_node_entity = GatewayEntity(
        config_entry_id=config_entry.entry_id,
        node=gateway_node["num"],
        long_name=gateway_node.get("user", {}).get("longName") or str(gateway_node["num"]),
        short_name=gateway_node.get("user", {}).get("shortName", ""),
        # state attributes reach the recorder, backups and every API client, so secrets never go in
        local_config=without_sensitive_local_config(local_config),
        module_config=without_sensitive_module_config(module_config),
    )
    has_logbook = LOGBOOK_DOMAIN in hass.config.all_components
    gateway_direct_message = GatewayDirectMessageEntity(
        config_entry_id=config_entry.entry_id,
        gateway_node=gateway_node["num"],
        gateway_entity=gateway_node_entity,
        has_logbook=has_logbook,
    )
    channel_entities = [
        GatewayChannelEntity(
            config_entry_id=config_entry.entry_id,
            gateway_node=gateway_node["num"],
            gateway_entity=gateway_node_entity,
            index=channel["index"],
            name=channel["settings"]["name"],
            primary=channel["role"] == "PRIMARY",
            secondary=channel["role"] == "SECONDARY",
            settings=channel["settings"],
            has_logbook=has_logbook,
            identity=None if unproven else identities[channel["index"]],
        )
        for channel in map(without_sensitive_channel, channels)
        if channel["role"] != "DISABLED"
    ]

    entities = [gateway_node_entity, gateway_direct_message, *channel_entities]
    if unproven and (
        dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(gateway_num)), config_entry.entry_id) is None
    ):
        for entity in entities:
            entity.detach_from_device()
    for entity in entities:
        # with a device attached HA prefixes the device name to a base object id; a preset entity id is used verbatim
        entity.entity_id = f"{DOMAIN}.{slugify(entity.suggested_object_id)}"
    async_add_entities(entities)
