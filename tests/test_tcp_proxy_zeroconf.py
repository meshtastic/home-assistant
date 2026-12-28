# SPDX-FileCopyrightText: 2026 Kris Rice
#
# SPDX-License-Identifier: MIT

"""The TCP proxy advertises itself over zeroconf like a radio (#128)."""

import asyncio
import hashlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components import meshtastic as meshtastic_package
from custom_components.meshtastic import async_remove_entry, async_unload_entry, meshtastic_tcp
from custom_components.meshtastic.config_flow import ConfigFlow
from custom_components.meshtastic.meshtastic_tcp.server import MeshtasticTcpProxy


class FakeEntry:
    def __init__(
        self,
        entry_id: str,
        gateway_node: dict[str, Any],
        *,
        enable: bool = True,
        port: int = 4403,
        advertise: bool | None = True,
    ) -> None:
        self.entry_id = entry_id
        tcp_proxy: dict[str, Any] = {"enable": enable, "port": port}
        if advertise is not None:
            tcp_proxy["advertise_zeroconf"] = advertise
        self.options = {"tcp_proxy": tcp_proxy}
        self.runtime_data = SimpleNamespace(
            client=SimpleNamespace(_interface=object()),
            gateway_node=gateway_node,
        )


@pytest.fixture
def fake_proxy(monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, AsyncMock]:
    """Stub the proxy server and Home Assistant's zeroconf/network helpers."""
    server = MagicMock()
    server.start = AsyncMock()
    server.stop = AsyncMock()
    monkeypatch.setattr(meshtastic_tcp, "MeshtasticTcpProxy", MagicMock(return_value=server))

    aiozc = MagicMock()

    async def _announced() -> None:
        return None

    # zeroconf 0.154 register/unregister return the announcement task
    aiozc.async_register_service = AsyncMock(side_effect=lambda *_a, **_k: _announced())
    aiozc.async_unregister_service = AsyncMock(side_effect=lambda *_a, **_k: _announced())
    monkeypatch.setattr(meshtastic_tcp.zeroconf, "async_get_async_instance", AsyncMock(return_value=aiozc))
    monkeypatch.setattr(
        meshtastic_tcp.network,
        "async_get_announce_addresses",
        AsyncMock(return_value=["192.168.1.10"]),
    )
    meshtastic_tcp._servers.clear()
    meshtastic_tcp._advertisements.clear()
    meshtastic_tcp._failed_proxies.clear()
    meshtastic_tcp._announcements.clear()
    return server, aiozc


def _node(num: int, short: str) -> dict[str, Any]:
    return {"num": num, "user": {"id": f"!{num:08x}", "shortName": short, "longName": f"Node {short}"}}


async def test_proxy_advertised_on_setup_and_withdrawn_on_unload(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(0xA2E9E984, "DUBM"), port=4404)

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]

    aiozc.async_register_service.assert_awaited_once()
    info = aiozc.async_register_service.await_args.args[0]
    assert info.type == "_meshtastic._tcp.local."
    assert info.name == "Meshtastic Proxy DUBM (!a2e9e984)._meshtastic._tcp.local."
    assert info.port == 4404
    assert info.parsed_addresses() == ["192.168.1.10"]
    # apps display shortname + id, so the shortname carries the proxy
    # marker or the proxy and the radio both read DUBM_e984; the id
    # itself stays the gateway's
    assert info.properties == {b"ha_proxy": b"1", b"id": b"!a2e9e984", b"shortname": b"HA Proxy DUBM"}
    digest = hashlib.sha256(b"entry1").hexdigest()[:32]
    assert info.server == f"meshtastic-proxy-{digest}.local."
    assert "entry1" not in info.server
    assert b"entry1" not in b" ".join(info.properties.values())

    assert await meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    aiozc.async_unregister_service.assert_awaited_once_with(info)


async def test_no_advertisement_when_proxy_disabled(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), enable=False)

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is False  # type: ignore[arg-type]
    aiozc.async_register_service.assert_not_awaited()


async def test_two_gateways_get_unique_instance_names(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    first = FakeEntry("entry1", _node(0x11111111, "SAME"))
    second = FakeEntry("entry2", _node(0x22222222, "SAME"), port=4404)

    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), first)  # type: ignore[arg-type]
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), second)  # type: ignore[arg-type]

    names = [call.args[0].name for call in aiozc.async_register_service.await_args_list]
    assert len(set(names)) == 2


async def test_zeroconf_failure_does_not_break_proxy(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    server, aiozc = fake_proxy
    aiozc.async_register_service.side_effect = RuntimeError("no zeroconf")
    entry = FakeEntry("entry1", _node(1, "AAAA"))

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    server.start.assert_awaited_once()
    # Unload still works with nothing advertised.
    assert await meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    aiozc.async_unregister_service.assert_not_awaited()


async def test_own_proxy_discovery_is_not_a_new_gateway() -> None:
    flow = ConfigFlow()
    discovery = SimpleNamespace(
        type="_meshtastic._tcp.local.",
        name="Meshtastic Proxy DUBM (!a2e9e984)._meshtastic._tcp.local.",
        properties={"ha_proxy": "1", "id": "!a2e9e984"},
    )

    result = await flow.async_step_zeroconf(discovery)  # type: ignore[arg-type]

    assert result["type"] == "abort"
    assert result["reason"] == "not_meshtastic_device"


async def test_listener_failure_withdraws_advertisement(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    hass = MagicMock()
    scheduled: list[Any] = []
    hass.async_create_task = MagicMock(side_effect=scheduled.append)

    assert await meshtastic_tcp.async_setup_tcp_proxy(hass, entry) is True  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]

    on_failure = meshtastic_tcp.MeshtasticTcpProxy.call_args.kwargs["on_failure"]  # type: ignore[attr-defined]
    on_failure()
    assert len(scheduled) == 1
    await scheduled[0]

    aiozc.async_unregister_service.assert_awaited_once_with(info)
    assert "entry1" not in meshtastic_tcp._advertisements


async def test_failed_withdrawal_keeps_handle_for_retry(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]

    aiozc.async_unregister_service.side_effect = RuntimeError("goodbye failed")
    # unload stays nonfatal and the server still stops
    assert await meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    assert meshtastic_tcp._advertisements["entry1"] is info

    async def _announced() -> None:
        return None

    aiozc.async_unregister_service.side_effect = lambda *_a, **_k: _announced()
    await meshtastic_tcp._async_withdraw_proxy(MagicMock(), "entry1")  # type: ignore[arg-type]
    assert "entry1" not in meshtastic_tcp._advertisements


async def test_setup_retries_leftover_record_before_advertising(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    first_info = aiozc.async_register_service.await_args.args[0]

    aiozc.async_unregister_service.side_effect = RuntimeError("goodbye failed")
    await meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]

    # reload while withdrawal still fails: no new record over the old handle
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    assert aiozc.async_register_service.await_count == 1
    assert meshtastic_tcp._advertisements["entry1"] is first_info


async def test_forwarding_failure_invokes_on_failure() -> None:
    class FailingInterface:
        async def from_radio_stream(self) -> Any:
            msg = "radio gone"
            raise RuntimeError(msg)
            yield  # pragma: no cover

    failures: list[bool] = []
    proxy = MeshtasticTcpProxy(FailingInterface(), on_failure=lambda: failures.append(True))  # type: ignore[arg-type]
    await proxy._forward_from_radio()
    assert failures == [True]


async def test_no_advertisement_by_default(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    """Existing installs (no advertise_zeroconf option) never advertise."""
    server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), advertise=None)

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    server.start.assert_awaited_once()
    aiozc.async_register_service.assert_not_awaited()


async def test_no_advertisement_when_toggle_off(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), advertise=False)

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    aiozc.async_register_service.assert_not_awaited()


async def test_toggling_advertising_off_withdraws_on_reload(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), advertise=True)
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]

    # Options change reloads the entry: unload withdraws, setup with the
    # toggle off does not re-register.
    entry.options["tcp_proxy"]["advertise_zeroconf"] = False
    assert await meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    aiozc.async_unregister_service.assert_awaited_once_with(info)
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    assert aiozc.async_register_service.await_count == 1


async def test_srv_target_hashes_entry_id(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    """
    SRV targets hash the entry id instead of broadcasting it.

    Entry ids are ULIDs: the first 8 chars are a timestamp prefix that
    repeats, so a prefix would collide between Home Assistant hosts
    proxying one gateway, and the full id is a stable internal
    identifier with no reason to be on the LAN. A hash keeps targets
    distinct without publishing the id in the target, the instance
    name, or the TXT records.
    """
    _server, aiozc = fake_proxy
    first_id = "01JABCDE" + "F" * 18
    second_id = "01JABCDE" + "G" * 18
    assert first_id[:8] == second_id[:8]

    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), FakeEntry(first_id, _node(1, "AAAA")))  # type: ignore[arg-type]
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), FakeEntry(second_id, _node(1, "AAAA"), port=4404))  # type: ignore[arg-type]

    infos = [call.args[0] for call in aiozc.async_register_service.await_args_list]
    assert [info.server for info in infos] == [
        f"meshtastic-proxy-{hashlib.sha256(first_id.encode()).hexdigest()[:32]}.local.",
        f"meshtastic-proxy-{hashlib.sha256(second_id.encode()).hexdigest()[:32]}.local.",
    ]
    for info, entry_id in zip(infos, [first_id, second_id], strict=True):
        assert entry_id.lower() not in info.server
        assert entry_id not in info.name
        assert entry_id.encode() not in b" ".join(info.properties.values())


async def test_unknown_gateway_identity_does_not_broadcast_entry_id(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """Without a known gateway, the fallback label must not leak the entry id."""
    _server, aiozc = fake_proxy
    entry = FakeEntry("01JABCDE" + "F" * 18, {})

    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]

    info = aiozc.async_register_service.await_args.args[0]
    assert entry.entry_id not in info.name
    assert entry.entry_id[:8] not in info.name
    assert entry.entry_id.lower() not in info.server
    assert info.properties == {b"ha_proxy": b"1"}


async def test_failure_during_registration_leaves_no_record(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    """
    Failure during registration leaves no discovery record.

    A terminal forwarding failure while registration is still awaiting
    zeroconf must not leave a record for the dead listener: the scheduled
    withdrawal runs before any handle is stored, so registration
    completing afterwards has to withdraw what it just published.
    """
    _server, aiozc = fake_proxy
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _announced() -> None:
        return None

    async def _register(*_a: Any, **_k: Any) -> Any:
        entered.set()
        await release.wait()
        return _announced()

    aiozc.async_register_service = AsyncMock(side_effect=_register)
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    hass = MagicMock()
    scheduled: list[asyncio.Task[Any]] = []
    hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(asyncio.create_task(coro)))

    setup = asyncio.create_task(meshtastic_tcp.async_setup_tcp_proxy(hass, entry))  # type: ignore[arg-type]
    await asyncio.wait_for(entered.wait(), timeout=5)
    info = aiozc.async_register_service.await_args.args[0]

    on_failure = meshtastic_tcp.MeshtasticTcpProxy.call_args.kwargs["on_failure"]  # type: ignore[attr-defined]
    on_failure()
    # the failure withdrawal runs while registration is still in flight
    await asyncio.gather(*scheduled)
    aiozc.async_unregister_service.assert_not_awaited()

    release.set()
    assert await asyncio.wait_for(setup, timeout=5) is True
    aiozc.async_unregister_service.assert_awaited_once_with(info)
    assert "entry1" not in meshtastic_tcp._advertisements


async def test_failure_before_registration_never_publishes(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    """
    Failure before registration never publishes.

    Failure while still gathering announce addresses: nothing is
    registered for the dead listener at all.
    """
    _server, aiozc = fake_proxy
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _addresses(_hass: Any) -> list[str]:
        entered.set()
        await release.wait()
        return ["192.168.1.10"]

    meshtastic_tcp.network.async_get_announce_addresses = AsyncMock(side_effect=_addresses)  # type: ignore[method-assign]
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    hass = MagicMock()
    scheduled: list[asyncio.Task[Any]] = []
    hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(asyncio.create_task(coro)))

    setup = asyncio.create_task(meshtastic_tcp.async_setup_tcp_proxy(hass, entry))  # type: ignore[arg-type]
    await asyncio.wait_for(entered.wait(), timeout=5)

    on_failure = meshtastic_tcp.MeshtasticTcpProxy.call_args.kwargs["on_failure"]  # type: ignore[attr-defined]
    on_failure()
    await asyncio.gather(*scheduled)

    release.set()
    assert await asyncio.wait_for(setup, timeout=5) is True
    aiozc.async_register_service.assert_not_awaited()
    assert "entry1" not in meshtastic_tcp._advertisements


async def test_setup_cancellation_stops_proxy(fake_proxy: tuple[AsyncMock, AsyncMock]) -> None:
    """Cancelling setup while gathering addresses must free the bound port."""
    server, aiozc = fake_proxy
    entered = asyncio.Event()

    async def _addresses(_hass: Any) -> list[str]:
        entered.set()
        await asyncio.Event().wait()
        return ["192.168.1.10"]  # pragma: no cover

    meshtastic_tcp.network.async_get_announce_addresses = AsyncMock(side_effect=_addresses)  # type: ignore[method-assign]
    entry = FakeEntry("entry1", _node(1, "AAAA"))

    setup = asyncio.create_task(meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry))  # type: ignore[arg-type]
    await asyncio.wait_for(entered.wait(), timeout=5)
    setup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await setup

    server.stop.assert_awaited_once()
    assert "entry1" not in meshtastic_tcp._servers
    aiozc.async_register_service.assert_not_awaited()


async def test_unload_withdraws_even_when_platform_unload_fails(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """A failed platform unload must not leave the advertisement behind."""
    server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    entry.runtime_data.client.disconnect = AsyncMock()  # type: ignore[attr-defined]
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]

    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=False)

    assert await async_unload_entry(hass, entry) is False  # type: ignore[arg-type]
    aiozc.async_unregister_service.assert_awaited_once_with(info)
    server.stop.assert_awaited_once()
    assert "entry1" not in meshtastic_tcp._advertisements
    assert "entry1" not in meshtastic_tcp._servers


async def test_unload_cancellation_during_disconnect_withdraws_proxy(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """Cancelling unload while disconnect waits must still stop the proxy."""
    server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    disconnecting = asyncio.Event()

    async def _disconnect() -> None:
        disconnecting.set()
        await asyncio.Event().wait()

    entry.runtime_data.client.disconnect = AsyncMock(side_effect=_disconnect)  # type: ignore[attr-defined]
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]

    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    unload = asyncio.create_task(async_unload_entry(hass, entry))  # type: ignore[arg-type]
    await asyncio.wait_for(disconnecting.wait(), timeout=5)
    unload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await unload

    aiozc.async_unregister_service.assert_awaited_once_with(info)
    server.stop.assert_awaited_once()
    assert "entry1" not in meshtastic_tcp._advertisements
    assert "entry1" not in meshtastic_tcp._servers


async def test_cancellation_during_announcement_withdraws_record(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """Cancelling while announcements land must not orphan the record."""
    server, aiozc = fake_proxy
    entered = asyncio.Event()

    async def _announcing() -> None:
        entered.set()
        await asyncio.Event().wait()

    aiozc.async_register_service = AsyncMock(side_effect=lambda *_a, **_k: _announcing())
    entry = FakeEntry("entry1", _node(1, "AAAA"))

    setup = asyncio.create_task(meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry))  # type: ignore[arg-type]
    await asyncio.wait_for(entered.wait(), timeout=5)
    info = aiozc.async_register_service.await_args.args[0]
    setup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await setup

    aiozc.async_unregister_service.assert_awaited_once_with(info)
    assert "entry1" not in meshtastic_tcp._advertisements
    server.stop.assert_awaited_once()


async def test_stale_advertisement_blocks_another_gateway_taking_its_port(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """A record that could not be withdrawn must not point at a successor."""
    server, aiozc = fake_proxy
    first = FakeEntry("entry1", _node(1, "AAAA"), port=4403)
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), first)  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]

    aiozc.async_unregister_service.side_effect = RuntimeError("goodbye failed")
    await meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), first)  # type: ignore[arg-type]
    assert meshtastic_tcp._advertisements["entry1"] is info
    server.start.reset_mock()

    # another gateway configured on the same port: setup retries the
    # withdrawal, and while it keeps failing must not bind the port
    second = FakeEntry("entry2", _node(2, "BBBB"), port=4403)
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), second) is False  # type: ignore[arg-type]
    server.start.assert_not_awaited()
    assert "entry2" not in meshtastic_tcp._servers

    async def _announced() -> None:
        return None

    # once withdrawal succeeds the port is free for the successor
    aiozc.async_unregister_service.side_effect = lambda *_a, **_k: _announced()
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), second) is True  # type: ignore[arg-type]
    assert "entry1" not in meshtastic_tcp._advertisements


async def test_failed_listener_stale_record_blocks_successor(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """A failed listener still in _servers must not skip the stale guard."""
    server, aiozc = fake_proxy
    first = FakeEntry("entry1", _node(1, "AAAA"), port=4403)
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), first)  # type: ignore[arg-type]
    meshtastic_tcp._failed_proxies.add("entry1")
    aiozc.async_unregister_service.side_effect = RuntimeError("goodbye failed")
    server.start.reset_mock()

    second = FakeEntry("entry2", _node(2, "BBBB"), port=4403)
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), second) is False  # type: ignore[arg-type]
    server.start.assert_not_awaited()


async def test_unload_cancellation_still_stops_listener(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    server, _aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), port=4403)
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]

    async def _hang(*_a: Any, **_k: Any) -> None:
        await asyncio.Event().wait()

    original_withdraw = meshtastic_tcp._async_withdraw_proxy
    meshtastic_tcp._async_withdraw_proxy = _hang  # type: ignore[method-assign]
    try:
        unload = asyncio.create_task(meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), entry))  # type: ignore[arg-type]
        await asyncio.sleep(0)
        unload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await unload
    finally:
        meshtastic_tcp._async_withdraw_proxy = original_withdraw  # type: ignore[method-assign]
    server.stop.assert_awaited_once()
    assert "entry1" not in meshtastic_tcp._servers


async def test_withdrawal_waits_for_pending_announcement(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), port=4403)
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    order: list[str] = []

    async def _announce() -> None:
        await asyncio.sleep(0.01)
        order.append("announced")

    async def _goodbye(*_a: Any, **_k: Any) -> Any:
        order.append("goodbye")

        async def _done() -> None:
            return None

        return _done()

    meshtastic_tcp._announcements["entry1"] = asyncio.create_task(_announce())
    aiozc.async_unregister_service.side_effect = _goodbye
    await meshtastic_tcp._async_withdraw_proxy(MagicMock(), "entry1")  # type: ignore[arg-type]
    assert order == ["announced", "goodbye"]


async def _stale_advertisement(fake_proxy: tuple[AsyncMock, AsyncMock], entry: FakeEntry) -> Any:
    """Advertise, then fail the unload withdrawal so the record goes stale."""
    _server, aiozc = fake_proxy
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]
    aiozc.async_unregister_service.side_effect = RuntimeError("goodbye failed")
    await meshtastic_tcp.async_unload_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    assert meshtastic_tcp._advertisements[entry.entry_id] is info
    return info


def _withdrawal_succeeds(aiozc: AsyncMock) -> None:
    async def _announced() -> None:
        return None

    aiozc.async_unregister_service.side_effect = lambda *_a, **_k: _announced()


async def test_toggle_off_setup_retries_failed_withdrawal(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """Toggle off after a failed goodbye: setup retries, never re-advertises."""
    server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), advertise=True)
    info = await _stale_advertisement(fake_proxy, entry)
    entry.options["tcp_proxy"]["advertise_zeroconf"] = False
    _withdrawal_succeeds(aiozc)
    server.start.reset_mock()

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]

    aiozc.async_unregister_service.assert_awaited_with(info)
    assert "entry1" not in meshtastic_tcp._advertisements
    assert aiozc.async_register_service.await_count == 1
    server.start.assert_awaited_once()


async def test_toggle_off_setup_refuses_port_while_stale_record_stands(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """
    Toggle off while withdrawal keeps failing must not revive the record.

    Binding the same port again would make the stale advertisement
    live with advertising off, so setup refuses until the goodbye
    lands, then starts normally.
    """
    server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), advertise=True)
    info = await _stale_advertisement(fake_proxy, entry)
    entry.options["tcp_proxy"]["advertise_zeroconf"] = False
    server.start.reset_mock()

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is False  # type: ignore[arg-type]
    server.start.assert_not_awaited()
    assert meshtastic_tcp._advertisements["entry1"] is info

    _withdrawal_succeeds(aiozc)
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]
    assert "entry1" not in meshtastic_tcp._advertisements
    assert aiozc.async_register_service.await_count == 1


async def test_proxy_off_setup_retries_failed_withdrawal(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """Proxy off after a failed goodbye: setup still retries the withdrawal."""
    server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), advertise=True)
    info = await _stale_advertisement(fake_proxy, entry)
    entry.options["tcp_proxy"]["enable"] = False
    server.start.reset_mock()

    # withdrawal still failing: handle kept for the next retry, no proxy
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is False  # type: ignore[arg-type]
    server.start.assert_not_awaited()
    assert meshtastic_tcp._advertisements["entry1"] is info

    _withdrawal_succeeds(aiozc)
    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is False  # type: ignore[arg-type]
    aiozc.async_unregister_service.assert_awaited_with(info)
    assert "entry1" not in meshtastic_tcp._advertisements
    assert aiozc.async_register_service.await_count == 1


async def test_entry_removal_retries_failed_withdrawal(
    fake_proxy: tuple[AsyncMock, AsyncMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing the entry is the last chance to withdraw a stale record."""
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"), advertise=True)
    info = await _stale_advertisement(fake_proxy, entry)
    _withdrawal_succeeds(aiozc)
    monkeypatch.setattr(meshtastic_package.MeshtasticChat, "async_remove_store", AsyncMock())
    monkeypatch.setattr(meshtastic_package, "async_remove_notify_node_keys", AsyncMock(), raising=False)

    await async_remove_entry(MagicMock(), entry)  # type: ignore[arg-type]

    aiozc.async_unregister_service.assert_awaited_with(info)
    assert "entry1" not in meshtastic_tcp._advertisements


async def test_unload_withdraws_even_when_platform_unload_raises(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """A raising platform unload must not bypass proxy withdrawal."""
    server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(1, "AAAA"))
    entry.runtime_data.client.disconnect = AsyncMock()  # type: ignore[attr-defined]
    await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry)  # type: ignore[arg-type]
    info = aiozc.async_register_service.await_args.args[0]

    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(side_effect=RuntimeError("platform unload blew up"))

    with pytest.raises(RuntimeError, match="platform unload blew up"):
        await async_unload_entry(hass, entry)  # type: ignore[arg-type]
    aiozc.async_unregister_service.assert_awaited_once_with(info)
    server.stop.assert_awaited_once()
    assert "entry1" not in meshtastic_tcp._advertisements
    assert "entry1" not in meshtastic_tcp._servers


async def test_stored_zero_port_listens_and_advertises_on_default(
    fake_proxy: tuple[AsyncMock, AsyncMock],
) -> None:
    """
    A stored port of 0 must not advertise port 0 while listening on 4403.

    cv.positive_int used to accept 0, and the server treats 0 as its
    4403 default, so an existing config with port 0 already listens on
    4403. The advertisement (and every other use of the stored port)
    has to name that same effective port.
    """
    _server, aiozc = fake_proxy
    entry = FakeEntry("entry1", _node(0xA2E9E984, "DUBM"), port=0)

    assert await meshtastic_tcp.async_setup_tcp_proxy(MagicMock(), entry) is True  # type: ignore[arg-type]

    assert meshtastic_tcp.MeshtasticTcpProxy.call_args.kwargs["port"] == 4403  # type: ignore[attr-defined]
    info = aiozc.async_register_service.await_args.args[0]
    assert info.port == 4403
