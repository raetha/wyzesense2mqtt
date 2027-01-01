"""
MQTT gateway for WyzeSense2MQTT.

MqttGateway wraps the paho-mqtt client and owns:
  - Connection lifecycle (connect, reconnect, disconnect)
  - Publishing (JSON and raw)
  - HA MQTT discovery payload construction (device-based format, HA ≥ 2024.4)
  - Discovery schema migration (clearing stale retained topics on upgrade)

Sensor component architecture
------------------------------
Each sensor type maps to a *component builder* function that returns a fresh
dict of ``{ entity_key: component_payload_dict }``.  Additional builders
are appended to every sensor regardless of type:

  _build_diagnostic_components(sensor_type)    — signal_strength, die_temp,
                                                  battery/battery_voltage
                                                  (battery entities omitted
                                                  for chime — no battery)
  _build_last_seen_components(topic, hub)      — when it was last heard from
  _build_sensor_action_components(mac, topic)  — remove button
  _build_sensor_config_components(mac, sensor, mac_topic) — name/class/invert

Builders always return *new* dicts so the inject loop can safely mutate the
component payloads (stamping in unique_id, has_entity_name, value_template)
without corrupting any shared module-level state.

Adding a new universal sensor entity is a one-line addition to
_build_diagnostic_components() or _build_sensor_action_components().
Adding a new dongle entity means editing _build_dongle_components().
Adding a new hub entity means editing _build_hub_components().
Adding a new sensor type means adding a builder and registering it in
_COMPONENT_BUILDERS.

HA device hierarchy
--------------------
  ws2m_hub_<uuid>       — software hub device (singleton per ws2m instance)
    └─ ws2m_dongle_<mac>  — physical USB dongle device (one per connected dongle)
         └─ wyzesense_<mac> — individual Wyze sensor

Discovery schema versioning
----------------------------
DISCOVERY_SCHEMA_VERSION is a single project-wide constant that covers all
discovery payloads.  Bump it whenever *any* topic structure or payload shape
changes, and add the corresponding cleanup to ``migrate_to_v<N>`` in the
_MIGRATION_STEPS list below.

Schema history
  v1 — legacy per-entity sensor topics + 3.x bridge topic:
         <hass_topic_root>/<platform>/wyzesense_<mac>/<entity>/config
         <hass_topic_root>/binary_sensor/wyzesense_bridge_<mac>/connection_state/config
  v2 — device-based topics; hub + dongle + remote split (4.0.0):
         <hass_topic_root>/device/ws2m_sensor_<mac>/config     (sensor)
         <hass_topic_root>/device/ws2m_hub_<uuid>/config       (software hub)
         <hass_topic_root>/device/ws2m_dongle_<mac>/config     (hardware dongle)
         <hass_topic_root>/device/ws2m_remote_<uuid>/config    (remote)

The single ``discovery_schema_version`` key in migrations.yaml tracks where
each installation is up to.  All device and sensor topics are migrated
together in one pass.

MQTT QoS and retain policy
----------------------------
QoS and retain values are hardcoded per-message type rather than being user-
configurable.  This matches the behaviour of modern bridges (e.g. Zigbee2MQTT)
and ensures sensible defaults without burdening users with MQTT semantics.

  Status topics (online/offline):  QoS 1, retain=True
    — Retained so HA recovers the correct availability state after a restart.

  Discovery topics:                QoS 1, retain=True
    — Retained so HA re-imports entity config after a restart without waiting
      for the next bridge publish cycle.

  Data topics (sensor payloads):   QoS 0, retain=False
    — High-frequency; at-most-once delivery is appropriate.  Not retained so
      HA does not display stale sensor readings after a long silence.

  Command topics (button/select):  QoS 1, retain=False
    — At-least-once delivery so commands are not silently dropped, but not
      retained so commands do not replay on reconnect.

  Number state topics (chime):     QoS 1, retain=True
    — Retained so number entities recover their current value in HA after restart.
"""

import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

import paho.mqtt.client as mqtt
from config import get_migration_value, set_migration_value
from sensors import BINARY_SENSOR_TYPES, DEVICE_CLASS_OPTIONS, INVERTIBLE_SENSOR_TYPES, SENSOR_TYPES
from ws2m_version import BUILD

# ---------------------------------------------------------------------------
# Fixed constants
# ---------------------------------------------------------------------------

# Discovery schema version — bump when a release leaves topics behind that have to be cleared.
DISCOVERY_SCHEMA_VERSION = 2

# Valid log level choices exposed via the HA log_level select entity.
LOG_LEVEL_OPTIONS: list[str] = ["DEBUG", "INFO", "WARNING", "ERROR"]

# ---------------------------------------------------------------------------
# Per-message QoS / retain constants
# ---------------------------------------------------------------------------

QOS_STATUS = 1
QOS_DISCOVERY = 1
QOS_DATA = 0
QOS_COMMAND = 1
QOS_NUMBER = 1

RETAIN_STATUS = True
RETAIN_DISCOVERY = True
RETAIN_DATA = False
RETAIN_COMMAND = False
RETAIN_NUMBER = True


def hub_status_topic(cfg: dict, hub_id: str) -> str:
    """Topic that says whether the hub runs; its last will, so the broker says so after a crash."""
    return f"{cfg['self_topic_root']}/hub/{hub_id}/status"


# ---------------------------------------------------------------------------
# Per-sensor-type HA MQTT discovery component builders
#
# Each builder receives (sensor_mac, sensor_config, mac_topic) and returns
# a *fresh* dict of { entity_key: component_payload_dict }.
# Common fields (unique_id, has_entity_name, value_template) are injected by
# publish_sensor_discovery after all builders have run.
#
# Names: None for the device's main entity (it gets the device's own name), left
# out where the device class says it all (Home Assistant then uses its own,
# translated name, such as "Battery"), and sentence case otherwise.
# ---------------------------------------------------------------------------


def _build_state_sensor_components(sensor_mac: str, sensor: dict, mac_topic: str) -> dict:
    """Components for sensors that report a single on/off state (contact, motion, PIR).

    Motion and contact sensors share the same HA component shape — one
    binary_sensor entity whose device_class and payload labels come from
    SENSOR_TYPES.  Use this builder for any sensor_type that maps to a
    single boolean reading with no additional entities.

    invert_state: when True the payload_on/payload_off values are swapped so
    HA interprets the hardware state in reverse — useful for sensors installed
    in a non-standard orientation (e.g. a contact sensor inside a doorbell
    chime box that reads 'closed' when the bell rings).  The raw MQTT payload
    from the sensor is unchanged; only the HA discovery config differs.
    """
    sensor_type = sensor.get("sensor_type", "unknown")
    type_meta = SENSOR_TYPES.get(sensor_type, SENSOR_TYPES["unknown"])

    # Use per-sensor device_class override if set; fall back to type default.
    device_class = sensor.get("class", type_meta.get("device_class", "opening"))

    payload_on = type_meta.get("state_on", "open")
    payload_off = type_meta.get("state_off", "closed")

    # Swap payloads for invert_state.  Only applicable to invertible types.
    if sensor.get("invert_state") and sensor_type in INVERTIBLE_SENSOR_TYPES:
        payload_on, payload_off = payload_off, payload_on

    return {
        "state": {
            "platform": "binary_sensor",
            "name": None,
            "device_class": device_class,
            "payload_on": payload_on,
            "payload_off": payload_off,
            "json_attributes_topic": mac_topic,
        }
    }


def _build_leak_sensor_components(sensor_mac: str, sensor: dict, mac_topic: str, probe_available: bool = True) -> dict:
    """Components for the Wyze leak sensor (binary state + optional probe entities).

    probe_available controls whether probe_state is included.  When no probe is
    connected the probe entities are omitted rather than left permanently unavailable.
    """
    type_meta = SENSOR_TYPES["leak"]
    components = {
        "state": {
            "platform": "binary_sensor",
            "name": None,
            "device_class": type_meta["device_class"],
            "payload_on": type_meta["state_on"],
            "payload_off": type_meta["state_off"],
            "json_attributes_topic": mac_topic,
        },
        "temperature": {
            "platform": "sensor",
            "device_class": "temperature",
            "state_class": "measurement",
            "unit_of_measurement": "°C",  # leak sensors report in Celsius
            "suggested_display_precision": 1,
            "json_attributes_topic": mac_topic,
        },
        "humidity": {
            "platform": "sensor",
            "device_class": "humidity",
            "state_class": "measurement",
            "unit_of_measurement": "%",
            "suggested_display_precision": 0,
            "json_attributes_topic": mac_topic,
        },
    }
    if probe_available:
        components["probe_state"] = {
            "platform": "binary_sensor",
            "name": "Extension probe",
            "device_class": type_meta["device_class"],
            "payload_on": type_meta["state_on"],
            "payload_off": type_meta["state_off"],
            "json_attributes_topic": mac_topic,
        }
    return components


def _build_climate_sensor_components(sensor_mac: str, sensor: dict, mac_topic: str) -> dict:
    """Components for the Wyze climate (temperature/humidity) sensor."""
    return {
        "temperature": {
            "platform": "sensor",
            "device_class": "temperature",
            "state_class": "measurement",
            "unit_of_measurement": "°F",  # climate sensors report in Fahrenheit
            "suggested_display_precision": 1,
            "json_attributes_topic": mac_topic,
        },
        "humidity": {
            "platform": "sensor",
            "device_class": "humidity",
            "state_class": "measurement",
            "unit_of_measurement": "%",
            "suggested_display_precision": 0,
            "json_attributes_topic": mac_topic,
        },
    }


def _build_keypad_components(sensor_mac: str, sensor: dict, mac_topic: str) -> dict:
    """Components for the Wyze Sense V2 Keypad.

    The keypad publishes three distinct event types to the same MAC topic:
      keypad_mode       — alarm_control_panel state (disarmed/armed_home/armed_away/triggered)
      keypad_motion     — PIR motion sensor on the keypad face
      keypad_pin_*      — PIN entry events (not exposed as HA entities; for automation use only)

    PIN management entities:
      pin_count  — sensor showing number of configured PINs (read-only)
      add_pin    — button that arms ws2m to capture the next hardware PIN entry
      clear_pins — button that wipes all configured PINs
    """
    command_topic = f"{mac_topic}/set"
    pin_count = sensor.get("pins", [])
    if isinstance(pin_count, str):
        pin_count = [pin_count] if pin_count else []
    return {
        "alarm_mode": {
            "platform": "alarm_control_panel",
            "name": None,
            "state_topic": mac_topic,
            "command_topic": command_topic,
            "value_template": "{{ value_json.alarm_mode | default('') }}",
            # HA offers every mode it knows unless told which ones the keypad has.
            "supported_features": ["arm_home", "arm_away", "trigger"],
            "payload_disarm": "disarmed",
            "payload_arm_home": "armed_home",
            "payload_arm_away": "armed_away",
            "payload_trigger": "triggered",
            "json_attributes_topic": mac_topic,
        },
        "motion": {
            "platform": "binary_sensor",
            "device_class": "motion",
            "payload_on": "active",
            "payload_off": "inactive",
            "json_attributes_topic": mac_topic,
        },
        "pin_count": {
            "platform": "sensor",
            "name": "PIN count",
            "state_topic": f"{mac_topic}/pin_count",
            "entity_category": "diagnostic",
        },
        "add_pin": {
            "platform": "button",
            "name": "Arm PIN capture",
            "entity_category": "config",
            "command_topic": f"{mac_topic}/add_pin",
            "payload_press": "arm",
        },
        "clear_pins": {
            "platform": "button",
            "name": "Clear all PINs",
            "entity_category": "config",
            "command_topic": f"{mac_topic}/clear_pins",
            "payload_press": "clear",
        },
    }


def _build_chime_components(sensor_mac: str, sensor: dict, mac_topic: str) -> dict:
    """Components for the Wyze Sense Chime (plug-in RF speaker, Wyze Doorbell V1 accessory).

    The chime is output-only.  ws2m sends CMD_PLAY_CHIME (0x70) when commanded.
    Three configurable parameters are exposed as HA number entities so the user
    can adjust them from the device page without editing sensors.yaml directly.
    ws2m persists changes back to sensors.yaml when values are updated via MQTT.

    ring_id valid values and tone mapping are undocumented; the full range 0–255
    is allowed.  See docs/protocol.md for how to explore ring IDs.
    """
    return {
        "play": {
            "platform": "button",
            "name": "Play sound",
            "command_topic": f"{mac_topic}/play",
            "payload_press": "PLAY",
        },
        "ring_id": {
            "platform": "number",
            "name": "Ring tone",
            "state_topic": f"{mac_topic}/ring_id",
            "command_topic": f"{mac_topic}/ring_id/set",
            "min": 0,
            "max": 255,
            "step": 1,
            "mode": "box",
        },
        "volume": {
            "platform": "number",
            "name": "Volume",
            "state_topic": f"{mac_topic}/volume",
            "command_topic": f"{mac_topic}/volume/set",
            "min": 1,
            "max": 9,
            "step": 1,
            "mode": "slider",
        },
        "repeat_count": {
            "platform": "number",
            "name": "Repeat count",
            "state_topic": f"{mac_topic}/repeat_count",
            "command_topic": f"{mac_topic}/repeat_count/set",
            "min": 1,
            "max": 9,
            "step": 1,
            "mode": "box",
        },
    }


# Map sensor_type → component builder.
# Sensors that report a single on/off state share _build_state_sensor_components.
_COMPONENT_BUILDERS: dict[str, Callable] = {
    "motion": _build_state_sensor_components,
    "motionv2": _build_state_sensor_components,
    "switch": _build_state_sensor_components,
    "switchv2": _build_state_sensor_components,
    "leak": _build_leak_sensor_components,
    "climate": _build_climate_sensor_components,
    "chime": _build_chime_components,
    "keypad": _build_keypad_components,
}


def _build_diagnostic_components(sensor_type: str) -> dict:
    """Diagnostic entities appended to every sensor's component list.

    Returns a fresh dict on every call so the inject loop can safely mutate
    the component payloads without corrupting shared module-level state.
    To add a new universal diagnostic entity, add an entry here.

    The chime (WCHIME1) is a plug-in accessory with no battery of its own;
    the AON_BATMON byte in its heartbeat reflects the IC's supply rail, not
    a battery, so battery_voltage/battery are omitted for that sensor type.
    signal_strength and die_temp remain applicable regardless of power source.
    The keypad reports a battery level on a scale of its own, and no chip temperature.
    """
    components = {
        "signal_strength": {
            "platform": "sensor",
            "device_class": "signal_strength",
            "state_class": "measurement",
            "unit_of_measurement": "dBm",
            "suggested_display_precision": 0,
            "entity_category": "diagnostic",
            "enabled_by_default": False,
        },
        "die_temp": {
            "platform": "sensor",
            "name": "Chip temperature",
            "device_class": "temperature",
            "state_class": "measurement",
            "unit_of_measurement": "°C",
            "suggested_display_precision": 0,
            "entity_category": "diagnostic",
            "enabled_by_default": False,
        },
    }
    if sensor_type == "keypad":
        del components["die_temp"]
    if sensor_type not in ("chime", "keypad"):
        components["battery_voltage"] = {
            "platform": "sensor",
            "name": "Battery voltage",
            "device_class": "voltage",
            "state_class": "measurement",
            "unit_of_measurement": "V",
            "suggested_display_precision": 3,
            "entity_category": "diagnostic",
        }
    if sensor_type != "chime":
        components["battery"] = {
            "platform": "sensor",
            "device_class": "battery",
            "state_class": "measurement",
            "unit_of_measurement": "%",
            "suggested_display_precision": 0,
            "entity_category": "diagnostic",
        }
    return components


def _build_last_seen_components(mac_topic: str, hub_status: str) -> dict:
    """When ws2m last heard from the sensor.

    Available for as long as the hub runs, so that it still says when after the sensor is lost.
    """
    return {
        "last_seen": {
            "platform": "sensor",
            "name": "Last seen",
            "device_class": "timestamp",
            "state_topic": f"{mac_topic}/last_seen",
            "availability": [{"topic": hub_status}],
            "entity_category": "diagnostic",
            "enabled_by_default": False,
        },
    }


def _build_sensor_action_components(sensor_mac: str, remove_topic: str) -> dict:
    """Per-sensor action buttons appended to every sensor's component list.

    Returns a fresh dict on every call.  The remove button publishes the
    sensor's MAC as the payload, which the dongle worker handles via its
    ``ws2m/dongle/<mac>/remove`` subscription.
    To add a new universal sensor action, add an entry here.
    """
    return {
        "remove": {
            "platform": "button",
            "name": "Remove sensor",
            "entity_category": "config",
            "icon": "mdi:delete",
            "command_topic": remove_topic,
            "payload_press": sensor_mac,
        },
    }


def _build_sensor_config_components(sensor_mac: str, sensor: dict, mac_topic: str) -> dict:
    """Configuration entities appended to every sensor's component list.

    Exposes editable sensor settings as HA entities so users can adjust them
    from the HA device page without editing sensors.yaml.  Changes are published
    back to ws2m via MQTT command topics and persisted to sensors.yaml.

    Entities:
      sensor_name   — text entity for the HA device display name
      device_class  — select entity to choose HA binary_sensor device_class
                      (only for sensor types that have selectable options)
      invert_state  — switch entity to reverse payload_on/payload_off in HA
                      (only for invertible sensor types)
    """
    sensor_type = sensor.get("sensor_type", "unknown")
    components: dict = {
        "sensor_name": {
            "platform": "text",
            "name": "Sensor name",
            "entity_category": "config",
            "state_topic": f"{mac_topic}/sensor_name",
            "command_topic": f"{mac_topic}/sensor_name/set",
            "max": 64,
        },
    }

    # device_class select — only for sensor types with multiple class options
    if sensor_type in DEVICE_CLASS_OPTIONS:
        options = DEVICE_CLASS_OPTIONS[sensor_type]
        components["device_class"] = {
            "platform": "select",
            "name": "Device class",
            "entity_category": "config",
            "state_topic": f"{mac_topic}/device_class",
            "command_topic": f"{mac_topic}/device_class/set",
            "options": options,
        }

    # invert_state switch — only for invertible sensor types
    if sensor_type in INVERTIBLE_SENSOR_TYPES:
        components["invert_state"] = {
            "platform": "switch",
            "name": "Invert state",
            "entity_category": "config",
            "state_topic": f"{mac_topic}/invert_state",
            "command_topic": f"{mac_topic}/invert_state/set",
            "payload_on": "true",
            "payload_off": "false",
        }

    return components


# Platform types that expose a state value via the shared mac_topic JSON payload —
# value_template is injected only for these, unless the entity has its own state_topic.
# Excluded platforms manage their own state topics or have no state topic:
#   alarm_control_panel — value_template set explicitly in _build_keypad_components
#   button              — command-only, no state topic
#   number              — each entity has its own dedicated state_topic
#   select              — own state_topic (sensor config entities)
#   switch              — own state_topic (invert_state)
#   text                — own state_topic (sensor_name)
_STATE_PLATFORMS: frozenset[str] = frozenset({"sensor", "binary_sensor"})


# ---------------------------------------------------------------------------
# Service component builder
# ---------------------------------------------------------------------------


def _build_hub_components(self_root: str, hub_id: str) -> dict:
    """Components for the ws2m software hub device (singleton per instance).

    The hub device owns the reload button, log level select, and any other
    hub-level controls that span all connected dongles.

    All hub-level MQTT topics live under <self_root>/hub/<hub_id>/ to separate them
    from sensor and dongle data topics and to namespace by instance UUID.

    Returns a fresh dict on every call.  To add a new hub-level entity,
    add an entry here — no other code needs to change.
    """
    return {
        "reload": {
            "platform": "button",
            "name": "Reload config",
            "entity_category": "config",
            "command_topic": f"{self_root}/hub/{hub_id}/reload",
            "payload_press": "reload",
        },
        "log_level": {
            "platform": "select",
            "name": "Log level",
            "entity_category": "config",
            "state_topic": f"{self_root}/hub/{hub_id}/log_level",
            "command_topic": f"{self_root}/hub/{hub_id}/log_level/set",
            "options": LOG_LEVEL_OPTIONS,
        },
        "cleanup_removed_dongles": {
            "platform": "button",
            "name": "Cleanup removed dongles",
            "entity_category": "config",
            "command_topic": f"{self_root}/hub/{hub_id}/cleanup_removed_dongles",
            "payload_press": "cleanup",
        },
        "cleanup_orphaned_sensors": {
            "platform": "button",
            "name": "Cleanup orphaned sensors",
            "entity_category": "config",
            "command_topic": f"{self_root}/hub/{hub_id}/cleanup_orphaned_sensors",
            "payload_press": "cleanup",
        },
        "remote_pair": {
            "platform": "button",
            "name": "Enable remote pairing",
            "entity_category": "config",
            "command_topic": f"{self_root}/hub/{hub_id}/remote_pair",
            "payload_press": "pair",
        },
        "remote_pairing": {
            "platform": "sensor",
            "name": "Remote pairing",
            "entity_category": "diagnostic",
            "state_topic": f"{self_root}/hub/{hub_id}/remote_pairing",
        },
        "connected_dongles": {
            "platform": "sensor",
            "name": "Connected dongles",
            "state_topic": f"{self_root}/hub/{hub_id}/connected_dongles",
            "state_class": "measurement",
            "icon": "mdi:usb",
            "entity_category": "diagnostic",
        },
        "remote_dongles": {
            "platform": "sensor",
            "name": "Remote dongles",
            "state_topic": f"{self_root}/hub/{hub_id}/remote_dongles",
            "state_class": "measurement",
            "icon": "mdi:usb-port",
            "entity_category": "diagnostic",
        },
        "connected_remotes": {
            "platform": "sensor",
            "name": "Connected remotes",
            "state_topic": f"{self_root}/hub/{hub_id}/connected_remotes",
            "state_class": "measurement",
            "icon": "mdi:router-network",
            "entity_category": "diagnostic",
        },
        "paired_sensors": {
            "platform": "sensor",
            "name": "Paired sensors",
            "state_topic": f"{self_root}/hub/{hub_id}/paired_sensors",
            "state_class": "measurement",
            "icon": "mdi:access-point",
            "entity_category": "diagnostic",
        },
        "configured_sensors": {
            "platform": "sensor",
            "name": "Configured sensors",
            "state_topic": f"{self_root}/hub/{hub_id}/configured_sensors",
            "state_class": "measurement",
            "icon": "mdi:format-list-checks",
            "entity_category": "diagnostic",
        },
        "health": {
            "platform": "binary_sensor",
            "name": "Health",
            "entity_category": "diagnostic",
            "state_topic": f"{self_root}/hub/{hub_id}/health",
            "payload_on": "healthy",
            "payload_off": "degraded",
        },
        "restart": {
            "platform": "button",
            "command_topic": f"{self_root}/hub/{hub_id}/restart/set",
            "device_class": "restart",
            "entity_category": "config",
        },
        "dongle": {
            "platform": "text",
            "name": "Dongle",
            "entity_category": "config",
            "state_topic": f"{self_root}/hub/{hub_id}/dongle",
            "command_topic": f"{self_root}/hub/{hub_id}/dongle/set",
            "icon": "mdi:usb",
        },
        "ws_port": {
            "platform": "number",
            "name": "WebSocket port",
            "entity_category": "config",
            "state_topic": f"{self_root}/hub/{hub_id}/ws_port",
            "command_topic": f"{self_root}/hub/{hub_id}/ws_port/set",
            "min": 1024,
            "max": 65535,
            "step": 1,
            "mode": "box",
            "icon": "mdi:lan-connect",
        },
        "remote_pairing_timeout": {
            "platform": "number",
            "name": "Remote pairing timeout",
            "entity_category": "config",
            "state_topic": f"{self_root}/hub/{hub_id}/remote_pairing_timeout",
            "command_topic": f"{self_root}/hub/{hub_id}/remote_pairing_timeout/set",
            "min": 10,
            "max": 3600,
            "step": 5,
            "mode": "box",
            "unit_of_measurement": "s",
            "icon": "mdi:timer",
        },
        "orphan_retention": {
            "platform": "number",
            "name": "Orphan retention",
            "entity_category": "config",
            "state_topic": f"{self_root}/hub/{hub_id}/orphan_retention_days",
            "command_topic": f"{self_root}/hub/{hub_id}/orphan_retention_days/set",
            "min": 0,
            "max": 365,
            "step": 1,
            "mode": "box",
            "unit_of_measurement": "d",
            "icon": "mdi:calendar-remove",
        },
        "mdns": {
            "platform": "switch",
            "name": "mDNS advertisement",
            "entity_category": "config",
            "state_topic": f"{self_root}/hub/{hub_id}/mdns",
            "command_topic": f"{self_root}/hub/{hub_id}/mdns/set",
            "payload_on": "true",
            "payload_off": "false",
            "icon": "mdi:broadcast",
        },
        "ws_enabled": {
            "platform": "switch",
            "name": "WebSocket remote listener",
            "entity_category": "config",
            "state_topic": f"{self_root}/hub/{hub_id}/ws_enabled",
            "command_topic": f"{self_root}/hub/{hub_id}/ws_enabled/set",
            "payload_on": "true",
            "payload_off": "false",
            "icon": "mdi:lan-connect",
        },
    }


# ---------------------------------------------------------------------------
# Dongle component builder
# ---------------------------------------------------------------------------


def _build_dongle_components(self_root: str, dongle_mac: str) -> dict:
    """Components for one physical USB dongle device.

    Each dongle gets its own HA device with connection state and scan button
    scoped to that specific dongle.  Sensor removal is done per-sensor via
    the Remove sensor button on each sensor's device page.  Dongle-level
    cleanup (clearing topics and data after a dongle is permanently removed)
    is done via the Cleanup removed dongles button on the hub device (for
    local dongles) or Cleanup disconnected dongles on the remote device (for
    relayed dongles) — those buttons remain pressable even when the dongle
    device itself is shown as offline in HA.

    Returns a fresh dict on every call.  To add a new per-dongle entity,
    add an entry here — no other code needs to change.
    """
    return {
        "connection_state": {
            "platform": "binary_sensor",
            "device_class": "connectivity",
            "entity_category": "diagnostic",
            "payload_on": "online",
            "payload_off": "offline",
            "state_topic": f"{self_root}/dongle/{dongle_mac}/status",
        },
        "scan": {
            "platform": "button",
            "name": "Scan for sensor",
            "entity_category": "config",
            "command_topic": f"{self_root}/dongle/{dongle_mac}/scan",
            "payload_press": "scan",
        },
    }


# ---------------------------------------------------------------------------
# Remote component builder
# ---------------------------------------------------------------------------


def _build_remote_components(self_root: str, remote_id: str) -> dict:
    """Components for one ws2m-remote device.

    The remote device exposes health and a restart button.  Connectivity to
    the hub is reflected by HA device availability (online/offline), which the
    hub publishes on ws2m/remote/<uuid>/status — no separate entity is needed.

    Dongle-specific entities (connection state, scan, remove) live on the
    dongle device (ws2m_dongle_<mac>), which is the same whether the dongle
    is locally attached to the hub or relayed via a remote.

    Returns a fresh dict on every call.
    """
    return {
        "connected_dongles": {
            "platform": "sensor",
            "name": "Connected dongles",
            "state_topic": f"{self_root}/remote/{remote_id}/connected_dongles",
            "state_class": "measurement",
            "icon": "mdi:usb",
            "entity_category": "diagnostic",
        },
        "health": {
            "platform": "sensor",
            "name": "Health",
            "state_topic": f"{self_root}/remote/{remote_id}/health",
            "value_template": "{{ value }}",
            "icon": "mdi:heart-pulse",
            "entity_category": "diagnostic",
        },
        "restart": {
            "platform": "button",
            "command_topic": f"{self_root}/remote/{remote_id}/restart/set",
            "device_class": "restart",
            "entity_category": "config",
        },
        "remove": {
            "platform": "button",
            "name": "Remove remote",
            "entity_category": "config",
            "icon": "mdi:delete",
            "command_topic": f"{self_root}/remote/{remote_id}/remove",
            "payload_press": "remove",
        },
        "cleanup_disconnected_dongles": {
            "platform": "button",
            "name": "Cleanup disconnected dongles",
            "entity_category": "config",
            "command_topic": f"{self_root}/remote/{remote_id}/cleanup_disconnected_dongles",
            "payload_press": "cleanup",
        },
        "dongle": {
            "platform": "text",
            "name": "Dongle",
            "entity_category": "config",
            "state_topic": f"{self_root}/remote/{remote_id}/dongle",
            "command_topic": f"{self_root}/remote/{remote_id}/dongle/set",
            "icon": "mdi:usb",
        },
        "log_level": {
            "platform": "select",
            "name": "Log level",
            "entity_category": "config",
            "state_topic": f"{self_root}/remote/{remote_id}/log_level",
            "command_topic": f"{self_root}/remote/{remote_id}/log_level/set",
            "options": LOG_LEVEL_OPTIONS,
        },
    }


# ---------------------------------------------------------------------------
# Discovery schema migration
#
# Each entry in _MIGRATION_STEPS is a callable:
#   migrate_to_vN(client, cfg, logger, sensor_mac, sensor_type,
#                 dongle_mac, hub_id, wait)
#
# The function clears *all* stale retained topics that were published by
# version N-1.  Adding a migration for a future version N:
#   1. Write def _migrate_to_vN(...)
#   2. Append it to _MIGRATION_STEPS
#   3. Bump DISCOVERY_SCHEMA_VERSION to N
#
# _MIGRATION_STEPS is indexed from 0; step at index i migrates from vi+1 to
# vi+2.  Currently there is only one step: v1 → v2.
# ---------------------------------------------------------------------------


def _migrate_to_v2(
    client: mqtt.Client,
    cfg: dict,
    logger: logging.Logger,
    sensor_mac: str,
    sensor_type: str,
    dongle_mac: str,
    hub_id: str,
    wait: bool = True,
) -> None:
    """Clear all v1 retained topics for one sensor and the v1 bridge device.

    v1 sensor topics — legacy per-entity format:
      <hass_topic_root>/<platform>/wyzesense_<mac>/<entity>/config

    v1 bridge topic — 3.x identity:
      <hass_topic_root>/binary_sensor/wyzesense_bridge_<mac>/connection_state/config
    """
    # SCOPE: This function clears only topics that existed in 3.1.x releases.
    # Do NOT add cleanup for topics introduced during 4.0.0 development —
    # those were never published by any released version.
    # --- v1 sensor per-entity topics ---
    entity_types = ["signal_strength", "battery"]
    if sensor_type in BINARY_SENSOR_TYPES:
        entity_types.append("state")
        if sensor_type == "leak":
            entity_types.append("probe_state")
            entity_types.extend(["temperature", "humidity"])
    elif sensor_type == "keypad":
        entity_types.extend(["alarm_mode", "motion"])
    elif sensor_type == "chime":
        entity_types.extend(["play", "ring_id", "volume", "repeat_count"])
    else:
        entity_types.extend(["temperature", "humidity"])

    for entity_type in entity_types:
        if entity_type == "alarm_mode":
            platform = "alarm_control_panel"
        elif entity_type == "play":
            platform = "button"
        elif entity_type in ("ring_id", "volume", "repeat_count"):
            platform = "number"
        elif entity_type in ("state", "probe_state", "motion"):
            platform = "binary_sensor"
        else:
            platform = "sensor"
        topic = f"{cfg['hass_topic_root']}/{platform}/wyzesense_{sensor_mac}/{entity_type}/config"
        _publish(client, logger, topic, None, wait=wait)

    # --- v1 bridge topic (3.x identity) ---
    bridge_topic = f"{cfg['hass_topic_root']}/binary_sensor/wyzesense_bridge_{dongle_mac}/connection_state/config"
    _publish(client, logger, bridge_topic, None, wait=wait)

    # --- old-style data topics (pre-topic-restructure, e.g. 3.1.0 ws2m/sensor_mac/...) ---
    root = cfg["self_topic_root"]
    _publish(client, logger, f"{root}/{sensor_mac}/status", None, wait=wait, qos=QOS_STATUS, retain=RETAIN_STATUS)
    _publish(client, logger, f"{root}/{sensor_mac}", None, wait=wait)


# List of migration step functions, one per schema version transition.
# Index 0 = migration to v2 (clears all pre-v2 topics).
_MIGRATION_STEPS: list[Callable] = [
    _migrate_to_v2,
]


# ---------------------------------------------------------------------------
# Low-level publish helper (module-level so migration steps can call it
# directly without needing a MqttGateway instance)
# ---------------------------------------------------------------------------


def _publish(
    client: mqtt.Client,
    logger: logging.Logger | None,
    topic: str,
    payload,
    is_json: bool = True,
    wait: bool = True,
    qos: int = QOS_DATA,
    retain: bool = RETAIN_DATA,
) -> mqtt.MQTTMessageInfo:
    """Publish a single MQTT message.

    Pass payload=None to clear a retained topic (publishes an empty payload).
    Defaults to data-topic settings (QoS 0, retain=False); callers override
    qos/retain for status, discovery, command, and number topics.
    """
    if payload is None:
        raw_payload = None
        # Clearing a retained topic requires retain=True
        retain = True
    elif is_json:
        raw_payload = json.dumps(payload)
    else:
        raw_payload = payload

    if logger:
        logger.debug(f"MQTT publish {topic=} {raw_payload=}")

    info = client.publish(topic, payload=raw_payload, qos=qos, retain=retain)
    if info.rc == mqtt.MQTT_ERR_SUCCESS:
        if wait:
            info.wait_for_publish(2)
    elif logger:
        logger.warning(f"MQTT publish error on {topic!r}: {mqtt.error_string(info.rc)}")
    return info


# ---------------------------------------------------------------------------
# Module-level sensor discovery cleanup helper
#
# Used by cli/mqtt_tool.py which operates without a MqttGateway instance.
# ---------------------------------------------------------------------------


def clear_sensor_discovery_topics(
    client: mqtt.Client,
    cfg: dict,
    logger: logging.Logger | None,
    sensor_mac: str,
    sensor_type: str,
    wait: bool = True,
) -> None:
    """Clear the sensor's discovery topic from every known schema version.

    Covers all versions so it is safe to call regardless of which schema
    version originally published the sensor's config topics.
    """
    # v1 per-entity sensor topics
    entity_types = ["signal_strength", "battery"]
    if sensor_type in BINARY_SENSOR_TYPES:
        entity_types.append("state")
        if sensor_type == "leak":
            entity_types.append("probe_state")
            entity_types.extend(["temperature", "humidity"])
    elif sensor_type == "keypad":
        entity_types.extend(["alarm_mode", "motion"])
    elif sensor_type == "chime":
        entity_types.extend(["play", "ring_id", "volume", "repeat_count"])
    else:
        entity_types.extend(["temperature", "humidity"])
    for entity_type in entity_types:
        if entity_type == "alarm_mode":
            platform = "alarm_control_panel"
        elif entity_type == "play":
            platform = "button"
        elif entity_type in ("ring_id", "volume", "repeat_count"):
            platform = "number"
        elif entity_type in ("state", "probe_state", "motion"):
            platform = "binary_sensor"
        else:
            platform = "sensor"
        topic = f"{cfg['hass_topic_root']}/{platform}/wyzesense_{sensor_mac}/{entity_type}/config"
        _publish(client, logger, topic, None, wait=wait)

    # v2 device-based sensor topic
    _publish(client, logger, f"{cfg['hass_topic_root']}/device/ws2m_sensor_{sensor_mac}/config", None, wait=wait)


def clear_sensor_state_topics(
    client: mqtt.Client,
    cfg: dict,
    logger: logging.Logger | None,
    sensor_mac: str,
    sensor_type: str,
    wait: bool = True,
) -> None:
    """Clear all retained data and config-entity state topics for a sensor.

    Covers:
      - The sensor's primary data topic and status topic
      - The time it was last seen
      - Config entity state topics common to all sensors (sensor_name,
        device_class, invert_state, pin_count)
      - Chime number state topics (ring_id, volume, repeat_count) when
        sensor_type == "chime"

    Does NOT clear discovery topics — call ``clear_sensor_discovery_topics``
    for those.  Together they constitute a full sensor removal.
    """
    mac_topic = f"{cfg['self_topic_root']}/sensor/{sensor_mac}"
    _publish(client, logger, f"{mac_topic}/status", None, wait=wait, qos=QOS_STATUS, retain=RETAIN_STATUS)
    _publish(client, logger, mac_topic, None, wait=wait)
    for suffix in ["last_seen", "sensor_name", "device_class", "invert_state", "pin_count"]:
        _publish(client, logger, f"{mac_topic}/{suffix}", None, wait=wait, qos=QOS_NUMBER, retain=RETAIN_NUMBER)
    if sensor_type == "chime":
        for suffix in ["ring_id", "volume", "repeat_count"]:
            _publish(client, logger, f"{mac_topic}/{suffix}", None, wait=wait, qos=QOS_NUMBER, retain=RETAIN_NUMBER)


def clear_dongle_topics(
    client: mqtt.Client,
    cfg: dict,
    logger: logging.Logger | None,
    dongle_mac: str,
    wait: bool = True,
) -> None:
    """Clear all retained MQTT topics associated with a dongle device.

    Clears the dongle's HA discovery topic and its status topic.
    Does NOT clear sensor topics — call ``clear_sensor_state_topics`` and
    ``clear_sensor_discovery_topics`` for each sensor first.
    """
    _publish(
        client,
        logger,
        f"{cfg['hass_topic_root']}/device/ws2m_dongle_{dongle_mac}/config",
        None,
        wait=wait,
        qos=QOS_DISCOVERY,
        retain=RETAIN_DISCOVERY,
    )
    _publish(
        client,
        logger,
        f"{cfg['self_topic_root']}/dongle/{dongle_mac}/status",
        None,
        wait=wait,
        qos=QOS_STATUS,
        retain=RETAIN_STATUS,
    )
    if logger:
        logger.info(f"Cleared all dongle MQTT topics for {dongle_mac}")


def clear_remote_topics(
    client: mqtt.Client,
    cfg: dict,
    logger: logging.Logger | None,
    remote_id: str,
    wait: bool = True,
) -> None:
    """Clear all retained MQTT topics associated with a remote device.

    Clears the remote's HA discovery topic and its state topics.  Call this after clearing the sensor
    and dongle topics for all dongles served by this remote.
    """
    _publish(
        client,
        logger,
        f"{cfg['hass_topic_root']}/device/ws2m_remote_{remote_id}/config",
        None,
        wait=wait,
        qos=QOS_DISCOVERY,
        retain=RETAIN_DISCOVERY,
    )
    root = cfg["self_topic_root"]
    for subtopic in ("status", "health", "connected_dongles", "dongle", "log_level"):
        _publish(
            client,
            logger,
            f"{root}/remote/{remote_id}/{subtopic}",
            None,
            wait=wait,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )
    if logger:
        logger.info(f"Cleared all remote MQTT topics for {remote_id}")


# ---------------------------------------------------------------------------
# MqttGateway
# ---------------------------------------------------------------------------


class MqttGateway:
    """Owns the MQTT client connection and all publish/subscribe operations."""

    def __init__(self, cfg: dict, logger: logging.Logger | None = None):
        self._config = cfg
        self._logger = logger.getChild("mqtt") if logger else logging.getLogger("ws2m.mqtt")
        self._client: mqtt.Client | None = None
        self._subscriptions: dict[str, Callable] = {}
        self._network_thread: int | None = None

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(
        self,
        on_connect: Callable,
        on_disconnect: Callable,
        on_message: Callable,
        will: tuple[str, str] | None = None,
    ) -> None:
        """Create the paho client, configure callbacks, and begin connecting.

        Blocks until the connection is established, logging and retrying while the broker
        can't be reached.
        The supplied callbacks follow the paho v2 signature:
            on_connect(client, userdata, flags, reason_code, properties)
            on_disconnect(client, userdata, flags, reason_code, properties)
            on_message(client, userdata, msg)
        *will* is a (topic, payload) the broker publishes, retained, if the connection is lost.
        """
        cfg = self._config
        self._client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=cfg["mqtt_client_id"],
            clean_session=cfg["mqtt_clean_session"],
        )
        self._client.username_pw_set(username=cfg["mqtt_username"], password=cfg["mqtt_password"])
        if will:
            self._client.will_set(*will, qos=QOS_STATUS, retain=RETAIN_STATUS)
        self._client.reconnect_delay_set(min_delay=1, max_delay=120)
        self._client.on_connect = on_connect
        self._client.on_disconnect = on_disconnect
        self._client.on_message = on_message
        self._client.on_connect_fail = self._on_connect_fail
        self._client.enable_logger(self._logger)

        # connected_flag is a lightweight indicator the bridge main loop can poll
        self._client.connected_flag = False

        self._logger.info(f"Connecting to MQTT broker {cfg['mqtt_host']}:{cfg['mqtt_port']}")
        self._client.connect_async(cfg["mqtt_host"], port=cfg["mqtt_port"], keepalive=cfg["mqtt_keepalive"])
        self._client.loop_start()

        # Wait for on_connect to fire
        while not self._client.connected_flag:
            time.sleep(0.1)

    def _on_connect_fail(self, client: mqtt.Client, userdata: object) -> None:
        # paho calls this from its except block and passes no reason.
        reason = sys.exception() or "unknown error"
        self._logger.warning(
            f"Could not reach MQTT broker {self._config['mqtt_host']}:{self._config['mqtt_port']} ({reason}): "
            "retrying. Check mqtt_host, mqtt_port and that the broker is running."
        )

    def disconnect(self) -> None:
        """Stop the network loop and disconnect cleanly."""
        if self._client:
            self._client.loop_stop()
            self._client.disconnect()

    def subscribe(self, topic: str, callback: Callable) -> bool:
        """Route *topic* to *callback*, now and after every reconnect.

        Returns False if that was already the case.  Exceptions in the callback are logged:
        paho would otherwise let them end its network thread, and with it every later command.
        """
        if self._subscriptions.get(topic) == callback:
            return False
        self._subscriptions[topic] = callback

        def _guarded(client, userdata, msg) -> None:
            try:
                callback(client, userdata, msg)
            except Exception:
                self._logger.error(f"Could not handle {msg.payload!r} on {msg.topic}", exc_info=True)

        self.client.message_callback_add(topic, _guarded)
        if self.is_connected:
            self.client.subscribe(topic, QOS_COMMAND)
        return True

    def resubscribe(self) -> None:
        """Subscribe to every registered topic; called from on_connect, on paho's network thread."""
        self._network_thread = threading.get_ident()
        if self._subscriptions:
            self.client.subscribe([(topic, QOS_COMMAND) for topic in list(self._subscriptions)])

    @property
    def client(self) -> mqtt.Client:
        """Raw paho client, for callers that need subscribe/callback_add."""
        if self._client is None:
            raise RuntimeError("MqttGateway.connect() has not been called")
        return self._client

    @property
    def is_connected(self) -> bool:
        """Return True if the client has an active broker connection."""
        return bool(self._client and self._client.connected_flag)

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    def publish(
        self,
        topic: str,
        payload,
        is_json: bool = True,
        wait: bool = True,
        qos: int = QOS_DATA,
        retain: bool = RETAIN_DATA,
    ) -> mqtt.MQTTMessageInfo:
        """Publish to *topic*.  Pass payload=None to clear a retained topic."""
        # Waiting on the network thread would only run into the timeout: it does the sending.
        wait = wait and threading.get_ident() != self._network_thread
        return _publish(self._client, self._logger, topic, payload, is_json=is_json, wait=wait, qos=qos, retain=retain)

    # ------------------------------------------------------------------
    # Service discovery
    # ------------------------------------------------------------------

    def publish_hub_discovery(self, hub_id: str, log_level: str, wait: bool = True) -> None:
        """Publish the HA device-based discovery config for the ws2m hub.

        Publishes a single retained topic:
          <hass_topic_root>/device/ws2m_hub_<uuid>/config

        The hub device is a software-only singleton representing this
        ws2m instance.  It intentionally omits hw_version and connections so
        that HA classifies it as a software device in the device info panel
        (HA's heuristic: sw_version present, hw_version and connections absent).
        To add a new hub-level entity, edit _build_hub_components().
        """
        cfg = self._config
        components = _build_hub_components(cfg["self_topic_root"], hub_id)
        for key, component in components.items():
            component["has_entity_name"] = True
            component["unique_id"] = f"ws2m_hub_{hub_id}_{key}"

        payload = {
            "device": {
                "identifiers": [f"ws2m_hub_{hub_id}"],
                "manufacturer": "Raetha",
                "model": "WyzeSense2MQTT Hub",
                "name": "WyzeSense2MQTT",
                "sw_version": BUILD,
            },
            "availability": [{"topic": hub_status_topic(cfg, hub_id)}],
            "origin": {
                "name": "WyzeSense2MQTT",
                "sw_version": BUILD,
                "support_url": "https://github.com/raetha/wyzesense2mqtt",
            },
            "components": components,
            "qos": QOS_DISCOVERY,
        }
        topic = f"{cfg['hass_topic_root']}/device/ws2m_hub_{hub_id}/config"
        self.publish(topic, payload, wait=wait, qos=QOS_DISCOVERY, retain=RETAIN_DISCOVERY)
        self._logger.debug(f"Published hub discovery → {topic}")

        # Publish initial log_level state (under ws2m/hub/<hub_id>/)
        self.publish(
            f"{cfg['self_topic_root']}/hub/{hub_id}/log_level",
            log_level.upper(),
            is_json=False,
            wait=wait,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    # ------------------------------------------------------------------
    # Dongle discovery
    # ------------------------------------------------------------------

    def publish_remote_discovery(
        self,
        remote_id: str,
        hub_id: str,
        wait: bool = True,
    ) -> None:
        """Publish the HA device-based discovery config for one ws2m-remote.

        Publishes a single retained topic:
          <hass_topic_root>/device/ws2m_remote_<uuid>/config

        The remote device sits between the service device and the dongle(s)
        it relays.  The hub publishes its availability on remote/<uuid>/status.
        """
        cfg = self._config
        components = _build_remote_components(cfg["self_topic_root"], remote_id)
        for key, component in components.items():
            component["has_entity_name"] = True
            component["unique_id"] = f"ws2m_remote_{remote_id}_{key}"

        payload = {
            "device": {
                "identifiers": [f"ws2m_remote_{remote_id}"],
                "manufacturer": "Raetha",
                "model": "WyzeSense2MQTT Remote",
                "name": f"WyzeSense Remote {remote_id[:8]}",
                "sw_version": BUILD,
                "via_device": f"ws2m_hub_{hub_id}",
            },
            "availability": [
                {"topic": f"{cfg['self_topic_root']}/remote/{remote_id}/status"},
                {"topic": hub_status_topic(cfg, hub_id)},
            ],
            "availability_mode": "all",
            "origin": {
                "name": "WyzeSense2MQTT",
                "sw_version": BUILD,
                "support_url": "https://github.com/raetha/wyzesense2mqtt",
            },
            "components": components,
            "qos": QOS_DISCOVERY,
        }
        topic = f"{cfg['hass_topic_root']}/device/ws2m_remote_{remote_id}/config"
        self.publish(topic, payload, wait=wait, qos=QOS_DISCOVERY, retain=RETAIN_DISCOVERY)
        self._logger.debug(f"Published remote discovery → {topic}")

    def publish_dongle_discovery(
        self,
        dongle_mac: str,
        dongle_version: str,
        hub_id: str,
        via_remote_id: str | None = None,
        wait: bool = True,
    ) -> None:
        """Publish the HA device-based discovery config for one USB dongle.

        Publishes a single retained topic:
          <hass_topic_root>/device/ws2m_dongle_<mac>/config

        The dongle device is a hardware device with hw_version from the
        dongle firmware.  It is a child of the service device (local dongles)
        or the remote device (relayed dongles — via_remote_id set).
        To add a new per-dongle entity, edit _build_dongle_components().
        """
        cfg = self._config
        components = _build_dongle_components(cfg["self_topic_root"], dongle_mac)
        for key, component in components.items():
            component["has_entity_name"] = True
            component["unique_id"] = f"ws2m_dongle_{dongle_mac}_{key}"

        via_device = f"ws2m_remote_{via_remote_id}" if via_remote_id else f"ws2m_hub_{hub_id}"
        payload = {
            "device": {
                "hw_version": dongle_version,
                "identifiers": [f"ws2m_dongle_{dongle_mac}", dongle_mac],
                "manufacturer": "Raetha",
                "model": "WyzeSense Bridge Dongle",
                "name": f"WyzeSense Dongle {dongle_mac}",
                "sw_version": BUILD,
                "via_device": via_device,
            },
            "availability": [{"topic": hub_status_topic(cfg, hub_id)}],
            "availability_mode": "all",
            "origin": {
                "name": "WyzeSense2MQTT",
                "sw_version": BUILD,
                "support_url": "https://github.com/raetha/wyzesense2mqtt",
            },
            "components": components,
            "qos": QOS_DISCOVERY,
        }
        # Remote dongles: HA entity availability gates on both the dongle status
        # and the remote's connection to the hub.  If the remote drops, all its
        # dongle entities should go unavailable automatically.
        if via_remote_id:
            payload["availability"] += [
                {"topic": f"{cfg['self_topic_root']}/dongle/{dongle_mac}/status"},
                {"topic": f"{cfg['self_topic_root']}/remote/{via_remote_id}/status"},
            ]
        topic = f"{cfg['hass_topic_root']}/device/ws2m_dongle_{dongle_mac}/config"
        self.publish(topic, payload, wait=wait, qos=QOS_DISCOVERY, retain=RETAIN_DISCOVERY)
        self._logger.debug(f"Published dongle discovery → {topic}")

    # ------------------------------------------------------------------
    # Sensor discovery
    # ------------------------------------------------------------------

    def publish_sensor_discovery(
        self,
        sensor_mac: str,
        sensor: dict,
        dongle_mac: str,
        hub_id: str,
        sensor_online: bool,
        wait: bool = True,
        probe_available: bool = True,
    ) -> None:
        """Build and publish the device-based HA discovery payload for one sensor.

        Uses the v2 device-based format:
          <hass_topic_root>/device/wyzesense_<mac>/config

        A sensor is available while it, its dongle and the hub all are:
          - ws2m/sensor/<sensor_mac>/status  — sensor-level heartbeat timeout
          - ws2m/dongle/<mac>/status          — dongle connectivity
          - ws2m/hub/<hub_id>/status          — the hub itself

        The payload's ``components`` block is assembled from five sources:
          1. The sensor-type-specific builder from _COMPONENT_BUILDERS
          2. _build_diagnostic_components() — universal diagnostic entities
          3. _build_last_seen_components() — when it was last heard from
          4. _build_sensor_action_components() — universal action buttons
          5. _build_sensor_config_components() — name/class/invert controls

        All builders return fresh dicts, so the inject loop below can safely
        stamp common fields (unique_id, has_entity_name, value_template) into
        the component payloads without risk of mutating shared module state.
        """
        cfg = self._config
        sensor_type = sensor.get("sensor_type", "unknown")

        builder = _COMPONENT_BUILDERS.get(sensor_type)
        if builder is None:
            if sensor_type != "unknown":
                self._logger.error(f"No discovery component builder for sensor type {sensor_type!r} ({sensor_mac})")
            return

        mac_topic = f"{cfg['self_topic_root']}/sensor/{sensor_mac}"
        remove_topic = f"{cfg['self_topic_root']}/dongle/{dongle_mac}/remove"

        # Merge all component sources — all return fresh dicts, safe to mutate below.
        # Pass probe_available to the leak builder so it can conditionally include probe_state.
        if sensor_type == "leak":
            components: dict = builder(sensor_mac, sensor, mac_topic, probe_available=probe_available)
        else:
            components: dict = builder(sensor_mac, sensor, mac_topic)
        components.update(_build_diagnostic_components(sensor_type))
        components.update(_build_last_seen_components(mac_topic, hub_status_topic(cfg, hub_id)))
        components.update(_build_sensor_action_components(sensor_mac, remove_topic))
        components.update(_build_sensor_config_components(sensor_mac, sensor, mac_topic))

        # Inject common per-component fields.
        # value_template is only meaningful for state-bearing platforms;
        # skip it for action-only platforms such as button.
        for entity_key, component in components.items():
            component["unique_id"] = f"wyzesense_{sensor_mac}_{entity_key}"
            component["has_entity_name"] = True
            if component.get("platform") in _STATE_PLATFORMS and "state_topic" not in component:
                # Each message carries only some of a sensor's values (a heartbeat has no state):
                # HA ignores an empty result, and logs a warning for a missing key.
                component["value_template"] = f"{{{{ value_json.{entity_key} | default('') }}}}"

        type_meta = SENSOR_TYPES.get(sensor_type, SENSOR_TYPES["unknown"])
        device_payload = {
            "device": {
                "identifiers": [f"wyzesense_{sensor_mac}", sensor_mac],
                "manufacturer": "WyzeLabs",
                "model": sensor.get("model", type_meta.get("model", "WyzeSense Sensor")),
                "hw_version": sensor.get("hw_version", type_meta.get("hw_version", "unknown")),
                "name": sensor.get("name", f"WyzeSense {sensor_mac}"),
                "sw_version": sensor.get("sw_version", "unknown"),
                "via_device": f"ws2m_dongle_{dongle_mac}",
            },
            "origin": {
                "name": "WyzeSense2MQTT",
                "sw_version": BUILD,
                "support_url": "https://github.com/raetha/wyzesense2mqtt",
            },
            "components": components,
            "state_topic": mac_topic,
            "availability": [
                {"topic": f"{cfg['self_topic_root']}/sensor/{sensor_mac}/status"},
                {"topic": f"{cfg['self_topic_root']}/dongle/{dongle_mac}/status"},
                {"topic": hub_status_topic(cfg, hub_id)},
            ],
            "availability_mode": "all",
            "qos": QOS_DISCOVERY,
        }

        device_topic = f"{cfg['hass_topic_root']}/device/ws2m_sensor_{sensor_mac}/config"
        self.publish(device_topic, device_payload, wait=wait, qos=QOS_DISCOVERY, retain=RETAIN_DISCOVERY)
        self._logger.debug(f"Published discovery for {sensor_mac} → {device_topic}")

        # Publish initial availability
        self.publish(
            f"{cfg['self_topic_root']}/sensor/{sensor_mac}/status",
            "online" if sensor_online else "offline",
            is_json=False,
            wait=wait,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

        # Publish initial config entity states
        self._publish_sensor_config_states(sensor_mac, sensor, wait=wait)

    def publish_last_seen(self, sensor_mac: str, last_seen: float, wait: bool = True) -> None:
        """Publish when the sensor was last heard from; Home Assistant wants the time in ISO 8601."""
        self.publish(
            f"{self._config['self_topic_root']}/sensor/{sensor_mac}/last_seen",
            datetime.fromtimestamp(last_seen, UTC).isoformat(timespec="seconds"),
            is_json=False,
            wait=wait,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

    def _publish_sensor_config_states(self, sensor_mac: str, sensor: dict, wait: bool = True) -> None:
        """Publish current config entity states for a sensor to their state topics.

        Called after discovery and after any config change so HA always shows
        the current value.
        """
        cfg = self._config
        mac_topic = f"{cfg['self_topic_root']}/sensor/{sensor_mac}"
        sensor_type = sensor.get("sensor_type", "unknown")

        # sensor_name
        self.publish(
            f"{mac_topic}/sensor_name",
            sensor.get("name", f"WyzeSense {sensor_mac}"),
            is_json=False,
            wait=wait,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

        # device_class — only if this type has selectable options
        if sensor_type in DEVICE_CLASS_OPTIONS:
            current_class = sensor.get("class", SENSOR_TYPES.get(sensor_type, {}).get("device_class", ""))
            self.publish(
                f"{mac_topic}/device_class",
                current_class,
                is_json=False,
                wait=wait,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

        # invert_state — only for invertible sensor types
        if sensor_type in INVERTIBLE_SENSOR_TYPES:
            invert_val = "true" if sensor.get("invert_state") else "false"
            self.publish(
                f"{mac_topic}/invert_state",
                invert_val,
                is_json=False,
                wait=wait,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

        # pin_count — only for keypad
        if sensor_type == "keypad":
            pins = sensor.get("pins", [])
            if isinstance(pins, str):
                pins = [pins] if pins else []
            self.publish(
                f"{mac_topic}/pin_count",
                str(len(pins)),
                is_json=False,
                wait=wait,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

    # ------------------------------------------------------------------
    # Component topic cleanup
    # ------------------------------------------------------------------

    def clear_sensor(self, sensor_mac: str, sensor_type: str, wait: bool = True) -> None:
        """Clear all retained topics for a sensor (state + discovery).

        Used when a sensor is removed from a dongle.  Clears state topics
        first so HA immediately shows the sensor as gone, then clears the
        discovery config so HA removes the device entity.
        """
        self._logger.info(f"Clearing MQTT topics for sensor {sensor_mac}")
        clear_sensor_state_topics(self._client, self._config, self._logger, sensor_mac, sensor_type, wait=wait)
        clear_sensor_discovery_topics(self._client, self._config, self._logger, sensor_mac, sensor_type, wait=wait)

    def clear_dongle(self, dongle_mac: str, wait: bool = True) -> None:
        """Clear all retained MQTT topics for a dongle (discovery + status).

        Does NOT clear sensor topics — callers should call ``clear_sensor()``
        for each sensor first so HA removes them before the dongle device goes.
        """
        clear_dongle_topics(self._client, self._config, self._logger, dongle_mac, wait=wait)

    def clear_remote(self, remote_id: str, wait: bool = True) -> None:
        """Clear all retained MQTT topics for a remote (discovery + state).

        Does NOT clear dongle or sensor topics — callers should clear those
        first (sensor → dongle) before calling this method.
        """
        clear_remote_topics(self._client, self._config, self._logger, remote_id, wait=wait)

    def clear_all_hass_discovery(
        self,
        hub_id: str,
        remote_ids: list[str],
        dongle_macs: list[str],
        sensors: list[tuple[str, str]],
        wait: bool = True,
    ) -> None:
        """Clear ONLY the HA discovery config topics for all component types.

        Called when hass_discovery is disabled at startup — the ws2m state and
        data topics are left intact so the system continues to work without HA.
        Covers hub, all remotes, all dongles, and all sensors across every known
        schema version.

        Args:
            hub_id:      Hub UUID.
            remote_ids:  List of remote UUIDs currently known to the hub.
            dongle_macs: List of dongle MAC addresses currently known.
            sensors:     List of (sensor_mac, sensor_type) tuples across all dongles.
        """
        cfg = self._config
        # Hub discovery
        self.publish(f"{cfg['hass_topic_root']}/device/ws2m_hub_{hub_id}/config", None, wait=wait)
        # Remote discovery
        for remote_id in remote_ids:
            self.publish(
                f"{cfg['hass_topic_root']}/device/ws2m_remote_{remote_id}/config",
                None,
                wait=wait,
                qos=QOS_DISCOVERY,
                retain=RETAIN_DISCOVERY,
            )
        # Dongle discovery
        for dongle_mac in dongle_macs:
            self.publish(
                f"{cfg['hass_topic_root']}/device/ws2m_dongle_{dongle_mac}/config",
                None,
                wait=wait,
                qos=QOS_DISCOVERY,
                retain=RETAIN_DISCOVERY,
            )
        # Sensor discovery (all schema versions)
        for sensor_mac, sensor_type in sensors:
            clear_sensor_discovery_topics(self._client, cfg, self._logger, sensor_mac, sensor_type, wait=wait)
        self._logger.debug(
            f"Cleared HA discovery topics: hub, {len(remote_ids)} remote(s), "
            f"{len(dongle_macs)} dongle(s), {len(sensors)} sensor(s)"
        )

    # ------------------------------------------------------------------
    # Discovery schema migration
    # ------------------------------------------------------------------

    def get_discovery_schema_version(self) -> int:
        """Return the last-recorded discovery schema version (default 1 for pre-tracking installs)."""
        return get_migration_value("discovery_schema_version", self._logger) or 1

    def set_discovery_schema_version(self, version: int) -> None:
        """Persist the current discovery schema version after migrations have run."""
        set_migration_value("discovery_schema_version", version, self._logger)

    def migrate_discovery_topics(
        self,
        sensor_mac: str,
        sensor_type: str,
        dongle_mac: str,
        hub_id: str,
        from_version: int,
        wait: bool = True,
    ) -> None:
        """Clear stale retained topics for all schema versions from *from_version* to current.

        Each migration step handles sensor, dongle, and hub topics for that
        version transition, driven by the DongleWorker's _init_sensors loop.
        """
        for step_index in range(from_version - 1, DISCOVERY_SCHEMA_VERSION - 1):
            if step_index < len(_MIGRATION_STEPS):
                target_version = step_index + 2
                self._logger.debug(f"Clearing v{target_version - 1} discovery topics for {sensor_mac}")
                _MIGRATION_STEPS[step_index](
                    self._client,
                    self._config,
                    self._logger,
                    sensor_mac,
                    sensor_type,
                    dongle_mac,
                    hub_id,
                    wait=wait,
                )
