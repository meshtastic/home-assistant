# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

from dataclasses import dataclass, field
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
    # renumber moves refused at setup (old -> new); notify setup keeps the old target live
    refused_renumbers: Mapping[int, int] = field(default_factory=dict)
    # this entry's live notify node keys, including ones still pending their batched save:
    # another gateway authorizing a shared move must see them, not only the persisted store
    notify_node_keys: dict[int, str] = field(default_factory=dict)


DATA_COMPONENT: HassKey[EntityComponent[MeshtasticEntity]] = HassKey(DOMAIN)
DATA_WEB_ROUTES_REGISTERED: HassKey[bool] = HassKey(f"{DOMAIN}_web_routes_registered")
DATA_WEB_PANEL_LOADED: HassKey[bool] = HassKey(f"{DOMAIN}_web_panel_loaded")
