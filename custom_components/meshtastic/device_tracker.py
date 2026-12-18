# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import typing
from datetime import timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING

from homeassistant.components.device_tracker import DOMAIN as DEVICE_TRACKER_DOMAIN
from homeassistant.components.device_tracker import TrackerEntity, TrackerEntityDescription
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import MeshtasticData, helpers
from .entity import MeshtasticNodeEntity

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.core import CALLBACK_TYPE, HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import MeshtasticDataUpdateCoordinator
    from .data import MeshtasticConfigEntry, MeshtasticData


PARALLEL_UPDATES = 0

# Firmware's default position interval is 60 minutes and its own online window is 2 hours
# (NUM_ONLINE_SECS), so follow that window: shorter would flap quiet nodes between broadcasts.
# Past it, the stored position is history, not where the node is; reporting it as current
# keeps a node that is off, or out of range, "home".
POSITION_STALE_AFTER = timedelta(hours=2)


def _build_device_trackers(
    nodes: typing.Mapping[int, typing.Mapping[str, typing.Any]], runtime_data: MeshtasticData
) -> typing.Iterable[MeshtasticDeviceTracker]:
    coordinator = runtime_data.coordinator
    gateway = runtime_data.client.get_own_node()
    nodes_with_position = {node_id: node_info for node_id, node_info in nodes.items() if "position" in node_info}

    return [
        MeshtasticDeviceTracker(
            coordinator=coordinator,
            entity_description=TrackerEntityDescription(key="node_position"),
            gateway=gateway,
            node_id=node_id,
            is_gateway=node_id == runtime_data.gateway_node.get("num"),
        )
        for node_id, node_info in nodes_with_position.items()
    ]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    await helpers.setup_platform_entry(hass, entry, async_add_entities, _build_device_trackers)


_DOP_ATTRIBUTES = ("PDOP", "HDOP", "VDOP")


class MeshtasticDeviceTracker(MeshtasticNodeEntity, TrackerEntity):
    entity_description: TrackerEntityDescription

    # according to https://github.com/meshtastic/Meshtastic-Android/issues/893
    _precision_to_meters: typing.Mapping[int, int] = MappingProxyType(
        {
            2: 5976446,
            3: 2988223,
            4: 1494111,
            5: 747055,
            6: 373527,
            7: 186763,
            8: 93381,
            9: 46690,
            10: 23345,
            11: 11672,
            12: 5836,
            13: 2918,
            14: 1459,
            15: 729,
            16: 364,
            17: 182,
            18: 91,
            19: 45,
            20: 22,
            21: 11,
            22: 5,
            23: 2,
            24: 1,
        }
    )

    def __init__(
        self,
        coordinator: MeshtasticDataUpdateCoordinator,
        entity_description: TrackerEntityDescription,
        gateway: typing.Mapping[str, typing.Any],
        node_id: int,
        *,
        is_gateway: bool = False,
    ) -> None:
        super().__init__(coordinator, gateway, node_id, DEVICE_TRACKER_DOMAIN, entity_description)
        self._attr_name = None
        self._attr_has_entity_name = True
        # the gateway does not hear itself, so it has no meaningful lastHeard to judge staleness by;
        # its availability already follows the gateway link through the coordinator
        self._is_gateway = is_gateway
        self._cancel_stale_timer: CALLBACK_TYPE | None = None
        # the position is known already; without this the tracker has none until the next coordinator update
        self._async_update_attrs()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # the stale deadline may have passed between construction and being added
        self._async_update_attrs()

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_stale_timer_callback()
        await super().async_will_remove_from_hass()

    def _cancel_stale_timer_callback(self) -> None:
        if self._cancel_stale_timer is not None:
            self._cancel_stale_timer()
            self._cancel_stale_timer = None

    def _stale_at(self) -> datetime | None:
        """When the stored position stops being current, or None if that cannot be judged."""
        if self._is_gateway or self.node_id not in self.coordinator.data:
            return None
        last_heard = self.coordinator.data[self.node_id].get("lastHeard")
        if not last_heard:
            return None
        return dt_util.utc_from_timestamp(last_heard) + POSITION_STALE_AFTER

    def _async_schedule_stale_timer(self, now: datetime) -> None:
        self._cancel_stale_timer_callback()
        if self.hass is None:
            return
        stale_at = self._stale_at()
        if stale_at is None:
            return
        delay = (stale_at - now).total_seconds()
        if delay <= 0:
            # the deadline has passed; leaving the position set with no timer
            # armed would report it as current until the next update
            self._clear_position()
            return
        # nothing else wakes the tracker up when a node simply goes quiet: coordinator updates only
        # arrive with mesh traffic, and the fallback poll is hourly
        self._cancel_stale_timer = async_call_later(self.hass, delay, self._async_stale_timer_expired)

    def _clear_position(self) -> None:
        # a stale position is unknown, not unavailable: the gateway is reachable
        # and the entity works, it just cannot say where the node is. Clearing
        # the coordinates makes the tracker report unknown; unavailable stays
        # for when the gateway itself is unreachable (coordinator health).
        self._attr_latitude = None
        self._attr_longitude = None
        self._attr_location_accuracy = 0
        self._attr_extra_state_attributes = {}

    @callback
    def _async_stale_timer_expired(self, _now: datetime) -> None:
        self._cancel_stale_timer = None
        # the timer was set for the moment the position goes stale, and any newer packet from the
        # node would have rescheduled it through a coordinator update
        self._clear_position()
        self.async_write_ha_state()

    def _async_update_attrs(self) -> None:
        node = self.coordinator.data.get(self.node_id, {})
        stale_at = self._stale_at()
        # a peer with no lastHeard has never been heard by the gateway, so its stored position
        # cannot be shown as current either
        # one time observation for both availability and scheduling: reading the
        # clock twice lets the deadline pass in between, leaving the tracker
        # available with its expiry timer cancelled
        now = dt_util.utcnow()
        heard_recently = self._is_gateway or (stale_at is not None and now < stale_at)
        self._async_schedule_stale_timer(now)
        if "position" not in node or not heard_recently:
            self._clear_position()
            return

        position = self.coordinator.data[self.node_id].get("position", {})
        precision_bits = position.get("precisionBits", 0)

        self._attr_latitude = position.get("latitude", None)
        self._attr_longitude = position.get("longitude", None)
        self._attr_location_accuracy = self._precision_to_meters.get(precision_bits, 0)
        # PDOP/HDOP/VDOP are transmitted in 1/100 units, convert to actual DOP values
        self._attr_extra_state_attributes = {
            k: v / 100 if k in _DOP_ATTRIBUTES else v
            for k, v in position.items()
            if k in ["altitude", "groundSpeed", "groundTrack", "locationSource", "satsInView", *_DOP_ATTRIBUTES]
        }
