# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
# SPDX-FileCopyrightText: 2025 Ovidiu D. Nițan @ov1d1u
#
# SPDX-License-Identifier: MIT

import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

import probatio as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    device_registry as dr,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
)

from .aiomeshtastic import MeshInterface
from .aiomeshtastic.interface import TelemetryType
from .api import MeshtasticApiClient
from .channel_identity import async_current_channel_index, async_same_channel_index
from .chat import DATA_CHAT, channel_conversation, node_conversation
from .const import (
    ATTR_SERVICE_BROADCAST_CHANNEL_MESSAGE_DATA_CHANNEL,
    ATTR_SERVICE_BROADCAST_CHANNEL_MESSAGE_DATA_MESSAGE,
    ATTR_SERVICE_DATA_ACCEPT_REPEAT,
    ATTR_SERVICE_DATA_ACK,
    ATTR_SERVICE_DATA_CHANNEL,
    ATTR_SERVICE_DATA_FROM,
    ATTR_SERVICE_DATA_HOP_LIMIT,
    ATTR_SERVICE_DATA_IS_REACTION,
    ATTR_SERVICE_DATA_REPLY_ID,
    ATTR_SERVICE_DATA_TO,
    ATTR_SERVICE_REQUEST_TELEMETRY_DATA_TYPE,
    ATTR_SERVICE_SEND_DIRECT_MESSAGE_DATA_MESSAGE,
    ATTR_SERVICE_SEND_TEXT_DATA_SENT_BY,
    ATTR_SERVICE_SEND_TEXT_DATA_TEXT,
    CHAT_SENT_BY_MAX_LENGTH,
    DOMAIN,
    LOGGER,
    SERVICE_BROADCAST_CHANNEL_MESSAGE,
    SERVICE_REQUEST_POSITION,
    SERVICE_REQUEST_TELEMETRY,
    SERVICE_REQUEST_TRACEROUTE,
    SERVICE_SEND_DIRECT_MESSAGE,
    SERVICE_SEND_TEXT,
    STATE_ATTRIBUTE_CHANNEL_INDEX,
)
from .data import DATA_COMPONENT, MeshtasticConfigEntry
from .renumber import gateway_entity_nums, known_gateway_node_num

# a mesh packet id is never 0; 0 in the protobuf means "not a reply", so it would send a plain message or a reaction to
# no message
_REPLY_ID_SCHEMA = vol.All(vol.Coerce(int), vol.Range(min=1))
# the firmware hop limit is three bits, so 7 is the most a message can ask for
_HOP_LIMIT_SCHEMA = vol.All(vol.Coerce(int), vol.Range(min=0, max=7))


def _validate_hop_limit(value: Any) -> int:
    # converting first would silently turn -0.5 into 0, 7.9 into 7 and true into 1, sending with a
    # different limit than the automation asked for; a boolean is an int subclass, so it goes first
    msg = "hop_limit must be a whole number from 0 to 7"
    if isinstance(value, bool):
        raise vol.Invalid(msg)
    if isinstance(value, float):
        if not value.is_integer():
            raise vol.Invalid(msg)
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            raise vol.Invalid(msg) from None
    if isinstance(value, int):
        return value
    raise vol.Invalid(msg)


# the firmware hop limit is three bits, so 7 is the most a message can ask for
_HOP_LIMIT_SCHEMA = vol.All(_validate_hop_limit, vol.Range(min=0, max=7))


def _validate_hop_limit_ack(data: dict[str, Any]) -> dict[str, Any]:
    # a hop limit of 0 on the wire is the same as leaving it out: without an acknowledgement only direct
    # neighbours receive the message, but firmware fills in the radio's configured limit when an
    # acknowledgement is requested, so zero hops and an acknowledgement cannot both be honoured
    if data.get(ATTR_SERVICE_DATA_HOP_LIMIT) == 0 and data.get(ATTR_SERVICE_DATA_ACK):
        msg = (
            "hop_limit 0 cannot be combined with an acknowledgement; set ack to false or use a hop limit of at least 1"
        )
        raise vol.Invalid(msg)
    return data


SERVICE_SEND_TEXT_SCHEMA: vol.All[dict[str, Any]] = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_SERVICE_SEND_TEXT_DATA_TEXT): cv.string,
            vol.Optional(ATTR_SERVICE_DATA_TO): cv.string,
            vol.Optional(ATTR_SERVICE_DATA_FROM): cv.string,
            vol.Optional(ATTR_SERVICE_DATA_CHANNEL): cv.string,
            vol.Required(ATTR_SERVICE_DATA_ACK, default=False): cv.boolean,
            vol.Optional(ATTR_SERVICE_DATA_ACCEPT_REPEAT, default=False): cv.boolean,
            vol.Optional(ATTR_SERVICE_SEND_TEXT_DATA_SENT_BY): vol.All(
                cv.string, vol.Length(max=CHAT_SENT_BY_MAX_LENGTH)
            ),
            vol.Optional(ATTR_SERVICE_DATA_REPLY_ID): _REPLY_ID_SCHEMA,
            vol.Optional(ATTR_SERVICE_DATA_IS_REACTION, default=False): cv.boolean,
            vol.Optional(ATTR_SERVICE_DATA_HOP_LIMIT): _HOP_LIMIT_SCHEMA,
        }
    ),
    _validate_hop_limit_ack,
)

SERVICE_SEND_DIRECT_MESSAGE_SCHEMA: vol.All[dict[str, Any]] = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_SERVICE_DATA_TO): cv.string,
            vol.Required(ATTR_SERVICE_SEND_DIRECT_MESSAGE_DATA_MESSAGE): cv.string,
            vol.Required(ATTR_SERVICE_DATA_ACK, default=True): cv.boolean,
            vol.Optional(ATTR_SERVICE_DATA_ACCEPT_REPEAT, default=False): cv.boolean,
            vol.Optional(ATTR_SERVICE_DATA_REPLY_ID): _REPLY_ID_SCHEMA,
            vol.Optional(ATTR_SERVICE_DATA_IS_REACTION, default=False): cv.boolean,
            vol.Optional(ATTR_SERVICE_DATA_HOP_LIMIT): _HOP_LIMIT_SCHEMA,
        }
    ),
    _validate_hop_limit_ack,
)

SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA: vol.All[dict[str, Any]] = vol.All(
    vol.Schema(
        {
            vol.Required(ATTR_SERVICE_BROADCAST_CHANNEL_MESSAGE_DATA_CHANNEL): cv.string,
            vol.Required(ATTR_SERVICE_BROADCAST_CHANNEL_MESSAGE_DATA_MESSAGE): cv.string,
            vol.Required(ATTR_SERVICE_DATA_ACK, default=True): cv.boolean,
            vol.Optional(ATTR_SERVICE_DATA_REPLY_ID): _REPLY_ID_SCHEMA,
            vol.Optional(ATTR_SERVICE_DATA_IS_REACTION, default=False): cv.boolean,
            vol.Optional(ATTR_SERVICE_DATA_HOP_LIMIT): _HOP_LIMIT_SCHEMA,
        }
    ),
    _validate_hop_limit_ack,
)

SERVICE_BASE_REQUEST_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_SERVICE_DATA_FROM): cv.string,
        vol.Required(ATTR_SERVICE_DATA_TO): cv.string,
    }
)

SERVICE_REQUEST_TELEMETRY_SCHEMA = SERVICE_BASE_REQUEST_SCHEMA.extend(
    {
        vol.Required(ATTR_SERVICE_REQUEST_TELEMETRY_DATA_TYPE): SelectSelector(
            SelectSelectorConfig(options=[str(v) for v in TelemetryType], translation_key="telemetry_type_selector")
        ),
    }
)

SERVICE_REQUEST_POSITION_SCHEMA = SERVICE_BASE_REQUEST_SCHEMA.extend({})
SERVICE_REQUEST_TRACEROUTE_SCHEMA = SERVICE_BASE_REQUEST_SCHEMA.extend({})

_SERVICE_CANT_HANDLE_RESPONSE = object()
_DEVICE_ID = re.compile(r"[0-9a-f]{32}")
_ServiceHandler = Callable[[ServiceCall], Awaitable[ServiceResponse | object]]
_ServiceImplementation = Callable[[ServiceCall, int, int | None], Awaitable[Mapping[str, Any] | None]]
_service_handlers: dict[str, dict[str, _ServiceHandler]] = defaultdict(dict)
_gateway_nums: dict[str, int] = {}

SUPPORTED_SERVICES = {
    SERVICE_SEND_TEXT: SupportsResponse.OPTIONAL,
    SERVICE_SEND_DIRECT_MESSAGE: SupportsResponse.NONE,
    SERVICE_BROADCAST_CHANNEL_MESSAGE: SupportsResponse.NONE,
    SERVICE_REQUEST_TELEMETRY: SupportsResponse.OPTIONAL,
    SERVICE_REQUEST_POSITION: SupportsResponse.OPTIONAL,
    SERVICE_REQUEST_TRACEROUTE: SupportsResponse.OPTIONAL,
}

SERVICE_TO_SCHEMA: dict[str, vol.Schema | vol.All[Any]] = {
    SERVICE_SEND_TEXT: SERVICE_SEND_TEXT_SCHEMA,
    SERVICE_SEND_DIRECT_MESSAGE: SERVICE_SEND_DIRECT_MESSAGE_SCHEMA,
    SERVICE_BROADCAST_CHANNEL_MESSAGE: SERVICE_BROADCAST_CHANNEL_MESSAGE_SCHEMA,
    SERVICE_REQUEST_TELEMETRY: SERVICE_REQUEST_TELEMETRY_SCHEMA,
    SERVICE_REQUEST_POSITION: SERVICE_REQUEST_POSITION_SCHEMA,
    SERVICE_REQUEST_TRACEROUTE: SERVICE_REQUEST_TRACEROUTE_SCHEMA,
}


async def async_setup_services(hass: HomeAssistant) -> None:
    # handler that forwards service call to appropriate handler from config entry
    async def handle_service_call(call: ServiceCall) -> ServiceResponse:
        for handler in [handlers.get(call.service, None) for handlers in _service_handlers.values()]:
            assert handler is not None  # noqa: S101 - called on the next line
            res = await handler(call)
            if res != _SERVICE_CANT_HANDLE_RESPONSE:
                return cast("ServiceResponse", res)

        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")

    for service, supports_response in SUPPORTED_SERVICES.items():
        hass.services.async_register(
            DOMAIN,
            service,
            handle_service_call,
            schema=SERVICE_TO_SCHEMA[service],
            supports_response=supports_response,
        )


async def async_register_gateway(hass: HomeAssistant, entry: MeshtasticConfigEntry) -> None:
    client = entry.runtime_data.client

    # register gateway specific handlers for service
    await _setup_service_send_text_handler(hass, entry, client)
    await _setup_service_send_direct_message_handler(hass, entry, client)
    await _setup_service_broadcast_channel_message_handler(hass, entry, client)
    await _setup_service_request_telemetry_handler(hass, entry, client)
    await _setup_service_request_position_handler(hass, entry, client)
    await _setup_service_request_traceroute_handler(hass, entry, client)


async def async_unregister_gateway(entry: MeshtasticConfigEntry) -> None:
    # the actions stay registered with no gateway loaded and answer with a validation error
    _service_handlers.pop(entry.entry_id, None)
    _gateway_nums.pop(entry.entry_id, None)


def _from_id(call: ServiceCall) -> str:
    return str(call.data.get(ATTR_SERVICE_DATA_FROM, "")).strip()


async def _channel_index_on_gateway(
    client: MeshtasticApiClient, owner: MeshtasticConfigEntry | None, index: int, entity_id: str, *, any_gateway: bool
) -> int | None:
    """Return the slot a channel entity's channel has on a gateway, None when the entity's own gateway is to send."""
    if owner is None:
        return index
    if owner.runtime_data.client is client:
        return await async_current_channel_index(owner, index)
    return None if any_gateway else await async_same_channel_index(client, owner, index, entity_id)


def _device_node_num(device: dr.DeviceEntry | dr.ChildDeviceEntry) -> int | None:
    return next((int(i[1]) for i in device.identifiers if i[0] == DOMAIN), None)


def _convert_device_id_to_node_id(hass: HomeAssistant, device_id: str) -> int | None:
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="device_not_found",
            translation_placeholders={"device_id": device_id},
        )

    return _device_node_num(device)


def _devices_for_sender(
    registry: dr.DeviceRegistry, device_id: str, *, include_composite_group: bool = False
) -> list[dr.DeviceEntry | dr.ChildDeviceEntry] | None:
    device = registry.async_get(device_id)
    if device is None:
        return None
    if isinstance(device, dr.ChildDeviceEntry):
        devices: list[dr.DeviceEntry | dr.ChildDeviceEntry] = [device]
        parent_devices = _devices_for_sender(
            registry, device.parent_device_id, include_composite_group=include_composite_group
        )
        if parent_devices is not None:
            devices.extend(parent_devices)
        return devices
    if device.is_composite_device:
        return list(registry.async_get_devices_for_composite_device_id(device_id))
    if include_composite_group and device.composite_device_id:
        return list(registry.async_get_devices_for_composite_device_id(device.composite_device_id)) or [device]
    return [device]


def _device_node_nums(device: dr.DeviceEntry | dr.ChildDeviceEntry) -> set[int]:
    return {int(identifier[1]) for identifier in device.identifiers if identifier[0] == DOMAIN}


def _proven_gateway_nums(hass: HomeAssistant) -> dict[str, int]:
    proven: dict[str, int] = {}
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=True):
        data = getattr(entry, "runtime_data", None)
        if entry.entry_id in _gateway_nums and data is not None and data.proven_gateway_num is not None:
            proven[entry.entry_id] = data.proven_gateway_num
    return proven


def _resolve_sender_by_num(
    devices: list[dr.DeviceEntry | dr.ChildDeviceEntry], gateway_num: int, proven: Mapping[str, int]
) -> str | None:
    # only a record owned by an entry proven to be this radio can name the
    # sender: a peer record under another gateway, a record of another
    # integration, and a record left standing by a gateway that loaded on
    # this number without proving continuity name the radio without being
    # able to send from it
    owners = {
        device.config_entry_id
        for device in devices
        if gateway_num in _device_node_nums(device) and proven.get(device.config_entry_id) == gateway_num
    }
    if len(owners) > 1:
        # one id standing for the gateway devices of two entries at the same number names neither
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    if owners:
        return owners.pop()
    # those records leave the number itself to name the gateway, which it
    # can only do when one loaded gateway is proven to be that radio; with
    # none proven, a single loaded gateway at the number is still itself
    proven_entries = {
        entry_id
        for entry_id, proven_num in proven.items()
        if proven_num == gateway_num and _gateway_nums.get(entry_id) == gateway_num
    }
    if len(proven_entries) > 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    if proven_entries:
        return proven_entries.pop()
    loaded_entries = {entry_id for entry_id, num in _gateway_nums.items() if num == gateway_num}
    if len(loaded_entries) > 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    return loaded_entries.pop() if loaded_entries else None

def _devices_for_sender(
    registry: dr.DeviceRegistry, device_id: str, *, include_composite_group: bool = False
) -> list[dr.DeviceEntry | dr.ChildDeviceEntry] | None:
    device = registry.async_get(device_id)
    if device is None:
        return None
    if isinstance(device, dr.ChildDeviceEntry):
        devices: list[dr.DeviceEntry | dr.ChildDeviceEntry] = [device]
        parent_devices = _devices_for_sender(
            registry, device.parent_device_id, include_composite_group=include_composite_group
        )
        if parent_devices is not None:
            devices.extend(parent_devices)
        return devices
    if device.is_composite_device:
        return list(registry.async_get_devices_for_composite_device_id(device_id))
    if include_composite_group and device.composite_device_id:
        return list(registry.async_get_devices_for_composite_device_id(device.composite_device_id)) or [device]
    return [device]


def _device_node_nums(device: dr.DeviceEntry | dr.ChildDeviceEntry) -> set[int]:
    return {int(identifier[1]) for identifier in device.identifiers if identifier[0] == DOMAIN}


def _proven_gateway_nums(hass: HomeAssistant) -> dict[str, int]:
    proven: dict[str, int] = {}
    for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=True):
        data = getattr(entry, "runtime_data", None)
        if entry.entry_id in _gateway_nums and data is not None and data.proven_gateway_num is not None:
            proven[entry.entry_id] = data.proven_gateway_num
    return proven


def _resolve_sender_by_num(
    devices: list[dr.DeviceEntry | dr.ChildDeviceEntry], gateway_num: int, proven: Mapping[str, int]
) -> str | None:
    # only a record owned by an entry proven to be this radio can name the
    # sender: a peer record under another gateway, a record of another
    # integration, and a record left standing by a gateway that loaded on
    # this number without proving continuity name the radio without being
    # able to send from it
    owners = {
        device.config_entry_id
        for device in devices
        if gateway_num in _device_node_nums(device) and proven.get(device.config_entry_id) == gateway_num
    }
    if len(owners) > 1:
        # one id standing for the gateway devices of two entries at the same number names neither
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    if owners:
        return owners.pop()
    # those records leave the number itself to name the gateway, which it
    # can only do when one loaded gateway is proven to be that radio; with
    # none proven, a single loaded gateway at the number is still itself
    proven_entries = {
        entry_id
        for entry_id, proven_num in proven.items()
        if proven_num == gateway_num and _gateway_nums.get(entry_id) == gateway_num
    }
    if len(proven_entries) > 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    if proven_entries:
        return proven_entries.pop()
    loaded_entries = {entry_id for entry_id, num in _gateway_nums.items() if num == gateway_num}
    if len(loaded_entries) > 1:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    return loaded_entries.pop() if loaded_entries else None

def _reject_unloaded_gateway_selector(
    hass: HomeAssistant,
    devices: list[dr.DeviceEntry | dr.ChildDeviceEntry],
    *,
    entity_owner_id: str | None = None,
    entity_unique_id: str | None = None,
) -> None:
    # a selector naming a known gateway whose entry is unloaded must not
    # fall back to another loaded gateway at the same number: that would
    # send on the wrong mesh. A peer record names a different radio than
    # its entry's gateway, so it keeps the number fallback below
    if (
        entity_owner_id is not None
        and entity_owner_id not in _gateway_nums
        and entity_unique_id is not None
        and gateway_entity_nums(entity_owner_id, [entity_unique_id])
    ):
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    entries = {entry.entry_id: entry for entry in hass.config_entries.async_entries(DOMAIN, include_ignore=True)}
    for device in devices:
        entry = entries.get(device.config_entry_id)
        if (
            entry is not None
            and entry.entry_id not in _gateway_nums
            and known_gateway_node_num(hass, entry) in _device_node_nums(device)
        ):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")


def _resolve_sender_entry(
    hass: HomeAssistant,
    devices: list[dr.DeviceEntry | dr.ChildDeviceEntry],
    *,
    entity_owner_id: str | None = None,
    entity_unique_id: str | None = None,
    primary_device: dr.DeviceEntry | dr.ChildDeviceEntry | None = None,
) -> str | None:
    """Return the entry whose gateway a device or entity selector names, None when it names no loaded gateway."""
    proven = _proven_gateway_nums(hass)
    named_nums = set().union(*(_device_node_nums(device) for device in devices)) if devices else set()
    matched_nums = named_nums & set(_gateway_nums.values())
    if entity_owner_id is not None:
        owner_num = _gateway_nums.get(entity_owner_id)
        primary_nums = _device_node_nums(primary_device) if primary_device is not None else set()
        primary_matched = primary_nums & set(_gateway_nums.values())
        # a gateway or channel entity names its own gateway, even when the
        # merged device it sits on also holds a record of another gateway;
        # an entity of a peer node names that node instead, so an automation
        # naming the peer keeps sending through the gateway it names. This
        # comes before the unloaded check, so a retained record of an
        # unloaded gateway in the same merged device cannot veto it
        if owner_num is not None and proven.get(entity_owner_id) == owner_num and primary_matched == {owner_num}:
            return entity_owner_id
    _reject_unloaded_gateway_selector(hass, devices, entity_owner_id=entity_owner_id, entity_unique_id=entity_unique_id)
    if primary_device is not None:
        # an entity whose device carries a Meshtastic number no loaded
        # gateway owns, on a record no Meshtastic entry owns, names a
        # gateway that was removed: refusing it keeps the single-gateway
        # fallback from sending through the gateway that remains. A peer
        # record an entry owns keeps the number fallback below
        meshtastic_entries = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN, include_ignore=True)}
        if any(
            _device_node_nums(device) - set(_gateway_nums.values())
            for device in devices
            if device.config_entry_id not in meshtastic_entries
        ):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    if entity_owner_id is not None:
        if len(matched_nums) > 1:
            if len(primary_matched) == 1 and owner_num not in primary_matched:
                return _resolve_sender_by_num(devices, primary_matched.pop(), proven)
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    elif len(matched_nums) > 1:
        # a composite standing for two loaded gateways names neither, however
        # the records in it are owned; filtering by number first would let
        # setup order pick the radio
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_gateway_for_request")
    if not matched_nums:
        return None
    return _resolve_sender_by_num(devices, matched_nums.pop(), proven)


def _is_sender_device(hass: HomeAssistant, registry: dr.DeviceRegistry, entry_id: str, device_id: str) -> bool:
    devices = _devices_for_sender(registry, device_id)
    if devices is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="device_not_found",
            translation_placeholders={"device_id": device_id},
        )
    return _resolve_sender_entry(hass, devices) == entry_id


def _is_sender(hass: HomeAssistant, entry_id: str, gateway_node: Mapping[str, Any], from_id: str) -> bool:
    """
    Return whether ``from_id`` names this gateway.

    A device or entity id keeps the config entry that owns it: two gateways can share a node number after
    renumbering, and reducing the id to that number would let the first gateway match. A text that is no id is
    ignored with a single gateway, as there is no other one it could mean. The id of a device that no longer
    exists may be that of a removed gateway, so it is refused.
    """
    if from_id.startswith("!"):
        return (gateway_node.get("user") or {}).get("id") == from_id
    if from_id.isnumeric():
        return int(from_id) == gateway_node["num"]
    registry = dr.async_get(hass)
    if _DEVICE_ID.fullmatch(from_id) or registry.async_get(from_id) is not None:
        return _is_sender_device(hass, registry, entry_id, from_id)

    entity = er.async_get(hass).async_get(from_id)
    device_id = entity.device_id if entity is not None else None
    devices = _devices_for_sender(registry, device_id, include_composite_group=True) if device_id else None
    if entity is not None and devices is not None and any(_device_node_nums(d) for d in devices):
        meshtastic_entries = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN, include_ignore=True)}
        # a Meshtastic entity names its gateway or the peer node it sits on;
        # another integration's entity names the gateway through the device
        # it sits on, whose composite group may hold the Meshtastic record
        resolved = _resolve_sender_entry(
            hass,
            devices,
            entity_owner_id=entity.config_entry_id if entity.config_entry_id in meshtastic_entries else None,
            entity_unique_id=entity.unique_id,
            primary_device=registry.async_get(device_id) if device_id else None,
        )
        if resolved is not None:
            return resolved == entry_id
    if len(hass.config_entries.async_entries(DOMAIN, include_ignore=False)) == 1:
        LOGGER.warning("Ignoring '%s' as the sender of an action: it does not name a gateway", from_id)
        return True
    return _convert_device_id_to_node_id(hass, device_id or from_id) == gateway_node["num"]


def _selected_entry_ids(hass: HomeAssistant, call: ServiceCall) -> set[str | None] | None:
    """
    Return the config entries the channel entity, or else the target device, belongs to; None selects nothing.

    ``from`` wins over both, so they select nothing when it is set. A device keeps its entry while another radio, not
    confirmed to be its gateway, is loaded there. Such an entry is not selected.
    """
    if _from_id(call):
        return None
    channel = str(call.data.get(ATTR_SERVICE_DATA_CHANNEL, ""))
    if channel and not channel.isnumeric():
        entity = er.async_get(hass).async_get(channel)
        if entity is None or hass.data[DATA_COMPONENT].get_entity(entity.entity_id) is None:
            return None
        return {entity.config_entry_id}

    to = str(call.data.get(ATTR_SERVICE_DATA_TO, ""))
    if to.isnumeric() or not to.isalnum():
        return None
    registry = dr.async_get(hass)
    device = registry.async_get(to)
    if not isinstance(device, dr.DeviceEntry):
        return None
    devices = registry.async_get_devices_for_composite_device_id(to) if device.is_composite_device else [device]
    entry_ids: set[str | None] = {
        entry.entry_id
        for entry in hass.config_entries.async_entries(DOMAIN)
        if (data := getattr(entry, "runtime_data", None)) is None or data.proven_gateway_num is not None
    }
    return entry_ids & {d.config_entry_id for d in devices if d.via_device_id is not None} or None


def _require_sent(*, sent: bool) -> None:
    if not sent:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="message_not_sent")


async def _build_default_handler(
    hass: HomeAssistant,
    entry: MeshtasticConfigEntry,
    client: MeshtasticApiClient,
    implementation: _ServiceImplementation,
) -> _ServiceHandler:
    entity_registry = er.async_get(hass)
    gateway_node = await client.async_get_own_node()

    async def _convert_entity_to_channel_index(entity_id: str, *, any_gateway: bool) -> int | None:
        entity = entity_registry.async_get(entity_id)
        if entity is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entity_not_found",
                translation_placeholders={"entity_id": entity_id},
            )

        channel_entity = hass.data[DATA_COMPONENT].get_entity(entity.entity_id)
        if channel_entity is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entity_not_found",
                translation_placeholders={"entity_id": entity.entity_id},
            )

        attributes = channel_entity.extra_state_attributes
        assert attributes is not None  # noqa: S101 - subscripted on the next line
        index = attributes[STATE_ATTRIBUTE_CHANNEL_INDEX]
        owner = hass.config_entries.async_get_entry(entity.config_entry_id) if entity.config_entry_id else None
        return await _channel_index_on_gateway(client, owner, index, entity.entity_id, any_gateway=any_gateway)

    async def handle_service_call(call: ServiceCall) -> ServiceResponse | object:  # noqa: PLR0912
        if (from_id := _from_id(call)) and not _is_sender(hass, entry.entry_id, gateway_node, from_id):
            return _SERVICE_CANT_HANDLE_RESPONSE
        selected_entry_ids = _selected_entry_ids(hass, call)
        if selected_entry_ids is not None and entry.entry_id not in selected_entry_ids:
            return _SERVICE_CANT_HANDLE_RESPONSE
        try:
            if ATTR_SERVICE_DATA_TO in call.data:
                to = call.data[ATTR_SERVICE_DATA_TO]
                if to.startswith("!"):
                    pass
                elif to.isnumeric():
                    to = int(to)
                elif to.isalnum():
                    to = int(cast("int", _convert_device_id_to_node_id(hass, to)))  # None raises TypeError, as before
            else:
                to = MeshInterface.BROADCAST_ADDR

            if ATTR_SERVICE_DATA_CHANNEL in call.data:
                channel = call.data[ATTR_SERVICE_DATA_CHANNEL]
                channel_index: int | None
                if isinstance(channel, int) or channel.isnumeric():
                    channel_index = int(channel)
                else:
                    channel_index = await _convert_entity_to_channel_index(channel, any_gateway=not from_id)
                    if channel_index is None:
                        return _SERVICE_CANT_HANDLE_RESPONSE
            else:
                channel_index = None

            response = await implementation(call, to, channel_index)

            if not call.return_response:
                return None

            service_response: dict[str, Any] = {"sent": {"from": gateway_node["num"], "to": to}}
            if response:
                service_response["data"] = response
            return service_response  # noqa: TRY300
        except HomeAssistantError:
            raise
        except Exception as e:
            LOGGER.warning("Error handling service call", exc_info=True)
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="service_call_failed") from e

    return handle_service_call


async def _setup_service_send_direct_message_handler(
    hass: HomeAssistant, entry: MeshtasticConfigEntry, client: MeshtasticApiClient
) -> None:
    device_registry = dr.async_get(hass)
    gateway_node = await client.async_get_own_node()

    async def handle_service_call(call: ServiceCall) -> ServiceResponse | object:
        device_id = call.data[ATTR_SERVICE_DATA_TO]
        device_entry = device_registry.async_get(device_id)
        if device_entry is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="device_not_found",
                translation_placeholders={"device_id": device_id},
            )

        to_node_id = next((int(i[1]) for i in device_entry.identifiers if i[0] == DOMAIN), None)
        parent_device_id = (
            device_entry.via_device_id if isinstance(device_entry, dr.DeviceEntry) else device_entry.parent_device_id
        )
        if parent_device_id:
            gateway_device_entry = device_registry.async_get(parent_device_id)
            assert gateway_device_entry is not None  # noqa: S101 - dereferenced on the next line
            gateway_node_id = next((int(i[1]) for i in gateway_device_entry.identifiers if i[0] == DOMAIN), None)
            if gateway_node_id != gateway_node["num"]:
                return _SERVICE_CANT_HANDLE_RESPONSE
        elif _gateway_nums.get(device_entry.config_entry_id) == to_node_id:
            # the selected device is a gateway itself, so that gateway cannot be the sender; another
            # gateway sends instead, unless there is none or the user has to choose between several
            senders = [num for num in _gateway_nums.values() if num != to_node_id]
            if not senders:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="direct_message_to_self")
            if len(senders) > 1:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="direct_message_choose_sender")
            if to_node_id == gateway_node["num"]:
                return _SERVICE_CANT_HANDLE_RESPONSE
        if to_node_id == gateway_node["num"]:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="direct_message_to_self")

        text = call.data[ATTR_SERVICE_SEND_DIRECT_MESSAGE_DATA_MESSAGE]
        sent = await client.send_text(
            text=text,
            destination_id=cast("int", to_node_id),  # None is passed through as before
            want_ack=call.data[ATTR_SERVICE_DATA_ACK],
            reply_id=call.data.get(ATTR_SERVICE_DATA_REPLY_ID, None),
            is_reaction=call.data.get(ATTR_SERVICE_DATA_IS_REACTION, False),
            accept_repeat=call.data[ATTR_SERVICE_DATA_ACCEPT_REPEAT],
            hop_limit=call.data.get(ATTR_SERVICE_DATA_HOP_LIMIT),
        )
        _require_sent(sent=sent)
        return None

    _gateway_nums[entry.entry_id] = gateway_node["num"]
    _service_handlers[entry.entry_id][SERVICE_SEND_DIRECT_MESSAGE] = handle_service_call


async def _setup_service_broadcast_channel_message_handler(
    hass: HomeAssistant, entry: MeshtasticConfigEntry, client: MeshtasticApiClient
) -> None:
    entity_registry = er.async_get(hass)

    async def handle_service_call(call: ServiceCall) -> ServiceResponse | object:
        channel = call.data[ATTR_SERVICE_BROADCAST_CHANNEL_MESSAGE_DATA_CHANNEL]
        entity_entry = entity_registry.async_get(channel)
        if entity_entry is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entity_not_found",
                translation_placeholders={"entity_id": channel},
            )

        channel_entity = hass.data[DATA_COMPONENT].get_entity(entity_entry.entity_id)
        if channel_entity is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entity_not_found",
                translation_placeholders={"entity_id": entity_entry.entity_id},
            )

        if entity_entry.config_entry_id != entry.entry_id:
            return _SERVICE_CANT_HANDLE_RESPONSE

        attributes = channel_entity.extra_state_attributes
        assert attributes is not None  # noqa: S101 - subscripted below
        text = call.data[ATTR_SERVICE_BROADCAST_CHANNEL_MESSAGE_DATA_MESSAGE]
        channel_index = await async_current_channel_index(entry, attributes[STATE_ATTRIBUTE_CHANNEL_INDEX])

        sent = await client.send_text(
            text=text,
            channel_index=channel_index,
            want_ack=call.data[ATTR_SERVICE_DATA_ACK],
            reply_id=call.data.get(ATTR_SERVICE_DATA_REPLY_ID, None),
            is_reaction=call.data.get(ATTR_SERVICE_DATA_IS_REACTION, False),
            hop_limit=call.data.get(ATTR_SERVICE_DATA_HOP_LIMIT),
        )
        _require_sent(sent=sent)
        return None

    _service_handlers[entry.entry_id][SERVICE_BROADCAST_CHANNEL_MESSAGE] = handle_service_call


async def _setup_service_request_telemetry_handler(
    hass: HomeAssistant, entry: MeshtasticConfigEntry, client: MeshtasticApiClient
) -> None:
    async def handler(call: ServiceCall, to: int, _: int | None) -> Mapping[str, Any]:
        metric_type = next(t for t in TelemetryType if t.value == call.data[ATTR_SERVICE_REQUEST_TELEMETRY_DATA_TYPE])
        return await entry.runtime_data.client.request_telemetry(to, metric_type)

    _service_handlers[entry.entry_id][SERVICE_REQUEST_TELEMETRY] = await _build_default_handler(
        hass, entry, client, handler
    )


async def _setup_service_request_position_handler(
    hass: HomeAssistant, entry: MeshtasticConfigEntry, client: MeshtasticApiClient
) -> None:
    async def handler(call: ServiceCall, to: int, channel_index: int | None) -> Mapping[str, Any]:  # noqa: ARG001
        return await entry.runtime_data.client.request_position(to)

    _service_handlers[entry.entry_id][SERVICE_REQUEST_POSITION] = await _build_default_handler(
        hass, entry, client, handler
    )


async def _setup_service_request_traceroute_handler(
    hass: HomeAssistant, entry: MeshtasticConfigEntry, client: MeshtasticApiClient
) -> None:
    async def handler(call: ServiceCall, to: int, channel_index: int | None) -> Mapping[str, Any]:  # noqa: ARG001
        return await entry.runtime_data.client.request_traceroute(to)

    _service_handlers[entry.entry_id][SERVICE_REQUEST_TRACEROUTE] = await _build_default_handler(
        hass, entry, client, handler
    )


async def _setup_service_send_text_handler(
    hass: HomeAssistant, entry: MeshtasticConfigEntry, client: MeshtasticApiClient
) -> None:
    async def handler(call: ServiceCall, to: int | str, channel_index: int | None) -> None:
        text = call.data[ATTR_SERVICE_SEND_TEXT_DATA_TEXT]
        reply_id = call.data.get(ATTR_SERVICE_DATA_REPLY_ID)
        is_reaction = call.data.get(ATTR_SERVICE_DATA_IS_REACTION, False)
        chat = hass.data.get(DATA_CHAT, {}).get(entry.entry_id)
        # replies and reactions refer to a packet id and are sent as they are, the chat does not record them
        if chat is not None and reply_id is None and not is_reaction:
            # Mesh Chat is enabled for this gateway: keep the message in the chat history and, when asked for,
            # track its delivery
            if to == MeshInterface.BROADCAST_ADDR:
                node_id = MeshInterface.BROADCAST_NUM
            else:
                node_id = int(to[1:], 16) if isinstance(to, str) else int(to)
            if node_id == MeshInterface.BROADCAST_NUM:
                conversation = channel_conversation(channel_index or 0)
            else:
                conversation = node_conversation(node_id)
            try:
                await chat.async_send(
                    conversation,
                    text,
                    sent_by=call.data.get(ATTR_SERVICE_SEND_TEXT_DATA_SENT_BY),
                    channel_index=channel_index,
                    want_ack=call.data[ATTR_SERVICE_DATA_ACK],
                    raise_on_error=True,
                    hop_limit=call.data.get(ATTR_SERVICE_DATA_HOP_LIMIT),
                )
            except vol.Invalid as e:
                raise ServiceValidationError(str(e)) from e
            return

        sent = await client.send_text(
            text=text,
            destination_id=to,
            channel_index=channel_index,
            want_ack=call.data[ATTR_SERVICE_DATA_ACK],
            reply_id=call.data.get(ATTR_SERVICE_DATA_REPLY_ID, None),
            is_reaction=call.data.get(ATTR_SERVICE_DATA_IS_REACTION, False),
            accept_repeat=call.data[ATTR_SERVICE_DATA_ACCEPT_REPEAT],
            hop_limit=call.data.get(ATTR_SERVICE_DATA_HOP_LIMIT),
        )
        _require_sent(sent=sent)

    _service_handlers[entry.entry_id][SERVICE_SEND_TEXT] = await _build_default_handler(hass, entry, client, handler)
