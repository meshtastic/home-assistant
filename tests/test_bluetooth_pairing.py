# SPDX-FileCopyrightText: 2026 James Rich
#
# SPDX-License-Identifier: MIT

"""A radio is paired only after it rejects a GATT operation for missing authentication."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, call, patch

import pytest
from bleak.exc import BleakDBusError, BleakError, BleakGATTProtocolError

from custom_components.meshtastic.aiomeshtastic.connection import bluetooth
from custom_components.meshtastic.aiomeshtastic.connection.bluetooth import BluetoothConnection
from custom_components.meshtastic.aiomeshtastic.connection.errors import (
    ClientApiConnectionInterruptedError,
    ClientApiPairingError,
)
from custom_components.meshtastic.aiomeshtastic.protobuf import mesh_pb2

if TYPE_CHECKING:
    from collections.abc import Generator

ADDRESS = "AA:BB:CC:DD:EE:FF"
BLUEZ_PATH = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"
PIN = "123456"
INSUFFICIENT_AUTHENTICATION = 0x05
INSUFFICIENT_ENCRYPTION = 0x0F
UNLIKELY_ERROR = 0x0E  # what BlueZ answered a pair() on a radio without a PIN
INSUFFICIENT_AUTHORIZATION = 0x08


class BluetoothGATTAPIError(Exception):
    """Same name and fields as aioesphomeapi's, which is not importable here."""

    def __init__(self, code: int) -> None:
        super().__init__(f"Bluetooth GATT Error address=AA:BB handle=44 error={code} description=x")
        self.error = SimpleNamespace(error=code)


def _proxy_error(code: int) -> BleakError:
    """Build the error bleak_esphome raises: a plain BleakError caused by the API error."""
    cause = BluetoothGATTAPIError(code)
    err = BleakError(str(cause))
    err.__cause__ = cause
    return err


class FakeClient:
    def __init__(self, failures: list[BaseException | None], *, pair_error: BaseException | None = None) -> None:
        self._failures = failures
        self._pair_error = pair_error
        self.writes = 0
        self.pairs = 0
        self.is_connected = True
        self.services = {
            BluetoothConnection.BTM_SERVICE_UUID: SimpleNamespace(get_characteristic=lambda _uuid: object())
        }

    async def write_gatt_char(self, _characteristic: Any, _data: bytes) -> None:
        self.writes += 1
        failure = self._failures.pop(0) if self._failures else None
        await asyncio.sleep(0)
        if failure is not None:
            raise failure

    async def pair(self) -> None:
        self.pairs += 1
        if self._pair_error is not None:
            raise self._pair_error


def _connection(client: FakeClient) -> BluetoothConnection:
    connection = BluetoothConnection(ADDRESS)
    connection._bleak_client = client
    connection._ble_to_radio = object()  # type: ignore[assignment]
    return connection


async def test_a_radio_that_accepts_the_write_is_never_asked_to_pair() -> None:
    client = FakeClient([None])
    connection = _connection(client)

    assert await connection._send_packet(b"") is True

    assert client.pairs == 0


async def test_connecting_does_not_pair() -> None:
    client = FakeClient([])

    async def establish(**_kwargs: Any) -> FakeClient:
        return client

    connection = BluetoothConnection(ADDRESS, ble_device_provider=object)
    with patch.object(bluetooth, "establish_connection", establish):
        await connection.connect()

    assert client.pairs == 0


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_proxy_error(INSUFFICIENT_AUTHENTICATION), id="esphome-proxy-status-5"),
        pytest.param(_proxy_error(INSUFFICIENT_ENCRYPTION), id="esphome-proxy-status-15"),
        pytest.param(BleakGATTProtocolError(INSUFFICIENT_AUTHENTICATION), id="bleak-protocol-5"),
        pytest.param(BleakGATTProtocolError(INSUFFICIENT_ENCRYPTION), id="bleak-protocol-15"),
        pytest.param(BleakDBusError("org.bluez.Error.NotPermitted", ["Not paired"]), id="bluez-not-paired"),
    ],
)
async def test_an_authentication_error_pairs_once_and_retries_the_write(error: BleakError) -> None:
    client = FakeClient([error, None])
    connection = _connection(client)

    assert await connection._send_packet(b"") is True

    assert client.pairs == 1
    assert client.writes == 2


async def test_concurrent_operations_failing_together_pair_once() -> None:
    client = FakeClient([])
    connection = _connection(client)
    calls: dict[str, int] = {"a": 0, "b": 0}

    def operation(name: str) -> Any:
        async def run() -> str:
            calls[name] += 1
            if calls[name] == 1:
                raise _proxy_error(INSUFFICIENT_AUTHENTICATION)
            return name

        return run

    results = await asyncio.gather(connection._gatt(operation("a")), connection._gatt(operation("b")))

    assert results == ["a", "b"]
    assert client.pairs == 1
    assert calls == {"a": 2, "b": 2}


async def test_a_failed_pairing_raises_a_pairing_error_and_does_not_retry() -> None:
    client = FakeClient([_proxy_error(INSUFFICIENT_AUTHENTICATION)], pair_error=BleakError("Pairing failed"))
    connection = _connection(client)

    with pytest.raises(bluetooth.BluetoothPairingRequiredError, match="pairing"):
        await connection._send_packet(b"")

    assert client.pairs == 1
    assert client.writes == 1


async def test_a_pairing_that_is_not_a_bleak_error_is_also_reported_as_pairing() -> None:
    client = FakeClient([_proxy_error(INSUFFICIENT_AUTHENTICATION)], pair_error=NotImplementedError("old proxy"))
    connection = _connection(client)

    with pytest.raises(bluetooth.BluetoothPairingRequiredError):
        await connection._send_packet(b"")


async def test_an_authentication_error_after_pairing_raises_without_pairing_again() -> None:
    auth = _proxy_error(INSUFFICIENT_AUTHENTICATION)
    client = FakeClient([auth, auth, auth, auth])
    connection = _connection(client)

    with pytest.raises(bluetooth.BluetoothPairingRequiredError):
        await connection._send_packet(b"")
    with pytest.raises(bluetooth.BluetoothPairingRequiredError):
        await connection._send_packet(b"")

    assert client.pairs == 1
    assert client.writes == 4


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(BleakGATTProtocolError(UNLIKELY_ERROR), id="unlikely-error-0x0e"),
        pytest.param(BleakGATTProtocolError(INSUFFICIENT_AUTHORIZATION), id="insufficient-authorization"),
        pytest.param(_proxy_error(0x03), id="esphome-write-not-permitted"),
        pytest.param(BleakDBusError("org.bluez.Error.NotPermitted", ["Write not permitted"]), id="bluez-write-denied"),
        pytest.param(BleakError("Disconnected"), id="disconnected"),
    ],
)
async def test_other_errors_are_not_treated_as_authentication_errors(error: BleakError) -> None:
    client = FakeClient([error])
    connection = _connection(client)

    assert await connection._send_packet(b"") is False

    assert client.pairs == 0
    assert client.writes == 1


async def test_pairing_that_drops_the_link_reconnects_before_the_retry() -> None:
    client = FakeClient([_proxy_error(INSUFFICIENT_AUTHENTICATION), None])

    async def pair_and_drop() -> None:
        client.pairs += 1
        client.is_connected = False

    client.pair = pair_and_drop  # type: ignore[method-assign]
    reopened = FakeClient([None])
    connection = _connection(client)

    async def reopen() -> None:
        connection._bleak_client = reopened

    with patch.object(connection, "_open_client", reopen):
        assert await connection._send_packet(b"") is True

    assert client.pairs == 1
    assert reopened.writes == 1


async def test_a_write_waiting_for_pairing_is_not_sent_on_a_replaced_link() -> None:
    client = FakeClient([_proxy_error(INSUFFICIENT_AUTHENTICATION)])
    replacement = FakeClient([])
    pairing = asyncio.Event()
    paired = asyncio.Event()

    async def pair() -> None:
        pairing.set()
        await paired.wait()

    async def disconnect() -> None:
        client.is_connected = False

    async def establish(**_kwargs: Any) -> FakeClient:
        return replacement

    client.pair = pair  # type: ignore[method-assign]
    client.disconnect = disconnect  # type: ignore[attr-defined]
    connection = _connection(client)
    connection._ble_device_provider = object
    sends = [asyncio.create_task(connection._send_packet(b"")) for _ in range(2)]
    await pairing.wait()

    with patch.object(bluetooth, "establish_connection", establish):
        await connection.reconnect(force=True)
    paired.set()
    results = await asyncio.wait_for(asyncio.gather(*sends, return_exceptions=True), timeout=2)

    assert [type(result) for result in results] == [ClientApiConnectionInterruptedError] * 2
    assert replacement.writes == 0
    assert await connection._send_packet(b"") is True


async def test_only_the_write_that_was_in_progress_counts_as_interrupted() -> None:
    client = FakeClient([])
    writing = asyncio.Event()

    async def never_done(*_args: Any) -> None:
        writing.set()
        await asyncio.sleep(3600)

    client.write_gatt_char = never_done
    connection = _connection(client)
    sends = [
        asyncio.create_task(
            connection._send_packet(mesh_pb2.ToRadio(packet=mesh_pb2.MeshPacket(id=packet_id)).SerializeToString())
        )
        for packet_id in (1, 2)
    ]
    await writing.wait()
    for send in sends:
        send.cancel()
    await asyncio.gather(*sends, return_exceptions=True)

    assert connection.is_write_interrupted(1)
    assert not connection.is_write_interrupted(2)


@pytest.fixture
def pair_with_pin() -> Generator[AsyncMock]:
    """Stand in for the BlueZ pairing, whose module needs dbus_fast and so cannot be imported everywhere."""
    pairing = AsyncMock()
    module = f"{bluetooth.__package__}.bluez_pairing"
    with patch.dict(sys.modules, {module: SimpleNamespace(pair_with_pin=pairing)}):  # type: ignore[dict-item]
        yield pairing


def _pin_connection(details: Any, **kwargs: Any) -> BluetoothConnection:
    device = SimpleNamespace(address=ADDRESS, details=details)
    return BluetoothConnection(ADDRESS, ble_device_provider=lambda: device, **kwargs)


async def test_a_radio_with_a_pin_is_paired_before_every_connect(pair_with_pin: AsyncMock) -> None:
    # as Home Assistant's local scanner reports it: the source is the adapter's address
    connection = _pin_connection({"source": "AA:BB:CC:DD:EE:00", "path": BLUEZ_PATH}, pin=PIN, replace_bond=True)

    async def establish(**_: Any) -> FakeClient:
        assert pair_with_pin.await_count == established.await_count
        return FakeClient([])

    with patch.object(bluetooth, "establish_connection", AsyncMock(side_effect=establish)) as established:
        await connection.connect()
        await connection.connect()

    # only the first connect after the PIN was entered replaces the bond
    assert pair_with_pin.await_args_list == [
        call(BLUEZ_PATH, PIN, replace_bond=True),
        call(BLUEZ_PATH, PIN, replace_bond=False),
    ]


@pytest.mark.parametrize(
    ("details", "pin"),
    [
        ({"path": BLUEZ_PATH}, None),
        ({"source": "AA:BB:CC:DD:EE:00", "address_type": 1}, PIN),
        (object(), PIN),
    ],
    ids=["no-pin", "proxy", "other-backend"],
)
async def test_no_other_connect_starts_by_pairing(pair_with_pin: AsyncMock, details: Any, pin: str | None) -> None:
    connection = _pin_connection(details, pin=pin)

    with patch.object(bluetooth, "establish_connection", AsyncMock(return_value=FakeClient([]))) as established:
        await connection.connect()

    pair_with_pin.assert_not_awaited()
    established.assert_awaited_once()


async def test_a_refused_pin_fails_the_connect_and_the_bond_is_still_replaced_next_time(
    pair_with_pin: AsyncMock,
) -> None:
    pair_with_pin.side_effect = [ClientApiPairingError("refused"), None]
    connection = _pin_connection({"path": BLUEZ_PATH}, pin=PIN, replace_bond=True)

    with patch.object(bluetooth, "establish_connection", AsyncMock(return_value=FakeClient([]))) as established:
        with pytest.raises(ClientApiPairingError):
            await connection.connect()
        established.assert_not_awaited()
        await connection.connect()

    assert [entry.kwargs for entry in pair_with_pin.await_args_list] == [{"replace_bond": True}] * 2
