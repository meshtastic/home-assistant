# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""Which of two gateways handles an action."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import AsyncMock, patch

import attr
import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.const import (
    CONF_GATEWAY_PUBLIC_KEY,
    CONF_OPTION_FILTER_NODES,
    DOMAIN,
    SERVICE_REQUEST_POSITION,
    SERVICE_REQUEST_TELEMETRY,
    SERVICE_REQUEST_TRACEROUTE,
    SERVICE_SEND_TEXT,
)
from custom_components.meshtastic.entity import GatewayChannelEntity

from .conftest import GATEWAY_NUM, PEER_NUM, FakeClient, make_entry, make_node

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from homeassistant.core import HomeAssistant

GATEWAY_B_NUM = 0x33333333
PEER_A_NUM = 0x44444444
PEER_B_NUM = 0x55555555
PRIVATE_CHANNEL_INDEX = 1


class Gateway(NamedTuple):
    client: FakeClient
    entry: MockConfigEntry
    num: int
    peer_num: int

    def device_id(self, hass: HomeAssistant, num: int) -> str:
        device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(num)), self.entry.entry_id)
        assert device is not None
        return device.id

    def channel_entity_id(self, hass: HomeAssistant) -> str:
        unique_id = GatewayChannelEntity.build_unique_id(self.entry.entry_id, self.num, PRIVATE_CHANNEL_INDEX)
        entity_id = er.async_get(hass).async_get_entity_id(DOMAIN, DOMAIN, unique_id)
        assert entity_id is not None
        return entity_id

    def gateway_entity_id(self, hass: HomeAssistant) -> str:
        unique_id = f"{self.entry.entry_id}_gateway_{self.num}"
        entity_id = er.async_get(hass).async_get_entity_id(DOMAIN, DOMAIN, unique_id)
        assert entity_id is not None
        return entity_id


def make_gateway(num: int, peer_num: int, name: str) -> Gateway:
    client = FakeClient({num: make_node(num, name), peer_num: make_node(peer_num, f"Peer of {name}")}, num)
    settings = {"psk": "c2VjcmV0", "uplinkEnabled": False, "downlinkEnabled": False}
    client.async_get_channels = AsyncMock(
        return_value=[
            {"index": 0, "role": "PRIMARY", "settings": {"name": "LongFast", **settings}},
            {
                "index": PRIVATE_CHANNEL_INDEX,
                "role": "SECONDARY",
                "settings": {"name": f"Private {name}", **settings},
            },
        ]
    )
    client.send_text = AsyncMock(return_value=True)
    client.request_telemetry = AsyncMock(return_value={})
    client.request_position = AsyncMock(return_value={})
    client.request_traceroute = AsyncMock(return_value={})
    entry = make_entry(
        {CONF_OPTION_FILTER_NODES: [{"id": num, "name": name}, {"id": peer_num, "name": f"Peer of {name}"}]},
        unique_id=str(num),
    )
    return Gateway(client, entry, num, peer_num)


@pytest.fixture
async def gateways(hass: HomeAssistant) -> AsyncGenerator[tuple[Gateway, Gateway]]:
    """Set up gateway A, then gateway B, so A is asked first."""
    gateway_a = make_gateway(GATEWAY_NUM, PEER_A_NUM, "Alpha")
    gateway_b = make_gateway(GATEWAY_B_NUM, PEER_B_NUM, "Bravo")
    with (
        patch(
            "custom_components.meshtastic.MeshtasticApiClient",
            side_effect=[gateway_a.client, gateway_b.client],
        ),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        for gateway in (gateway_a, gateway_b):
            gateway.entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(gateway.entry.entry_id)
            await hass.async_block_till_done()
        yield gateway_a, gateway_b


async def send_text(hass: HomeAssistant, **data: Any) -> None:
    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, {"text": "hello", **data}, blocking=True)


async def test_a_channel_entity_selects_its_own_gateway(hass: HomeAssistant, gateways: tuple[Gateway, Gateway]) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, channel=gateway_b.channel_entity_id(hass))

    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_awaited_once()
    assert gateway_b.client.send_text.await_args.kwargs["channel_index"] == PRIVATE_CHANNEL_INDEX


async def test_a_device_selects_its_own_gateway(hass: HomeAssistant, gateways: tuple[Gateway, Gateway]) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, to=gateway_b.device_id(hass, PEER_B_NUM))

    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_awaited_once()
    assert gateway_b.client.send_text.await_args.kwargs["destination_id"] == PEER_B_NUM


async def test_a_device_does_not_select_an_unconfirmed_gateway(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    gateway_b.entry.runtime_data.proven_gateway_num = None

    await send_text(hass, to=gateway_b.device_id(hass, PEER_B_NUM))

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_device_of_an_unloaded_gateway_is_refused(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    peer_id = gateway_b.device_id(hass, PEER_B_NUM)
    assert await hass.config_entries.async_unload(gateway_b.entry.entry_id)

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, to=peer_id)

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()


@pytest.mark.parametrize(
    ("action", "method", "data"),
    [
        (SERVICE_REQUEST_TELEMETRY, "request_telemetry", {"type": "device_metrics"}),
        (SERVICE_REQUEST_POSITION, "request_position", {}),
        (SERVICE_REQUEST_TRACEROUTE, "request_traceroute", {}),
    ],
)
async def test_a_request_goes_through_the_gateway_of_the_device(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway], action: str, method: str, data: dict[str, str]
) -> None:
    gateway_a, gateway_b = gateways

    await hass.services.async_call(DOMAIN, action, {"to": gateway_b.device_id(hass, PEER_B_NUM), **data}, blocking=True)

    getattr(gateway_a.client, method).assert_not_awaited()
    getattr(gateway_b.client, method).assert_awaited_once()


def merge_as_before_the_split(hass: HomeAssistant, *device_ids: str, other_has_parent: bool) -> str:
    """Give the devices and one of another integration, the former primary, a common id from before the split."""
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    registry = dr.async_get(hass)
    router = registry.async_get_or_create(config_entry_id=other.entry_id, identifiers={("other", "router")})
    node = registry.async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={("other", "node")},
        **({"via_device_id": router.id} if other_has_parent else {}),
    )
    for device_id in (node.id, *device_ids):
        registry._devices[device_id] = attr.evolve(
            registry._devices[device_id],
            composite_device_id="0ldc0mp0s1te",
            composite_primary_config_entry=other.entry_id,
        )
    return "0ldc0mp0s1te"


@pytest.mark.parametrize("other_has_parent", [True, False])
async def test_a_device_id_from_before_the_split_finds_the_gateway_of_the_node(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway], *, other_has_parent: bool
) -> None:
    gateway_a, gateway_b = gateways
    peer_id = gateway_b.device_id(hass, PEER_B_NUM)

    await send_text(hass, to=merge_as_before_the_split(hass, peer_id, other_has_parent=other_has_parent))

    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_awaited_once()


@pytest.mark.parametrize("other_has_parent", [True, False])
async def test_a_gateway_id_from_before_the_split_does_not_select_that_gateway(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway], *, other_has_parent: bool
) -> None:
    gateway_a, gateway_b = gateways
    gateway_id = gateway_b.device_id(hass, GATEWAY_B_NUM)

    await send_text(hass, to=merge_as_before_the_split(hass, gateway_id, other_has_parent=other_has_parent))

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_from_wins_over_the_gateway_of_the_channel_entity(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    gateway_a.client.async_get_channels = gateway_b.client.async_get_channels

    await send_text(hass, channel=gateway_b.channel_entity_id(hass), **{"from": str(GATEWAY_NUM)})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


@pytest.mark.parametrize("from_id", ["", " "])
async def test_a_blank_from_leaves_the_channel_entity_to_its_gateway(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway], from_id: str
) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, channel=gateway_b.channel_entity_id(hass), **{"from": from_id})

    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_awaited_once()


@pytest.mark.parametrize("from_id", ["sensor.gateway_b", "Gateway B", "Bravo"])
async def test_an_unknown_from_is_refused(hass: HomeAssistant, gateways: tuple[Gateway, Gateway], from_id: str) -> None:
    gateway_a, gateway_b = gateways

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": from_id})

    assert error.value.translation_key == "device_not_found"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


@pytest.mark.parametrize("from_id", [None, "Gateway B", "Bravo"])
async def test_an_unknown_from_is_ignored_with_a_single_gateway(
    hass: HomeAssistant,
    fake_client: FakeClient,
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    from_id: str | None,
) -> None:
    fake_client.send_text = AsyncMock(return_value=True)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    peer = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(PEER_NUM)), entry.entry_id)
    from_id = from_id or er.async_entries_for_device(er.async_get(hass), peer.id)[0].entity_id

    await send_text(hass, **{"from": from_id})

    fake_client.send_text.assert_awaited_once()
    assert f"Ignoring '{from_id}' as the sender" in caplog.text


async def test_the_device_id_of_a_removed_gateway_is_refused_with_a_single_gateway(
    hass: HomeAssistant, fake_client: FakeClient, entry: MockConfigEntry
) -> None:
    fake_client.send_text = AsyncMock(return_value=True)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": "0a1b2c3d4e5f60718293a4b5c6d7e8f9"})

    assert error.value.translation_key == "device_not_found"
    fake_client.send_text.assert_not_awaited()


@pytest.mark.parametrize("from_id", ["", " "])
async def test_an_empty_from_is_like_none(hass: HomeAssistant, gateways: tuple[Gateway, Gateway], from_id: str) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, **{"from": from_id})
    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()

    await send_text(hass, to=gateway_b.device_id(hass, PEER_B_NUM), **{"from": from_id})
    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_awaited_once()


async def test_an_entity_of_a_gateway_in_from_selects_it(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, **{"from": gateway_b.channel_entity_id(hass)})

    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_awaited_once()


async def test_an_entity_of_another_node_in_from_is_refused(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    peer_id = gateway_b.device_id(hass, PEER_B_NUM)
    entity = er.async_entries_for_device(er.async_get(hass), peer_id)[0]

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": entity.entity_id})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


async def test_from_wins_over_the_gateway_of_the_device(hass: HomeAssistant, gateways: tuple[Gateway, Gateway]) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, to=gateway_b.device_id(hass, PEER_B_NUM), **{"from": str(GATEWAY_NUM)})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_channel_entity_wins_over_the_gateway_of_the_device(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, channel=gateway_b.channel_entity_id(hass), to=gateway_a.device_id(hass, PEER_A_NUM))

    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_awaited_once()


async def test_one_gateway_can_still_message_another(hass: HomeAssistant, gateways: tuple[Gateway, Gateway]) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, to=gateway_b.device_id(hass, GATEWAY_B_NUM))

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_channel_index_without_from_uses_the_first_gateway(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, channel="1")

    gateway_a.client.send_text.assert_awaited_once()
    assert gateway_a.client.send_text.await_args.kwargs["destination_id"] == MeshInterface.BROADCAST_ADDR
    gateway_b.client.send_text.assert_not_awaited()


# Bravo's own key: its entry was set up at GATEWAY_B_NUM, then the radio
# renumbered onto Alpha's number reporting this key, so both loaded
# gateways share GATEWAY_NUM with distinct devices and entities
BRAVO_KEY = "YnJhdm8ta2V5LWJ5dGVzLWZvci10aGUtdGVzdHMtMDAwMDAwMDA="


async def setup_shared_number_gateways(hass: HomeAssistant, *, bravo_first: bool) -> tuple[Gateway, Gateway]:
    gateway_a = make_gateway(GATEWAY_NUM, PEER_A_NUM, "Alpha")
    gateway_b = make_gateway(GATEWAY_NUM, PEER_B_NUM, "Bravo")
    gateway_b.client.nodes[GATEWAY_NUM] = make_node(GATEWAY_NUM, "Bravo", BRAVO_KEY)
    ordered = (gateway_b, gateway_a) if bravo_first else (gateway_a, gateway_b)
    with (
        patch(
            "custom_components.meshtastic.MeshtasticApiClient",
            side_effect=[gateway.client for gateway in ordered],
        ),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        for gateway in ordered:
            gateway.entry.add_to_hass(hass)
            if gateway is gateway_b:
                hass.config_entries.async_update_entry(
                    gateway.entry,
                    unique_id=str(GATEWAY_B_NUM),
                    data={**gateway.entry.data, CONF_GATEWAY_PUBLIC_KEY: BRAVO_KEY},
                )
            assert await hass.config_entries.async_setup(gateway.entry.entry_id)
            await hass.async_block_till_done()
    return gateway_a, gateway_b


@pytest.mark.parametrize("bravo_first", [False, True])
@pytest.mark.parametrize("selector", ["device", "gateway_entity", "channel_entity"])
async def test_from_selects_its_gateway_when_two_gateways_share_a_node_number(
    hass: HomeAssistant, *, bravo_first: bool, selector: str
) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=bravo_first)
    from_id = {
        "device": gateway_b.device_id(hass, GATEWAY_NUM),
        "gateway_entity": gateway_b.gateway_entity_id(hass),
        "channel_entity": gateway_b.channel_entity_id(hass),
    }[selector]
    assert from_id != gateway_a.device_id(hass, GATEWAY_NUM)

    await send_text(hass, channel=gateway_b.channel_entity_id(hass), **{"from": from_id})

    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_awaited_once()


@pytest.mark.parametrize("selector", ["device", "gateway_entity"])
async def test_from_for_an_unloaded_gateway_is_refused_when_another_shares_its_number(
    hass: HomeAssistant, *, selector: str
) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=False)
    from_id = {
        "device": gateway_b.device_id(hass, GATEWAY_NUM),
        "gateway_entity": gateway_b.gateway_entity_id(hass),
    }[selector]
    assert await hass.config_entries.async_unload(gateway_b.entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": from_id})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_peer_record_of_an_unloaded_gateway_still_uses_the_number_fallback(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    peer_record = dr.async_get(hass).async_get_or_create(
        config_entry_id=gateway_b.entry.entry_id,
        identifiers={(DOMAIN, str(GATEWAY_NUM))},
        via_device_id=gateway_b.device_id(hass, GATEWAY_B_NUM),
    )
    assert await hass.config_entries.async_unload(gateway_b.entry.entry_id)
    await hass.async_block_till_done()

    await send_text(hass, **{"from": peer_record.id})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_composite_from_with_a_peer_record_selects_the_owning_gateway(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    registry = dr.async_get(hass)
    peer_record = registry.async_get_or_create(
        config_entry_id=gateway_b.entry.entry_id,
        identifiers={(DOMAIN, str(GATEWAY_NUM))},
        via_device_id=gateway_b.device_id(hass, GATEWAY_B_NUM),
    )
    composite_id = merge_as_before_the_split(
        hass,
        gateway_a.device_id(hass, GATEWAY_NUM),
        peer_record.id,
        other_has_parent=False,
    )

    await send_text(hass, **{"from": composite_id})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_composite_from_with_a_foreign_record_selects_the_meshtastic_gateway(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    foreign_record = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={(DOMAIN, str(GATEWAY_NUM)), ("other", "node")},
    )
    composite_id = merge_as_before_the_split(
        hass,
        gateway_a.device_id(hass, GATEWAY_NUM),
        foreign_record.id,
        other_has_parent=False,
    )

    await send_text(hass, **{"from": composite_id})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


def foreign_entity_on_gateway_device(hass: HomeAssistant, gateway_num: int) -> str:
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    foreign_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={(DOMAIN, str(gateway_num)), ("other", "node")},
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        "other",
        "gateway-node",
        config_entry=other,
        device_id=foreign_device.id,
    )
    return entity.entity_id


async def test_a_foreign_entity_from_selects_the_gateway_its_device_names(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways

    await send_text(hass, **{"from": foreign_entity_on_gateway_device(hass, GATEWAY_NUM)})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_foreign_entity_from_resolves_the_gateway_through_its_composite_group(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    foreign_record = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={("other", "node")},
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        "other",
        "gateway-node",
        config_entry=other,
        device_id=foreign_record.id,
    )
    merge_as_before_the_split(
        hass,
        gateway_a.device_id(hass, GATEWAY_NUM),
        foreign_record.id,
        other_has_parent=False,
    )

    await send_text(hass, **{"from": entity.entity_id})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_composite_from_for_two_gateways_at_one_number_is_refused(hass: HomeAssistant) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=False)
    composite_id = merge_as_before_the_split(
        hass,
        gateway_a.device_id(hass, GATEWAY_NUM),
        gateway_b.device_id(hass, GATEWAY_NUM),
        other_has_parent=False,
    )

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": composite_id})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_foreign_entity_from_is_refused_when_two_gateways_share_the_number(hass: HomeAssistant) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=False)

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": foreign_entity_on_gateway_device(hass, GATEWAY_NUM)})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


@pytest.mark.parametrize(
    ("action", "method", "data"),
    [
        (SERVICE_REQUEST_TELEMETRY, "request_telemetry", {"type": "device_metrics"}),
        (SERVICE_REQUEST_POSITION, "request_position", {}),
        (SERVICE_REQUEST_TRACEROUTE, "request_traceroute", {}),
    ],
)
async def test_a_request_from_selects_its_gateway_when_two_gateways_share_a_node_number(
    hass: HomeAssistant, action: str, method: str, data: dict[str, str]
) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=False)

    await hass.services.async_call(
        DOMAIN,
        action,
        {"to": str(PEER_B_NUM), "from": gateway_b.device_id(hass, GATEWAY_NUM), **data},
        blocking=True,
    )

    getattr(gateway_a.client, method).assert_not_awaited()
    getattr(gateway_b.client, method).assert_awaited_once()


async def test_a_preserved_peer_record_does_not_claim_an_unconfirmed_gateway(hass: HomeAssistant) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=False)
    # Bravo loaded on Alpha's number without proving continuity, leaving its
    # peer record for that number standing; Alpha is the proven gateway there
    gateway_b.entry.runtime_data.proven_gateway_num = None
    await send_text(hass, **{"from": gateway_b.device_id(hass, GATEWAY_NUM)})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_preserved_peer_record_is_refused_without_a_proven_gateway(hass: HomeAssistant) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=False)
    gateway_a.entry.runtime_data.proven_gateway_num = None
    gateway_b.entry.runtime_data.proven_gateway_num = None
    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": gateway_b.device_id(hass, GATEWAY_NUM)})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_peer_entity_from_selects_the_gateway_it_names(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    peer_record = dr.async_get(hass).async_get_or_create(
        config_entry_id=gateway_b.entry.entry_id,
        identifiers={(DOMAIN, str(GATEWAY_NUM))},
        via_device_id=gateway_b.device_id(hass, GATEWAY_B_NUM),
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "peer-alpha",
        config_entry=gateway_b.entry,
        device_id=peer_record.id,
    )

    await send_text(hass, **{"from": entity.entity_id})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_composite_from_for_two_gateways_at_distinct_numbers_is_refused(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    composite_id = merge_as_before_the_split(
        hass,
        gateway_a.device_id(hass, GATEWAY_NUM),
        gateway_b.device_id(hass, GATEWAY_B_NUM),
        other_has_parent=False,
    )

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": composite_id})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_foreign_entity_from_is_refused_when_its_composite_names_two_gateways(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    other = MockConfigEntry(domain="other")
    other.add_to_hass(hass)
    foreign_record = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={(DOMAIN, str(GATEWAY_B_NUM)), ("other", "node")},
    )
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        "other",
        "gateway-node",
        config_entry=other,
        device_id=foreign_record.id,
    )
    merge_as_before_the_split(
        hass,
        gateway_a.device_id(hass, GATEWAY_NUM),
        foreign_record.id,
        other_has_parent=False,
    )

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": entity.entity_id})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_foreign_entity_from_for_a_removed_gateway_is_refused(
    hass: HomeAssistant, gateways: tuple[Gateway, Gateway]
) -> None:
    gateway_a, gateway_b = gateways
    assert await hass.config_entries.async_unload(gateway_b.entry.entry_id)
    assert await hass.config_entries.async_remove(gateway_b.entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(ServiceValidationError) as error:
        await send_text(hass, **{"from": foreign_entity_on_gateway_device(hass, GATEWAY_B_NUM)})

    assert error.value.translation_key == "no_gateway_for_request"
    gateway_a.client.send_text.assert_not_awaited()
    gateway_b.client.send_text.assert_not_awaited()


async def test_a_loaded_gateway_entity_is_not_vetoed_by_an_unloaded_composite_sibling(
    hass: HomeAssistant,
) -> None:
    gateway_a, gateway_b = await setup_shared_number_gateways(hass, bravo_first=False)
    alpha_entity_id = gateway_a.gateway_entity_id(hass)
    merge_as_before_the_split(
        hass,
        gateway_a.device_id(hass, GATEWAY_NUM),
        gateway_b.device_id(hass, GATEWAY_NUM),
        other_has_parent=False,
    )
    assert await hass.config_entries.async_unload(gateway_b.entry.entry_id)
    await hass.async_block_till_done()

    await send_text(hass, **{"from": alpha_entity_id})

    gateway_a.client.send_text.assert_awaited_once()
    gateway_b.client.send_text.assert_not_awaited()
