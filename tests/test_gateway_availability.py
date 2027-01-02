# SPDX-FileCopyrightText: 2026 Meshtastic contributors
#
# SPDX-License-Identifier: MIT

"""Offline tests for gateway link state: fake connection and fake API client, no sockets."""

import asyncio
import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityDescription
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.meshtastic.aiomeshtastic import interface as interface_module
from custom_components.meshtastic.aiomeshtastic.interface import ConnectionState, MeshInterface
from custom_components.meshtastic.api import MeshtasticApiClientError
from custom_components.meshtastic.const import CONF_OPTION_FILTER_NODES
from custom_components.meshtastic.coordinator import GATEWAY_LINK_GRACE_PERIOD, MeshtasticDataUpdateCoordinator
from custom_components.meshtastic.entity import MeshtasticNodeEntity
from custom_components.meshtastic.sensor import MeshtasticSensor, MeshtasticSensorEntityDescription

NODE = 1234


class FakeConnection:
    def __init__(self, *, reconnect_failures: int = 0) -> None:
        self.reconnect_failures = reconnect_failures
        self.reconnect_calls = 0

    async def reconnect(self, *, force: bool = False) -> bool:  # noqa: ARG002
        self.reconnect_calls += 1
        if self.reconnect_calls <= self.reconnect_failures:
            raise ConnectionError
        return True

    async def request_config(self, minimal: bool = False, on_packet: object = None) -> bool:  # noqa: ARG002, FBT001, FBT002
        return True


def running_interface(connection: FakeConnection, monkeypatch: pytest.MonkeyPatch) -> MeshInterface:
    monkeypatch.setattr(interface_module.random, "randint", lambda _a, _b: 0)
    interface = MeshInterface(connection=connection, enable_mqtt_proxy=False)
    interface._is_running.set()
    return interface


async def test_interface_reports_reconnect_then_connected(monkeypatch: pytest.MonkeyPatch) -> None:
    interface = running_interface(FakeConnection(), monkeypatch)
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)

    await interface._reconnect_while_running()

    assert states == [ConnectionState.RECONNECTING, ConnectionState.CONNECTED]
    assert interface.connection_state == ConnectionState.CONNECTED


async def test_restart_probe_during_retry_does_not_start_a_second_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection(reconnect_failures=1)
    interface = running_interface(connection, monkeypatch)
    interface._connected_node_ready.set()
    probe = AsyncMock(side_effect=ConnectionError)
    monkeypatch.setattr(interface, "request_connection_status", probe)

    async def during_backoff(_delay: float) -> None:
        await interface._check_connection("Restart check")

    with patch.object(asyncio, "sleep", side_effect=during_backoff) as sleep:
        await interface._reconnect_while_running()
        sleep.assert_awaited_once()

    assert connection.reconnect_calls == 2
    probe.assert_not_awaited()
    assert interface.connection_state == ConnectionState.CONNECTED


async def test_concurrent_reconnect_waits_for_the_same_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection()
    interface = running_interface(connection, monkeypatch)
    configuring = asyncio.Event()
    finish = asyncio.Event()

    async def request_config(**_kwargs: object) -> bool:
        configuring.set()
        return await finish.wait()

    monkeypatch.setattr(connection, "request_config", request_config)
    first = asyncio.create_task(interface._reconnect_while_running())
    await asyncio.wait_for(configuring.wait(), timeout=5)
    second = asyncio.create_task(interface._reconnect_while_running(force=True))
    await asyncio.sleep(0)
    assert not second.done()

    finish.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
    assert connection.reconnect_calls == 1
    assert interface.connection_state == ConnectionState.CONNECTED


@pytest.mark.parametrize("failure", [ConnectionError(), TimeoutError(), False])
async def test_failed_config_forces_a_new_transport(
    monkeypatch: pytest.MonkeyPatch, *, failure: Exception | bool
) -> None:
    connection = FakeConnection()
    interface = running_interface(connection, monkeypatch)
    reconnect = AsyncMock(return_value=False)
    monkeypatch.setattr(connection, "reconnect", reconnect)
    monkeypatch.setattr(connection, "request_config", AsyncMock(side_effect=[failure, True]))

    await interface._reconnect_while_running()

    assert reconnect.await_args_list == [call(force=False), call(force=True)]
    assert interface.connection_state == ConnectionState.CONNECTED


async def test_interface_reports_each_state_once_across_failed_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection(reconnect_failures=9)
    interface = running_interface(connection, monkeypatch)
    states: list[ConnectionState] = []
    interface.add_connection_state_listener(states.append)

    await interface._reconnect_while_running()

    assert connection.reconnect_calls == 10
    assert states == [ConnectionState.RECONNECTING, ConnectionState.FAILED, ConnectionState.CONNECTED]


async def test_interface_listener_can_be_removed_and_cannot_break_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    interface = running_interface(FakeConnection(), monkeypatch)
    states: list[ConnectionState] = []

    def broken(_state: ConnectionState) -> None:
        raise RuntimeError

    interface.add_connection_state_listener(broken)
    remove = interface.add_connection_state_listener(states.append)
    remove()

    await interface._reconnect_while_running()

    assert states == []
    assert interface.connection_state == ConnectionState.CONNECTED


class FakeClient:
    def __init__(self) -> None:
        self.nodes: dict[int, dict[str, Any]] = {NODE: {"num": NODE, "user": {"longName": "n"}}}
        self.calls = 0
        self.fail = False

    async def async_get_all_nodes(self) -> dict[int, dict[str, Any]]:
        self.calls += 1
        return self.nodes

    def get_node_view(self, node_id: int) -> dict[str, Any]:
        return self.nodes.get(node_id, {})

    def get_peer_reading_owners(self) -> dict[int, str]:
        return {}


class Sensor(MeshtasticNodeEntity):
    def _async_update_attrs(self) -> None:
        pass


@pytest.fixture
async def coordinator(hass: HomeAssistant) -> AsyncIterator[tuple[MeshtasticDataUpdateCoordinator, FakeClient]]:
    entry = MockConfigEntry(domain="meshtastic", options={CONF_OPTION_FILTER_NODES: [{"id": NODE}]})
    client = FakeClient()
    entry.runtime_data = SimpleNamespace(client=client)
    coordinator = MeshtasticDataUpdateCoordinator(hass, entry)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    yield coordinator, client
    await coordinator.async_shutdown()


async def advance(hass: HomeAssistant, delta: timedelta) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + delta)
    await hass.async_block_till_done()


async def test_short_drop_within_grace_keeps_entities_available(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator, _client = coordinator
    caplog.set_level(logging.DEBUG)

    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD / 2)
    coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD * 2)

    assert coordinator.last_update_success
    assert not [r for r in caplog.records if r.levelno >= logging.INFO and "gateway" in r.getMessage().lower()]


async def test_short_drop_still_refreshes_the_rebuilt_node_database(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
) -> None:
    # a serial radio that reboots and answers again inside the grace period: the restart clears and
    # rebuilds the node DB, so keeping the pre-reboot coordinator data would strand renamed or
    # removed nodes (and drop events for new ones) until the hourly poll
    coordinator, client = coordinator
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD / 2)
    client.nodes = {NODE: {"num": NODE, "user": {"longName": "renamed"}}}
    calls = client.calls

    coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
    await hass.async_block_till_done()
    await asyncio.sleep(0)

    assert coordinator.last_update_success
    assert client.calls > calls
    assert coordinator.data[NODE]["user"]["longName"] == "renamed"


async def test_long_drop_marks_unavailable_and_logs_once(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator, _client = coordinator
    entity = Sensor(coordinator, {}, NODE, "sensor", EntityDescription(key="k"))
    assert entity.available

    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    coordinator.async_connection_state_changed(ConnectionState.FAILED)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD + timedelta(seconds=1))
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    coordinator.async_connection_state_changed(ConnectionState.FAILED)

    assert not coordinator.last_update_success
    assert not entity.available
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "gateway" in r.getMessage().lower()]
    assert len(warnings) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_poll_does_not_revive_entities_from_cached_nodes_while_down(
    hass: HomeAssistant, coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient]
) -> None:
    coordinator, client = coordinator
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD + timedelta(seconds=1))
    calls = client.calls

    await coordinator.async_refresh()

    assert not coordinator.last_update_success
    assert client.calls == calls


async def test_poll_during_grace_neither_flips_nor_reads_the_cache(
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
) -> None:
    coordinator, client = coordinator
    calls = client.calls
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert client.calls == calls


async def test_events_are_ignored_while_unavailable(
    hass: HomeAssistant, coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient]
) -> None:
    coordinator, _client = coordinator
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD + timedelta(seconds=1))

    hass.bus.async_fire(
        "meshtastic_api_position",
        {"config_entry_id": coordinator.config_entry.entry_id, "node": NODE, "data": {"latitude": 1.0}},
    )
    await hass.async_block_till_done()

    assert not coordinator.last_update_success
    assert "position" not in coordinator.data[NODE]


async def test_reconnect_refreshes_data_and_logs_recovery_once(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator, client = coordinator
    entity = Sensor(coordinator, {}, NODE, "sensor", EntityDescription(key="k"))
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD + timedelta(seconds=1))
    assert not entity.available
    client.nodes = {NODE: {"num": NODE, "user": {"longName": "renamed"}}}
    caplog.set_level(logging.INFO)
    caplog.clear()

    coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
    await hass.async_block_till_done()
    await asyncio.sleep(0)

    assert coordinator.last_update_success
    assert entity.available
    assert coordinator.data[NODE]["user"]["longName"] == "renamed"
    recoveries = [r for r in caplog.records if r.levelno == logging.INFO and "restored" in r.getMessage()]
    assert len(recoveries) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
    await hass.async_block_till_done()
    assert len([r for r in caplog.records if "restored" in r.getMessage()]) == 1


async def test_selected_node_missing_after_reboot_rejoins_when_it_announces_again(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
) -> None:
    coordinator, client = coordinator
    entity = MeshtasticSensor(
        coordinator,
        MeshtasticSensorEntityDescription(
            key="node_long_name",
            value_fn=lambda device: device.coordinator.data[device.node_id].get("user", {}).get("longName", None),
        ),
        {},
        NODE,
    )
    entity.hass = hass
    entity._async_update_attrs()
    remove_listener = coordinator.async_add_listener(entity._handle_coordinator_update)
    try:
        assert entity.available
        assert entity.native_value == "n"

        # quick reboot inside the grace period, and the selected peer is missing
        # from the rebuilt node database the refresh reads
        coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
        client.nodes = {}
        coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
        await hass.async_block_till_done()
        await asyncio.sleep(0)

        # the entity tolerates its node being gone instead of raising KeyError
        assert coordinator.data == {}
        assert not entity.available

        # an unselected node announcing itself still does not join the coordinator
        hass.bus.async_fire(
            "meshtastic_api_node_updated",
            {
                "config_entry_id": coordinator.config_entry.entry_id,
                "node": 9999,
                "data": {"num": 9999, "user": {"longName": "stranger"}},
                "is_new": True,
            },
        )
        await hass.async_block_till_done()
        assert 9999 not in coordinator.data

        # the selected peer announces itself again under a new name and rejoins
        hass.bus.async_fire(
            "meshtastic_api_node_updated",
            {
                "config_entry_id": coordinator.config_entry.entry_id,
                "node": NODE,
                "data": {"num": NODE, "user": {"longName": "renamed peer"}},
                "is_new": False,
            },
        )
        await hass.async_block_till_done()

        assert coordinator.data[NODE]["user"]["longName"] == "renamed peer"
        assert entity.available
        assert entity.native_value == "renamed peer"
    finally:
        remove_listener()


async def test_selected_node_missing_from_coordinator_rejoins_on_telemetry(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
) -> None:
    coordinator, client = coordinator
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    client.nodes = {}
    coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
    await hass.async_block_till_done()
    await asyncio.sleep(0)
    assert coordinator.data == {}

    hass.bus.async_fire(
        "meshtastic_api_telemetry",
        {
            "config_entry_id": coordinator.config_entry.entry_id,
            "node": NODE,
            "data": {"batteryLevel": 87},
            "telemetry_type": "device_metrics",
        },
    )
    await hass.async_block_till_done()

    assert coordinator.data[NODE]["deviceMetrics"] == {"batteryLevel": 87}


async def test_packet_from_selected_node_missing_from_coordinator_creates_no_entry(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A bare packet must not recreate a missing selected node holding only lastHeard."""
    coordinator, client = coordinator
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    client.nodes = {}
    coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
    await hass.async_block_till_done()
    await asyncio.sleep(0)
    assert coordinator.data == {}

    caplog.clear()
    hass.bus.async_fire(
        "meshtastic_api_packet",
        {
            "config_entry_id": coordinator.config_entry.entry_id,
            "node": NODE,
            "data": {"from": NODE, "decoded": {"portnum": "TEXT_MESSAGE_APP"}},
        },
    )
    await hass.async_block_till_done()

    assert coordinator.data == {}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_selected_node_numbers_follow_replaced_options(
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
) -> None:
    """Memoised selected numbers must not go stale when options are replaced."""
    coordinator, _client = coordinator
    assert set(coordinator._selected_node_nums()) == {NODE}
    assert set(coordinator._selected_node_nums()) == {NODE}

    # async_update_entry replaces the options mapping wholesale; the mock entry
    # is not registered with hass, so replace it the same way directly
    object.__setattr__(
        coordinator.config_entry,
        "options",
        MappingProxyType({CONF_OPTION_FILTER_NODES: [{"id": 5678}, {"name": "no id"}]}),
    )

    assert set(coordinator._selected_node_nums()) == {5678}


async def test_a_drop_after_a_failed_refresh_gets_the_grace_period_again(
    hass: HomeAssistant,
    coordinator: tuple[MeshtasticDataUpdateCoordinator, FakeClient],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator, client = coordinator
    entity = Sensor(coordinator, {}, NODE, "sensor", EntityDescription(key="k"))
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD + timedelta(seconds=1))
    assert not coordinator.gateway_available

    monkeypatch.setattr(client, "async_get_all_nodes", AsyncMock(side_effect=MeshtasticApiClientError("not ready")))
    coordinator.async_connection_state_changed(ConnectionState.CONNECTED)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.gateway_available
    assert not entity.available

    caplog.clear()
    coordinator.async_connection_state_changed(ConnectionState.RECONNECTING)
    assert coordinator.gateway_available
    await advance(hass, GATEWAY_LINK_GRACE_PERIOD + timedelta(seconds=1))
    assert not coordinator.gateway_available
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
