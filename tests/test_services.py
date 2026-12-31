# SPDX-FileCopyrightText: 2026 ozcet
#
# SPDX-License-Identifier: MIT

"""Tests for routing service calls to gateways with incomplete metadata."""

from collections import defaultdict
from typing import Any
from unittest.mock import AsyncMock

import probatio as vol
import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.meshtastic import services
from custom_components.meshtastic.const import DOMAIN, SERVICE_SEND_TEXT

from .conftest import make_entry


@pytest.mark.parametrize("user", [None, {}, {"longName": "Gateway"}])
async def test_missing_gateway_user_id_allows_another_gateway_to_handle_call(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, user: dict[str, str] | None
) -> None:
    """Skip a gateway without an ID and route an ID-addressed call to a matching gateway."""
    partial_node: dict[str, Any] = {"num": 1}
    if user is not None:
        partial_node["user"] = user
    partial_client = AsyncMock()
    partial_client.async_get_own_node.return_value = partial_node
    matching_client = AsyncMock()
    matching_client.async_get_own_node.return_value = {"num": 2, "user": {"id": "!00000002"}}
    partial_send = AsyncMock(return_value=None)
    matching_send = AsyncMock(return_value=None)
    handlers: dict[str, dict[str, Any]] = defaultdict(dict)
    handlers["partial"][SERVICE_SEND_TEXT] = await services._build_default_handler(
        hass, make_entry(), partial_client, partial_send
    )
    handlers["matching"][SERVICE_SEND_TEXT] = await services._build_default_handler(
        hass, make_entry(), matching_client, matching_send
    )
    monkeypatch.setattr(services, "_service_handlers", handlers)
    await services.async_setup_services(hass)

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, {"from": "!00000002", "text": "hello"}, blocking=True)

    partial_send.assert_not_awaited()
    matching_send.assert_awaited_once()


@pytest.mark.parametrize(
    ("user", "from_id", "matches"),
    [
        (None, "1", True),
        ({}, "1", True),
        ({"id": "!00000001"}, "!00000001", True),
        ({"id": "!00000001"}, "!00000002", False),
        (None, "!00000001", False),
        ({}, "!00000001", False),
    ],
)
async def test_gateway_selection_with_partial_and_complete_metadata(
    hass: HomeAssistant, user: dict[str, str] | None, from_id: str, *, matches: bool
) -> None:
    """Preserve numeric routing and match a textual ID only when it is present."""
    gateway: dict[str, Any] = {"num": 1}
    if user is not None:
        gateway["user"] = user
    client = AsyncMock()
    client.async_get_own_node.return_value = gateway
    send = AsyncMock(return_value=None)
    handler = await services._build_default_handler(hass, make_entry(), client, send)
    call = ServiceCall(hass, DOMAIN, SERVICE_SEND_TEXT, {"from": from_id})

    result = await handler(call)

    if matches:
        assert result is None
        send.assert_awaited_once_with(call, services.MeshInterface.BROADCAST_ADDR, None)
    else:
        assert result is services._SERVICE_CANT_HANDLE_RESPONSE
        send.assert_not_awaited()


@pytest.mark.parametrize(
    ("schema", "data"),
    [
        (services.SERVICE_SEND_TEXT_SCHEMA, {"text": "hi"}),
        (services.SERVICE_SEND_DIRECT_MESSAGE_SCHEMA, {"to": "device", "message": "hi"}),
        (services.SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA, {"channel": "entity", "message": "hi"}),
    ],
)
@pytest.mark.parametrize(("hop_limit", "ack"), [(0, False), (1, True), (7, True)])
def test_the_send_actions_accept_a_hop_limit(
    schema: vol.Schema, data: dict[str, Any], hop_limit: int, *, ack: bool
) -> None:
    assert schema({**data, "hop_limit": hop_limit, "ack": ack})["hop_limit"] == hop_limit


@pytest.mark.parametrize(
    ("schema", "data"),
    [
        (services.SERVICE_SEND_TEXT_SCHEMA, {"text": "hi", "ack": True}),
        # acknowledgement defaults to true for these two, so hop_limit 0 alone is already the unsupported pair
        (services.SERVICE_SEND_DIRECT_MESSAGE_SCHEMA, {"to": "device", "message": "hi"}),
        (services.SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA, {"channel": "entity", "message": "hi"}),
    ],
)
def test_the_send_actions_refuse_zero_hops_with_an_acknowledgement(schema: vol.Schema, data: dict[str, Any]) -> None:
    """Firmware fills in the radio's limit for acknowledged packets, so zero hops cannot be honoured with ack."""
    with pytest.raises(vol.Invalid, match="hop_limit 0 cannot be combined"):
        schema({**data, "hop_limit": 0})


@pytest.mark.parametrize(
    ("schema", "data"),
    [
        (services.SERVICE_SEND_TEXT_SCHEMA, {"text": "hi"}),
        (services.SERVICE_SEND_DIRECT_MESSAGE_SCHEMA, {"to": "device", "message": "hi"}),
        (services.SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA, {"channel": "entity", "message": "hi"}),
    ],
)
@pytest.mark.parametrize("hop_limit", [-1, 8])
def test_the_send_actions_refuse_a_hop_limit_outside_the_firmware_range(
    schema: vol.Schema, data: dict[str, Any], hop_limit: int
) -> None:
    with pytest.raises(vol.Invalid):
        schema({**data, "hop_limit": hop_limit})


@pytest.mark.parametrize(
    ("schema", "data"),
    [
        (services.SERVICE_SEND_TEXT_SCHEMA, {"text": "hi"}),
        (services.SERVICE_SEND_DIRECT_MESSAGE_SCHEMA, {"to": "device", "message": "hi"}),
        (services.SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA, {"channel": "entity", "message": "hi"}),
    ],
)
@pytest.mark.parametrize("hop_limit", [-0.5, 7.9, 0.9, True, False])
def test_the_send_actions_refuse_a_fractional_or_boolean_hop_limit(
    schema: vol.Schema, data: dict[str, Any], hop_limit: Any
) -> None:
    """A fraction or boolean must not silently become a different whole hop limit."""
    with pytest.raises(vol.Invalid, match="hop_limit must be a whole number"):
        schema({**data, "hop_limit": hop_limit, "ack": False})


@pytest.mark.parametrize(
    ("schema", "data"),
    [
        (services.SERVICE_SEND_TEXT_SCHEMA, {"text": "hi"}),
        (services.SERVICE_SEND_DIRECT_MESSAGE_SCHEMA, {"to": "device", "message": "hi"}),
        (services.SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA, {"channel": "entity", "message": "hi"}),
    ],
)
@pytest.mark.parametrize(("hop_limit", "accepted"), [("3", 3), (0, 0), (7, 7), (3.0, 3)])
def test_the_send_actions_accept_a_whole_hop_limit(
    schema: vol.Schema, data: dict[str, Any], hop_limit: str | float, accepted: int
) -> None:
    """Whole numbers, including integer strings from templates, keep working."""
    assert schema({**data, "hop_limit": hop_limit, "ack": False})["hop_limit"] == accepted
