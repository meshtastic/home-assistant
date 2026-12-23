# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""The TCP proxy port check in the config and options flows."""

from __future__ import annotations

import socket
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import probatio as vol
import pytest

from custom_components.meshtastic.config_flow import (
    _build_meshtastic_tcp_schema,
    _is_local_port_in_use,
    _step_user_data_connection_tcp_schema_factory,
    validate_tcp_proxy_port,
)
from custom_components.meshtastic.const import (
    CONF_CONNECTION_TCP_HOST,
    CONF_CONNECTION_TCP_PORT,
    CONF_OPTION_TCP_PROXY,
    CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF,
    CONF_OPTION_TCP_PROXY_ENABLE,
    CONF_OPTION_TCP_PROXY_PORT,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _proxy_on(port: int) -> dict[str, dict[str, object]]:
    return {CONF_OPTION_TCP_PROXY: {CONF_OPTION_TCP_PROXY_ENABLE: True, CONF_OPTION_TCP_PROXY_PORT: port}}


async def test_the_port_probe_runs_off_the_event_loop(hass: HomeAssistant) -> None:
    loop_thread = threading.get_ident()
    probe_threads = []

    def probe(_port: int) -> bool:
        probe_threads.append(threading.get_ident())
        return False

    with patch("custom_components.meshtastic.config_flow._is_local_port_in_use", probe):
        assert await validate_tcp_proxy_port(hass, None, _proxy_on(4403))

    assert probe_threads
    assert loop_thread not in probe_threads


async def test_a_port_something_listens_on_is_rejected(hass: HomeAssistant) -> None:
    with patch("custom_components.meshtastic.config_flow._is_local_port_in_use", return_value=True):
        assert not await validate_tcp_proxy_port(hass, None, _proxy_on(4403))


def test_the_probe_sees_a_listening_socket(socket_enabled: None) -> None:  # noqa: ARG001
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        assert _is_local_port_in_use(port)

    assert not _is_local_port_in_use(port)


@pytest.mark.parametrize("port", [0, 65536])
def test_proxy_port_schema_rejects_non_ports(port: int) -> None:
    """cv.positive_int accepted 0 (and anything above 65535); a port must not."""
    schema = _build_meshtastic_tcp_schema({})
    with pytest.raises(vol.Invalid):
        schema(
            {
                CONF_OPTION_TCP_PROXY_ENABLE: True,
                CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF: False,
                CONF_OPTION_TCP_PROXY_PORT: port,
            }
        )


def test_proxy_port_schema_accepts_a_real_port() -> None:
    schema = _build_meshtastic_tcp_schema({})
    result = schema(
        {
            CONF_OPTION_TCP_PROXY_ENABLE: True,
            CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF: False,
            CONF_OPTION_TCP_PROXY_PORT: 4403,
        }
    )
    assert result[CONF_OPTION_TCP_PROXY_PORT] == 4403


def test_proxy_port_schema_defaults_a_stored_zero_to_the_default_port() -> None:
    """A stored 0 predates cv.port; the form must show the effective 4403, not 0."""
    schema = _build_meshtastic_tcp_schema({CONF_OPTION_TCP_PROXY_PORT: 0})
    result = schema({CONF_OPTION_TCP_PROXY_ENABLE: True, CONF_OPTION_TCP_PROXY_ADVERTISE_ZEROCONF: False})
    assert result[CONF_OPTION_TCP_PROXY_PORT] == 4403


@pytest.mark.parametrize("port", [0, 65536])
def test_connection_port_schema_rejects_non_ports(port: int) -> None:
    """The gateway connection port had the same cv.positive_int hole."""
    schema = _step_user_data_connection_tcp_schema_factory()
    with pytest.raises(vol.Invalid):
        schema({CONF_CONNECTION_TCP_HOST: "192.168.1.10", CONF_CONNECTION_TCP_PORT: port})


def _entry(entry_id: str, port: int) -> SimpleNamespace:
    return SimpleNamespace(entry_id=entry_id, options=_proxy_on(port))


def _hass(entries: list[SimpleNamespace]) -> MagicMock:
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = entries
    hass.async_add_executor_job = AsyncMock(side_effect=lambda func, *args: func(*args))
    return hass


async def test_stored_zero_port_of_another_entry_conflicts_with_default() -> None:
    """Another entry stored with port 0 is listening on 4403, so 4403 is taken."""
    hass = _hass([_entry("other", 0)])

    with patch("custom_components.meshtastic.config_flow._is_local_port_in_use", return_value=False):
        assert not await validate_tcp_proxy_port(hass, None, _proxy_on(4403))


async def test_own_stored_zero_port_is_the_default_not_a_change() -> None:
    """Re-saving 4403 over a stored 0 is no change; the probe would see our own listener."""
    own = _entry("own", 0)
    hass = _hass([own])

    with patch("custom_components.meshtastic.config_flow._is_local_port_in_use", return_value=True):
        assert await validate_tcp_proxy_port(hass, own, _proxy_on(4403))  # type: ignore[arg-type]
