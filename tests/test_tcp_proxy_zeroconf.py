# SPDX-FileCopyrightText: 2026 Kris Rice
#
# SPDX-License-Identifier: MIT

"""The TCP proxy advertises itself over zeroconf like a radio (#128)."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.meshtastic import meshtastic_tcp
from custom_components.meshtastic.config_flow import ConfigFlow


class FakeEntry:
    def __init__(self, entry_id: str, gateway_node: dict[str, Any], *, enable: bool = True, port: int = 4403) -> None:
        self.entry_id = entry_id
        self.options = {"tcp_proxy": {"enable": enable, "port": port}}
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
    aiozc.async_register_service = AsyncMock()
    aiozc.async_unregister_service = AsyncMock()
    monkeypatch.setattr(meshtastic_tcp.zeroconf, "async_get_async_instance", AsyncMock(return_value=aiozc))
    monkeypatch.setattr(
        meshtastic_tcp.network,
        "async_get_announce_addresses",
        AsyncMock(return_value=["192.168.1.10"]),
    )
    meshtastic_tcp._servers.clear()
    meshtastic_tcp._advertisements.clear()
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
    assert info.properties == {b"ha_proxy": b"1", b"id": b"!a2e9e984", b"shortname": b"DUBM"}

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
