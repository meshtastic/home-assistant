# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

"""Starting setup task: Frontend."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import TYPE_CHECKING

from homeassistant.components.frontend import (
    async_register_built_in_panel,
    async_remove_panel,
)
from homeassistant.components.http import StaticPathConfig
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, URL_BASE
from .ha_frontend import VERSION, locate_dir

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

_DEBUG = False

CHAT_PANEL_URL_PATH = f"{DOMAIN}-chat"

_DATA_STATIC_PATH_REGISTERED: HassKey[bool] = HassKey(f"{DOMAIN}_frontend_static_path")


async def _async_register_static_path(hass: HomeAssistant) -> None:
    # static paths cannot be unregistered, register them only once per Home Assistant run
    if hass.data.get(_DATA_STATIC_PATH_REGISTERED):
        return
    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"{URL_BASE}/frontend", locate_dir(), cache_headers=not _DEBUG)]
    )
    hass.data[_DATA_STATIC_PATH_REGISTERED] = True


def _module_url(file_name: str) -> str:
    return f"{URL_BASE}/frontend/{file_name}?v=" + (str(time.time()) if _DEBUG else VERSION)


def _panel_digest() -> str:
    # panel.js is served with long cache headers, so its URL changes with its content
    return hashlib.sha256((Path(locate_dir()) / "panel.js").read_bytes()).hexdigest()[:12]


async def async_register_frontend(hass: HomeAssistant) -> None:
    # everything that has to be awaited comes first: gateways set up at the same time, and checking for the panel
    # and adding it must not be interrupted, or the second one is refused for overwriting it
    await _async_register_static_path(hass)
    digest = str(time.time()) if _DEBUG else await hass.async_add_executor_job(_panel_digest)

    # Add to sidepanel if needed
    if DOMAIN not in hass.data.get("frontend_panels", {}):
        async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title="Meshtastic",
            sidebar_icon="mdi:radio-handheld",
            frontend_url_path=DOMAIN,
            config={
                "_panel_custom": {
                    "name": "meshtastic-frontend",
                    "embed_iframe": False,
                    "trust_external": False,
                    "module_url": f"{URL_BASE}/frontend/panel.js?{digest}",
                }
            },
            require_admin=True,
        )


async def async_unregister_frontend(hass: HomeAssistant) -> None:
    if DOMAIN in hass.data.get("frontend_panels", {}):
        async_remove_panel(
            hass,
            frontend_url_path=DOMAIN,
        )


async def async_register_chat_frontend(hass: HomeAssistant, *, require_admin: Callable[[HomeAssistant], bool]) -> None:
    # awaited before the check, for the same reason as in async_register_frontend
    await _async_register_static_path(hass)
    # asked for only now: another gateway may have been set up, with another setting, while this one was waiting
    admin_only = require_admin(hass)
    panels = hass.data.get("frontend_panels", {})
    if (existing := panels.get(CHAT_PANEL_URL_PATH)) is not None:
        if existing.require_admin == admin_only:
            return
        async_remove_panel(hass, frontend_url_path=CHAT_PANEL_URL_PATH)

    async_register_built_in_panel(
        hass,
        component_name="custom",
        sidebar_title="Mesh Chat",
        sidebar_icon="mdi:message-text-outline",
        frontend_url_path=CHAT_PANEL_URL_PATH,
        config={
            "_panel_custom": {
                "name": "meshtastic-chat-panel",
                "embed_iframe": False,
                "trust_external": False,
                "module_url": _module_url("chat-panel.js"),
            }
        },
        require_admin=admin_only,
    )


async def async_unregister_chat_frontend(hass: HomeAssistant) -> None:
    if CHAT_PANEL_URL_PATH in hass.data.get("frontend_panels", {}):
        async_remove_panel(hass, frontend_url_path=CHAT_PANEL_URL_PATH)
