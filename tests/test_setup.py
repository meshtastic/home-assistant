# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""Entry setup and unload with a fake radio client."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic import async_setup_meshtastic_chat, services
from custom_components.meshtastic.api import (
    EVENT_MESHTASTIC_API_TELEMETRY,
    EventMeshtasticApiTelemetryType,
    MeshtasticApiClient,
    MeshtasticApiClientError,
)
from custom_components.meshtastic.chat import DATA_CHAT
from custom_components.meshtastic.const import CONF_GATEWAY_PUBLIC_KEY, DOMAIN
from custom_components.meshtastic.frontend import CHAT_PANEL_URL_PATH
from custom_components.meshtastic.services import SUPPORTED_SERVICES

from .conftest import GATEWAY_KEY, GATEWAY_NUM, PEER_NUM, FakeClient, canonical, make_node

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

OTHER_NUM = 0x33333333


async def test_setup_creates_devices_and_entities_for_the_selected_nodes(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Unselected")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    fake_client.connect.assert_awaited_once()
    assert entry.runtime_data.client is fake_client
    assert entry.runtime_data.gateway_node["num"] == GATEWAY_NUM

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert {ident for d in devices for domain, ident in d.identifiers if domain == DOMAIN} == {
        str(GATEWAY_NUM),
        str(PEER_NUM),
    }
    peer = next(d for d in devices if (DOMAIN, str(PEER_NUM)) in d.identifiers)
    gateway = next(d for d in devices if (DOMAIN, str(GATEWAY_NUM)) in d.identifiers)
    assert peer.name == "Peer"
    assert peer.via_device_id == gateway.id

    unique_ids = {e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}
    assert f"{entry.entry_id}_gateway_{GATEWAY_NUM}" in unique_ids
    assert f"{entry.entry_id}_channel_{GATEWAY_NUM}_0" in unique_ids
    assert f"{entry.entry_id}_sensor_{PEER_NUM}_node_long_name" in unique_ids
    assert f"meshtastic_node_{PEER_NUM}" in unique_ids
    assert not any(f"_sensor_{OTHER_NUM}_" in unique_id for unique_id in unique_ids)


async def test_unload_disconnects_the_client_and_keeps_the_registries(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.NOT_LOADED
    fake_client.disconnect.assert_awaited_once()


@pytest.mark.usefixtures("fake_client")
async def test_the_actions_stay_registered_with_no_gateway_loaded(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.config_entry is entry

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert set(SUPPORTED_SERVICES) <= set(hass.services.async_services_for_domain(DOMAIN))
    assert entry.entry_id not in services._service_handlers
    assert dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)


async def test_connect_failure_retries_setup(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    fake_client.connect.side_effect = ConnectionError

    assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    fake_client.disconnect.assert_not_awaited()


@pytest.mark.parametrize("disconnect_fails", [False, True])
async def test_failure_after_connect_disconnects_and_clears_runtime_data(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient, *, disconnect_fails: bool
) -> None:
    if disconnect_fails:
        fake_client.disconnect.side_effect = RuntimeError
    with patch("custom_components.meshtastic._setup_meshtastic_devices", side_effect=RuntimeError("boom")):
        assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    fake_client.connect.assert_awaited_once()
    fake_client.disconnect.assert_awaited_once()
    assert getattr(entry, "runtime_data", None) is None


@pytest.mark.usefixtures("fake_client")
async def test_entities_attach_to_the_config_entry_and_device_without_a_warning(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert "attach a device to an entity" not in caplog.text
    gateway_device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(GATEWAY_NUM)), entry.entry_id)
    registry = er.async_get(hass)
    for unique_id in (
        f"{entry.entry_id}_gateway_{GATEWAY_NUM}",
        f"{entry.entry_id}_channel_{GATEWAY_NUM}_0",
        f"{entry.entry_id}_messages_{GATEWAY_NUM}_dm",
    ):
        entity_id = registry.async_get_entity_id(DOMAIN, DOMAIN, unique_id)
        assert entity_id is not None
        registry_entry = registry.async_get(entity_id)
        assert registry_entry.config_entry_id == entry.entry_id
        assert registry_entry.device_id == gateway_device.id
    assert registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}") == (
        "meshtastic.gateway_gate"
    )


@pytest.mark.usefixtures("fake_client")
async def test_unload_removes_the_entities_and_setup_can_run_again(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    gateway_entity_id = registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}")
    assert hass.states.get(gateway_entity_id) is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(gateway_entity_id).state == "unavailable"
    assert registry.async_get(gateway_entity_id) is not None

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(gateway_entity_id).state != "unavailable"


@pytest.mark.usefixtures("fake_client")
async def test_failure_after_the_platform_is_set_up_leaves_no_platform_behind(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    with patch("custom_components.meshtastic.services.async_register_gateway", side_effect=RuntimeError("boom")):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_a_radio_that_stops_answering_mid_setup_retries(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    with patch.object(fake_client, "async_get_all_nodes", side_effect=MeshtasticApiClientError("Node not ready")):
        assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    fake_client.disconnect.assert_awaited_once()


async def test_wind_direction_is_an_angle(hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient) -> None:
    fake_client.nodes[PEER_NUM]["environmentMetrics"] = {"windDirection": 270, "windSpeed": 3.5}

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_environment_wind_direction"
    )
    state = hass.states.get(entity_id)
    assert state.attributes["device_class"] == "wind_direction"
    assert state.attributes["state_class"] == "measurement_angle"
    assert state.state == "270"


async def test_air_quality_sensors_use_the_meshtastic_pm_classes_and_particle_counts(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    fake_client.nodes[PEER_NUM]["airQualityMetrics"] = {
        "pm10Standard": 9,
        "pm100Standard": 20,
        "pm10Environmental": 8,
        "pm100Environmental": 19,
        "particles03um": 605,
    }

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    def attributes(key: str) -> dict:
        entity_id = er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_airquality_{key}"
        )
        return hass.states.get(entity_id).attributes

    assert attributes("pm10_standard")["device_class"] == "pm1"
    assert attributes("pm100_standard")["device_class"] == "pm10"
    assert attributes("pm10_environmental")["device_class"] == "pm1"
    assert attributes("pm100_environmental")["device_class"] == "pm10"
    assert attributes("particles03um")["unit_of_measurement"] == "particles/dL"
    assert "device_class" not in attributes("particles03um")


@pytest.mark.usefixtures("fake_client")
async def test_air_quality_telemetry_events_update_the_coordinator(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_TELEMETRY,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {"pm25Standard": 15},
            "telemetry_type": EventMeshtasticApiTelemetryType.AIR_QUALITY_METRICS,
        },
    )
    await hass.async_block_till_done()

    assert entry.runtime_data.coordinator.data[PEER_NUM]["airQualityMetrics"] == {"pm25Standard": 15}


@pytest.mark.usefixtures("fake_client")
async def test_environment_telemetry_clears_stale_metrics(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_TELEMETRY,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {"temperature": 25},
            "telemetry_type": EventMeshtasticApiTelemetryType.ENVIRONMENT_METRICS,
        },
    )
    await hass.async_block_till_done()

    assert entry.runtime_data.coordinator.data[PEER_NUM]["environmentMetrics"] == {"temperature": 25}

    hass.bus.async_fire(
        EVENT_MESHTASTIC_API_TELEMETRY,
        {
            "config_entry_id": entry.entry_id,
            "node": PEER_NUM,
            "data": {},
            "telemetry_type": EventMeshtasticApiTelemetryType.ENVIRONMENT_METRICS,
        },
    )
    await hass.async_block_till_done()

    assert entry.runtime_data.coordinator.data[PEER_NUM]["environmentMetrics"] == {}


async def test_empty_environment_telemetry_emits_event(hass: HomeAssistant) -> None:
    events = []
    hass.bus.async_listen(EVENT_MESHTASTIC_API_TELEMETRY, lambda event: events.append(event.data))

    client = MeshtasticApiClient.__new__(MeshtasticApiClient)
    client._hass = hass
    client._config_entry_id = "test_entry"

    node = SimpleNamespace(id=PEER_NUM, long_name="Peer")

    await client._on_telemetry(node, {"environmentMetrics": {}})
    await hass.async_block_till_done()
    assert len(events) == 1
    assert events[0]["data"] == {}
    assert events[0]["telemetry_type"] == EventMeshtasticApiTelemetryType.ENVIRONMENT_METRICS


async def test_environment_sensor_becomes_unavailable_and_recovers(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    fake_client.nodes[PEER_NUM]["environmentMetrics"] = {"distance": 121}

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_environment_distance"
    )
    assert entity_id is not None

    assert hass.states.get(entity_id).state == "121"
    assert hass.states.get(entity_id).state != "unavailable"

    fake_client.nodes[PEER_NUM]["environmentMetrics"] = {}
    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == "unavailable"

    fake_client.nodes[PEER_NUM]["environmentMetrics"] = {"distance": 131}
    entry.runtime_data.coordinator.async_set_updated_data(dict(fake_client.nodes))
    await hass.async_block_till_done()

    assert hass.states.get(entity_id).state == "131"
    assert hass.states.get(entity_id).state != "unavailable"


@pytest.mark.parametrize(
    ("short_name", "long_name", "prefix"),
    [
        pytest.param("Gate", "Gateway", "gate_", id="plain"),
        pytest.param("😀", "😀 Base", "b_", id="emoji"),
        pytest.param("Дом", "Домашний", "dom_", id="cyrillic"),
        pytest.param("A b", "Gateway", "a_b_", id="space"),
        pytest.param("A-b.", "Gateway", "a_b_", id="punctuation"),
        pytest.param("", "", "", id="empty"),
    ],
)
async def test_gateway_name_gives_valid_entity_ids(  # noqa: PLR0913
    hass: HomeAssistant,
    entry: MockConfigEntry,
    fake_client: FakeClient,
    caplog: pytest.LogCaptureFixture,
    short_name: str,
    long_name: str,
    prefix: str,
) -> None:
    fake_client.nodes[GATEWAY_NUM]["user"].update(shortName=short_name, longName=long_name)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_node_long_name"
    )
    assert entity_id == f"sensor.meshtastic_{prefix}{PEER_NUM}_node_long_name"
    assert "invalid entity ID" not in caplog.text


async def test_setup_refuses_gateway_with_different_key_than_saved(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: "b3RoZXI="})
    assert GATEWAY_KEY != "b3RoZXI="

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == "b3RoZXI="
    fake_client.disconnect.assert_awaited_once()


async def test_setup_allows_renumbered_gateway_with_saved_key(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    renumbered = make_node(canonical(GATEWAY_KEY), "Gateway", GATEWAY_KEY)
    fake_client.nodes[renumbered["num"]] = renumbered
    fake_client.gateway_num = renumbered["num"]

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_setup_fails_when_gateway_identity_is_refused_mid_setup(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})

    async def refuse_during_device_setup(*_args: object, **_kwargs: object) -> dict:
        # the link dropped and reconnected to a different keyed radio, which the client refused
        fake_client.identity_refused = True
        return {}

    with patch("custom_components.meshtastic._setup_meshtastic_devices", new=refuse_during_device_setup):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.entry_id not in services._service_handlers
    fake_client.disconnect.assert_awaited_once()


async def test_setup_fails_when_gateway_identity_is_refused_after_services_register(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})

    async def refuse_during_proxy_setup(*_args: object, **_kwargs: object) -> None:
        fake_client.identity_refused = True

    with patch("custom_components.meshtastic.async_setup_tcp_proxy", new=refuse_during_proxy_setup):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.entry_id not in services._service_handlers
    fake_client.disconnect.assert_awaited_once()


async def test_setup_refusal_is_not_converted_to_a_retry(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})

    async def refuse_and_fail(*_args: object, **_kwargs: object) -> dict:
        fake_client.identity_refused = True
        msg = "Node not ready"
        raise MeshtasticApiClientError(msg)

    with patch("custom_components.meshtastic._setup_meshtastic_devices", new=refuse_and_fail):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_setup_failure_after_chat_setup_unregisters_the_chat(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY},
        options={**entry.options, "chat": {"enable": True, "require_admin": False}},
    )

    async def refuse_after_chat_setup(*args: object, **kwargs: object) -> bool:
        # chat registers, then the final identity check refuses the gateway
        result = await async_setup_meshtastic_chat(*args, **kwargs)  # type: ignore[arg-type]
        assert entry.entry_id in hass.data[DATA_CHAT]
        fake_client.identity_refused = True
        return result

    with (
        patch("custom_components.meshtastic.async_setup_meshtastic_chat", new=refuse_after_chat_setup),
        patch("custom_components.meshtastic.frontend._async_register_static_path", AsyncMock()),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.entry_id not in hass.data.get(DATA_CHAT, {})
    assert CHAT_PANEL_URL_PATH not in hass.data.get("frontend_panels", {})
    fake_client.disconnect.assert_awaited_once()
