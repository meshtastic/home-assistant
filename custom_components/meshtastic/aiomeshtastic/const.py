# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

import logging
from typing import Any


class Undefined:
    def __nonzero__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "..."


UNDEFINED: Any = Undefined()  # Any: it is the default of float-typed parameters
LOGGER = logging.getLogger(__package__)

# seconds between two texts; from 2.7 on, PhoneAPI::handleToRadioPacket in the firmware refuses a text within
# TWO_SECONDS_MS of the last one, counted from when they arrive at the radio
TEXT_MESSAGE_INTERVAL = 2.5
