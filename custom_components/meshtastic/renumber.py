# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Follow nodes whose number changed: firmware 2.8 derives it from the public key."""

from __future__ import annotations

import base64
import binascii
import re
import zlib
from typing import TYPE_CHECKING, Any

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from .const import (
    CONF_GATEWAY_NODE_NUM,
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    DOMAIN,
    NOTIFY_NODE_KEYS_SAVE_DELAY,
    NOTIFY_NODE_KEYS_STORAGE_VERSION,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

NOTIFY_NODE_UNIQUE_ID_PREFIX = "meshtastic_node_"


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


# the entity classes that belong to the gateway itself, as MeshtasticDeviceClass
# names them in entity.py: their unique ids are {entry_id}_{class}_{node}[_...]
_GATEWAY_ENTITY_CLASSES = frozenset({"gateway", "channel", "messages"})


def gateway_entity_nums(entry_id: str, unique_ids: Iterable[str]) -> set[int]:
    """Return the node numbers an entry's gateway, channel and messages entities carry."""
    prefix = f"{entry_id}_"
    nums = set()
    for unique_id in unique_ids:
        if not unique_id.startswith(prefix):
            continue
        parts = unique_id[len(prefix) :].split("_")
        if len(parts) >= 2 and parts[0] in _GATEWAY_ENTITY_CLASSES and parts[1].isdigit():  # noqa: PLR2004
            nums.add(int(parts[1]))
    return nums


def stored_gateway_node_num(entry: ConfigEntry) -> int | None:
    """Return the confirmed gateway number stored with the entry, if it has one."""
    stored_num = entry.data.get(CONF_GATEWAY_NODE_NUM)
    return stored_num if isinstance(stored_num, int) else None


def known_gateway_node_num(hass: HomeAssistant, entry: ConfigEntry) -> int | None:
    """
    Return the gateway node number an entry was set up for, from persisted evidence.

    The confirmed number stored with the entry wins over every other
    trace: it is written only for a gateway identity that was proven or
    explicitly confirmed (creation, reconfigure, Supervisor move, a
    proven setup or reconnect pin), or to preserve the number that was
    known before a heuristic renumber moved the gateway entities without
    proving the new one. Keeping it independently of the unique id is
    what survives a proven renumber onto a number another entry owns as
    its unique id, where the unique id deliberately stays at the old
    number while the entities move, and a heuristic move on a legacy
    entry with no numeric unique id, where the moved entities would
    otherwise become the only evidence and prove the arrival on the next
    load. Entries predating the stored number fall back to the traces
    below. Created entries carry the number as their unique id, but a legacy entry's
    unique id may be an endpoint or nothing, and a renumber can leave a numeric
    unique id stale. The gateway's own entities are the next evidence: they are
    created at the number the gateway actually reported at setup. When the two
    disagree and a key is saved, the unique id wins: it was confirmed
    alongside that key (creation, reconfigure, Supervisor move, a proven
    renumber), so it is explicit confirmation, where entities are
    historical evidence a renumber may not have rewritten yet -- entities
    still sitting at the number the key renumbers to must not override a
    different number reconfigure just confirmed for that same key, or a
    keyless reload refuses the gateway reconfigure accepted. Without a
    saved key, key saving was gated on the unique id matching, so entities
    at a different number mean the unique id is the stale half. A selected node
    carrying the saved key, then a lone gateway device (selected peers point
    at it as their via device, the gateway itself has none), fill in when
    neither the unique id nor the entities know a number. A lone device does
    not break a conflict between gateway entities at two numbers, though: it
    may have been created by an earlier load the evidence never proved, so
    letting it resolve the conflict would make that load proof after the
    fact. Conflicted entities with nothing else resolving them know no
    number (see gateway_evidence_conflicted).
    """
    if (stored_num := stored_gateway_node_num(entry)) is not None:
        return stored_num
    unique_num = int(entry.unique_id) if entry.unique_id and entry.unique_id.isdigit() else None
    saved_key = entry.data.get(CONF_GATEWAY_PUBLIC_KEY)
    entity_registry = er.async_get(hass)
    entity_nums = gateway_entity_nums(
        entry.entry_id,
        (e.unique_id for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)),
    )
    canonical = canonical_node_num(saved_key)
    if len(entity_nums) == 1:
        entity_num: int | None = next(iter(entity_nums))
    elif entity_nums and canonical in entity_nums:
        # a refused renumber can leave gateway entities at both numbers; the
        # entry follows the gateway to the number its key renumbers to
        entity_num = canonical
    else:
        entity_num = None
    known_num: int | None
    if entity_num is not None and unique_num is not None and entity_num != unique_num:
        known_num = unique_num if saved_key else entity_num
    else:
        known_num = entity_num if entity_num is not None else unique_num
    if known_num is None and saved_key:
        known_num = next(
            (
                el["id"]
                for el in entry.options.get(CONF_OPTION_FILTER_NODES, [])
                if el.get("public_key") == saved_key and isinstance(el.get("id"), int)
            ),
            None,
        )
    if known_num is None and len(entity_nums) <= 1:
        device_nums = {
            int(ident)
            for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
            if device.via_device_id is None
            for domain, ident in device.identifiers
            if domain == DOMAIN and ident.isdigit()
        }
        known_num = next(iter(device_nums)) if len(device_nums) == 1 else None
    return known_num


def gateway_evidence_conflicted(entity_nums: Collection[int], known_num: int | None) -> bool:
    """
    Return whether persisted gateway evidence conflicts without resolving.

    Gateway entities at two numbers (a refused renumber can leave them at
    both) prove neither number when nothing else resolves them: no numeric
    unique id, no saved key renumbering to one of them, no selected node
    carrying the saved key, and a lone device is not allowed to break the
    tie. A keyless gateway then cannot prove itself at either number, and
    no gateway's arrival may be persisted as the entry's identity; only a
    key matching the saved key proves the gateway and repairs the entry.
    """
    return len(entity_nums) > 1 and known_num is None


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
    """Return the notify node keys kept for one entry, by node number."""
    data = await notify_node_key_store(hass, entry_id).async_load() or {}
    keys: dict[int, str] = {}
    for node in data.get("nodes", []):
        if isinstance(node, dict) and isinstance(node.get("id"), int) and isinstance(node.get("public_key"), str):
            keys[node["id"]] = node["public_key"]
    return keys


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
