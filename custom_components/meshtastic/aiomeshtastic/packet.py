# SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
#
# SPDX-License-Identifier: MIT

from collections.abc import Mapping
from functools import cache, cached_property
from typing import Any, TypeVar, cast

from google.protobuf import json_format
from google.protobuf.message import DecodeError

from .const import LOGGER
from .protobuf import admin_pb2, mesh_beacon_pb2, mesh_pb2, portnums_pb2, storeforward_pb2, telemetry_pb2

T = TypeVar(
    "T", None, mesh_pb2.Routing, telemetry_pb2.Telemetry, admin_pb2.AdminMessage, storeforward_pb2.StoreAndForward, str
)


@cache
def node_info_defaults() -> Mapping[str, Any]:
    """Return the marks and the channel of a node record, which protobuf leaves out when cleared or 0."""
    return {
        field.json_name: field.default_value
        for field in mesh_pb2.NodeInfo.DESCRIPTOR.fields
        if not field.has_presence and (field.type == field.TYPE_BOOL or field.name == "channel")
    }


class Packet[T]:
    def __init__(self, packet: mesh_pb2.FromRadio | mesh_pb2.ToRadio) -> None:
        self._packet = packet
        self._logger = LOGGER.getChild(self.__class__.__name__)

    @property
    def from_id(self) -> int | None:
        return getattr(self.mesh_packet, "from") if self.mesh_packet is not None else None

    @property
    def rx_time(self) -> int | None:
        return self.mesh_packet.rx_time if self.mesh_packet is not None else None

    @property
    def rx_snr(self) -> float | None:
        return self.mesh_packet.rx_snr if self.mesh_packet is not None else None

    @property
    def to_id(self) -> int | None:
        return self.mesh_packet.to if self.mesh_packet is not None else None

    @property
    def mesh_packet(self) -> mesh_pb2.MeshPacket | None:
        return self._packet.packet if self._packet.HasField("packet") else None

    @property
    def data(self) -> mesh_pb2.Data | None:
        return self.mesh_packet.decoded if self.mesh_packet and self.mesh_packet.HasField("decoded") else None

    @property
    def port_num(self) -> portnums_pb2.PortNum.ValueType | None:
        return self.data.portnum if self.data is not None else None

    @property
    def via_mqtt(self) -> bool:
        return self.mesh_packet.via_mqtt if self.mesh_packet is not None else False

    @property
    def xeddsa_signed(self) -> bool:
        return self.mesh_packet.xeddsa_signed if self.mesh_packet is not None else False

    @property
    def hop_start(self) -> int | None:
        return self.mesh_packet.hop_start if self.mesh_packet is not None else None

    @property
    def hop_limit(self) -> int | None:
        return self.mesh_packet.hop_limit if self.mesh_packet is not None else None

    def as_dict(self) -> dict[str, Any]:
        """Return the decoded payload as a dict; protobuf leaves out fields at their default value."""
        return cast("dict[str, Any]", json_format.MessageToDict(self.app_payload))

    @property
    def app_payload(self) -> Any:
        """Return the decoded payload, or None when its port is not handled or the payload is malformed."""
        return self._decoded_payload[0]

    @property
    def is_malformed(self) -> bool:
        """Return whether the port is handled but the payload does not decode."""
        return self._decoded_payload[1]

    @cached_property
    def _decoded_payload(self) -> tuple[Any, bool]:
        data = self.data
        if data is None or data.portnum is None:
            return None, False

        try:
            return self._decode_app_payload(data), False
        except (DecodeError, UnicodeDecodeError):
            self._logger.debug("Malformed payload from %s on port %s", self.from_id, data.portnum)
            return None, True

    def _decode_app_payload(self, data: mesh_pb2.Data) -> Any:  # noqa: PLR0911
        port_num = data.portnum
        payload = data.payload

        if port_num == portnums_pb2.PortNum.ROUTING_APP:
            routing = mesh_pb2.Routing()
            routing.ParseFromString(payload)
            return routing
        if port_num == portnums_pb2.PortNum.TEXT_MESSAGE_APP:
            return payload.decode()
        if port_num == portnums_pb2.PortNum.DETECTION_SENSOR_APP:
            return payload.decode()
        if port_num == portnums_pb2.PortNum.MESH_BEACON_APP:
            beacon = mesh_beacon_pb2.MeshBeacon()
            beacon.ParseFromString(payload)
            return beacon
        if port_num == portnums_pb2.PortNum.TELEMETRY_APP:
            telemetry = telemetry_pb2.Telemetry()
            telemetry.ParseFromString(payload)
            return telemetry
        if port_num == portnums_pb2.PortNum.ADMIN_APP:
            admin_message = admin_pb2.AdminMessage()
            admin_message.ParseFromString(payload)
            return admin_message
        if port_num == portnums_pb2.PortNum.POSITION_APP:
            position_message = mesh_pb2.Position()
            position_message.ParseFromString(payload)
            return position_message
        if port_num == portnums_pb2.PortNum.WAYPOINT_APP:
            waypoint = mesh_pb2.Waypoint()
            waypoint.ParseFromString(payload)
            return waypoint
        if port_num == portnums_pb2.PortNum.NODEINFO_APP:
            node_info = mesh_pb2.NodeInfo()
            node_info.user.ParseFromString(payload)
            node_info.num = cast("int", self.from_id)
            return node_info
        if port_num == portnums_pb2.PortNum.STORE_FORWARD_APP:
            store_forward = storeforward_pb2.StoreAndForward()
            store_forward.ParseFromString(payload)
            return store_forward
        if port_num == portnums_pb2.PortNum.TRACEROUTE_APP:
            route_discovery = mesh_pb2.RouteDiscovery()
            route_discovery.ParseFromString(payload)
            return route_discovery
        self._logger.debug("Unhandled portnum %s", port_num)
        return None

    @property
    def pki_encrypted(self) -> bool:
        return self.mesh_packet.pki_encrypted if self.mesh_packet is not None else False

    @property
    def channel_index(self) -> int | None:
        return self.mesh_packet.channel if self.mesh_packet is not None else None


class FullNodeInfoPacket(Packet[mesh_pb2.NodeInfo]):
    def __init__(self, packet: mesh_pb2.FromRadio) -> None:
        if not packet.HasField("node_info"):
            msg = "Not a node_info packet"
            raise ValueError(msg)
        super().__init__(packet)

    @property
    def port_num(self) -> portnums_pb2.PortNum.ValueType | None:
        return portnums_pb2.PortNum.NODEINFO_APP

    @cached_property
    def app_payload(self) -> mesh_pb2.NodeInfo:
        return cast("mesh_pb2.FromRadio", self._packet).node_info

    def as_dict(self) -> dict[str, Any]:
        """Return the record as a dict; it is complete, so a mark that is missing is not set."""
        return {**node_info_defaults(), **super().as_dict()}


class DatabaseNodeInfoPacket(FullNodeInfoPacket):
    def __init__(self, database: Mapping[str, Any]) -> None:
        from_radio = mesh_pb2.FromRadio()
        try:
            json_format.ParseDict(cast("dict[str, Any]", database), from_radio.node_info, ignore_unknown_fields=True)
        except Exception:  # noqa: BLE001
            from_radio.node_info.num = database["num"]
            json_format.ParseDict(database["user"], from_radio.node_info.user)

        super().__init__(from_radio)
        self._marks = {name: database[name] for name in node_info_defaults() if name in database}

    def as_dict(self) -> dict[str, Any]:
        """Return the stored node as a dict; a node that was only announced has no marks yet."""
        return {**self._marks, **Packet.as_dict(self)}
