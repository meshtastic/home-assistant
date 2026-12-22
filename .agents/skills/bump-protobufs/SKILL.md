---
name: bump-protobufs
description: Move the vendored Meshtastic protobufs to a new release and bring the integration up to date with what changed. Use for any change to the `protobufs` submodule or `aiomeshtastic/protobuf/`, or when a new protobufs or firmware release adds a field, port number or enum value the integration should handle.
---

# Bump the protobufs

The schema is owned by [meshtastic/protobufs](https://github.com/meshtastic/protobufs). Never edit a `.proto` or a
generated file here; a schema change is a pull request there first.

## 1. Move the pin and read what changed

Pin a release tag. An untagged commit is only for a field the integration needs before the next tag.

```sh
git submodule update --init protobufs
old=$(git -C protobufs rev-parse HEAD)
git -C protobufs fetch --tags
git -C protobufs checkout vX.Y.Z
git -C protobufs diff "$old" HEAD -- 'meshtastic/*.proto' 'meshtastic/*.options'
git -C protobufs diff "$old" HEAD -- 'meshtastic/*.proto' | grep '^-' | grep -vE '^-\s*(\*|/\*|//)|^---'
```

The last command lists removed and changed lines. Most are a field that gained an option; a removed or renamed field,
enum value or message is the one that breaks things.

## 2. Regenerate

```sh
uv run --no-default-groups --group protobuf bash scripts/generate_protobufs
```

It needs GNU sed (`gsed` on macOS). The script rewrites package names with sed, so a new way of referring to a type
upstream fails here as `".meshtastic.X" is not defined`; fix the script, not the output. A failed run leaves the old
generated files in place and the gates still pass on them, so go on only once `__version__` in `protobuf/__init__.py`
matches the new pin. `git status` should show the
submodule, `protobuf/__init__.py` and the `_pb2` files, with any new `_pb2` files added to the commit. The script does not
delete the `.pyi` of a proto that is gone.

## 3. Sort each change

| change | what to do |
| --- | --- |
| removed or renamed field | search for the camelCase JSON name as well as the snake_case one. Node data is `MessageToDict` output, so mypy and the tests can pass while a sensor silently disappears |
| new port number | decide whether `Packet.app_payload` decodes it; if it does, `api.py` needs a listener and the README event table a row |
| new telemetry field | a sensor in `sensor.py` with the unit the proto comment gives, a translation, and nothing created while the field is absent |
| new config or channel field | shows up in gateway attributes by itself; confirm a secret carries `sensitive` in its `field_metadata`, and fix a missing tag in meshtastic/protobufs |
| new enum value | unknown values arrive as integers from newer firmware; check nothing maps the enum exhaustively |
| a field the sender sets | receiving it is half the job; check whether the integration's own sends should set it |
| deprecated field | keep reading it, since older firmware still sends it. Prefer the replacement when both are present |
| changed `.options` size | compare with the limits copied into `interface.py` |

Users run firmware older and newer than the pin, so a new field is always optional.

## 4. Verify

Run the gates in `AGENTS.md`. Then commit the submodule pointer together with the regenerated files. Put new sensors or
events in their own pull request, so the bump stays reviewable, and list in the bump's description what it leaves out.
