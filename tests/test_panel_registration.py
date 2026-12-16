# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Sidebar panels: gateways that set up at the same time register them once."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from homeassistant.setup import async_setup_component

from custom_components.meshtastic import frontend
from custom_components.meshtastic.const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@pytest.fixture(autouse=True)
async def slow_static_paths(hass: HomeAssistant):  # noqa: ANN201
    """Make registering the files pause, as on a running instance, so the other gateway gets its turn."""
    assert await async_setup_component(hass, "http", {})

    async def register(*_: object) -> None:
        await asyncio.sleep(0)

    with patch.object(hass.http, "async_register_static_paths", register):
        yield


async def test_two_gateways_register_the_chat_panel_together(hass: HomeAssistant) -> None:
    await asyncio.gather(
        frontend.async_register_chat_frontend(hass, require_admin=True),
        frontend.async_register_chat_frontend(hass, require_admin=True),
    )

    assert frontend.CHAT_PANEL_URL_PATH in hass.data["frontend_panels"]


async def test_two_gateways_register_the_web_client_panel_together(hass: HomeAssistant) -> None:
    await asyncio.gather(frontend.async_register_frontend(hass), frontend.async_register_frontend(hass))

    assert DOMAIN in hass.data["frontend_panels"]
