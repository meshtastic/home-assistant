# SPDX-FileCopyrightText: 2026 Yevhen Fastiuk
#
# SPDX-License-Identifier: MIT

"""The TCP proxy's password: what a client can do before and after it sends it, and how it is stored."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType

from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, mesh_pb2, portnums_pb2
from custom_components.meshtastic.config_flow import _PASSWORD_UNCHANGED, ConfigFlow
from custom_components.meshtastic.diagnostics import async_get_config_entry_diagnostics
from custom_components.meshtastic.meshtastic_tcp import auth, server

from .conftest import GATEWAY_NUM, make_entry
from .test_options_form import SECTIONS, gateway  # noqa: F401
from .test_tcp_proxy import FakeInterface, FakeServer, FakeWriter, client, node_info, send, wait_until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant
    from pytest_homeassistant.common import MockConfigEntry

PASSWORD = "correct horse"
State = mesh_pb2.LockdownStatus.State


class Interface(FakeInterface):
    node: mesh_pb2.MyNodeInfo | None = mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM, device_id=b"secret id")

    def connected_node_info(self) -> mesh_pb2.MyNodeInfo | None:
        return self.node


@pytest.fixture
async def proxy(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[server.MeshtasticTcpProxy]:
    async def fake_start_server(*_args: object, **_kwargs: object) -> FakeServer:
        return FakeServer()

    monkeypatch.setattr(server.asyncio, "start_server", fake_start_server)
    monkeypatch.setattr(server, "_CONFIG_REPEAT_GRACE_S", 0.05)
    instance = server.MeshtasticTcpProxy(Interface(), password=PASSWORD)
    await instance.start()
    await asyncio.sleep(0)
    yield instance
    await instance.stop()


def lockdown(**fields: Any) -> mesh_pb2.ToRadio:
    admin = admin_pb2.AdminMessage(lockdown_auth=admin_pb2.LockdownAuth(**fields))
    data = mesh_pb2.Data(portnum=portnums_pb2.PortNum.ADMIN_APP, payload=admin.SerializeToString())
    return mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(to=GATEWAY_NUM, decoded=data))


def text(payload: bytes) -> mesh_pb2.ToRadio:
    data = mesh_pb2.Data(portnum=portnums_pb2.PortNum.TEXT_MESSAGE_APP, payload=payload)
    return mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(to=1, decoded=data))


def states(writer: FakeWriter) -> list[int]:
    return [p.lockdown_status.state for p in writer.received() if p.HasField("lockdown_status")]


def sent(proxy: server.MeshtasticTcpProxy) -> list[mesh_pb2.ToRadio]:
    return proxy._interface._connection.sent


async def test_a_locked_client_reads_and_sends_nothing(proxy: server.MeshtasticTcpProxy) -> None:
    reader, writer = client()
    handler = asyncio.create_task(proxy._handle_client(reader, writer))
    send(reader, text(b"early"))
    send(reader, mesh_pb2.ToRadio(heartbeat=mesh_pb2.Heartbeat(nonce=1)))
    send(reader, mesh_pb2.ToRadio(want_config_id=69420))
    proxy._interface.packets.put_nowait(node_info(1))
    send(reader, lockdown(passphrase=b"wrong"))
    await wait_until(lambda: len(states(writer)) == 2)
    await asyncio.sleep(0.1)  # past the grace, so a held request would have been handed on

    received = writer.received()
    assert [p.WhichOneof("payload_variant") for p in received] == [
        "queueStatus",
        "my_info",
        "lockdown_status",
        "lockdown_status",
    ]
    # the node number is all the apps need to address the password
    assert received[1].my_info == mesh_pb2.MyNodeInfo(my_node_num=GATEWAY_NUM)
    assert states(writer) == [State.LOCKED, State.UNLOCK_FAILED]
    assert sent(proxy) == []
    reader.feed_eof()
    await handler


@pytest.mark.parametrize("repeats", [False, True], ids=["waits like iOS", "asks again like Android"])
async def test_the_password_lets_a_client_in(proxy: server.MeshtasticTcpProxy, repeats: bool) -> None:  # noqa: FBT001
    reader, writer = client()
    handler = asyncio.create_task(proxy._handle_client(reader, writer))
    request = mesh_pb2.ToRadio(want_config_id=69420)
    send(reader, request)
    send(reader, lockdown(passphrase=PASSWORD.encode()))
    await wait_until(lambda: State.UNLOCKED in states(writer))
    if repeats:
        send(reader, request)
    await wait_until(lambda: bool(sent(proxy)))
    await asyncio.sleep(0.1)
    # the configuration is asked for once either way
    assert sent(proxy) == [request]

    send(reader, text(b"hello"))
    await wait_until(lambda: len(sent(proxy)) == 2)
    proxy._interface.packets.put_nowait(node_info(7))
    await wait_until(lambda: writer.received()[-1].node_info.num == 7)
    reader.feed_eof()
    await handler


async def test_a_frame_split_across_the_grace_arrives_whole(proxy: server.MeshtasticTcpProxy) -> None:
    reader, writer = client()
    handler = asyncio.create_task(proxy._handle_client(reader, writer))
    send(reader, mesh_pb2.ToRadio(want_config_id=69420))
    send(reader, lockdown(passphrase=PASSWORD.encode()))
    frame = server.StreamingClientTransport.build_frame(text(b"split").SerializeToString())
    reader.feed_data(frame[:6])
    await wait_until(lambda: len(sent(proxy)) == 1)
    reader.feed_data(frame[6:])
    await wait_until(lambda: len(sent(proxy)) == 2)
    assert sent(proxy)[1] == text(b"split")
    reader.feed_eof()
    await handler


async def test_lockdown_messages_stay_between_client_and_proxy(proxy: server.MeshtasticTcpProxy) -> None:
    reader, writer = client()
    handler = asyncio.create_task(proxy._handle_client(reader, writer))
    send(reader, lockdown(passphrase=PASSWORD.encode()))
    await wait_until(lambda: states(writer) == [State.UNLOCKED])

    # DISABLED from the radio would make the apps forget the proxy's password
    proxy._interface.packets.put_nowait(auth.lockdown_status(State.DISABLED))
    proxy._interface.packets.put_nowait(node_info(7))
    await wait_until(lambda: writer.received()[-1].node_info.num == 7)
    assert states(writer) == [State.UNLOCKED]

    send(reader, lockdown(passphrase=PASSWORD.encode(), disable=True))
    await wait_until(lambda: states(writer) == [State.UNLOCKED, State.UNLOCK_FAILED])
    send(reader, lockdown(lock_now=True))
    async with asyncio.timeout(2):
        await handler
    assert writer.closing
    assert sent(proxy) == []


async def test_waiting_clients_are_limited_and_time_out(
    proxy: server.MeshtasticTcpProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_AUTH_TIMEOUT_S", 0.2)
    waiting = [client() for _ in range(auth._MAX_LOCKED_PER_ADDRESS)]
    handlers = [asyncio.create_task(proxy._handle_client(*pair)) for pair in waiting]
    await asyncio.sleep(0.01)
    refused = client()
    async with asyncio.timeout(0.15):
        await proxy._handle_client(*refused)
    assert refused[1].closing
    async with asyncio.timeout(2):
        await asyncio.gather(*handlers)
    assert all(writer.closing for _, writer in waiting)
    assert proxy._gate._locked == []


async def test_client_is_dropped_while_the_node_is_unknown(proxy: server.MeshtasticTcpProxy) -> None:
    proxy._interface.node = None
    reader, writer = client()
    send(reader, mesh_pb2.ToRadio(want_config_id=1))
    async with asyncio.timeout(2):
        await proxy._handle_client(reader, writer)
    assert writer.received() == []


async def test_the_password_is_never_logged(proxy: server.MeshtasticTcpProxy, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    reader, writer = client()
    handler = asyncio.create_task(proxy._handle_client(reader, writer))
    send(reader, lockdown(passphrase=b"mistyped-word"))
    reader.feed_data(server.StreamingClientTransport.build_frame(b"\x0a\xff" + PASSWORD.encode()))  # malformed
    send(reader, lockdown(passphrase=PASSWORD.encode()))
    send(reader, lockdown(passphrase=PASSWORD.encode()))
    await wait_until(lambda: len(states(writer)) == 3)
    reader.feed_eof()
    await handler
    assert "sent a wrong password" in caplog.text
    assert PASSWORD not in caplog.text
    assert "mistyped-word" not in caplog.text


async def test_without_a_password_lockdown_messages_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.asyncio, "start_server", AsyncMock(return_value=FakeServer()))
    async with server.MeshtasticTcpProxy(Interface()) as proxy:
        await asyncio.sleep(0)
        reader, writer = client()
        handler = asyncio.create_task(proxy._handle_client(reader, writer))
        send(reader, lockdown(passphrase=b"the radio's own"))
        await wait_until(lambda: sent(proxy) == [lockdown(passphrase=b"the radio's own")])
        proxy._interface.packets.put_nowait(auth.lockdown_status(State.UNLOCKED))
        await wait_until(lambda: states(writer) == [State.UNLOCKED])
        reader.feed_eof()
        await handler


def test_guessing_gets_slower() -> None:
    now = 1000.0
    gate = auth.PasswordGate(PASSWORD, clock=lambda: now)
    wrong = admin_pb2.LockdownAuth(passphrase=b"wrong")
    right = admin_pb2.LockdownAuth(passphrase=PASSWORD.encode())

    assert [gate.check("a", wrong).lockdown_status.backoff_seconds for _ in range(3)] == [0, 0, 5]
    # not even the right one is looked at before the wait is over
    assert gate.check("a", right).lockdown_status.state == State.UNLOCK_FAILED
    assert gate.check("b", right).lockdown_status.state == State.UNLOCKED
    now += 6
    assert gate.check("a", wrong).lockdown_status.backoff_seconds == 10
    for _ in range(10):
        now += 301
        backoff = gate.check("a", wrong).lockdown_status.backoff_seconds
    assert backoff == 300
    now += 301
    assert gate.check("a", right).lockdown_status.state == State.UNLOCKED
    assert gate.check("a", wrong).lockdown_status.backoff_seconds == 0


def test_tracked_addresses_are_bounded() -> None:
    gate = auth.PasswordGate(PASSWORD)
    for n in range(auth._MAX_TRACKED_ADDRESSES + 10):
        gate.check(str(n), admin_pb2.LockdownAuth(passphrase=b"wrong"))
    assert len(gate._failures) == auth._MAX_TRACKED_ADDRESSES


def test_other_addresses_do_not_end_a_wait() -> None:
    now = 1000.0
    gate = auth.PasswordGate(PASSWORD, clock=lambda: now)
    wrong = admin_pb2.LockdownAuth(passphrase=b"wrong")
    for _ in range(4):
        now += 6
        gate.check("a", wrong)
    for n in range(auth._MAX_TRACKED_ADDRESSES + 10):
        gate.check(str(n), wrong)
    right = admin_pb2.LockdownAuth(passphrase=PASSWORD.encode())
    assert gate.check("a", right).lockdown_status.state == State.UNLOCK_FAILED


def test_no_wait_is_cut_short_while_every_tracked_address_waits() -> None:
    now = 1000.0
    gate = auth.PasswordGate(PASSWORD, clock=lambda: now)
    wrong = admin_pb2.LockdownAuth(passphrase=b"wrong")
    right = admin_pb2.LockdownAuth(passphrase=PASSWORD.encode())
    for n in range(auth._MAX_TRACKED_ADDRESSES):
        for _ in range(3):
            gate.check(str(n), wrong)
    waiting = dict(gate._failures)

    # the others share one wait, so changing the address does not help
    assert gate.check("new", wrong).lockdown_status.backoff_seconds == 5
    assert gate.check("newer", right).lockdown_status.state == State.UNLOCK_FAILED
    assert gate._failures == waiting
    now += 4
    assert gate.check("0", right).lockdown_status.state == State.UNLOCK_FAILED

    now += 2
    assert gate.check("newer", right).lockdown_status.state == State.UNLOCKED
    # tracked again as soon as a wait is over
    assert [gate.check("new", wrong).lockdown_status.backoff_seconds for _ in range(3)] == [0, 0, 5]
    assert len(gate._failures) <= auth._MAX_TRACKED_ADDRESSES


async def test_the_form_keeps_changes_and_clears_the_password(
    hass: HomeAssistant,
    gateway: MockConfigEntry,  # noqa: F811
) -> None:
    async def submit(password: str | None) -> Any:
        flow = await hass.config_entries.options.async_init(gateway.entry_id)
        shown.append(suggested(flow))
        proxy = SECTIONS["tcp_proxy"] | ({} if password is None else {"password": password})
        values = {"nodes": [str(GATEWAY_NUM)], **SECTIONS, "tcp_proxy": proxy}
        return await hass.config_entries.options.async_configure(flow["flow_id"], values)

    def suggested(result: Any) -> str:
        section = {str(key): value for key, value in result["data_schema"].schema.items()}["tcp_proxy"]
        (key,) = [key for key in section.schema.schema if key == "password"]
        return key.description["suggested_value"]

    shown: list[str] = []
    with (
        patch("custom_components.meshtastic.config_flow._is_local_port_in_use", return_value=False),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        for password in ("short", "x" * 33, "п" * 17):
            result = await submit(password)
            assert result["type"] is FlowResultType.FORM
            assert result["errors"]["tcp_proxy"] == "password_length"
        assert (await submit(PASSWORD))["type"] is FlowResultType.CREATE_ENTRY
        assert gateway.options["tcp_proxy"]["password"] == PASSWORD
        await submit(_PASSWORD_UNCHANGED)
        assert gateway.options["tcp_proxy"]["password"] == PASSWORD
        await submit(None)
        assert "password" not in gateway.options["tcp_proxy"]
    assert shown == ["", "", "", "", _PASSWORD_UNCHANGED, _PASSWORD_UNCHANGED]


class OptionsForm:
    """One open options form, next to which another one can save."""

    def __init__(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        self.hass, self.entry = hass, entry

    async def open(self) -> OptionsForm:
        self.flow_id = (await self.hass.config_entries.options.async_init(self.entry.entry_id))["flow_id"]
        return self

    async def submit(self, password: str | None, port: int = 4999) -> Any:
        proxy = {**SECTIONS["tcp_proxy"], "port": port} | ({} if password is None else {"password": password})
        values = {"nodes": [str(GATEWAY_NUM)], **SECTIONS, "tcp_proxy": proxy}
        return await self.hass.config_entries.options.async_configure(self.flow_id, values)

    def save_elsewhere(self, password: str | None) -> None:
        proxy = SECTIONS["tcp_proxy"] | ({} if password is None else {"password": password})
        self.hass.config_entries.async_update_entry(self.entry, options={**self.entry.options, "tcp_proxy": proxy})

    @property
    def saved(self) -> str | None:
        return self.entry.options["tcp_proxy"].get("password")


BUSY_PORT = 5001


@pytest.fixture
async def form(hass: HomeAssistant, gateway: MockConfigEntry) -> AsyncIterator[OptionsForm]:  # noqa: F811
    with (
        patch("custom_components.meshtastic.config_flow._is_local_port_in_use", lambda port: port == BUSY_PORT),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        yield OptionsForm(hass, gateway)


async def test_the_placeholder_without_a_password_is_an_error(form: OptionsForm) -> None:
    await form.open()
    result = await form.submit(_PASSWORD_UNCHANGED)
    assert result["errors"] == {"base": "option_invalid", "tcp_proxy": "password_missing"}
    assert "tcp_proxy" not in form.entry.options
    assert (await form.submit(PASSWORD))["type"] is FlowResultType.CREATE_ENTRY
    assert form.saved == PASSWORD


async def test_the_placeholder_is_an_error_when_adding_a_gateway(hass: HomeAssistant) -> None:
    flow = ConfigFlow()
    flow.hass = hass
    flow.context = {"source": SOURCE_USER}
    with patch("custom_components.meshtastic.config_flow._is_local_port_in_use", return_value=False):
        result = await flow.async_step_tcp_proxy({**SECTIONS["tcp_proxy"], "password": _PASSWORD_UNCHANGED})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"password": "password_missing"}


@pytest.mark.parametrize("rejected_first", [False, True])
async def test_an_unchanged_field_keeps_the_password_saved_now(form: OptionsForm, *, rejected_first: bool) -> None:
    form.save_elsewhere(PASSWORD)
    await form.open()
    if rejected_first:
        assert (await form.submit(_PASSWORD_UNCHANGED, BUSY_PORT))["errors"]["tcp_proxy"] == "port_in_use"
    form.save_elsewhere("changed elsewhere")
    assert (await form.submit(_PASSWORD_UNCHANGED))["type"] is FlowResultType.CREATE_ENTRY
    assert form.saved == "changed elsewhere"


@pytest.mark.parametrize("rejected_first", [False, True])
async def test_a_password_removed_elsewhere_is_not_restored(form: OptionsForm, *, rejected_first: bool) -> None:
    form.save_elsewhere(PASSWORD)
    await form.open()
    if rejected_first:
        await form.submit(_PASSWORD_UNCHANGED, BUSY_PORT)
    form.save_elsewhere(None)
    assert (await form.submit(_PASSWORD_UNCHANGED))["errors"]["tcp_proxy"] == "password_missing"
    assert (await form.submit(None))["type"] is FlowResultType.CREATE_ENTRY
    assert form.saved is None


async def test_a_password_set_elsewhere_is_not_dropped_unasked(form: OptionsForm) -> None:
    await form.open()
    form.save_elsewhere(PASSWORD)
    assert (await form.submit(None))["errors"]["tcp_proxy"] == "password_changed"
    assert (await form.submit(_PASSWORD_UNCHANGED))["type"] is FlowResultType.CREATE_ENTRY
    assert form.saved == PASSWORD


async def test_a_typed_password_survives_a_rejected_submit(form: OptionsForm) -> None:
    form.save_elsewhere(PASSWORD)
    await form.open()
    assert (await form.submit("typed in here", BUSY_PORT))["errors"]["tcp_proxy"] == "port_in_use"
    form.save_elsewhere("changed elsewhere")
    assert (await form.submit(_PASSWORD_UNCHANGED))["type"] is FlowResultType.CREATE_ENTRY
    assert form.saved == "typed in here"


async def test_a_cleared_password_stays_cleared_after_a_rejected_submit(form: OptionsForm) -> None:
    form.save_elsewhere(PASSWORD)
    await form.open()
    assert (await form.submit(None, BUSY_PORT))["errors"]["tcp_proxy"] == "port_in_use"
    assert (await form.submit(None))["type"] is FlowResultType.CREATE_ENTRY
    assert form.saved is None


async def test_diagnostics_only_say_that_a_password_is_set(hass: HomeAssistant) -> None:
    entry = make_entry({"tcp_proxy": {"enable": True, "port": 4403, "password": PASSWORD}})
    entry.add_to_hass(hass)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["tcp_proxy"]["password_set"] is True
    assert PASSWORD not in json.dumps(diagnostics, default=str)
