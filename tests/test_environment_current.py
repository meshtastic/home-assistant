# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The unit of the current in environment telemetry."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT

from .conftest import PEER_NUM

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import FakeClient


async def test_environment_current_is_in_milliamperes(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry
) -> None:
    fake_client.nodes[PEER_NUM]["environmentMetrics"] = {"current": 120.0}
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    (state,) = [state for state in hass.states.async_all("sensor") if state.entity_id.endswith("current")]
    assert (float(state.state), state.attributes[ATTR_UNIT_OF_MEASUREMENT]) == (120.0, "mA")
