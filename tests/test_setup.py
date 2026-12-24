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

from custom_components import meshtastic as meshtastic_module
from custom_components.meshtastic import async_setup_meshtastic_chat, services
from custom_components.meshtastic.api import (
    EVENT_MESHTASTIC_API_TELEMETRY,
    EventMeshtasticApiTelemetryType,
    MeshtasticApiClient,
    MeshtasticApiClientError,
)
from custom_components.meshtastic.chat import DATA_CHAT
from custom_components.meshtastic.const import (
    CONF_GATEWAY_NODE_NUM,
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    DOMAIN,
)
from custom_components.meshtastic.frontend import CHAT_PANEL_URL_PATH
from custom_components.meshtastic.renumber import gateway_entity_nums, known_gateway_node_num
from custom_components.meshtastic.services import SUPPORTED_SERVICES

from .conftest import GATEWAY_KEY, GATEWAY_NUM, PEER_KEY, PEER_NUM, FakeClient, canonical, make_entry, make_node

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


@pytest.mark.parametrize("saved_key", [GATEWAY_KEY, None])
async def test_setup_refuses_keyless_gateway_with_a_different_number_than_known(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient, saved_key: str | None
) -> None:
    # the entry's known number is its unique id; a keyless replacement at a
    # different number is refused whether or not a key was saved
    if saved_key:
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: saved_key})
    replacement = make_node(OTHER_NUM, "Replacement")
    fake_client.nodes[OTHER_NUM] = replacement
    fake_client.gateway_num = OTHER_NUM

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    if saved_key:
        assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == saved_key
    fake_client.disconnect.assert_awaited_once()


async def test_setup_allows_keyless_gateway_at_the_known_number_with_a_saved_key(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_setup_allows_keyless_gateway_with_no_saved_identity(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # first setup: no saved key and no known number to compare against
    hass.config_entries.async_update_entry(entry, unique_id="192.0.2.10:4403")
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    # the accepted first gateway becomes the entry's persisted identity, so a
    # later keyless replacement is judged against its number
    assert entry.unique_id == str(GATEWAY_NUM)


@pytest.mark.parametrize("unique_id", ["192.0.2.10:4403", None])
@pytest.mark.parametrize("evidence", ["entity", "device"])
async def test_setup_refuses_keyless_replacement_for_a_legacy_entry_without_a_numeric_unique_id(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    fake_client: FakeClient,
    unique_id: str | None,
    evidence: str,
) -> None:
    # a legacy entry's unique id knows no number, but its gateway entity or
    # device does: a keyless replacement at a different number is refused
    hass.config_entries.async_update_entry(entry, unique_id=unique_id)
    if evidence == "entity":
        er.async_get(hass).async_get_or_create(
            DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}", config_entry=entry
        )
    else:
        dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(GATEWAY_NUM))}, name="Gateway"
        )
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Replacement")
    fake_client.gateway_num = OTHER_NUM

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id == unique_id
    fake_client.disconnect.assert_awaited_once()


async def test_setup_repairs_a_legacy_unique_id_from_the_gateway_entity_evidence(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # the keyless gateway at the number its entities carry loads, and the
    # entry's unique id is backfilled so the number is known from then on
    hass.config_entries.async_update_entry(entry, unique_id=None)
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}", config_entry=entry
    )
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)


@pytest.mark.usefixtures("fake_client")
async def test_setup_backfills_unique_id_and_key_for_a_legacy_bluetooth_entry(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    # key saving is not TCP-only once the gateway is accepted: a legacy
    # Bluetooth entry gains both halves of the persisted identity
    hass.config_entries.async_update_entry(
        entry,
        unique_id="AA:BB:CC:DD:EE:FF",
        data={"connection_type": "bluetooth", "bluetooth_address": "AA:BB:CC:DD:EE:FF"},
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_setup_repairs_a_unique_id_stale_since_a_renumber_before_first_setup(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # validation confirmed the gateway at the old number and saved its key;
    # it renumbered (same key) before the first setup, with no gateway
    # entities yet to follow. The saved key proves the renumber, so the
    # unique id follows instead of staying stale forever
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    fake_client.nodes = {OTHER_NUM: make_node(OTHER_NUM, "Gateway", GATEWAY_KEY), PEER_NUM: fake_client.nodes[PEER_NUM]}
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY

    # from then on the keyless gateway is judged against its actual number:
    # keyless at the new number loads, keyless at the stale old one refuses
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Replacement")
    fake_client.gateway_num = GATEWAY_NUM
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id == str(OTHER_NUM)


async def test_setup_judges_a_keyless_gateway_against_its_entities_when_the_unique_id_is_stale(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # an entry left stale by an earlier setup already has gateway entities
    # at the gateway's actual number: the keyless gateway there loads (the
    # stale unique id does not refuse it) and the unique id is repaired
    er.async_get(hass).async_get_or_create(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{OTHER_NUM}", config_entry=entry)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)


def _conflicted_gateway_entities(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    # a refused renumber can leave gateway entities at both numbers; with a
    # legacy unique id neither number is proven to be this entry's gateway
    for num in (GATEWAY_NUM, OTHER_NUM):
        er.async_get(hass).async_get_or_create(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{num}", config_entry=entry)


@pytest.mark.parametrize("saved_key", [None, GATEWAY_KEY])
@pytest.mark.parametrize("gateway_num", [GATEWAY_NUM, OTHER_NUM])
async def test_setup_refuses_keyless_gateway_when_gateway_entities_conflict(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    fake_client: FakeClient,
    saved_key: str | None,
    gateway_num: int,
) -> None:
    # gateway entities at two numbers prove neither: a keyless gateway at
    # either number is refused instead of loading and backfilling the first
    # arrival as the entry's unique id, locking the other number out
    hass.config_entries.async_update_entry(
        entry,
        unique_id=None,
        data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: saved_key} if saved_key else entry.data,
    )
    _conflicted_gateway_entities(hass, entry)
    fake_client.nodes[gateway_num] = make_node(gateway_num, "Gateway")
    fake_client.gateway_num = gateway_num

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id is None
    if saved_key:
        assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == saved_key
    fake_client.disconnect.assert_awaited_once()


async def test_setup_refuses_keyless_gateway_when_a_lone_device_sits_at_a_conflicted_number(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a lone gateway device does not break the tie between gateway entities
    # at two numbers: it may have been created by an earlier unproven load
    hass.config_entries.async_update_entry(entry, unique_id=None)
    _conflicted_gateway_entities(hass, entry)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(OTHER_NUM))}, name="Gateway"
    )
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    fake_client.gateway_num = OTHER_NUM

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id is None


async def test_setup_saved_key_match_self_heals_conflicted_gateway_entities(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # the saved key is the recovery from conflicted entity evidence: a keyed
    # gateway matching it loads at either number and repairs the unique id
    hass.config_entries.async_update_entry(
        entry, unique_id=None, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY}
    )
    _conflicted_gateway_entities(hass, entry)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway", GATEWAY_KEY)
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_setup_keyed_gateway_persists_nothing_while_gateway_entities_conflict(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # with no saved key, a keyed gateway at a conflicted number loads but
    # proves nothing: no unique id is backfilled and its key is not saved,
    # so the gateway at the other number is not locked out afterwards
    hass.config_entries.async_update_entry(entry, unique_id=None)
    _conflicted_gateway_entities(hass, entry)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway", PEER_KEY)
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data

    # the device that load created does not resolve the conflict either: the
    # same gateway reporting keyless is refused, and nothing is persisted
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data

    # and the keyed gateway at the other conflicted number still loads,
    # still persisting nothing
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY)
    fake_client.gateway_num = GATEWAY_NUM
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data


async def test_setup_ambiguous_entity_membership_does_not_repair_the_unique_id(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # the numeric unique id resolves which conflicted number is this entry's,
    # so a keyed gateway at the other entity number loads (no key is saved to
    # refuse it on) but its membership among two entity numbers proves
    # nothing: the unique id is not moved to it and its key is not saved
    _conflicted_gateway_entities(hass, entry)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway", PEER_KEY)
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data


async def test_setup_unproven_keyed_gateway_at_a_different_number_creates_no_gateway_entities(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a numeric unique id, no saved key and no gateway entities yet: a keyed
    # gateway at a different number loads unproven and persists nothing, and
    # platform setup must not create gateway/channel/messages entities at
    # its number either, or those sole entities would override the unique
    # id, the arrival would become the known number, and the keyless
    # gateway at the known number would be the one refused afterwards
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway", PEER_KEY)
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    entity_nums = gateway_entity_nums(
        entry.entry_id,
        (e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)),
    )
    assert entity_nums == set()
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM

    # the same gateway reporting keyless is refused, still persisting nothing
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id == str(GATEWAY_NUM)
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM

    # and the keyless gateway at the known number still loads, creating its
    # gateway entities only now that the identity is proven
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway")
    fake_client.gateway_num = GATEWAY_NUM
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert er.async_get(hass).async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}") is not None


@pytest.mark.parametrize("shape", ["known_selected_and_heard", "known_absent", "arrival_selected", "devices_standing"])
async def test_setup_unproven_keyed_gateway_does_not_collapse_lone_device_evidence(  # noqa: PLR0915
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient, shape: str
) -> None:
    # a legacy entry whose known number rests only on the lone via-device-less
    # gateway device: a keyed gateway at a different number loads unproven,
    # and device setup must not create a gateway device for it or rewire the
    # known device (or a selected node's new device) around it, or the lone
    # evidence collapses, the arrival loads keyless next time as the entry's
    # identity, and the known gateway is the one refused afterwards
    filter_nums = [PEER_NUM] if shape == "known_absent" else [GATEWAY_NUM, PEER_NUM]
    if shape == "arrival_selected":
        filter_nums.append(OTHER_NUM)
    hass.config_entries.async_update_entry(
        entry,
        unique_id=None,
        options={CONF_OPTION_FILTER_NODES: [{"id": num, "name": str(num)} for num in filter_nums]},
    )
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    known_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(GATEWAY_NUM))}, name="Gateway"
    )
    if shape == "devices_standing":
        # the arrival and the peer already stand as devices via the known
        # gateway: neither may be rewired around the unproven arrival
        for num in (OTHER_NUM, PEER_NUM):
            device_registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, str(num))},
                name=str(num),
                via_device_id=known_device.id,
            )
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM
    if shape == "known_absent":
        del fake_client.nodes[GATEWAY_NUM]
    else:
        fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway")
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway", PEER_KEY)
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert (
        gateway_entity_nums(
            entry.entry_id,
            (e.unique_id for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)),
        )
        == set()
    )
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM
    assert known_device.via_device_id is None
    # no new device is created for the arrival or for a selected node whose
    # device does not exist yet; their entities load without one instead of
    # leaving a second via-device-less device behind, and devices already
    # standing keep pointing via the known gateway
    for num in (OTHER_NUM, PEER_NUM):
        device = device_registry.async_get_device_by_identifier((DOMAIN, str(num)), entry.entry_id)
        if shape == "devices_standing":
            assert device is not None
            assert device.via_device_id == known_device.id
        else:
            assert device is None
        sensor_entity_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_sensor_{num}_node_long_name"
        )
        if num == PEER_NUM or shape == "arrival_selected":
            assert sensor_entity_id is not None
            sensor_entry = entity_registry.async_get(sensor_entity_id)
            assert sensor_entry is not None
            assert sensor_entry.device_id == (device.id if shape == "devices_standing" else None)
            assert hass.states.get(sensor_entity_id) is not None

    # the same gateway reporting keyless is refused, still persisting nothing
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM
    assert known_device.via_device_id is None
    arrival_device = device_registry.async_get_device_by_identifier((DOMAIN, str(OTHER_NUM)), entry.entry_id)
    if shape == "devices_standing":
        assert arrival_device is not None
        assert arrival_device.via_device_id == known_device.id
    else:
        assert arrival_device is None

    # and the keyless gateway at the known number still loads, backfilling
    # the unique id and creating the selected peer's device only now
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway")
    fake_client.gateway_num = GATEWAY_NUM
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    peer_device = device_registry.async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    assert peer_device is not None
    assert peer_device.via_device_id == known_device.id
    peer_sensor_id = entity_registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_node_long_name"
    )
    assert peer_sensor_id is not None
    peer_sensor_entry = entity_registry.async_get(peer_sensor_id)
    assert peer_sensor_entry is not None
    assert peer_sensor_entry.device_id == peer_device.id


async def test_setup_saved_key_keyless_gateway_without_known_number_pins_its_number(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a saved key with no known number: the keyless gateway loads, and its
    # number must be pinned by the gateway entities and the backfilled
    # unique id, because the device fallback cannot resolve it while an
    # orphan via-device-less peer device also stands. Without the pin a
    # keyless gateway at a different number would load next time
    hass.config_entries.async_update_entry(
        entry,
        unique_id=None,
        data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY},
        options={CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]},
    )
    device_registry = dr.async_get(hass)
    for num in (GATEWAY_NUM, PEER_NUM):
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(num))}, name=str(num)
        )
    assert known_gateway_node_num(hass, entry) is None
    fake_client.nodes = {GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway")}

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert gateway_entity_nums(
        entry.entry_id,
        (e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)),
    ) == {GATEWAY_NUM}
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM

    # a keyless gateway at a different number is refused, persisting nothing
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    fake_client.gateway_num = OTHER_NUM
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM

    # and the keyless gateway at the pinned number still loads
    fake_client.gateway_num = GATEWAY_NUM
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)


async def test_setup_unproven_conflicted_gateway_entities_do_not_recreate_their_device(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # gateway entities already standing at the arrival's number are re-added
    # live on an unproven load, but when their device is gone, re-adding
    # them must not recreate it: a new via-device-less device is identity
    # evidence an unproven load may not leave behind
    hass.config_entries.async_update_entry(
        entry,
        unique_id=None,
        options={CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]},
    )
    _conflicted_gateway_entities(hass, entry)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway", PEER_KEY)
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert known_gateway_node_num(hass, entry) is None
    device_registry = dr.async_get(hass)
    for num in (GATEWAY_NUM, OTHER_NUM, PEER_NUM):
        assert device_registry.async_get_device_by_identifier((DOMAIN, str(num)), entry.entry_id) is None
    arrival_entity_id = er.async_get(hass).async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{OTHER_NUM}")
    assert arrival_entity_id is not None
    arrival_entry = er.async_get(hass).async_get(arrival_entity_id)
    assert arrival_entry is not None
    assert arrival_entry.device_id is None
    assert hass.states.get(arrival_entity_id) is not None

    # the conflict still stands: the same gateway reporting keyless is refused
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data


async def test_setup_unproven_keyed_load_while_conflicted_keeps_the_other_conflicted_device(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # the other conflicted number's record is in the loaded gateway's node DB
    # and is not selected: device cleanup must not remove its device, or the
    # gateway entity attached to it leaves the registry, the conflict
    # collapses to the arrival's number, and the next keyless load backfills
    # the arrival as the entry's identity, locking the other number out
    hass.config_entries.async_update_entry(
        entry,
        unique_id=None,
        options={CONF_OPTION_FILTER_NODES: [{"id": PEER_NUM, "name": "Peer"}]},
    )
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    for num in (GATEWAY_NUM, OTHER_NUM):
        device = device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, str(num))}, name="Gateway"
        )
        entity_registry.async_get_or_create(
            DOMAIN,
            DOMAIN,
            f"{entry.entry_id}_gateway_{num}",
            suggested_object_id=f"gateway_{num}",
            config_entry=entry,
            device_id=device.id,
        )
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway", PEER_KEY)
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    for num in (GATEWAY_NUM, OTHER_NUM):
        assert device_registry.async_get_device_by_identifier((DOMAIN, str(num)), entry.entry_id) is not None
        assert entity_registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{num}") is not None
    # gateway entities already standing at the arrival's number are still
    # added live: re-adding them leaves no new identity evidence behind
    arrival_entity_id = entity_registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{OTHER_NUM}")
    assert arrival_entity_id is not None
    assert hass.states.get(arrival_entity_id) is not None

    # the conflict still stands: the same gateway reporting keyless is
    # refused, and nothing is backfilled from the unproven load
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data

    # and the keyed gateway at the other conflicted number still loads,
    # still persisting nothing
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY)
    fake_client.gateway_num = GATEWAY_NUM
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data


async def test_setup_failure_after_platforms_forwarded_unloads_them(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # the forwarded platforms' entities must not stay live for an entry whose
    # setup then fails: unload never runs for a failed setup
    with patch("custom_components.meshtastic.services.async_register_gateway", side_effect=RuntimeError("boom")):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_sensor_{PEER_NUM}_node_long_name"
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is None or state.state == "unavailable"
    fake_client.disconnect.assert_awaited_once()


async def test_learned_gateway_key_is_persisted_without_reloading_and_judges_the_reload(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a serial entry with a known number but no saved key, whose gateway
    # first reports no key: when a later reconnect learns the key at the
    # known number, it is persisted with the entry (without reloading the
    # entry it was learned under), so a reload refuses a replacement instead
    # of attaching it under the identity the live client had enforced
    hass.config_entries.async_update_entry(
        entry,
        data={"connection_type": "serial", "serial_port": "/dev/ttyACM0"},
    )
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Gateway")

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data

    pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
    pinned(GATEWAY_NUM, GATEWAY_KEY)
    await hass.async_block_till_done()

    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    # persisting the learned key is not a reason to reload the entry
    assert entry.state is ConfigEntryState.LOADED
    fake_client.connect.assert_awaited_once()
    fake_client.disconnect.assert_not_awaited()

    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Replacement", PEER_KEY)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY


async def test_setup_canonical_renumber_without_an_old_key_does_not_persist_the_arrival(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a legacy entry knows its gateway's number but no key for it anywhere:
    # a different keyed radio at the number its own key derives is followed
    # by the registry heuristic, but that is not proof, so its key and
    # number must not become the entry's persisted identity -- otherwise
    # the original gateway is refused when it returns
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}", config_entry=entry
    )
    replacement_num = canonical(PEER_KEY)
    fake_client.nodes = {
        replacement_num: make_node(replacement_num, "Replacement", PEER_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer"),
    }
    fake_client.gateway_num = replacement_num

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    # the number known before the heuristic move is preserved in storage,
    # so the moved entities cannot prove the arrival on a later load
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM
    assert fake_client.confirmed_identity is None

    # a second load of the replacement does not persist it either, even
    # though the followed entities now sit at its number
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM

    # the original gateway returning is not refused by a saved
    # replacement key; at the preserved known number it is proven by
    # that number, so its own key is saved
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer"),
    }
    fake_client.gateway_num = GATEWAY_NUM
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM


async def test_setup_does_not_persist_a_stale_snapshot_over_a_newer_reconnect_pin(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # setup reads gateway A, then awaits the notify-key store; a same-key
    # reconnect renumbers to B and pins it meanwhile. Persisting or
    # confirming the stale A snapshot would overwrite that pin and refuse
    # a later keyless reconnect at B, so setup adopts the newer pin
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})

    async def pin_renumber_during_load(*_args: object) -> dict:
        fake_client.expected_gateway_identity = (OTHER_NUM, GATEWAY_KEY)
        fake_client.gateway_identity_version += 1
        return {}

    with patch.object(meshtastic_module, "async_load_notify_node_keys", new=pin_renumber_during_load):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert fake_client.confirmed_identity == (OTHER_NUM, GATEWAY_KEY)
    assert fake_client.expected_gateway_identity == (OTHER_NUM, GATEWAY_KEY)


async def test_setup_preserves_the_number_reconfigure_confirmed_for_the_saved_key(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # gateway entities still sit at the number the saved key derives, but
    # reconfigure confirmed the same key at another number and saved that
    # as the unique id: the explicit confirmation wins over the historical
    # entities, so the gateway reporting no key at the confirmed number
    # loads instead of being refused against the entities' number
    hass.config_entries.async_update_entry(
        entry, unique_id=str(OTHER_NUM), data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY}
    )
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{canonical(GATEWAY_KEY)}", config_entry=entry
    )
    assert known_gateway_node_num(hass, entry) == OTHER_NUM
    fake_client.nodes = {OTHER_NUM: make_node(OTHER_NUM, "Gateway"), PEER_NUM: make_node(PEER_NUM, "Peer")}
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)


async def test_pinned_renumber_is_persisted_without_reloading_and_judges_the_reload(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a same-key renumber proved on a reconnect is persisted with the
    # entry (without reloading it), so a reload judges the gateway
    # keyless at its new number instead of refusing it against the old
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
    pinned(OTHER_NUM, GATEWAY_KEY)
    await hass.async_block_till_done()

    assert entry.unique_id == str(OTHER_NUM)
    assert entry.state is ConfigEntryState.LOADED
    fake_client.connect.assert_awaited_once()
    fake_client.disconnect.assert_not_awaited()

    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes = {OTHER_NUM: make_node(OTHER_NUM, "Gateway"), PEER_NUM: make_node(PEER_NUM, "Peer")}
    fake_client.gateway_num = OTHER_NUM
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)


async def test_setup_legacy_unproven_canonical_renumber_does_not_become_identity_on_the_next_load(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a legacy entry with no saved key and no numeric unique id: a keyed
    # radio at the number its own key derives is followed by the registry
    # heuristic and the gateway entities move to it, but that is not
    # proof. The number known before the move is preserved in storage,
    # or the moved entities are the only evidence left and the next load
    # reads them as proof of the arrival, saves its key, and refuses the
    # original gateway when it returns
    hass.config_entries.async_update_entry(entry, unique_id=None)
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}", config_entry=entry
    )
    replacement_num = canonical(PEER_KEY)
    fake_client.nodes = {
        replacement_num: make_node(replacement_num, "Replacement", PEER_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer"),
    }
    fake_client.gateway_num = replacement_num

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM

    # a second load of the replacement still proves nothing, even though
    # the followed gateway entities now sit at its number
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None
    assert CONF_GATEWAY_PUBLIC_KEY not in entry.data
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM
    assert known_gateway_node_num(hass, entry) == GATEWAY_NUM

    # the original gateway returning at the preserved number is proven
    # by that number and its key is saved, instead of being refused by a
    # saved replacement key
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes = {
        GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer"),
    }
    fake_client.gateway_num = GATEWAY_NUM
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM


async def test_setup_proven_renumber_is_preserved_when_another_entry_owns_the_new_number(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a proven same-key renumber onto a number another entry owns as its
    # unique id: this entry's unique id deliberately stays at the old
    # number while the gateway entities move, so the confirmed number is
    # stored independently -- without it the next load selects the stale
    # unique id and a keyless reload refuses the confirmed gateway
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}", config_entry=entry
    )
    make_entry(unique_id=str(OTHER_NUM)).add_to_hass(hass)
    fake_client.nodes = {
        OTHER_NUM: make_node(OTHER_NUM, "Gateway", GATEWAY_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer"),
    }
    fake_client.gateway_num = OTHER_NUM

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_NODE_NUM] == OTHER_NUM
    assert known_gateway_node_num(hass, entry) == OTHER_NUM

    # the confirmed gateway reporting no key at its new number loads
    # instead of being refused against the stale unique id
    assert await hass.config_entries.async_unload(entry.entry_id)
    fake_client.nodes[OTHER_NUM] = make_node(OTHER_NUM, "Gateway")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(GATEWAY_NUM)
    assert entry.data[CONF_GATEWAY_NODE_NUM] == OTHER_NUM


@pytest.mark.parametrize("patch_target", ["_setup_meshtastic_devices", "_async_keep_notify_node_keys"])
async def test_setup_same_key_renumber_pinned_before_the_entity_platform_creates_gateway_entities(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient, patch_target: str
) -> None:
    # setup proves the gateway at its old number, then a same-key
    # reconnect renumbers it before the gateway entity platform reads
    # the current radio: the proven pin moves the runtime proven number
    # with it, or the platform compares the radio at its new number
    # against setup's stale proof, finds no gateway entity standing
    # there, and the verified gateway finishes setup with no gateway,
    # channel or direct-message entities at all. The pin lands either
    # after the renumber follow's verdict, before the runtime data
    # exists, or during device setup, before the platform runs
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})

    async def pin_renumber_before_platform(*_args: object, **_kwargs: object) -> dict:
        fake_client.nodes = {
            OTHER_NUM: make_node(OTHER_NUM, "Gateway", GATEWAY_KEY),
            PEER_NUM: make_node(PEER_NUM, "Peer"),
        }
        fake_client.gateway_num = OTHER_NUM
        fake_client.expected_gateway_identity = (OTHER_NUM, GATEWAY_KEY)
        fake_client.gateway_identity_version += 1
        pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
        pinned(OTHER_NUM, GATEWAY_KEY)
        return {}

    with patch.object(meshtastic_module, patch_target, new=pin_renumber_before_platform):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_NODE_NUM] == OTHER_NUM
    entity_registry = er.async_get(hass)
    for unique_id in (
        f"{entry.entry_id}_gateway_{OTHER_NUM}",
        f"{entry.entry_id}_channel_{OTHER_NUM}_0",
        f"{entry.entry_id}_messages_{OTHER_NUM}_dm",
    ):
        entity_id = entity_registry.async_get_entity_id(DOMAIN, DOMAIN, unique_id)
        assert entity_id is not None, unique_id
        assert hass.states.get(entity_id) is not None, unique_id


async def test_setup_pin_during_the_renumber_follow_rewrites_the_registry_for_the_pinned_gateway(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # a same-key renumber is proved on a reconnect while the renumber
    # follow awaits the notify-key store: the follow retries from the
    # pinned gateway, so the registry rewrite, the selected-node filter
    # and the device links describe the pinned number instead of the
    # stale snapshot, with the pin adopted for entry data alone
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    er.async_get(hass).async_get_or_create(
        DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}", config_entry=entry
    )
    pinned_once = False

    async def pin_renumber_during_load(*_args: object) -> dict:
        nonlocal pinned_once
        if not pinned_once:
            pinned_once = True
            fake_client.nodes = {
                OTHER_NUM: make_node(OTHER_NUM, "Gateway", GATEWAY_KEY),
                PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
            }
            fake_client.gateway_num = OTHER_NUM
            fake_client.expected_gateway_identity = (OTHER_NUM, GATEWAY_KEY)
            fake_client.gateway_identity_version += 1
            pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
            pinned(OTHER_NUM, GATEWAY_KEY)
        return {}

    with patch.object(meshtastic_module, "async_load_notify_node_keys", new=pin_renumber_during_load):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == str(OTHER_NUM)
    assert entry.data[CONF_GATEWAY_NODE_NUM] == OTHER_NUM
    assert entry.runtime_data.gateway_node["num"] == OTHER_NUM
    assert entry.runtime_data.proven_gateway_num == OTHER_NUM
    entity_registry = er.async_get(hass)
    assert entity_registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{OTHER_NUM}") is not None
    assert entity_registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}") is None
    assert {el["id"] for el in entry.options[CONF_OPTION_FILTER_NODES]} == {OTHER_NUM, PEER_NUM}
    device_registry = dr.async_get(hass)
    gateway = device_registry.async_get_device_by_identifier((DOMAIN, str(OTHER_NUM)), entry.entry_id)
    peer = device_registry.async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    assert gateway is not None
    assert peer is not None
    assert peer.via_device_id == gateway.id


async def test_setup_pin_proving_the_original_during_the_notify_save_creates_gateway_entities(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # an unproven keyed arrival loads with no proof, then a reconnect
    # proves the original gateway at the known number while the follow
    # saves the notify keys, after its verdict captured no proof: the
    # follow retries on the newer pin, so the gateway platform creates
    # the gateway, channel and direct-message entities instead of
    # omitting them until another setup
    fake_client.nodes = {
        OTHER_NUM: make_node(OTHER_NUM, "Arrival", PEER_KEY),
        PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
    }
    fake_client.gateway_num = OTHER_NUM
    pinned_once = False

    async def pin_original_during_save(*_args: object, **_kwargs: object) -> None:
        nonlocal pinned_once
        if not pinned_once:
            pinned_once = True
            fake_client.nodes = {
                GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway", GATEWAY_KEY),
                PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
            }
            fake_client.gateway_num = GATEWAY_NUM
            fake_client.expected_gateway_identity = (GATEWAY_NUM, GATEWAY_KEY)
            fake_client.gateway_identity_version += 1
            pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
            pinned(GATEWAY_NUM, GATEWAY_KEY)

    with patch.object(meshtastic_module, "_async_keep_notify_node_keys", new=pin_original_during_save):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_GATEWAY_PUBLIC_KEY] == GATEWAY_KEY
    assert entry.data[CONF_GATEWAY_NODE_NUM] == GATEWAY_NUM
    assert entry.runtime_data.proven_gateway_num == GATEWAY_NUM
    entity_registry = er.async_get(hass)
    for unique_id in (
        f"{entry.entry_id}_gateway_{GATEWAY_NUM}",
        f"{entry.entry_id}_channel_{GATEWAY_NUM}_0",
        f"{entry.entry_id}_messages_{GATEWAY_NUM}_dm",
    ):
        entity_id = entity_registry.async_get_entity_id(DOMAIN, DOMAIN, unique_id)
        assert entity_id is not None, unique_id
        assert hass.states.get(entity_id) is not None, unique_id


async def test_setup_pin_during_device_setup_creates_selected_peer_devices_via_the_pinned_gateway(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # device setup reads the gateway at its old number, then a same-key
    # reconnect renumbers it before the device decisions are made:
    # judging the renumbered radio against the proof captured before
    # the read would take the unproven path and skip the missing
    # selected-peer device, or leave its via link on the old gateway,
    # even though setup succeeds and the gateway entities load
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    pinned_once = False

    async def pin_renumber_during_hardware_fetch(*_args: object) -> dict:
        nonlocal pinned_once
        if not pinned_once:
            pinned_once = True
            fake_client.nodes = {
                OTHER_NUM: make_node(OTHER_NUM, "Gateway", GATEWAY_KEY),
                PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
            }
            fake_client.gateway_num = OTHER_NUM
            fake_client.expected_gateway_identity = (OTHER_NUM, GATEWAY_KEY)
            fake_client.gateway_identity_version += 1
            pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
            pinned(OTHER_NUM, GATEWAY_KEY)
        return {}

    with patch.object(meshtastic_module, "fetch_meshtastic_hardware_names", new=pin_renumber_during_hardware_fetch):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.proven_gateway_num == OTHER_NUM
    assert entry.runtime_data.gateway_node["num"] == OTHER_NUM
    device_registry = dr.async_get(hass)
    gateway = device_registry.async_get_device_by_identifier((DOMAIN, str(OTHER_NUM)), entry.entry_id)
    peer = device_registry.async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    assert gateway is not None
    assert peer is not None
    assert peer.via_device_id == gateway.id


async def test_setup_pin_during_gateway_platform_reads_creates_entities_at_the_pinned_number(
    hass: HomeAssistant, entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # the gateway platform reads the gateway at its old number, then a
    # same-key reconnect renumbers it while the platform reads its
    # config: committing the entities in hand would register them at
    # the retired number, so the platform retries from the pinned
    # gateway and creates them at the number it actually renumbered to
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_GATEWAY_PUBLIC_KEY: GATEWAY_KEY})
    pinned_once = False
    read_local_config = fake_client.async_get_node_local_config

    async def pin_renumber_during_config_read() -> dict:
        nonlocal pinned_once
        if not pinned_once:
            pinned_once = True
            fake_client.nodes = {
                OTHER_NUM: make_node(OTHER_NUM, "Gateway", GATEWAY_KEY),
                PEER_NUM: make_node(PEER_NUM, "Peer", PEER_KEY),
            }
            fake_client.gateway_num = OTHER_NUM
            fake_client.expected_gateway_identity = (OTHER_NUM, GATEWAY_KEY)
            fake_client.gateway_identity_version += 1
            pinned = meshtastic_module.MeshtasticApiClient.call_args.kwargs["on_gateway_identity_pinned"]
            pinned(OTHER_NUM, GATEWAY_KEY)
        return await read_local_config()

    fake_client.async_get_node_local_config = pin_renumber_during_config_read  # type: ignore[method-assign]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    entity_registry = er.async_get(hass)
    for unique_id in (
        f"{entry.entry_id}_gateway_{OTHER_NUM}",
        f"{entry.entry_id}_channel_{OTHER_NUM}_0",
        f"{entry.entry_id}_messages_{OTHER_NUM}_dm",
    ):
        entity_id = entity_registry.async_get_entity_id(DOMAIN, DOMAIN, unique_id)
        assert entity_id is not None, unique_id
        assert hass.states.get(entity_id) is not None, unique_id
    assert entity_registry.async_get_entity_id(DOMAIN, DOMAIN, f"{entry.entry_id}_gateway_{GATEWAY_NUM}") is None
