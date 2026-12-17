# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The device tracker of a selected node."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic.const import DOMAIN

from .conftest import PEER_NUM, make_node

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import FakeClient


async def test_tracker_has_the_position_as_soon_as_it_is_added(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The coordinator already holds the position; the tracker must not wait for the next update to show it."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM, "Peer", position={"latitude": 48.137, "longitude": 11.575, "precisionBits": 24}
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "device_tracker", DOMAIN, f"{entry.entry_id}_device_tracker_{PEER_NUM}_node_position"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert (state.attributes["latitude"], state.attributes["longitude"]) == (48.137, 11.575)


def _long_name_state(hass: HomeAssistant, entry: MockConfigEntry):  # noqa: ANN202
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_node_long_name"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state


async def test_node_sensor_carries_latitude_longitude_attributes(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The map card plots latitude/longitude attributes, so the node sensor carries them once known."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM, "Peer", position={"latitude": 48.137, "longitude": 11.575, "altitude": 519}
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = _long_name_state(hass, entry)
    assert state.attributes["latitude"] == 48.137
    assert state.attributes["longitude"] == 11.575
    assert state.attributes["altitude"] == 519


async def test_node_sensor_has_no_position_attributes_until_position_known(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """No fabricated 0,0: the attributes stay absent, then appear and follow position updates."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = _long_name_state(hass, entry)
    assert "latitude" not in state.attributes
    assert "longitude" not in state.attributes
    assert "altitude" not in state.attributes

    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", position={"latitude": 0.0, "longitude": 11.575})
    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    state = _long_name_state(hass, entry)
    assert state.attributes["latitude"] == 0.0
    assert state.attributes["longitude"] == 11.575
    assert "altitude" not in state.attributes

    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", position={"latitude": 49.0, "longitude": 12.0})
    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    state = _long_name_state(hass, entry)
    assert (state.attributes["latitude"], state.attributes["longitude"]) == (49.0, 12.0)
