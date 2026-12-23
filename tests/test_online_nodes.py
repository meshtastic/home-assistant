# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The list of online nodes behind the gateway's Online Nodes count."""

from __future__ import annotations

import datetime as dt
from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.meshtastic.api import MeshtasticApiClient
from custom_components.meshtastic.const import DOMAIN
from custom_components.meshtastic.sensor import (
    MeshtasticOnlineNodesSensor,
    MeshtasticSensor,
    _online_node_attributes,
)

from .conftest import GATEWAY_NUM, PEER_NUM, make_node

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import FakeClient

UNSELECTED_NUM = 0x33333333
STALE_NUM = 0x44444444
UNKNOWN_NUM = 0x55555555


def _epoch(delta: dt.timedelta) -> int:
    return int((dt_util.utcnow() - delta).timestamp())


def test_online_attributes_window_and_unknown_last_heard() -> None:
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
    nodes = {
        1: make_node(1, "Fresh", lastHeard=int((now - dt.timedelta(minutes=5)).timestamp())),
        2: make_node(2, "Edge", lastHeard=int((now - dt.timedelta(hours=2) + dt.timedelta(seconds=1)).timestamp())),
        3: make_node(3, "Stale", lastHeard=int((now - dt.timedelta(hours=2)).timestamp())),
        4: make_node(4, "Unknown"),
        5: make_node(5, "Zero", lastHeard=0),
    }

    attrs = _online_node_attributes(nodes, now)

    assert attrs["online_node_names"] == ["Fresh", "Edge"]
    assert attrs["online_nodes"][0]["node_id"] == "!00000001"
    assert attrs["online_nodes"][0]["short_name"] == "Fres"
    assert attrs["online_nodes"][0]["last_heard"] == (now - dt.timedelta(minutes=5)).isoformat()


def test_online_attributes_future_last_heard_beyond_skew_is_not_listed() -> None:
    """
    A gateway clock well ahead of Home Assistant must not keep a node listed past the window.

    Small clock skew still counts as online; a last-heard time far in the future
    is not trusted, or the node would stay on the list until that future time
    plus two hours.
    """
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
    nodes = {
        1: make_node(1, "SlightlyAhead", lastHeard=int((now + dt.timedelta(minutes=4)).timestamp())),
        2: make_node(2, "FarAhead", lastHeard=int((now + dt.timedelta(days=1)).timestamp())),
        3: make_node(3, "Fresh", lastHeard=int((now - dt.timedelta(minutes=5)).timestamp())),
    }

    attrs = _online_node_attributes(nodes, now)

    assert attrs["online_node_names"] == ["SlightlyAhead", "Fresh"]


def test_online_attributes_window_boundaries_are_exact() -> None:
    """Exactly five minutes of clock skew still lists; exactly two hours old no longer does."""
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
    nodes = {
        1: make_node(1, "ExactlySkew", lastHeard=int((now + dt.timedelta(minutes=5)).timestamp())),
        2: make_node(2, "PastSkew", lastHeard=int((now + dt.timedelta(minutes=5, seconds=1)).timestamp())),
        3: make_node(
            3, "JustInside", lastHeard=int((now - dt.timedelta(hours=2) + dt.timedelta(seconds=1)).timestamp())
        ),
        4: make_node(4, "ExactlyWindow", lastHeard=int((now - dt.timedelta(hours=2)).timestamp())),
    }

    attrs = _online_node_attributes(nodes, now)

    assert attrs["online_node_names"] == ["ExactlySkew", "JustInside"]


def test_online_attributes_capped_at_most_recent_50() -> None:
    """A busy mesh lists only the 50 most recently heard, newest first."""
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
    nodes = {
        num: make_node(num, f"Node{num}", lastHeard=int((now - dt.timedelta(minutes=num)).timestamp()))
        for num in range(1, 61)
    }

    attrs = _online_node_attributes(nodes, now)

    assert len(attrs["online_nodes"]) == 50
    assert attrs["online_node_names"] == [f"Node{num}" for num in range(1, 51)]
    assert [node["num"] for node in attrs["online_nodes"]] == list(range(1, 51))


def test_online_attributes_duplicate_names_carry_their_node_id() -> None:
    """Same long name twice must still tell apart, the way notify entities do; unique names stay plain."""
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
    nodes = {
        1: make_node(1, "Base", lastHeard=int((now - dt.timedelta(minutes=1)).timestamp())),
        2: make_node(2, "Base", lastHeard=int((now - dt.timedelta(minutes=2)).timestamp())),
        3: make_node(3, "Unique", lastHeard=int((now - dt.timedelta(minutes=3)).timestamp())),
        # a name that itself reads like a suffixed duplicate must not collide with one either
        4: make_node(4, "Base (!00000001)", lastHeard=int((now - dt.timedelta(minutes=4)).timestamp())),
    }

    attrs = _online_node_attributes(nodes, now)

    assert attrs["online_node_names"] == [
        "Base (!00000001)",
        "Base (!00000002)",
        "Unique",
        "Base (!00000001) (!00000004)",
    ]
    # the structured list keeps the plain names; only the names list disambiguates
    assert [node["long_name"] for node in attrs["online_nodes"]] == ["Base", "Base", "Unique", "Base (!00000001)"]


def test_nodes_view_is_read_only_and_listing_does_not_mutate_the_db() -> None:
    """The sensor scans a read-only view: no deepcopy, no position transform, no writes back."""
    now = dt.datetime(2026, 12, 17, 12, 0, tzinfo=dt.UTC)
    nodes = {
        1: make_node(
            1,
            "Fresh",
            lastHeard=int((now - dt.timedelta(minutes=5)).timestamp()),
            position={"latitudeI": 123456789, "longitudeI": -987654321},
        ),
        2: make_node(2, "Stale", lastHeard=int((now - dt.timedelta(hours=3)).timestamp())),
    }
    before = deepcopy(nodes)
    client = object.__new__(MeshtasticApiClient)
    client._interface = SimpleNamespace(nodes=lambda: nodes)

    view = client.get_nodes_view()

    # The view wraps the live entries instead of copying them, and neither level can be written.
    assert view[1]["user"] is nodes[1]["user"]
    assert view[1]["position"] is nodes[1]["position"]
    with pytest.raises(TypeError, match="does not support item assignment"):
        view[3] = nodes[1]  # type: ignore[index]
    with pytest.raises(TypeError, match="does not support item assignment"):
        view[1]["lastHeard"] = 0  # type: ignore[index]

    attrs = _online_node_attributes(view, now)

    assert attrs["online_node_names"] == ["Fresh"]
    # Listing neither mutated the DB nor transformed the position the way a snapshot read does.
    assert nodes == before
    assert "latitude" not in nodes[1]["position"]


async def _setup_online_sensor(hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient) -> str:
    fake_client.nodes[GATEWAY_NUM] = make_node(
        GATEWAY_NUM, "Gateway", localStats={"numOnlineNodes": 2, "numTotalNodes": 5}
    )
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", lastHeard=_epoch(dt.timedelta(minutes=10)))
    fake_client.nodes[UNSELECTED_NUM] = make_node(
        UNSELECTED_NUM, "Unselected", lastHeard=_epoch(dt.timedelta(minutes=1))
    )
    fake_client.nodes[STALE_NUM] = make_node(STALE_NUM, "Stale", lastHeard=_epoch(dt.timedelta(hours=3)))
    fake_client.nodes[UNKNOWN_NUM] = make_node(UNKNOWN_NUM, "Unknown")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{GATEWAY_NUM}_stats_nodes_online"
    )
    assert entity_id is not None
    return entity_id


async def test_online_nodes_sensor_lists_names(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """Clicking the count shows who is online: every known node heard in two hours, selected or not."""
    entity_id = await _setup_online_sensor(hass, entry, fake_client)

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "2"
    # Most recently heard first; the gateway itself has no lastHeard, so it is not listed.
    assert state.attributes["online_node_names"] == ["Unselected", "Peer"]
    assert [node["num"] for node in state.attributes["online_nodes"]] == [UNSELECTED_NUM, PEER_NUM]
    # The live list is published, but Recorder stores the count only: the peer
    # list attributes are unrecorded on this sensor and no other.
    assert MeshtasticOnlineNodesSensor._unrecorded_attributes == frozenset({"online_nodes", "online_node_names"})
    assert MeshtasticSensor._unrecorded_attributes == frozenset()


async def test_online_node_drops_off_when_window_runs_out(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    entity_id = await _setup_online_sensor(hass, entry, fake_client)
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", lastHeard=_epoch(dt.timedelta(hours=1, minutes=59)))

    # A coordinator refresh recomputes the list and arms the expiry timer.
    entry.runtime_data.coordinator.async_update_listeners()
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state is not None
    assert "Peer" in state.attributes["online_node_names"]

    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=2))
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["online_node_names"] == ["Unselected"]


async def test_unselected_node_appears_on_recheck_when_list_empty(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """An unselected node becoming fresh shows up on the periodic recheck, no coordinator update needed."""
    fake_client.nodes[GATEWAY_NUM] = make_node(
        GATEWAY_NUM, "Gateway", localStats={"numOnlineNodes": 0, "numTotalNodes": 1}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{GATEWAY_NUM}_stats_nodes_online"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["online_node_names"] == []

    # The gateway cache learns of a fresh unselected peer; the coordinator discards it.
    fake_client.nodes[UNSELECTED_NUM] = make_node(UNSELECTED_NUM, "Unselected", lastHeard=_epoch(dt.timedelta(0)))
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=6))
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["online_node_names"] == ["Unselected"]


async def test_remote_online_nodes_sensor_keeps_count_without_gateway_list(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """A remote node reporting local stats keeps its own count, not the gateway's peer list."""
    fake_client.nodes[GATEWAY_NUM] = make_node(
        GATEWAY_NUM, "Gateway", localStats={"numOnlineNodes": 2, "numTotalNodes": 5}
    )
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        lastHeard=_epoch(dt.timedelta(minutes=10)),
        localStats={"numOnlineNodes": 7, "numTotalNodes": 9},
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    gateway_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{GATEWAY_NUM}_stats_nodes_online"
    )
    peer_id = registry.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_stats_nodes_online")
    assert gateway_id is not None
    assert peer_id is not None

    gateway_state = hass.states.get(gateway_id)
    assert gateway_state is not None
    assert gateway_state.attributes["online_node_names"] == ["Peer"]

    peer_state = hass.states.get(peer_id)
    assert peer_state is not None
    assert peer_state.state == "7"
    assert "online_nodes" not in peer_state.attributes
    assert "online_node_names" not in peer_state.attributes


async def test_online_list_not_published_when_connected_radio_changed(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """A reconnect to a different radio must not publish its peers under the old gateway entity."""
    entity_id = await _setup_online_sensor(hass, entry, fake_client)

    # The transport reconnects to the peer radio; the old gateway record remains
    # in the coordinator snapshot, so the entity still updates.
    fake_client.gateway_num = PEER_NUM
    entry.runtime_data.coordinator.async_update_listeners()
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["online_node_names"] == []
    assert state.attributes["online_nodes"] == []


async def test_expiry_timer_survives_gateway_missing_from_snapshot(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The expiry timer must not raise or stop when a rebuilt snapshot omits the gateway."""
    entity_id = await _setup_online_sensor(hass, entry, fake_client)
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", lastHeard=_epoch(dt.timedelta(hours=1, minutes=59)))
    entry.runtime_data.coordinator.async_update_listeners()
    await hass.async_block_till_done()

    gateway_record = entry.runtime_data.coordinator.data.pop(GATEWAY_NUM)
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=2))
    await hass.async_block_till_done()

    # Gateway rejoins the snapshot; the recheck refreshes the list, Peer expired.
    entry.runtime_data.coordinator.data[GATEWAY_NUM] = gateway_record
    async_fire_time_changed(hass, dt_util.utcnow() + dt.timedelta(minutes=8))
    await hass.async_block_till_done()

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["online_node_names"] == ["Unselected"]
