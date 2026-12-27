# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The device tracker of a selected node."""

from __future__ import annotations

import time
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.meshtastic import coordinator as coordinator_module
from custom_components.meshtastic import device_tracker
from custom_components.meshtastic.api import (
    EVENT_MESHTASTIC_API_NODE_UPDATED,
    EVENT_MESHTASTIC_API_PACKET,
    EVENT_MESHTASTIC_API_POSITION,
)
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


async def test_tracker_of_a_node_not_heard_for_hours_is_unknown(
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

    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN


async def test_tracker_goes_unknown_when_the_node_goes_quiet(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The tracker must go stale on its own, without waiting for another coordinator update."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() - timedelta(minutes=119)).timestamp()),
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
    await hass.async_block_till_done()

    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN


async def test_gateway_tracker_does_not_need_a_last_heard(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """The gateway does not hear itself, so its tracker cannot be judged by lastHeard."""
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway", position=POSITION)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _tracker_state(hass, entry, GATEWAY_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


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
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN

    coordinator = entry.runtime_data.coordinator
    data = {node_id: dict(node) for node_id, node in coordinator.data.items()}
    data[PEER_NUM]["lastHeard"] = int(dt_util.utcnow().timestamp())
    coordinator.async_set_updated_data(data)
    await hass.async_block_till_done()

    assert _tracker_state(hass, entry, PEER_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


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
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN
    # a live text packet, as the generic packet event reports it
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_PACKET,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {
                "from": PEER_NUM,
                "rxTime": int(dt_util.utcnow().timestamp()),
                "decoded": {"portnum": "TEXT_MESSAGE_APP"},
            },
        },
    )
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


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
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN

    for portnum, expected_known in (("STORE_FORWARD_APP", False), ("DETECTION_SENSOR_APP", True)):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_PACKET,
            {
                "config_entry_id": entry.entry_id,
                "node": PEER_NUM,
                "data": {"from": PEER_NUM, "decoded": {"portnum": portnum}},
            },
        )
        await hass.async_block_till_done()
        assert (_tracker_state(hass, entry, PEER_NUM) != STATE_UNKNOWN) is expected_known


async def test_tracker_deadline_passing_during_recomputation_still_expires(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Availability and the expiry timer must come from one time observation.

    Reading the clock twice let the deadline pass between the reads: the tracker
    stayed available and the timer was cancelled, so the stale position was
    reported until another coordinator update happened to arrive.
    """
    heard_at = dt_util.utcnow() - timedelta(minutes=119, seconds=30)
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", position=POSITION, lastHeard=int(heard_at.timestamp()))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    stale_at = heard_at + timedelta(hours=2)
    observations = iter([stale_at - timedelta(seconds=1), stale_at + timedelta(seconds=1)])
    monkeypatch.setattr(device_tracker.dt_util, "utcnow", lambda: next(observations, stale_at + timedelta(seconds=1)))
    coordinator = entry.runtime_data.coordinator
    coordinator.async_set_updated_data(coordinator.data)
    await hass.async_block_till_done()
    monkeypatch.undo()

    # either already unknown, or a timer is armed that expires it moments later
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN


async def test_replayed_stored_position_does_not_refresh_last_heard(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """
    Firmware replays stored positions after a reconnect; that is history.

    The replay must not mark a long-gone node fresh, and neither must a
    position timestamp from a sender clock running fast: the position's own
    time is not gateway receipt evidence. A live position packet, judged by
    its rxTime, does recover the tracker.
    """
    heard_at = dt_util.utcnow() - timedelta(hours=3)
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM, "Peer", position={**POSITION, "time": int(heard_at.timestamp())}, lastHeard=int(heard_at.timestamp())
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN

    # the stored copy replayed after config_complete_id, original time intact
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_POSITION,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {**POSITION, "time": int(heard_at.timestamp())},
        },
    )
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN

    # a position timestamped in the future by a fast sender clock is not
    # receipt evidence either; it must not keep the tracker fresh
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_POSITION,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {**POSITION, "time": int((dt_util.utcnow() + timedelta(days=1)).timestamp())},
        },
    )
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN
    assert entry.runtime_data.coordinator.data[PEER_NUM]["lastHeard"] == int(heard_at.timestamp())

    # a live position packet recovers it, judged by the packet's rxTime
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_PACKET,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {
                "from": PEER_NUM,
                "rxTime": int(dt_util.utcnow().timestamp()),
                "decoded": {"portnum": "POSITION_APP"},
            },
        },
    )
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


async def test_replayed_telemetry_packet_does_not_refresh_but_live_repeat_does(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """
    Packet rxTime, not payload equality, tells a replay from a live repeat.

    Firmware replays stored telemetry after a reconnect with its original
    rxTime; a live repeat of identical metrics carries a current one and
    must keep the tracker known.
    """
    heard_at = dt_util.utcnow() - timedelta(hours=3)
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", position=POSITION, lastHeard=int(heard_at.timestamp()))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN

    for rx_time, expected_known in ((int(heard_at.timestamp()), False), (int(dt_util.utcnow().timestamp()), True)):
        hass.bus.async_fire(
            EVENT_MESHTASTIC_API_PACKET,
            {
                "config_entry_id": entry.entry_id,
                "node": PEER_NUM,
                "data": {"from": PEER_NUM, "rxTime": rx_time, "decoded": {"portnum": "TELEMETRY_APP"}},
            },
        )
        await hass.async_block_till_done()
        assert (_tracker_state(hass, entry, PEER_NUM) != STATE_UNKNOWN) is expected_known


async def test_future_rx_time_is_clamped_to_receipt(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """A gateway clock running fast must not keep a tracker fresh for the skew plus two hours."""
    heard_at = dt_util.utcnow() - timedelta(hours=3)
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", position=POSITION, lastHeard=int(heard_at.timestamp()))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN

    before = int(time.time())
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_PACKET,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {
                "from": PEER_NUM,
                "rxTime": before + 86400,
                "decoded": {"portnum": "TEXT_MESSAGE_APP"},
            },
        },
    )
    await hass.async_block_till_done()
    last_heard = entry.runtime_data.coordinator.data[PEER_NUM]["lastHeard"]
    assert before <= last_heard <= int(time.time())
    assert _tracker_state(hass, entry, PEER_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


async def test_replayed_status_without_rx_time_does_not_refresh(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """
    Firmware also replays stored node status after a reconnect.

    When the stored last_heard is not a wall-clock time the replay carries
    no rxTime at all; receipt alone must not mark the node heard now.
    """
    heard_at = dt_util.utcnow() - timedelta(hours=3)
    fake_client.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", position=POSITION, lastHeard=int(heard_at.timestamp()))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_PACKET,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {"from": PEER_NUM, "decoded": {"portnum": "NODE_STATUS_APP"}},
        },
    )
    await hass.async_block_till_done()
    assert _tracker_state(hass, entry, PEER_NUM) == STATE_UNKNOWN
    assert entry.runtime_data.coordinator.data[PEER_NUM]["lastHeard"] == int(heard_at.timestamp())


async def test_future_snapshot_last_heard_is_clamped(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """A node DB lastHeard ahead of this clock is clamped on refresh, not kept as-is."""
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() + timedelta(days=1)).timestamp()),
    )
    before = int(time.time())
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    last_heard = entry.runtime_data.coordinator.data[PEER_NUM]["lastHeard"]
    assert before <= last_heard <= int(time.time())


async def test_coordinator_preserves_local_receipt_across_snapshots(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """A node snapshot with an older lastHeard must not undo a just-heard live packet."""
    entry.runtime_data = SimpleNamespace(client=fake_client)
    coordinator_instance = coordinator_module.MeshtasticDataUpdateCoordinator(hass=hass, config_entry=entry)
    now = int(time.time())
    coordinator_instance.data = {PEER_NUM: {"num": PEER_NUM, "lastHeard": now, "user": {"longName": "Peer"}}}
    # node announcement republishing the radio DB's older lastHeard
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_NODE_UPDATED,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {"num": PEER_NUM, "lastHeard": now - 7200, "user": {"longName": "Peer2"}},
        },
    )
    await hass.async_block_till_done()
    assert coordinator_instance.data[PEER_NUM]["lastHeard"] == now
    assert coordinator_instance.data[PEER_NUM]["user"]["longName"] == "Peer2"
    await coordinator_instance.async_shutdown()


async def test_a_rejoining_selected_node_keeps_its_receipt_freshness(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """
    The generic packet event lands before the position event that recreates a selected node.

    Its rxTime is the receipt evidence; dropping it because the node has no
    entry yet would recreate the node with a position but no lastHeard, and
    the tracker would clear that fresh position as stale. A bare packet must
    still not create a timestamp-only node.
    """
    fake_client.nodes[PEER_NUM] = make_node(
        PEER_NUM,
        "Peer",
        position=POSITION,
        lastHeard=int((dt_util.utcnow() - timedelta(hours=3)).timestamp()),
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    # a reboot rebuilt the node DB without the selected peer
    coordinator.async_set_updated_data(
        {node_id: node for node_id, node in coordinator.data.items() if node_id != PEER_NUM}
    )
    await hass.async_block_till_done()
    assert PEER_NUM not in coordinator.data

    heard_at = int(dt_util.utcnow().timestamp())
    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_PACKET,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {"from": PEER_NUM, "rxTime": heard_at, "decoded": {"portnum": "POSITION_APP"}},
        },
    )
    await hass.async_block_till_done()
    assert PEER_NUM not in coordinator.data

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_POSITION,
        {"config_entry_id": entry.entry_id, "node": PEER_NUM, "data": dict(POSITION)},
    )
    await hass.async_block_till_done()

    assert coordinator.data[PEER_NUM]["lastHeard"] == heard_at
    assert _tracker_state(hass, entry, PEER_NUM) not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
