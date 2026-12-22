# Backlog

Known issues and design items that are worth tackling eventually but don't warrant a patch release on their own — either because they need more design thought, touch more of the codebase than a contained fix, or represent an accepted trade-off that's fine for now but worth revisiting.

This is not a roadmap or a commitment to a version; items get pulled from here into a real changelog entry (`Added`/`Fixed`/`Security`, per the usual rules) once someone actually works on them, and should be removed from this file at that point rather than left stale.

---

## Reliability and Home Assistant

### Home Assistant isn't told when the hub dies

The hub has no MQTT "last will", so after a crash or power cut every sensor stays available in Home Assistant with its last state. **Possible approach:** a retained hub status topic with a last will, added to the `availability` of every device. One retained topic more; discovery is republished on each start, so existing installs pick it up.

### Devices disappear if the broker loses its retained messages

After a restart of a broker that doesn't save retained messages, Home Assistant has no devices until ws2m restarts too. **Possible approach:** publish discovery again after each reconnect, and when Home Assistant announces itself on `homeassistant/status`.

### Several entities carry the bare device name

Battery, signal strength, temperature and humidity are published with `name: null`, which gives them the device's own name ("Front Door" three times) and entity IDs like `sensor.front_door_2`. Home Assistant means that for a device's main entity only. **Possible approach:** leave `name` out, so Home Assistant uses its translated names ("Battery"). Existing entity IDs stay; displayed names change, so it needs a changelog entry under Changed.

### A local dongle isn't reopened after a USB fault

A failed local dongle needs a restart of ws2m, and at startup one dongle that can't be opened holds up the others. Remote dongles recover by themselves. **Possible approach:** open and reopen each local dongle on its own thread, as the remote does.

### Remotes can't reach a hub that runs as the Home Assistant app

The app publishes no port, and has no option for the remote listener. **Possible approach:** a `hub_ws_enabled` option (read by `hub/service.sh`) and port 8765 in the app, unpublished by default; the remote is given `WS2M_HUB_URL`.

### Every entity carries the whole message as attributes

`json_attributes_topic` is set on each entity, so battery, signal strength and timestamps are repeated as changing attributes on all of them. Home Assistant's guidance is to keep changing values in their own entities. **Why deferred:** automations may read those attributes.

### Discovery is only checked against Home Assistant by hand

Feeding every payload to Home Assistant's MQTT integration (with `pytest-homeassistant-custom-component`) finds what it refuses: the keypad's PIN count, and the chime's button in 4.0.0 (#107). **Possible approach:** a CI job of its own, since it needs Home Assistant's Python version and dependencies.

### Climate sensors below 0 °F

The temperature byte is read as unsigned; how the sensor reports negative values isn't known. A capture from a freezer would settle it.

---

## Structure

### `hub/bridge.py` holds three things

The remote transport, `DongleWorker` and `Bridge` (with every hub and remote command) share one file of over 2,000 lines. **Possible approach:** move the transport and the worker to modules of their own, and the remotes' part of `Bridge` to a class; no behaviour change. Best done on its own, before the next feature that touches it.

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
