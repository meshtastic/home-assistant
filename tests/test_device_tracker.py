# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The device tracker of a selected node."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.meshtastic import device_tracker
from custom_components.meshtastic.api import EVENT_MESHTASTIC_API_PACKET, EVENT_MESHTASTIC_API_TEXT_MESSAGE
from custom_components.meshtastic.const import DOMAIN

from .conftest import GATEWAY_NUM, PEER_NUM, make_node

if TYPE_CHECKING:
    import pytest
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

    from .conftest import FakeClient

POSITION = {"latitude": 48.137, "longitude": 11.575, "precisionBits": 24}


def _tracker_state(hass: HomeAssistant, entry: MockConfigEntry, node_id: int) -> str | None:
    entity_id = er.async_get(hass).async_get_entity_id(
        "device_tracker", DOMAIN, f"{entry.entry_id}_device_tracker_{node_id}_node_position"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    return state.state if state is not None else None


async def test_tracker_has_the_position_as_soon_as_it_is_added(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The coordinator already holds the position; the tracker must not wait for the next update to show it."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM, "Peer", position=POSITION, lastHeard=int(dt_util.utcnow().timestamp())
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


async def test_tracker_of_a_node_not_heard_for_hours_is_unavailable(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """A node that is off must not keep reporting its last position as current (issue #91)."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() - timedelta(hours=3)).timestamp()),
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNAVAILABLE


async def test_tracker_goes_unavailable_when_the_node_goes_quiet(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The tracker must go stale on its own, without waiting for another coordinator update."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() - timedelta(minutes=30)).timestamp()),
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) != STATE_UNAVAILABLE

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=31))
    await hass.async_block_till_done()

    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNAVAILABLE


async def test_gateway_tracker_does_not_need_a_last_heard(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The gateway does not hear itself, so its tracker cannot be judged by lastHeard."""
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway", position=POSITION)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _tracker_state(hass, entry, GATEWAY_NUM) != STATE_UNAVAILABLE


async def test_tracker_recovers_when_the_node_is_heard_again(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """A stale tracker must come back as soon as the node is heard from again."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() - timedelta(hours=3)).timestamp()),
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNAVAILABLE

    coordinator = entry.runtime_data.coordinator
    data = {node_id: dict(node) for node_id, node in coordinator.data.items()}
    data[PEER_NUM]["lastHeard"] = int(dt_util.utcnow().timestamp())
    coordinator.async_set_updated_data(data)
    await hass.async_block_till_done()

    assert _tracker_state(hass, entry, PEER_NUM) != STATE_UNAVAILABLE


async def test_tracker_recovers_on_live_text_from_peer(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """Ordinary text proves the peer was heard now, even without a node-DB refresh."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() - timedelta(hours=3)).timestamp()),
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNAVAILABLE
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_TEXT_MESSAGE,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {
                "from": PEER_NUM,
                "store_forward": False,
                "gateway": GATEWAY_NUM,
                "to": {"node": None, "channel": 0},
                "message": "hi",
            },
            "message_id": 1,
        },
    )
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) != STATE_UNAVAILABLE


async def test_tracker_recovers_on_live_detection_sensor_packet(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """
    Any live packet proves the peer was heard now, not only text/telemetry/position.

    A detection-sensor packet can carry rx_time=0, so the radio DB never advances
    lastHeard for it; the generic packet event is the receipt evidence. A Store &
    Forward replay is history and must not count.
    """
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() - timedelta(hours=3)).timestamp()),
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNAVAILABLE

    for portnum, expected_available in (("STORE_FORWARD_APP", False), ("DETECTION_SENSOR_APP", True)):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_PACKET,
            {
                "config_entry_id": entry.entry_id,
                "node": PEER_NUM,
                "data": {"from": PEER_NUM, "decoded": {"portnum": portnum}},
            },
        )
        await hass.async_block_till_done()
        assert (_tracker_state(hass, entry, PEER_NUM) != STATE_UNAVAILABLE) is expected_available


async def test_tracker_deadline_passing_during_recomputation_still_expires(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Availability and the expiry timer must come from one time observation.

    Reading the clock twice let the deadline pass between the reads: the tracker
    stayed available and the timer was cancelled, so the stale position was
    reported until another coordinator update happened to arrive.
    """
    heard_at = dt_util.utcnow() - timedelta(minutes=59, seconds=30)
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", position=POSITION, lastHeard=int(heard_at.timestamp()))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) != STATE_UNAVAILABLE

    stale_at = heard_at + timedelta(hours=1)
    observations = iter([stale_at - timedelta(seconds=1), stale_at + timedelta(seconds=1)])
    monkeypatch.setattr(device_tracker.dt_util, "utcnow", lambda: next(observations, stale_at + timedelta(seconds=1)))
    coordinator = entry.runtime_data.coordinator
    coordinator.async_set_updated_data(coordinator.data)
    await hass.async_block_till_done()
    monkeypatch.undo()

    # either already unavailable, or a timer is armed that expires it moments later
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNAVAILABLE
