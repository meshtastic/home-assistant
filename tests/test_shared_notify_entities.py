# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Two gateways that share a channel or a node share its notify entity, and either can carry it alone."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.meshtastic.aiomeshtastic.interface import ConnectionState
from custom_components.meshtastic.aiomeshtastic.protobuf import channel_pb2
from custom_components.meshtastic.api import MeshtasticApiClient
from custom_components.meshtastic.const import (
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_CHANNELS,
    CONF_OPTION_NOTIFY_PLATFORM_NODES,
    DOMAIN,
)

from .conftest import GATEWAY_NUM, PEER_NUM, FakeClient, make_entry, make_node
from .test_notify_channels import B_NUM, DEFAULT_KEY, OTHER_KEY, channel, channel_unique_id, serve_channels

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.core import Event, EventStateChangedData, HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

C_NUM = 0x44444444
ALPHA = channel(0, "Alpha", DEFAULT_KEY)
SHARED = (channel_unique_id(ALPHA), f"meshtastic_node_{PEER_NUM}")


@pytest.fixture
def gateways() -> Iterator[list[MockConfigEntry]]:
    entries, clients = [], {}
    for index, num in enumerate((GATEWAY_NUM, B_NUM, C_NUM)):
        client = FakeClient({num: make_node(num, f"Gateway {index}"), PEER_NUM: make_node(PEER_NUM, "Peer")}, num)
        serve_channels(client, [channel(index, "Alpha", DEFAULT_KEY)])
        entry = make_entry(
            {
                CONF_OPTION_FILTER_NODES: [{"id": num, "name": "Gateway"}, {"id": PEER_NUM, "name": "Peer"}],
                CONF_OPTION_NOTIFY_PLATFORM: {
                    CONF_OPTION_NOTIFY_PLATFORM_CHANNELS: True,
                    CONF_OPTION_NOTIFY_PLATFORM_NODES: "selected",
                },
            },
            unique_id=str(num),
        )
        clients[entry.entry_id] = client
        entries.append(entry)
    with (
        patch(
            "custom_components.meshtastic.MeshtasticApiClient",
            side_effect=lambda *_, config_entry_id, **__: clients[config_entry_id],
        ),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        yield entries


async def _setup(hass: HomeAssistant, entries: list[MockConfigEntry]) -> None:
    for entry in entries:
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


def _entity_ids(hass: HomeAssistant) -> list[str]:
    return [er.async_get(hass).async_get_entity_id("notify", DOMAIN, unique_id) for unique_id in SHARED]


def _available(hass: HomeAssistant) -> bool:
    states = [hass.states.get(entity_id) for entity_id in _entity_ids(hass)]
    return all(state is not None and state.state != STATE_UNAVAILABLE for state in states)


def _routes(hass: HomeAssistant) -> dict[int, int]:
    return dict(hass.data[DATA_INSTANCES]["notify"].get_entity(_entity_ids(hass)[0]).gateways)


async def test_the_other_gateways_keep_shared_entities_when_one_is_disabled(
    hass: HomeAssistant, gateways: list[MockConfigEntry], caplog: pytest.LogCaptureFixture
) -> None:
    await _setup(hass, gateways)
    entity_ids = _entity_ids(hass)
    assert _available(hass)
    assert _routes(hass) == {GATEWAY_NUM: 0, B_NUM: 1, C_NUM: 2}

    await hass.config_entries.async_set_disabled_by(gateways[0].entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert _available(hass)
    assert _routes(hass) == {B_NUM: 1, C_NUM: 2}

    await hass.config_entries.async_set_disabled_by(gateways[0].entry_id, None)
    await hass.async_block_till_done()
    assert _available(hass)
    assert _routes(hass) == {GATEWAY_NUM: 0, B_NUM: 1, C_NUM: 2}
    assert _entity_ids(hass) == entity_ids
    assert "does not generate unique IDs" not in caplog.text


async def test_shared_entities_survive_the_removal_of_a_gateway(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    await _setup(hass, gateways[:2])
    entity_ids = _entity_ids(hass)

    await hass.config_entries.async_remove(gateways[0].entry_id)
    await hass.async_block_till_done()

    assert _entity_ids(hass) == entity_ids
    assert _available(hass)
    assert _routes(hass) == {B_NUM: 1}


async def test_a_gateway_takes_over_with_the_channels_it_has_now(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    first, second, _ = gateways
    await _setup(hass, [first, second])
    serve_channels(second.runtime_data.client, [channel(1, "Other", DEFAULT_KEY), channel(3, "Alpha", DEFAULT_KEY)])

    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()

    assert _routes(hass) == {B_NUM: 3}


def test_the_channels_are_read_without_waiting_for_the_gateway() -> None:
    channels = [channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY)]
    client = object.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(connected_node_channels=lambda: channels, channel_id=lambda _: "LongFast")
    current, ids = client.get_channels()
    assert (current[0]["role"], ids) == ("PRIMARY", {0: "LongFast"})

    client._interface.connected_node_channels = lambda: None
    assert client.get_channels() is None


async def test_a_gateway_does_not_bring_back_a_channel_it_no_longer_has(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    first, second, _ = gateways
    await _setup(hass, [first, second])
    serve_channels(second.runtime_data.client, [channel(1, "Other", DEFAULT_KEY)])

    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(_entity_ids(hass)[0]).state == STATE_UNAVAILABLE


async def test_a_gateway_that_is_not_connected_takes_over_with_the_channels_it_had(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    first, second, _ = gateways
    await _setup(hass, [first, second])
    client = second.runtime_data.client
    client.get_channels = lambda: None
    client.async_get_channels.side_effect = asyncio.Event().wait

    await hass.config_entries.async_set_disabled_by(first.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()

    assert _available(hass)
    assert _routes(hass) == {B_NUM: 1}


async def test_a_disconnected_gateway_keeps_the_newest_route_it_had(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    first, second, third = gateways
    await _setup(hass, gateways)
    client = second.runtime_data.client
    serve_channels(client, [channel(1, "Other", DEFAULT_KEY), channel(3, "Alpha", DEFAULT_KEY)])
    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    client.get_channels = lambda: None

    assert await hass.config_entries.async_unload(third.entry_id)
    await hass.async_block_till_done()

    assert _routes(hass) == {B_NUM: 3}


@pytest.mark.parametrize(
    ("channels", "routes"),
    [
        ([channel(1, "Other", DEFAULT_KEY), channel(3, "Alpha", DEFAULT_KEY)], {B_NUM: 3}),
        ([channel(1, "Other", DEFAULT_KEY)], {}),
    ],
    ids=["moved", "gone"],
)
async def test_a_gateway_corrects_its_routes_once_it_is_connected_again(
    hass: HomeAssistant, gateways: list[MockConfigEntry], channels: list, routes: dict[int, int]
) -> None:
    first, second, _ = gateways
    await _setup(hass, [first, second])
    client = second.runtime_data.client
    client.get_channels = lambda: None
    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    assert _routes(hass) == {B_NUM: 1}

    serve_channels(client, channels)
    await second.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()

    assert _routes(hass) == routes
    assert (hass.states.get(_entity_ids(hass)[0]).state != STATE_UNAVAILABLE) is bool(routes)


async def test_a_reconnecting_gateway_may_still_report_its_old_channels(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    first, second, _ = gateways
    await _setup(hass, [first, second])
    client = second.runtime_data.client
    client.connection_state = ConnectionState.RECONNECTING
    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()

    serve_channels(client, [channel(3, "Alpha", DEFAULT_KEY)])
    await second.runtime_data.coordinator.async_refresh()
    assert _routes(hass) == {B_NUM: 1}

    client.connection_state = ConnectionState.CONNECTED
    await second.runtime_data.coordinator.async_refresh()
    assert _routes(hass) == {B_NUM: 3}


async def test_a_changed_route_is_reported_as_a_state_change(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    _, second, third = gateways
    await _setup(hass, gateways)
    serve_channels(second.runtime_data.client, [channel(3, "Alpha", DEFAULT_KEY)])
    reported = []

    @callback  # anything else runs in a worker thread, where two changes can swap places
    def record(event: Event[EventStateChangedData]) -> None:
        reported.append(event.data["new_state"].attributes.get("gateways"))

    async_track_state_change_event(hass, _entity_ids(hass)[0], record)

    assert await hass.config_entries.async_unload(third.entry_id)
    await hass.async_block_till_done()

    assert reported[-1:] == [{GATEWAY_NUM: 0, B_NUM: 3}]


async def test_a_channel_named_after_its_modem_preset_later_is_still_followed(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    first, second, _ = gateways
    await _setup(hass, [second, first])
    client = second.runtime_data.client
    serve_channels(client, [channel(1, "", DEFAULT_KEY)])
    await hass.config_entries.async_reload(second.entry_id)
    await hass.async_block_till_done()
    named = channel(1, "LongFast", DEFAULT_KEY)
    entity_id = er.async_get(hass).async_get_entity_id("notify", DOMAIN, channel_unique_id(named))

    serve_channels(client, [named])
    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    serve_channels(client, [channel(1, "Other", OTHER_KEY), channel(3, "LongFast", DEFAULT_KEY)])
    client.send_text = AsyncMock()
    await hass.services.async_call(
        "notify", "send_message", {"message": "hi"}, target={"entity_id": entity_id}, blocking=True
    )

    assert client.send_text.await_args.kwargs["channel_index"] == 3


async def test_a_gateway_does_not_take_over_what_its_options_leave_out(
    hass: HomeAssistant, gateways: list[MockConfigEntry]
) -> None:
    first, second, _ = gateways
    await _setup(hass, [first, second])
    hass.config_entries.async_update_entry(
        second,
        options={
            CONF_OPTION_FILTER_NODES: [],
            CONF_OPTION_NOTIFY_PLATFORM: {
                CONF_OPTION_NOTIFY_PLATFORM_CHANNELS: False,
                CONF_OPTION_NOTIFY_PLATFORM_NODES: "none",
            },
        },
    )
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()

    states = [hass.states.get(entity_id) for entity_id in _entity_ids(hass)]
    assert {state.state for state in states} == {STATE_UNAVAILABLE}
