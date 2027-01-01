"""
Bridge orchestration for WyzeSense2MQTT.

Architecture
------------
Bridge        — top-level orchestrator: config, MQTT connection, service discovery,
                service-level MQTT commands (reload, log_level), DongleWorker lifecycle.
DongleWorker  — owns one physical dongle; handles all sensor events and
                dongle-scoped MQTT commands (scan, remove, sensor config).
                All workers share the hub-wide SensorRegistry.

Each DongleWorker runs independently against the shared MqttGateway.  When
dongle is "auto", all detected dongles get a worker; when it is an explicit
path, exactly one worker is created for that device.

Startup sequence
----------------
  Bridge.start()
    ├─ _load_config()
    ├─ _load_hub_identity()  (integrated in start())
    ├─ _connect_mqtt()
    ├─ publish_hub_discovery()
    └─ for each dongle device:
         DongleWorker.start()
           ├─ _open_dongle()
           ├─ _publish_dongle_discovery()
           └─ _init_sensors()

MQTT topics (v2 schema)
-----------------------
  <self_topic_root>/hub/<uuid>/reload                     — hub reload command
  <self_topic_root>/hub/<uuid>/log_level                  — hub log level state (retained)
  <self_topic_root>/hub/<uuid>/log_level/set              — hub log level command
  <self_topic_root>/hub/<uuid>/cleanup_removed_dongles    — hub cleanup command
  <self_topic_root>/hub/<uuid>/cleanup_orphaned_sensors   — hub orphan cleanup command
  <self_topic_root>/hub/<uuid>/remote_pair                — enable remote pairing mode command
  <self_topic_root>/hub/<uuid>/remote_pairing             — pairing mode state (retained)
  <self_topic_root>/hub/<uuid>/dongle                     — USB dongle config state (retained)
  <self_topic_root>/hub/<uuid>/dongle/set                 — USB dongle config command
  <self_topic_root>/hub/<uuid>/ws_port                    — WebSocket port state (retained)
  <self_topic_root>/hub/<uuid>/ws_port/set                — WebSocket port command
  <self_topic_root>/hub/<uuid>/remote_pairing_timeout     — Remote pairing timeout state (retained)
  <self_topic_root>/hub/<uuid>/remote_pairing_timeout/set — Remote pairing timeout command
  <self_topic_root>/hub/<uuid>/orphan_retention_days      — orphan retention state (retained)
  <self_topic_root>/hub/<uuid>/orphan_retention_days/set  — orphan retention command
  <self_topic_root>/hub/<uuid>/mdns                       — mDNS advertisement state (retained)
  <self_topic_root>/hub/<uuid>/mdns/set                   — mDNS advertisement command
  <self_topic_root>/hub/<uuid>/ws_enabled                 — WebSocket listener enabled state (retained)
  <self_topic_root>/hub/<uuid>/ws_enabled/set             — WebSocket listener enabled command
  <self_topic_root>/hub/<uuid>/restart/set                — hub restart command
  <self_topic_root>/hub/<uuid>/health                     — hub health state (retained; hub + local dongles only)
  <self_topic_root>/hub/<uuid>/connected_dongles          — count of working local dongles (retained)
  <self_topic_root>/hub/<uuid>/remote_dongles             — aggregate count of all remote-relayed dongles (retained)
  <self_topic_root>/hub/<uuid>/connected_remotes          — count of distinct connected remotes (retained)
  <self_topic_root>/hub/<uuid>/paired_sensors             — distinct sensors paired to live dongles (retained)
  <self_topic_root>/hub/<uuid>/configured_sensors         — sensors in the registry (retained)
  <self_topic_root>/dongle/<mac>/scan                     — scan for new sensor on this dongle
  <self_topic_root>/dongle/<mac>/remove                   — remove sensor by MAC payload (sensor's own Remove button)
  <self_topic_root>/dongle/<mac>/status                   — dongle online/offline (retained)
  <self_topic_root>/sensor/<sensor_mac>/status            — sensor online/offline (retained)
  <self_topic_root>/sensor/<sensor_mac>                   — sensor data payload
  <self_topic_root>/sensor/<sensor_mac>/sensor_name       — sensor display name state (retained)
  <self_topic_root>/sensor/<sensor_mac>/sensor_name/set   — sensor display name command
  <self_topic_root>/sensor/<sensor_mac>/device_class      — HA device class state (retained)
  <self_topic_root>/sensor/<sensor_mac>/device_class/set  — HA device class command
  <self_topic_root>/sensor/<sensor_mac>/invert_state      — invert state switch state (retained)
  <self_topic_root>/sensor/<sensor_mac>/invert_state/set  — invert state switch command
  <self_topic_root>/sensor/<sensor_mac>/set               — keypad command (alarm state in)
  <self_topic_root>/sensor/<sensor_mac>/pin               — keypad PIN confirm event
  <self_topic_root>/sensor/<sensor_mac>/alarm             — keypad alarm sub-event
  <self_topic_root>/sensor/<sensor_mac>/pin_count         — keypad PIN count state (retained)
  <self_topic_root>/sensor/<sensor_mac>/add_pin           — keypad: arm PIN capture mode
  <self_topic_root>/sensor/<sensor_mac>/clear_pins        — keypad: clear all PINs
  <self_topic_root>/sensor/<sensor_mac>/play              — chime play button
  <self_topic_root>/sensor/<sensor_mac>/<param>/set       — chime number set
  <self_topic_root>/remote/<uuid>/status                  — remote online/offline (retained)
  <self_topic_root>/remote/<uuid>/health                  — remote health, aggregated over its dongles (retained)
  <self_topic_root>/remote/<uuid>/connected_dongles       — count of working remote dongles (retained)
  <self_topic_root>/remote/<uuid>/dongle                  — remote dongle setting (retained)
  <self_topic_root>/remote/<uuid>/dongle/set              — remote dongle setting command
  <self_topic_root>/remote/<uuid>/log_level               — remote log level (retained)
  <self_topic_root>/remote/<uuid>/log_level/set           — remote log level command
  <self_topic_root>/remote/<uuid>/restart/set                      — remote restart command
  <self_topic_root>/remote/<uuid>/remove                           — remove remote and clear all its topics
  <self_topic_root>/remote/<uuid>/cleanup_disconnected_dongles     — clear topics/data for failed remote dongles
"""

import functools
import json
import logging
import os
import pathlib
import threading
import time
from collections import deque

import config as _cfg_mod
import dongle_protocol
from config import (
    init_logging,
    load_config,
    load_hub_id,
    save_config,
)
from device_discovery import find_all_dongle_devices, list_char_devices
from mqtt import (
    DISCOVERY_SCHEMA_VERSION,
    LOG_LEVEL_OPTIONS,
    QOS_NUMBER,
    QOS_STATUS,
    RETAIN_NUMBER,
    RETAIN_STATUS,
    MqttGateway,
    hub_status_topic,
)
from sensors import DEVICE_CLASS_OPTIONS, INVERTIBLE_SENSOR_TYPES, SensorRegistry
from sensors import SENSOR_TYPES as _SENSOR_TYPES
from ws2m_version import BUILD

# How often the orphaned-sensor sweep runs.  Marking orphans is cheap and
# reversible; removal only acts on sensors past orphan_retention_days.
ORPHAN_SWEEP_INTERVAL_SECONDS = 3600

# How often to look for local dongles that aren't open: failed, unplugged or new.
DONGLE_SCAN_INTERVAL_SECONDS = 30

# How long "Arm PIN capture" waits for a PIN before the next one typed is no longer added.
PIN_CAPTURE_SECONDS = 120

# ---------------------------------------------------------------------------
# Remote WebSocket transport
#
# RemoteTransport is a ws2m hub concern, not part of the standalone dongle_protocol
# library.  It wraps an authenticated WebSocket connection from a ws2m-remote process
# and presents the same Transport interface that Dongle uses for local HID fds.
# ---------------------------------------------------------------------------


# What to tell a keypad for each alarm state of Home Assistant.  It knows four, and the Wyze Hub
# goes on saying "disarmed" during an exit delay; see protocol.md §7.1.
_KEYPAD_STATE_BYTES: dict[str, int] = {
    "disarmed": 0x01,
    "arming": 0x01,
    "disarming": 0x01,
    "armed_home": 0x02,
    "armed_night": 0x02,
    "armed_away": 0x03,
    "armed_vacation": 0x03,
    "armed_custom_bypass": 0x03,
    "pending": 0x04,
    "triggered": 0x04,
}


class RemoteTransport(dongle_protocol.Transport):
    """Transport backed by a WebSocket connection from a ws2m-remote process.

    The remote sends raw HID reports as binary WebSocket messages (dongle→hub
    direction) and receives raw protocol bytes as binary WebSocket messages
    (hub→dongle direction).

    Replay frames collected during the auth handshake are delivered first via
    an in-memory deque before switching to live WebSocket reads.

    JSON text control frames are intercepted and routed:
      - remote_unhealthy / remote_healthy → on_health_change(remote_id, dongle_mac, bool)
      - (all others are logged and discarded)

    The listener constructs the transport without callbacks; Bridge wires
    on_health_change via set_health_callback() when the connection is handed
    off.  Hub→remote control frames (restart, set_dongle, set_log_level) are
    sent with the send_* methods.

    ``closed`` is set once the connection is over, whichever side ended it.
    The listener waits for it: returning from a websockets handler closes the
    connection.
    """

    _log = logging.getLogger("ws2m.transport")

    def __init__(
        self,
        ws_connection,
        remote_id: str,
        dongle_mac: str,
        replay_frames: list[bytes],
        on_health_change=None,
    ):
        self._ws = ws_connection
        self._remote_id = remote_id
        self._dongle_mac = dongle_mac
        self._replay: deque[bytes] = deque(replay_frames)
        self._on_health_change = on_health_change  # Callable[[str, bool], None] | None
        self.closed = threading.Event()

    def set_health_callback(self, on_health_change) -> None:
        """Set the callback invoked on remote_healthy / remote_unhealthy frames."""
        self._on_health_change = on_health_change

    @property
    def remote_id(self) -> str:
        return self._remote_id

    @property
    def dongle_mac(self) -> str:
        return self._dongle_mac

    def read(self) -> bytes:
        if self._replay:
            return self._replay.popleft()
        try:
            msg = self._ws.recv(timeout=1)
        except TimeoutError:
            return b""
        except Exception:
            self.closed.set()
            raise
        if isinstance(msg, str):
            self._handle_control(msg)
            return b""
        return bytes(msg)

    def _handle_control(self, msg: str) -> None:
        """Dispatch an incoming JSON text control frame."""
        try:
            parsed = json.loads(msg)
        except Exception:
            self._log.warning("RemoteTransport: non-JSON text from remote: %s", msg[:120])
            return

        msg_type = parsed.get("type", "")

        if msg_type == "remote_unhealthy":
            self._log.warning("RemoteTransport: remote reported unhealthy: %s", parsed.get("reason", ""))
            if self._on_health_change is not None:
                self._on_health_change(self._remote_id, self._dongle_mac, False)

        elif msg_type == "remote_healthy":
            self._log.info("RemoteTransport: remote reported healthy")
            if self._on_health_change is not None:
                self._on_health_change(self._remote_id, self._dongle_mac, True)

        else:
            self._log.warning("RemoteTransport: unexpected control message from remote: %s", msg[:120])

    def write(self, data: bytes) -> None:
        self._ws.send(data)

    # ------------------------------------------------------------------
    # Hub → remote control frames
    # ------------------------------------------------------------------

    def send_restart(self) -> None:
        """Send a restart command to the remote."""
        self._ws.send(json.dumps({"type": "restart"}))

    def send_dongle(self, value: str) -> None:
        """Send a dongle path update to the remote (effective after remote restart)."""
        self._ws.send(json.dumps({"type": "set_dongle", "value": value}))

    def send_log_level(self, level: str) -> None:
        """Send a log level change to the remote (applied immediately by the remote)."""
        self._ws.send(json.dumps({"type": "set_log_level", "level": level}))

    def close(self) -> None:
        self.closed.set()
        try:
            self._ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Health file — the Docker HEALTHCHECK target, managed by _update_hub_health.
# Present while the hub's own area (main loop + local dongles) is operating;
# remote state never affects it.
# ---------------------------------------------------------------------------

_HEALTH_FILE = pathlib.Path("/tmp/ws2m_healthy")  # noqa: S108


def _mark_healthy() -> None:
    _HEALTH_FILE.touch()


def _mark_unhealthy() -> None:
    _HEALTH_FILE.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# DongleWorker
# ---------------------------------------------------------------------------


class DongleWorker:
    """Manages one physical USB dongle and its associated sensor population.

    Owns:
      - dongle_protocol.Dongle  — USB HID communication
      - MQTT subscriptions scoped to this dongle's topics

    The shared MqttGateway, SensorRegistry and config are passed in from the parent Bridge.
    """

    def __init__(
        self,
        device_path: str | None,
        gateway: MqttGateway,
        cfg: dict,
        hub_id: str,
        logger: logging.Logger,
        registry: SensorRegistry,
        transport: dongle_protocol.Transport | None = None,
        remote_id: str | None = None,
        on_ownership_transfer=None,
        on_sensors_changed=None,
    ):
        self._device_path = device_path or "<remote>"
        self._transport = transport  # pre-built transport for remote dongles; None for local
        self._remote_id = remote_id  # UUID of the ws2m-remote process, if any
        self._gateway = gateway
        self._config = cfg
        self._hub_id = hub_id
        self._logger = logger.getChild("worker")

        self._dongle: dongle_protocol.Dongle | None = None
        self._registry = registry  # hub-wide shared SensorRegistry
        # Called as (mac, old_owner_mac) when an event transfers ownership here
        self._on_ownership_transfer = on_ownership_transfer
        # Called with no arguments when sensors are paired, found or removed
        self._on_sensors_changed = on_sensors_changed
        # Known before a remote dongle is opened, and while it's being reopened
        self._known_mac: str | None = getattr(transport, "dongle_mac", None)
        # MACs this dongle reported as paired at last successful list()
        self._paired_macs: list[str] = []
        self._initialized = False
        self._failed = False
        self._reconnecting = False
        self._stopped = False

        # Dongle-MAC-derived topics (set after dongle opens)
        self._scan_topic = ""
        self._remove_topic = ""
        self._dongle_status_topic = ""

        # Keypad PIN capture state: MAC → True when armed for next PIN entry
        self._keypad_pin_capture: dict[str, float] = {}  # keypad MAC → when waiting for a PIN ends
        # MACs we've already warned about for auto-add
        self._auto_add_warned: set[str] = set()
        # Invalid MACs already being removed from the dongle
        self._invalid_macs: set[str] = set()
        self._scan_running = threading.Lock()
        # Events that arrive before the sensors are set up (a remote replays what it buffered)
        self._early_events: deque = deque(maxlen=100)
        self._event_lock = threading.Lock()

    @property
    def dongle_mac(self) -> str | None:
        """Return the dongle's MAC address, or None if it isn't known yet."""
        return self._dongle.mac if self._dongle else self._known_mac

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def failed(self) -> bool:
        """True if this worker's dongle has encountered a fatal hardware error."""
        return self._failed

    # ------------------------------------------------------------------
    # Startup
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Open dongle, load sensors, publish discovery, subscribe to topics."""
        if self._dongle is None:
            self.open()

        mac = self._known_mac = self._dongle.mac

        cfg = self._config
        self._scan_topic = f"{cfg['self_topic_root']}/dongle/{mac}/scan"
        self._remove_topic = f"{cfg['self_topic_root']}/dongle/{mac}/remove"
        self._dongle_status_topic = f"{cfg['self_topic_root']}/dongle/{mac}/status"

        # Publish dongle offline until fully initialised
        self._gateway.publish(self._dongle_status_topic, "offline", is_json=False, qos=QOS_STATUS, retain=RETAIN_STATUS)

        # Subscribe to dongle-scoped command topics
        self._subscribe_dongle_topics()

        if cfg["hass_discovery"]:
            self._gateway.publish_dongle_discovery(
                mac, self._dongle.version, self._hub_id, via_remote_id=self._remote_id
            )

        self._init_sensors()
        self._accept_events()
        self._logger.info(f"DongleWorker ready — dongle={mac}  sensors={len(self._registry.macs_owned_by(mac))}")
        self._gateway.publish(self._dongle_status_topic, "online", is_json=False, qos=QOS_STATUS, retain=RETAIN_STATUS)

    def _accept_events(self) -> None:
        """Handle the events that arrived while starting, then new ones as they come."""
        with self._event_lock:
            while self._early_events:
                self._handle_event(self._early_events.popleft())
            self._initialized = True

    def open(self) -> None:
        """Open the dongle and read its MAC. Events wait until start() has set up the sensors."""
        dongle_protocol._logger = self._logger  # type: ignore[attr-defined]
        if self._transport is not None:
            # The transport is already authenticated by ws_listener.  A failure closes it, so there
            # is nothing to retry here: the remote connects again by itself.
            self._logger.info(
                f"Opening remote dongle remote_id={self._remote_id!r} dongle_mac={self._transport.dongle_mac!r}"
            )
            self._dongle = dongle_protocol.Dongle(self._transport, self._on_dongle_event)
        else:
            self._logger.debug(f"Opening dongle at {self._device_path}")
            self._dongle = dongle_protocol.open_dongle(self._device_path, self._on_dongle_event, self._logger)
        where = "remote" if self._transport is not None else self._device_path
        self._logger.info(f"Dongle ready ({where}) — MAC: {self._dongle.mac}  VER: {self._dongle.version}")

    def close(self) -> None:
        """Close the dongle without publishing anything, for a worker that is given up."""
        self._stopped = True
        if self._dongle:
            self._dongle.stop()

    def _subscribe_dongle_topics(self) -> None:
        """Subscribe to scan/remove command topics for this dongle."""
        self._gateway.subscribe(self._scan_topic, self._on_mqtt_scan)
        self._gateway.subscribe(self._remove_topic, self._on_mqtt_remove)

    def republish(self) -> None:
        """Publish everything retained again, for a broker that lost it."""
        if self._reconnecting or not (self._initialized or self._failed):
            return  # still starting, which publishes it all anyway
        if self._config["hass_discovery"]:
            self._gateway.publish_dongle_discovery(
                self.dongle_mac, self._dongle.version, self._hub_id, via_remote_id=self._remote_id, wait=False
            )
        self._gateway.publish(
            self._dongle_status_topic,
            "offline" if self._failed else "online",
            is_json=False,
            wait=False,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )
        self._announce_sensors(wait=False)
        for mac in self._registry.macs_owned_by(self.dongle_mac):
            if self._registry.sensors.get(mac, {}).get("sensor_type") == "chime":
                self._publish_chime_number_states(mac)

    # ------------------------------------------------------------------
    # Sensor initialisation
    # ------------------------------------------------------------------

    def _init_sensors(self, wait: bool = True) -> None:
        """Reconcile the shared registry with this dongle, run migrations, publish discovery.

        The registry itself is loaded once by Bridge before any worker starts.
        """
        registry = self._registry

        # Reconcile with dongle's paired sensor list
        try:
            linked = self._dongle.list()
            if linked is not None:
                self._paired_macs = [m for m in linked if registry.is_valid_mac(m)]
                auto_added = registry.reconcile_with_dongle(self._dongle.mac, linked)
                for mac in auto_added:
                    self._logger.warning(f"Auto-added unconfigured sensor {mac} — update sensors.yaml to set name/type")
            else:
                self._logger.warning("Dongle returned empty sensor list")
                registry.ensure_owned_have_state(self._dongle.mac)
        except dongle_protocol.SensorListIncomplete as exc:
            # The MACs that arrived are real pairings; which one is missing is unknown, so
            # nothing is pruned and this dongle's sensors stay counted as paired (the orphan
            # sweep would otherwise mark them).
            self._logger.error(
                f"Dongle {self._dongle.mac} {exc}; using the {len(exc.sensors)} it sent. "
                "A slot that never arrives is usually corrupt: see 'dongle_tool reset' in docs/cli-tools.md"
            )
            received = [m for m in exc.sensors if registry.is_valid_mac(m)]
            auto_added = registry.reconcile_with_dongle(self._dongle.mac, received, prune=False)
            for mac in auto_added:
                self._logger.warning(f"Auto-added unconfigured sensor {mac} — update sensors.yaml to set name/type")
            registry.ensure_owned_have_state(self._dongle.mac)
            self._paired_macs = list(dict.fromkeys(received + registry.macs_owned_by(self._dongle.mac)))
        except TimeoutError:
            self._logger.error("Timed out fetching sensor list from dongle")
            registry.ensure_owned_have_state(self._dongle.mac)
            self._paired_macs = registry.macs_owned_by(self._dongle.mac)

        # Discovery schema migration (run once per schema bump)
        if self._config["hass_discovery"]:
            recorded = self._gateway.get_discovery_schema_version()
            if recorded < DISCOVERY_SCHEMA_VERSION:
                self._logger.info(
                    f"Migrating discovery topics v{recorded} → v{DISCOVERY_SCHEMA_VERSION} "
                    f"for dongle {self._dongle.mac}"
                )
                for mac in registry.macs_owned_by(self._dongle.mac):
                    if registry.is_valid_mac(mac):
                        sensor_type = registry.sensors.get(mac, {}).get("sensor_type", "unknown")
                        self._gateway.migrate_discovery_topics(
                            mac, sensor_type, self._dongle.mac, self._hub_id, recorded, wait=wait
                        )
                # Version is written by Bridge after all workers have migrated

        self._announce_sensors(wait=wait)
        unheard = [
            mac
            for mac in registry.macs_owned_by(self._dongle.mac)
            if registry.sensors.get(mac, {}).get("sensor_type", "unknown") == "unknown"
        ]
        if unheard:
            self._logger.info(
                f"{len(unheard)} sensor(s) never heard from, so their type isn't known; "
                f"each appears in HA after its first message: {', '.join(unheard)}"
            )

        for mac in registry.macs_owned_by(self._dongle.mac):
            self._subscribe_sensor(mac)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _announce_sensors(self, wait: bool = True) -> None:
        """Publish discovery (if enabled) and availability for the sensors this dongle owns."""
        for mac in self._registry.macs_owned_by(self.dongle_mac):
            if not self._registry.is_valid_mac(mac):
                continue
            if self._config["hass_discovery"]:
                self._publish_sensor_discovery(mac, wait=wait)
            else:
                self._publish_sensor_status(mac, self._is_available(mac), wait=wait)

    def _is_available(self, mac: str) -> bool:
        return not self._failed and self._registry.state.get(mac, {}).get("online", False)

    def _publish_sensor_status(self, mac: str, online: bool, wait: bool = True) -> None:
        self._gateway.publish(
            f"{self._config['self_topic_root']}/sensor/{mac}/status",
            "online" if online else "offline",
            is_json=False,
            wait=wait,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

    def _publish_sensor_discovery(self, mac: str, wait: bool = True) -> None:
        """Publish HA MQTT discovery and initial availability for one sensor."""
        sensor = self._registry.sensors.get(mac, {})
        # For leak sensors, probe_available comes from the most recent event (stored in state).
        # Default True so first-publish before any event includes probe_state (it will be
        # corrected on first event if there is no probe).
        probe_available = self._registry.state.get(mac, {}).get("probe_available", True)
        self._gateway.publish_sensor_discovery(
            mac,
            sensor,
            self.dongle_mac,
            self._hub_id,
            sensor_online=self._is_available(mac),
            wait=wait,
            probe_available=probe_available,
        )
        state = self._registry.state.get(mac, {})
        if state.get("heard", True) and "last_seen" in state:
            self._gateway.publish_last_seen(mac, state["last_seen"], wait=wait)

    def _remove_sensor(self, mac: str, wait: bool = True) -> None:
        """Unpair from dongle, clear MQTT topics, remove from registry."""
        try:
            self._dongle.delete(mac)
        except (TimeoutError, AssertionError) as exc:
            self._logger.error(f"The dongle did not confirm removing {mac}: {exc}")

        sensor_type = self._registry.sensors.get(mac, {}).get("sensor_type", "unknown")
        self._gateway.clear_sensor(mac, sensor_type, wait=wait)
        self._registry.delete_sensor(mac)
        if mac in self._paired_macs:
            self._paired_macs.remove(mac)
        self._sensors_changed()

    def _sensors_changed(self) -> None:
        if self._on_sensors_changed:
            self._on_sensors_changed()

    def _valid_sensor_mac_or_delete(self, mac: str) -> bool:
        """Return True if *mac* is valid; otherwise unpair it from the dongle, in the background.

        Events are handled on the dongle's own thread, which has to be free to read the reply.
        """
        if self._registry.is_valid_mac(mac):
            return True
        if mac not in self._invalid_macs:
            self._invalid_macs.add(mac)
            self._logger.warning(f"Invalid MAC detected, removing from dongle: {mac!r}")
            threading.Thread(target=self._delete_invalid_mac, args=(mac,), name="invalid-mac", daemon=True).start()
        return False

    def _delete_invalid_mac(self, mac: str) -> None:
        try:
            self._dongle.delete(mac)
        except Exception as exc:
            self._logger.error(f"Could not remove invalid MAC {mac!r} from the dongle: {exc or type(exc).__name__}")

    def _mac_from_topic(self, topic: str, expected_suffix: str) -> str | None:
        """Extract the sensor MAC from an MQTT topic.

        Strips the configured self_topic_root prefix, the "sensor/" segment,
        and a known trailing suffix.  Works correctly even when self_topic_root
        contains slashes.

        Example:
            root = "home/ws2m", topic = "home/ws2m/sensor/AABBCCDD/set", suffix = "/set"
            → "AABBCCDD"

        Returns None and logs a warning if the topic does not match.
        """
        cfg = self._config
        prefix = f"{cfg['self_topic_root']}/sensor/"
        if not topic.startswith(prefix):
            self._logger.warning(f"Topic {topic!r} does not start with expected prefix {prefix!r}")
            return None
        remainder = topic[len(prefix) :]  # e.g. "AABBCCDD/set"
        if not remainder.endswith(expected_suffix):
            self._logger.warning(f"Topic {topic!r} does not end with expected suffix {expected_suffix!r}")
            return None
        mac = remainder[: -len(expected_suffix)]
        if "/" in mac:
            self._logger.warning(f"Could not extract MAC from topic {topic!r}: unexpected path structure")
            return None
        return mac

    # ------------------------------------------------------------------
    # MQTT command callbacks — dongle-scoped
    # ------------------------------------------------------------------

    def _on_mqtt_scan(self, client, userdata, msg) -> None:
        self._logger.info(f"Scan requested on dongle {self.dongle_mac}")
        # Pairing waits up to a minute for a sensor; on this thread it would hold up all MQTT traffic.
        threading.Thread(target=self._scan, name=f"scan-{self.dongle_mac}", daemon=True).start()

    def _scan(self) -> None:
        if not self._scan_running.acquire(blocking=False):
            self._logger.info(f"Scan already running on dongle {self.dongle_mac}")
            return
        try:
            result = self._dongle.scan()
        except Exception as exc:
            self._logger.warning(f"Scan failed on dongle {self.dongle_mac}: {exc or type(exc).__name__}")
            return
        finally:
            self._scan_running.release()

        if not result:
            self._logger.info("Scan: no new sensor found")
            return
        mac, sensor_type, sensor_version = result
        self._logger.info(f"Scan found: mac={mac} type={sensor_type} ver={sensor_version}")
        if not self._valid_sensor_mac_or_delete(mac):
            return
        if mac not in self._registry.sensors:
            self._registry.add_sensor(mac, sensor_type, sensor_version, dongle_mac=self.dongle_mac)
        else:
            self._logger.debug(f"Scan: sensor {mac} already in registry")
            self._registry.set_owner(mac, self.dongle_mac)
        self._claim_sensor(mac, wait=False)

    def _claim_sensor(self, mac: str, wait: bool = True) -> None:
        """Announce *mac* as paired to this dongle and route its commands here."""
        if mac not in self._paired_macs:
            self._paired_macs.append(mac)
        if self._config["hass_discovery"]:
            self._publish_sensor_discovery(mac, wait=wait)
        self._subscribe_sensor(mac)
        self._sensors_changed()

    def _on_mqtt_remove(self, client, userdata, msg) -> None:
        mac = msg.payload.decode(errors="replace")
        self._logger.info(f"Remove requested on dongle {self.dongle_mac}: {mac!r}")
        if len(mac) != 8:
            self._logger.warning(f"Not a sensor MAC (8 characters): {mac!r} — ignoring")
        elif self._valid_sensor_mac_or_delete(mac):
            self._remove_sensor(mac, wait=False)

    # ------------------------------------------------------------------
    # Sensor config MQTT (name, device_class, invert_state)
    # ------------------------------------------------------------------

    def _subscribe_sensor(self, mac: str) -> None:
        """Subscribe to every command topic the sensor's type has."""
        self._subscribe_sensor_config(mac)
        sensor_type = self._registry.sensors.get(mac, {}).get("sensor_type")
        if sensor_type == "keypad":
            self._subscribe_keypad_command(mac)
        elif sensor_type == "chime":
            self._subscribe_chime(mac)

    def _subscribe_sensor_config(self, mac: str) -> None:
        """Subscribe to sensor configuration command topics for one sensor."""
        cfg = self._config
        mac_topic = f"{cfg['self_topic_root']}/sensor/{mac}"

        topics = {
            f"{mac_topic}/sensor_name/set": self._on_mqtt_sensor_name,
            f"{mac_topic}/device_class/set": self._on_mqtt_device_class,
            f"{mac_topic}/invert_state/set": self._on_mqtt_invert_state,
        }

        for topic, callback in topics.items():
            self._gateway.subscribe(topic, callback)

    def _on_mqtt_sensor_name(self, client, userdata, msg) -> None:
        """Handle a sensor name update from HA."""
        cfg = self._config
        mac = self._mac_from_topic(msg.topic, "/sensor_name/set")
        if mac is None or mac not in self._registry.sensors:
            return
        new_name = msg.payload.decode(errors="replace").strip()
        if not new_name:
            return
        old_name = self._registry.sensors[mac].get("name", "")
        if new_name == old_name:
            return
        self._logger.info(f"Sensor {mac}: name → {new_name!r}")
        self._registry.sensors[mac]["name"] = new_name
        self._registry.save_sensors()
        # Re-publish discovery so HA device name updates
        if cfg["hass_discovery"]:
            self._publish_sensor_discovery(mac, wait=False)
        # Echo state back
        self._gateway.publish(
            f"{cfg['self_topic_root']}/sensor/{mac}/sensor_name",
            new_name,
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    def _on_mqtt_device_class(self, client, userdata, msg) -> None:
        """Handle a device_class select update from HA."""
        cfg = self._config
        mac = self._mac_from_topic(msg.topic, "/device_class/set")
        if mac is None or mac not in self._registry.sensors:
            return
        sensor = self._registry.sensors[mac]
        sensor_type = sensor.get("sensor_type", "unknown")
        if sensor_type not in DEVICE_CLASS_OPTIONS:
            return
        new_class = msg.payload.decode(errors="replace").strip()
        if new_class not in DEVICE_CLASS_OPTIONS[sensor_type]:
            self._logger.warning(f"Sensor {mac}: invalid device_class {new_class!r} for type {sensor_type!r}")
            return
        if sensor.get("class") == new_class:
            return
        self._logger.info(f"Sensor {mac}: device_class → {new_class!r}")
        sensor["class"] = new_class
        self._registry.save_sensors()
        # Re-publish discovery so HA entity updates device_class
        if cfg["hass_discovery"]:
            self._publish_sensor_discovery(mac, wait=False)
        # Echo state back
        self._gateway.publish(
            f"{cfg['self_topic_root']}/sensor/{mac}/device_class",
            new_class,
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    def _on_mqtt_invert_state(self, client, userdata, msg) -> None:
        """Handle an invert_state switch update from HA."""
        cfg = self._config
        mac = self._mac_from_topic(msg.topic, "/invert_state/set")
        if mac is None or mac not in self._registry.sensors:
            return
        sensor = self._registry.sensors[mac]
        if sensor.get("sensor_type", "unknown") not in INVERTIBLE_SENSOR_TYPES:
            return
        raw = msg.payload.decode(errors="replace").strip().lower()
        new_val = raw in ("true", "on", "1", "yes")
        if sensor.get("invert_state") == new_val:
            return
        self._logger.info(f"Sensor {mac}: invert_state → {new_val}")
        sensor["invert_state"] = new_val
        self._registry.save_sensors()
        # Re-publish discovery so HA swaps payload_on/payload_off
        if cfg["hass_discovery"]:
            self._publish_sensor_discovery(mac, wait=False)
        # Echo state back
        self._gateway.publish(
            f"{cfg['self_topic_root']}/sensor/{mac}/invert_state",
            "true" if new_val else "false",
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    # ------------------------------------------------------------------
    # Keypad MQTT
    # ------------------------------------------------------------------

    def _subscribe_keypad_command(self, mac: str) -> None:
        """Subscribe to the alarm state command topic and PIN management topics for a keypad."""
        cfg = self._config
        mac_topic = f"{cfg['self_topic_root']}/sensor/{mac}"

        topics = {
            f"{mac_topic}/set": self._on_mqtt_keypad_command,
            f"{mac_topic}/add_pin": self._on_mqtt_keypad_add_pin,
            f"{mac_topic}/clear_pins": self._on_mqtt_keypad_clear_pins,
        }
        for topic, callback in topics.items():
            self._gateway.subscribe(topic, callback)

    def _on_mqtt_keypad_command(self, client, userdata, msg) -> None:
        """Handle an inbound command from HA / Alarmo on a keypad command topic.

        Reflects the commanded state back onto the keypad's state topic and
        tells the keypad.
        """
        mac = self._mac_from_topic(msg.topic, "/set")
        if mac is None:
            return
        payload_str = msg.payload.decode(errors="replace").strip()
        self._logger.info(f"Keypad command for {mac}: {payload_str!r}")

        cfg = self._config
        self._gateway.publish(
            f"{cfg['self_topic_root']}/sensor/{mac}",
            {"alarm_mode": payload_str},
        )

        state_byte = _KEYPAD_STATE_BYTES.get(payload_str)
        if state_byte is not None and self._dongle is not None:
            try:
                self._dongle.send_keypad_status(mac, state_byte)
                self._logger.debug(f"Sent keypad status 0x{state_byte:02X} to {mac}")
            except Exception as exc:
                self._logger.warning(f"Failed to send keypad status to {mac}: {exc}")
        elif state_byte is None:
            self._logger.debug(f"No keypad state byte mapping for {payload_str!r}")

    def _on_mqtt_keypad_add_pin(self, client, userdata, msg) -> None:
        """Handle Add PIN button press — arm ws2m to capture the next hardware PIN entry."""
        mac = self._mac_from_topic(msg.topic, "/add_pin")
        if mac is None or mac not in self._registry.sensors:
            return
        self._logger.info(f"Keypad {mac}: enter a PIN on it within {PIN_CAPTURE_SECONDS} seconds to add it")
        self._keypad_pin_capture[mac] = time.monotonic() + PIN_CAPTURE_SECONDS

    def _on_mqtt_keypad_clear_pins(self, client, userdata, msg) -> None:
        """Handle Clear PINs button press — wipe all configured PINs."""
        mac = self._mac_from_topic(msg.topic, "/clear_pins")
        if mac is None:
            return
        cleared = self._registry.clear_pins(mac)
        if cleared:
            self._logger.info(f"Keypad {mac}: all PINs cleared")
            cfg = self._config
            # Update pin_count state topic
            self._gateway.publish(
                f"{cfg['self_topic_root']}/sensor/{mac}/pin_count",
                "0",
                is_json=False,
                wait=False,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )
        else:
            self._logger.info(f"Keypad {mac}: no PINs to clear")

    # ------------------------------------------------------------------
    # Chime MQTT
    # ------------------------------------------------------------------

    def _subscribe_chime(self, mac: str) -> None:
        """Subscribe to chime play and number set topics; publish current number states."""
        cfg = self._config
        mac_topic = f"{cfg['self_topic_root']}/sensor/{mac}"

        topics = {
            f"{mac_topic}/play": self._on_mqtt_chime_play,
            f"{mac_topic}/ring_id/set": self._on_mqtt_chime_number,
            f"{mac_topic}/volume/set": self._on_mqtt_chime_number,
            f"{mac_topic}/repeat_count/set": self._on_mqtt_chime_number,
        }

        new = [self._gateway.subscribe(topic, callback) for topic, callback in topics.items()]
        if any(new):
            self._publish_chime_number_states(mac)

    def _publish_chime_number_states(self, mac: str) -> None:
        """Publish current ring_id / volume / repeat_count to HA number state topics."""
        cfg = self._config
        sensor_cfg = self._registry.sensors.get(mac, {})
        mac_topic = f"{cfg['self_topic_root']}/sensor/{mac}"
        pub = self._gateway.publish
        pub(
            f"{mac_topic}/ring_id",
            str(int(sensor_cfg.get("ring_id", 0))),
            is_json=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        pub(
            f"{mac_topic}/volume",
            str(int(sensor_cfg.get("volume", 5))),
            is_json=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        pub(
            f"{mac_topic}/repeat_count",
            str(int(sensor_cfg.get("repeat_count", 1))),
            is_json=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    def _on_mqtt_chime_play(self, client, userdata, msg) -> None:
        """Handle a chime play button press from HA."""
        mac = self._mac_from_topic(msg.topic, "/play")
        if mac is None:
            return
        sensor_cfg = self._registry.sensors.get(mac, {})
        ring_id = int(sensor_cfg.get("ring_id", 0))
        repeat_count = int(sensor_cfg.get("repeat_count", 1))
        volume = int(sensor_cfg.get("volume", 5))
        self._logger.info(f"Chime play: {mac} ring_id={ring_id} repeat={repeat_count} vol={volume}")
        if self._dongle is not None:
            try:
                self._dongle.play_chime(mac, ring_id, repeat_count, volume)
            except Exception as exc:
                self._logger.warning(f"Failed to play chime {mac}: {exc}")

    def _on_mqtt_chime_number(self, client, userdata, msg) -> None:
        """Handle a number entity update (ring_id, volume, or repeat_count) from HA."""
        cfg = self._config
        prefix = f"{cfg['self_topic_root']}/sensor/"
        if not msg.topic.startswith(prefix):
            self._logger.warning(f"Unexpected chime number topic: {msg.topic!r}")
            return
        remainder = msg.topic[len(prefix) :]  # "<mac>/<param>/set"
        parts = remainder.split("/")
        if len(parts) != 3 or parts[2] != "set":
            self._logger.warning(f"Unexpected chime number topic structure: {msg.topic!r}")
            return
        mac = parts[0]
        param = parts[1]

        try:
            raw = msg.payload.decode(errors="replace").strip()
            value = int(float(raw))
        except (ValueError, TypeError):
            self._logger.warning(f"Non-numeric chime {param} value: {msg.payload!r}")
            return

        if param == "ring_id":
            value = max(0, min(255, value))
        elif param in ("volume", "repeat_count"):
            value = max(1, min(9, value))

        if mac not in self._registry.sensors:
            return
        sensor_cfg = self._registry.sensors[mac]
        if sensor_cfg.get(param) == value:
            return

        self._logger.info(f"Chime {mac}: {param} → {value}")
        sensor_cfg[param] = value
        self._registry.save_sensors()
        self._gateway.publish(
            f"{cfg['self_topic_root']}/sensor/{mac}/{param}",
            str(value),
            is_json=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    # ------------------------------------------------------------------
    # Dongle event handler
    # ------------------------------------------------------------------

    def _on_dongle_event(self, dongle, event) -> None:
        """Receive a sensor event on the dongle's own thread."""
        with self._event_lock:
            if self._initialized:
                self._handle_event(event)
            else:
                self._early_events.append(event)

    def _handle_event(self, event) -> None:
        if isinstance(event, str):
            self._logger.warning(f"Dongle message: {event}")
            return

        self._logger.debug(f"Sensor event from {event.mac}: {event}")

        if not self._valid_sensor_mac_or_delete(event.mac):
            return

        registry = self._registry
        cfg = self._config

        # Auto-add unseen sensor
        if event.mac not in registry.sensors:
            registry.add_sensor(event.mac, getattr(event, "sensor_type", None), dongle_mac=self.dongle_mac)
            self._claim_sensor(event.mac)
            if event.mac not in self._auto_add_warned:
                self._logger.warning(
                    f"Auto-added unconfigured sensor {event.mac} — update sensors.yaml and reload to set name/type"
                )
                self._auto_add_warned.add(event.mac)
        else:
            changed = hasattr(event, "sensor_type") and registry.update_sensor_type(event.mac, event.sensor_type)
            if changed:
                self._logger.info(f"Sensor {event.mac} is a {event.sensor_type}")
            # Ownership handoff: an event for a known sensor arriving via this
            # dongle means the sensor is actually paired here now — its config
            # follows it; only the dongle link and HA device chain change.
            owner = registry.owner_of(event.mac)
            if owner != self.dongle_mac:
                _name = registry.sensors.get(event.mac, {}).get("name", "")
                _label = f" ({_name})" if _name else ""
                if owner:
                    self._logger.info(f"Sensor {event.mac}{_label} moved from dongle {owner} to {self.dongle_mac}")
                registry.set_owner(event.mac, self.dongle_mac)
                if owner and self._on_ownership_transfer:
                    # Ask Bridge to drop the stale NVRAM pairing on the old dongle
                    self._on_ownership_transfer(event.mac, owner)
            if changed or owner != self.dongle_mac:
                self._claim_sensor(event.mac)

        # Track probe_available for leak sensors; re-publish discovery when it changes.
        if hasattr(event, "probe_available"):
            prev = registry.state[event.mac].get("probe_available")
            registry.state[event.mac]["probe_available"] = event.probe_available
            if prev != event.probe_available and cfg["hass_discovery"]:
                self._publish_sensor_discovery(event.mac)

        # Our clock, not the event's: the dongle's is wrong until its time is set.
        registry.state[event.mac].update(last_seen=time.time(), heard=True)
        self._gateway.publish_last_seen(event.mac, registry.state[event.mac]["last_seen"])
        if not registry.state[event.mac]["online"]:
            registry.state[event.mac]["online"] = True
            _name = registry.sensors.get(event.mac, {}).get("name", "")
            _label = f" ({_name})" if _name else ""
            self._logger.info(f"{event.mac}{_label} is back online")

        self._gateway.publish(
            f"{cfg['self_topic_root']}/sensor/{event.mac}/status",
            "online",
            is_json=False,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

        # Route keypad sub-events
        if event.event == "keypad_mode":
            self._gateway.publish(
                f"{cfg['self_topic_root']}/sensor/{event.mac}",
                {
                    "alarm_mode": event.alarm_mode,
                    "battery": getattr(event, "battery", None),
                    "signal_strength": getattr(event, "signal_strength", None),
                },
            )
            return
        if event.event == "keypad_motion":
            self._gateway.publish(
                f"{cfg['self_topic_root']}/sensor/{event.mac}",
                {
                    "motion": event.motion,
                    "battery": getattr(event, "battery", None),
                    "signal_strength": getattr(event, "signal_strength", None),
                },
            )
            return
        if event.event == "keypad_pin_start":
            self._logger.debug(f"Keypad {event.mac}: PIN entry started")
            return
        if event.event == "keypad_pin_confirm":
            sensor_cfg = registry.sensors.get(event.mac, {})
            configured_pins = sensor_cfg.get("pins", [])
            if isinstance(configured_pins, str):
                configured_pins = [configured_pins]

            # If PIN capture is armed, absorb this PIN into the config
            if event.pin and time.monotonic() < self._keypad_pin_capture.pop(event.mac, 0):
                added = registry.add_pin(event.mac, event.pin)
                if added:
                    self._logger.info(f"Keypad {event.mac}: PIN captured and added")
                    # Update pin_count state
                    self._gateway.publish(
                        f"{cfg['self_topic_root']}/sensor/{event.mac}/pin_count",
                        str(registry.pin_count(event.mac)),
                        is_json=False,
                        wait=False,
                        qos=QOS_NUMBER,
                        retain=RETAIN_NUMBER,
                    )
                else:
                    self._logger.info(f"Keypad {event.mac}: PIN already configured, not added")
                # Re-load configured_pins for validation below
                configured_pins = registry.sensors.get(event.mac, {}).get("pins", [])
                if isinstance(configured_pins, str):
                    configured_pins = [configured_pins]

            pin_valid = event.pin in configured_pins
            hint = "" if configured_pins else " (no PIN is set, so none is valid)"
            self._logger.info(f"Keypad {event.mac}: PIN confirmed — valid={pin_valid}{hint}")
            self._gateway.publish(
                f"{cfg['self_topic_root']}/sensor/{event.mac}/pin",
                {
                    "pin_valid": pin_valid,
                    "battery": getattr(event, "battery", None),
                    "signal_strength": getattr(event, "signal_strength", None),
                },
            )
            return
        if event.event == "keypad_alarm":
            self._gateway.publish(
                f"{cfg['self_topic_root']}/sensor/{event.mac}/alarm",
                {
                    "alarm_raw": getattr(event, "alarm_raw", None),
                    "battery": getattr(event, "battery", None),
                    "signal_strength": getattr(event, "signal_strength", None),
                },
            )
            return

        if event.event not in ("alarm", "status"):
            self._logger.debug(f"Ignoring non-data event type {event.event!r} from {event.mac}")
            return

        if hasattr(event, "state"):
            newest = registry.is_newest_state(event.mac, event.timestamp)
            if event.event == "status" and not newest:
                del event.state

        payload = {}
        payload.update(registry.sensors.get(event.mac, {}))
        payload.update(vars(event))
        # Never publish keypad PIN codes — sensor config is merged wholesale
        # above, and pins must not appear on the MQTT data topic.
        payload.pop("pins", None)
        # Compute battery percentage from voltage using per-sensor discharge curves.
        # SensorEvent provides battery_voltage (V); the % conversion requires SENSOR_TYPES
        # which lives in sensors.py (an application module, not the protocol library).
        if "battery_voltage" in payload and payload["battery_voltage"] is not None:
            sensor_type = payload.get("sensor_type")
            type_meta = _SENSOR_TYPES.get(sensor_type, {})
            v_min = type_meta.get("battery_v_min")
            v_max = type_meta.get("battery_v_max")
            voltage = payload["battery_voltage"]
            if v_min is not None and v_max is not None:
                pct = (voltage - v_min) / (v_max - v_min) * 100.0
                payload["battery"] = max(0, min(100, round(pct)))
            else:
                payload["battery"] = None
        payload["ws2m_version"] = BUILD
        payload["ws2m_discovery_schema"] = DISCOVERY_SCHEMA_VERSION
        self._gateway.publish(f"{cfg['self_topic_root']}/sensor/{event.mac}", payload)

    # ------------------------------------------------------------------
    # Per-loop operations (called from Bridge.run)
    # ------------------------------------------------------------------

    def check_health(self) -> bool:
        """Check dongle error state; mark worker failed on hardware error.

        Returns True when the failure is new.  Does not raise, so Bridge.run
        can decide how to respond based on the full worker picture.
        """
        dongle = self._dongle
        if self._failed or self._reconnecting or dongle is None:
            return False
        try:
            dongle.check_error()
            return False
        except Exception as exc:
            self._failed = True
            if self._remote_id:
                self._logger.warning(f"Lost the connection to remote dongle {self.dongle_mac}: {exc}")
                # Ends the connection if the remote's side is still open, so that it connects again.
                dongle.stop()
            else:
                self._logger.error(
                    f"Lost dongle {self.dongle_mac} at {self._device_path}: {exc or type(exc).__name__}. "
                    "It's opened again as soon as it can be"
                )
                # A new /dev node takes the old one's name only once nothing holds that open.
                dongle.stop()
        self._publish_offline()
        return True

    def _publish_offline(self) -> None:
        """Best effort: publish the dongle and its sensors offline.

        The registry keeps which sensors were online, so they are again once the dongle is back
        instead of after their next message, which can take hours.
        """
        try:
            self._gateway.publish(
                self._dongle_status_topic, "offline", is_json=False, qos=QOS_STATUS, retain=RETAIN_STATUS
            )
            for mac in self._registry.macs_owned_by(self.dongle_mac):
                if self._registry.state[mac].get("online"):
                    self._publish_sensor_status(mac, False)
            self._registry.save_state()
        except Exception:
            self._logger.debug("Failed to publish offline status during dongle failure", exc_info=True)

    def check_sensor_availability(self) -> None:
        """Mark this dongle's sensors offline when last_seen exceeds their timeout."""
        now = time.time()
        for mac in self._registry.macs_owned_by(self.dongle_mac):
            state = self._registry.state.get(mac, {})
            if not state.get("online"):
                continue
            sensor = self._registry.sensors.get(mac, {})
            timeout = self._registry.timeout_for(sensor)
            if (now - state["last_seen"]) > timeout:
                cfg = self._config
                self._gateway.publish(
                    f"{cfg['self_topic_root']}/sensor/{mac}/status",
                    "offline",
                    is_json=False,
                    qos=QOS_STATUS,
                    retain=RETAIN_STATUS,
                )
                state["online"] = False
                _name = sensor.get("name", "")
                _label = f" ({_name})" if _name else ""
                self._logger.warning(f"{mac}{_label} has gone offline (no data for >{timeout / 3600:.1f}h)")

    def disconnect_remote(self) -> None:
        """End the connection to this remote dongle, which counts as lost until the remote connects again."""
        self._failed = True
        if self._dongle:
            self._dongle.stop()
        self._publish_offline()

    def reconnect_remote(self, transport: dongle_protocol.Transport) -> None:
        """Replace the underlying transport after a relay reconnect.

        Stops the current dongle (which closes the old WebSocket), then
        re-opens the dongle via the new transport.  Called from Bridge when
        the relay for this dongle MAC sends a new auth message.
        """
        self._logger.info(f"Reconnecting remote dongle {self.dongle_mac} via new transport")
        self._reconnecting = True
        self._initialized = False
        try:
            if self._dongle:
                self._dongle.stop()
            self._transport = transport
            self.open()
            self._failed = False
            self._init_sensors(wait=False)
            self._gateway.publish(
                self._dongle_status_topic, "online", is_json=False, qos=QOS_STATUS, retain=RETAIN_STATUS
            )
            self._accept_events()
        except Exception as exc:
            transport.close()
            self._failed = True
            self._logger.error(f"Failed to reconnect remote dongle {self.dongle_mac}: {exc or type(exc).__name__}")
        finally:
            self._reconnecting = False

    def forget_stale_pairing(self, mac: str) -> None:
        """Remove *mac* from this dongle's NVRAM after ownership moved elsewhere.

        The sensor's RF bond now points at another dongle, so this entry is
        pure stale bookkeeping — deleting it keeps the paired-sensor count
        honest and prevents the sensor re-appearing in this dongle's list.
        Registry entries and MQTT topics are NOT touched (they belong to the
        new owner).
        """
        try:
            if self._dongle:
                self._dongle.delete(mac)
                self._logger.info(f"Removed stale NVRAM pairing for {mac} from dongle {self._dongle.mac}")
        except Exception as exc:
            self._logger.warning(f"Could not remove stale NVRAM pairing for {mac}: {exc}")
        if mac in self._paired_macs:
            self._paired_macs.remove(mac)

    def reload(self) -> None:
        """Re-run sensor reconciliation and discovery for this dongle.

        The shared registry is reloaded from disk once by Bridge before the
        workers are asked to reload.
        """
        self._auto_add_warned.clear()
        self._init_sensors(wait=False)

    def stop(self) -> None:
        """Publish dongle and remote device offline, save state, stop dongle thread."""
        self._stopped = True
        if self._gateway and self._dongle:
            self._gateway.publish(
                self._dongle_status_topic, "offline", is_json=False, qos=QOS_STATUS, retain=RETAIN_STATUS
            )
        if self._gateway and self._remote_id and self._config:
            self._gateway.publish(
                f"{self._config['self_topic_root']}/remote/{self._remote_id}/status",
                "offline",
                is_json=False,
                qos=QOS_STATUS,
                retain=RETAIN_STATUS,
            )
        if self._dongle:
            self._dongle.stop()
        if self._registry:
            self._registry.save_state()
        self._logger.info(f"DongleWorker stopped — {self._device_path}")


# ---------------------------------------------------------------------------
# Bridge
# ---------------------------------------------------------------------------


class Bridge:
    """Top-level orchestrator: config, MQTT, service identity, DongleWorker lifecycle."""

    def __init__(self, logger: logging.Logger):
        self._logger = logger.getChild("bridge")
        self._config: dict = {}
        self._hub_id: str = ""
        self._gateway: MqttGateway | None = None
        self._registry: SensorRegistry | None = None
        self._workers: list[DongleWorker] = []
        # Per-remote sets of dongle MACs currently reported unhealthy; a
        # remote's health entity shows degraded while its set is non-empty.
        self._remote_unhealthy_dongles: dict[str, set[str]] = {}
        self._workers_lock = threading.Lock()
        # Remote connections are set up one at a time: a reconnect must find the worker it replaces
        self._remote_setup_lock = threading.Lock()
        # Most recent connection of each remote, for its restart and settings commands
        self._remote_transports: dict[str, RemoteTransport] = {}
        self._hub_health: str | None = None
        self._ws_listener = None
        self._ws_listener_thread: threading.Thread | None = None

        # Local dongles that could not be opened: path → reason
        self._dongle_errors: dict[str, str] = {}
        self._dongle_scan_lock = threading.Lock()
        self._next_dongle_scan = 0.0
        self._stopping = False
        self._connected_before = False
        self._republish_lock = threading.Lock()

        self._reload_topic = ""
        self._log_level_set_topic = ""
        self._hub_status_topic = ""
        self._dongle_setting = "auto"
        self._cleanup_removed_dongles_topic = ""
        self._cleanup_orphaned_sensors_topic = ""
        self._remote_pair_topic = ""
        self._hub_restart_topic = ""
        self._hub_dongle_topic = ""
        self._hub_ws_port_topic = ""
        self._hub_remote_pairing_timeout_topic = ""
        self._hub_orphan_retention_topic = ""
        self._hub_mdns_topic = ""
        self._hub_ws_enabled_topic = ""

        # Pairing mode state
        self._remote_pairing_expires: float = 0.0
        self._remote_pairing_lock = threading.Lock()

        # Set by the MQTT restart callback to wake run() and trigger a clean exit
        self._restart_requested = threading.Event()

        # Periodic orphaned-sensor sweep bookkeeping (first sweep one interval
        # after start, so slow remotes have connected and listed their sensors)
        self._last_orphan_sweep = time.time()

    @property
    def _is_remote_pairing_active(self) -> bool:
        """Return True if pairing mode is currently active."""
        return time.monotonic() < self._remote_pairing_expires

    # ------------------------------------------------------------------
    # Startup sequence
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Full startup: config → service ID → MQTT → service discovery → dongles."""
        self._logger.info("=" * 80)
        self._logger.info(f"WyzeSense2MQTT {BUILD} starting")

        self._load_config()
        self._hub_id = load_hub_id(self._logger)

        # One shared sensor registry for all dongles — sensor config follows
        # the sensor; the owning dongle is tracked per state entry.
        self._registry = SensorRegistry(self._logger)
        self._registry.load_sensors()
        self._registry.load_state()

        self._setup_hub_topics(self._hub_id)
        self._connect_mqtt()

        if self._config["hass_discovery"]:
            self._gateway.publish_hub_discovery(
                self._hub_id,
                self._config.get("log_level", "INFO"),
            )
            self._publish_hub_config_state()
        else:
            self._logger.info("hass_discovery disabled — clearing any previously-published discovery topics")

        # A change made in HA applies after a restart, so scans keep to the value from the start.
        self._dongle_setting = str(self._config.get("dongle", "auto"))
        device_paths = self._resolve_device_paths()
        accept_remote = bool(self._config.get("hub_ws_enabled", False))
        if accept_remote:
            _ws_port = self._config.get("hub_ws_port", 8765)
            self._logger.info(f"Remote connections enabled (hub_ws_enabled=True) on port {_ws_port}")
        if not device_paths and not accept_remote:
            self._logger.warning(
                "No WyzeSense dongles found and no remote connections enabled. "
                "Hub is running with no active dongle. Configure dongle via HA or config."
            )

        self._open_missing_dongles(device_paths)
        self._next_dongle_scan = time.monotonic() + DONGLE_SCAN_INTERVAL_SECONDS

        # Start WebSocket listener for remote relay connections
        if accept_remote:
            self._start_ws_listener()

        # Snapshot local workers (WS listener may add remote workers concurrently later)
        with self._workers_lock:
            workers_snapshot = list(self._workers)

        # If hass_discovery was disabled, clear all retained discovery topics now
        # that we know every dongle MAC and sensor MAC.
        if self._config["hass_discovery"]:
            self._finish_migration()
        else:
            self._logger.info("Clearing retained HA discovery topics (hass_discovery is disabled)")
            remote_ids = [w._remote_id for w in workers_snapshot if w._remote_id]
            dongle_macs = [w.dongle_mac for w in workers_snapshot if w.dongle_mac]
            sensors = [(mac, sensor.get("sensor_type", "unknown")) for mac, sensor in self._registry.sensors.items()]
            self._gateway.clear_all_hass_discovery(self._hub_id, remote_ids, dongle_macs, sensors, wait=False)

        with self._workers_lock:
            n_workers = len(self._workers)
        self._logger.info(f"Bridge ready — {n_workers} dongle(s), {len(self._registry.sensors)} sensor(s)")
        self._logger.info("WyzeSense2MQTT ready")
        self._update_hub_health(workers_snapshot)
        self._publish_hub_counts()
        with self._workers_lock:
            remote_ids = {w._remote_id for w in self._workers if w._remote_id}
        for rid in remote_ids:
            self._publish_remote_dongle_count(rid)

    def _load_config(self) -> None:
        cfg, from_file = load_config(self._logger)
        if cfg is None:
            raise RuntimeError("Failed to load configuration — check config/config.yaml or environment variables")
        self._config = cfg

        if from_file is None or cfg != from_file:
            self._logger.debug("Writing updated config.yaml (new default keys added)")
            save_config(cfg, self._logger)

        # Hub topic strings are set in _setup_hub_topics() after hub_id is loaded.

    def _setup_hub_topics(self, hub_id: str) -> None:
        """Set hub-level MQTT topic strings once the hub UUID is known."""
        hub = f"{self._config['self_topic_root']}/hub/{hub_id}"
        self._reload_topic = f"{hub}/reload"
        self._log_level_set_topic = f"{hub}/log_level/set"
        self._hub_status_topic = hub_status_topic(self._config, hub_id)
        self._cleanup_removed_dongles_topic = f"{hub}/cleanup_removed_dongles"
        self._cleanup_orphaned_sensors_topic = f"{hub}/cleanup_orphaned_sensors"
        self._remote_pair_topic = f"{hub}/remote_pair"
        self._hub_restart_topic = f"{hub}/restart/set"
        self._hub_dongle_topic = f"{hub}/dongle/set"
        self._hub_ws_port_topic = f"{hub}/ws_port/set"
        self._hub_remote_pairing_timeout_topic = f"{hub}/remote_pairing_timeout/set"
        self._hub_orphan_retention_topic = f"{hub}/orphan_retention_days/set"
        self._hub_mdns_topic = f"{hub}/mdns/set"
        self._hub_ws_enabled_topic = f"{hub}/ws_enabled/set"

    def _finish_migration(self) -> None:
        """Record the discovery schema version once every local dongle has cleared its old topics."""
        if self._dongle_errors or not self._config["hass_discovery"]:
            return
        if self._gateway.get_discovery_schema_version() < DISCOVERY_SCHEMA_VERSION:
            self._gateway.set_discovery_schema_version(DISCOVERY_SCHEMA_VERSION)

    def _open_missing_dongles(self, paths: list[str]) -> None:
        """Open the local dongles among *paths* that no working worker has open.

        A dongle that was lost can come back under another path; it's recognised by its MAC.
        """
        if not self._dongle_scan_lock.acquire(blocking=False):
            return
        try:
            with self._workers_lock:
                in_use = {w._device_path for w in self._workers if w._remote_id is None and not w.failed}
            errors: dict[str, str] = {}
            opened = False
            for path in paths:
                if path in in_use or self._stopping:
                    continue
                try:
                    self._open_local_dongle(path)
                    opened = True
                except Exception as exc:
                    errors[path] = str(exc) or type(exc).__name__
                    if self._dongle_errors.get(path) != errors[path]:
                        self._logger.warning(
                            f"Could not open the dongle at {path}: {errors[path]}. "
                            f"Trying again every {DONGLE_SCAN_INTERVAL_SECONDS} s"
                        )
            self._dongle_errors = errors
            if opened:
                self._finish_migration()
                self._publish_hub_counts()
        finally:
            self._dongle_scan_lock.release()

    def _open_local_dongle(self, path: str) -> None:
        """Start a worker for the dongle at *path*, in place of a failed one for the same dongle."""
        worker = DongleWorker(
            path,
            self._gateway,
            self._config,
            self._hub_id,
            self._logger,
            self._registry,
            on_ownership_transfer=self._on_ownership_transfer,
            on_sensors_changed=self._publish_hub_counts,
        )
        try:
            worker.open()
            with self._workers_lock:
                if any(w.dongle_mac == worker.dongle_mac and not w.failed for w in self._workers):
                    raise RuntimeError(f"dongle {worker.dongle_mac} is already in use")
            worker.start()
        except Exception:
            worker.close()
            raise
        with self._workers_lock:
            self._workers = [w for w in self._workers if w.dongle_mac != worker.dongle_mac]
            self._workers.append(worker)
            stopping = self._stopping
        if stopping:
            worker.stop()

    def _resolve_device_paths(self, quiet: bool = False) -> list[str]:
        """Return local_device_paths.

        "auto"          → detect all local WyzeSense dongles.
        "/dev/<dir>/"   → all character devices inside the directory.
        "/dev/hidrawN"  → single explicit device path.
        """
        dongle = self._dongle_setting
        info, warning = (self._logger.debug,) * 2 if quiet else (self._logger.info, self._logger.warning)
        if dongle.lower() == "auto":
            found = find_all_dongle_devices()
            if found:
                info(f"Auto-detect: found {len(found)} dongle(s): {found}")
            else:
                warning("Auto-detect: no WyzeSense dongles found")
            return found
        if dongle.startswith("/"):
            if os.path.isdir(dongle):
                found = list_char_devices(dongle)
                if found:
                    info(f"Dongle directory {dongle}: found {len(found)} device(s): {found}")
                else:
                    warning(f"Dongle directory {dongle} contains no character devices")
                return found
            info(f"Using explicit dongle path: {dongle}")
            return [dongle]
        warning(f"Unrecognized dongle value {dongle!r} — skipping")
        return []

    def _start_ws_listener(self) -> None:
        """Start the WebSocket listener and optional mDNS advertisement."""
        from ws_listener import WebSocketListener

        port = int(self._config.get("hub_ws_port", 8765))
        remotes_path = pathlib.Path(_cfg_mod.CONFIG_DIR) / "remotes"
        self._ws_listener = WebSocketListener(
            port=port,
            hub_id=self._hub_id,
            hub_version=BUILD,
            remotes_path=remotes_path,
            get_pairing_active=lambda: self._is_remote_pairing_active,
            on_connection=self._on_remote_connection,
            logger=self._logger,
        )
        self._ws_listener.harden_existing_token_permissions()
        self._ws_listener_thread = threading.Thread(
            target=self._ws_listener.serve_forever,
            name="ws-listener",
            daemon=True,
        )
        self._ws_listener_thread.start()

        if self._config.get("hub_ws_mdns", True):
            self._ws_listener.start_mdns()

    def _on_remote_connection(self, transport: RemoteTransport) -> None:
        """Called from the WS listener thread when a remote completes auth.

        Idempotent: if a worker for this dongle MAC already exists, the new
        transport replaces the old one (reconnect scenario).  Otherwise a
        new DongleWorker is created and started.
        """
        mac = transport.dongle_mac
        remote_id = transport.remote_id

        # The listener constructs the transport without callbacks; this covers
        # both the new-worker and reconnect paths.
        transport.set_health_callback(self._on_remote_health_change)

        # A fresh authenticated connection proves this dongle is working —
        # clear any lingering unhealthy flag and refresh the aggregate.
        if self._remote_unhealthy_dongles.get(remote_id):
            self._remote_unhealthy_dongles[remote_id].discard(mac)
        self._publish_remote_health(remote_id)

        # Publish / refresh remote device discovery
        cfg = self._config
        self._publish_remote_status(remote_id, "online")
        if cfg.get("hass_discovery"):
            self._gateway.publish_remote_discovery(remote_id, self._hub_id)

        self._remote_transports[remote_id] = transport
        self._subscribe_remote(remote_id)

        with self._remote_setup_lock:
            with self._workers_lock:
                worker = next((w for w in self._workers if w.dongle_mac == mac), None)
                moved = worker is not None and worker._remote_id != remote_id
                if moved:
                    self._workers.remove(worker)
            if moved:
                self._logger.info(f"Dongle {mac} was moved to remote {remote_id!r}")
                worker.close()
                worker = None
            if worker is not None:
                self._logger.info(f"Remote reconnected for dongle {mac} — handing off new transport")
                worker.reconnect_remote(transport)
            else:
                self._logger.info(f"New remote dongle {mac} connecting via remote {remote_id!r}")
                worker = DongleWorker(
                    None,
                    self._gateway,
                    self._config,
                    self._hub_id,
                    self._logger,
                    self._registry,
                    transport=transport,
                    remote_id=remote_id,
                    on_ownership_transfer=self._on_ownership_transfer,
                    on_sensors_changed=self._publish_hub_counts,
                )
                try:
                    worker.start()
                except Exception as exc:
                    transport.close()
                    self._logger.error(f"Failed to start remote dongle {mac}: {exc or type(exc).__name__}")
                    return
                with self._workers_lock:
                    self._workers.append(worker)
        self._publish_hub_counts()
        self._publish_remote_dongle_count(remote_id)

    def _publish_remote_status(self, remote_id: str, status: str) -> None:
        self._gateway.publish(
            f"{self._config['self_topic_root']}/remote/{remote_id}/status",
            status,
            is_json=False,
            wait=False,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

    def _connect_mqtt(self) -> None:
        self._gateway = MqttGateway(self._config, self._logger)

        def _on_connect(client, userdata, flags, reason_code, properties):
            if reason_code == 0:
                self._gateway.resubscribe()
                if not self._connected_before:
                    self._publish_not_connected_yet()
                self._gateway.publish(
                    self._hub_status_topic, "online", is_json=False, wait=False, qos=QOS_STATUS, retain=RETAIN_STATUS
                )
                if self._connected_before:
                    # Off this thread, which has to send what is published.
                    threading.Thread(target=self._republish, name="republish", daemon=True).start()
                self._connected_before = True
                client.connected_flag = True
                host = self._config["mqtt_host"]
                port = self._config["mqtt_port"]
                client_id = self._config["mqtt_client_id"]
                self._logger.info(f"Connected to MQTT broker {host}:{port} as {client_id}")
            else:
                self._logger.warning(f"MQTT connection failed: {reason_code}")

        def _on_disconnect(client, userdata, flags, reason_code, properties):
            client.connected_flag = False
            level = logging.WARNING if reason_code.is_failure else logging.INFO
            self._logger.log(level, f"Disconnected from MQTT broker (reason: {reason_code})")

        def _on_message(client, userdata, msg):
            self._logger.warning(f"Unhandled MQTT message on {msg.topic!r}: {msg.payload!r}")

        self._gateway.connect(_on_connect, _on_disconnect, _on_message, will=(self._hub_status_topic, "offline"))
        for topic, callback in (
            (self._reload_topic, self._on_mqtt_reload),
            (self._log_level_set_topic, self._on_mqtt_log_level),
            (self._cleanup_removed_dongles_topic, self._on_mqtt_cleanup_removed_dongles),
            (self._cleanup_orphaned_sensors_topic, self._on_mqtt_cleanup_orphaned_sensors),
            (self._remote_pair_topic, self._on_mqtt_remote_pair),
            (self._hub_restart_topic, self._on_mqtt_hub_restart),
            (self._hub_dongle_topic, self._on_mqtt_hub_dongle),
            (self._hub_ws_port_topic, self._on_mqtt_hub_ws_port),
            (self._hub_remote_pairing_timeout_topic, self._on_mqtt_hub_remote_pairing_timeout),
            (self._hub_orphan_retention_topic, self._on_mqtt_hub_orphan_retention),
            (self._hub_mdns_topic, self._on_mqtt_hub_mdns),
            (self._hub_ws_enabled_topic, self._on_mqtt_hub_ws_enabled),
        ):
            self._gateway.subscribe(topic, callback)
        # So that one that never connects again can be removed
        for remote_id in self._paired_remote_ids():
            self._subscribe_remote(remote_id)

    def _paired_remote_ids(self) -> list[str]:
        remotes_path = pathlib.Path(_cfg_mod.CONFIG_DIR) / "remotes"
        return [token.parent.name for token in remotes_path.glob("*/token")]

    def _publish_not_connected_yet(self) -> None:
        """Mark every known dongle and remote offline before the hub counts as online.

        After a crash the broker still has the "online" from before it.
        """
        root = self._config["self_topic_root"]
        topics = [f"{root}/dongle/{mac}/status" for mac in self._registry.known_dongle_macs()]
        topics += [f"{root}/remote/{remote_id}/status" for remote_id in self._paired_remote_ids()]
        for topic in topics:
            self._gateway.publish(topic, "offline", is_json=False, wait=False, qos=QOS_STATUS, retain=RETAIN_STATUS)

    def _republish(self) -> None:
        """Publish everything retained again after the broker connection came back.

        A broker that restarted without saving its retained messages has lost them all, and
        Home Assistant with it every device.  Unchanged messages have no effect there.
        """
        with self._republish_lock:
            if self._config["hass_discovery"]:
                self._gateway.publish_hub_discovery(self._hub_id, self._config.get("log_level", "INFO"), wait=False)
            self._publish_hub_config_state()
            if self._hub_health:
                self._publish_hub_health(self._hub_health)
            self._publish_hub_counts()
            with self._workers_lock:
                workers = list(self._workers)
            for remote_id in {w._remote_id for w in workers if w._remote_id}:
                if self._config["hass_discovery"]:
                    self._gateway.publish_remote_discovery(remote_id, self._hub_id, wait=False)
                connected = any(w._remote_id == remote_id and not w.failed for w in workers)
                self._publish_remote_status(remote_id, "online" if connected else "offline")
                self._publish_remote_health(remote_id)
                self._publish_remote_dongle_count(remote_id)
            for worker in workers:
                worker.republish()

    def _on_ownership_transfer(self, mac: str, old_owner_mac: str) -> None:
        """A sensor's ownership just moved away from *old_owner_mac*.

        If the old owner is still connected to this hub, remove the sensor
        from its NVRAM so only the active pairing remains anywhere.  Runs on a
        short-lived thread — the dongle command round-trip must not block the
        new owner's event loop.
        """
        with self._workers_lock:
            old_worker = next(
                (w for w in self._workers if w.dongle_mac == old_owner_mac and not w.failed and not w._stopped),
                None,
            )
        if old_worker is None:
            self._logger.debug(f"Old owner {old_owner_mac} of sensor {mac} is not connected — nothing to unpair")
            return
        threading.Thread(
            target=old_worker.forget_stale_pairing,
            args=(mac,),
            name=f"nvram-cleanup-{mac}",
            daemon=True,
        ).start()

    def _on_remote_health_change(self, remote_id: str, dongle_mac: str, is_healthy: bool) -> None:
        """Called when a remote's relay sends a health frame over WebSocket.

        A remote may relay several dongles, each on its own connection, so
        health is tracked per dongle and aggregated: the remote is degraded
        while any of its dongles is unhealthy.  Publishes healthy/degraded to
        ws2m/remote/<uuid>/health.  Never affects hub health.
        """
        if not (self._gateway and self._config and self._hub_id):
            return
        unhealthy = self._remote_unhealthy_dongles.setdefault(remote_id, set())
        if is_healthy:
            unhealthy.discard(dongle_mac)
        else:
            unhealthy.add(dongle_mac)
        self._publish_remote_health(remote_id)

    def _publish_remote_health(self, remote_id: str) -> None:
        """Publish the aggregate health of one remote (retained)."""
        cfg = self._config
        health_state = "degraded" if self._remote_unhealthy_dongles.get(remote_id) else "healthy"
        self._gateway.publish(
            f"{cfg['self_topic_root']}/remote/{remote_id}/health",
            health_state,
            is_json=False,
            wait=False,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )
        self._logger.debug(f"Remote {remote_id} health → {health_state}")

    def _update_hub_health(self, workers: list) -> None:
        """Refresh the Docker health file and the HA Hub Health entity.

        Hub health reflects the hub's own area only: the running main loop
        plus its LOCAL dongles.  Remote workers never degrade the hub — their
        state lives on the remote and dongle devices, and a hub restart could
        not fix them anyway.  Only when no local dongle works, though there are
        some, is the hub marked degraded: it keeps trying to open them, but a
        container restart may be what makes them reachable again;
        a hub with no local dongles (remote-only mode) stays healthy as long
        as the loop runs.
        """
        local_workers = [w for w in workers if w._remote_id is None]
        if (local_workers or self._dongle_errors) and all(w.failed for w in local_workers):
            state = "degraded"
            _mark_unhealthy()
        else:
            # Heartbeat: the HEALTHCHECK looks at the file's age, so a hung loop shows too.
            state = "healthy"
            _mark_healthy()
        if state != self._hub_health:
            self._publish_hub_health(state)

    def _publish_hub_health(self, state: str) -> None:
        """Publish hub health state to <self_topic_root>/hub/<hub_id>/health (retained)."""
        self._hub_health = state
        if self._gateway and self._config and self._hub_id:
            cfg = self._config
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/health",
                state,
                is_json=False,
                wait=False,
                qos=QOS_STATUS,
                retain=RETAIN_STATUS,
            )

    def _publish_hub_counts(self) -> None:
        """Publish local dongle count, remote dongle count, and remote count to hub topics.

        Uses ``not w.failed and not w._stopped`` as the liveness filter so counts drop
        correctly both when a worker fails mid-run and when Bridge.stop() shuts down cleanly.
        """
        if not (self._gateway and self._config and self._hub_id):
            return
        with self._workers_lock:
            live = [w for w in self._workers if not w.failed and not w._stopped]
        local_count = sum(1 for w in live if w._remote_id is None)
        remote_workers = [w for w in live if w._remote_id is not None]
        remote_dongle_count = len(remote_workers)
        remote_count = len({w._remote_id for w in remote_workers})
        # paired = distinct sensors reported paired by currently-live dongles;
        # configured = sensors in the registry.  A gap between the two means
        # something is stale (orphaned config or an unadopted paired sensor).
        paired_macs: set[str] = set()
        for w in live:
            paired_macs.update(w._paired_macs)
        paired_count = len(paired_macs)
        configured_count = len(self._registry.sensors) if self._registry else 0
        hub = f"{self._config['self_topic_root']}/hub/{self._hub_id}"
        for topic, value in [
            (f"{hub}/connected_dongles", str(local_count)),
            (f"{hub}/remote_dongles", str(remote_dongle_count)),
            (f"{hub}/connected_remotes", str(remote_count)),
            (f"{hub}/paired_sensors", str(paired_count)),
            (f"{hub}/configured_sensors", str(configured_count)),
        ]:
            self._gateway.publish(topic, value, is_json=False, wait=False, qos=QOS_STATUS, retain=RETAIN_STATUS)

    def _publish_remote_dongle_count(self, remote_id: str) -> None:
        """Publish the count of working dongles for one remote to remote/<uuid>/connected_dongles.

        Counts all live workers (not failed, not stopped) sharing this remote_id, so
        a remote with multiple dongles reports the correct aggregate rather than a fixed '1'.
        """
        if not (self._gateway and self._config):
            return
        with self._workers_lock:
            count = sum(1 for w in self._workers if w._remote_id == remote_id and not w.failed and not w._stopped)
        self._gateway.publish(
            f"{self._config['self_topic_root']}/remote/{remote_id}/connected_dongles",
            str(count),
            is_json=False,
            wait=False,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

    # ------------------------------------------------------------------
    # MQTT command callbacks — service-level
    # ------------------------------------------------------------------

    def _on_mqtt_hub_restart(self, client, userdata, msg) -> None:
        """Handle a hub restart button press from HA.

        Signals the main run() loop to perform a clean shutdown, then exit
        so the container restart policy brings the process back up.  The
        actual stop() call happens on the main thread to avoid deadlocking
        paho-mqtt's network loop.
        """
        self._logger.warning("Restart requested via MQTT — signalling main thread")
        self._restart_requested.set()

    def _subscribe_remote(self, remote_id: str) -> None:
        """Subscribe to every command topic of one remote."""
        root = f"{self._config['self_topic_root']}/remote/{remote_id}"
        for subtopic, handler in (
            ("restart/set", self._on_mqtt_remote_restart),
            ("remove", self._on_mqtt_remote_remove),
            ("cleanup_disconnected_dongles", self._on_mqtt_remote_cleanup_disconnected_dongles),
            ("dongle/set", self._on_mqtt_remote_dongle),
            ("log_level/set", self._on_mqtt_remote_log_level),
        ):
            self._gateway.subscribe(f"{root}/{subtopic}", functools.partial(handler, remote_id))

    def _on_mqtt_remote_restart(self, remote_id: str, client, userdata, msg) -> None:
        self._logger.warning(f"Forwarding restart request to remote {remote_id}")
        self._send_to_remote(remote_id, "restart", lambda transport: transport.send_restart())

    def _on_mqtt_remote_remove(self, remote_id: str, client, userdata, msg) -> None:
        self._logger.info(f"Remove requested for remote {remote_id}")
        self._remote_unhealthy_dongles.pop(remote_id, None)
        self._remove_remote_chain(remote_id)

    def _on_mqtt_remote_cleanup_disconnected_dongles(self, remote_id: str, client, userdata, msg) -> None:
        self._logger.info(f"Cleanup disconnected dongles requested for remote {remote_id}")
        self._remote_cleanup_disconnected_dongles(remote_id)

    def _on_mqtt_remote_dongle(self, remote_id: str, client, userdata, msg) -> None:
        value = msg.payload.decode(errors="replace").strip()
        self._logger.info(f"Forwarding dongle config {value!r} to remote {remote_id} — effective after remote restart")
        if self._send_to_remote(remote_id, "dongle config", lambda transport: transport.send_dongle(value)):
            self._publish_remote_setting(remote_id, "dongle", value)

    def _on_mqtt_remote_log_level(self, remote_id: str, client, userdata, msg) -> None:
        level = msg.payload.decode(errors="replace").strip().upper()
        if level not in LOG_LEVEL_OPTIONS:
            self._logger.warning(f"Invalid log level {level!r} for remote {remote_id} — ignoring")
            return
        self._logger.info(f"Forwarding log level {level!r} to remote {remote_id}")
        if self._send_to_remote(remote_id, "log level", lambda transport: transport.send_log_level(level)):
            self._publish_remote_setting(remote_id, "log_level", level)

    def _send_to_remote(self, remote_id: str, what: str, send) -> bool:
        """Send a control frame over any connection the remote still has. Returns False if none took it."""
        with self._workers_lock:
            transports = [w._transport for w in self._workers if w._remote_id == remote_id and not w.failed]
        latest = self._remote_transports.get(remote_id)
        for transport in dict.fromkeys([latest, *transports]):
            if transport is None:
                continue
            try:
                send(transport)
                return True
            except Exception as exc:
                self._logger.debug(f"Could not send {what} to remote {remote_id}: {exc}")
        self._logger.error(f"Failed to send {what} to remote {remote_id}: not connected")
        return False

    def _publish_remote_setting(self, remote_id: str, name: str, value: str) -> None:
        """Echo a setting the remote was sent, so its entity in HA shows it."""
        self._gateway.publish(
            f"{self._config['self_topic_root']}/remote/{remote_id}/{name}",
            value,
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    def _remote_cleanup_disconnected_dongles(self, remote_id: str) -> None:
        """Clear topics and data for failed or stopped workers belonging to the given remote.

        Finds all DongleWorkers for this remote that have failed or been stopped,
        walks sensor → dongle for each, clears MQTT topics, deletes the sensors
        from the registry, and removes those workers from self._workers.

        Active (healthy, running) workers for this remote are untouched.
        """
        if not self._gateway:
            return

        with self._workers_lock:
            failed_workers = [w for w in self._workers if w._remote_id == remote_id and (w.failed or w._stopped)]

        if not failed_workers:
            self._logger.info(f"Cleanup remote {remote_id}: no failed/stopped workers — nothing to clean up")
            return

        self._logger.info(f"Cleanup remote {remote_id}: cleaning up {len(failed_workers)} disconnected dongle(s)")

        for worker in failed_workers:
            dongle_mac = worker.dongle_mac
            # Clear sensor topics and registry entries for this dongle's sensors
            if self._registry and dongle_mac:
                for sensor_mac in self._registry.macs_owned_by(dongle_mac):
                    sensor_type = self._registry.sensors.get(sensor_mac, {}).get("sensor_type", "unknown")
                    self._logger.info(f"  Clearing sensor topics: {sensor_mac} ({sensor_type})")
                    self._gateway.clear_sensor(sensor_mac, sensor_type, wait=False)
                    self._registry.delete_sensor(sensor_mac)
            # Clear dongle topics
            if dongle_mac:
                self._gateway.clear_dongle(dongle_mac, wait=False)

        with self._workers_lock:
            failed_set = set(id(w) for w in failed_workers)
            self._workers = [w for w in self._workers if id(w) not in failed_set]

        self._publish_hub_counts()
        self._publish_remote_dongle_count(remote_id)
        self._logger.info(f"Cleanup remote {remote_id}: complete")

    def _remove_remote_chain(self, remote_id: str) -> None:
        """Clear all MQTT topics, stop all workers, and delete the token for the given remote.

        Walks the chain sensor → dongle → remote so HA removes entities in the
        correct dependency order.  The remote's token file is deleted so the remote
        cannot reconnect without going through the pairing flow again.
        """
        if not self._gateway:
            return

        with self._workers_lock:
            remote_workers = [w for w in self._workers if w._remote_id == remote_id]

        # First, so that the remote can't connect again while its workers are stopped below
        token_file = pathlib.Path(_cfg_mod.CONFIG_DIR) / "remotes" / remote_id / "token"
        try:
            if token_file.exists():
                token_file.unlink()
                self._logger.info(f"Deleted token for remote {remote_id}")
        except OSError as exc:
            self._logger.warning(f"Could not delete token for remote {remote_id}: {exc}")

        if not remote_workers:
            self._logger.warning(f"Remove remote: no active workers found for {remote_id}")
        else:
            for worker in remote_workers:
                dongle_mac = worker.dongle_mac
                # Before clearing anything, since stopping publishes the offline status
                worker.stop()
                # Clear the sensors on this dongle; their settings stay in the registry (which every
                # dongle shares) until orphan_retention_days, in case they come back
                if self._registry and dongle_mac:
                    for sensor_mac in self._registry.macs_owned_by(dongle_mac):
                        sensor_type = self._registry.sensors.get(sensor_mac, {}).get("sensor_type", "unknown")
                        self._logger.info(f"  Clearing sensor topics: {sensor_mac} ({sensor_type})")
                        self._gateway.clear_sensor(sensor_mac, sensor_type, wait=False)
                # Clear the dongle
                if dongle_mac:
                    self._gateway.clear_dongle(dongle_mac, wait=False)

            with self._workers_lock:
                self._workers = [w for w in self._workers if w._remote_id != remote_id]

        self._remote_transports.pop(remote_id, None)

        # Clear the remote device topics regardless of whether workers were found
        self._gateway.clear_remote(remote_id, wait=False)

        self._publish_hub_counts()
        self._logger.info(f"Remote {remote_id} removed")

    def _on_mqtt_reload(self, client, userdata, msg) -> None:
        self._logger.info("Reload requested")
        # Persist current runtime state, then re-read user-edited config from
        # disk once for the shared registry before workers re-reconcile.
        if self._registry:
            self._registry.save_state()
            try:
                self._registry.load_sensors()
            except RuntimeError as err:
                self._logger.error(f"Reload cancelled, keeping the current sensor settings: {err}")
                return
        with self._workers_lock:
            workers = list(self._workers)
        for worker in workers:
            worker.reload()
        self._publish_hub_counts()

    def _on_mqtt_log_level(self, client, userdata, msg) -> None:
        """Handle a log level select change from HA."""
        cfg = self._config
        new_level = msg.payload.decode(errors="replace").strip().upper()
        if new_level not in LOG_LEVEL_OPTIONS:
            self._logger.warning(f"Invalid log level received: {new_level!r}")
            return
        current = cfg.get("log_level", "INFO").upper()
        if new_level == current:
            return
        self._logger.info(f"Log level changing: {current} → {new_level}")
        cfg["log_level"] = new_level
        save_config(cfg, self._logger)
        # Re-initialise logging at the new level
        init_logging(new_level)
        self._logger.info(f"Log level changed to {new_level}")
        # Echo state back so HA select stays in sync (now under ws2m/hub/<hub_id>/)
        self._gateway.publish(
            f"{cfg['self_topic_root']}/hub/{self._hub_id}/log_level",
            new_level,
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )

    def _publish_hub_config_state(self) -> None:
        """Publish current hub config values to their state topics (retained)."""
        if not (self._gateway and self._config and self._hub_id):
            return
        cfg = self._config
        hub = f"{cfg['self_topic_root']}/hub/{self._hub_id}"
        # dongle
        self._gateway.publish(
            f"{hub}/dongle",
            str(cfg.get("dongle", "auto")),
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        # ws_port
        self._gateway.publish(
            f"{hub}/ws_port",
            str(cfg.get("hub_ws_port", 8765)),
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        # remote_pairing_timeout
        self._gateway.publish(
            f"{hub}/remote_pairing_timeout",
            str(cfg.get("hub_remote_pairing_seconds", 60)),
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        # orphan_retention_days
        self._gateway.publish(
            f"{hub}/orphan_retention_days",
            str(cfg.get("orphan_retention_days", 7)),
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        # mdns
        self._gateway.publish(
            f"{hub}/mdns",
            "true" if cfg.get("hub_ws_mdns", True) else "false",
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        # ws_enabled
        self._gateway.publish(
            f"{hub}/ws_enabled",
            "true" if cfg.get("hub_ws_enabled", False) else "false",
            is_json=False,
            wait=False,
            qos=QOS_NUMBER,
            retain=RETAIN_NUMBER,
        )
        # remote_pairing: a hub stopped while pairing leaves "active" behind
        self._gateway.publish(
            f"{hub}/remote_pairing",
            "active" if self._is_remote_pairing_active else "inactive",
            is_json=False,
            wait=False,
            qos=QOS_STATUS,
            retain=RETAIN_STATUS,
        )

    def _on_mqtt_hub_dongle(self, client, userdata, msg) -> None:
        """Handle dongle config update from HA."""
        cfg = self._config
        value = msg.payload.decode(errors="replace").strip()
        cfg["dongle"] = value
        save_config(cfg, self._logger)
        self._logger.info(f"Dongle config updated to {value!r} — effective after restart")
        if self._gateway and self._hub_id:
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/dongle",
                value,
                is_json=False,
                wait=False,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

    def _on_mqtt_hub_ws_port(self, client, userdata, msg) -> None:
        """Handle WebSocket port config update from HA."""
        cfg = self._config
        raw = msg.payload.decode(errors="replace").strip()
        try:
            value = int(float(raw))
        except (ValueError, TypeError):
            self._logger.warning(f"Invalid WebSocket port value: {raw!r}")
            return
        if not (1024 <= value <= 65535):
            self._logger.warning(f"WebSocket port {value} out of range 1024–65535 — ignoring")
            return
        cfg["hub_ws_port"] = value
        save_config(cfg, self._logger)
        self._logger.info(f"WebSocket port updated to {value} — effective after restart")
        if self._gateway and self._hub_id:
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/ws_port",
                str(value),
                is_json=False,
                wait=False,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

    def _on_mqtt_hub_remote_pairing_timeout(self, client, userdata, msg) -> None:
        """Handle remote pairing timeout config update from HA."""
        cfg = self._config
        raw = msg.payload.decode(errors="replace").strip()
        try:
            value = float(raw)
        except (ValueError, TypeError):
            self._logger.warning(f"Invalid remote pairing timeout value: {raw!r}")
            return
        if not 10 <= value <= 3600:
            self._logger.warning(f"Remote pairing timeout {value} outside 10–3600 — ignoring")
            return
        cfg["hub_remote_pairing_seconds"] = value
        save_config(cfg, self._logger)
        self._logger.info(f"Remote pairing timeout updated to {value}s")
        if self._gateway and self._hub_id:
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/remote_pairing_timeout",
                str(value),
                is_json=False,
                wait=False,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

    def _on_mqtt_hub_orphan_retention(self, client, userdata, msg) -> None:
        """Handle orphan retention days config update from HA.

        0 disables automatic removal; orphan marking always continues.
        Takes effect at the next sweep — no restart needed.
        """
        cfg = self._config
        raw = msg.payload.decode(errors="replace").strip()
        try:
            value = int(float(raw))
        except (ValueError, TypeError):
            self._logger.warning(f"Invalid orphan retention value: {raw!r}")
            return
        if value < 0 or value > 365:
            self._logger.warning(f"Orphan retention {value} outside 0–365 — ignoring")
            return
        cfg["orphan_retention_days"] = value
        save_config(cfg, self._logger)
        self._logger.info(
            f"Orphan retention updated to {value} day(s)" + (" (automatic removal disabled)" if value == 0 else "")
        )
        if self._gateway and self._hub_id:
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/orphan_retention_days",
                str(value),
                is_json=False,
                wait=False,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

    def _on_mqtt_hub_mdns(self, client, userdata, msg) -> None:
        """Handle mDNS advertisement toggle from HA."""
        cfg = self._config
        raw = msg.payload.decode(errors="replace").strip().lower()
        enabled = raw == "true"
        cfg["hub_ws_mdns"] = enabled
        save_config(cfg, self._logger)

        if self._ws_listener is None:
            if enabled:
                # mDNS advertising a hub that isn't listening is misleading.
                # Keep hub_ws_mdns persisted as True so it auto-starts when
                # the listener is enabled later.
                self._logger.warning(
                    "mDNS: WebSocket listener is not running (hub_ws_enabled=False). "
                    "Enable the WebSocket listener first, then toggle mDNS."
                )
        elif enabled:
            self._ws_listener.start_mdns()
        else:
            self._ws_listener.stop_mdns()

        if self._gateway and self._hub_id:
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/mdns",
                "true" if enabled else "false",
                is_json=False,
                wait=False,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

    def _on_mqtt_hub_ws_enabled(self, client, userdata, msg) -> None:
        """Handle WebSocket listener enabled toggle from HA."""
        cfg = self._config
        raw = msg.payload.decode(errors="replace").strip().lower()
        enabled = raw == "true"
        cfg["hub_ws_enabled"] = enabled
        save_config(cfg, self._logger)

        if enabled and self._ws_listener is None:
            self._start_ws_listener()
        elif not enabled and self._ws_listener is not None:
            # stop() also tears down mDNS advertisement
            self._ws_listener.stop()
            self._ws_listener = None
            self._ws_listener_thread = None
            self._logger.info("WebSocket listener stopped")
            # The remotes keep their tokens, and connect again when the listener is back on.
            with self._workers_lock:
                workers = [w for w in self._workers if w._remote_id]
            for worker in workers:
                worker.disconnect_remote()
            for remote_id in {w._remote_id for w in workers}:
                self._publish_remote_status(remote_id, "offline")
                self._publish_remote_dongle_count(remote_id)
            self._publish_hub_counts()

        if self._gateway and self._hub_id:
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/ws_enabled",
                "true" if enabled else "false",
                is_json=False,
                wait=False,
                qos=QOS_NUMBER,
                retain=RETAIN_NUMBER,
            )

    def _on_mqtt_remote_pair(self, client, userdata, msg) -> None:
        """Handle a pairing mode enable command from HA or CLI.

        Optional payload: number of seconds (overrides hub_remote_pairing_seconds).
        Publishes "active" to ws2m/hub/<uuid>/remote_pairing (retained) and sets a timer
        that publishes "inactive" when pairing mode expires.
        """
        payload = msg.payload.decode(errors="replace").strip()
        try:
            seconds = float(payload) if payload and payload.replace(".", "", 1).isdigit() else None
        except ValueError:
            seconds = None
        cfg = self._config
        if seconds is None or seconds <= 0:
            seconds = float(cfg.get("hub_remote_pairing_seconds", 60))

        with self._remote_pairing_lock:
            self._remote_pairing_expires = time.monotonic() + seconds

        self._logger.info(f"Pairing mode enabled for {seconds:.0f}s")
        if self._gateway:
            self._gateway.publish(
                f"{cfg['self_topic_root']}/hub/{self._hub_id}/remote_pairing",
                "active",
                is_json=False,
                wait=False,
                qos=QOS_STATUS,
                retain=RETAIN_STATUS,
            )

        # Schedule deactivation
        def _deactivate():
            time.sleep(seconds)
            with self._remote_pairing_lock:
                if not self._is_remote_pairing_active:
                    self._logger.info("Pairing mode expired")
                    if self._gateway:
                        self._gateway.publish(
                            f"{cfg['self_topic_root']}/hub/{self._hub_id}/remote_pairing",
                            "inactive",
                            is_json=False,
                            wait=False,
                            qos=QOS_STATUS,
                            retain=RETAIN_STATUS,
                        )

        t = threading.Thread(target=_deactivate, daemon=True, name="remote-pairing-timer")
        t.start()

    def _on_mqtt_cleanup_removed_dongles(self, client, userdata, msg) -> None:
        """Handle a 'Cleanup removed dongles' button press from HA.

        Diffs the dongles recorded in the registry (owners of at least one
        sensor) against the currently-connected dongles.  For each dongle that
        is no longer present:

        1. Clears all retained MQTT topics for its sensors and the dongle device.
        2. Removes its sensors from the registry (sensors.yaml + state.yaml).

        This is a one-way destructive action — the dongle and all its sensor
        data are permanently removed from ws2m.  The operation is idempotent:
        if all known dongles are currently connected it is a no-op.
        """
        self._logger.info("Cleanup removed dongles requested")

        known_macs = self._registry.known_dongle_macs() if self._registry else set()
        if not known_macs:
            self._logger.info("No known dongles recorded — nothing to clean up")
            return

        with self._workers_lock:
            workers_snapshot = list(self._workers)
        # A lost local dongle counts as removed.  A remote's doesn't, since the remote has its own
        # button and is often only restarting.
        active_macs = {w.dongle_mac for w in workers_snapshot if w._remote_id or not w.failed}

        removed_macs = [mac for mac in sorted(known_macs) if mac not in active_macs]
        if not removed_macs:
            self._logger.info("All recorded dongles are currently active — nothing to clean up")
            return

        self._logger.info(f"Cleaning up {len(removed_macs)} removed dongle(s): {removed_macs}")

        for mac in removed_macs:
            for sensor_mac in self._registry.macs_owned_by(mac):
                sensor_type = self._registry.sensors.get(sensor_mac, {}).get("sensor_type", "unknown")
                self._logger.info(f"  Clearing sensor topics: {sensor_mac} ({sensor_type})")
                self._gateway.clear_sensor(sensor_mac, sensor_type, wait=False)
                self._registry.delete_sensor(sensor_mac)

            # Clear dongle-level MQTT topics
            self._gateway.clear_dongle(mac, wait=False)

        with self._workers_lock:
            self._workers = [w for w in self._workers if w.dongle_mac not in removed_macs]
        self._publish_hub_counts()
        self._logger.info("Cleanup removed dongles complete")

    def _sweep_orphaned_sensors(self) -> None:
        """Staged automatic orphan lifecycle, run periodically from run().

        Stage 1 — mark: a configured sensor not paired to any live dongle gets
        a ``stale_since`` timestamp.  Nothing else changes: its entities stay
        in HA (showing unavailable, which is the truth) and its config is
        untouched, so a rebooting remote or a temporary outage costs nothing.
        If the sensor is paired again, reconcile/handoff clear the marker and
        republish discovery — full reactivation.

        Stage 2 — remove: once a sensor has been continuously orphaned longer
        than ``orphan_retention_days``, its retained MQTT topics are cleared
        and its registry entries deleted.  Set the option to 0 to disable
        stage 2 (marking still happens; the HA button remains available).
        """
        if not (self._registry and self._gateway):
            return

        with self._workers_lock:
            live = [w for w in self._workers if not w.failed and not w._stopped]
        paired_macs: set[str] = set()
        for w in live:
            paired_macs.update(w._paired_macs)

        for mac in list(self._registry.sensors):
            if mac in paired_macs:
                # Belt and braces — reconcile/handoff normally clear this
                if self._registry.state.get(mac, {}).get("stale_since") is not None:
                    self._registry.clear_stale(mac)
            elif self._registry.state.get(mac, {}).get("stale_since") is None:
                self._registry.mark_stale(mac)
                self._logger.info(
                    f"Sensor {mac} is not paired to any connected dongle — marked orphaned "
                    f"(config retained; reactivates automatically if it returns)"
                )

        retention_days = float(self._config.get("orphan_retention_days", 7) or 0)
        removed = []
        if retention_days > 0:
            for mac in self._registry.stale_macs(retention_days * 86400):
                sensor_type = self._registry.sensors.get(mac, {}).get("sensor_type", "unknown")
                self._logger.warning(f"Removing sensor {mac} — orphaned for more than {retention_days:g} day(s)")
                self._gateway.clear_sensor(mac, sensor_type, wait=False)
                self._registry.delete_sensor(mac)
                removed.append(mac)

        # Also keeps last_seen recent on disk, for a start after a crash or power cut
        self._registry.save_state()
        if removed:
            self._publish_hub_counts()

    def _on_mqtt_cleanup_orphaned_sensors(self, client, userdata, msg) -> None:
        """Handle a 'Cleanup orphaned sensors' button press from HA.

        Removes registry entries (and clears retained MQTT topics) for sensors
        that are not paired to any currently-connected dongle — typically left
        behind when a sensor was unpaired via a path that didn't go through
        the remove flow, or when its dongle was removed while offline.

        Sensors on dongles that are merely offline right now will be removed
        too — the paired_sensors / configured_sensors entities show whether a
        gap exists before pressing.  Idempotent when nothing is orphaned.
        """
        self._logger.info("Cleanup orphaned sensors requested")
        if not (self._registry and self._gateway):
            return

        with self._workers_lock:
            live = [w for w in self._workers if not w.failed and not w._stopped]
        paired_macs: set[str] = set()
        for w in live:
            paired_macs.update(w._paired_macs)

        orphans = [mac for mac in list(self._registry.sensors) if mac not in paired_macs]
        if not orphans:
            self._logger.info("No orphaned sensors — nothing to clean up")
            return

        self._logger.info(f"Cleaning up {len(orphans)} orphaned sensor(s): {orphans}")
        for mac in orphans:
            sensor_type = self._registry.sensors.get(mac, {}).get("sensor_type", "unknown")
            self._gateway.clear_sensor(mac, sensor_type, wait=False)
            self._registry.delete_sensor(mac)

        self._publish_hub_counts()
        self._logger.info("Cleanup orphaned sensors complete")

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Run the main availability-check loop until interrupted."""
        try:
            while True:
                # Use wait() instead of sleep() so a restart request wakes us immediately.
                self._restart_requested.wait(timeout=5)

                if self._restart_requested.is_set():
                    self._logger.warning("Restart requested — performing clean shutdown")
                    raise KeyboardInterrupt

                with self._workers_lock:
                    workers = list(self._workers)

                newly_failed = [w for w in workers if w.check_health()]
                if time.monotonic() >= self._next_dongle_scan:
                    self._next_dongle_scan = time.monotonic() + DONGLE_SCAN_INTERVAL_SECONDS
                    threading.Thread(
                        target=lambda: self._open_missing_dongles(self._resolve_device_paths(quiet=True)),
                        name="dongle-scan",
                        daemon=True,
                    ).start()
                if newly_failed:
                    # A glitch is often over by the next round.
                    self._next_dongle_scan = 0.0
                    self._publish_hub_counts()
                    for remote_id in {w._remote_id for w in newly_failed if w._remote_id}:
                        self._publish_remote_dongle_count(remote_id)
                        if all(w.failed for w in workers if w._remote_id == remote_id):
                            self._publish_remote_status(remote_id, "offline")

                self._update_hub_health(workers)

                for worker in workers:
                    if not worker.failed:
                        worker.check_sensor_availability()

                if time.time() - self._last_orphan_sweep >= ORPHAN_SWEEP_INTERVAL_SECONDS:
                    self._last_orphan_sweep = time.time()
                    self._sweep_orphaned_sensors()

        except KeyboardInterrupt:
            self._logger.warning("Interrupted by user")
        except Exception:
            self._logger.error("Unexpected error in main loop", exc_info=True)
        finally:
            _mark_unhealthy()
            self._publish_hub_health("degraded")
            self.stop()

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def stop(self) -> None:
        """Stop all workers, WebSocket listener, disconnect MQTT, save state."""
        self._logger.info("Shutting down...")
        if self._ws_listener is not None:
            # stop() also tears down mDNS advertisement
            self._ws_listener.stop()
        with self._workers_lock:
            self._stopping = True
            workers = list(self._workers)
        # Collect remote IDs before stopping so we can publish zero counts after.
        remote_ids = {w._remote_id for w in workers if w._remote_id}
        for worker in workers:
            worker.stop()  # sets _stopped = True; publishes dongle + remote status offline
        # Publish zero counts now that all workers are stopped.
        self._publish_hub_counts()
        for rid in remote_ids:
            self._publish_remote_dongle_count(rid)
        if self._gateway:
            self._gateway.publish(
                self._hub_status_topic, "offline", is_json=False, qos=QOS_STATUS, retain=RETAIN_STATUS
            )
            self._gateway.disconnect()
        self._logger.info("WyzeSense2MQTT stopped")
