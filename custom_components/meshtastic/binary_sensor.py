# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import typing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    DOMAIN as BINARY_SENSOR_DOMAIN,
)
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory

from . import helpers
from .entity import MeshtasticNodeEntity

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import MeshtasticDataUpdateCoordinator
    from .data import MeshtasticConfigEntry, MeshtasticData


PARALLEL_UPDATES = 0


def _is_powered(battery_level: int | None) -> bool | None:
    """Return whether a node runs on external power, which it reports as a battery level above 100 %."""
    return None if battery_level is None else battery_level > 100  # noqa: PLR2004


def _build_binary_sensors(
    nodes: Mapping[int, Mapping[str, Any]], runtime_data: MeshtasticData
) -> Iterable[MeshtasticBinarySensor]:
    coordinator = runtime_data.coordinator
    gateway = runtime_data.client.get_own_node()
    entities: list[MeshtasticBinarySensor] = []
    entities += [
        MeshtasticBinarySensor(
            coordinator=coordinator,
            entity_description=MeshtasticBinarySensorEntityDescription(
                key="device_powered",
                device_class=BinarySensorDeviceClass.POWER,
                exists_fn=lambda device: (
                    device.coordinator.data[device.node_id].get("deviceMetrics", {}).get("batteryLevel", None)
                    is not None
                ),
                value_fn=lambda device: _is_powered(
                    device.coordinator.data[device.node_id].get("deviceMetrics", {}).get("batteryLevel")
                ),
            ),
            gateway=gateway,
            node_id=node_id,
        )
        for node_id, node_info in nodes.items()
    ]

    entities += [
        MeshtasticBinarySensor(
            coordinator=coordinator,
            entity_description=MeshtasticBinarySensorEntityDescription(
                key=key,
                entity_category=EntityCategory.DIAGNOSTIC,
                exists_fn=lambda _device: True,
                value_fn=lambda device, field=field: bool(  # type: ignore[misc]  # mypy cannot infer a lambda with a loop-bound default
                    device.coordinator.data[device.node_id].get(field, False)
                ),
            ),
            gateway=gateway,
            node_id=node_id,
        )
        for key, field in (
            ("node_heard_on_current_lora", "heardOnCurrentLora"),
            ("node_has_xeddsa_signed", "hasXeddsaSigned"),
        )
        for node_id, node_info in nodes.items()
        if node_id != runtime_data.gateway_node["num"]
    ]

    return entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the binary_sensor platform."""
    await helpers.setup_platform_entry(hass, entry, async_add_entities, _build_binary_sensors)


@dataclass(frozen=True, kw_only=True)
class MeshtasticBinarySensorEntityDescription(BinarySensorEntityDescription):
    value_fn: Callable[[MeshtasticBinarySensor], bool | None]
    exists_fn: Callable[[MeshtasticBinarySensor], bool]


class MeshtasticBinarySensor(MeshtasticNodeEntity, BinarySensorEntity):
    entity_description: MeshtasticBinarySensorEntityDescription

    def __init__(
        self,
        coordinator: MeshtasticDataUpdateCoordinator,
        entity_description: MeshtasticBinarySensorEntityDescription,
        gateway: typing.Mapping[str, typing.Any],
        node_id: int,
    ) -> None:
        """Initialize the binary_sensor class."""
        super().__init__(coordinator, gateway, node_id, BINARY_SENSOR_DOMAIN, entity_description)

    def _async_update_attrs(self) -> None:
        self._attr_available = self.entity_description.exists_fn(self)
        self._attr_is_on = self.entity_description.value_fn(self)
