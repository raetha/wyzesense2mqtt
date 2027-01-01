# Backlog

Known issues and design items that are worth tackling eventually but don't warrant a patch release on their own — either because they need more design thought, touch more of the codebase than a contained fix, or represent an accepted trade-off that's fine for now but worth revisiting.

This is not a roadmap or a commitment to a version; items get pulled from here into a real changelog entry (`Added`/`Fixed`/`Security`, per the usual rules) once someone actually works on them, and should be removed from this file at that point rather than left stale.

---

## Reliability and Home Assistant

### Remove the attributes that repeat the whole message (5.0)

`json_attributes_topic` is set on each entity, so battery, signal strength and timestamps are repeated as changing attributes on all of them. Home Assistant's guidance is to keep changing values in their own entities. **Why deferred:** automations may read those attributes. 4.2 announced the removal and added "Last seen"; 5.0 removes `json_attributes_topic`, the README section about it, and mentions of it in `ha-mqtt-compliance.md`. The MQTT message stays.

### Discovery is only checked against Home Assistant by hand

Letting a real Home Assistant take in every payload finds what it refuses: the keypad's PIN count, and the chime's button in 4.0.0 (#107). **Possible approach:** a CI job of its own that starts Mosquitto and Home Assistant (the `homeassistant` package runs from a script, with the MQTT integration added through its config flow; `pytest-homeassistant-custom-component` lags behind Home Assistant's releases) and compares its entities with the payloads.

### The alarm can't check a keypad's PIN itself

ws2m checks PINs against its own list and never publishes the digits, so an alarm with a code per person, such as Alarmo, can't tell who entered one. **Possible approach:** an option, off by default, that adds the digits to the PIN message. **Why deferred:** everyone with access to the broker would see them.

### The keypad's panel shows a button that did nothing

Pressing Disarm or Away sets the keypad's alarm panel in Home Assistant at once, and it stays that way if the alarm then doesn't follow. The panel of the alarm itself is right. **Possible approach:** publish buttons as events, and only the alarm's state on the panel. **Why deferred:** automations rely on `alarm_mode` for the buttons.

### A remote can replay an old event after a newer one

After a dropped connection, a remote sends the first 10 frames of that connection again, however old (`frame_queue.py`: they're taken for the dongle's start-up). With only a few sensors, those include events, so a door can show an old state until its next message. Since 4.2 an old heartbeat can't do that, but an old alarm can. **Possible approach:** tell start-up replies from events by their command instead of counting frames. Comparing timestamps as for heartbeats would drop real alarms when the dongle's clock is set back.

### Climate sensors below 0 °F

The temperature byte is read as unsigned; how the sensor reports negative values isn't known. A capture from a freezer would settle it. The unit is told by the chip temperature, which hasn't been checked against a sensor that sends °F.

---

## Structure

### `Bridge` handles every remote too

`hub/bridge.py` has the commands of the hub and of each remote in one class. **Possible approach:** a class of its own for the remotes' part, once something new is added to it; they share the list of workers and its lock.

---

## Security / hardening

### Raw sensor/dongle MAC bytes used unsanitized in MQTT topics

**Where:** throughout `hub/mqtt.py` — every topic is built with an f-string like `f"{self_root}/sensor/{sensor_mac}/..."`.

**Issue:** `is_valid_mac()` (`hub/sensors.py`) only checks length (8) and excludes a few known all-zero garbage patterns — it doesn't check that the MAC is made up of safe characters. Real hardware MACs are decoded `ascii` first, falling back to `latin-1` for non-ASCII bytes (`shared/dongle_protocol.py`), so a MAC can legitimately contain arbitrary byte values 0x00–0xFF. A MAC containing `/`, `+`, or `#` would inject extra MQTT topic levels or wildcards the same way the 4.0.1 `remote_id` issue did.

**Why deferred:** exploiting this requires spoofing a WyzeSense sensor's paired MAC over RF (or a genuinely corrupt/malfunctioning dongle NVRAM) — a much higher bar than sending a crafted JSON message to an open TCP port, which is what made the `remote_id` case urgent enough for a patch. Fixing it well also isn't a one-line change: MACs are used as dict keys, HA `unique_id` components, and topic segments all over the codebase, and any fix needs to preserve uniqueness/identity while making topics safe (e.g. hex-encoding, or tightening `is_valid_mac()` to a real hex check and rejecting/quarantining anything else at ingestion). That's a broader, more careful pass than a patch release should carry.

**Possible approach:** tighten `is_valid_mac()` to require actual hex characters (or otherwise a known-safe charset) rather than just length + non-zero, and decide what happens to a MAC that fails validation — reject the event, or sanitize/escape it for use in topics while keeping the raw value for logging.

### No TLS on the remote↔hub WebSocket (`ws://`, not `wss://`)

**Where:** `hub/ws_listener.py` (server), `remote/remote.py` (client), `design-remote-bridge.md`.

**Issue:** the remote bridge auth token is sent in cleartext on every handshake (not just once), over `ws://`. Anyone who can passively observe traffic on the same network segment can capture a valid token and impersonate that remote indefinitely (until the token is rotated by removing/re-adopting the remote).

**Why deferred:** this is consistent with the project's existing threat model — the whole remote bridge design assumes a trusted home LAN, same as the plaintext MQTT broker connection most users already run. Adding TLS is a real feature (certificate management story, config surface, docs, and probably a `wss://` opt-in rather than a default) rather than a contained fix, and isn't blocking anyone's actual usage today.

**Possible approach:** support `wss://` as an opt-in `hub_url` scheme on the remote side and an optional cert/key pair on the hub's listener config; self-signed cert generation or a Let's Encrypt story would need its own design pass.

---

## Infrastructure / process

### Docker images run as root

**Where:** `docker/Dockerfile.hub`, `docker/Dockerfile.remote`.

**Issue:** neither Dockerfile has a `USER` directive, so both containers run as root.

**Why deferred:** running as root is a long-standing, common trade-off for containers that need direct USB device access (`/dev/hidrawN`); moving off it would need a proper device-cgroup-rule / group-permissions story, not just adding `USER`.

**Possible approach:** a dedicated non-root user with device cgroup rules granting access to the specific dongle device node.

---

## Non-security items already known but not yet scheduled

These were already tracked in project notes before this file existed; moved here so there's one place to look.

- **ESPHome remote bridge** — design doc exists (`docs/design-remote-bridge-esphome.md`), implementation not started. Generic `usb_hid_host` / `websocket_client` ESPHome components are planned as separate repos; the ws2m-specific `wyzesense_bridge` component stays in this repo.
- **Lightweight HA UI for config management** — noted as in-scope for a future release; not started.
- **HA-configurable remote queue knobs** (`WS2M_QUEUE_MAX_SECONDS` / `MAX_FRAMES` / `HANDSHAKE_FRAMES`) — deliberately env-only for now (expert transport tuning); the `set_*` control-frame + `save_setting` pattern used for `set_dongle`/`set_log_level` is available to reuse if this changes.
