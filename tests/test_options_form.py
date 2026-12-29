# SPDX-FileCopyrightText: 2026 Meshtastic Home Assistant contributors
#
# SPDX-License-Identifier: MIT

"""The options form keeps what was entered when it is shown again."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.data_entry_flow import FlowResultType

from .conftest import GATEWAY_NUM, PEER_KEY, PEER_NUM, make_entry, make_node

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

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
    values = {
        name: {str(key): key.default() for key in form[name][1].schema.schema if key != "password"} for name in SECTIONS
    }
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
        collapsed = {str(k): v.options["collapsed"] for k, v in result["data_schema"].schema.items() if k in SECTIONS}
        assert collapsed == {"notify_platform": True, "web_client": True, "tcp_proxy": False, "chat": True}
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


@pytest.mark.parametrize("picked", ["with add another node", "with the last submission"])
async def test_picked_and_removed_nodes_survive_a_change_of_the_saved_ones(
    hass: HomeAssistant, gateway: MockConfigEntry, picked: str
) -> None:
    options = hass.config_entries.options
    gateway_node = gateway.options["nodes"][0]
    old, moved, removed = ({"id": num, "name": str(num)} for num in (0x0BADCAFE, 0x0BADF00D, 0x0DEFACED))
    free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "enable": False}}

    def save(*nodes: dict[str, Any]) -> None:
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": list(nodes)})

    with patch.object(hass.config_entries, "async_reload", AsyncMock()):
        save(gateway_node, old, removed)
        flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
        submission = {"nodes": [str(GATEWAY_NUM), str(old["id"])], "node": str(PEER_NUM), **free}
        if picked == "with add another node":
            values = shown(await options.async_configure(flow_id, {**submission, "add_another_node": True}))
            submission = {**values, **free}
        save(gateway_node, moved, removed)

        result = await options.async_configure(flow_id, submission)

        assert result["errors"] == {"base": "nodes_changed"}
        values = shown(result)
        assert values["nodes"] == [str(GATEWAY_NUM), str(moved["id"]), str(PEER_NUM)]

        result = await options.async_configure(flow_id, values)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [node["id"] for node in gateway.options["nodes"]] == [GATEWAY_NUM, moved["id"], PEER_NUM]


@pytest.mark.parametrize("removed_in", ["an earlier step", "the last submission"])
async def test_a_removed_node_stays_removed_when_its_number_changes(
    hass: HomeAssistant, gateway: MockConfigEntry, removed_in: str
) -> None:
    options = hass.config_entries.options
    gateway_node = gateway.options["nodes"][0]
    removed = {"id": 0x0BADCAFE, "name": "removed", "public_key": "cmVtb3ZlZA=="}
    free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "enable": False}}

    def save(*nodes: dict[str, Any]) -> None:
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": list(nodes)})

    with patch.object(hass.config_entries, "async_reload", AsyncMock()):
        save(gateway_node, removed)
        flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
        if removed_in == "an earlier step":
            await options.async_configure(flow_id, {"nodes": [str(GATEWAY_NUM)], **free, "add_another_node": True})
        save(gateway_node, {**removed, "id": 0x0BADF00D})

        result = await options.async_configure(flow_id, {"nodes": [str(GATEWAY_NUM)], **free})

    assert result["errors"] == {"base": "nodes_changed"}
    assert shown(result)["nodes"] == [str(GATEWAY_NUM)]


@pytest.mark.parametrize("another", [{"add_another_node": True}, {}], ids=["add another node", "submit"])
async def test_a_picked_node_the_radio_no_longer_has_is_not_saved(
    hass: HomeAssistant, gateway: MockConfigEntry, another: dict[str, bool]
) -> None:
    options = hass.config_entries.options
    flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
    client = gateway.runtime_data.client
    without_peer = {GATEWAY_NUM: (await client.async_get_all_nodes())[GATEWAY_NUM]}
    free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "enable": False}}

    with patch.object(client, "async_get_all_nodes", AsyncMock(return_value=without_peer)):
        result = await options.async_configure(
            flow_id, {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), **free, **another}
        )

    assert result["errors"] == {"base": "invalid_node"}
    assert shown(result) == {"nodes": [str(GATEWAY_NUM)], **free}
    assert [node["id"] for node in gateway.options["nodes"]] == [GATEWAY_NUM]


@pytest.mark.parametrize("gone", ["forgotten", "replaced"])
@pytest.mark.parametrize("retry", ["port in use", "add another node"])
async def test_a_node_picked_earlier_that_the_radio_no_longer_has_is_not_saved(
    hass: HomeAssistant, gateway: MockConfigEntry, retry: str, gone: str
) -> None:
    options = hass.config_entries.options
    client = gateway.runtime_data.client
    before = await client.async_get_all_nodes()
    after = {GATEWAY_NUM: before[GATEWAY_NUM]}
    if gone == "replaced":
        after[PEER_NUM] = make_node(PEER_NUM, "Other", "b3RoZXI=")
    first = {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), **SECTIONS}
    if retry == "add another node":
        first["add_another_node"] = True
    free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "port": 5000}}

    with (
        patch("custom_components.meshtastic.config_flow._is_local_port_in_use", lambda port: port == 4999),
        patch.object(client, "async_get_all_nodes", AsyncMock(return_value=before)) as radio,
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
        values = shown(await options.async_configure(flow_id, first))
        assert values["nodes"] == [str(GATEWAY_NUM), str(PEER_NUM)]
        radio.return_value = after

        result = await options.async_configure(flow_id, {**values, **free})

        assert result["errors"] == {"base": "invalid_node"}
        values = shown(result)
        assert values == {"nodes": [str(GATEWAY_NUM)], **free}

        result = await options.async_configure(flow_id, values)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [node["id"] for node in gateway.options["nodes"]] == [GATEWAY_NUM]


@pytest.mark.parametrize("still_listed", [True, False], ids=["old number listed", "old number gone"])
@pytest.mark.parametrize("selected", [True, False], ids=["still selected", "removed again"])
async def test_a_picked_node_saved_elsewhere_under_a_new_number_is_not_added_twice(
    hass: HomeAssistant, gateway: MockConfigEntry, *, selected: bool, still_listed: bool
) -> None:
    options = hass.config_entries.options
    client = gateway.runtime_data.client
    before = await client.async_get_all_nodes()
    moved = {"id": 0x0BADF00D, "name": "Peer", "public_key": PEER_KEY}
    after = {**before, moved["id"]: make_node(moved["id"], "Peer", PEER_KEY)}
    if not still_listed:
        del after[PEER_NUM]
    free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "enable": False}}

    with (
        patch.object(client, "async_get_all_nodes", AsyncMock(return_value=before)) as radio,
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
        values = shown(
            await options.async_configure(
                flow_id, {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), "add_another_node": True, **free}
            )
        )
        if not selected:
            values["nodes"].remove(str(PEER_NUM))
        radio.return_value = after
        saved = [gateway.options["nodes"][0], moved]
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": saved})

        result = await options.async_configure(flow_id, values)

        assert result["errors"] == {"base": "nodes_changed"}
        values = shown(result)
        assert values["nodes"] == [str(GATEWAY_NUM), str(moved["id"])][: 2 if selected else 1]

        result = await options.async_configure(flow_id, values)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert gateway.options["nodes"] == saved[: 2 if selected else 1]


async def test_a_selected_number_can_be_replaced_by_the_new_number_of_the_same_node(
    hass: HomeAssistant, gateway: MockConfigEntry
) -> None:
    options = hass.config_entries.options
    gateway_node = gateway.options["nodes"][0]
    old = {"id": 0x0BADCAFE, "name": "Peer", "public_key": PEER_KEY}
    free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "enable": False}}

    with patch.object(hass.config_entries, "async_reload", AsyncMock()):
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": [gateway_node, old]})
        flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
        result = await options.async_configure(
            flow_id, {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), "add_another_node": True, **free}
        )
        assert result["errors"] == {}
        result = await options.async_configure(flow_id, shown(result))
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [node["id"] for node in gateway.options["nodes"]] == [GATEWAY_NUM, PEER_NUM]


@pytest.fixture
async def replaced(hass: HomeAssistant, gateway: MockConfigEntry) -> AsyncIterator[ReplacedNode]:
    """Open the form on a selected node whose number another node has taken, and remove it."""
    client = gateway.runtime_data.client
    nodes = {**(await client.async_get_all_nodes()), 0x0BADCAFE: make_node(0x0BADCAFE, "Unselected")}
    with (
        patch.object(client, "async_get_all_nodes", AsyncMock(return_value=nodes)),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        replaced = ReplacedNode(hass, gateway, nodes)
        replaced.save(replaced.old)
        replaced.flow_id = (await hass.config_entries.options.async_init(gateway.entry_id))["flow_id"]
        await replaced.submit(add_another_node=True)
        yield replaced


class ReplacedNode:
    """An options form in which a selected node was removed."""

    old: ClassVar[dict[str, Any]] = {"id": PEER_NUM, "name": "Replaced", "public_key": "b3RoZXI="}
    new: ClassVar[dict[str, Any]] = {"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry, nodes: dict[int, dict[str, Any]]) -> None:
        self.hass, self.entry, self.nodes = hass, entry, nodes
        self.gateway_node = entry.options["nodes"][0]
        self.flow_id = ""

    def save(self, *nodes: dict[str, Any]) -> None:
        options = {**self.entry.options, "nodes": [self.gateway_node, *nodes]}
        self.hass.config_entries.async_update_entry(self.entry, options=options)

    async def submit(self, *selected: int, port: int = 5000, **fields: Any) -> Any:
        proxy = {**SECTIONS["tcp_proxy"], "port": port}
        submission = {"nodes": [str(num) for num in (GATEWAY_NUM, *selected)], **SECTIONS, "tcp_proxy": proxy, **fields}
        with patch("custom_components.meshtastic.config_flow._is_local_port_in_use", lambda port: port == 4999):
            result = await self.hass.config_entries.options.async_configure(self.flow_id, submission)
            await self.hass.async_block_till_done()
        return result

    @property
    def saved(self) -> list[dict[str, Any]]:
        assert self.entry.options["nodes"][0] == self.gateway_node
        return self.entry.options["nodes"][1:]


@pytest.mark.parametrize("submissions", [1, 2], ids=["saved at once", "shown again first"])
@pytest.mark.parametrize("key", [PEER_KEY, None], ids=["key", "no key"])
async def test_a_number_removed_and_picked_again_gets_the_identity_of_the_node_picked(
    replaced: ReplacedNode, key: str | None, submissions: int
) -> None:
    replaced.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", key)
    if submissions == 1:
        result = await replaced.submit(node=str(PEER_NUM))
    else:
        await replaced.submit(node=str(PEER_NUM), port=4999)
        result = await replaced.submit(PEER_NUM)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert replaced.saved == [{"id": PEER_NUM, "name": "Peer"} | ({"public_key": key} if key else {})]


@pytest.mark.parametrize("change", ["moved", "removed"])
@pytest.mark.parametrize("picked", ["in an earlier step", "in the last submission"])
async def test_a_number_picked_again_stays_when_its_old_node_moves_or_goes(
    replaced: ReplacedNode, picked: str, change: str
) -> None:
    moved = [{**replaced.old, "id": 0x0BADF00D}] if change == "moved" else []
    if picked == "in an earlier step":
        await replaced.submit(node=str(PEER_NUM), port=4999)
        replaced.save(*moved)
        result = await replaced.submit(PEER_NUM)
    else:
        replaced.save(*moved)
        result = await replaced.submit(node=str(PEER_NUM))

    assert result["errors"] == {"base": "nodes_changed"}
    assert shown(result)["nodes"] == [str(GATEWAY_NUM), str(PEER_NUM)]

    result = await replaced.submit(PEER_NUM)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert replaced.saved == [replaced.new]


async def test_a_node_picked_again_stays_selected_when_it_moves(replaced: ReplacedNode) -> None:
    replaced.nodes[PEER_NUM] = make_node(PEER_NUM, "Peer", replaced.old["public_key"])
    await replaced.submit(node=str(PEER_NUM), port=4999)
    moved = {**replaced.old, "id": 0x0BADF00D}
    replaced.nodes[moved["id"]] = {**replaced.nodes.pop(PEER_NUM), "num": moved["id"]}
    replaced.save(moved)

    result = await replaced.submit(PEER_NUM)

    assert result["errors"] == {"base": "nodes_changed"}
    assert shown(result)["nodes"] == [str(GATEWAY_NUM), str(moved["id"])]
    assert (await replaced.submit(moved["id"]))["type"] is FlowResultType.CREATE_ENTRY
    assert replaced.saved == [moved]


@pytest.mark.parametrize("gone", ["forgotten", "replaced"])
async def test_a_number_picked_again_that_the_radio_no_longer_has_is_not_saved(
    replaced: ReplacedNode, gone: str
) -> None:
    await replaced.submit(node=str(PEER_NUM), port=4999)
    del replaced.nodes[PEER_NUM]
    if gone == "replaced":
        replaced.nodes[PEER_NUM] = make_node(PEER_NUM, "Third", "dGhpcmQ=")

    result = await replaced.submit(PEER_NUM)

    assert result["errors"] == {"base": "invalid_node"}
    assert shown(result)["nodes"] == [str(GATEWAY_NUM)]
    assert (await replaced.submit())["type"] is FlowResultType.CREATE_ENTRY
    assert replaced.saved == []


@pytest.mark.parametrize("forgotten", [True, False], ids=["forgotten", "listed"])
async def test_a_picked_node_that_another_form_saved_is_kept_as_saved(
    hass: HomeAssistant, gateway: MockConfigEntry, *, forgotten: bool
) -> None:
    options = hass.config_entries.options
    client = gateway.runtime_data.client
    nodes = {**(await client.async_get_all_nodes()), PEER_NUM: make_node(PEER_NUM, "Peer")}
    saved = [gateway.options["nodes"][0], {"id": PEER_NUM, "name": "Peer", "public_key": PEER_KEY}]
    free = {**SECTIONS, "tcp_proxy": {**SECTIONS["tcp_proxy"], "enable": False}}

    with (
        patch.object(client, "async_get_all_nodes", AsyncMock(return_value=nodes)),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
        picked = {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), "add_another_node": True, **free}
        values = shown(await options.async_configure(flow_id, picked))
        hass.config_entries.async_update_entry(gateway, options={**gateway.options, "nodes": saved})
        if forgotten:
            del nodes[PEER_NUM]

        result = await options.async_configure(flow_id, values)

        assert result["errors"] == {"base": "nodes_changed"}
        values = shown(result)
        assert values["nodes"] == [str(GATEWAY_NUM), str(PEER_NUM)]

        result = await options.async_configure(flow_id, values)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert gateway.options["nodes"] == saved


async def test_a_picked_node_the_radio_forgets_during_the_port_check_is_saved(
    hass: HomeAssistant, gateway: MockConfigEntry
) -> None:
    options = hass.config_entries.options
    flow_id = (await options.async_init(gateway.entry_id))["flow_id"]
    client = gateway.runtime_data.client
    nodes = await client.async_get_all_nodes()
    without_peer = {GATEWAY_NUM: nodes[GATEWAY_NUM]}

    async def port_is_free(*_args: Any) -> bool:
        client.async_get_all_nodes.return_value = without_peer
        await options.async_configure(flow_id)
        return True

    with (
        patch.object(
            client,
            "async_get_all_nodes",
            AsyncMock(return_value=nodes),
        ),
        patch("custom_components.meshtastic.config_flow.validate_tcp_proxy_port", port_is_free),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        result = await options.async_configure(
            flow_id, {"nodes": [str(GATEWAY_NUM)], "node": str(PEER_NUM), **SECTIONS}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [node["id"] for node in gateway.options["nodes"]] == [GATEWAY_NUM, PEER_NUM]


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
