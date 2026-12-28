# SPDX-FileCopyrightText: 2026 Joe Meyer
#
# SPDX-License-Identifier: MIT

"""A channel message never goes out on a slot that got another channel during a reconnect."""

import asyncio
from collections.abc import AsyncIterator

import pytest

from custom_components.meshtastic.aiomeshtastic import MeshInterface
from custom_components.meshtastic.aiomeshtastic.connection.errors import (
    ClientApiConnectionInterruptedError,
    ClientApiNotConnectedError,
)
from custom_components.meshtastic.aiomeshtastic.protobuf import channel_pb2, config_pb2, mesh_pb2

from .test_interface_reboot import FakeRadio, settle

FAMILY = channel_pb2.ChannelSettings(name="family", psk=b"\x01" * 16)
PUBLIC = channel_pb2.ChannelSettings(name="public", psk=b"\x02" * 16)
FAMILY_WITH_A_NEW_KEY = channel_pb2.ChannelSettings(name="family", psk=b"\x03" * 16)
UNNAMED = channel_pb2.ChannelSettings(psk=b"\x01")
FAMILY_WITH_UPLINK = channel_pb2.ChannelSettings(name="family", psk=FAMILY.psk, uplink_enabled=True)
LONG_FAST = config_pb2.Config.LoRaConfig.ModemPreset.LONG_FAST
SHORT_FAST = config_pb2.Config.LoRaConfig.ModemPreset.SHORT_FAST


class ChannelRadio(FakeRadio):
    """Radio with a primary channel, which answers a config request only while ``answering`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.settings = FAMILY
        self.secondary: channel_pb2.ChannelSettings | None = None
        self.preset = LONG_FAST
        self.answering = asyncio.Event()
        self.answering.set()
        self.asked = asyncio.Event()
        self.texts: list[bytes] = []

    async def _send_packet(self, packet: bytes) -> bool:
        if not self.is_connected:
            raise ClientApiNotConnectedError
        to_radio = mesh_pb2.ToRadio.FromString(packet)
        if to_radio.HasField("packet"):
            self.texts.append(to_radio.packet.decoded.payload)
        if not to_radio.HasField("want_config_id"):
            return True
        self.asked.set()
        await self.answering.wait()
        self.receive(mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=1)))
        self.receive(
            mesh_pb2.FromRadio(
                channel=channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY, settings=self.settings)
            )
        )
        if self.secondary is not None:
            role = channel_pb2.Channel.Role.SECONDARY
            self.receive(mesh_pb2.FromRadio(channel=channel_pb2.Channel(index=1, role=role, settings=self.secondary)))
        lora = config_pb2.Config.LoRaConfig(use_preset=True, modem_preset=self.preset)
        self.receive(mesh_pb2.FromRadio(config=config_pb2.Config(lora=lora)))
        self.receive(mesh_pb2.FromRadio(config_complete_id=to_radio.want_config_id))
        return True


@pytest.fixture
async def radio() -> ChannelRadio:
    return ChannelRadio()


@pytest.fixture
async def interface(radio: ChannelRadio) -> AsyncIterator[MeshInterface]:
    interface = MeshInterface(connection=radio, no_nodes=True, enable_mqtt_proxy=False)
    await interface.start()
    await asyncio.wait_for(interface.connected_node_ready(), timeout=5)
    yield interface
    await interface.stop()


async def _reopen_the_link(radio: ChannelRadio, interface: MeshInterface) -> asyncio.Task[None]:
    radio.answering.clear()
    radio.asked.clear()
    reconnect = asyncio.create_task(interface._reconnect_while_running(force=True))
    await asyncio.wait_for(radio.asked.wait(), timeout=5)
    return reconnect


@pytest.mark.parametrize("target", [{"channel_index": 0}, {}, {"destination": 5}], ids=["channel", "default", "direct"])
@pytest.mark.parametrize("settings", [PUBLIC, FAMILY_WITH_A_NEW_KEY], ids=["other-channel", "other-key"])
async def test_a_message_is_not_sent_when_its_channel_changed_during_the_reconnect(
    radio: ChannelRadio, interface: MeshInterface, settings: channel_pb2.ChannelSettings, target: dict[str, int]
) -> None:
    radio.settings = settings
    reconnect = await _reopen_the_link(radio, interface)
    send = asyncio.create_task(interface.send_text_message("secret", **target))
    await settle()
    assert radio.texts == []

    radio.answering.set()
    await asyncio.wait_for(reconnect, timeout=5)

    with pytest.raises(ValueError, match="Channel #0 changed"):
        await asyncio.wait_for(send, timeout=5)
    assert radio.texts == []


@pytest.mark.parametrize("settings", [FAMILY, FAMILY_WITH_UPLINK], ids=["unchanged", "other-option"])
async def test_a_message_waits_for_the_channels_and_is_sent_when_its_channel_is_the_same(
    radio: ChannelRadio, interface: MeshInterface, settings: channel_pb2.ChannelSettings
) -> None:
    radio.settings = settings
    reconnect = await _reopen_the_link(radio, interface)
    send = asyncio.create_task(interface.send_text_message("hello", channel_index=0))
    await settle()
    assert radio.texts == []

    radio.answering.set()
    await asyncio.wait_for(asyncio.gather(reconnect, send), timeout=5)

    assert radio.texts == [b"hello"]


@pytest.mark.parametrize("target", [{"channel_index": 0}, {}], ids=["channel", "default"])
async def test_a_message_is_not_sent_when_a_new_preset_renames_its_unnamed_channel(
    radio: ChannelRadio, interface: MeshInterface, target: dict[str, int]
) -> None:
    radio.settings = UNNAMED
    await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
    radio.preset = SHORT_FAST
    reconnect = await _reopen_the_link(radio, interface)
    send = asyncio.create_task(interface.send_text_message("secret", **target))
    await settle()

    radio.answering.set()
    await asyncio.wait_for(reconnect, timeout=5)

    with pytest.raises(ValueError, match="Channel #0 changed"):
        await asyncio.wait_for(send, timeout=5)
    assert radio.texts == []


@pytest.mark.parametrize(
    ("settings", "preset"),
    [(UNNAMED, LONG_FAST), (FAMILY, SHORT_FAST)],
    ids=["unnamed-same-preset", "named-new-preset"],
)
async def test_a_message_is_sent_when_the_preset_does_not_rename_its_channel(
    radio: ChannelRadio,
    interface: MeshInterface,
    settings: channel_pb2.ChannelSettings,
    preset: config_pb2.Config.LoRaConfig.ModemPreset.ValueType,
) -> None:
    radio.settings = settings
    await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)
    radio.preset = preset
    reconnect = await _reopen_the_link(radio, interface)
    send = asyncio.create_task(interface.send_text_message("hello", channel_index=0))
    await settle()

    radio.answering.set()
    await asyncio.wait_for(asyncio.gather(reconnect, send), timeout=5)

    assert radio.texts == [b"hello"]


async def test_a_message_waiting_for_a_queue_slot_is_not_sent_after_the_reconnect(
    radio: ChannelRadio, interface: MeshInterface
) -> None:
    radio._queue_status = mesh_pb2.QueueStatus(free=0, maxlen=16)
    send = asyncio.create_task(interface.send_text_message("secret", channel_index=0))
    await settle()
    radio.settings = PUBLIC

    await asyncio.wait_for(interface._reconnect_while_running(force=True), timeout=5)

    with pytest.raises(ClientApiConnectionInterruptedError):
        await asyncio.wait_for(send, timeout=5)
    assert radio.texts == []


async def test_a_message_sent_while_the_link_is_down_fails_at_once(
    radio: ChannelRadio, interface: MeshInterface
) -> None:
    interface._set_reconnect_active(active=True)
    radio._connected = False
    try:
        with pytest.raises(ClientApiNotConnectedError):
            await asyncio.wait_for(interface.send_text_message("hello", channel_index=0), timeout=2)
    finally:
        interface._set_reconnect_active(active=False)
        radio._connected = True
