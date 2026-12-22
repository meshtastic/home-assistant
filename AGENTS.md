# AGENTS.md

The Meshtastic Home Assistant integration: a HACS custom integration that turns Meshtastic nodes into Home Assistant
gateways. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup and the license, [README.md](README.md) what users see,
including every bus event.

## Commands

```sh
scripts/setup                                         # uv sync, dev and test groups
scripts/lint                                          # ruff format and ruff check --fix
uv run ruff check . && uv run ruff format --check .   # lint as CI runs it
uv run mypy
uv run python -m pytest tests
uv run python -m pytest tests/test_tcp_proxy.py -k disconnect   # one test
scripts/develop                                       # standalone Home Assistant on config/configuration.yaml
scripts/build_web_client vX.Y.Z                       # rebuild the bundled web client from a meshtastic/web tag
```

## Done means

- Ruff, mypy and pytest pass, and you ran them after the last edit.
- A behavior change has a test that fails without it.
- The README matches, the event table included, and new strings are in `translations/en.json`.
- The pull request says which Home Assistant and firmware versions it ran against. The tests use a fake radio, so say
  plainly when nothing ran against a real node or `meshtasticd`.

## Staying in line with Meshtastic

This is a Meshtastic client like the phone apps, on the same meshes. When sources disagree:

1. [meshtastic/protobufs](https://github.com/meshtastic/protobufs) defines the wire format.
2. [meshtastic/firmware](https://github.com/meshtastic/firmware) defines behavior, where the proto comments are unclear.
3. [meshtastic/design](https://github.com/meshtastic/design/tree/master/standards) defines what clients show and call
   things. Open `[ALIGNMENT]` issues in that repo hold decisions the standards don't have yet.
4. [Android](https://github.com/meshtastic/Meshtastic-Android) and [Apple](https://github.com/meshtastic/Meshtastic-Apple)
   show how the main clients do it.

Home Assistant's own conventions win for entities, config flows and services.

- Read the source before writing a protocol rule, and name the firmware symbol in a comment when you copy one. Don't infer
  behavior from a field name, another library or memory.
- Never invent a port number, field, topic or meaning here. A gap in the protocol is an issue or pull request upstream.
- Support released firmware, old and new. A `develop` branch feature is not one users have, and a field may be absent.
- Airtime is shared by everyone on the channel. Nothing sends on its own, polls the mesh or retries in a loop unless the
  user turned it on; prefer data the gateway already pushes.
- Use the org's words: node, direct message, broadcast, channel, modem preset, region. Never "repeater" for a role.
- Keep values in the metric units the node sends as `native_unit_of_measurement`; Home Assistant converts them.

Two skills in `.agents/skills/` hold the longer procedures: `bump-protobufs` for moving the protobuf pin, and
`check-upstream` for comparing this repo with current firmware and clients. Read the matching `SKILL.md` before that work.

## Where things are

One config entry is one gateway, reached over TCP, BLE or serial, and everything hangs off the client that entry owns.

- `aiomeshtastic/` is the integration's own asyncio client: transports, config handshake, node DB, packet decode. It does
  not use the `meshtastic` PyPI package.
- `aiomeshtastic/protobuf/` is generated from the `protobufs` submodule. Never edit it by hand.
- `api.py` bridges the client to Home Assistant: one listener per port number, each firing a `meshtastic_api_*` event.
- `coordinator.py` holds the node DB keyed by node number. Data is pushed; the 1 hour poll is a fallback.
- `meshtastic.py` is the `meshtastic` entity platform: gateway, channel and direct message entities.
- `renumber.py` follows nodes whose number changed.
- `field_metadata.py` reads role labels and `sensitive` flags from the protobuf descriptors.
- `meshtastic_tcp/` is the TCP proxy other clients connect through; `meshtastic_web/` is the bundled web client.

## Invariants

- **A node serves one phone-API client at a time.** meshtasticd and most firmware drop the previous TCP client when a new
  one connects. The TCP proxy and web client exist to share the gateway's connection. A client left connected after a
  failed setup fights the next one in a reconnect loop, so `async_setup_entry` disconnects on any failure after `connect`.
- **Node numbers are the keys.** Device identifiers are `(DOMAIN, str(node_num))`. Unique ids embed the number as an
  `_`-separated token (`{entry_id}_{platform}_{node}_{key}`, `{entry_id}_gateway_{node}`,
  `{entry_id}_channel_{node}_{index}`, `meshtastic_node_{node}`). Options store nodes as `{"id", "name", "public_key"}`.
- **Firmware 2.8 renumbers nodes** to `crc32(public_key)`. `_async_follow_renumbered_nodes` runs before the platforms on
  every setup and rewrites identifiers and unique ids in place, so entity ids survive. Any other node moves only when the
  node DB holds its key at that canonical number. The gateway moves when the node on the same connection still has the old
  gateway's key, or, with no old key known, sits at its own canonical number; otherwise it is a different node.
- **Node data is `MessageToDict` output.** Keys are protobuf JSON names (`longName`, `hwModel`, `environmentMetrics`) and
  fields at their default are absent, so `0` readings vanish and `hwModel` is missing for `UNSET`. A wrong key creates no
  sensor and raises no error; check new keys against the generated descriptors.
- **Firmware replays stored packets after a reconnect** with `rx_time` set to when the node was last heard. Receipt alone
  is not proof a node is alive; `coordinator.py` decides what advances `lastHeard`.
- **Events share one envelope** built by `_build_event_data`: `config_entry_id`, `node`, `data`, plus `message_id` on packet
  events. Users' automations depend on it, and the README event table is the contract.
- **Secrets never reach state attributes.** Gateway config and channel settings pass through
  `field_metadata.without_sensitive_*`, and diagnostics redact `sensitive_json_names()`. A new secret is handled by its
  `sensitive` tag in protobufs, not a list here.
- **The web client's API answers only under a token.** `meshtastic/web_client/open` (admins only) issues one bound to a
  config entry, held in memory. A bad token gets 403, never 401: Home Assistant's ban middleware counts every 401 as a
  failed login, and an open tab polls every few seconds.
- **The bundled web client is built, never edited.** Change `scripts/web-client/patches` and rebuild, or fix it in
  [meshtastic/web](https://github.com/meshtastic/web) when it is not specific to Home Assistant. Files are served
  case-sensitively, so a rebuild on macOS must not keep a stale tracked name.
- **Two Home Assistant versions matter.** `hacs.json` sets the minimum, which the `dev` group pins; users also run the
  current release. Check deprecations against both. Devices are per config entry, so look them up with
  `async_get_device_by_identifier(identifier, entry_id)`.

## Code Review Rules

Ruff, mypy and hassfest cover style and types. Flag these:

- A changed unique id, device identifier, event name or event field without a migration or a README note.
- Protocol behavior with no firmware or protobuf source behind it, or a copied constant that no longer matches.
- A `MessageToDict` key that is not in the descriptors, or an absent field treated as `0`.
- New mesh traffic the user did not ask for.
- A secret, private key or channel key in a log line, attribute, event or diagnostics.
- A second connection to a gateway that already has one, or an error path after `connect` that leaves it open.

## Pull requests

- One concern per pull request, with a Conventional title (`fix: ...`, `feat: ...`). It is squash-merged, so the title
  becomes the commit. Keep the summary and test plan to the sentence or two the template asks for.
- Look for open pull requests on the same files first, and read the issue a pull request says it fixes.
- No agent attribution in commits, pull requests or comments.
- `main` merges through the merge queue. Ruff, Pytest, HACS Validation and Hassfest Validation are required, and mypy runs
  inside the Pytest job. No approving review is required, so a maintainer's own pull request goes through the queue
  like any other. Enqueue once those four are green; the CLA check is not required.
- Workflow runs from first-time contributors' forks wait for a maintainer to approve them.
- Renovate merges its own minor, patch, digest and lock file updates. A major update waits for a maintainer. A
  `homeassistant` bump is approved on the dependency dashboard issue and merged by hand, together with the pins taken
  from that release: `pytest-homeassistant`, `protobuf`, `josepy`, `bleak`, `serialx` and the devcontainer's Python.
  `grpcio-tools` and `mypy-protobuf` move only with a protobuf regeneration.

## Releases

An agent never publishes a release or pushes a tag unless a maintainer asks for that version.

- Publishing a GitHub release for a `vX.Y.Z` tag builds the zip HACS installs and posts the notes to Discord
  `#home-assistant`; a prerelease skips Discord. Check the commit first, because the org blocks deleting tags.
- `release.yml` writes the version into `manifest.json` from the tag. Don't bump it in a pull request.
- Notes open with a sentence on what users get, then `## Added`, `## Fixed` and `## Changed` bullets that say what users
  notice and link the pull request. Call out anything that can change an existing automation.
