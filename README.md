[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg?style=for-the-badge)](http://makeapullrequest.com)
[![Release](https://img.shields.io/github/v/release/raetha/wyzesense2mqtt?style=for-the-badge)](https://github.com/raetha/wyzesense2mqtt/releases)
[![Validation](https://img.shields.io/github/actions/workflow/status/raetha/wyzesense2mqtt/build.yml?branch=main&label=build&style=for-the-badge)](https://github.com/raetha/wyzesense2mqtt/actions/workflows/build.yml)
[![Issues](https://img.shields.io/github/issues/raetha/wyzesense2mqtt?style=for-the-badge)](https://github.com/raetha/wyzesense2mqtt/issues)
[![PRs](https://img.shields.io/github/issues-pr/raetha/wyzesense2mqtt?style=for-the-badge)](https://github.com/raetha/wyzesense2mqtt/pulls)
[![License](https://img.shields.io/github/license/raetha/wyzesense2mqtt?style=for-the-badge)](https://github.com/raetha/wyzesense2mqtt/blob/main/LICENSE)

# WyzeSense to MQTT Gateway

<img src="docs/images/ws2m-icon.svg" alt="" width="96" align="right">

Configurable WyzeSense to MQTT Gateway intended for use with Home Assistant or other platforms that use the same MQTT discovery mechanisms. The gateway allows direct local access to [Wyze Sense](https://wyze.com/wyze-sense.html) products without the need for a Wyze Cam or cloud services. This project and its dependencies have no relation to Wyze Labs Inc.

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).

## Special Thanks
* [HcLX](https://hclxing.wordpress.com) for [WyzeSensePy](https://github.com/HclX/WyzeSensePy), the core library this project forked.
* [Kevin Vincent](http://kevinvincent.me) for [HA-WyzeSense](https://github.com/kevinvincent/ha-wyzesense), the reference code I used to get things working right with the calls to WyzeSensePy.
* [ozczecho](https://github.com/ozczecho) for [wyze-mqtt](https://github.com/ozczecho/wyze-mqtt), the inspiration for this project.

## Table of Contents
- [WyzeSense to MQTT Gateway](#wyzesense-to-mqtt-gateway)
  - [Special Thanks](#special-thanks)
  - [Table of Contents](#table-of-contents)
  - [Installation](#installation)
    - [What you need](#what-you-need)
    - [Docker](#docker)
    - [Remote Bridge (Docker)](#remote-bridge-docker)
    - [Home Assistant App](#home-assistant-app)
    - [Image tags and security updates](#image-tags-and-security-updates)
    - [Test builds](#test-builds)
    - [Linux Systemd](docs/linux-systemd-installation.md)
  - [Remote Bridge](#remote-bridge)
  - [Configuration Files](#configuration-files)
    - [config.yaml](#configyaml)
      - [sensors.yaml](#sensorsyaml)
  - [Usage](#usage)
    - [Pairing a Sensor](#pairing-a-sensor)
    - [Removing a Sensor](#removing-a-sensor)
    - [Removing a Dongle](#removing-a-dongle)
    - [Reload Sensors](#reload-sensors)
    - [CLI Tools](docs/cli-tools.md)
  - [Home Assistant](#home-assistant)
  - [Compatible Hardware](#compatible-hardware)

## Installation

### What you need

- The original **Wyze Sense Bridge (WHSB1)**, the small USB stick on the right, or the matching [Neos bridge](#neos-smart-branded). It plugs into a USB port on the machine that runs ws2m, or on another machine running the [remote bridge](#remote-bridge).
- Sensors that work with it: see [Compatible Hardware](#compatible-hardware).
- An MQTT broker, such as Home Assistant's Mosquitto broker app.

The larger **Wyze Sense Hub**, on the left, **does not work with ws2m**. It connects over the network to Wyze's cloud, not over USB. Its V2 entry and motion sensors do work, paired to a WHSB1.

![A Wyze Sense Hub, a square box with two antennas, labelled "Not this one", next to a small USB stick labelled "WHSB1"](docs/images/wyze-bridge-and-hub.jpg)


### Docker
This is the most tested method of running the gateway. It allows for persistence and easy migration assuming the hardware dongle moves along with the configuration. All steps are performed from the Docker host, not the container. Images are published to `ghcr.io`.

1. Plug the Wyze Sense Bridge into a USB port on the Docker host. Confirm that it shows up as `/dev/hidraw0`; if not, update the `devices` entry in the Docker Compose file with the correct path.
2. Copy [`examples/hub/docker-compose.yml.example`](examples/hub/docker-compose.yml.example) to `docker-compose.yml` and [`examples/hub/.env.example`](examples/hub/.env.example) to `.env` in the same directory. Fill in at minimum `WS2M_MQTT_HOST` and `VOL_DATA`. See [Docker Compose Docs](https://docs.docker.com/compose/) for more details.
3. Create your local volume mount directory using the same path you set for `VOL_DATA`:
```bash
mkdir -p /docker/ws2m-hub/data
```
4. (Optional) Pre-populate a `sensors.yaml` file at `<data>/sensors.yaml`. This file is created automatically when sensors are first discovered.
5. Start the container:
```bash
docker compose up -d
```
6. Pair sensors following [instructions below](#pairing-a-sensor). Sensors already paired to the dongle are found automatically on start; they will be added with default values (unknown version, contact sensor class) until updated manually.

**Multiple dongles:** with `dongle: auto` (the default), every connected WyzeSense dongle is used. To pass an arbitrary number of dongles into the container without editing the compose file for each one — and to survive replugging — install the udev rule from `examples/99-ws2m-dongles.rules.example`, which collects all WyzeSense dongles under `/dev/ws2m-dongles/`. Bind mount that folder into the container (see the commented volume and `device_cgroup_rules` lines in the compose example) and either keep `WS2M_DONGLE=auto` or set it to `/dev/ws2m-dongles`.

**When a dongle is lost** (unplugged, or a USB fault), ws2m publishes it and its sensors offline, keeps looking for it every 30 seconds, and uses it again when it's back, also under another device path. A dongle plugged in later is found the same way. In Docker, that needs the container to see the new device: use the udev rule above.

**Health monitoring:** The container's `HEALTHCHECK` turns `unhealthy` within a few minutes when no dongle connected to the hub itself works, or when ws2m hangs. Check `docker logs ws2m-hub` then. Docker only reports the state: it doesn't restart an unhealthy container by itself.

### Remote Bridge (Docker)

To use WyzeSense USB dongles on a separate machine from the hub, run the `ws2m-remote` image on that machine. The remote forwards raw USB frames to the hub over authenticated WebSockets and relays any number of dongles (`WS2M_DONGLE=auto` detects them all).

**On the hub:** enable the WebSocket listener by setting `hub_ws_enabled: true` in `config.yaml` (or `WS2M_HUB_WS_ENABLED=true` in your hub `.env`). The hub also advertises itself via mDNS, which needs host networking: the example's bridge network keeps multicast inside Docker, so set `WS2M_HUB_URL` on the remote, and uncomment the hub's `ports` entry.

**On the remote machine:**
1. Copy [`examples/remote/docker-compose.yml.example`](examples/remote/docker-compose.yml.example) to `docker-compose.yml` and [`examples/remote/.env.example`](examples/remote/.env.example) to `.env` in the same directory.
2. `WS2M_HUB_URL` is optional if the hub and remote are on the same network segment (auto-discovered via mDNS). Set it explicitly when crossing VLANs or in Docker without host networking: `WS2M_HUB_URL=ws://192.168.1.10:8765`.
3. Start the remote: `docker compose up -d`
4. Adopt the remote: see [Adopting a Remote](#adopting-a-remote) below.

### Home Assistant App

WyzeSense2MQTT is available as a Home Assistant App for HAOS and Supervised installs via a dedicated app repository. The app auto-discovers the Mosquitto broker app so no MQTT configuration is needed in most cases.

[![Add to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fraetha%2Fhome-assistant-apps)

Or add the repository URL manually in **Settings → Apps → App Store → ⋮ → Repositories**:
```
https://github.com/raetha/home-assistant-apps
```

The app can also be the hub for [remotes](#remote-bridge): turn on its `hub_ws_enabled` option and open its port, as its documentation describes.

1. Plug the WHSB1 into a USB port on the Home Assistant machine.
2. Install and start the **Mosquitto broker** app, and accept the **MQTT** integration Home Assistant then offers under **Settings → Devices & services**.
3. Install **WS2M Hub**, leave its MQTT options blank, and start it. Its log should end with `WyzeSense2MQTT ready`.
4. Under **Settings → Devices & services → MQTT**, open the **WyzeSense Dongle** device and [pair your sensors](#pairing-a-sensor).

The app's **Documentation** tab covers every option and what to check if something doesn't work.

### Image tags and security updates

`latest` (the default) and the release's first two numbers, such as `4.1`, always point to a tested image with recent security fixes: each month the latest release is rebuilt with current system packages, and the tags move once it has passed the tests. Update with `docker compose pull && docker compose up -d`. A full version, such as `4.1.0`, stays exactly as released, and each rebuild also has a tag that never moves, such as `4.1.0.1`: set `IMAGE_TAG` in `.env` to one of those to stay on it or to go back. The Home Assistant app offers each rebuild as an update.

### Test builds

Each change that's ready for the next release is published as a test build: the images `ghcr.io/raetha/ws2m-hub:dev` and `ws2m-remote:dev`, or a fixed one such as `4.2.0-dev.1`. Set `IMAGE_TAG=dev` in `.env` and run `docker compose pull && docker compose up -d`; what's in it is under [Unreleased](https://github.com/raetha/wyzesense2mqtt/blob/dev/CHANGELOG.md). To go back, remove `IMAGE_TAG` and do the same. In Home Assistant, install the **WS2M Hub (devel)** app instead of WS2M Hub.

### Linux Systemd

For hub and remote installations without Docker, see [docs/linux-systemd-installation.md](docs/linux-systemd-installation.md). This method is not actively tested.

## Remote Bridge

The remote bridge lets the hub run on one machine (e.g. your Docker host or Home Assistant server) while USB dongles live on different machines (e.g. a Raspberry Pi in another room). The **remote** (`ws2m-remote` image) forwards raw HID frames to the hub over authenticated WebSockets. A single remote relays any number of dongles — it opens one connection per dongle, so each behaves exactly like an independently-connected dongle and one dongle's trouble never affects the others.

### How it works

1. The **hub** runs with `hub_ws_enabled: true`. The hub advertises itself via mDNS (`_ws2m._tcp.local.`) so remotes on the same network segment can connect without any explicit URL configuration.
2. The **remote** connects to the hub — automatically via mDNS, or explicitly via `WS2M_HUB_URL`. On first start it generates a stable UUID and attempts to adopt with the hub.
3. **Adoption** — press the **Enable remote pairing** button on the hub device in HA (or publish any payload to `<self_topic_root>/hub/<uuid>/remote_pair`). The hub enters pairing mode for `hub_remote_pairing_seconds` seconds; the `<self_topic_root>/hub/<uuid>/remote_pairing` state shows `active`. The next unauthenticated remote that connects receives a unique token, saved on both sides.
4. On subsequent connects the remote presents its token; the hub validates it. No further adoption steps are needed. A remote that found its hub via mDNS also saves the hub's ID: when it can't connect, it looks for that hub again, which may have a new address, and never uses another one. To pair it with another hub, delete `hub_token` and `hub_id` from its data directory. With `WS2M_HUB_URL` set, it only ever tries that address.
5. After a dropped connection, each dongle's relay replays the frames of the last 10 seconds (up to 500), so brief network disruptions do not lose sensor events. Adoption happens once per remote: the first dongle's connection obtains the token, and every dongle then shares it.

### Hub configuration

Enable and tune the WebSocket listener in your hub's `config.yaml` (or via ENV vars):

```yaml
hub_ws_enabled: true              # enable WebSocket listener for remote connections
hub_ws_port: 8765                 # WebSocket listener port (default 8765)
hub_remote_pairing_seconds: 60    # how long pairing mode stays active (default 60)
hub_ws_mdns: true                 # advertise via mDNS for auto-discovery (default true)
```

These settings are also on the hub device page in Home Assistant. A new port applies after a restart, the others right away. The hub device page also has a **Restart** button that performs a clean shutdown — publishing all devices offline, saving state, and disconnecting MQTT — before exiting so Docker or systemd restarts the process automatically.

### Adopting a remote

1. Start the remote container on the machine with the USB dongle.
2. In HA, go to the **WyzeSense2MQTT** device page and press **Enable remote pairing**. The pairing state sensor shows `active` for 60 seconds (or your configured duration).
3. The remote is adopted automatically: its token is saved on both sides. Future restarts reconnect without any further action.

### Remote environment variables

| Variable | Default | Description |
|---|---|---|
| `WS2M_HUB_URL` | *(auto)* | Hub WebSocket URL, e.g. `ws://192.168.1.10:8765`. Optional when hub and remote are on the same network and mDNS is available. |
| `WS2M_DONGLE` | `auto` | HID device path (`/dev/hidraw0`), a directory of device nodes (`/dev/ws2m-dongles` — see the udev example), or `auto` to detect all matching dongles. |
| `WS2M_DATA_DIR` | `/app/data` | Directory for persistent state (`remote_id`, `hub_token`, `hub_id`). |
| `WS2M_HUB_ID` | *(none)* | UUID of the hub to pair with when multiple hubs are discoverable via mDNS. |
| `WS2M_DISCOVERY_TIMEOUT` | `30` | mDNS discovery timeout in seconds. |
| `WS2M_LOG_LEVEL` | `INFO` | Log verbosity: `DEBUG`, `INFO`, `WARNING`, or `ERROR`. Also adjustable live from the remote device page in HA. |

### HA entities (remote)

Each adopted remote appears in HA as a **WyzeSense Remote `<UUID>`** device linked to the hub. The device shows as **available** (online) when the ws2m-remote service is connected to the hub, and **unavailable** (offline) when the WebSocket connection drops — this is the remote's connectivity indicator, mirroring how the hub device's availability tracks its MQTT connection. The remote device includes:
- **Health** — `healthy` / `degraded`, aggregated across the remote's dongles: degraded while any relayed dongle is lost, healthy once all have recovered.
- **Connected dongles** — count of WyzeSense dongles currently being relayed by this remote.
- **Dongle** — which dongles the remote uses, like `WS2M_DONGLE` above; applies after a restart of the remote.
- **Log level** — how much the remote logs; applies right away.
- **Restart** — performs a clean shutdown of the remote process (closes the HID connection, closes the WebSocket) and exits so Docker or systemd restarts it automatically. Use this to pick up config changes or recover from a degraded state without touching the machine the remote runs on.
- **Remove remote** — button that clears all MQTT topics for this remote and its entire dongle and sensor chain, and deletes the remote's token so it cannot reconnect without re-pairing. Use this after permanently decommissioning a remote so HA removes all related devices cleanly.
- **Cleanup disconnected dongles** — button that clears MQTT topics and data for dongles relayed by this remote that have failed or disconnected, leaving healthy dongles untouched. Use this when a remote's dongle was physically removed but the remote itself is still running.

Each dongle relayed by a remote appears as its own **WyzeSense Dongle `<MAC>`** device in HA — the same device type as locally-attached dongles — with the same entities: **Connectivity** and **Scan for sensor**.

Health is strictly scoped: the hub's health entity and container healthcheck reflect only the hub process and its local dongles, and a remote's health reflects only its own dongles. A remote going offline never shows the hub as unhealthy — the remote's device availability and health entities carry that state.

## Configuration Files
The gateway keeps its files in its data directory (`/app/data` in Docker, `WS2M_DATA_DIR` elsewhere). Two are yours to edit, and shown below: `config.yaml` and `sensors.yaml`. The others, such as `state.yaml`, are ws2m's own.

### config.yaml
This is the main configuration file. Aside from MQTT host, username, and password, the defaults should work for most people. A working configuration will be created automatically if ENV values are available for at least `mqtt_host`. So it does not need to be created in advance. ws2m makes it readable by its owner only, since it holds your MQTT password. An environment variable left empty counts as not set (except `WS2M_DONGLE`, where it means no local dongle). Use `log_level` to control verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`); default is `INFO`. Logs go to stdout and are captured by `docker logs` or `journalctl` automatically.
```yaml
mqtt_host: <host>
mqtt_port: 1883
mqtt_username: <user>
mqtt_password: <password>
mqtt_client_id: ws2m
mqtt_clean_session: false
mqtt_keepalive: 60
self_topic_root: ws2m
hass_topic_root: homeassistant
hass_discovery: true
dongle: auto
orphan_retention_days: 7
hub_ws_enabled: false
hub_ws_port: 8765
hub_remote_pairing_seconds: 60
hub_ws_mdns: true
log_level: INFO
```

| Key | Default | Notes |
|---|---|---|
| `mqtt_host` | *(required)* | MQTT broker hostname or IP, without `mqtt://`. TLS (`mqtts://`) isn't supported. |
| `mqtt_port` | `1883` | Broker port |
| `mqtt_username` / `mqtt_password` | *(none)* | Broker credentials |
| `mqtt_client_id` | `ws2m` | MQTT client identifier |
| `mqtt_clean_session` | `false` | Persist subscriptions across restarts |
| `mqtt_keepalive` | `60` | Broker keepalive in seconds |
| `self_topic_root` | `ws2m` | Topic prefix for all ws2m data topics. Change when running multiple instances on the same broker. |
| `hass_topic_root` | `homeassistant` | HA MQTT discovery prefix. Only change if you have set `mqtt: discovery_prefix` in HA's `configuration.yaml`. |
| `hass_discovery` | `true` | Publish HA MQTT discovery config. When false, ws2m clears all retained discovery config topics on startup. All `ws2m/` state and data topics continue to function normally — only the `homeassistant/` discovery payloads are suppressed. |
| `dongle` | `auto` | Dongle path. `auto` detects all connected dongles automatically; `/dev/hidrawN` pins to one specific device; a directory (e.g. `/dev/ws2m-dongles`) uses every device node inside it. |
| `orphan_retention_days` | `7` | Days an orphaned sensor's config is kept before automatic removal. Orphans show as unavailable and reactivate fully if they return within the window. `0` disables automatic removal. Also adjustable live from the hub device page in HA. |
| `hub_ws_enabled` | `false` | Enable the WebSocket listener to accept connections from `ws2m-remote` instances. Turning it off disconnects the remotes; they stay paired. |
| `hub_ws_port` | `8765` | WebSocket listener port for remote connections. |
| `hub_remote_pairing_seconds` | `60` | How long remote pairing mode remains active after pressing Enable remote pairing. |
| `hub_ws_mdns` | `true` | Advertise the hub via mDNS so remotes can auto-discover without `WS2M_HUB_URL`. |
| `log_level` | `INFO` | Log verbosity: `DEBUG`, `INFO`, `WARNING`, or `ERROR`. Also adjustable live from the hub device page in HA. |



### sensors.yaml
This file stores per-sensor configuration for every sensor known to the hub, across all dongles, at `<data>/sensors.yaml`. Sensor configuration is a property of the sensor itself: if a sensor is re-paired to a different dongle (local or remote), its name, class, and other settings follow it automatically — the runtime link to the owning dongle is tracked separately in `state.yaml` and transfers on the fly when events start arriving via the new dongle. Entries can be modified to set the sensor name, class, and invert_state as they will appear in Home Assistant. The `class` field maps to an HA binary_sensor device class (`opening`, `door`, `window`, `motion`, `moisture`, etc.). Availability timeouts are determined automatically by sensor type (8 h for V1, 4 h for V2, 24 h for chime) and are not user-configurable.

Many sensor settings can also be adjusted live from the Home Assistant device page without editing this file — changes are written back automatically.

Sensors added via the `scan` MQTT command will populate this file automatically with the correct `sensor_type` and `sw_version`. Sensors that were previously paired and auto-discovered will default to `class: opening` and will not have `sw_version` set. For v1 devices `sw_version` is typically `19`; for v2 devices it is typically `23`.

The **Keypad v2** supports an optional `pins` list for PIN validation. Without any, no PIN is valid. See [docs/keypad.md](docs/keypad.md) for full details.

The **Chime** supports optional `ring_id` (0–255, default 0), `volume` (1–9, default 5), and `repeat_count` (1–9, default 1) keys. These can also be adjusted live from the HA device page — changes are written back to this file automatically.

```yaml
'AAAAAAAA':
  name: Entry Door
  sensor_type: switchv2
  class: door
  invert_state: false
  sw_version: 23
'BBBBBBBB':
  name: Office Window
  sensor_type: switchv2
  class: window
  invert_state: false
  sw_version: 23
'CCCCCCCC':
  name: Kitchen Fridge
  sensor_type: switch
  class: opening
  invert_state: true      # contact reads closed when door is open — swap payloads
  sw_version: 19
'DDDDDDDD':
  name: Hallway Motion
  sensor_type: motionv2
  class: motion
  invert_state: false
  sw_version: 23
'EEEEEEEE':
  name: Basement Leak
  sensor_type: leak
  sw_version: 23
'KPADKPAD':
  name: Front Door Keypad
  sensor_type: keypad
  pins:
    - "1234"
    - "5678"
'CHIMEMAC':
  name: Front Door Chime
  sensor_type: chime
  ring_id: 0
  volume: 5
  repeat_count: 1
```

## Usage
### Pairing a Sensor
At this time only a single sensor can be properly paired at once. Please repeat the steps below for each sensor.

With multi-dongle support, scan is scoped to a specific dongle. If you only have one dongle the MAC is shown in the startup log.

1. Publish any message, such as `scan`, to the MQTT topic `<self_topic_root>/dongle/<dongle_mac>/scan` (e.g. `ws2m/dongle/AABBCCDD/scan`). This can be done via Home Assistant or any MQTT client. With HA discovery enabled, a **Scan for sensor** button appears on each dongle's device page.
2. Use the pin tool that came with your Wyze Sense sensors to press the reset switch on the side of the sensor. Hold until the red LED blinks.

### Removing a Sensor
Remove is also dongle-scoped — the sensor can only be removed from the dongle it is paired with.

1. Publish the sensor MAC address as the payload to `<self_topic_root>/dongle/<dongle_mac>/remove` (e.g. `ws2m/dongle/AABBCCDD/remove`). The payload should be the 8-character MAC, e.g. `AABBCCDD`. With HA discovery enabled, a **Remove sensor** button also appears on each sensor's device page.

### Reload Sensors
If you have modified a `sensors.yaml` while the gateway is running, you can trigger a reload of all dongles without restarting the service or Docker container.

1. Publish any message, such as `reload`, to `<self_topic_root>/hub/<uuid>/reload`. With HA discovery enabled, a **Reload config** button appears on the WyzeSense2MQTT device page in HA.

### Removing a Dongle
If a dongle is permanently removed (replaced, retired, or lost), its sensors' settings and HA entities stay for `orphan_retention_days`, or until you clean them up yourself. A restart or USB glitch doesn't remove anything.

**From Home Assistant:** A **Cleanup removed dongles** button appears on the WyzeSense2MQTT hub device page (under the **Configuration** entity category, not the default dashboard view). Pressing it compares the dongles recorded in the sensor registry against the currently-connected dongles. Any dongle that isn't connected to the hub itself any more has its retained MQTT discovery and status topics cleared and its sensors removed from the registry. A remote's dongles have a **Cleanup disconnected dongles** button of their own on the remote's device page. A companion **Cleanup orphaned sensors** button removes individual sensors that are no longer paired to any connected dongle. The **Paired sensors** and **Configured sensors** diagnostic entities on the hub device show when a gap exists worth cleaning up. All operations are idempotent — if nothing is stale they do nothing.

Cleanup also happens automatically in stages: an hourly sweep marks any sensor no longer paired to a connected dongle as orphaned. Nothing visible changes — its entities remain in HA showing unavailable, and its configuration is untouched, so a rebooting remote or a temporary outage costs nothing; if the sensor comes back, the marker clears and discovery is republished automatically. Only after a sensor has been continuously orphaned for `orphan_retention_days` (default 7) are its retained MQTT topics cleared and its registry entries removed. If a sensor is re-paired to a different dongle while both are connected, the stale pairing is also removed from the old dongle's NVRAM automatically, so the paired-sensor count stays honest.

> **Note:** Only press this button after a deliberate permanent removal. If a dongle is temporarily disconnected or experiencing a USB fault, wait until it is reconnected before using this button to avoid losing its sensor configuration.

For surgical single-dongle removal from the command line, see [CLI Tools](docs/cli-tools.md).

### CLI Tools

For situations requiring direct dongle access or surgical MQTT cleanup outside the normal service workflow — such as pairing sensors without the bridge running, diagnosing a dongle the bridge cannot open, or clearing orphaned HA discovery topics — see [docs/cli-tools.md](docs/cli-tools.md).

## Home Assistant
Home Assistant simply needs to be configured with the MQTT broker that the gateway publishes topics to. Once configured, the MQTT integration will automatically add a device for each sensor, along with entities for state, battery, and signal strength (plus temperature/humidity for climate and leak sensors). By default these entities will have a `device_class` of `opening` for contact sensors, `motion` for motion sensors, and `moisture` for leak sensors, and the device will be named `WyzeSense <MAC>`. The following settings are adjustable live from the HA sensor device page and are written back to `sensors.yaml` automatically:

- **Sensor name** — renames the HA device and updates discovery
- **Device class** — for contact sensors: `door`, `window`, `opening`, `garage_door`, `lock`; for motion sensors: `motion`, `occupancy`
- **Invert state** — swaps `payload_on`/`payload_off` in HA discovery, useful for sensors installed in a non-standard orientation (e.g. a contact sensor in a doorbell chime box)

These can also be set directly in `sensors.yaml` and applied via [Reload](#reload-sensors).

The **Keypad v2** (WSKP1) creates an `alarm_control_panel` entity, a `motion` binary sensor, and PIN management entities (`PIN count` sensor, `Arm PIN capture` button, `Clear all PINs` button). To add a PIN: press **Arm PIN capture** in HA, then enter the PIN on the physical keypad within 2 minutes — ws2m captures it and adds it to the configured list automatically. See [docs/keypad.md](docs/keypad.md) for how to connect it to your alarm.

The **Wyze Video Doorbell V1 Chime** (WCHIME1) creates a `button` entity to trigger playback and `number` entities for ring tone, volume, and repeat count. These settings are adjustable directly from the HA device page and are persisted to `sensors.yaml` automatically. It's a mains-powered accessory, so — unlike other sensor types — it does not get `battery`/`battery_voltage` diagnostic entities; it still gets signal strength and chip temperature.

Each sensor also has diagnostic entities that are disabled at first: signal strength, chip temperature, and **Last seen**, the time ws2m last heard from it. Enable them on the sensor's device page.

All entities become unavailable when ws2m stops, and a sensor's also when its dongle is lost or the sensor hasn't been heard from for hours (except **Last seen**, which then still says when that was). Without Home Assistant, `<self_topic_root>/hub/<uuid>/status` says `online` or `offline`; the broker sets it to `offline` if ws2m dies.

Discovery uses Home Assistant's device-based MQTT discovery format (one config topic per device, covering all of its entities). See [docs/ha-mqtt-compliance.md](docs/ha-mqtt-compliance.md) for the HA version this was last verified against and notes on the discovery schema and migrations.

### Attributes that go away in 5.0

Most entities of a sensor repeat its whole MQTT message as attributes. Home Assistant advises against attributes that keep changing, so 5.0 removes them. In automations, templates and dashboards, use these instead:

| Attribute | Use instead |
|---|---|
| `battery`, `battery_voltage`, `signal_strength`, `temperature`, `humidity`, `probe_state` | The entity of that name |
| `die_temp` | The **Chip temperature** entity |
| `timestamp` | The **Last seen** entity |
| `state`, `alarm_mode`, `motion` | The state of the contact, motion, leak or keypad entity |
| `name`, `model`, `sw_version`, `hw_version`, `ws2m_version` | The device's page |
| Anything else | An [MQTT sensor](https://www.home-assistant.io/integrations/sensor.mqtt/) of your own, with the topic `<self_topic_root>/sensor/<mac>` |

The message on `<self_topic_root>/sensor/<mac>` stays as it is.

## Compatible Hardware
### Wyze Branded
* Wyze Sense Bridge (WHSB1)
* Wyze Sense Bridge Sensors
    * Contact Sensor v1
    * Motion Sensor v1
* Wyze Sense Hub Sensors that also pair with the stock Wyze Sense Bridge firmware ([#52](https://github.com/raetha/wyzesense2mqtt/issues/52))
    * Entry Sensor v2 (WSES2)
    * Motion Sensor v2 (WSMS2)
* Wyze Sense Hub Sensors - Requires installing the Wyze Sense Hub firmware onto a Wyze Sense Bridge (unsupported)
    * Climate Sensor (WSCS1)
    * Leak Sensor (WSLS1)
    * Keypad v2 (WSKP1) — See [docs/keypad.md](docs/keypad.md) for setup with Home Assistant and Alarmo
    * Wyze Video Doorbell V1 Chime (WCHIME1) — Partial support; play command and ring tone, volume, and repeat controls are available via HA. Ring tone IDs are undocumented — see [docs/protocol.md](docs/protocol.md).

### Neos Smart Branded
* Neos Smart Bridge (N-LSP-US1)
* Neos Smart Sensors - Not tested, but theoretically compatible
    * Contact Sensor
    * Motion Sensor
    * Leak Sensor
