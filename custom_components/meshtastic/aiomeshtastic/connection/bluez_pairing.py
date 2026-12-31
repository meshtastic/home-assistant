# SPDX-FileCopyrightText: 2026 Yevhen Fastiuk
#
# SPDX-License-Identifier: MIT

"""
Pair a radio that has a fixed PIN through BlueZ, with an agent that answers its passkey request.

Home Assistant installs dbus_fast on Linux only, so import this module where BlueZ is known to be in use.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

from .bluetooth import BluetoothConnection
from .errors import ClientApiConnectionError, ClientApiPairingError

_BLUEZ = "org.bluez"
_ADAPTER = "org.bluez.Adapter1"
_AGENT = "org.bluez.Agent1"
_AGENT_MANAGER = "org.bluez.AgentManager1"
_DEVICE = "org.bluez.Device1"
_PROPERTIES = "org.freedesktop.DBus.Properties"

_AGENT_PATH = "/org/meshtastic/pairing_agent"
# The radio displays its PIN, so this leaves entering it as the only authenticated method.
_AGENT_CAPABILITY = "KeyboardOnly"

# What BlueZ answers to Pair when the radio turned the pairing down, as opposed to not being reached.
_PIN_REFUSED = frozenset({"org.bluez.Error.AuthenticationFailed", "org.bluez.Error.AuthenticationRejected"})
# What it answers when there was no link to pair on: the first attempt to connect often fails when the signal is weak,
# and the link of an earlier connection can still be closing.
_NO_LINK = frozenset(
    {
        "org.bluez.Error.ConnectionAttemptFailed",
        "org.bluez.Error.InProgress",
        "org.bluez.Error.AuthenticationCanceled",
    }
)

# Leaves time to connect within the 30 seconds MeshtasticApiClient allows for both.
_PAIR_TIMEOUT = 20
_RETRY_INTERVAL = 0.5


class BluezError(ClientApiConnectionError):
    def __init__(self, member: str, error_name: str | None) -> None:
        super().__init__(f"BlueZ refused {member}: {error_name}")
        self.error_name = error_name


async def pair_with_pin(device_path: str, pin: str, *, replace_bond: bool = False) -> None:
    """
    Pair the device with the PIN, unless BlueZ already has it paired.

    ``replace_bond`` makes BlueZ forget the device first. It neither reports nor replaces a bond the radio no longer
    accepts, and it keeps a GATT operation that hangs for want of a PIN, which would block the ones after pairing.

    BlueZ asks the agent of the D-Bus connection that called Pair, so the agent lives on a connection of its own.
    Closing that connection unregisters the agent and cancels a pairing still in progress. The agent never asks to be
    the default one, but on a host without any other agent BlueZ makes it that while it is registered; it turns down
    what it is then asked about other devices, as BlueZ does when there is no agent.
    """
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        async with asyncio.timeout(_PAIR_TIMEOUT):
            await _Pairing(bus, device_path, pin).run(replace_bond=replace_bond)
    except TimeoutError as err:
        msg = f"The radio could not be reached and paired within {_PAIR_TIMEOUT} seconds"
        raise ClientApiConnectionError(msg) from err
    finally:
        bus.disconnect()


class _Pairing:
    def __init__(self, bus: MessageBus, device_path: str, pin: str) -> None:
        self._bus = bus
        self._device_path = device_path
        self._passkey = int(pin)
        self._bluez_name: str | None = None
        self._passkey_sent = False

    async def run(self, *, replace_bond: bool) -> None:
        await self._wait_until_found()
        if replace_bond:
            if await self._get("Paired") and BluetoothConnection.BTM_SERVICE_UUID not in await self._get("UUIDs"):
                # a mistaken address must not cost another device its bond
                msg = "The address belongs to a paired device that is not a Meshtastic radio"
                raise ClientApiPairingError(msg)
            await self._remove_device()
            await self._wait_until_found()
        elif await self._get("Paired"):
            return

        self._bus.add_message_handler(self._on_message)
        reply = await self._call("/org/bluez", _AGENT_MANAGER, "RegisterAgent", "os", _AGENT_PATH, _AGENT_CAPABILITY)
        self._bluez_name = reply.sender
        await self._pair()
        if not self._passkey_sent:
            # Without a passkey anyone in range can pose as the radio, and a radio that gets its PIN later refuses
            # this bond.
            await self._remove_device()
            msg = "The radio paired without asking for the PIN: its Bluetooth pairing mode is not Fixed PIN"
            raise ClientApiPairingError(msg)

    async def _pair(self) -> None:
        while True:
            if await self._get("Connected"):
                # On an open link BlueZ can pair with the capability of another agent instead of this one's.
                with suppress(BluezError):
                    await self._call(self._device_path, _DEVICE, "Disconnect")
            try:
                await self._call(self._device_path, _DEVICE, "Pair")
            except BluezError as err:
                if self._passkey_sent or err.error_name in _PIN_REFUSED:
                    msg = "The radio refused to pair with this PIN"
                    raise ClientApiPairingError(msg) from err
                if err.error_name not in _NO_LINK:
                    raise
            else:
                return
            await asyncio.sleep(_RETRY_INTERVAL)

    def _on_message(self, message: Message) -> Message | None:
        if message.message_type is not MessageType.METHOD_CALL or message.interface != _AGENT:
            return None
        if message.sender == self._bluez_name:
            if message.member == "RequestPasskey" and message.body == [self._device_path]:
                self._passkey_sent = True
                return Message.new_method_return(message, "u", [self._passkey])
            if message.member in ("Cancel", "Release"):
                return Message.new_method_return(message)
        return Message.new_error(message, "org.bluez.Error.Rejected", "Only the passkey of one device is answered")

    async def _get(self, name: str) -> Any:
        reply = await self._call(self._device_path, _PROPERTIES, "Get", "ss", _DEVICE, name)
        return reply.body[0].value

    async def _remove_device(self) -> None:
        adapter_path = self._device_path.rpartition("/")[0]
        await self._call(adapter_path, _ADAPTER, "RemoveDevice", "o", self._device_path)

    async def _wait_until_found(self) -> None:
        """Wait for the running scan to find the device: BlueZ forgets one that was removed or not used for a while."""
        while True:
            with suppress(BluezError):
                await self._get("Paired")
                return
            await asyncio.sleep(_RETRY_INTERVAL)

    async def _call(self, path: str, interface: str, member: str, signature: str = "", *body: str) -> Message:
        reply = await self._bus.call(
            Message(
                destination=_BLUEZ, path=path, interface=interface, member=member, signature=signature, body=list(body)
            )
        )
        if reply.message_type is MessageType.ERROR:
            raise BluezError(member, reply.error_name)
        return reply
