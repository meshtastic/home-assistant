# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import base64
import time
from collections.abc import Collection, Mapping
from copy import deepcopy
from datetime import timedelta
from functools import wraps
from typing import TYPE_CHECKING, Any, cast

from google.protobuf.message import DecodeError
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .aiomeshtastic.interface import ConnectionState
from .aiomeshtastic.packet import node_info_defaults
from .aiomeshtastic.protobuf import mesh_pb2
from .api import (
    ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID,
    ATTR_EVENT_MESHTASTIC_API_DATA,
    ATTR_EVENT_MESHTASTIC_API_NODE,
    EVENT_MESHTASTIC_API_NODE_UPDATED,
    EVENT_MESHTASTIC_API_PACKET,
    EVENT_MESHTASTIC_API_POSITION,
    EVENT_MESHTASTIC_API_TELEMETRY,
    EventMeshtasticApiTelemetryType,
    MeshtasticApiClientError,
)
from .const import CONF_OPTION_FILTER_NODES, DOMAIN, LOGGER
from .field_metadata import is_placeholder_user

if TYPE_CHECKING:
    from collections.abc import MutableMapping
    from datetime import datetime

    from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, _DataT

    from .data import MeshtasticConfigEntry

# A radio serves one API client at a time, so a second client (even a TCP probe) makes it drop ours and
# we reconnect within a few seconds. Entities stay available through that; longer outages mark them
# unavailable.
GATEWAY_LINK_GRACE_PERIOD = timedelta(seconds=15)


def meshtastic_api_event_callback(f):  # noqa: ANN001, ANN201
    @wraps(f)
    async def wrapper(self: MeshtasticDataUpdateCoordinator, event: Event[_DataT]):  # noqa: ANN202
        try:
            if self.config_entry is None or self._gateway_unavailable:
                # while unavailable the node DB is refreshed in one go once the link is back
                return None

            event_data = cast("dict[str, Any]", deepcopy(event.data))
            config_entry_id = event_data.pop(ATTR_EVENT_MESHTASTIC_API_CONFIG_ENTRY_ID, None)
            if config_entry_id != self.config_entry.entry_id:
                return None

            if self.data is None:
                if not self._logged_preinit_event_drop:
                    self._logger.debug("Received event before coordinator initialization; dropping pre-init events")
                    self._logged_preinit_event_drop = True
                return None

            node_id = event_data.get(ATTR_EVENT_MESHTASTIC_API_NODE, None)
            if node_id is None or (node_id not in self.data and node_id not in self._selected_node_nums()):
                # Expected for every mesh node excluded by the node filter, which is
                # most of them on a busy mesh. Logging it drowns out everything else.
                # A selected node missing from the data is different: a reboot can
                # rebuild the node DB without it, and its next announcement is how
                # it rejoins instead of staying dropped until the hourly poll.
                return None

            data = event_data.get(ATTR_EVENT_MESHTASTIC_API_DATA, None)
            if data is None:
                self._logger.debug("Event did not contain data")
                return None

            additional_event_data = {
                k: v
                for k, v in event_data.items()
                if k not in [ATTR_EVENT_MESHTASTIC_API_NODE, ATTR_EVENT_MESHTASTIC_API_DATA]
            }

            return await f(self, node_id, data, **additional_event_data)
        except Exception:
            self._logger.warning("Failed to handle meshtastic api event", exc_info=True)

    return wrapper


# keyed by node number; each value is the node's MessageToDict output
NodeData = dict[int, dict[str, Any]]


class MeshtasticDataUpdateCoordinator(DataUpdateCoordinator[NodeData]):
    config_entry: MeshtasticConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: MeshtasticConfigEntry,
    ) -> None:
        super().__init__(
            hass=hass,
            logger=LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(hours=1),
        )
        self._logger = LOGGER.getChild(self.__class__.__name__)
        self._link_down = False
        self._link_lost = False
        self._gateway_unavailable = False
        self._link_generation = 0
        self._cancel_link_grace: CALLBACK_TYPE | None = None
        self._logged_preinit_event_drop = False
        # selected node numbers, memoised on the options object they came from:
        # every event for an unselected node asks, and on a busy mesh that is
        # most events, so rebuilding the list each time is wasted work. Options
        # are replaced wholesale when they change, and holding the object here
        # keeps the identity check honest.
        self._selected_node_nums_cache: tuple[Mapping[str, Any], frozenset[int]] | None = None
        # receipt evidence for selected nodes with no entry yet, or whose
        # announcement names a replacement the staged commit has not
        # published yet: the generic packet event lands first, and its
        # receipt must survive, under the announcing key, until then.
        # Several peers can announce at one number during the staged
        # window, so each key keeps its own receipt; a keyless packet's
        # receipt is kept apart under None
        self._pending_receipts: dict[int, dict[str | None, int]] = {}
        # the last known key that owned each peer's retained readings,
        # tracked apart from the advertised key: a keyless update removes
        # publicKey but keeps the readings, and a different key claiming
        # the number afterwards must not merge them back in. The removed
        # key itself is never restored to the record
        self._peer_reading_owners: dict[int, str] = {}
        self._remove_event_listeners = []
        self._remove_event_listeners.append(
            hass.bus.async_listen(EVENT_MESHTASTIC_API_NODE_UPDATED, self._api_node_updated)
        )
        self._remove_event_listeners.append(hass.bus.async_listen(EVENT_MESHTASTIC_API_TELEMETRY, self._api_telemetry))
        self._remove_event_listeners.append(hass.bus.async_listen(EVENT_MESHTASTIC_API_POSITION, self._api_position))
        self._remove_event_listeners.append(hass.bus.async_listen(EVENT_MESHTASTIC_API_PACKET, self._api_packet))

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        self._cancel_link_grace_timer()

        for remove_listener in self._remove_event_listeners:
            try:
                remove_listener()
            except Exception:
                self._logger.debug("Could not remove event listeners", exc_info=True)

    @property
    def gateway_available(self) -> bool:
        """Whether the gateway link is up, or down for less than the grace period."""
        return not self._link_lost

    @property
    def link_generation(self) -> int:
        """How often the gateway came back, also from an outage shorter than the grace period such as a restart."""
        return self._link_generation

    @callback
    def async_connection_state_changed(self, state: ConnectionState) -> None:
        if state == ConnectionState.CONNECTED:
            was_down = self._link_down
            self._link_down = False
            self._cancel_link_grace_timer()
            if was_down:
                self._link_generation += 1
            if self._link_lost:
                self._link_lost = False
                self.async_update_listeners()
            if was_down:
                # a restart after a radio reboot clears and rebuilds the node DB even when it answers
                # inside the grace period, so the pre-drop data is stale either way; refresh it in one
                # go instead of waiting for the hourly poll (events for nodes it does not hold are dropped)
                self.hass.async_create_background_task(
                    self._async_recover_gateway(self._link_generation), name="meshtastic gateway recover"
                )
            return

        self._link_down = True
        if not self._link_lost and self._cancel_link_grace is None:
            self._logger.debug("Gateway link is %s, waiting for a reconnect before marking unavailable", state)
            self._cancel_link_grace = async_call_later(
                self.hass, GATEWAY_LINK_GRACE_PERIOD.total_seconds(), self._async_gateway_link_grace_expired
            )

    def _cancel_link_grace_timer(self) -> None:
        if self._cancel_link_grace is not None:
            self._cancel_link_grace()
            self._cancel_link_grace = None

    @callback
    def _async_gateway_link_grace_expired(self, _now: datetime) -> None:
        self._cancel_link_grace = None
        if not self._link_down:
            return

        self._link_lost = True
        if not self._gateway_unavailable:
            self._gateway_unavailable = True
            self._logger.warning(
                "Lost connection to the Meshtastic gateway, entities are unavailable until it reconnects"
            )
            self.last_exception = UpdateFailed("Connection to the gateway is down")
            self.last_update_success = False
        self.async_update_listeners()

    async def _async_recover_gateway(self, generation: int) -> None:
        try:
            data = await self._async_update_data()
        except Exception:
            self._logger.warning("Gateway reconnected but refreshing node data failed", exc_info=True)
            return

        if self._link_down or generation != self._link_generation:
            # dropped again while refreshing; the grace timer or the next recovery decides
            return
        self.async_set_updated_data(data)

    def _selected_node_nums(self) -> Collection[int]:
        if self.config_entry is None:
            return ()
        options = self.config_entry.options
        cache = self._selected_node_nums_cache
        if cache is None or cache[0] is not options:
            cache = (
                options,
                frozenset(
                    el["id"]
                    for el in options.get(CONF_OPTION_FILTER_NODES, [])
                    if isinstance(el, Mapping) and isinstance(el.get("id"), int)
                ),
            )
            self._selected_node_nums_cache = cache
        return cache[1]

    @staticmethod
    def _touch_last_heard(data: NodeData, node_id: int, when: int | None = None) -> bool:
        """
        Record when the gateway heard this node; True if that changed anything.

        The radio-side node DB advances lastHeard on every packet, but the
        coordinator snapshot only refreshes hourly or on node-info/telemetry/
        position events. Without this, ordinary text leaves the snapshot stale
        and the device tracker can expire a peer that is actively sending.

        `when` is the packet's own timestamp where one exists. Firmware 2.8
        replays stored positions and telemetry after config_complete_id with
        rx_time set to the node's stored last_heard; stamping those with the
        receipt time would mark long-gone nodes fresh on every restart or
        reconnect, so replayed data only ever advances lastHeard to when it
        was originally heard. A timestamp ahead of this clock (a gateway or
        sender clock running fast) is clamped to now, or it would keep the
        tracker fresh for the whole skew plus the stale window.
        """
        heard_at = min(when or int(time.time()), int(time.time()))
        if (data[node_id].get("lastHeard") or 0) >= heard_at:
            return False
        data[node_id]["lastHeard"] = heard_at
        return True

    def _interface_reading_owner(self, node_id: int) -> str | None:
        """Return the interface's known owner for the node's retained readings, if any."""
        client = self.config_entry.runtime_data.client if self.config_entry else None
        return client.get_peer_reading_owners().get(node_id) if client else None

    def _peer_replaced(
        self,
        node_id: int,
        existing: Mapping[str, Any] | None,
        incoming: Mapping[str, Any],
        incoming_key: str | None = None,
    ) -> bool:
        """
        Return whether a different known key now stands at the existing peer's number.

        The existing peer is the retained readings' last known owner, not
        only the advertised key, so a keyless update in between does not
        make its readings ownerless for the replacement to inherit. The
        incoming peer is likewise its interface-known owner when its
        final record omits the key, falling back to the advertised key.
        """
        old_key = self._peer_reading_owners.get(node_id) or (
            existing.get("user", {}).get("publicKey") if existing else None
        )
        new_key = incoming_key or incoming.get("user", {}).get("publicKey")
        return bool(old_key and new_key and old_key != new_key)

    def _note_reading_owner(self, node_id: int, node: Mapping[str, Any], owner: str | None = None) -> None:
        """Record a known owner key; a keyless record with no known owner leaves the owner standing."""
        key = owner or node.get("user", {}).get("publicKey")
        if key:
            self._peer_reading_owners[node_id] = key

    def _preserve_last_heard(
        self,
        node_id: int,
        existing: Mapping[str, Any] | None,
        incoming: MutableMapping[str, Any],
        incoming_key: str | None = None,
    ) -> None:
        """
        Keep the newest lastHeard when a snapshot replaces node data.

        Live text/telemetry/position receipt is recorded locally (the radio DB
        does not advance on a packet with rx_time 0), but a later node
        announcement or full refresh republishes the radio DB's older value.
        Overwriting with it would expire a peer heard moments ago. Either
        side running ahead of this clock is clamped to now, for the same
        reason as in _touch_last_heard.
        """
        now = int(time.time())
        if (incoming.get("lastHeard") or 0) > now:
            incoming["lastHeard"] = now
        if not existing or self._peer_replaced(node_id, existing, incoming, incoming_key):
            return
        known = min(existing.get("lastHeard") or 0, now)
        if known > (incoming.get("lastHeard") or 0):
            incoming["lastHeard"] = known

    def _retain_pending_receipt(self, node_id: int, heard_at: int, public_key: str | None = None) -> None:
        """Retain receipt evidence until the entry it belongs to is published."""
        receipts = self._pending_receipts.setdefault(node_id, {})
        if heard_at > receipts.get(public_key, -1):
            receipts[public_key] = heard_at

    def _apply_pending_receipt(
        self, node_id: int, node: MutableMapping[str, Any], *, authoritative: bool = False
    ) -> None:
        """Fold retained receipt evidence into a node entry a typed event just created or updated."""
        receipts = self._pending_receipts.get(node_id)
        if not receipts:
            return
        node_key = node.get("user", {}).get("publicKey")
        heard: list[int] = []
        # a keyless packet's receipt names no peer, so it folds into
        # whoever stands at the number, as it did before receipts were
        # kept per key
        if None in receipts:
            heard.append(receipts.pop(None))
        if node_key:
            if node_key in receipts:
                heard.append(receipts.pop(node_key))
            if authoritative:
                # a node update naming a known key settles who owns the
                # number: receipts under other keys belong to announcers
                # that lost it, and go with them. A refresh still showing
                # the old peer is not that settlement, so it keeps them
                # for the commit that publishes the final peer
                receipts.clear()
        if not receipts:
            self._pending_receipts.pop(node_id, None)
        if heard and max(heard) > (node.get("lastHeard") or 0):
            node["lastHeard"] = max(heard)

    @staticmethod
    def _announcement_public_key(data: Mapping[str, Any]) -> str | None:
        """Return the public key a generic packet event's announcement carries, if any."""
        decoded = data.get("decoded") or {}
        if decoded.get("portnum") not in ("NODEINFO_APP", 4):
            return None
        payload = decoded.get("payload")
        try:
            if isinstance(payload, str):
                payload = base64.b64decode(payload, validate=True)
            if not isinstance(payload, bytes):
                return None
            public_key = mesh_pb2.User.FromString(payload).public_key
        except (DecodeError, ValueError):
            return None
        return base64.b64encode(public_key).decode() if public_key else None

    def _keep_placeholder_user(self, node_id: int, node: MutableMapping[str, Any]) -> None:
        """Keep a made-up user recognizable: its event leaves out the hwModel UNSET that tells it from a real one."""
        stored = self.config_entry.runtime_data.client.get_node_view(node_id).get("user", {})
        if is_placeholder_user(stored):
            node["user"] = dict(stored)

    @meshtastic_api_event_callback
    async def _api_packet(self, node_id: int, data: Mapping[str, Any], **kwargs) -> None:  # noqa: ANN003, ARG002
        """
        Record receipt of any live packet, whatever its type.

        The typed handlers above cover telemetry/position, but a peer can
        stay active on other traffic (detection sensor, waypoint, beacon, ...)
        whose packets may carry rx_time=0, so the radio DB never advances
        lastHeard for them. The generic packet event is the receipt evidence
        that keeps the device tracker from expiring such a peer. A Store &
        Forward replay is history, not evidence its sender is in range now.
        """
        decoded = data.get("decoded") or {}
        if decoded.get("portnum") in ("STORE_FORWARD_APP", 65):
            return
        # rxTime is when the gateway actually received the packet. Firmware
        # 2.8 replays stored position/telemetry/status packets after a
        # reconnect with rx_time set to the node's stored last_heard (absent
        # when that is not a wall-clock time), so touching lastHeard with it
        # never marks a long-gone node fresh, while a live packet -- even one
        # whose payload is identical to the last -- advances it to now.
        rx_time = data.get("rxTime")
        if isinstance(rx_time, int) and rx_time > 0:
            heard_at: int | None = rx_time
        elif decoded.get("portnum") in ("POSITION_APP", "TELEMETRY_APP", "NODE_STATUS_APP", 3, 36, 67):
            # no rxTime to tell a live packet from a replayed stored copy,
            # and these are the types firmware replays, so receipt alone
            # is not evidence the node was heard now
            return
        else:
            # the gateway could not timestamp this packet (rx_time=0), so
            # receipt itself is the evidence the node was heard now
            heard_at = None
        announcement_key = self._announcement_public_key(data)
        if node_id not in self.data or (
            announcement_key
            and self._peer_replaced(node_id, self.data[node_id], {"user": {"publicKey": announcement_key}})
        ):
            # a selected node that has not rejoined yet has no entry to freshen,
            # and a bare packet must not create a node holding nothing but a
            # lastHeard; retain the receipt instead, so the announcement (or
            # telemetry/position) that recreates it carries its freshness with
            # it rather than landing with no lastHeard for the tracker to judge.
            # The same holds when the announcement names a replacement peer:
            # during a staged exchange this event lands while the old peer
            # still stands at the number, and touching its entry would give
            # the replacement's receipt to the peer being discarded, then
            # lose it when the commit publishes the replacement without one
            heard_value = min(heard_at or int(time.time()), int(time.time()))
            self._retain_pending_receipt(node_id, heard_value, announcement_key)
            return
        # a busy mesh delivers packets constantly; freshness only needs
        # minute-level resolution against a two-hour deadline, and every touch
        # republishes coordinator data to all entities
        if (self.data[node_id].get("lastHeard") or 0) >= int(time.time()) - 60:
            return
        updated = deepcopy(self.data)
        if self._touch_last_heard(updated, node_id, heard_at):
            self.async_set_updated_data(updated)

    def _stored_marks(self, node_id: int) -> dict[str, Any]:
        """Return the node's marks and channel as last recorded; its event leaves out a cleared mark and channel 0."""
        stored = self.config_entry.runtime_data.client.get_node_view(node_id)
        return {name: stored[name] for name in node_info_defaults() if name in stored}

    @meshtastic_api_event_callback
    async def _api_node_updated(self, node_id: int, node_data: Mapping[str, Any], **kwargs) -> None:  # noqa: ANN003, ARG002
        # a selected node rejoining after a reboot starts from its announcement
        existing = self.data.get(node_id, {})
        # the interface knows who owns the retained readings even when
        # the replacement's final record omits its key; that owner, not
        # only the advertised key, decides whether this is a replacement
        owner = self._interface_reading_owner(node_id)
        # a replacement peer starts from what it supplied, not the old record
        merged = {
            **({} if self._peer_replaced(node_id, existing, node_data, owner) else existing),
            **node_data,
            **self._stored_marks(node_id),
        }
        self._preserve_last_heard(node_id, existing, merged, owner)
        self._note_reading_owner(node_id, merged, owner)
        self._apply_pending_receipt(node_id, merged, authoritative=True)
        self._keep_placeholder_user(node_id, merged)
        if self.data.get(node_id) != merged:
            data = deepcopy(self.data)
            data[node_id] = merged
            self.async_set_updated_data(data)

    @meshtastic_api_event_callback
    async def _api_telemetry(
        self,
        node_id: int,
        data: Mapping[str, Any],
        *,
        telemetry_type: EventMeshtasticApiTelemetryType,
        **kwargs,  # noqa: ANN003, ARG002
    ) -> None:
        if telemetry_type == EventMeshtasticApiTelemetryType.DEVICE_METRICS:
            metric_type = "deviceMetrics"
        elif telemetry_type == EventMeshtasticApiTelemetryType.LOCAL_STATS:
            metric_type = "localStats"
        elif telemetry_type == EventMeshtasticApiTelemetryType.POWER_METRICS:
            metric_type = "powerMetrics"
        elif telemetry_type == EventMeshtasticApiTelemetryType.ENVIRONMENT_METRICS:
            metric_type = "environmentMetrics"
        elif telemetry_type == EventMeshtasticApiTelemetryType.AIR_QUALITY_METRICS:
            metric_type = "airQualityMetrics"
        elif telemetry_type == EventMeshtasticApiTelemetryType.HOST_METRICS:
            metric_type = "hostMetrics"
        else:
            self._logger.warning("Unsupported telemetry type %s", telemetry_type)
            return

        # lastHeard is not stamped here: firmware replays stored telemetry
        # after a reconnect, and payload equality cannot tell that from a
        # live repeat. The packet handler touches lastHeard with the
        # packet's rxTime, which can.
        new_metrics = data
        existing_metrics = self.data.get(node_id, {}).get(metric_type, None)
        if existing_metrics == new_metrics and node_id not in self._pending_receipts:
            self._logger.debug("Received telemetry identical to existing metrics, ignoring event")
            return

        updated = deepcopy(self.data)
        node = updated.setdefault(node_id, {})
        node[metric_type] = new_metrics
        # receipt evidence retained from the generic packet event, which lands
        # before this one and had no entry to freshen yet
        self._apply_pending_receipt(node_id, node)
        if updated != self.data:
            self.async_set_updated_data(updated)

    @meshtastic_api_event_callback
    async def _api_position(
        self,
        node_id: int,
        data: Mapping[str, Any],
        **kwargs,  # noqa: ANN003, ARG002
    ) -> None:
        if data.get("latitude") is None or data.get("longitude") is None:
            self._logger.debug("Received position without coordinates, ignoring event")
            return

        new_position = data
        existing_position = self.data.get(node_id, {}).get("position", {})
        if existing_position == new_position and node_id not in self._pending_receipts:
            self._logger.debug("Received position identical to existing position, ignoring event")
            return

        # lastHeard is not stamped here, for the same reason as telemetry:
        # firmware replays stored positions after a reconnect, and the
        # position's own timestamp is the sender's clock, not gateway
        # receipt evidence -- a sender clock running fast (or a replayed
        # fix newer than the last packet the gateway actually heard) would
        # keep the tracker fresh past the stale window. The packet handler
        # touches lastHeard with the packet's rxTime, which can tell a
        # live broadcast from a replay; payload equality must not decide
        # it, or a stationary node repeating its position would go stale.
        updated = deepcopy(self.data)
        node = updated.setdefault(node_id, {})
        node["position"] = new_position
        # receipt evidence retained from the generic packet event, which lands
        # before this one and had no entry to freshen yet
        self._apply_pending_receipt(node_id, node)
        if updated != self.data:
            self.async_set_updated_data(updated)

    async def _node_updated(self, event: Event) -> None:
        if self.config_entry is None:
            return

        event_data = cast("dict[str, Any]", deepcopy(event.data))
        config_entry_id = event_data.pop("config_entry_id", None)
        if config_entry_id != self.config_entry.entry_id:
            return

        if not self.data:
            self._logger.debug("Received updated metrics but coordinator data is empty")
            return

        node_id = event_data.get("num", None)
        if node_id is None or node_id not in self.data:
            return

        owner = self._interface_reading_owner(node_id)
        self._preserve_last_heard(node_id, self.data[node_id], event_data, owner)
        self._note_reading_owner(node_id, event_data, owner)
        if self.data[node_id] != event_data:
            data = deepcopy(self.data)
            data[node_id] = event_data
            self.async_set_updated_data(data)

    async def _async_update_data(self) -> Any:
        if self.config_entry is None or self.config_entry.runtime_data is None:
            self._logger.warning("Update data requested but config entry is empty")
            return None

        if self._link_down:
            # the node DB is a cache the interface keeps through a drop, so reading it would look healthy
            if self._gateway_unavailable:
                msg = "Connection to the gateway is down"
                raise UpdateFailed(msg)
            return self.data

        try:
            node_infos = await self.config_entry.runtime_data.client.async_get_all_nodes()

            filter_node_nums = self._selected_node_nums()
            self._pending_receipts = {
                node_num: receipt
                for node_num, receipt in self._pending_receipts.items()
                if node_num in filter_node_nums
            }
            data: NodeData = {
                node_num: dict(deepcopy(node_info))
                for node_num, node_info in node_infos.items()
                if node_num in filter_node_nums
            }
            # carry the interface's known reading owners in with the
            # records: on initial setup and on reconnect the last update
            # before this refresh can omit the key, so the advertised
            # record alone would leave the retained readings ownerless
            # for a replacement to inherit. The interface's owner wins;
            # where it knows none, an owner learned earlier stands, and
            # the removed key is never put back into the record
            interface_owners = self.config_entry.runtime_data.client.get_peer_reading_owners()
            for node_num, node_info in data.items():
                owner = interface_owners.get(node_num)
                self._preserve_last_heard(node_num, (self.data or {}).get(node_num), node_info, owner)
                self._apply_pending_receipt(node_num, node_info)
                self._note_reading_owner(node_num, node_info, owner)
        except MeshtasticApiClientError as exception:
            raise UpdateFailed(exception) from exception

        if self._gateway_unavailable and not self._link_down:
            self._gateway_unavailable = False
            self._logger.info("Connection to the Meshtastic gateway restored")
        return data
