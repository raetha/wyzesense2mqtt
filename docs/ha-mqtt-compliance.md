# Home Assistant MQTT Discovery Compliance Notes

This file tracks the Home Assistant / MQTT integration version against which the discovery payloads in `mqtt.py` have been reviewed and verified, so future changes have a baseline to diff against.

## Last verified

- **Home Assistant versions:** 2026.10.4, 2026.12.4 and 2027.1.0b0, each run for real against a Mosquitto broker holding every discovery payload and one message of each kind. All 99 entities of 12 devices are created and available, with nothing about them in the log.
- **Reviewed:** 2026-12-31

## Discovery format in use

All devices (hub, remotes, dongles, sensors) use the **device-based MQTT discovery format** (one retained config topic per device, with all of that device's entities listed under `components`):

```
homeassistant/device/ws2m_sensor_<mac>/config
```

This replaces the older per-entity format (`homeassistant/<component>/wyzesense_<mac>/<entity>/config`), which is still supported by HA but is no longer the recommended approach. Device-based discovery has been supported since **HA 2024.4**.

Each component entry includes:
- `platform` (e.g. `sensor`, `binary_sensor`) — required inside `components` since there's no longer a topic-derived component type.
- `unique_id`, `value_template`, `device_class`, etc.
- `value_template` with `| default('')`: a message carries only some of a sensor's values, HA ignores an empty result, and it logs a warning for a missing key.
- `entity_category`: HA refuses `config` on a `sensor` or `binary_sensor`.
- `has_entity_name: true`, with a short sentence-case name such as `"Extension probe"`. Two exceptions: `name: null` gives a device's main entity (contact, motion, leak, the keypad's alarm panel) the device's own name, and where the device class says it all (`battery`, `temperature`, `connectivity`) `name` is left out, so Home Assistant uses its own translated one.
- `availability` with `availability_mode: all`: a sensor's own status, its dongle's, the remote's if there is one, and the hub's (`<self_topic_root>/hub/<uuid>/status`, which is also the MQTT last will).

The sensors' `last_seen` entity has an `availability` of its own, the hub's status only, so that it still says when after the sensor is lost. A component's own fields win over the shared ones. Checked with Home Assistant 2026.12.4 on 2027-01-01.

Device-level fields (`device`, `origin`, `availability`, `availability_mode`, `state_topic`, `qos`) are set once at the top level and shared by all components.

## New entities added in 4.0.0

The following entities were added across all sensor device pages:

| Entity | Platform | Category | Sensor types |
|---|---|---|---|
| Sensor name | `text` | config | All sensors |
| Device class | `select` | config | Contact and motion sensors |
| Invert state | `switch` | config | Contact and motion sensors |
| Arm PIN capture | `button` | config | Keypad only |
| Clear all PINs | `button` | config | Keypad only |
| PIN count | `sensor` | diagnostic | Keypad only |

The service device gains:

| Entity | Platform | Category |
|---|---|---|
| Log level | `select` | config |

All configuration entity commands arrive on `<self_topic_root>/sensor/<mac>/<entity>/set` topics. State is published retained to `<self_topic_root>/sensor/<mac>/<entity>` so entities display the current value immediately after HA restarts.

`invert_state` is only available for contact and motion sensors. When enabled, `payload_on` and `payload_off` are swapped in the HA discovery payload — the raw MQTT data topic is unchanged.

## MQTT QoS and retain policy

QoS and retain can't be configured (3.x had `mqtt_qos` and `mqtt_retain`). They are fixed per message type for correctness:

| Message type | QoS | Retain | Rationale |
|---|---|---|---|
| Status (online/offline), and the hub's last will | 1 | true | HA must recover availability after restart |
| Discovery config | 1 | true | HA must recover entity config after restart |
| Sensor data payload | 0 | false | High-frequency; stale reads undesirable |
| Commands (buttons, selects) | 1 | false | Reliable delivery; must not replay on reconnect |
| Last seen | 1 | true | HA must recover it after restart; the next message may take hours |
| Number/config state topics | 1 | true | HA must recover current values after restart |

Everything retained is published again after each reconnect to the broker, which may have lost it. Home Assistant ignores a discovery message it already has, so its birth message (`homeassistant/status`) isn't needed.

## Discovery payload tagging & manual cleanup

Every device discovery payload includes `origin.name: "WyzeSense2MQTT"`, which identifies the payload as ours. `origin` is part of the HA device discovery schema, so this is the only tagging the payload can carry — HA validates device discovery payloads strictly and **rejects unknown top-level keys** ("extra keys not allowed"), so no custom keys (such as an embedded schema version) may ever be added to a discovery payload. The discovery schema version is instead tracked in `migrations.yaml` and is derivable from the topic path itself: v2 topics live under `<hass_topic_root>/device/ws2m_sensor_<mac>/config`, while v1 topics used the legacy per-entity `<hass_topic_root>/<platform>/wyzesense_<mac>/<entity>/config` form. Tooling (see below) uses the topic path plus `origin.name` and the `wyzesense_<mac>_*` component unique_ids to find and identify our retained discovery topics on the broker.

Additionally, the sensor data payload (published to `<self_topic_root>/sensor/<mac>`) includes `ws2m_version` and `ws2m_discovery_schema`. Since several entities use (until 5.0, which removes the attributes) `json_attributes_topic` pointing at this topic, these show up as entity attributes in HA — a quick visual check that a device is running the schema you expect, and a hint that something's stale if a device's attributes show an old `ws2m_discovery_schema` after an upgrade. Data payloads are not validated by HA, so metadata keys are safe there; keypad `pins` are stripped before publishing so PIN codes never appear on the broker.

### `cleanup-discovery` CLI

The versioned migration in `DongleWorker._init_sensors()` only handles sensors still present in `sensors.yaml`. If a sensor was removed by hand (edited out of `sensors.yaml`/`state.yaml` after a failed unpair, rather than via the `remove` MQTT topic), its discovery topic(s) can be orphaned indefinitely.

This is implemented in **`cli/mqtt_tool.py`** (not the main bridge process, which should be invoked via `__main__.py` or `service.sh`):

```
python3 -m cli.mqtt_tool cleanup-discovery [--apply] [--listen-seconds N]
```

This subscribes to all known discovery wildcards — both the current device-based format and the legacy per-entity format, since they live under different topic paths:

- v2: `homeassistant/device/+/config`  (covers sensor, hub, remote, and dongle devices; the tool filters to `ws2m_sensor_<mac>` device-ids only)
- v1: `homeassistant/sensor/+/+/config`, `homeassistant/binary_sensor/+/+/config`

then waits (`--listen-seconds`, default 5) for the broker to replay retained messages (there's no "list retained topics" API — this is the same approach a tool like MQTT Explorer uses under the hood). It then:

- Filters to payloads that look like ours: the device-id topic segment is `ws2m_sensor_<mac>` (v2) or `wyzesense_<mac>` (v1, and not `wyzesense_bridge_...`), and a `unique_id` in the payload starts with `wyzesense_<mac>_`. (v1 payloads predate the `origin` tag, so identification relies on the topic/unique_id naming convention rather than `origin.name`.)
- Flags any whose MAC isn't in `sensors.yaml`.
- Without `--apply`, just lists what it found (dry run).
- With `--apply`, clears the found topic(s) plus any other schema versions' topics and state/status topics for that MAC.

If retained messages don't arrive within `--listen-seconds`, increase it — broker replay speed can vary.

### Discovery schema migration (automatic on upgrade)

Because retained MQTT messages don't disappear just because the code that published them changed, switching discovery formats can otherwise leave stale/duplicate entities in HA until the old retained configs are cleared.

To handle this (now and for any future discovery format change), there's a small versioned migration system in `mqtt.py`:

- `DISCOVERY_SCHEMA_VERSION` (currently `2`) identifies the shape of discovery payloads this version of wyzesense2mqtt publishes.
- `_MIGRATION_STEPS` is a list of functions, one per schema version transition, each clearing the retained topics published by that version.
- `migrations.yaml` in the data directory records the schema version last seen on disk.
- On startup, `DongleWorker._init_sensors()` compares the recorded version to `DISCOVERY_SCHEMA_VERSION`. If older, it runs every cleaner for the versions in between (once per known sensor), then updates `migrations.yaml`. This is a one-time pass per upgrade — already-migrated installs do nothing extra on subsequent restarts.
- `MqttGateway.clear_sensor()` (used when a sensor is fully removed/unpaired) runs *every* cleaner regardless of recorded version, so a full removal never leaves stale entities behind.

### Reusing this for a future discovery format change

If a future HA/MQTT change means the topic structure needs to change again:

1. Add a `_migrate_to_v3` function with the same arguments as `_migrate_to_v2` in `mqtt.py` that clears whatever topics **v2** (the current format) published — i.e. the cleaner for version *N* always clears what version *N* itself published, so it can be run when migrating *away* from that version.
2. Append `_migrate_to_v3` to `_MIGRATION_STEPS` in `mqtt.py`.
3. Update `MqttGateway.publish_sensor_discovery()` to publish the new v3 format.
4. Add a builder function to `_COMPONENT_BUILDERS` if the component structure changes.
5. Bump `DISCOVERY_SCHEMA_VERSION = 3`.
6. Update this doc's "Last verified" section.

Existing installs will then automatically clear their v2 (and, if still pending, v1) topics on first startup with the new code, exactly as the v1→v2 migration does today.

## For future reviewers

When updating this again:
1. Check the current MQTT discovery schema at <https://www.home-assistant.io/integrations/mqtt/> (the "MQTT Discovery" section), specifically for changes to the `components`/device-based format, `origin`, and entity-naming (`has_entity_name`) conventions.
2. Update the "Last verified" version/date above.
3. Re-test discovery by deleting a sensor's retained config topic, restarting the bridge, and confirming entities appear correctly named under a single device in Settings → Devices & Services → MQTT.
