# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The web client panel leaves the sidebar with the last gateway that uses it."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from homeassistant.setup import async_setup_component

from custom_components.meshtastic.const import (
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_WEB_CLIENT,
    CONF_OPTION_WEB_CLIENT_ENABLE,
    DOMAIN,
)

from .conftest import GATEWAY_NUM, make_entry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

OPTIONS = {
    CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}],
    CONF_OPTION_WEB_CLIENT: {CONF_OPTION_WEB_CLIENT_ENABLE: True},
}


@pytest.fixture
async def web_entry(hass: HomeAssistant, fake_client: object) -> MockConfigEntry:  # noqa: ARG001
    assert await async_setup_component(hass, "http", {})

    async def register(*_: object) -> None:
        return

    entry = make_entry(OPTIONS)
    entry.add_to_hass(hass)
    with patch.object(hass.http, "async_register_static_paths", register):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert DOMAIN in hass.data["frontend_panels"]
    return entry


async def test_removing_the_last_gateway_removes_the_panel(hass: HomeAssistant, web_entry: MockConfigEntry) -> None:
    await hass.config_entries.async_remove(web_entry.entry_id)
    await hass.async_block_till_done()

    assert DOMAIN not in hass.data["frontend_panels"]


async def test_removing_one_of_two_gateways_keeps_the_panel(hass: HomeAssistant, web_entry: MockConfigEntry) -> None:
    make_entry(OPTIONS, unique_id="2").add_to_hass(hass)

    await hass.config_entries.async_remove(web_entry.entry_id)
    await hass.async_block_till_done()

    assert DOMAIN in hass.data["frontend_panels"]


async def test_unloading_the_last_gateway_keeps_the_panel(hass: HomeAssistant, web_entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(web_entry.entry_id)

    assert DOMAIN in hass.data["frontend_panels"]
