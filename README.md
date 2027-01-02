<!--
SPDX-FileCopyrightText: 2024-2025 Pascal Brogle @broglep
SPDX-FileCopyrightText: 2025 Ylian Saint-Hilaire @ylianst

SPDX-License-Identifier: MIT
-->

# Home-Assistant Meshtastic Integration

[![GitHub Release][releases-shield]][releases]
[![License][license-shield]](LICENSE)

[![Marketplace and HACS](https://img.shields.io/badge/Marketplace%20%7C%20HACS-Default-41BDF5.svg?style=for-the-badge)](https://my.home-assistant.io/redirect/hacs_repository/?owner=meshtastic&repository=home-assistant&category=integration)
[![HA Analytics](https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fanalytics.home-assistant.io%2Fcustom_integrations.json&query=%24.meshtastic.total&style=for-the-badge&label=Active%20Installations&color=red)](https://analytics.home-assistant.io/custom_integrations.json)


_Home Assistant Integration for [Meshtastic](https://www.meshtastic.org)._

Supported Features:
 * Add meshtastic devices as gateways to interact with the mesh
   * Supports TCP, Serial & Bluetooth connection (also works with [Bluetooth Proxy](https://esphome.io/components/bluetooth_proxy.html))
   * Home Assistant Zeroconf, Bluetooth & USB-Serial Auto-Discovery 
   * Select which meshtastic nodes should be imported to home assistant
 * Meshtastic node metrics
 * Record received messages
 * Send messages (as direct message or on broadcast channel)
 * Record node position (as device tracker)
 * Device triggers & actions for automations
 * Various other service actions (e.g. request metrics, trace route)
 * Bundled meshtastic web client for manual interaction with gateway, opened by Home Assistant admins
 * MQTT client proxy support (forwards messages from radio to MQTT broker, and broker messages for channels with downlink enabled back to the radio; refreshes broker settings and subscriptions when radio configuration changes)
 * TCP proxy with an optional password and zeroconf advertising, both off by default
 * [Mesh Chat](#mesh-chat): a sidebar chat to read and send messages, with replies, emoji, node and channel details,
   a map of the mesh and optional channel management
 * Nodes with incomplete user metadata remain selectable using their node number as a fallback name.
 * Reconfigure a gateway's connection, and diagnostics with secrets redacted

For more details, see the [documentation](#documentation).

## Installation

### Recommended: Marketplace or HACS

Home Assistant includes the Marketplace (**Settings** > **Marketplace**), which replaces HACS. The minimum Home Assistant version is 2026.12.2.

1. Search for **Meshtastic** in the Marketplace or HACS, or open it directly. On 2026.11 and newer: [![Open the repository in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=meshtastic&repository=home-assistant&category=integration) On any version, this link opens the Marketplace (2026.11 and newer) or HACS (older): [![Open the repository](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=meshtastic&repository=home-assistant&category=integration)
2. Install the integration.
3. Restart Home Assistant.
4. Set up the integration using the UI: [![Add Integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=meshtastic)

### Alternatives
<details>
<summary>Alternatives</summary>

### Manual
1. Using the tool of choice open the directory (folder) for your HA configuration (where you find `configuration.yaml`).
2. If you do not have a `custom_components` directory (folder) there, you need to create it.
3. In the `custom_components` directory (folder) create a new folder called `meshtastic`.
4. Download _all_ the files from the `custom_components/meshtastic/` directory (folder) in this repository.
5. Place the files you downloaded in the new directory (folder) you created.
6. Restart Home Assistant
7. In the HA UI go to "Configuration" -> "Integrations" click "+" and search for "Meshtastic"
</details>

### Configuration is done in the UI

To change how a gateway is reached (a new IP address, serial port or Bluetooth address), open the integration, choose the entry's menu and select **Reconfigure**. Devices, entities and automations are kept. The new connection must reach the same radio: it is matched by public key, or by node number when a key is missing, and a different radio is rejected. A radio accepts one API client at a time, so a new address on the same radio can only be validated once the old connection is gone. The same check runs on every reconnect and at startup, with the identity the entry expects: a radio reporting a different public key than the expected key is refused, and a radio reporting no public key at a different node number than the known number is refused; the integration disconnects from it and the entry stays unavailable instead of following it, until the original radio is back and the entry is reloaded. A gateway reporting no public key at the known node number still loads, and when a key is expected but no number is known yet, a keyless gateway loads and the first number it is observed at is stored with the entry and pinned for later reconnects, so a keyless gateway at a different number is refused afterwards. When no key is expected yet, the first keyed gateway at the known number (or the first gateway of all) has its key stored with the entry, so a reload verifies the same key the live connection enforced. The known number and key are kept with the entry from setup and reconfigure on; an older entry without them recovers the number from its gateway entities or device, and an accepted setup or reconfigure repairs the stored identity instead of leaving it absent or stale. If an older entry's gateway entities sit at two different numbers and nothing else resolves them, neither number is trusted: a gateway reporting no public key is refused at either number, a keyed gateway that does connect does not have its number or key stored or pinned as the entry's identity and its arrival does not remove the other number's device or entities, reconfigure cannot adopt it, and only a gateway whose public key matches the stored key repairs the entry. A gateway that loads without proving it is this entry's — a keyed gateway at a different number than the known number, with no stored key to judge it by, say — likewise has neither its number nor its key stored, no gateway, channel or direct-message entities or devices are created for it at a new gateway number (entities already standing at its number are re-added, and any missing ones completed), and existing devices are not rewired to point at it, so its arrival cannot become the entry's identity or lock the known gateway out. A renumber followed only because the gateway sits at the number its own key derives, with no earlier key to match it against, is not proof either: devices and entities follow as they always have, but that key and number are not stored as the entry's identity. A renumber the stored key does prove, including one seen on a reconnect, is stored, so a later keyless reload is judged against the number the gateway actually moved to.

<!---->

# Documentation

## Supported devices

A gateway is any Meshtastic radio the integration can reach with the phone API, over one of three connections:

| Connection | Reaches |
| --- | --- |
| TCP | Radios with Wi-Fi or Ethernet (ESP32 and similar), and `meshtasticd` |
| Bluetooth LE | Any radio with Bluetooth, directly or through a [Bluetooth Proxy](https://esphome.io/components/bluetooth_proxy.html) |
| Serial (USB) | Radios on a USB port of the Home Assistant host, including nRF52 boards that have no TCP. A port shared over the network, e.g. by ser2net, works as `socket://host:port` |

On Home Assistant OS, an app running `meshtasticd` can announce its TCP gateway through Supervisor. Install the Meshtastic integration, then open **Settings > Devices & services** and confirm the discovered gateway. The integration waits for confirmation before connecting, since a second client can disconnect the first. Confirming a moved TCP gateway updates its host and port when the node number matches and any known public key is present and unchanged. If its number also changed, a matching key directs you to **Reconfigure** on the existing entry. Existing Bluetooth and serial connections are kept. If the app does not announce itself, use manual TCP setup.

App authors can list `meshtastic` under `discovery` in the app's `config.yaml` and [send a discovery message](https://contributors.home-assistant.io/apps/guides/services-discovery/#send-a-discovery-message) when the gateway is ready. Send `{"service":"meshtastic","config":{"port":4403}}` to `POST /discovery`. The port defaults to 4403. The integration uses the app's internal hostname from Supervisor, so no host port mapping is needed.

Bluetooth reads, writes and notification changes run one at a time per connection, avoiding GATT Busy errors caused by overlapping operations during setup and packet reception.

Whether a Bluetooth connection has to pair depends on the radio's pairing mode. Without a PIN entered in Home Assistant, a connection never starts by pairing. When the radio rejects the first read, write or notification subscription with a GATT authentication or encryption error, the integration asks the Bluetooth backend to pair once and retries that operation once. If pairing fails, or the retry still reports an authentication or encryption error, the connection error names pairing as the cause. Radios without a PIN never see a pairing request.

- **No PIN:** works on a local adapter and through a Bluetooth Proxy.
- **Fixed PIN, local BlueZ adapter:** set the fixed PIN on the radio first, then enter it when adding the gateway, or later with **Reconfigure**, which takes the gateway offline while it pairs. Without the PIN the connection does not come up, unless BlueZ already holds a bond made with it. The integration pairs before it connects, answers the radio's passkey request itself, and leaves the bond to BlueZ, so later connections need no pairing. Entering the PIN always replaces an existing bond: do that after changing the PIN or resetting the radio. A radio that pairs without asking for the PIN is refused, and that bond is removed. The PIN is stored with the entry, never shown again and left out of diagnostics; a **Reconfigure** with the field left empty removes it from the entry. The pairing agent is registered only while pairing and gives the PIN only for this radio; requests for other devices are turned down. When a Bluetooth Proxy hears the radio better than the local adapter, Home Assistant may connect through the proxy, and the next point applies.
- **Fixed PIN, Bluetooth Proxy:** the PIN entered in Home Assistant is not used. The integration sends a pairing request to the proxy, which sends no PIN. Pairing completes only when the proxy's ESPHome configuration sets `esp32_ble.io_capability` to `keyboard_only` and answers the radio's passkey request with a `ble_client` for that radio. With the default `io_capability` (`none`) the proxy makes a bond without MITM protection, which the radio rejects with the same authentication error, so it looks as if pairing was never tried. The bond survives Home Assistant restarts and proxy reboots. Each `ble_client` takes one of the proxy's connection slots, so raise `esp32_ble.max_connections` to cover them, and add one per radio, each with its own PIN:

  ```yaml
  esp32_ble:
    io_capability: keyboard_only
    auth_req_mode: sc_mitm_bond  # optional: states the MITM and bonding requirement

  ble_client:
    - mac_address: AA:BB:CC:DD:EE:FF  # the radio
      id: meshtastic_radio
      auto_connect: false  # never connects itself; only answers the passkey request
      on_passkey_request:
        - ble_client.passkey_reply:
            id: meshtastic_radio
            passkey: 123456  # the radio's fixed PIN
  ```
- **Random PIN:** not supported on either backend, since the PIN shown on the radio cannot be entered. Set the radio's Bluetooth pairing mode to a fixed PIN or No PIN.

USB auto-discovery matches nRF52 based radios. ESP32, RP2040 and CH340 boards share their USB IDs with unrelated devices, so those radios are added by entering the serial port by hand. Firmware 2.8 renumbering is handled, see [Node numbers on firmware 2.8](#node-numbers-on-firmware-28). The minimum Home Assistant version is 2026.12.2.


## Supported Platforms
### Sensor / Binary Sensor
For nodes selected as part of the configuration, metrics are exposed as corresponding sensors.

The gateway's **Online Nodes** sensor carries the list behind its count as attributes:
`online_node_names`, and `online_nodes` with each node's id, short and long name and last-heard time.
Nodes that share a name carry their node id in `online_node_names`, e.g. `Base (!49b5b850)`, so they
can be told apart. The list uses the firmware's own two-hour online window and covers every node in
the gateway's node database, selected or not, capped at the 50 most recently heard so a busy public
mesh does not push hundreds of entries to every frontend; the count itself is the firmware's and is
not capped, so the list can be shorter than the count. Nodes drop off the list as their two hours run
out, even if nothing new is heard. A last-heard time more than five minutes in the future is not
listed yet, and expiry uses that reported time, so a gateway clock running ahead can keep a node
listed longer than two hours after it was actually heard.
Anyone who can read this sensor in Home Assistant can see those node ids, names and last-heard times,
including for nodes you did not select. There is no count-only mode: disabling the sensor removes
the count as well as the list. The list itself is not recorded: Recorder stores the count only, so
peer names do not accumulate in history.

The gateway entity carries the radio's config as attributes, and each channel entity its settings. Fields
the Meshtastic protobufs mark sensitive (passwords, PINs, private and channel keys) are left out, since
attributes reach the recorder, backups and every API client.

A channel entity stands for one channel, identified by its name and key. Messages sent through it follow the channel when
it moves to another slot on the radio, and fail when the channel is gone. They are sent by the gateway the entity
belongs to, unless you choose another one, which then needs to have the same channel. Between gateways the name and key
in effect count: a secondary channel without a key uses that of the primary channel, and a channel without a name is
named after the modem preset. A renamed channel or one with a
new key keeps its entity as long as it stays in its slot and only one of the two changes. Without a name, only the
primary channel can get a new key. The entity's attributes, its logbook and the messages it receives change with the
channel after a reload or restart of the integration. When the channel is gone by then and another one has its slot, the
old entity is removed and the other channel gets its own; automations using the old one need to point at a new one.

Choosing the sending gateway in an action by its Home Assistant device or entity selects that gateway, even when
another loaded gateway shares its node number after renumbering. A merged device standing for two loaded gateways
is refused instead of sending through whichever loaded first, and so is the device or entity of a gateway that is
not loaded, instead of sending through another gateway at the same number.

The integration is classified as `local_push`: Home Assistant is notified as soon as new state is available.
Polling is only a fallback should the push mechanism stop working.

### [Notification](https://www.home-assistant.io/integrations/notify/)
Using notification platform and the generated `notify.mesh_*` entities is the recommended way to send messages to the mesh when you don't need control over all the details 
(which gateway to use, acknowledgements, etc.)

Messages travel as many hops as the gateway radio's own hop limit allows (in its LoRa settings, 3 by default). The `send_text`, `send_direct_message` and `broadcast_channel_message` actions take an optional `hop_limit`, a whole number from 0 to 7, for that one message, for example one more than the hops a message took to arrive; a fractional or boolean value is rejected rather than rounded. Leaving it out uses the radio's limit, and the radio's settings are not changed. A `hop_limit` of 0 reaches direct neighbours only and cannot be combined with requesting an acknowledgement, because the radio fills in its own limit for acknowledged messages.

Depending on your needs, all nodes from the gateway's node database as well as the channels can be made available as notification targets.

Each node is its own `notify.mesh_node_*` entity, named after the node. Long names are not unique on a mesh, so nodes that share one carry their node id, e.g. `Node Base (!49b5b850)`; every entity also has `node_id` and `user_id` attributes.

Each channel is its own `notify.mesh_channel_*` entity, identified by its key and name together as Meshtastic does, so channels that share a key stay separate.
The same channel on several gateways is one entity, which tries each of those gateways when sending.
After a reload or restart, a renamed channel gets a new entity. The old one becomes unavailable once no loaded gateway still has that channel, and can then be deleted; automations using it need to point at the new one.


Note: Support is based on new [entity notification platform](https://developers.home-assistant.io/blog/2024/04/10/new-notify-entity-platform/), 
for an example on how to use it, see [official documentation](https://www.home-assistant.io/integrations/notify/#example-with-the-entity-platform-notify-action).

### [Automation](https://www.home-assistant.io/docs/automation/)

For nodes selected as part of the configuration, device triggers and device actions are available.
Prefer using device actions and triggers in your automation over using (service) actions.

With `ack: true`, the `send_direct_message`, `broadcast_channel_message` and `send_text` actions fail when no
acknowledgement arrives within 60 seconds or the radio reports an error. A direct message has to be acknowledged by its
recipient; it is not enough that another node repeated it. The message may have arrived even if the action fails, because
the acknowledgement can get lost on the way back, so sending it again can make it show up twice. For a channel, the
acknowledgement means that another node repeated the message. Use `ack: false`, or `continue_on_error: true` on the
action, if the automation should go on regardless. While [Mesh Chat](#automations-and-other-chats) is enabled, `send_text`
does not wait for the acknowledgement and the chat shows it instead, except for replies and reactions, which the chat
does not record.
Device actions and `notify` entities never fail because of a missing acknowledgement.

#### Triggers
There are triggers when messages have been sent or have been received.
Gateway nodes offer more triggers than other nodes. You can further refine the triggers to only fire when a message was 
sent/received on a particular channel or as direct message.

In the automation, `trigger.event.data` holds the message's `message`, `message_id`, `reply_id` (empty unless it
is a reply) and `is_reaction`, so an action can reply or react to it.

For anything the device triggers don't cover, use the [events](#events) below with a "Manual Events" trigger.

#### Actions
 * Send Direct Message
 * Request Telemetry
 * Request Position

Note: Ensure you have a delay before the action if your automations are triggered by meshtastic device trigger,
otherwise you risk that your action triggered message is being dropped by meshtastic firmware because
it is still busy with receiving / sending other mesh messages.

#### Events

Every gateway fires these events on the Home Assistant event bus. All of them share one envelope:

```yaml
config_entry_id: 01J...   # the gateway's config entry
node: 1127918844          # node number the event is about (the sender for packets)
data: {...}               # event specific, see below
```

Packet based events also carry `message_id`, the mesh packet id. Inside `data`, `to` is
`{node: <number>, channel: null}` for a direct message and `{node: null, channel: <index>}` for a
channel broadcast; the channel index is the gateway's own.

| Event | Fired when | `data` |
| --- | --- | --- |
| `meshtastic_api_text_message` | a text message is received | `from`, `from_id` (`!xxxxxxxx`), `from_short_name`, `from_long_name` (both null when the node database does not know the sender), `to`, `gateway`, `message`, `hops_away` (null when unknown), `hop_start`, `hop_limit`, `rx_snr`, `rx_rssi`, `via_mqtt`, `xeddsa_signed`, `reply_id`, `is_reaction`, `store_forward` |
| `meshtastic_api_text_message_out` | the gateway sends a text message | `from` (the gateway), `from_id`, `from_short_name`, `from_long_name`, `to`, `gateway`, `message`, `reply_id`, `is_reaction` |
| `meshtastic_api_detection_sensor` | a detection sensor packet is received | `from`, `to`, `gateway`, `message` (the sensor text) |
| `meshtastic_api_mesh_beacon` | a Mesh Beacon is received | `from`, `to`, `gateway`, `beacon`, `hop_start`, `hop_limit`, `rx_snr`, `rx_rssi` |
| `meshtastic_api_waypoint` | a waypoint is received | `from`, `to`, `gateway`, `waypoint` |
| `meshtastic_api_position` | a position is received | the decoded `Position`, plus `latitude` and `longitude` in degrees |
| `meshtastic_api_telemetry` | telemetry is received | the metrics group; the envelope adds `telemetry_type` (`device_metrics`, `local_stats`, `environment_metrics`, `air_quality_metrics`, `power_metrics` or `host_metrics`) |
| `meshtastic_api_node_updated` | a node announces itself (NodeInfo); the envelope adds `is_new`, true only the first time this gateway entry sees the node after connecting | `num` and `user` (`id`, `longName`, `shortName`, `hwModel`, `publicKey` and so on) |
| `meshtastic_api_node_discovered` | a node first seen by this gateway entry after connecting announces itself, once per node; nodes already in the gateway's database when it connects are not reported | same as `meshtastic_api_node_updated`, with `is_new: true` |
| `meshtastic_api_packet` | any packet reaches the gateway | the whole decoded `MeshPacket`; admin packets without their payload |

`position` and `telemetry` events also put `node_info: {name: <long name>}` in the envelope.
Decoded protobuf messages use the protobuf JSON names (`longName`, `geofenceRadius`), so fields left at
their default are omitted. A node event for a full node record is the exception: it always has `viaMqtt`. Its
`snr` can still be missing when it is 0 dB. An announcement heard over the air has only `num` and `user`.

On text messages, `hop_start` minus `hop_limit` is the number of hops the message took, when the sender
set `hop_start` (it is 0 otherwise). `rx_snr` and `rx_rssi` are as measured by the gateway, `via_mqtt` is true
when the message came in over MQTT, and `xeddsa_signed` is true only when firmware verified the sender's
signature. `reply_id` is the `message_id` the message replies to, or empty, and `is_reaction` is true when
the message is an emoji reaction to that message. `store_forward` is true when the message is a Store & Forward replay of a message the gateway missed; its `message_id` is the original packet id. A replay still fires this flagged event (so Mesh Chat and the logbook see it), but it does not fire the device triggers, so an old message cannot run an automation through a device trigger. That replay guard applies to device triggers only: an automation listening directly to `meshtastic_api_text_message` still receives replays, so filter on `store_forward: false` in the trigger's `event_data.data` (as in the echo examples below) if it should only react to live messages. Deduplication is in memory only: a message already received since the gateway entry started is not fired again when it is replayed, but after a restart or entry reload the same replay can fire again, still flagged. `beacon` holds `message` and, when offered, `offerChannel`, `offerRegion`, `offerPreset` and
`offerFrequencySlot`.

#### Examples
<details>
<summary>Reply back after message received from predefined device on arbitrary channel (including direct message) </summary>

```yaml
- id: '1800000042000'
  alias: Ping Sample
  description: 'Reply back after message from device'
  triggers:
  - device_id: e3376b45b4912c27cffb46c58e4998e4
    domain: meshtastic
    type: message.sent
    trigger: device
  actions:
  - delay:
      seconds: 10
  - device_id: e3376b45b4912c27cffb46c58e4998e4
    domain: meshtastic
    type: send_message
    message: PONG {{ trigger.event.data.message }}
```

</details>

<details>
<summary>Echo incoming channel text messages from any node with gateway device trigger</summary>

```yaml
- id: '1735857524502'
  alias: Echo Channel Message
  description: ''
  triggers:
  - domain: meshtastic
    device_id: 16efde6990a6a09903153abb8624fe38
    type: channel_message.received
    entity_id: meshtastic.gateway_brig_channel_primary
    trigger: device
  conditions: []
  actions:
  - delay:
      seconds: 5
  - action: meshtastic.broadcast_channel_message
    metadata: {}
    data:
      ack: true
      channel: meshtastic.gateway_brig_channel_primary
      message: 'ECHO: {{ trigger.event.data.message }}'
  mode: single
```
</details>

<details>
<summary>React to every message in a channel with a 👋 emoji</summary>

```yaml
- id: '1757011496522'
  alias: React to every message in a channel with a 👋 emoji
  description: ''
  triggers:
  - domain: meshtastic
    device_id: 16efde6990a6a09903153abb8624fe38
    type: channel_message.received
    entity_id: meshtastic.gateway_brig_channel_primary
    trigger: device
  conditions:
  - alias: Do not react to reactions
    condition: template
    value_template: '{{ not trigger.event.data.is_reaction }}'
  actions:
  - action: meshtastic.broadcast_channel_message
    data:
      ack: false
      channel: meshtastic.gateway_brig_channel_primary
      message: 👋
      reply_id: '{{ trigger.event.data.message_id }}'
      is_reaction: true
  mode: single
```
</details>

<details>
<summary>Advanced: Handling incoming text messages from any node without notification platform and its entities</summary>

```yaml
- id: '1735852176270'
  alias: Echo on Channel Message (without Notify Platform)
  description: 'Only from gateway with node id 3771721320 and channel 0'
  triggers:
  - trigger: event
    event_type: meshtastic_api_text_message
    event_data:
      data:
        to:
          node:
          channel: 0
        gateway: 3771721320
        store_forward: false
  conditions: []
  actions:
  - delay:
      seconds: 5
  - action: meshtastic.send_text
    data:
      ack: true
      text: 'ECHO: {{ trigger.event.data.data.message }}'
      from: '{{ trigger.event.data.data.gateway }}'
      channel: '{{ trigger.event.data.data.to.channel }}'
  mode: single
- id: '1735852176271'
  alias: Echo on Direct Message (without Notify Platform)
  description: 'Only from gateway with node id 3771721320'
  triggers:
  - trigger: event
    event_type: meshtastic_api_text_message
    event_data:
      data:
        to:
          node: 3771721320
          channel:
        gateway: 3771721320
        store_forward: false
  conditions: []
  actions:
  - delay:
      seconds: 5
  - action: meshtastic.send_text
    data:
      ack: true
      text: 'ECHO: {{ trigger.event.data.data.message }}'
      from: '{{ trigger.event.data.data.gateway }}'
      to: '{{ trigger.event.data.data.from }}'
  mode: single
```

If you don't want to use the recommend notification platform for sending messages (e.g. if you don't want to clutter your Home Assistant instance with potentially hundreds of notify mesh entities), 
you can still handle incoming text messages from any public node and reply to these messages. 
This is useful if to want to reply to incoming direct messages with a standard message, use a LLM or handle various commands with automations.

To do this, create a new Home Assistant automation that triggers on "Manual Events" and put `meshtastic_api_text_message` as the "Event Type". This will cause this automation to get triggerred on all incoming channel and direct messages. You will get events that include this information:

```yaml
trigger:
  event:
    event_type: meshtastic_api_text_message
    data:
      data:
        from: 1127918844
        to:
          node: null
          channel: 0
        gateway: 862525748
        message: Sample Message
        hop_start: 3
        hop_limit: 2
        rx_snr: 6.25
        rx_rssi: -71
        via_mqtt: false
        xeddsa_signed: true
        reply_id: null
        is_reaction: false
        store_forward: false
      message_id: 2834221771
```

From contains the node id of the sender of the message, to will have the node id of the gateway for direct messages, or a gateway channel id if the message is directed at the channel. 
Note that the channel id is dependent on the gateway node, so make sure you are using the proper gateway node when replying using that channel id. 

You can create conditions in the automation to filter out the incoming messages you want or you can directly filter in the trigger.
For example to filter out messages addressed to your gateway node, use this condition with your node id.

```
{{ trigger.event.data.data.to.node == 862525748 }}
```

To filter out messages addresses at the primary channel (Channel 0 is typically LONGFAST), use this condition:

```
{{ trigger.event.data.data.to.channel == 0 }}
```

You can also forward these messages as notifications to your phone, etc. For example:

```
Meshtastic message from ({{ trigger.event.data.data.from }}): {{ trigger.event.data.data.message }}
```

To reply to a text message in this situation, add a 2 second or more delay action and then an action called `Meshtastic 'Send Text'` to your automation. You need to add a short delay to make sure your Meshtastic device is idle before replying. Change the `Meshtastic 'Send Text'` action to edit in yaml and change the `to`, `from` and `text` values to something like his:

```
action: meshtastic.send_text
metadata: {}
data:
  ack: false
  from: "{{ trigger.event.data.data.gateway }}"
  to: "{{ trigger.event.data.data.from }}"
  text: "ECHO: {{ trigger.event.data.data.message }}"
```

In the example above, we echo back an incoming direct message.

</details>

<details>
<summary>Waypoint events (including geofences)</summary>

Waypoints received by your gateway fire a `meshtastic_api_waypoint` event. Meshtastic 2.8 waypoints can carry a geofence: a circle (`geofenceRadius` in meters around the waypoint position), a `boundingBox` (degrees scaled by 1e-7), or both.

```yaml
trigger:
  event:
    event_type: meshtastic_api_waypoint
    event_data:
      data:
        from: 1127918844
        to:
          node: null
          channel: 0
        gateway: 862525748
        waypoint:
          id: 1234
          name: Campsite
          description: ""
          icon: 0
          expire: 0
          lockedTo: 0
          latitudeI: 407128000
          longitudeI: -740060000
          latitude: 40.7128
          longitude: -74.006
          geofenceRadius: 250
          boundingBox:
            longitudeWestI: -740100000
            latitudeSouthI: 407100000
            longitudeEastI: -740000000
            latitudeNorthI: 407200000
          notifyOnEnter: true
          notifyOnExit: false
          notifyFavoritesOnly: false
```

`boundingBox`, `latitudeI` and `longitudeI` are only present when set. The `notify*` flags are carried as sent; a receiving device keeps its own enter/exit preferences and ignores the flags on waypoints it gets from the mesh. Enter and exit are evaluated by the device and are not sent as events, so this integration does not report them.

</details>

### [Logbook](https://www.home-assistant.io/integrations/logbook/)

Direct messages or channel messages are recorded in the log book. 
Each gateway has an entity for direct messages and its channels, you can navigate to the device and select the entitiy
to see an extract of the logbook, or you can navigate to the logbook and filter for the desired entities there. 

Note: When logbook is not enabled, messages are not recorded.

### [Device Tracker](https://www.home-assistant.io/integrations/device_tracker/)

For nodes selected as part of the configuration, their position is exposed as a device tracker.
You can see the nodes on home assistant map accordingly and home assistant will report if 
node is at home or away. If a node has not been heard from for over two hours (the
firmware's own online window), its tracker reports unknown instead of continuing to
report its last known position as current; it is unavailable only while the gateway
itself is unreachable. After a restart or reload, a tracker whose gateway holds no
recent timestamp for the node stays unknown until the node is next heard from.
When a tracker goes unknown it also leaves its zone, so "left home" automations
may fire; the zone-leave trigger does not fire on unknown, so use a state trigger
to unknown if you need that. Routers only send position every 12 hours by
default, so theirs will often read unknown.

### Node numbers on firmware 2.8

Firmware 2.8 derives a node's number from its public key, so upgrading a node from 2.7 gives it a new
number. On startup the integration finds selected nodes and nodes with a notify entity that moved: a
peer is followed when the gateway's node database holds the same public key at the new number, and the
gateway is followed through its own connection. Devices and entities move to the new number in place,
so entity ids and the automations that use them keep working. The integration also stores the key of
every node with a notify entity at setup, including entities that already existed before keys were
stored, so a node that renumbers while Home Assistant is running is followed in place instead of
leaving a dead entity next to a duplicate, and a later move is still followed after the gateway
forgets the old number. If the new number already has a device of its own, the two devices are not
merged and their node entities stay where they are; the entry and its gateway, channel and messages
entities still follow the gateway's new number. If a notify entity already uses the new number, the
old notify entity stays at the old number and its automation does not follow the peer; nothing answers
at the old number, so that target is not kept live. A peer shared by two gateways is a known gap: its
notify entity is not followed across gateways.

A node whose key changes as well, through a full device reset, a flash erase or a key regenerate or
import, is a new identity. Nothing links it to the old one, so it shows up as a new node to select.

### Services / [Actions](https://developers.home-assistant.io/blog/2024/07/16/service-actions/)

Use the available actions if you need more control compared to other methods to interact with
meshtastic devices. Certain actions need you to understand meshtastic details and are not recommended 
for the average user. 

## [Meshtastic Web Client](https://meshtastic.org/docs/software/web-client/)

In order to enable manual interaction with gateway nodes and because of the limitation of meshtastic firmware
that only allows one single connection, this integration offers a workaround by exposing a meshtastic client http api
for each configured gateway. The bundled meshtastic web client can then be connected
to this integration directly and the integration will act as a proxy. Disconnecting a web client tab does
not disconnect the gateway; the gateway connection stays up for Home Assistant and everyone else. Tabs
sharing one web client link share its session, which ends on its own once it stops polling.

This also has the added benefit that it allows you to connect to meshtastic devices via the web client
that are not connected via TCP (like serial or bluetooth) or don't support TCP at all (e.g. nRF based nodes).

**Security Note**: The web client controls the gateway with full admin rights. Only Home Assistant admins can
open it: the Open button issues a token for that gateway, and the radio API answers only under that token. A token
lapses after an hour unused, a day after it was issued, when Home Assistant restarts, or when the admin who opened it is removed, deactivated or no longer an admin; press Open again for a new one. Anyone holding the
web client's URL holds the token, so don't share it.

To open the web client:

1. Enable the feature in the integration configuration.
2. Open the "Meshtastic" sidebar item. If you don't see it, reload the Home Assistant interface.
3. Press "Open" on the gateway. The web client connects to it on its own.

When you upgrade from Web v2.7.2 to v2.8.3, each browser starts a new message history. Older messages stay
in the previous browser database for rollback. They won't appear in the new client.

Web v2.8.3 includes [Meshtastic Web #1591](https://github.com/meshtastic/web/pull/1591) so direct messages
can match delivery acknowledgements even when the packet ID is above 2,147,483,647.

## What the integration does on its own

- **Sets the gateway's clock** each time it connects, as the Meshtastic apps do.
- **Fills in the gateway's time zone once**, from Home Assistant's time zone, when the radio has none. The radio restarts after that write. A time zone already set on the radio is never changed.
- **Fetches hardware model names** from `api.meshtastic.org` during setup, to show a readable model for each device. Without internet access setup continues and devices show no model name.

When you open the bundled web client, your browser loads map styles and tiles from the internet.
To check for firmware updates, it fetches firmware and hardware lists from `api.meshtastic.org` and
checks which devices a release supports using `meshtastic.github.io` or `release.meshtastic.org`.

## Known limitations

- A radio serves one phone-API client at a time. The Meshtastic phone apps and other tools can only connect while this integration is not using the radio, unless you enable the [web client](#meshtastic-web-client) or the TCP proxy and connect through it.
- Messages are sent and received through the gateway radio only. Nodes the gateway does not hear are not reachable.
- Waypoint geofence enter and exit are evaluated by the device and are not reported as events.
- The TCP proxy listens on every network interface and has no password unless you set one in its options: without it, anyone who can reach its port controls the gateway. With a password (8 to 32 bytes), a client can read and send nothing until it sends it. The proxy asks for it the way firmware in lockdown mode asks for its passphrase: the Android app shows **Enter Passphrase**, remembers the password and sends it again when it reconnects. That prompt is for the proxy, not for the radio: the other fields in the dialog have no effect, and the lockdown mode the app shows applies only to this connection and can only be turned off in the proxy's options. With a password set, the proxy does not pass on lockdown messages of the radio's own; for a radio with lockdown firmware use the web client, or leave the password empty. Clients that cannot send a passphrase, such as the Python CLI, do not work with a password set. The Apple app has the same prompt but has not been tested with the proxy. After three wrong passwords an address has to wait between attempts, up to five minutes. The wait, and a limit of four connections that have not sent the password yet, count per address, so clients behind the same NAT share them. The connection is not encrypted, password included, so do not expose the port to the internet. Advertising it over zeroconf is a separate opt-in, off by default; the advertisement goes out on every address Home Assistant announces on, and older versions of this integration do not check the proxy marker, so they may offer an advertised proxy as a new gateway. The advertisement marks the proxy in the short name it advertises ("HA Proxy" before the gateway's short name) so the phone apps can tell it from the radio itself.
- A TCP gateway sends nothing when it restarts. When Home Assistant, the web client or a TCP proxy client changes the gateway's settings or asks it to restart, Home Assistant checks the connection a few seconds after the restart is due instead of waiting for its five-minute heartbeat. While the gateway reconnects, Home Assistant skips these checks and heartbeats, including between retries. If reading the settings fails, the next attempt opens a fresh connection.

## Troubleshooting

- **Gateway keeps disconnecting or fails to connect:** another client, such as a phone app or script, holds the radio's single API connection. Close it, or share the connection through the TCP proxy or web client.
- **Node moved or shows twice after a firmware upgrade:** see [Node numbers on firmware 2.8](#node-numbers-on-firmware-28). A reset or key change creates a new node.
- **Different address for the same radio:** use **Reconfigure** on the entry, see above.
- **Logs:** Home Assistant writes them to **Settings** > **System** > **Logs**. Turn on debug logging for the integration and its libraries in `configuration.yaml`, then restart:

  ```yaml
  logger:
    default: warning
    logs:
      custom_components.meshtastic: debug
      serialx: debug
      aiomqtt: debug
      bleak: debug
  ```

- **Diagnostics:** download them from the gateway entry, see below.

## Reporting a bug

Attach the [diagnostics](https://www.home-assistant.io/integrations/diagnostics/) file (Settings -> Devices & services -> Meshtastic -> the three dots on the gateway entry -> Download diagnostics) together with debug logs. It holds the gateway firmware and hardware, the node and module config, the channel names and roles, and the data of the selected nodes. Channel keys, node keys, MQTT and Wi-Fi credentials, MAC addresses, hosts and positions are redacted; check the file before you post it.

## Removal

1. Go to **Settings** > **Devices & services** > **Meshtastic**, open the menu of each gateway entry and select **Delete**. This removes its devices and entities and disconnects from the radio.
2. Uninstall the integration: **Settings** > **Marketplace** on 2026.11 and newer, or HACS on older versions. Restart Home Assistant. Without the Marketplace or HACS, delete the `custom_components/meshtastic` folder and restart.
3. Remove any `meshtastic` entries you added to `logger:` in `configuration.yaml`.

## Mesh Chat

Mesh Chat adds a sidebar panel to read and send messages through your gateways, without a second connection to the node
and behind Home Assistant's own login. Every message the gateway hears is kept, together with everything sent from
Home Assistant, so the history is the same on every device you open Home Assistant on.

<p align="center"><img src="docs/mesh-chat/desktop.png" width="800" alt="Mesh Chat on a desktop browser: channels and nodes on the left, the conversation on the right"></p>
<p align="center"><img src="docs/mesh-chat/phone.png" width="240" alt="Mesh Chat on a phone"> &nbsp;&nbsp; <img src="docs/mesh-chat/dark.png" width="520" alt="Mesh Chat with a dark theme"></p>

- Channels and nodes are taken from the gateway, so new nodes appear as the gateway hears them.
- One conversation per channel and per node, with unread markers and search.
- Favourites and Direct messages each have **Show** (all, heard in the last hour or 24 hours, no hops, with messages) and **Sort** (latest message, recently heard, fewest hops, name). Direct messages can also show the ignored nodes, which the list leaves out otherwise.
- Sent messages show their delivery state: heard by the mesh, acknowledged by the recipient (direct messages),
  no acknowledgement, or failed with the routing error.
- Messages sent from the chat are also recorded in the logbook next to received ones.
- Works on phones: the list and the conversation are shown one at a time on narrow screens, and the panel follows
  your Home Assistant theme.

### Enabling Mesh Chat

1. Settings → Devices & services → **Meshtastic** → open the gateway's entry → **Configure**
2. Expand **Mesh Chat** at the bottom, turn on **Enable Chat** and submit
3. Reload the browser: **Mesh Chat** appears in the sidebar

The same options are offered as the last step when a new gateway is added. The panel is visible to administrators,
and to every user once a gateway allows non-administrators (see the options below).

### Using the chat

| Element | Meaning |
|---|---|
| Lock / globe on a channel | encrypted channel / public channel (default key, anyone in range can read it) |
| Star on a node | favourite on the gateway; favourites have their own section above the other nodes |
| Red ⊘ on a node | the gateway drops everything it receives from this node (see below) |
| Blue dot | unread messages in that conversation |
| Number next to the time | how many messages of that conversation are stored in Home Assistant |
| `✓` on a sent message | heard by the mesh (a neighbour relayed it) |
| `✓✓` on a sent message | acknowledged by the recipient (direct messages) |
| `?` on a sent message | no acknowledgement within a minute |
| `!` on a sent message | failed, with the routing error as tooltip |
| "… via Home Assistant" under a message | which Home Assistant user, automation or bridge sent it |
| "6.3 dB · -92 dBm · 1 hop" under a received message | how the gateway heard it: signal to noise, signal strength, and how many relays it passed ("direct" when none) |
| Byte counter next to the composer | Meshtastic text messages are limited to 200 bytes, prefix included; an emoji takes 4 to 7 of them |
| ↩ next to a message | reply to it (see below) |
| Grey box with a name above a message | the message it answers; click it to jump to the original |
| ☺ in the composer | opens a strip with the emoji you used last; ⌃ at its end shows all emoji |
| Bin icon in the header | administrators can delete the stored history of a conversation; messages on devices are not affected |
| Name or ⓘ in the header | opens the details of the node or channel (see below) |

### Replies and emoji

<p align="center"><img src="docs/mesh-chat/replies.png" width="800" alt="Reply bar above the composer, quoted messages and the emoji picker"></p>

Point at a message and press ↩ (on a touch screen the button is always shown) to answer it: the message appears above
the composer, and Escape or ✕ drops the reply again. The answer is sent as a native Meshtastic reply, so the Meshtastic
apps show it as a quote as well and it costs no extra bytes. Replies you receive from the mesh show the quoted
message in the same way; the quoted text is kept with the reply, so it is still there after the original has been
deleted from the history. Only messages that carry a packet id can be answered, which is every message received or
sent since this feature exists.

☺ in the composer opens a compact strip with the eight emoji you used last (it starts with 👍 ❤️ 😂 🙏 👋 ✅ 🥾 🔥,
and is kept in your browser); a click puts the emoji at the cursor. ⌃ at the end of the strip opens the full list
(smileys, gestures, outdoors, weather, radio) above it.

<p align="center"><img src="docs/mesh-chat/emoji.png" width="800" alt="The emoji strip with the full list opened above it"></p>

Emoji are plain text on the mesh, so every Meshtastic app shows them, but each takes several of the 200 bytes of a
message, and small device screens may not be able to draw them.

### Node details, favourites and the map

Hovering a node in the list shows the essentials: hardware, role, when it was last heard, hops, SNR and battery.
Clicking the name in the conversation header opens the details pane; on phones it replaces the conversation.

<p align="center"><img src="docs/mesh-chat/node-details.png" width="800" alt="Mesh Chat with the details of a node open on the right: position with distance and bearing, a map, security flags, the Home Assistant device and the request buttons"></p>

For a **node** the pane shows the user ID, hardware and role, how it was last heard (time, hops, SNR, RSSI, via MQTT),
how many of its messages are stored and when the last one arrived, the last device metrics the gateway received
(battery, voltage, channel and air utilisation, uptime), the position with its precision and age, the favourite and
public-key flags and, when the node has one, a button to its Home Assistant device. The **Ask the node** buttons send the integration's existing requests over the mesh – telemetry (device,
environment, power or air quality metrics), position and traceroute – and show the reply, including the route with the
SNR of every hop. Requests can take up to a minute. When a node does not answer, the reply says why: *Routing error:
MAX_RETRANSMIT* means the gateway sent the request, retried the maximum number of times and heard nothing back (the
node is probably out of range, offline or asleep), *No response received within 60 seconds* is the timeout.

**Favourites** – the star next to a node (in the list and in the details pane) stores the favourite in the gateway's
node database, exactly like the Meshtastic apps do, so the gateway's own screen and every client connected to it see it
too. Each gateway keeps its own favourites and has no star itself. Favourites have their own section in the list. Setting favourites changes the device, so it is limited to Home Assistant
administrators; reading details and sending requests follow the gateway's "Only administrators" option like the chat.

**Ignoring a node** – administrators can block a node with ⊘ next to the star, like *Ignore* in the Meshtastic apps: in the
list, where a mouse has to point at the node to show it, or in the details pane. The gateway then drops everything it receives from that node: its messages no longer reach Home Assistant
or any app connected to the gateway, and the gateway does not relay them. The gateway also deletes what it knows about
the node, such as its position and, depending on the firmware, its public key. Messages already stored in Home Assistant
stay. An ignored node disappears from the list: choose **Show** > *Ignored nodes* above the direct messages to see it, a
favourite included, and press ⊘ again to stop ignoring it. What it sent in the meantime is not recovered, and direct messages can
fail until the gateway has heard its public key again.

<p align="center"><img src="docs/mesh-chat/node-list.jpg" width="800" alt="The node list with a Favourites section and the Sort choices open"> </p>
<p align="center"><img src="docs/mesh-chat/node-list-phone.jpg" width="240" alt="The node list on a phone, with a star on every node"></p>

**Map and location** – when the node has a position the pane shows the distance and bearing from the gateway and
a small map with the node and the gateway; *Open the map* opens the full map view centred on the node. No external
map service is involved: the map is Home Assistant's own map engine.

<p align="center"><img src="docs/mesh-chat/channel-details.png" width="800" alt="Mesh Chat with the details of a channel open: encryption, MQTT uplink and downlink, gateway radio settings and the nodes heard on the channel"> </p>
<p align="center"><img src="docs/mesh-chat/phone-actions.png" width="240" alt="Node details on a phone: the request buttons with a telemetry reply and a traceroute"></p>

For a **channel** the pane shows the index and role, the encryption (public default key, AES-128 or AES-256), MQTT
uplink and downlink together with the gateway's MQTT state, the position precision shared on the channel, the gateway's
region, modem preset and hop limit, and the activity in the stored history: how many messages were kept, the first and
last one and the nodes heard on the channel – click one to open its direct messages.

### Channel management

Channels are read-only until the **Channel management from the chat** option is set to *Administrators only* or
*All chat users*. Then the channel details end with an **Edit channel** form and a **Share** section, and the
channel list gets a **+** to create a channel in a free slot.

<p align="center"><img src="docs/mesh-chat/channel-management.png" width="800" alt="Channel details with the edit form, the disable button and the QR code to share the channel"></p>

- Create: pick the slot, a name of up to 11 characters, the key (a new random AES-256 key by default, AES-128, the
  public default key, none, or a key you paste in base64), MQTT uplink and downlink, and the position precision
  shared on the channel. If the reply to a new channel is lost, the form keeps its slot and what you entered. Once the
  gateway lists a channel in that slot, the form names it and offers to show it instead of creating a second one.
  While a create or edit form is open, a gateway list that fails to load doesn't close it: the chat keeps the last
  list and tries again every 10 seconds.
- Edit: rename, change the key, the MQTT flags or the position precision; disable a secondary channel (the stored
  history stays). Every change is summarised in a confirmation dialog before it is sent, and the gateway applies it
  immediately without a reboot. If the slot holds a different channel by then, nothing is changed and you are asked
  to open the channel again.
  A change only counts as saved once the gateway reads the slot back with the new
  settings; if the gateway rejects the write, the change is reported as failed.
- If the gateway doesn't confirm a change, the channel is read again to see whether it was applied, which can take
  about 45 seconds. Until the outcome is known, messages for a channel that gets another name or key wait, and they
  fail if that takes too long. They are not sent if the channel was replaced. The same happens when the gateway
  confirms a change but doesn't answer the read after it. The channel is read until the gateway answers. After a
  restart of the gateway, messages on that channel are refused until then.
- The primary channel can be renamed and its flags changed, but its key and role stay as they are: a wrong primary
  key cuts the gateway off the mesh, so that change is left to the Meshtastic app on the device.
- Share: the QR code and link contain the channel settings including the key, in the same format the Meshtastic
  apps use (`https://meshtastic.org/e/…`). Scanning adds the channel on a phone; the second link carries all
  enabled channels with the gateway's LoRa settings.

Keys and the share link are only shown to users allowed to manage channels. Changes are written to the Home
Assistant log with the user's name.

### Your gateway and the map of the mesh

- **Direct message from a channel**: click the sender's name above a received message to open the direct messages
  with that node.
- **Your gateway**: the row above the channels is the connected node itself. It opens the same details pane with
  gauges on top (channel utilisation, transmit air time, battery, nodes known, messages today) and a *Gateway*
  section: Home Assistant entry, firmware, hardware, role, region, modem preset, hop limit, TX power, MQTT, and how
  many channels and nodes it has.

- **Names of your gateway**: administrators can change the long and short name of the connected node in its details,
  under *Settings*. The limits are those of the node's firmware: 4 bytes for the short name, 24 for the long one (39
  before firmware 2.8). The node announces its new name to the mesh and restarts, as it does after a change in the
  Meshtastic apps.
- **Role of your gateway**: administrators can change the role of the connected node in its details, under *Settings*,
  with the roles and descriptions of the Meshtastic apps. The node restarts to apply it.
- **LoRa settings of your gateway**: administrators can change the region, modem preset and hop limit of the connected
  node in its details, under *Settings*. Only what the node's firmware offers can be chosen: since firmware 2.8 the
  node reports the presets each region allows. A new region or preset puts the frequency slot back to automatic, and
  the node may restart. After the first region of a new node the gateway is set up again, as firmware 2.8 then gives
  the node its key and number, and the settings are compared with the requested ones once it is back.

<p align="center"><img src="docs/mesh-chat/gateway.png" width="800" alt="The gateway's details with the gauges, and received messages with their signal under the text"></p>
- **Map of the mesh**: the map button in the toolbar replaces the conversation with a full-size map of every node
  that reported a position, drawn with Home Assistant's map engine but the chat's own markers (short name on a
  coloured circle, full name on hover). A marker opens the node's details; the close button returns to the chat.
  *Open the map* in a node's details opens the same view centred on that node.

<p align="center"><img src="docs/mesh-chat/map.png" width="800" alt="Map view: full-size map with the chat's own node markers"></p>

A node that shares its position with limited precision gets a circle of that accuracy around its marker (exact
positions, and ones coarser than 50 km, get none), on the full map and in the details map. The circle is not a radio
range: it shows how precisely the node tells the mesh where it is, taken from the precision bits of its position
packets. Your own gateway's position is exact in its node list, so its circle shows what the mesh sees instead: the
position precision of its primary channel (none when that channel shares full precision or no position).

Nodes with a `device_tracker` entity (the nodes selected in the integration options) are the ones Home Assistant's
own Map panel and automations know as well; the chat map does not need them.

### Options

| Option | Default | Description |
|---|---|---|
| Only administrators can use the chat | on | Turn off to let every Home Assistant user read and send messages through this gateway |
| Prefix messages with the sender's name | off | All messages sent from Home Assistant come from the gateway node. When on, the Home Assistant user's name is added, e.g. `Alex B.: on my way` |
| Messages kept per conversation | 200 | Older messages are removed once a conversation reaches this size |
| Channel management from the chat | off | *Administrators only* or *All chat users* lets those users create, rename, re-key, enable or disable channels on the gateway from the channel details; off keeps channels read-only |

History is kept in `.storage/meshtastic.chat.<entry id>` and removed when the gateway is deleted.
`.storage/meshtastic.chat_fingerprint` holds a random value of this installation, with which the panel recognizes a
changed channel without learning its key.

### Automations and other chats

While Mesh Chat is enabled for a gateway, messages sent with the `meshtastic.send_text` action are kept in the chat
history too. The action keeps its `ack` option: with `ack: true` the message shows its delivery state, without it (the
default of the action) it is sent once and shown as sent, with no delivery tracking. Messages that answer or react to
another (`reply_id`, `is_reaction`) are sent as they are and not kept in the history. The optional `sent_by` field (up
to 64 characters) labels them:

```yaml
action: meshtastic.send_text
data:
  channel: "1"
  text: "Garage door opened"
  ack: true
  sent_by: "Garage automation"
```

Every message sent through the chat (from the panel or the action) fires a `meshtastic_chat_message_sent` event once
its delivery is settled, with the target, the text, the applied name prefix, the `sent_by` label and the status.
Together with the `meshtastic_api_text_message` event for received messages this is all that is needed to mirror a
channel to another chat. Channel numbers are per gateway, so filter on the node number of the gateway as well:

```yaml
triggers:
  - trigger: event
    event_type: meshtastic_chat_message_sent
    event_data:
      gateway: 3771721320
      to:
        channel: 1
actions:
  - action: notify.mobile_app_phone
    data:
      message: "{{ trigger.event.data.sent_by or 'Gateway' }}: {{ trigger.event.data.message }}"
```

A ready-made bridge built on these hooks exists for Telegram:
[meshtastic-telegram-bridge](https://github.com/rdkmedia0/meshtastic-telegram-bridge).

## Contributions are welcome!

If you want to contribute to this please read the [Contribution guidelines](CONTRIBUTING.md)

***

[commits-shield]: https://img.shields.io/github/commit-activity/y/meshtastic/home-assistant.svg?style=for-the-badge
[commits]: https://github.com/meshtastic/home-assistant/commits/main
[license-shield]: https://img.shields.io/github/license/meshtastic/home-assistant.svg?style=for-the-badge
[releases-shield]: https://img.shields.io/github/release/meshtastic/home-assistant.svg?style=for-the-badge
[releases]: https://github.com/meshtastic/home-assistant/releases

