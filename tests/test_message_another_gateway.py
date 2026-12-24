# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""A gateway can send a direct message to the radio of another gateway."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr

from custom_components.meshtastic.const import CONF_OPTION_FILTER_NODES, DOMAIN

from .conftest import GATEWAY_NUM, FakeClient, make_entry, make_node

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

B_NUM = 0x33333333


@pytest.fixture
async def gateways(hass: HomeAssistant) -> AsyncIterator[dict[int, tuple[MockConfigEntry, FakeClient]]]:
    nodes = {GATEWAY_NUM: make_node(GATEWAY_NUM, "Gateway A"), B_NUM: make_node(B_NUM, "Gateway B")}
    selected = [{"id": num, "name": f"Gateway {num}"} for num in nodes]
    result = {}
    for num in nodes:
        client = FakeClient(nodes, num)
        client.send_text = AsyncMock(return_value=True)
        entry = make_entry({CONF_OPTION_FILTER_NODES: selected}, unique_id=str(num))
        result[num] = (entry, client)
    clients = {entry.entry_id: client for entry, client in result.values()}
    with (
        patch(
            "custom_components.meshtastic.MeshtasticApiClient",
            side_effect=lambda *_, config_entry_id, **__: clients[config_entry_id],
        ),
        patch("custom_components.meshtastic.fetch_meshtastic_hardware_names", AsyncMock(return_value={})),
    ):
        for entry, _ in result.values():
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        yield result


async def _send(hass: HomeAssistant, entry: MockConfigEntry, node: int) -> None:
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, str(node)), entry.entry_id)
    await hass.services.async_call(DOMAIN, "send_direct_message", {"to": device.id, "message": "hello"}, blocking=True)


@pytest.mark.parametrize(("sender", "receiver"), [(B_NUM, GATEWAY_NUM), (GATEWAY_NUM, B_NUM)])
async def test_the_gateway_that_lists_the_device_sends_to_it(
    hass: HomeAssistant,
    gateways: dict[int, tuple[MockConfigEntry, FakeClient]],
    sender: int,
    receiver: int,
) -> None:
    entry, client = gateways[sender]
    await _send(hass, entry, receiver)

    assert client.send_text.await_args.kwargs["destination_id"] == receiver
    gateways[receiver][1].send_text.assert_not_awaited()


async def test_a_gateway_still_refuses_its_own_device(
    hass: HomeAssistant, gateways: dict[int, tuple[MockConfigEntry, FakeClient]]
) -> None:
    entry, client = gateways[GATEWAY_NUM]
    with pytest.raises(ServiceValidationError) as raised:
        await _send(hass, entry, GATEWAY_NUM)

    assert raised.value.translation_key == "direct_message_to_self"
    client.send_text.assert_not_awaited()
