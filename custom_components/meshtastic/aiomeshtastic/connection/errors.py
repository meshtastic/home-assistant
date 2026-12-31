# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from custom_components.meshtastic.aiomeshtastic.errors import MeshtasticError


class ClientApiConnectionError(MeshtasticError):
    pass


class ClientApiConnectionInterruptedError(ClientApiConnectionError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or "Connection interrupted")


class ClientApiListenInterruptedError(ClientApiConnectionInterruptedError):
    pass


class ClientApiNotConnectedError(ClientApiConnectionError):
    def __init__(self) -> None:
        super().__init__("Not connected")


class ClientApiConnectFailedError(ClientApiConnectionError):
    def __init__(self) -> None:
        super().__init__("Connect failed")


class ClientApiDisconnectFailedError(ClientApiConnectionError):
    def __init__(self) -> None:
        super().__init__("Disconnect failed")


class ClientApiPairingError(ClientApiConnectionError):
    """The radio did not pair with the PIN it was given."""
