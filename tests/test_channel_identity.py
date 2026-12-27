# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""An entity of a channel keeps standing for that channel when the radio's channels are rearranged."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.meshtastic.aiomeshtastic.interface import ConnectionState
from custom_components.meshtastic.channel_identity import ChannelIdentity, channel_identities, follow_channels
from custom_components.meshtastic.const import (
    CONF_OPTION_FILTER_NODES,
    CONF_OPTION_NOTIFY_PLATFORM,
    CONF_OPTION_NOTIFY_PLATFORM_CHANNELS,
    DOMAIN,
    SERVICE_BROADCAST_CHANNEL_MESSAGE,
    SERVICE_SEND_TEXT,
)

from .conftest import GATEWAY_NUM, FakeClient, make_entry, make_node

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

MAIN = ("main", "bWFpbi1rZXktMTIzNDU2Nw==")
FAMILY = ("family", "ZmFtaWx5LWtleS0xMjM0NQ==")
PUBLIC = ("public", "cHVibGljLWtleS0xMjM0NQ==")
OTHER = ("other", "b3RoZXIta2V5LTEyMzQ1Ng==")
RENAMED = ("relatives", FAMILY[1])
NEW_KEY = ("family", OTHER[1])
KEYLESS = ("family", "")
SECOND_NUM = 0x33333333


def set_channels(client: FakeClient, *channels: tuple[str, str] | None) -> None:
    client.async_get_channels = AsyncMock(
        return_value=[
            {
                "index": index,
                "role": "DISABLED" if channel is None else "SECONDARY" if index else "PRIMARY",
                "settings": {
                    "name": channel[0] if channel else "",
                    "psk": channel[1] if channel else "",
                    "uplinkEnabled": False,
                    "downlinkEnabled": False,
                },
            }
            for index, channel in enumerate(channels)
        ]
    )


@pytest.fixture
async def gateway(hass: HomeAssistant, fake_client: FakeClient) -> MockConfigEntry:
    set_channels(fake_client, MAIN, FAMILY, PUBLIC)
    fake_client.send_text = AsyncMock(return_value=True)
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [{"id": GATEWAY_NUM, "name": "Gateway"}],
            CONF_OPTION_NOTIFY_PLATFORM: {CONF_OPTION_NOTIFY_PLATFORM_CHANNELS: True},
        }
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


def channel_entity(hass: HomeAssistant, name: str) -> str:
    return next(
        entity_id for entity_id in hass.states.async_entity_ids(DOMAIN) if entity_id.endswith(f"_channel_{name}")
    )


async def broadcast(hass: HomeAssistant, name: str) -> None:
    data = {"channel": channel_entity(hass, name), "message": "hi", "ack": False}
    await hass.services.async_call(DOMAIN, SERVICE_BROADCAST_CHANNEL_MESSAGE, data, blocking=True)


async def send_text(hass: HomeAssistant, name: str) -> None:
    data = {"channel": channel_entity(hass, name), "text": "hi"}
    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)


async def notify(hass: HomeAssistant, name: str) -> None:
    data = {"entity_id": f"notify.mesh_channel_{name}", "message": "hi"}
    await hass.services.async_call("notify", "send_message", data, blocking=True)


SENDERS = [broadcast, send_text, notify]


def sent_slot(client: FakeClient) -> int:
    client.send_text.assert_awaited_once()
    return client.send_text.await_args.kwargs["channel_index"]


@pytest.mark.parametrize("send", SENDERS)
@pytest.mark.parametrize("reloaded", [False, True])
async def test_a_message_follows_its_channel_to_another_slot(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry, send: Any, *, reloaded: bool
) -> None:
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)
    if reloaded:
        await reload(hass, gateway)

    await send(hass, "family")

    assert sent_slot(fake_client) == 2


@pytest.mark.parametrize("send", SENDERS)
async def test_a_message_follows_its_channel_after_the_gateway_got_another_number(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry, send: Any
) -> None:
    gateway.runtime_data.gateway_node = {**gateway.runtime_data.gateway_node, "num": GATEWAY_NUM + 1}
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)

    await send(hass, "family")

    assert sent_slot(fake_client) == 2


@pytest.mark.usefixtures("gateway")
@pytest.mark.parametrize("send", SENDERS)
@pytest.mark.parametrize("channels", [(MAIN, OTHER, PUBLIC), (MAIN, PUBLIC), (MAIN, None, PUBLIC)])
async def test_a_message_for_a_channel_that_is_gone_is_refused(
    hass: HomeAssistant, fake_client: FakeClient, send: Any, channels: Any
) -> None:
    set_channels(fake_client, *channels)

    with pytest.raises(HomeAssistantError):
        await send(hass, "family")

    fake_client.send_text.assert_not_awaited()


@pytest.mark.usefixtures("gateway")
@pytest.mark.parametrize("send", SENDERS)
@pytest.mark.parametrize("edited", [RENAMED, NEW_KEY])
async def test_a_message_goes_out_on_a_renamed_or_rekeyed_channel(
    hass: HomeAssistant, fake_client: FakeClient, send: Any, edited: tuple[str, str]
) -> None:
    set_channels(fake_client, MAIN, edited, PUBLIC)

    await send(hass, "family")

    assert sent_slot(fake_client) == 1


async def _set_up_second_gateway(hass: HomeAssistant, *, notify_channels: bool, num: int = SECOND_NUM) -> FakeClient:
    client = FakeClient({num: make_node(num, "Second")}, num)
    set_channels(client, OTHER, MAIN, FAMILY)
    client.send_text = AsyncMock(return_value=True)
    entry = make_entry(
        {
            CONF_OPTION_FILTER_NODES: [{"id": num, "name": "Second"}],
            CONF_OPTION_NOTIFY_PLATFORM: {CONF_OPTION_NOTIFY_PLATFORM_CHANNELS: notify_channels},
        },
        unique_id=str(num),
    )
    entry.add_to_hass(hass)
    with patch("custom_components.meshtastic.MeshtasticApiClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    client.entry = entry
    return client


@pytest.fixture
async def second_gateway(hass: HomeAssistant, gateway: MockConfigEntry) -> FakeClient:  # noqa: ARG001
    return await _set_up_second_gateway(hass, notify_channels=False)


async def reload_second_gateway(hass: HomeAssistant, client: FakeClient) -> None:
    with patch("custom_components.meshtastic.MeshtasticApiClient", return_value=client):
        await reload(hass, client.entry)


@pytest.fixture
async def second_gateway_with_notify(hass: HomeAssistant, gateway: MockConfigEntry) -> FakeClient:  # noqa: ARG001
    return await _set_up_second_gateway(hass, notify_channels=True)


def second_gateway_entity(hass: HomeAssistant, slot: int) -> str:
    return next(
        state.entity_id
        for state in hass.states.async_all(DOMAIN)
        if state.attributes.get("node") == SECOND_NUM and state.attributes.get("index") == slot
    )


@pytest.mark.usefixtures("gateway")
async def test_a_broadcast_is_sent_by_the_gateway_of_the_entity_when_two_have_the_same_number(
    hass: HomeAssistant, fake_client: FakeClient
) -> None:
    second = await _set_up_second_gateway(hass, notify_channels=False, num=GATEWAY_NUM)
    entity_id = next(
        entity.entity_id
        for entity in er.async_entries_for_config_entry(er.async_get(hass), second.entry.entry_id)
        if (state := hass.states.get(entity.entity_id)) and state.attributes.get("index") == 2
    )
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)
    data = {"channel": entity_id, "message": "hi", "ack": False}

    await hass.services.async_call(DOMAIN, SERVICE_BROADCAST_CHANNEL_MESSAGE, data, blocking=True)

    fake_client.send_text.assert_not_awaited()
    assert sent_slot(second) == 2


async def test_a_text_for_a_channel_entity_is_sent_by_the_gateway_of_that_entity(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    data = {"channel": second_gateway_entity(hass, 0), "text": "hi"}
    set_channels(second_gateway, FAMILY, MAIN, OTHER)

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    fake_client.send_text.assert_not_awaited()
    assert sent_slot(second_gateway) == 2


async def test_a_text_from_another_gateway_goes_out_on_the_same_channel_there(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 2), "text": "hi"}

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    second_gateway.send_text.assert_not_awaited()
    assert sent_slot(fake_client) == 1


@pytest.mark.parametrize("edited", [RENAMED, NEW_KEY])
async def test_a_text_from_another_gateway_goes_out_on_the_channel_edited_on_both(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient, edited: tuple[str, str]
) -> None:
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 2), "text": "hi"}
    set_channels(fake_client, MAIN, edited, PUBLIC)
    set_channels(second_gateway, OTHER, MAIN, edited)

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    assert sent_slot(fake_client) == 1


async def test_a_text_from_another_gateway_does_not_go_out_on_a_channel_that_was_replaced(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 2), "text": "hi"}
    set_channels(fake_client, MAIN, FAMILY, NEW_KEY)
    set_channels(second_gateway, OTHER, MAIN, NEW_KEY)

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    assert sent_slot(fake_client) == 2


async def test_a_text_from_another_gateway_is_refused_when_the_channel_is_gone_from_its_own(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 2), "text": "hi"}
    set_channels(second_gateway, OTHER, MAIN, PUBLIC)

    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    assert error.value.translation_key == "channel_gone"
    fake_client.send_text.assert_not_awaited()


async def test_a_text_from_another_gateway_does_not_wait_for_a_disconnected_one(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 2), "text": "hi"}
    second_gateway.connection_state = ConnectionState.RECONNECTING
    second_gateway.async_get_channels = AsyncMock(side_effect=AssertionError)

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    assert sent_slot(fake_client) == 1


async def test_a_text_from_another_gateway_does_not_need_the_gateway_of_the_entity(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 2), "text": "hi"}
    second_gateway.async_get_channels = AsyncMock(side_effect=HomeAssistantError)

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    assert sent_slot(fake_client) == 1


async def test_a_text_from_another_gateway_without_the_channel_is_refused(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 0), "text": "hi"}

    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    assert error.value.translation_key == "channel_not_on_gateway"
    fake_client.send_text.assert_not_awaited()
    second_gateway.send_text.assert_not_awaited()


DEFAULT_KEY = ("family", "AQ==")
DEFAULT_KEY_IN_FULL = ("family", "1PG7OiApB1nwvP+rz05pAQ==")
UNNAMED = ("", FAMILY[1])


@pytest.mark.parametrize(
    ("on_gateway", "on_second", "slot"),
    [
        ((MAIN, KEYLESS), (MAIN, KEYLESS), 1),
        ((OTHER, KEYLESS), (MAIN, KEYLESS), None),
        ((DEFAULT_KEY, KEYLESS), (MAIN, KEYLESS), None),
        ((OTHER, ("family", MAIN[1])), (MAIN, KEYLESS), 1),
        ((MAIN, KEYLESS), (OTHER, ("family", MAIN[1])), 1),
        ((OTHER, ("family", "AA==")), (MAIN, KEYLESS), None),
        ((MAIN, DEFAULT_KEY_IN_FULL), (OTHER, DEFAULT_KEY), 1),
        ((MAIN, ("family", "Ag==")), (OTHER, DEFAULT_KEY), None),
        ((MAIN, ("family", "c2hvcnQ=")), (OTHER, ("family", "c2hvcnQAAAAAAAAAAAAAAA==")), 1),
    ],
    ids=[
        "same-primary",
        "other-primary",
        "default-primary",
        "own-key-is-that-of-the-primary",
        "own-key-is-that-of-the-other-primary",
        "encryption-off",
        "default-key-in-full",
        "other-default-key",
        "short-key",
    ],
)
async def test_a_text_from_another_gateway_goes_out_under_the_same_key(  # noqa: PLR0913
    hass: HomeAssistant,
    fake_client: FakeClient,
    second_gateway: FakeClient,
    on_gateway: tuple[tuple[str, str], ...],
    on_second: tuple[tuple[str, str], ...],
    slot: int | None,
) -> None:
    set_channels(fake_client, *on_gateway)
    set_channels(second_gateway, *on_second)
    await reload_second_gateway(hass, second_gateway)
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 1), "text": "hi"}

    if slot is None:
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)
        assert error.value.translation_key == "channel_not_on_gateway"
        fake_client.send_text.assert_not_awaited()
    else:
        await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)
        assert sent_slot(fake_client) == slot


async def test_a_disconnected_gateway_counts_with_the_key_its_channel_had(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient
) -> None:
    set_channels(fake_client, OTHER, KEYLESS)
    set_channels(second_gateway, MAIN, KEYLESS)
    await reload_second_gateway(hass, second_gateway)
    second_gateway.connection_state = ConnectionState.RECONNECTING
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 1), "text": "hi"}

    with pytest.raises(ServiceValidationError) as error:
        await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    assert error.value.translation_key == "channel_not_on_gateway"
    fake_client.send_text.assert_not_awaited()


@pytest.mark.parametrize(("preset", "is_sent"), [("LongFast", True), ("ShortFast", False)])
async def test_an_unnamed_channel_is_named_after_the_modem_preset(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient, preset: str, *, is_sent: bool
) -> None:
    set_channels(fake_client, MAIN, UNNAMED)
    set_channels(second_gateway, OTHER, UNNAMED)
    fake_client.async_get_channel_ids = AsyncMock(return_value={0: "main", 1: "LongFast"})
    second_gateway.async_get_channel_ids = AsyncMock(return_value={0: "other", 1: preset})
    await reload_second_gateway(hass, second_gateway)
    data = {"from": str(GATEWAY_NUM), "channel": second_gateway_entity(hass, 1), "text": "hi"}

    if is_sent:
        await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)
        assert sent_slot(fake_client) == 1
    else:
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)
        fake_client.send_text.assert_not_awaited()


@pytest.mark.parametrize("from_id", ["", " "])
async def test_a_blank_from_leaves_a_text_to_the_gateway_of_the_channel_entity(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway: FakeClient, from_id: str
) -> None:
    data = {"from": from_id, "channel": second_gateway_entity(hass, 2), "text": "hi"}

    await hass.services.async_call(DOMAIN, SERVICE_SEND_TEXT, data, blocking=True)

    fake_client.send_text.assert_not_awaited()
    assert sent_slot(second_gateway) == 2


@pytest.mark.usefixtures("gateway")
async def test_a_notification_says_that_the_channel_is_gone(hass: HomeAssistant, fake_client: FakeClient) -> None:
    set_channels(fake_client, MAIN, OTHER, PUBLIC)

    with pytest.raises(ServiceValidationError) as error:
        await notify(hass, "family")

    assert error.value.translation_key == "channel_gone"


async def test_a_notification_follows_its_channel_while_the_gateway_finishes_its_setup(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry
) -> None:
    gateway.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)

    await notify(hass, "family")

    gateway.mock_state(hass, ConfigEntryState.LOADED)
    assert sent_slot(fake_client) == 2


async def test_a_notification_tries_the_next_gateway_when_one_cannot_tell_its_channels(
    hass: HomeAssistant, fake_client: FakeClient, second_gateway_with_notify: FakeClient
) -> None:
    fake_client.async_get_channels = AsyncMock(side_effect=HomeAssistantError)

    await notify(hass, "family")

    fake_client.send_text.assert_not_awaited()
    assert sent_slot(second_gateway_with_notify) == 2


@pytest.mark.parametrize("seen_by_entities", [(MAIN, PUBLIC, FAMILY), (MAIN, None, PUBLIC)])
async def test_a_notification_follows_its_own_channel_when_the_entities_were_set_up_with_others(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry, seen_by_entities: Any
) -> None:
    set_channels(fake_client, *seen_by_entities)
    gateway.runtime_data.channels = channel_identities(await fake_client.async_get_channels())
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)

    await notify(hass, "family")

    assert sent_slot(fake_client) == 2


async def test_a_reload_moves_the_entity_with_its_channel(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry
) -> None:
    family, public = channel_entity(hass, "family"), channel_entity(hass, "public")
    registry = er.async_get(hass)
    registry.async_update_entity(family, new_entity_id="meshtastic.my_family", icon="mdi:home-heart")
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)

    await reload(hass, gateway)

    assert hass.states.get("meshtastic.my_family").attributes["index"] == 2
    assert registry.async_get("meshtastic.my_family").icon == "mdi:home-heart"
    assert registry.async_get("meshtastic.my_family").original_name == "Channel family"
    assert hass.states.get(public).attributes["index"] == 1
    assert len(hass.states.async_entity_ids(DOMAIN)) == 5


@pytest.mark.parametrize("edited", [RENAMED, NEW_KEY])
async def test_a_reload_keeps_the_entity_of_an_edited_channel(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry, edited: tuple[str, str]
) -> None:
    family = channel_entity(hass, "family")
    set_channels(fake_client, MAIN, edited, PUBLIC)

    await reload(hass, gateway)

    assert hass.states.get(family).attributes["index"] == 1


async def test_a_reload_gives_another_channel_in_the_slot_its_own_entity(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry
) -> None:
    family = channel_entity(hass, "family")
    set_channels(fake_client, MAIN, OTHER, PUBLIC)

    await reload(hass, gateway)

    assert hass.states.get(family) is None
    assert er.async_get(hass).async_get(family) is None
    assert hass.states.get(channel_entity(hass, "other")).attributes["index"] == 1


async def test_the_entity_of_a_removed_channel_comes_back_with_it(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry
) -> None:
    er.async_get(hass).async_update_entity(channel_entity(hass, "family"), new_entity_id="meshtastic.my_family")
    set_channels(fake_client, MAIN, None, PUBLIC)
    await reload(hass, gateway)
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)

    await reload(hass, gateway)

    assert hass.states.get("meshtastic.my_family").attributes["index"] == 2


async def test_an_entity_from_an_earlier_version_keeps_its_slot(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry
) -> None:
    family = channel_entity(hass, "family")
    registry = er.async_get(hass)
    registry.async_update_entity_options(family, DOMAIN, None)
    await reload(hass, gateway)
    assert hass.states.get(family).attributes["index"] == 1
    set_channels(fake_client, MAIN, PUBLIC, FAMILY)

    await reload(hass, gateway)

    assert hass.states.get(family).attributes["index"] == 2


def _forget_channel(hass: HomeAssistant, name: str, **changes: Any) -> str:
    """Make the entity of a channel one from an earlier version, which did not keep the channel."""
    registry = er.async_get(hass)
    entity_id = channel_entity(hass, name)
    registry.async_update_entity_options(entity_id, DOMAIN, None)
    if changes:
        registry.async_update_entity(entity_id, **changes)
    return entity_id


async def test_a_disabled_entity_from_an_earlier_version_moves_with_its_channel_too(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    family = registry.async_get(channel_entity(hass, "family"))
    public = registry.async_get(_forget_channel(hass, "public", disabled_by=er.RegistryEntryDisabler.USER))
    await reload(hass, gateway)

    set_channels(fake_client, MAIN, PUBLIC, FAMILY)
    await reload(hass, gateway)

    assert registry.async_get(family.entity_id).unique_id == public.unique_id
    assert registry.async_get(public.entity_id).unique_id == family.unique_id


async def test_a_channel_keeps_its_entity_when_it_moves_to_the_slot_of_a_forgotten_one(
    hass: HomeAssistant, fake_client: FakeClient, gateway: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    family = channel_entity(hass, "family")
    public = registry.async_get(_forget_channel(hass, "public"))
    set_channels(fake_client, MAIN, FAMILY)
    await reload(hass, gateway)

    set_channels(fake_client, MAIN, None, FAMILY)
    await reload(hass, gateway)

    assert registry.async_get(family).unique_id == public.unique_id
    assert registry.async_get(public.entity_id) is None
    assert hass.states.get(family).attributes["index"] == 2


@pytest.mark.usefixtures("gateway")
async def test_the_channel_key_is_not_stored(hass: HomeAssistant) -> None:
    entry = er.async_get(hass).async_get(channel_entity(hass, "family"))

    assert entry.options[DOMAIN]["channel"]["name"] == "family"
    assert FAMILY[1] not in str(entry)


A, B, C = ChannelIdentity("a", "1"), ChannelIdentity("b", "2"), ChannelIdentity("c", "3")
SAME_KEY = ChannelIdentity("d", "1")
NO_NAME, NO_NAME_OTHER_KEY = ChannelIdentity("", "4"), ChannelIdentity("", "5")


@pytest.mark.parametrize(
    ("known", "current", "slots"),
    [
        ({0: A, 1: B, 2: C}, {0: B, 1: C, 2: A}, {0: 2, 1: 0, 2: 1}),
        ({0: A, 1: B}, {0: A, 1: B}, {0: 0, 1: 1}),
        # another entity's channel in the slot is not a renamed one, even with the same key
        ({0: A, 1: SAME_KEY}, {0: SAME_KEY}, {0: None, 1: 0}),
        # two equal channels keep their slots
        ({0: A, 1: A}, {0: A, 1: A}, {0: 0, 1: 1}),
        ({0: A, 1: A}, {1: A}, {0: None, 1: 1}),
        # having no name says nothing about a channel, except for the primary one, which keeps its slot
        ({0: A, 1: NO_NAME}, {0: A, 1: NO_NAME_OTHER_KEY}, {0: 0, 1: None}),
        ({0: NO_NAME}, {0: NO_NAME_OTHER_KEY}, {0: 0}),
        ({}, {0: A}, {}),
        ({0: A}, {}, {0: None}),
    ],
)
def test_follow_channels(
    known: dict[int, ChannelIdentity], current: dict[int, ChannelIdentity], slots: dict[int, int | None]
) -> None:
    assert follow_channels(known, current) == slots
