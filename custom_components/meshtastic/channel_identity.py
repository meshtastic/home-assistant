# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Keep an entity of a channel on that channel when the radio's channels move to other slots."""

from __future__ import annotations

import base64
import hashlib
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .aiomeshtastic.interface import ConnectionState
from .const import DOMAIN, ENTITY_OPTION_CHANNEL, LOGGER
from .entity import GatewayChannelEntity

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from homeassistant.core import HomeAssistant

    from .api import MeshtasticApiClient
    from .data import MeshtasticConfigEntry


_DEFAULT_KEY = bytes.fromhex("d4f1bb3a20290759f0bcffabcf4e6901")
_AES128_BYTES = 16
_AES256_BYTES = 32


class ChannelIdentity(NamedTuple):
    name: str
    key: str  # a digest, as identities are kept in the entity registry

    @classmethod
    def of(cls, name: str, key: bytes) -> ChannelIdentity:
        return cls(name, hashlib.blake2b(key, key=b"channel_identity", digest_size=16).hexdigest())


def _psk(channel: Mapping[str, Any]) -> bytes:
    return base64.b64decode(channel["settings"].get("psk", ""))


def _expanded_key(psk: bytes) -> bytes:
    """Return the key firmware makes of a stored one: a single byte stands for a default key or none, 0 fills up."""
    if len(psk) == 1:
        return _DEFAULT_KEY[:-1] + bytes([(_DEFAULT_KEY[-1] + psk[0] - 1) % 256]) if psk[0] else b""
    if not psk or len(psk) == _AES128_BYTES:
        return psk
    return psk.ljust(_AES128_BYTES if len(psk) < _AES128_BYTES else _AES256_BYTES, b"\0")


async def async_channels_on_air(
    client: MeshtasticApiClient, channels: Iterable[Mapping[str, Any]]
) -> dict[int, ChannelIdentity]:
    """
    Return each enabled channel by slot with the name and key firmware uses for it, to compare it between gateways.

    By the rules of ``Channels::getName`` and ``Channels::getKey``: a channel without a name is named after the modem
    preset, and a secondary one without a key uses that of the primary channel.
    """
    names = await client.async_get_channel_ids()
    enabled = [channel for channel in channels if channel["role"] != "DISABLED"]
    primary_psk = next((_psk(channel) for channel in enabled if channel["role"] == "PRIMARY"), b"")
    return {
        channel["index"]: ChannelIdentity.of(
            channel["settings"].get("name") or names.get(channel["index"], ""),
            _expanded_key(_psk(channel) or primary_psk),
        )
        for channel in enabled
    }


def channel_identities(channels: Iterable[Mapping[str, Any]]) -> dict[int, ChannelIdentity]:
    """Return the identity of each enabled channel by slot."""
    return {
        channel["index"]: ChannelIdentity.of(channel["settings"].get("name", ""), _psk(channel))
        for channel in channels
        if channel["role"] != "DISABLED"
    }


def follow_channels(
    known: Mapping[int, ChannelIdentity], current: Mapping[int, ChannelIdentity]
) -> dict[int, int | None]:
    """
    Return the slot each known channel is in now, by its known slot; None when it is gone.

    A channel is found by name and key in any slot. One that is not found counts as renamed or given a new key when
    the channel in its slot still has the other of the two and is not a known one itself. Having no name in common only
    counts for the primary channel, which is always in slot 0.
    """
    slots: dict[int, int | None] = {slot: slot for slot, channel in known.items() if current.get(slot) == channel}
    free = {slot: channel for slot, channel in current.items() if slot not in slots}
    for slot, channel in known.items():
        if slot not in slots and (moved_to := next((s for s, c in free.items() if c == channel), None)) is not None:
            slots[slot] = moved_to
            del free[moved_to]
    for slot, channel in known.items():
        if slot not in slots:
            edited = free.get(slot)
            same_name = edited is not None and edited.name == channel.name and (channel.name != "" or slot == 0)
            same = same_name or (edited is not None and edited.key == channel.key)
            slots[slot] = slot if same else None
    return slots


async def async_current_channel_index(
    entry: MeshtasticConfigEntry, index: int, identity: ChannelIdentity | None = None
) -> int:
    """
    Return the slot that now has the channel which was in slot ``index`` when the entities were set up.

    ``identity`` is that channel when the caller knows it, as the channels can change while the platforms are set up.
    """
    known = entry.runtime_data.channels
    if identity is not None:
        known = {slot: channel for slot, channel in known.items() if channel != identity} | {index: identity}
    if index not in known:
        return index
    return _slot_now(index, known, channel_identities(await entry.runtime_data.client.async_get_channels()))


def _slot_now(index: int, known: Mapping[int, ChannelIdentity], current: Mapping[int, ChannelIdentity]) -> int:
    slot = follow_channels(known, current)[index]
    if slot is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="channel_gone",
            translation_placeholders={"channel": known[index].name or str(index)},
        )
    return slot


async def async_same_channel_index(
    client: MeshtasticApiClient, owner: MeshtasticConfigEntry, index: int, entity_id: str
) -> int:
    """
    Return the slot in which a gateway has the channel an entity of another gateway stands for.

    The entity's own gateway tells which channel that is now. When it cannot, the channel it had at setup counts.
    """
    known = owner.runtime_data.channels
    channel = owner.runtime_data.channels_on_air.get(index)
    owner_client = owner.runtime_data.client
    if index in known and owner_client.connection_state == ConnectionState.CONNECTED:
        try:
            on_owner = await owner_client.async_get_channels()
            on_air = await async_channels_on_air(owner_client, on_owner)
        except HomeAssistantError as e:
            LOGGER.debug("Using the channel known from setup for %s: %s", entity_id, e)
        else:
            channel = on_air[_slot_now(index, known, channel_identities(on_owner))]
    current = await async_channels_on_air(client, await client.async_get_channels())
    slot = next((s for s, c in current.items() if c == channel), None)
    if slot is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="channel_not_on_gateway",
            translation_placeholders={"entity_id": entity_id},
        )
    return slot


@callback
def async_follow_moved_channels(
    hass: HomeAssistant, entry_id: str, gateway_num: int, current: Mapping[int, ChannelIdentity]
) -> None:
    """
    Move the entities of channels that changed slot onto the unique id of the new one.

    An entity whose slot was taken over by another channel is removed, so that channel gets an entity of its own. It
    is given another unique id first, because Home Assistant restores a removed entity when its unique id returns.

    An entity without a stored channel, from an earlier version, stands for the channel in its slot unless another
    entity is known to. Channels are stored for disabled entities as well, which are never added.
    """
    registry = er.async_get(hass)
    prefix = GatewayChannelEntity.build_unique_id(entry_id, gateway_num, 0).removesuffix("0")
    entity_ids = {}
    known = {}
    for entry in er.async_entries_for_config_entry(registry, entry_id):
        if entry.domain != DOMAIN or not entry.unique_id.startswith(prefix):
            continue
        index = int(entry.unique_id.removeprefix(prefix))
        entity_ids[index] = entry.entity_id
        options: Mapping[str, Any] = entry.options.get(DOMAIN, {})
        if stored := options.get(ENTITY_OPTION_CHANNEL):
            known[index] = ChannelIdentity(**stored)

    slots = follow_channels(known, current)
    taken = set(slots.values())
    slots.update({index: None if index in taken else index for index in entity_ids if index not in known})

    moved = {}
    for index, slot in slots.items():
        if slot is None:
            if index in current:
                unique_id = GatewayChannelEntity.build_unique_id(entry_id, gateway_num, index)
                registry.async_update_entity(entity_ids[index], new_unique_id=f"{unique_id}_replaced")
                registry.async_remove(entity_ids[index])
        elif slot != index:
            moved[entity_ids[index]] = GatewayChannelEntity.build_unique_id(entry_id, gateway_num, slot)
    for entity_id, unique_id in moved.items():
        registry.async_update_entity(entity_id, new_unique_id=f"{unique_id}_moving")
    for entity_id, unique_id in moved.items():
        registry.async_update_entity(entity_id, new_unique_id=unique_id)
    for index, slot in slots.items():
        if slot is not None and slot in current:
            channel = {ENTITY_OPTION_CHANNEL: current[slot]._asdict()}
            registry.async_update_entity_options(entity_ids[index], DOMAIN, channel)
