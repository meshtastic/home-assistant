# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Whether a node is on external power is unknown until it reports its battery level."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from custom_components.meshtastic.const import DOMAIN

from .conftest import PEER_NUM

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_registry import EntityRegistry
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import FakeClient


@pytest.mark.parametrize(
    ("node", "state"),
    [
        ({}, "unknown"),
        ({"deviceMetrics": {"voltage": 4.1}}, "unknown"),
        ({"deviceMetrics": {"batteryLevel": 0}}, "off"),
        ({"deviceMetrics": {"batteryLevel": 100}}, "off"),
        ({"deviceMetrics": {"batteryLevel": 101}}, "on"),
    ],
    ids=["no-telemetry", "no-battery-level", "empty", "full", "powered"],
)
async def test_device_powered(  # noqa: PLR0913
    hass: HomeAssistant,
    fake_client: FakeClient,
    entry: MockConfigEntry,
    entity_registry: EntityRegistry,
    node: dict[str, Any],
    state: str,
) -> None:
    fake_client.nodes[PEER_NUM].update(node)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    entity = next(
        entity
        for entity in entity_registry.entities.values()
        if entity.platform == DOMAIN
        and entity.unique_id.endswith("device_powered")
        and str(PEER_NUM) in entity.unique_id
    )
    assert hass.states.get(entity.entity_id).state == state
