# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.entity_component import EntityComponent
    from homeassistant.loader import Integration

    from .api import MeshtasticApiClient
    from .coordinator import MeshtasticDataUpdateCoordinator
    from .entity import MeshtasticEntity


type MeshtasticConfigEntry = ConfigEntry[MeshtasticData]


@dataclass
class MeshtasticData:
    client: MeshtasticApiClient
    coordinator: MeshtasticDataUpdateCoordinator
    integration: Integration
    gateway_node: Mapping[str, Any]
    # the gateway number setup proved from persisted evidence, or None when
    # the loaded gateway is unproven (a keyed gateway at a different number
    # with no saved key, say): only a proven gateway may leave new identity
    # evidence behind, so gateway entity and device creation gate on it. A
    # proven reconnect pin after setup (a same-key renumber landing before
    # the entity platform reads the radio) moves it to the pinned number
    proven_gateway_num: int | None = None


DATA_COMPONENT: HassKey[EntityComponent[MeshtasticEntity]] = HassKey(DOMAIN)
DATA_WEB_ROUTES_REGISTERED: HassKey[bool] = HassKey(f"{DOMAIN}_web_routes_registered")
DATA_WEB_PANEL_LOADED: HassKey[bool] = HassKey(f"{DOMAIN}_web_panel_loaded")
