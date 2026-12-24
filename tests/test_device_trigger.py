# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The device triggers offered for a gateway and for another node."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from homeassistant.helpers import device_registry as dr

from custom_components.meshtastic.const import DOMAIN
from custom_components.meshtastic.device_trigger import async_get_triggers

from .conftest import GATEWAY_NUM, PEER_NUM

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry


@pytest.mark.usefixtures("fake_client")
@pytest.mark.parametrize(("node", "direction"), [(GATEWAY_NUM, "received"), (PEER_NUM, "sent")])
async def test_only_triggers_that_can_fire_are_offered(
    hass: HomeAssistant, entry: MockConfigEntry, node: int, direction: str
) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(node)), entry.entry_id)

    offered = {trigger["type"] for trigger in await async_get_triggers(hass, device.id)}

    assert offered == {f"message.{direction}", f"channel_message.{direction}", f"direct_message.{direction}"}
