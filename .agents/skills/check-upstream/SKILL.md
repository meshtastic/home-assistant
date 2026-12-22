---
name: check-upstream
description: Compare the integration with current Meshtastic firmware, protobufs, clients and design decisions, and list where it has drifted. Use when a new firmware or protobufs release comes out, before a release of this integration, when a bug may come from changed firmware behavior, or when adding a feature another Meshtastic client already has.
---

# Check against upstream

The output is a list of differences with a source for each one. Fix them in separate pull requests.

## 1. Get the sources

```sh
up=$(mktemp -d)
fw=$(gh release view --repo meshtastic/firmware --json tagName --jq .tagName)
git clone --quiet --depth 1 --branch "$fw" https://github.com/meshtastic/firmware "$up/firmware"
git clone --quiet --depth 1 https://github.com/meshtastic/protobufs "$up/protobufs"
gh release list --repo meshtastic/firmware --limit 5
git submodule status protobufs
```

`gh release view` gives the latest stable release. Many users run a prerelease (alpha), so check the newest one that is not
marked revoked as well, and say which tag each finding is from. The `develop` branch can still change.

## 2. Rules copied from firmware

These are hard-coded here and nothing fails when firmware changes them. Grep for the symbol, compare the value.

| rule | here | upstream |
| --- | --- | --- |
| a node is online for 2 hours | `POSITION_STALE_AFTER` in `device_tracker.py` | `NUM_ONLINE_SECS` in firmware `src/mesh/` |
| node number from the public key | `canonical_node_num` in `renumber.py` | `crc32Buffer(` on `public_key` in `src/mesh/NodeDB.cpp` (2.8 and later) |
| name of an unnamed channel | `channel_id`, `_MQTT_PRESET_CHANNEL_IDS` in `aiomeshtastic/interface.py` | `getModemPresetDisplayName` in `src/DisplayFormatters.cpp` |
| MQTT topics the gateway subscribes to | `_mqtt_downlink_topics` in `aiomeshtastic/interface.py` | `MQTT::sendSubscriptions` in `src/mqtt/MQTT.cpp` |
| MQTT proxy message size | `_MQTT_PROXY_*_MAX_SIZE` in `aiomeshtastic/interface.py` | `MqttClientProxyMessage` in protobufs `meshtastic/mesh.options` |
| delay before a restart | `_RESTART_DELAY_S` in `aiomeshtastic/interface.py` | `DEFAULT_REBOOT_SECONDS` in `src/configuration.h` |
| config-only handshake id | `_CONFIG_ID_MINIMAL` in `aiomeshtastic/connection/__init__.py` | `SPECIAL_NONCE_ONLY_CONFIG` in `src/mesh/PhoneAPI.h` |
| packets replayed after the handshake | `_api_packet` in `coordinator.py` | the replay phases in `src/mesh/PhoneAPI.cpp` (2.8 and later) |
| text message limit | `CHAT_MAX_TEXT_BYTES` in `const.py` | `MESSAGE_CHARACTER_LIMIT_BYTES` in Meshtastic-Android |

Add a row when a pull request copies another rule.

## 3. Protobufs

If the pin is behind the latest tag, read the diff as in the `bump-protobufs` skill. Comments count: fields often gain
their exact meaning, a deprecation or a `since_firmware` after they were added.

## 4. Clients and design

```sh
gh issue list --repo meshtastic/design --state open --search '"[ALIGNMENT]" in:title' --limit 50
gh api repos/meshtastic/design/contents/standards/meshtastic_design_standards_latest.md -H 'Accept: application/vnd.github.raw'
```

Take what applies to data and wording: units, terminology, battery and power state, what a value means when it is absent.
Phone layout rules don't apply to Home Assistant entities; colors, icons and touch targets do apply to the Mesh Chat
panel. For a feature the apps have, read how Android and Apple handle its edge cases and link the file you followed.

## 5. Report

For each difference give the file here, the upstream file with its tag, what a user sees, and whether to change this repo
or raise it upstream. Search open issues and pull requests first. Leave out anything you did not confirm in source.
