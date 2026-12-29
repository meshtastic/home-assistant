# SPDX-FileCopyrightText: 2026 Yevhen Fastiuk
#
# SPDX-License-Identifier: MIT

"""
Password for the TCP proxy, asked for with the lockdown messages of the phone API.

Hardened firmware (MESHTASTIC_LOCKDOWN, PhoneAPI::handleLockdownAuthInline) authorizes each
connection with a passphrase: it reports LockdownStatus LOCKED and the client answers with
AdminMessage.lockdown_auth. The phone apps show a prompt for it on any transport, so the proxy
speaks the same exchange. The password itself never reaches the radio.
"""

import hmac
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from google.protobuf import message

from custom_components.meshtastic.aiomeshtastic.protobuf import admin_pb2, mesh_pb2, portnums_pb2
from custom_components.meshtastic.const import LOGGER

_LOGGER = LOGGER.getChild(__name__)

# LockdownAuth.passphrase carries at most 32 bytes
PASSWORD_MAX_BYTES = 32
PASSWORD_MIN_BYTES = 8

# wrong passwords an address may send before it has to wait
_FREE_FAILURES = 3
_BACKOFF_BASE_S = 5
_BACKOFF_MAX_S = 300
# a forgotten address starts over, so keep more than one attacker is likely to hold
_MAX_TRACKED_ADDRESSES = 1024
# connections that have not sent the password yet, in total and from one address
_MAX_LOCKED = 32
_MAX_LOCKED_PER_ADDRESS = 4

_State = mesh_pb2.LockdownStatus.State


def lockdown_auth_of(to_radio: mesh_pb2.ToRadio) -> admin_pb2.LockdownAuth | None:
    """Return the lockdown command a client sent, whichever node it is addressed to."""
    if not to_radio.HasField("packet") or not to_radio.packet.HasField("decoded"):
        return None
    if to_radio.packet.decoded.portnum != portnums_pb2.PortNum.ADMIN_APP:
        return None
    admin = admin_pb2.AdminMessage()
    try:
        admin.ParseFromString(to_radio.packet.decoded.payload)
    except message.DecodeError:
        return None
    return admin.lockdown_auth if admin.HasField("lockdown_auth") else None


def lockdown_status(state: _State.ValueType, *, reason: str = "", backoff: int = 0) -> mesh_pb2.FromRadio:
    return mesh_pb2.FromRadio(
        lockdown_status=mesh_pb2.LockdownStatus(state=state, lock_reason=reason, backoff_seconds=backoff)
    )


class PasswordGate:
    """Checks passwords, slows down an address that keeps guessing and limits who may wait to try."""

    def __init__(self, password: str, clock: Callable[[], float] = time.monotonic) -> None:
        self._password = password.encode()
        self._clock = clock
        # address -> wrong passwords so far and when the next one is looked at
        self._failures: dict[str, tuple[int, float]] = {}
        self._locked: list[str] = []

    @contextmanager
    def waiting(self, address: str) -> Iterator[None]:
        """Count a connection that has not sent the password yet, refusing it when there are too many."""
        if len(self._locked) >= _MAX_LOCKED or self._locked.count(address) >= _MAX_LOCKED_PER_ADDRESS:
            msg = "Too many connections without the password"
            raise ConnectionRefusedError(msg)
        self._locked.append(address)
        try:
            yield
        finally:
            self._locked.remove(address)

    def check(self, address: str, auth: admin_pb2.LockdownAuth) -> mesh_pb2.FromRadio:
        """Answer a lockdown command; only UNLOCKED lets the client in."""
        failures, retry_at = self._failures.get(address, (0, 0.0))
        wait = retry_at - self._clock()
        if wait > 0:
            # not compared, so waiting out the delay is the only way to learn anything
            return lockdown_status(_State.UNLOCK_FAILED, backoff=int(wait) + 1)

        if auth.lock_now or auth.disable:
            # set in Home Assistant, so a client cannot turn it off; not compared, so not a guess either
            return lockdown_status(_State.UNLOCK_FAILED)

        if hmac.compare_digest(auth.passphrase, self._password):
            self._failures.pop(address, None)
            return lockdown_status(_State.UNLOCKED)

        _LOGGER.warning("Proxy client %s sent a wrong password", address)
        failures += 1
        backoff = 0
        if failures >= _FREE_FAILURES:
            backoff = min(_BACKOFF_BASE_S * 2 ** min(failures - _FREE_FAILURES, 10), _BACKOFF_MAX_S)
        if address not in self._failures and len(self._failures) >= _MAX_TRACKED_ADDRESSES:
            # make room by forgetting the address whose wait is over, or closest to it
            del self._failures[min(self._failures, key=lambda tracked: self._failures[tracked][1])]
        self._failures[address] = (failures, self._clock() + backoff)
        return lockdown_status(_State.UNLOCK_FAILED, backoff=backoff)
