# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The options form keeps what was entered when it is shown again."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.data_entry_flow import FlowResultType

from .conftest import GATEWAY_NUM, PEER_NUM, make_entry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

SECTIONS = {
    "notify_platform": {"channels": False, "nodes": "none"},
    "web_client": {"enable": True},
    "tcp_proxy": {"enable": True, "advertise_zeroconf": True, "port": 4999},
    "chat": {
        "enable": True,
        "require_admin": True,
        "prefix_sender": True,
        "history_size": 123,
        "channel_management": "off",
    },
}


def shown(result: Any) -> dict[str, Any]:
    """Return the values the form is filled with."""
    form = {str(key): (key, value) for key, value in result["data_schema"].schema.items()}
    values = {name: {str(key): key.default() for key in form[name][1].schema.schema} for name in SECTIONS}
    return {"nodes": form["nodes"][0].default(), **values}


@pytest.fixture
async def gateway(hass: HomeAssistant, fake_client: object) -> MockConfigEntry:  # noqa: ARG001
    entry = make_entry({"nodes": [{"id": GATEWAY_NUM, "name": "Gateway"}]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_adding_another_node_keeps_the_other_edits(hass: HomeAssistant, gateway: MockConfigEntry) -> None:
    options = hass.config_entries.options
    flow_id = (await options.async_init(gateway.entry_id))["flow_id"]

    result = await options.async_configure(
        flow_id, {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), "add_another_node": True, **SECTIONS}
    )

    assert result["type"] is FlowResultType.FORM
    assert shown(result) == {"nodes": [str(GATEWAY_NUM), str(PEER_NUM)], **SECTIONS}


async def test_a_port_in_use_keeps_all_edits(hass: HomeAssistant, gateway: MockConfigEntry) -> None:
    options = hass.config_entries.options
    flow_id = (await options.async_init(gateway.entry_id))["flow_id"]

    with (
        patch("custom_components.meshtastic.config_flow._is_local_port_in_use", lambda port: port == 4999),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        result = await options.async_configure(
            flow_id, {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), **SECTIONS}
        )

        assert result["errors"] == {"base": "option_invalid", "tcp_proxy": "port_in_use"}
        values = shown(result)
        assert values == {"nodes": [str(GATEWAY_NUM), str(PEER_NUM)], **SECTIONS}

        proxy = {**SECTIONS["tcp_proxy"], "port": 5000}
        result = await options.async_configure(flow_id, {**values, "tcp_proxy": proxy})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert {**gateway.options, "nodes": [node["id"] for node in gateway.options["nodes"]]} == {
        **SECTIONS,
        "nodes": [GATEWAY_NUM, PEER_NUM],
        "tcp_proxy": proxy,
    }


@pytest.mark.parametrize("retry", ["port in use", "add another node"])
async def test_a_node_key_learned_while_the_form_is_open_is_kept(
    hass: HomeAssistant, gateway: MockConfigEntry, retry: str
) -> None:
    options = hass.config_entries.options
    flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
    first = {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), **SECTIONS}
    if retry == "add another node":
        first["add_another_node"] = True

    with (
        patch("custom_components.meshtastic.config_flow._is_local_port_in_use", lambda port: port == 4999),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        values = shown(await options.async_configure(flow_id, first))
        learned = {"id": GATEWAY_NUM, "name": "Gateway", "public_key": "a2V5"}
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": [learned]})

        proxy = {**SECTIONS["tcp_proxy"], "port": 5000}
        result = await options.async_configure(flow_id, {**values, "tcp_proxy": proxy})
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert gateway.options["nodes"][0] == learned
    assert [node["id"] for node in gateway.options["nodes"]] == [GATEWAY_NUM, PEER_NUM]


@pytest.mark.parametrize("when", ["form open", "port in use", "add another node", "port check"])
async def test_a_node_that_moved_to_a_new_number_is_not_moved_back(
    hass: HomeAssistant, gateway: MockConfigEntry, when: str
) -> None:
    options = hass.config_entries.options
    old = {"id": 0x0BADCAFE, "name": "Peer"}
    moved = {"id": PEER_NUM, "name": "Peer", "public_key": "a2V5"}
    first_node = gateway.options["nodes"][0]
    port_check: list[Any] = []

    def move() -> None:
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": [first_node, moved]})

    async def port_is_free(*args: Any) -> bool:
        port_check.append(args)
        if when == "port check" and len(port_check) == 1:
            move()
        return args[2]["tcp_proxy"]["port"] != 4999

    with (
        patch("custom_components.meshtastic.config_flow.validate_tcp_proxy_port", port_is_free),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": [first_node, old]})
        flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
        free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "port": 5000}}
        selection = {"nodes": [str(GATEWAY_NUM), str(old["id"])]}
        if when == "port in use":
            await options.async_configure(flow_id, {**selection, **SECTIONS})
        elif when == "add another node":
            await options.async_configure(flow_id, {**selection, **SECTIONS, "add_another_node": True})
        if when != "port check":
            move()

        result = await options.async_configure(flow_id, {**selection, **free})

        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "nodes_changed"}
        values = shown(result)
        assert values == {"nodes": [str(GATEWAY_NUM), str(PEER_NUM)], **free}
        assert gateway.options["nodes"] == [first_node, moved]

        result = await options.async_configure(flow_id, values)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert gateway.options == {**free, "nodes": [first_node, moved]}


async def test_overlapping_submissions_save_the_one_that_was_checked(
    hass: HomeAssistant, gateway: MockConfigEntry
) -> None:
    options = hass.config_entries.options
    flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
    checked = asyncio.Event()

    async def only_port_4999_is_free(_hass: HomeAssistant, _entry: MockConfigEntry, data: dict[str, Any]) -> bool:
        if data["tcp_proxy"]["port"] != 4999:
            return False
        await checked.wait()
        return True

    with (
        patch("custom_components.meshtastic.config_flow.validate_tcp_proxy_port", only_port_4999_is_free),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        free = {"nodes": [str(GATEWAY_NUM)], **SECTIONS}
        first = hass.async_create_task(options.async_configure(flow_id, free))
        await asyncio.sleep(0)
        proxy = {**SECTIONS["tcp_proxy"], "port": 5000}
        second = await options.async_configure(flow_id, {**free, "nodes": [], "tcp_proxy": proxy})
        assert second["errors"]["tcp_proxy"] == "port_in_use"
        assert shown(second) == {**SECTIONS, "nodes": [], "tcp_proxy": proxy}

        checked.set()
        assert (await first)["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()

    assert gateway.options["tcp_proxy"] == SECTIONS["tcp_proxy"]
    assert [node["id"] for node in gateway.options["nodes"]] == [GATEWAY_NUM]
