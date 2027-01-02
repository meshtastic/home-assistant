# SPDX-FileCopyrightText: 2026 Yevhen Fastiuk
#
# SPDX-License-Identifier: MIT

"""Pairing with a fixed PIN through BlueZ: who is given the PIN, and what is left behind."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("dbus_fast", reason="installed on Linux only")

from dbus_fast import Message, MessageType, Variant

from custom_components.meshtastic.aiomeshtastic.connection import bluez_pairing
from custom_components.meshtastic.aiomeshtastic.connection.bluetooth import BluetoothConnection
from custom_components.meshtastic.aiomeshtastic.connection.bluez_pairing import BluezError, pair_with_pin
from custom_components.meshtastic.aiomeshtastic.connection.errors import (
    ClientApiConnectionError,
    ClientApiPairingError,
)

RADIO = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF"
OTHER_DEVICE = "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_00"
BLUEZ = ":1.5"
RADIO_SERVICE = BluetoothConnection.BTM_SERVICE_UUID
PIN = "123456"


class FakeBus:
    """BlueZ with one radio, as seen from the D-Bus connection the pairing opens."""

    def __init__(self, *, paired: bool = False, connected: bool = False, service: str = RADIO_SERVICE) -> None:
        self.properties: dict[str, Any] = {"Paired": paired, "Connected": connected, "UUIDs": [service]}
        self.asks: list[Message] = [agent_call("RequestPasskey", "o", RADIO)]
        self.link_errors: list[str] = []
        self.pair_error: str | None = None
        self.polls_until_rediscovered = 2
        self.calls: list[tuple[Any, ...]] = []
        self.answers: list[Message | None] = []
        self.handler: Any = None
        self.disconnected = False

    async def connect(self) -> FakeBus:
        return self

    def disconnect(self) -> None:
        self.disconnected = True

    def add_message_handler(self, handler: Any) -> None:
        self.handler = handler

    async def call(self, message: Message) -> Message:
        if message.member == "Get":
            return self._get(message)
        self.calls.append((message.member, message.path, *message.body))
        if message.member == "RemoveDevice":
            self.properties = {}
        if message.member == "Pair":
            if self.link_errors:
                return reply(message, error=self.link_errors.pop(0))
            self.answers = [self.handler(ask) for ask in self.asks]
            return reply(message, error=self.pair_error)
        return reply(message)

    def _get(self, message: Message) -> Message:
        if not self.properties:
            self.polls_until_rediscovered -= 1
            if self.polls_until_rediscovered:
                return reply(message, error="org.freedesktop.DBus.Error.UnknownObject")
            self.properties = {"Paired": False, "Connected": False}
        value = self.properties[message.body[1]]
        return reply(message, "v", Variant("b" if isinstance(value, bool) else "as", value))

    @property
    def members(self) -> list[str]:
        return [call[0] for call in self.calls]


def reply(message: Message, signature: str = "", *body: Any, error: str | None = None) -> Message:
    return Message(
        message_type=MessageType.ERROR if error else MessageType.METHOD_RETURN,
        reply_serial=message.serial or 1,
        sender=BLUEZ,
        error_name=error,
        signature=signature,
        body=list(body),
    )


def agent_call(member: str, signature: str = "", *body: Any, sender: str = BLUEZ) -> Message:
    return Message(
        path="/org/meshtastic/pairing_agent",
        interface="org.bluez.Agent1",
        member=member,
        signature=signature,
        body=list(body),
        sender=sender,
        serial=7,
    )


async def pair(bus: FakeBus, pin: str = PIN, **kwargs: Any) -> None:
    with (
        patch.object(bluez_pairing, "MessageBus", lambda **_: bus),
        patch.object(bluez_pairing, "_RETRY_INTERVAL", 0),
    ):
        await pair_with_pin(RADIO, pin, **kwargs)


@pytest.mark.parametrize(("pin", "passkey"), [(PIN, 123456), ("000042", 42)])
async def test_the_radio_is_given_the_pin(pin: str, passkey: int) -> None:
    bus = FakeBus()

    await pair(bus, pin)

    # no RequestDefaultAgent: the agent must stay out of every other pairing on the host
    assert bus.calls == [
        ("RegisterAgent", "/org/bluez", "/org/meshtastic/pairing_agent", "KeyboardOnly"),
        ("Pair", RADIO),
    ]
    assert [(answer.message_type, answer.body) for answer in bus.answers] == [(MessageType.METHOD_RETURN, [passkey])]
    assert bus.disconnected


async def test_a_paired_radio_is_left_alone() -> None:
    bus = FakeBus(paired=True)

    await pair(bus)

    assert bus.calls == []
    assert bus.disconnected


@pytest.mark.parametrize("paired", [True, False])
async def test_the_device_is_forgotten_on_request(*, paired: bool) -> None:
    bus = FakeBus(paired=paired, connected=True)

    await pair(bus, replace_bond=True)

    assert bus.calls[0] == ("RemoveDevice", "/org/bluez/hci0", RADIO)
    assert bus.members == ["RemoveDevice", "RegisterAgent", "Pair"]
    assert bus.polls_until_rediscovered == 0


async def test_the_bond_of_another_kind_of_device_is_kept() -> None:
    bus = FakeBus(paired=True, service="0000110b-0000-1000-8000-00805f9b34fb")

    with pytest.raises(ClientApiPairingError, match="not a Meshtastic radio"):
        await pair(bus, replace_bond=True)

    assert bus.calls == []


async def test_a_device_bluez_has_forgotten_is_waited_for() -> None:
    bus = FakeBus()
    bus.properties = {}

    await pair(bus)

    assert bus.members == ["RegisterAgent", "Pair"]
    assert bus.polls_until_rediscovered == 0


async def test_an_open_link_is_closed_before_pairing() -> None:
    bus = FakeBus(connected=True)

    await pair(bus)

    assert bus.members == ["RegisterAgent", "Disconnect", "Pair"]


@pytest.mark.parametrize("error", ["ConnectionAttemptFailed", "InProgress", "AuthenticationCanceled"])
async def test_pairing_is_repeated_until_there_is_a_link(error: str) -> None:
    bus = FakeBus()
    bus.link_errors = [f"org.bluez.Error.{error}"] * 2

    await pair(bus)

    assert bus.members == ["RegisterAgent", "Pair", "Pair", "Pair"]


@pytest.mark.parametrize(
    ("error", "passkey_asked"),
    [("AuthenticationFailed", True), ("AuthenticationRejected", False), ("ConnectionAttemptFailed", True)],
)
async def test_a_wrong_pin_is_reported_without_repeating_it(error: str, *, passkey_asked: bool) -> None:
    bus = FakeBus()
    bus.pair_error = f"org.bluez.Error.{error}"
    if not passkey_asked:
        bus.asks = []

    with pytest.raises(ClientApiPairingError) as raised:
        await pair(bus)

    assert PIN not in f"{raised.value!r} {raised.value.__cause__!r}"
    assert bus.members.count("Pair") == 1
    assert bus.disconnected


async def test_a_radio_out_of_reach_is_not_reported_as_a_wrong_pin() -> None:
    bus = FakeBus()
    bus.asks = []
    bus.pair_error = "org.bluez.Error.ConnectionAttemptFailed"

    with (
        patch.object(bluez_pairing, "_PAIR_TIMEOUT", 0.01),
        pytest.raises(ClientApiConnectionError, match="could not be reached") as raised,
    ):
        await pair(bus)

    assert not isinstance(raised.value, ClientApiPairingError)
    assert bus.disconnected


async def test_an_unexpected_answer_is_not_repeated() -> None:
    bus = FakeBus()
    bus.link_errors = ["org.bluez.Error.NotReady"]

    with pytest.raises(BluezError, match="NotReady"):
        await pair(bus)

    assert bus.members.count("Pair") == 1


async def test_a_radio_that_does_not_ask_for_the_pin_is_refused_and_its_bond_removed() -> None:
    bus = FakeBus()
    bus.asks = []

    with pytest.raises(ClientApiPairingError, match="without asking for the PIN"):
        await pair(bus)

    assert bus.calls[-1] == ("RemoveDevice", "/org/bluez/hci0", RADIO)


@pytest.mark.parametrize(
    "ask",
    [
        agent_call("RequestPasskey", "o", OTHER_DEVICE),
        agent_call("RequestPasskey", "o", RADIO, sender=":1.99"),
        agent_call("RequestPinCode", "o", RADIO),
        agent_call("RequestConfirmation", "ou", RADIO, 1),
        agent_call("RequestAuthorization", "o", RADIO),
        agent_call("AuthorizeService", "os", RADIO, "1108"),
    ],
    ids=["other-device", "other-program", "pin-code", "confirmation", "just-works", "service"],
)
async def test_nothing_but_the_passkey_of_this_radio_is_answered(ask: Message) -> None:
    bus = FakeBus()
    bus.asks = [ask]

    with pytest.raises(ClientApiPairingError):
        await pair(bus)

    assert [answer.error_name for answer in bus.answers] == ["org.bluez.Error.Rejected"]


async def test_messages_for_others_are_not_handled() -> None:
    bus = FakeBus()
    bus.asks.append(Message(path="/", interface="org.example", member="Ping", sender=":1.99", serial=1))

    await pair(bus)

    assert bus.answers[-1] is None


async def test_a_pairing_that_never_ends_is_given_up() -> None:
    bus = FakeBus(paired=True)
    bus.polls_until_rediscovered = -1

    with patch.object(bluez_pairing, "_PAIR_TIMEOUT", 0.01), pytest.raises(ClientApiConnectionError):
        await pair(bus, replace_bond=True)

    assert bus.disconnected
