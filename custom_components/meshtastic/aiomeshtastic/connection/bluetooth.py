# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
# SPDX-FileCopyrightText: 2025 Hendrik @novag
#
# SPDX-License-Identifier: MIT

import asyncio
import struct
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any, TypeVar, cast

import bleak
from bleak import BaseBleakClient, BleakClient, BleakGATTCharacteristic
from bleak.exc import BleakDBusError, BleakGATTProtocolError
from bleak_retry_connector import establish_connection
from google.protobuf import message

from ..protobuf import mesh_pb2  # noqa: TID252
from . import ClientApiConnection
from .errors import (
    ClientApiConnectionError,
    ClientApiNotConnectedError,
)

if TYPE_CHECKING:
    from bleak.backends.service import BleakGATTService


_T = TypeVar("_T")

# GATT status codes a bond can cure: insufficient authentication and insufficient encryption
_AUTH_ATT_CODES = frozenset({0x05, 0x0F})
_PAIR_TIMEOUT = 30
_NOTIFY_TIMEOUT = 30


class BluetoothConnectionError(ClientApiConnectionError):
    pass


class BluetoothPairingRequiredError(BluetoothConnectionError):
    def __init__(self) -> None:
        super().__init__(
            "The radio requires Bluetooth pairing and pairing did not succeed. Enter its fixed PIN in the gateway's "
            "connection settings for a local Bluetooth adapter, set the PIN up in the Bluetooth proxy, or set the "
            "radio's Bluetooth pairing mode to No PIN"
        )


def _is_auth_error(err: BaseException) -> bool:
    """Tell a GATT authentication or encryption failure from any other Bluetooth error."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, BleakGATTProtocolError):  # BlueZ and bleak 3 backends
            return int(current.code) in _AUTH_ATT_CODES
        if isinstance(current, BleakDBusError):  # BlueZ answers NotPermitted "Not paired" without an ATT code
            return (
                current.dbus_error == "org.bluez.Error.NotPermitted"
                and "not paired" in (current.dbus_error_details or "").lower()
            )
        # bleak_esphome re-raises aioesphomeapi's BluetoothGATTAPIError as a plain BleakError, so read its cause
        gatt_error = getattr(current, "error", None)
        if type(current).__name__ == "BluetoothGATTAPIError" and gatt_error is not None:
            return getattr(gatt_error, "error", None) in _AUTH_ATT_CODES
        current = current.__cause__
    return False


def _bluez_device_path(ble_device: Any) -> str | None:
    """Return the BlueZ object path of a device a local adapter found, None for one behind a Bluetooth Proxy."""
    details = getattr(ble_device, "details", None)
    return details.get("path") if isinstance(details, dict) else None


class BluetoothConnectionServiceNotFoundError(ClientApiConnectionError):
    def __init__(self) -> None:
        super().__init__("Bluetooth meshtastic service not found")


class BluetoothDeviceNotFoundError(ClientApiConnectionError):
    def __init__(self, address: str) -> None:
        super().__init__(f"No connectable Bluetooth device at {address}")


class BluetoothConnection(ClientApiConnection):
    BTM_SERVICE_UUID = "6ba1b218-15a8-461f-9fa8-5dcae273eafd"
    BTM_CHARACTERISTIC_FROM_RADIO_UUID = "2c55e69e-4993-11ed-b878-0242ac120002"
    BTM_CHARACTERISTIC_TO_RADIO_UUID = "f75c76d2-129e-4dad-a1dd-7866124401e7"
    BTM_CHARACTERISTIC_FROM_NUM_UUID = "ed9da18c-a800-4f66-a670-aa7547e34453"
    BTM_CHARACTERISTIC_LOG_UUID = "5a3d6e49-06e6-4423-9944-e9de8cdf9547"

    def __init__(  # noqa: PLR0913
        self,
        ble_address: str,
        ble_device_provider: Callable[[], Any | None] | None = None,
        bleak_client_backend: type[BaseBleakClient] | None = None,
        connect_timeout: float = 10.0,
        *,
        pin: str | None = None,
        replace_bond: bool = False,
    ) -> None:
        """
        Connect to a radio over Bluetooth.

        The fixed ``pin`` is used when a local BlueZ adapter found the device ``ble_device_provider`` returned; a
        Bluetooth Proxy supplies its own. ``replace_bond`` makes the first connect pair again with it.
        """
        super().__init__()
        self._ble_address = ble_address
        self._ble_device_provider = ble_device_provider
        self._bleak_client_backend = bleak_client_backend
        self._connect_timeout = connect_timeout
        self._pin = pin
        self._replace_bond = replace_bond
        self._ble_meshtastic_service: BleakGATTService | None = None
        self._ble_from_radio: BleakGATTCharacteristic
        self._ble_to_radio: BleakGATTCharacteristic
        self._ble_from_num: BleakGATTCharacteristic
        self._ble_log: BleakGATTCharacteristic
        self._gatt_lock = asyncio.Lock()
        self._last_packet_number = None
        self._force_read_event = asyncio.Event()
        self._pair_lock = asyncio.Lock()
        self._pair_attempted = False
        self._paired = False

    async def _connect(self) -> None:
        self._pair_attempted = False
        self._paired = False
        await self._open_client()

    async def _gatt(self, operation: Callable[[], Awaitable[_T]]) -> _T:
        """
        Serialize GATT operations, pairing and retrying once if the radio demands authentication.

        A radio without a PIN never fails with an authentication error, so it is never asked to pair.
        """
        # Some backends and proxies accept only one pending GATT operation per connection.
        async with self._gatt_lock:
            try:
                return await operation()
            except bleak.BleakError as err:
                if not _is_auth_error(err):
                    raise
                await self._pair_once(err)
            try:
                return await operation()
            except bleak.BleakError as err:
                if _is_auth_error(err):
                    raise BluetoothPairingRequiredError from err
                raise

    async def _pair_once(self, cause: BaseException) -> None:
        async with self._pair_lock:  # concurrent operations fail together; only the first pairs
            if self._pair_attempted:
                if not self._paired:
                    raise BluetoothPairingRequiredError from cause
                return
            self._pair_attempted = True
            self._logger.info("Radio rejected a GATT operation for missing authentication, requesting pairing")
            try:
                await asyncio.wait_for(self._bleak_client.pair(), timeout=_PAIR_TIMEOUT)
            except Exception as err:  # BleakError, NotImplementedError on old proxy firmware, TimeoutError
                self._logger.debug("Pairing failed", exc_info=True)
                raise BluetoothPairingRequiredError from err
            self._paired = True
            if not self._bleak_client.is_connected:
                await self._open_client()

    async def _pair_with_pin(self, ble_device: Any) -> None:
        """
        Pair before connecting, where a PIN is set and BlueZ has not paired the radio yet.

        ``_gatt`` cannot do it on a local adapter: when the radio demands authentication BlueZ starts to pair by
        itself, finds no agent to ask, and the operation hangs or fails without naming authentication.
        """
        if self._pin is None or (device_path := _bluez_device_path(ble_device)) is None:
            return
        from .bluez_pairing import pair_with_pin  # noqa: PLC0415 - needs dbus_fast, installed on Linux only

        await pair_with_pin(device_path, self._pin, replace_bond=self._replace_bond)
        self._replace_bond = False

    async def _open_client(self) -> None:
        if self._ble_device_provider is not None:
            # a device from an earlier connect can name an adapter or proxy that is gone
            ble_device = self._ble_device_provider()
            if ble_device is None:
                raise BluetoothDeviceNotFoundError(self._ble_address)
            await self._pair_with_pin(ble_device)
            self._bleak_client = await establish_connection(
                client_class=BleakClient,
                device=ble_device,
                name=self._ble_address,
                max_attempts=3,
            )
        else:
            self._bleak_client = BleakClient(
                self._ble_address, timeout=self._connect_timeout, backend=self._bleak_client_backend
            )
            await self._bleak_client.connect()

        try:
            self._find_characteristics()
        except BaseException:
            await self._disconnect()
            raise

    def _find_characteristics(self) -> None:
        self._ble_meshtastic_service = cast(
            "BleakGATTService | None", self._bleak_client.services[BluetoothConnection.BTM_SERVICE_UUID]
        )

        if self._ble_meshtastic_service is None:
            raise BluetoothConnectionServiceNotFoundError

        # get_characteristic returns None for a missing one; the cast keeps the field types free of Optional
        self._ble_from_radio = cast(
            "BleakGATTCharacteristic",
            self._ble_meshtastic_service.get_characteristic(BluetoothConnection.BTM_CHARACTERISTIC_FROM_RADIO_UUID),
        )
        self._ble_to_radio = cast(
            "BleakGATTCharacteristic",
            self._ble_meshtastic_service.get_characteristic(BluetoothConnection.BTM_CHARACTERISTIC_TO_RADIO_UUID),
        )
        self._ble_from_num = cast(
            "BleakGATTCharacteristic",
            self._ble_meshtastic_service.get_characteristic(BluetoothConnection.BTM_CHARACTERISTIC_FROM_NUM_UUID),
        )
        self._ble_log = cast(
            "BleakGATTCharacteristic",
            self._ble_meshtastic_service.get_characteristic(BluetoothConnection.BTM_CHARACTERISTIC_LOG_UUID),
        )

    async def _disconnect(self) -> None:
        try:
            await self._bleak_client.disconnect()
        except Exception:
            self._logger.debug("Disconnecting failed", exc_info=True)

    @property
    def is_connected(self) -> bool:
        return self._bleak_client.is_connected

    async def _handle_notify_wait(  # noqa: PLR0913
        self,
        packet_num_queue: asyncio.Queue,
        force_read_event: asyncio.Event,
        notify_timeout_duration: int,
        notify_timeout_count: int,
        max_notify_timeouts_before_restart: int,
        restart_notify_func: Callable[[], Awaitable[None]],
    ) -> tuple[bool, int]:
        """Wait for packet notification or force read event."""
        wait_notify = asyncio.create_task(packet_num_queue.get(), name="wait_notify")
        wait_force_read = asyncio.create_task(force_read_event.wait(), name="wait_force_read")

        done, pending = await asyncio.wait(
            {wait_notify, wait_force_read},
            timeout=notify_timeout_duration,
            return_when=asyncio.FIRST_COMPLETED,
        )

        # Ensure pending tasks are cancelled before proceeding
        for task in pending:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

        continue_active_read = False
        if wait_force_read in done:
            self._logger.debug("Force read event received. Continuing loop for active read.")
            force_read_event.clear()
            notify_timeout_count = 0  # Reset timeout counter
            continue_active_read = True
        elif wait_notify in done:
            self._logger.debug("Packet notification received. Will attempt read.")
            _ = wait_notify.result()
            notify_timeout_count = 0  # Reset timeout counter
        else:  # Timeout occurred
            notify_timeout_count += 1
            if notify_timeout_count > max_notify_timeouts_before_restart:
                self._logger.debug(
                    "No bluetooth notification for %d times after %ds timeout, restarting notifications",
                    notify_timeout_count,
                    max_notify_timeouts_before_restart,
                )
                notify_timeout_count = 0
                await restart_notify_func()
            # continue with active read
            continue_active_read = True

        return continue_active_read, notify_timeout_count

    async def _stop_notify(self) -> None:
        # Teardown must also wait for other GATT operations, but must not initiate pairing.
        # Bound the lock wait too, so a stalled operation cannot block cleanup indefinitely.
        async with asyncio.timeout(_NOTIFY_TIMEOUT), self._gatt_lock:
            await self._bleak_client.stop_notify(self._ble_from_num)

    async def _packet_stream(self) -> AsyncGenerator[mesh_pb2.FromRadio, Any]:  # noqa: PLR0915
        if not self.is_connected:
            return
        packet_num_queue: asyncio.Queue[int] = asyncio.Queue()
        force_read_event = self._force_read_event
        notification_start_attempted = False

        def notification_handler(_: BleakGATTCharacteristic, data: bytearray) -> None:
            nums = struct.unpack("<I", data)
            num = nums[0]

            if num != self._last_packet_number:
                self._last_packet_number = num
                self._logger.debug("New packet available: %s", num)
                packet_num_queue.put_nowait(num)
            else:
                self._logger.debug("Duplicate packet notification: %s", num)

        try:

            async def start_notify() -> None:
                nonlocal notification_start_attempted
                # Backends can register callbacks before awaiting the native subscription.
                notification_start_attempted = True
                await asyncio.wait_for(
                    self._bleak_client.start_notify(self._ble_from_num, notification_handler), timeout=_NOTIFY_TIMEOUT
                )

            async def restart_notify() -> None:
                nonlocal notification_start_attempted
                try:
                    with suppress(Exception):
                        await self._stop_notify()
                        notification_start_attempted = False
                    await self._gatt(start_notify)
                except Exception:
                    self._logger.debug("Restart notify failed", exc_info=True)

            await self._gatt(start_notify)

            notify_timeout_count = 0
            notify_timeout_duration = 300
            max_notify_timeouts_before_restart = 2
            while True:
                raw_packet = await self._gatt(lambda: self._bleak_client.read_gatt_char(self._ble_from_radio))
                packet = raw_packet if isinstance(raw_packet, bytes) else bytes(raw_packet)
                if packet == b"":
                    # no more packets available, waiting for notification or force_read event.
                    # if we do not receive bluetooth notifications for an extended period of time, this could be an
                    # indication of issue with bluetooth stack, so we try to do an active read. This will either trigger
                    # an error or help resume sending of data by the firmware. If this happens too often, we try to
                    # re-start notifications.
                    continue_active_read, notify_timeout_count = await self._handle_notify_wait(
                        packet_num_queue,
                        force_read_event,
                        notify_timeout_duration,
                        notify_timeout_count,
                        max_notify_timeouts_before_restart,
                        restart_notify,
                    )
                    if continue_active_read:
                        continue

                elif notify_timeout_count > 0:
                    self._logger.debug(
                        "Read returned packet after ble notify timeout, maybe notifications from device have stopped"
                    )

                from_radio = mesh_pb2.FromRadio()
                try:
                    from_radio.ParseFromString(packet)
                    self._logger.debug("Parsed packet: %s", self._protobuf_log(from_radio))
                    yield from_radio
                except message.DecodeError:
                    self._logger.warning("Error while parsing FromRadio bytes %s", packet, exc_info=True)
        except bleak.BleakError as e:
            raise BluetoothConnectionError from e
        finally:
            if notification_start_attempted:
                with suppress(bleak.BleakError, TimeoutError):
                    await self._stop_notify()

    async def _send_packet(self, data: bytes) -> bool:
        if not self._bleak_client.is_connected:
            raise ClientApiNotConnectedError

        to_radio = mesh_pb2.ToRadio()
        # Check if this packet requires a forced read
        try:
            to_radio.ParseFromString(data)
            if to_radio.HasField("want_config_id"):
                self._logger.debug("want_config_id detected, setting force read event.")
                self._force_read_event.set()
        except message.DecodeError:
            self._logger.warning("Could not parse ToRadio packet in _send_packet to check for want_config_id.")

        link = self._link

        async def write() -> None:
            self._require_link(link)
            try:
                await self._bleak_client.write_gatt_char(self._ble_to_radio, data)
            except asyncio.CancelledError:
                self._interrupted_writes.append(to_radio.packet.id)
                raise

        try:
            await self._gatt(write)
        except bleak.BleakError:
            self._logger.debug("Failed to send data", exc_info=True)
            return False
        else:
            return True
