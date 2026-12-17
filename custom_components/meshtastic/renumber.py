# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Follow nodes whose number changed: firmware 2.8 derives it from the public key."""

from __future__ import annotations

import base64
import binascii
import re
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.storage import Store

from .const import DOMAIN, NOTIFY_NODE_KEYS_SAVE_DELAY, NOTIFY_NODE_KEYS_STORAGE_VERSION

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.core import HomeAssistant

NOTIFY_NODE_UNIQUE_ID_PREFIX = "meshtastic_node_"


@dataclass(frozen=True)
class RenumberOutcome:
    """What one setup's renumber follow did, for the device and notify setup that follow it."""

    followed: dict[int, int] = field(default_factory=dict)
    # moves refused because the destination already has a device: nothing was rewritten for
    # these, so later setup must keep using the old number instead of inferring the move happened
    refused: dict[int, int] = field(default_factory=dict)
    keep_device_nums: set[int] = field(default_factory=set)
    # the gateway itself was refused: its new number's device belongs to another node and
    # must not be repurposed as the gateway device
    gateway_held: bool = False


def canonical_node_num(public_key: str | None) -> int | None:
    if not public_key:
        return None
    try:
        key = base64.b64decode(public_key, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not key:
        return None
    return zlib.crc32(key) & 0xFFFFFFFF


def node_public_key(node: Mapping[str, Any] | None) -> str | None:
    if not node:
        return None
    return node.get("user", {}).get("publicKey") or None


def is_same_gateway(known_num: int | None, known_key: str | None, node: Mapping[str, Any]) -> bool:
    # the key survives a firmware 2.8 renumber, so it outranks the node number when both sides have one
    new_key = node_public_key(node)
    if known_key and new_key:
        return known_key == new_key
    return known_num is not None and node.get("num") == known_num


def find_renumbered_nodes(
    known_keys: Mapping[int, str | None], nodes: Mapping[int, Mapping[str, Any]]
) -> dict[int, int]:
    # a peer is only followed to the crc32 of its own key, so a node reusing a key cannot capture a device
    canonical_by_key = {}
    for num, node in nodes.items():
        key = node_public_key(node)
        if key and canonical_node_num(key) == num:
            canonical_by_key[key] = num

    renumbered = {}
    for old_num, stored_key in known_keys.items():
        key = stored_key or node_public_key(nodes.get(old_num))
        new_num = canonical_by_key.get(key) if key else None
        if new_num is not None and new_num != old_num:
            renumbered[old_num] = new_num
    return renumbered


def stale_renumbered_nums(nodes: Mapping[int, Mapping[str, Any]]) -> set[int]:
    """Return node numbers the DB still holds next to the same node's canonical (renumbered) entry."""
    stale = set()
    for num, node in nodes.items():
        key = node_public_key(node)
        canonical = canonical_node_num(key)
        if key and canonical is not None and canonical != num and node_public_key(nodes.get(canonical)) == key:
            stale.add(num)
    return stale


def rewrite_unique_id(unique_id: str, renumbered: Mapping[int, int]) -> str:
    for old_num, new_num in renumbered.items():
        unique_id = re.sub(rf"(?<=_){old_num}(?=_|$)", str(new_num), unique_id)
    return unique_id


def notify_node_num(unique_id: str) -> int | None:
    """Return the node number a notify entity's global unique id targets, if it is one."""
    if not unique_id.startswith(NOTIFY_NODE_UNIQUE_ID_PREFIX):
        return None
    suffix = unique_id[len(NOTIFY_NODE_UNIQUE_ID_PREFIX) :]
    return int(suffix) if suffix.isdigit() else None


def notify_node_key_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    """
    Return the store keeping one entry's notify node keys.

    Callers that record keys over time keep the instance: a delayed save pending on it is
    flushed by an immediate save on the same instance, and by Home Assistant's final write
    when it stops.
    """
    return Store(hass, NOTIFY_NODE_KEYS_STORAGE_VERSION, f"{DOMAIN}.notify_node_keys.{entry_id}", private=True)


def _notify_node_keys_data(keys: Mapping[int, str]) -> dict[str, Any]:
    return {"nodes": [{"id": num, "public_key": keys[num]} for num in sorted(keys)]}


async def async_load_notify_node_keys(hass: HomeAssistant, entry_id: str) -> dict[int, str]:
    data = await notify_node_key_store(hass, entry_id).async_load() or {}
    keys: dict[int, str] = {}
    for node in data.get("nodes", []):
        if isinstance(node, dict) and isinstance(node.get("id"), int) and isinstance(node.get("public_key"), str):
            keys[node["id"]] = node["public_key"]
    return keys


async def async_owner_notify_node_keys(hass: HomeAssistant, owner_id: str) -> dict[int, str]:
    """
    Return the keys a notify entity's owning entry recorded, pending ones included.

    A loaded owner's keys live in its runtime data and can be ahead of the persisted store
    by one batched save; reading only the store would miss a peer it just discovered and
    refuse a shared move that its own records authorize. An unloaded owner has only the store.
    """
    owner = hass.config_entries.async_get_entry(owner_id)
    live_keys = getattr(getattr(owner, "runtime_data", None), "notify_node_keys", None)
    if live_keys:
        return dict(live_keys)
    return await async_load_notify_node_keys(hass, owner_id)


async def async_save_notify_node_keys(
    hass: HomeAssistant,
    entry_id: str,
    keys: Mapping[int, str],
    store: Store[dict[str, Any]] | None = None,
) -> None:
    await (store or notify_node_key_store(hass, entry_id)).async_save(_notify_node_keys_data(keys))


def delay_save_notify_node_keys(store: Store[dict[str, Any]], keys: Mapping[int, str]) -> None:
    """Schedule a batched write of the keys; the callback reads them when the write happens."""
    store.async_delay_save(lambda: _notify_node_keys_data(keys), NOTIFY_NODE_KEYS_SAVE_DELAY)


async def async_remove_notify_node_keys(hass: HomeAssistant, entry_id: str) -> None:
    await notify_node_key_store(hass, entry_id).async_remove()
