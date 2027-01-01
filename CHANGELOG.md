# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [4.2.0] - 2027-01-01

Answers keypads as the Wyze Hub does, corrects missed door and window events, shows the right temperature for climate sensors that measure in °C, and lets remotes find their hub by themselves.

**On upgrade:** if your climate sensor showed a temperature that was far too low and you corrected it in Home Assistant, such as with a template, remove that correction.

### Added

- **A "Last seen" entity for each sensor** says when ws2m last heard from it, also once the sensor is offline. It's disabled at first: enable it on the sensor's device page. Without Home Assistant, the time is on `<self_topic_root>/sensor/<mac>/last_seen`.
- **Keypad: ws2m answers it as the Wyze Hub does.** The keypad is told the alarm's state when someone comes near or enters a PIN, asks for a PIN after Disarm, or when the alarm doesn't arm without one, and learns whether the PIN worked. For this, ws2m needs the alarm's state: update your automations to those in the [keypad guide](https://github.com/raetha/wyzesense2mqtt/blob/main/docs/keypad.md#using-it-with-an-alarm), where a PIN can now also arm. PINs still never leave ws2m. This is tested with a simulated keypad only: if you have a real one, please [tell us how it goes](https://github.com/raetha/wyzesense2mqtt/issues). Thanks to @HclX, who captured the Hub's answers.

### Deprecated

- **The attributes that repeat a sensor's whole message on each of its entities go away in 5.0.** Battery, signal strength, temperatures and the time of the last message each have an entity of their own, which your automations and templates should use instead. The MQTT message itself stays. [What replaces which attribute](https://github.com/raetha/wyzesense2mqtt/blob/main/README.md#attributes-that-go-away-in-50).

### Fixed

- **A missed opening or closing of a door or window corrects itself** with the contact sensor's next regular message, within hours, instead of staying wrong until it's next used. That message also gives the state after a restart of Home Assistant. In MQTT, it now has a `state` as well.
- **Climate sensors that measure in °C show the right temperature.** Some send °C and some °F, and ws2m took all of them for °F, so 21 °C was shown as 21 °F. It now tells them apart by the sensor's chip temperature. This hasn't been tried on a sensor: if yours shows a wrong temperature, please [tell us](https://github.com/raetha/wyzesense2mqtt/issues). Thanks to @HclX, whose captures show it.
- **Remote bridge: a remote finds its hub by itself.** The search never worked, so each remote needed `WS2M_HUB_URL`.
- **Remote bridge: a remote that found its hub by itself looks for it again when the hub's address changes.** It only accepts the hub it's paired with, and doesn't send its token to another one. The hub announces its new address within a minute. A remote with `WS2M_HUB_URL` set keeps to that address.
- **Remote bridge: a remote stops right away** when its container is stopped or updated, instead of being killed after 10 seconds.

## [4.1.1] - 2027-01-01

Reads the keypad's messages correctly, gives PINs, remotes and `config.yaml` safer defaults, and fixes sensors and dongles that were shown as offline without a reason.

**On upgrade:** if an automation uses a keypad's `pin_valid`, [add a PIN](https://github.com/raetha/wyzesense2mqtt/blob/main/docs/keypad.md#configuring-pins) first: no PIN is valid until you do.

### Changed

- **Keypad: no PIN is valid until you set one.** Without any PIN set, every PIN was reported as valid, so an automation that disarms on a valid PIN would have let anyone in.
- **Keypad: "Arm PIN capture" waits 2 minutes for a PIN.** It used to stay on, and added the next PIN anyone entered.
- **Remote bridge: turning off "WebSocket remote listener" only disconnects the remotes.** They're unavailable until it's on again, and then connect by themselves. Before, they were removed and had to be paired again. "Remove remote" still does that, now also for a remote that hasn't connected since the hub started.

### Fixed

- **Keypad: buttons, PINs and motion are recognised.** ws2m read a keypad's messages at the wrong places, so none of them did anything. They're now read as the Wyze Hub's were captured. This hasn't been tried on a keypad yet: if you have one, please [tell us how it goes](https://github.com/raetha/wyzesense2mqtt/issues). Thanks to @HclX, whose captures show how the Hub and its keypads talk, and to @drinfernoo.
- **Keypad: the alarm's state is sent to the keypad as the Wyze Hub does it,** also while arming, pending, or in night, vacation and custom modes. Each change also held up every other command for two seconds.
- **The [keypad guide](https://github.com/raetha/wyzesense2mqtt/blob/main/docs/keypad.md) has automations that work with Alarmo.** Its Alarmo settings were the wrong way round. PINs written without quotes in `sensors.yaml` work too.
- **Sensors no longer go offline right after a message** when the dongle's clock isn't set yet, or stay online for good when it's ahead.
- **A dongle isn't lost any more when a reply arrives in two parts.**
- **A pairing that fails partway ends pairing mode.** The dongle went on accepting any sensor put in pairing mode nearby.
- **Cleanup removed dongles works for a dongle that was unplugged while ws2m runs.** It did nothing until a restart.
- **Remote bridge: "Remove remote" leaves nothing behind on the MQTT broker.** The remote's dongles came back as offline messages, and its dongle and log level settings stayed.
- **Remote bridge: a dongle that's plugged in again keeps its device path,** which a container needs to find it. A remote without a dongle says so in one line.
- Remote pairing no longer shows as active after a restart of the hub during pairing.
- **`mqtt_tool` stops when it can't read `sensors.yaml`** instead of clearing every sensor and emptying the file, and says so when the broker refuses it or can't be reached. `dongle_tool raw` says so when a packet isn't valid.
- The log no longer repeats every 5 seconds that the broker is away.

### Security

- **Keypad PINs and remotes' tokens stay out of the log.** At log level DEBUG, which bug reports ask for, it had the digits of each PIN entered on a keypad, and most (not all) of each remote's token.
- **A new `config.yaml` is readable by its owner only.** An existing one stays as it is.
- **`config.yaml` keeps the permissions you gave it.** A setting changed from Home Assistant made it readable for everyone again, with the MQTT password in it.

### Internal

- `sync-dev` no longer overwrites something pushed to `dev` at the same moment.
- `scripts/benchmark.py` measures start time, CPU, messages and memory with simulated sensors.
- `tools/fuzz_keypad.py` is gone: it searched for the message the keypad guide now describes.
- Tests with keypad messages captured from a Wyze Hub, and end to end for the keypad, a failed pairing, a lost dongle's clean-up and a dongle with a wrong clock.

## [4.1.0] - 2026-12-22

Makes the remote bridge work, recovers by itself from USB and broker trouble, and fixes many ways ws2m could stop responding or lose a sensor's settings.

**On upgrade:** some entities get a new display name in Home Assistant (see Changed). Entity IDs stay as they are, so automations and dashboards keep working. If you use the example udev rule, take the [new version](https://github.com/raetha/wyzesense2mqtt/blob/main/examples/99-ws2m-dongles.rules.example), or a container loses sight of your only dongle when it's unplugged.

### Added

- **A dongle that is unplugged or has a USB fault is used again as soon as it's back,** also under another device path, without restarting ws2m. Its sensors are available again right away instead of after their next message. A dongle plugged in while ws2m runs is found as well, and one that can't be opened no longer keeps ws2m from starting with the others.
- **Everything shows as unavailable in Home Assistant when ws2m isn't running,** also after a crash or a power cut. Before, sensors kept their last state.
- **Devices come back by themselves after the MQTT broker lost its saved messages,** for example when it restarted without persistence. ws2m had to be restarted for that.
- **Home Assistant app: an option to accept remotes** (`hub_ws_enabled`). See the app's documentation for the port to open.

- **The log says which version is starting,** including the build number of a test build, for the hub and the remote. Home Assistant shows the same on the device pages.

### Changed

- **Entity names follow Home Assistant's conventions.** Battery, signal strength, temperature and humidity were all shown with just the device's name; they're now "Front Door Battery" and so on, in Home Assistant's language. The keypad's motion sensor and the Restart buttons are translated too, a dongle's "Connection state" is now "Connectivity", and the hub's "Hub Health" is "Health". Names you gave an entity yourself stay.
- An environment variable that is set but empty counts as not set, instead of replacing the default with nothing. An empty `WS2M_DONGLE` still means no local dongle.
- Messages are only sent when something changes: the hub's health was published again every 5 seconds, and piled up while the broker was away.
- The documentation is corrected throughout, notably the MQTT topics in the [keypad guide](https://github.com/raetha/wyzesense2mqtt/blob/main/docs/keypad.md), and explains [test builds](https://github.com/raetha/wyzesense2mqtt/blob/main/README.md#test-builds).

### Fixed

- **Remote bridge: remotes stay connected.** The hub closed each remote's connection right after setting it up, so a remote kept reconnecting and its sensors' events never reached Home Assistant. After a dropped connection a remote's dongle also stayed marked as failed, and its sensors would have been removed as orphans a week later.
- **Remote bridge: "Remove remote", and turning off the remote listener, no longer remove every other sensor from Home Assistant** until the next restart.
- **Remote bridge without Docker starts again:** its service script looked for the program where only the Docker image has it.
- **Remote bridge: a hub with host networking advertises an address remotes can reach** (on Debian it was the machine's own loopback address), and mDNS trouble or a port already in use is reported in the log instead of stopping the hub.
- **MQTT passwords, user names and client ids made only of digits work,** also with leading zeros. They were read as numbers, and the hub never connected.
- **Upgrading from 3.x keeps the class (door, window, ...) set in `sensors.yaml`.** It was reset to the default at each sensor's first message.
- **One malformed packet from a dongle no longer stops that dongle** until ws2m is restarted.
- **A command or reload that goes wrong no longer stops all later commands.** A `sensors.yaml` with a typo is reported and left alone, and the settings in use are kept; the same goes for `config.yaml` at startup.
- **Events arrive while pairing.** Pressing **Scan for sensor** held up every message for up to a minute.
- **A newly paired sensor counts as paired right away.** Until its first event, **Cleanup orphaned sensors** would have removed it. The paired sensors count now also follows pairing and removal.
- **Keypad: the PIN count appears in Home Assistant,** which had refused it. The alarm panel offers only the modes the keypad has.
- **Home Assistant's log stays quiet:** each heartbeat of each sensor caused template warnings there.
- **The container turns unhealthy when ws2m hangs,** as documented, and not only when its dongles fail.
- After a crash or power cut, sensors aren't shown as unavailable because of an old saved state: it's now saved every hour.
- Chip temperatures below 0 °C are shown correctly.
- **Sensors in `sensors.yaml` that no dongle has paired are cleaned up after `orphan_retention_days`,** as documented. They were reported as orphaned every hour and never removed.
- The log no longer counts every sensor once per dongle, and lists the sensors that were never heard from in one line.

### Security

- **The images contain the security fixes available when they're built:** the newest Alpine packages (including fixes for BusyBox and SQLite), and no pip, whose bundled setuptools has known vulnerabilities. Each build is scanned, and fails on a known vulnerability that has a fix.
- **Released images get security fixes between releases.** Each month the latest release is rebuilt with current system packages, and once it passes the tests, `latest` and `4.1` point to it and the Home Assistant app offers it as an update. `4.1.0` stays as released, and each rebuild keeps a tag of its own, such as `4.1.0.1`. The `dev` images are rebuilt too.
- Updated PyYAML to 6.0.5, which fixes a way to stall it with a crafted file (CVE-2026-142207).
- A remote's token file is private from the moment it's created.

### Internal

- The Docker images run Python 3.15 (was 3.13), and CI tests on it.
- End-to-end tests run the real hub and remote against a simulated dongle.
- The test suite also runs inside both built images.
- Test builds are published only when the images change, and are numbered per version.
- Tests check the workflows' permissions, pinned actions and gate job.
- Removed the `retrying` dependency.

## [4.0.3] - 2026-12-22

Fixes the Home Assistant app's automatic Mosquitto setup, and makes MQTT
connection problems visible in the log. Nothing to do on upgrade, unless you
pin a `vX.Y.Z` image tag (see below).

### Changed

- Release tags and Docker image tags no longer start with "v": this release is `4.0.3`, and its images are `ghcr.io/raetha/ws2m-hub:4.0.3` (and `4.0`, `latest`), with no `v4.0.3`. If you pin a `vX.Y.Z` image, switch to `X.Y.Z` (4.0.2 is published under both). Releases up to 4.0.2 keep their `v` tags.
- The README shows which Wyze device you need (the small USB bridge, WHSB1, not the Wyze Sense Hub) and how to get started in Home Assistant. Thanks to @felafel for the photo. ([#127](https://github.com/raetha/wyzesense2mqtt/issues/127))
- Entry Sensor v2 and Motion Sensor v2 are listed as working with the bridge's original firmware. Thanks to @catskul. ([#125](https://github.com/raetha/wyzesense2mqtt/issues/125))

### Fixed

- **Home Assistant app: the Mosquitto broker is found automatically again.** With the MQTT options left blank, as the app's documentation recommends, 4.0.x always stopped with "no Mosquitto broker app was found". If you filled in the broker's details to get around this, you can clear them again. Thanks to @catskul for finding the cause. ([#116](https://github.com/raetha/wyzesense2mqtt/issues/116))
- **A broker that can't be reached is now reported in the log**, with the reason, each time the hub retries. It used to wait silently, with nothing logged after "Connecting to MQTT broker".
- **`mqtt_host` accepts `mqtt://192.168.1.10` and `192.168.1.10:1883`** as well as a plain address; before, the hub never connected. A port given this way is used instead of `mqtt_port`. Addresses it can't use, such as `mqtts://`, stop it with a clear error.

### Internal

- Pull requests build both images for every platform and smoke-test them, and nothing is published unless that passes.
- Dependabot groups minor and patch updates into one pull request per ecosystem.
- Updated paho-mqtt to 2.2.0 and zeroconf to 0.154.1.
- The license names the copyright holder as Elias Hunt (raetha).

## [4.0.2] - 2026-11-02

Makes the Home Assistant apps usable with 4.x, and helps with old dongles
whose pairing table has a corrupt entry. Nothing to do on upgrade, except in
the Home Assistant app if you had set a specific dongle path (see below).

### Added

- **`dongle_tool reset`** unpairs every sensor from a dongle, including a
  corrupt pairing slot that `unpair` and `fix` can't reach. It shows what's
  paired first and only acts with `--yes`; the sensors then need pairing
  again. See [docs/cli-tools.md](https://github.com/raetha/wyzesense2mqtt/blob/main/docs/cli-tools.md#a-pairing-slot-that-cant-be-read).
  ([#110](https://github.com/raetha/wyzesense2mqtt/issues/110))

### Changed

- **Docker images are now also tagged without the leading `v`**: each release
  is published as `X.Y.Z` (for example `4.0.2`), `X.Y` (follows patch
  releases) and `latest`. The `vX.Y.Z` tags are still published, so existing
  pins keep working.
- **Test builds** (from the development branch, now called `dev`) are
  published as `dev` and `<version>-dev.<build>`. The old `devel` tag keeps
  receiving them for now.
- **The CLI tools run straight from the images** (their working directory is
  now `/app`): `docker run … --entrypoint python3 ghcr.io/raetha/ws2m-hub -m
  cli.dongle_tool …`, or `docker exec ws2m-hub python3 -m cli.mqtt_tool …`.
  [docs/cli-tools.md](https://github.com/raetha/wyzesense2mqtt/blob/main/docs/cli-tools.md) is updated for the current container
  and image names.
- **The images are built from exact dependency versions**, updated through
  reviewed pull requests rather than whatever was newest at build time.

### Fixed

- **A dongle with an unreadable pairing slot no longer hides its other
  sensors.** When an old dongle's sensor list stops short, the hub now uses
  the sensors it did receive instead of none, and no longer counts the
  dongle's sensors as unpaired (which could mark them orphaned). `list` and
  `fix` in `dongle_tool` show what they could read and point to `reset`.
  ([#110](https://github.com/raetha/wyzesense2mqtt/issues/110))
- **`dongle_tool unpair` says when a MAC wasn't paired**, instead of always
  reporting it removed.
- **Home Assistant app: the dongle setting works again.** The hub had stopped
  reading the app's `usb_dongle` option in 4.0.0 and started without a local
  dongle; the app's option is now called `dongle`, like everywhere else. If
  you had set a specific device path, set it again (the default, `auto`,
  needs nothing).

### Internal

- CI hardening: a single `CI passed` check gates releases, and no job keeps
  the workflow token on disk unless it pushes with git
  (`persist-credentials: false`).
- `dev` carries the expected next version from now on, so test builds are
  numbered as the release they lead to.
- Developer docs: file names under `docs/` are now lowercase (for example
  `docs/cli-tools.md`), and this changelog follows Keep a Changelog's
  section names and order throughout.

## [4.0.1] - 2026-07-29

Hardening for the remote bridge feature (the connection between a hub and a
remote dongle relay) introduced in 4.0.0, plus two chime fixes. Nothing here
requires any action on your part — everything takes effect automatically on
upgrade, including for remotes and chimes you already have set up.

### Fixed

- **The chime's "Play sound" button wasn't showing up in Home Assistant.**
  An invalid setting in its device configuration caused Home Assistant to
  reject the whole device, so the button and its other controls never
  appeared. (#107)
- **The chime no longer shows a battery.** It's a plug-in accessory with no
  battery, but was incorrectly getting battery entities in Home Assistant.
  Removed; signal strength and chip temperature are unaffected.

### Security

- **A remote's name is now checked before it's used.** Each remote relay has
  a name (`remote_id`) chosen during setup, which the hub used, unchecked,
  when saving that remote's credential file and building its MQTT topics.
  A deliberately crafted name could have caused the hub to write outside its
  intended data folder, or interfered with other MQTT topics. Names are now
  restricted to a safe set of characters, and anything else is rejected.
- **Fixed a theoretical timing weakness** in how the hub checks a remote's
  saved credential.
- **A misbehaving or malicious connection can no longer make the hub hang.**
  A remote reconnecting after a network hiccup can ask the hub to replay a
  backlog of missed events; that backlog size is now capped to a sane limit
  instead of being trusted blindly.
- **Credential files are now created readable only by the account running
  ws2m**, rather than inheriting more permissive default file permissions.
  Existing credential files (from anyone already on 4.x) are corrected
  automatically the next time the hub or remote starts — nothing to do.
- Re-adopting a remote that lost its saved credential (for example, after
  wiping its data volume) still works automatically, but the hub now logs a
  clear warning when this happens so it doesn't go unnoticed.

## [4.0.0] - 2026-07-16

### Added

- **Sensor fleet visibility** — the hub device gains **Paired sensors**
  (distinct sensors reported paired by currently-connected dongles) and
  **Configured sensors** (registry entries) diagnostic entities, plus a
  **Cleanup orphaned sensors** button that removes registry entries and
  retained topics for sensors no longer paired to any connected dongle. A gap
  between the two counts is the signal that something stale exists.
- **Staged orphan lifecycle** — an hourly sweep marks sensors that are no
  longer paired to any connected dongle (their entities simply show
  unavailable; config is untouched, and everything reactivates automatically
  if the sensor, dongle, or remote returns). Sensors orphaned continuously
  for longer than `orphan_retention_days` (default 7; 0 disables) have their
  retained topics cleared and registry entries removed automatically. The
  retention window is adjustable live via the **Orphan retention** number
  entity on the hub device (or `orphan_retention_days` in config).
- **Remote bridge** — a new `ws2m-remote` image runs on any machine with one
  or more USB WyzeSense dongles and forwards raw HID frames to the hub over
  authenticated WebSockets (one connection per dongle, so dongles are fully
  independent of each other). The hub runs the full sensor protocol; the
  remote is fully transparent. Each dongle supports hot-reconnect with its own
  replay buffer (10 s TTL, 500-frame ring buffer) so brief network disruptions
  do not drop sensor events.
  Remotes auto-discover the hub via mDNS (`_ws2m._tcp.local.`) when
  `WS2M_HUB_URL` is not set — useful for simple single-hub setups. Set
  `WS2M_HUB_URL` explicitly when crossing VLANs or in Docker without host
  networking. Enable remote connections on the hub with `hub_ws_enabled: true`
  in `config.yaml` or `WS2M_HUB_WS_ENABLED=true` in the environment; the HA
  hub device also exposes a **WebSocket remote listener** switch for toggling
  this at runtime. Activate pairing mode via the `ws2m/hub/<uuid>/remote_pair` button
  in HA to adopt new remotes — no pre-shared secret is required. Each remote
  appears in HA with `health` (healthy/degraded, aggregated across its
  dongles), `connected_dongles` (count of relayed dongles), a `Restart`
  button, a dongle selector and log level (both persisted on the remote and
  applied at startup; `WS2M_DONGLE`/`WS2M_LOG_LEVEL` env vars pin them), and a
  **Remove remote** button that clears all MQTT topics for the remote and its
  entire dongle and sensor chain.
  See `examples/hub/` and `examples/remote/` for compose and service file examples.
- **Multi-dongle support** — `dongle: auto` (the default) connects to all
  WyzeSense bridge dongles at startup, on the hub and on remotes alike. Each
  gets its own worker and dongle-scoped MQTT topics. Explicit paths (`/dev/hidrawN`)
  remain supported, and `dongle` may also be set to a directory (e.g.
  `/dev/ws2m-dongles`) to use every device node inside it — pairs with the
  example udev rule in `examples/99-ws2m-dongles.rules.example`, which collects
  all WyzeSense dongles into one folder that can be bind mounted into a
  container (see the compose examples for the matching `device_cgroup_rules`).
  Auto-detection prefers the canonical `/dev/hidrawN` node and returns exactly
  one path per physical dongle, so a dongle reachable via both its canonical
  node and a udev alias is never opened twice.
- **HA device hierarchy** — three-level device tree: `ws2m_hub_<uuid>` →
  `ws2m_dongle_<mac>` → `wyzesense_<mac>`, linked via `via_device` so HA shows
  the full chain. A stable hub UUID is generated on first run and persisted
  to `hub.yaml`.
- **Wyze Sense Keypad v2 (WSKP1)** — publishes arm/disarm mode, motion, and PIN
  events to MQTT. Creates an `alarm_control_panel` and `motion` binary sensor in
  HA. Supports PIN validation and pushes state back to the keypad display/LEDs
  via `CMD_SEND_KEYPAD_EVENT`. PIN codes are stored only in `sensors.yaml` and
  are never published to MQTT. See [docs/keypad.md](docs/keypad.md).
- **Wyze Video Doorbell V1 Chime (WCHIME1)** — play button and number entities
  for ring tone (0–255), volume (1–9), and repeat count (1–9). Values persist to
  `sensors.yaml`. Ring tone IDs are undocumented; see
  [docs/protocol.md](docs/protocol.md).
- **HA configuration entities** — sensor settings adjustable live from the HA
  device page: sensor name (text), device class (select), invert state (switch),
  and log level (select, hub device). Keypad adds arm PIN capture and clear
  PINs buttons plus a PIN count sensor. **Cleanup removed dongles** button on the
  hub device removes MQTT topics and data for dongles no longer connected (covers
  both local and remote-relayed dongles). **Cleanup disconnected dongles** button
  on each remote device clears topics and data for that remote's failed/disconnected
  dongles while leaving healthy ones untouched.
- **Home Assistant App** — available via
  [raetha/home-assistant-apps](https://github.com/raetha/home-assistant-apps).
  `service.sh` detects `/data/options.json` and loads config automatically,
  including Mosquitto broker auto-discovery via the Supervisor API.
- **Docker `HEALTHCHECK`** — both images write and periodically touch
  `/tmp/ws2m_healthy` while running. Health is strictly scoped to each
  container's own area: the hub flips unhealthy within ~90 s of a process hang
  or when every *local* dongle has failed (remote problems never degrade the
  hub — they surface on the remote and dongle devices in HA); the remote flips
  unhealthy when every dongle it relays is lost.
- **Test suite** — 590 unit, integration, and hardware tests covering all modules.
  Hardware smoke tests behind `pytest -m dongle`. Run with
  `bash scripts/run_tests.sh`.
- **`cli/mqtt_tool.py`** — MQTT maintenance CLI: `cleanup-discovery` finds
  orphaned HA discovery topics; `remove-dongle <mac>` decommissions a dongle
  and clears all its retained topics and data.
- **`docs/protocol.md`** — complete protocol specification including updated
  battery voltage encoding, die temperature field, corrected climate packet
  offsets, and all sensor type event layouts. Separate
  `docs/contributing_hid_captures.md` for the capture/contribution workflow.
- **Battery voltage sensor** — new `battery_voltage` entity (V) published
  alongside the existing battery percentage for all AON_BATMON-reporting
  sensors. Voltage is exact; percentage is a per-chemistry linear estimate.
- **Chip temperature sensor** — on-chip die temperature (°C) from
  `AON_BATMON:TEMP`, disabled by default, added to all alarm and heartbeat
  events as a diagnostic entity.
- **Probe availability gating** — leak sensor `probe_state` entity is only
  included in HA discovery when `probe_available=True` from the most recent
  event; re-published automatically if probe connectivity changes.
- **`dongle_tool fix` upgraded** — now fetches the actual paired sensor list
  from dongle NVRAM, identifies invalid MACs (all-zero, all-0xFF, non-printable
  ASCII), and surgically removes only those entries. Reports how many valid
  sensors were left untouched.
- **`tools/fuzz_keypad.py`** — systematic protocol fuzzer for contributors.

### Changed

#### Breaking changes

**Container image renamed and environment variables updated** — the hub image
is now `ghcr.io/<owner>/ws2m-hub` (was `ghcr.io/<owner>/wyzesense2mqtt`).
Updating to the new image requires editing your compose file; while there,
all environment variables must also be updated to use a `WS2M_` prefix
(e.g. `MQTT_HOST` → `WS2M_MQTT_HOST`). Unprefixed names are no longer
accepted. Updated compose and env file examples are in `examples/hub/`;
Dockerfiles are `docker/Dockerfile.hub` and `docker/Dockerfile.remote`.
The remote image is `ghcr.io/<owner>/ws2m-remote` (new — see Added).

**Data directory renamed** — the default data directory inside the container
has been renamed from `config/` to `data/` (`/app/config` → `/app/data`).
On first start, `service.sh` creates a symlink so existing mounts continue
to work. To migrate cleanly, update your volume mount to `/app/data` and
remove the symlink.

**Logging** — logs now go to stdout only (`docker logs` / `journalctl`).
`config/logging.yaml` and the `logs/` directory are no longer used; remove
the `VOL_LOGS` volume mount from your compose file.

**Default topic prefix and client ID** — `self_topic_root` and
`mqtt_client_id` now default to `ws2m` instead of `wyzesense2mqtt`. Installs
with these values set explicitly are unaffected. If your broker has ACL rules
or HA automations referencing `wyzesense2mqtt`, update them or pin the old
values in your config.

**Sensor data payload attributes** renamed: `wyzesense2mqtt_version` →
`ws2m_version`, `discovery_schema_version` → `ws2m_discovery_schema`. Update
any HA templates or automations that reference these attributes.

**Hub HA device identity** — the single `ws2m_bridge_<mac>` device is now
two devices: `ws2m_hub_<uuid>` (software) and `ws2m_dongle_<mac>`
(hardware). On first 4.0 startup the bridge clears all pre-4.0 retained
topics automatically (schema v1→v2). Delete the stale bridge device from HA's
device registry manually after upgrading.

**Scan and remove MQTT topics are now dongle-scoped** — `ws2m/scan` and
`ws2m/remove` are now `ws2m/dongle/<mac>/scan` and `ws2m/dongle/<mac>/remove`.

**Shared code moved to `shared/`** — `dongle_protocol.py` and the new
`device_discovery.py` are shared by the hub and the remote. Docker images and
release packages flatten `shared/` alongside the app code, so nothing changes
for Docker users; git-clone native installs must keep `shared/` next to
`hub/`/`remote/` (the entry points pick it up automatically).

**Python 3.12+ required.**

- **Global sensor registry** — `<data>/sensors.yaml` and `<data>/state.yaml`
  hold the whole sensor fleet across every dongle (local and remote); 3.1.0
  files load as-is. Sensor configuration (name, class, invert_state, PINs,
  chime settings) is a property of the sensor and follows it if it is
  re-paired to a different dongle; the owning dongle is recorded per entry in
  `state.yaml` and transfers automatically when events arrive via a different
  dongle (HA `via_device` updates on the fly). When ownership transfers and
  the old dongle is still connected, the stale pairing is deleted from the old
  dongle's NVRAM so only the active link exists anywhere. All registry writes
  are atomic and serialised, so concurrent updates from multiple dongles can
  never corrupt the files. Sensor state is never discarded for age —
  `last_seen` values are absolute timestamps, so the per-sensor-type
  availability timeouts (4 h / 8 h / 24 h) handle any length of downtime
  naturally.
- **Major package refactor** — `wyzesense2mqtt.py` (881-line monolith) replaced
  by a structured package: `config.py`, `sensors.py`, `mqtt.py`,
  `dongle_protocol.py` (renamed from `wyzesense.py`, fully snake_cased),
  `bridge.py`, and `cli/`. Old files removed.
- **MQTT topic restructure** — sensor topics moved to `ws2m/sensor/<mac>/`;
  dongle topics to `ws2m/dongle/<mac>/`; hub service topics to
  `ws2m/hub/<uuid>/` (UUID included for multi-hub support). Old flat-root
  sensor and dongle topics are cleared as retained on first 4.0 start.
- **HA MQTT discovery** upgraded to device-based format
  (`homeassistant/device/ws2m_sensor_<mac>/config` with `components`), supported
  since HA 2024.4. Adds `has_entity_name`, `origin`, `suggested_display_precision`,
  and versioned schema migration tracked in `migrations.yaml`.
- Sensor availability now includes both the sensor's own heartbeat topic and its
  dongle's status topic (`availability_mode: all`).
- Logging rationalised: routine events at `DEBUG`; component name in all log
  records (`ws2m.bridge`, `ws2m.mqtt`, etc.).
- Removed config keys `mqtt_qos`, `mqtt_retain`, `publish_sensor_name` — QoS
  and retain are now hardcoded per message type; silently stripped from
  `config.yaml` on first load.
- Per-sensor `timeout` override removed from `sensors.yaml`; timeouts are now
  type-driven (V1: 8 h, V2: 4 h, Chime: 24 h); silently stripped on first load.

#### Migration notes

Existing 3.1.0 `config.yaml`, `sensors.yaml`, and `state.yaml` files are
compatible — no manual changes required; sensors are claimed by their dongle
on first start. Removed config keys (`mqtt_qos`, `mqtt_retain`,
`publish_sensor_name`, per-sensor `timeout`) are silently stripped on first
load. `migrations.yaml` records `discovery_schema_version: 2` after the v1→v2
migration runs; subsequent starts skip the migration. Interim 4.0.0-devel
per-dongle `dongles/<mac>/` directories are merged into the flat registry
files automatically (originals kept at `dongles.migrated/`).

### Fixed

- **Climate signal strength offset corrected** — signal strength was read from
  byte offset 7 of the climate event data; the correct offset is 9. The field at
  offset 7 is an unknown reserved byte. All previous climate RSSI values were
  wrong.
- **Battery interpretation corrected** — the battery byte is `AON_BATMON:BAT >> 3`,
  not a percentage. Correct interpretation: `voltage_V = raw / 32.0`. The previous
  percentage approximation coincidentally produced plausible values for 3V sensors
  near full charge but was meaningless at low charge levels and for 1.5V sensors.
- **USB dongle disconnect** — an `OSError` from the HID read loop was previously
  swallowed silently, leaving the worker spinning indefinitely with no output.
  The error now propagates: the bridge logs it, publishes the dongle and all
  attached sensors offline, and saves state. Remaining healthy workers
  continue unaffected; the container is marked unhealthy only if every local
  dongle has failed.
- **`invert_state` re-implemented** — present in `sensors.yaml` since v1.1 but
  dropped from bridge logic in v3.1.0. Now applied correctly: swaps
  `payload_on`/`payload_off` in HA discovery for contact and motion sensors.
- Non-ASCII MAC bytes no longer crash event parsing; decoded via latin-1 with a
  warning.

## [3.1.0] - 2026-06-13

### Internal

- Migrated MQTT client to `paho-mqtt` v2 (`CallbackAPIVersion.VERSION2`),
  updating `on_connect`/`on_disconnect` callback signatures and pinning
  `requirements.txt` to `paho-mqtt >= 2, < 3` (#79).
- Removed the unguarded `MQTT_CLIENT.reconnect()` call in the main loop that
  could crash the bridge; automatic reconnection is now handled via
  `connect_async`, `reconnect_delay_set`, and `loop_start`.
- Bridge now publishes an "online" status on `on_connect`, including on
  reconnects after a dropped connection.
- Replaced `flake8` with `ruff` for linting across the codebase; CI
  enforces both `ruff check` and `ruff format --check`.
- Bumped GitHub Actions dependencies to latest major versions.
- Added automated release workflow: pushes a GitHub Release and versioned
  container images to ghcr.io and Docker Hub on `vX.Y.Z` tags.
- `devel_package.yml` now gates on successful CI before publishing
  the `:devel` image.
- Removed `codeql-analysis.yml`; CodeQL scanning enabled via GitHub's
  default setup in repository security settings.

[Unreleased]: https://github.com/raetha/wyzesense2mqtt/compare/4.2.0...dev
[4.2.0]: https://github.com/raetha/wyzesense2mqtt/compare/4.1.1...4.2.0
[4.1.1]: https://github.com/raetha/wyzesense2mqtt/compare/4.1.0...4.1.1
[4.1.0]: https://github.com/raetha/wyzesense2mqtt/compare/4.0.3...4.1.0
[4.0.3]: https://github.com/raetha/wyzesense2mqtt/compare/v4.0.2...4.0.3
[4.0.2]: https://github.com/raetha/wyzesense2mqtt/compare/v4.0.1...v4.0.2
[4.0.1]: https://github.com/raetha/wyzesense2mqtt/compare/v4.0.0...v4.0.1
[4.0.0]: https://github.com/raetha/wyzesense2mqtt/compare/v3.1.0...v4.0.0
[3.1.0]: https://github.com/raetha/wyzesense2mqtt/compare/v3.0.2...v3.1.0
