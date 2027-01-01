"""
DongleWorker: one dongle, local or on a remote, with its sensors' events and MQTT commands.
"""

import logging
import threading
import time
from collections import deque

import dongle_protocol
from mqtt import (
    DISCOVERY_SCHEMA_VERSION,
    QOS_NUMBER,
    QOS_STATUS,
    RETAIN_NUMBER,
    RETAIN_STATUS,
    MqttGateway,
)
from sensors import DEVICE_CLASS_OPTIONS, INVERTIBLE_SENSOR_TYPES, SensorRegistry
from sensors import SENSOR_TYPES as _SENSOR_TYPES
from ws2m_version import BUILD

# How long "Arm PIN capture" waits for a PIN before the next one typed is no longer added.
PIN_CAPTURE_SECONDS = 120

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
