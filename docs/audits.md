# Audits

Reviews of the hub, the remote, the images and CI. Repeat before a release and whenever the owner asks for a full review; record each one below, newest first.

## Checklist for a full review

1. **Open pull requests**, Dependabot's especially (`gh api "repos/raetha/wyzesense2mqtt/pulls?state=open"`; sessions have the REST API, not GraphQL). For each: read the diff; check its CI passed (`gh api repos/raetha/wyzesense2mqtt/commits/<sha>/check-runs`); for an Action, check the pinned commit is the tag it claims (`git ls-remote https://github.com/<owner>/<action> refs/tags/<tag>`); for a Python package or base image, its release notes. Squash-merge good ones into `dev` (`gh api -X PUT repos/raetha/wyzesense2mqtt/pulls/<n>/merge -f merge_method=squash`), never into `main`. Record any held back, and why.
2. **Security alerts.** Sessions can't read code scanning, Dependabot or secret scanning alerts (403): ask the owner for their titles, and run the checks here: CodeQL (the bundle from `github/codeql-action` releases; `codeql database create --build-mode=none` over a copy of the tracked files only, then `database analyze` with `python-security-and-quality` and `actions-security-and-quality`), and `pip-audit -r hub/requirements.txt -r remote/requirements.txt`.
3. **Tests:** `bash scripts/run_tests.sh` (ruff, pytest); the hardware tests with a dongle if one is available; `docker build` of both Dockerfiles and `scripts/test_image.sh` on each (CI does this on every push and pull request).
   For anything a unit test can't show, run the real hub and remote against the simulated dongle in `tests/`, with a real broker (`mosquitto`): events while pairing, a dropped remote connection, a broker restart, malformed packets, broken YAML files.
   **Performance:** start time and message count, a burst of events, idle CPU, idle messages and memory with 10 and 100 simulated sensors; compare with the figures below.
4. **The protocol and Home Assistant contract:** discovery payloads still match [docs/ha-mqtt-compliance.md](ha-mqtt-compliance.md); the apps' options still match what `hub/service.sh` reads.
5. **Security of the design:** what's exposed (the WebSocket listener, mDNS), what's validated (remote ids, tokens, replay sizes, MACs in topics), credential files' permissions, nothing secret in logs or in diagnostics people post publicly.
6. **Workflows:** top-level `contents: read`, write permissions only on the jobs that need them, actions pinned to commits, no `${{ }}` inside `run:` scripts, secrets only on pushes.
7. **Leftovers:** finished experiments, compatibility nobody needs, unused code, stale comments and docs, `docs/backlog.md` items that are done.
8. **Record it** below; a changelog line for anything users notice.

## 2026-12-22: full review

The whole project and raetha/home-assistant-apps, after 4.0.3, on Python 3.15. Method: the real hub and remote against a simulated dongle and a real broker, and every discovery payload through Home Assistant 2026.10.4.

1. **Pull requests and dependencies:** Python 3.15 (#115, #129) and PyYAML 6.0.5 (#131) taken together in #132. Every other pin is the latest release. No holds.
2. **Security:** `pip-audit` finds nothing; CodeQL ran in CI only (its bundle can't be downloaded in a session) and reported nothing new; alerts are the owner's to read. Token files are private from creation. TLS, non-root containers and MAC bytes in topics stay in the backlog.
3. **Correctness: the main result.** Remotes could not stay connected in any 4.0.x release: `_handle_connection` returned after the hand-off, and websockets closes the connection then. A test asserted that behaviour with mocks on both sides. Also fixed: a reconnected remote dongle stayed failed (and its sensors would have been orphaned), "Remove remote" cleared every sensor's topics, numeric passwords, class reset after 3.x, one bad packet or failing command ending a thread, pairing on the MQTT thread, new sensors not counted as paired, the healthcheck not looking at the file's age, the remote's systemd script. Each has a regression test (the health check in the image smoke test), except the systemd script, which was run by hand.
4. **Tests:** built half-initialised objects with `__new__`; they use the constructors now. `tests/simulated_dongle.py` and `test_end_to_end.py` added.
5. **Performance,** simulated sensors on a session machine: start 0.9 s with 10 sensors, 1.2 s with 100; 1.4 to 1.6 ms of CPU per event; idle CPU 0.1 %; 27 MiB at most. Idle messages: 0 (was 12 a minute).
6. **Quality bar** (Home Assistant's MQTT guidance): PIN count's category and the value templates fixed; entity names and availability fixed in 4.1.0, attributes in the backlog.
7. **Upstream:** Home Assistant to 2026.12.3 has no change to MQTT discovery. No protocol changes in HclX/WyzeSensePy, HclX/WyzeSenseUpdater or AK5nowman/WyzeSense since 4.0.0.
8. **Translations:** not applicable. MQTT discovery can't carry translated names, and the project has no other interface. (Leaving `name` out where a device class has one gets Home Assistant's own.)
9. **Documentation:** keypad topics and state byte, climate unit, systemd setup, health check and mDNS claims corrected; `CONTRIBUTING.md` and "Test builds" added.
10. **Leftovers:** the dongle picker's lookup of a folder layout that never shipped, stale comments, unused subscription bookkeeping.
11. **Design:** one `MqttGateway.subscribe` replaces 25 separate registrations, and covers reconnects and failing callbacks. Splitting `bridge.py` is proposed in the backlog.
12. **As users run it:** numeric and empty settings, `false` options in the app, broken YAML, no broker, 100 sensors. Not tried: real hardware, a real Supervisor.
13. **`repo-workflow`:** test builds only when the images change and numbered per version, `sync-dev` for release branches, workflow tests and `CONTRIBUTING.md` brought in line. Rulesets, merge settings and `dev`'s protection are as described.

**After the review,** the owner took its proposals into 4.1.0: hub availability with a last will, publishing again after a broker reconnect, entity names, reopening local dongles, and remotes for the Home Assistant app. Checked with the simulated dongles, a hub process killed with `kill -9`, a broker restarted without persistence, and Home Assistant 2026.10.4's MQTT integration (101 of 101 entities; all unavailable while the hub is, and back with it).

## 2026-11-02: move to the shared repository workflow

Not a full review: what was found while moving to `dev`/`main` with releases from the changelog.

- **Home Assistant apps couldn't run 4.x.** The WS2M Hub app asked Supervisor for the image tag `4.0.1`, but releases were only tagged `v4.0.1`; the devel app's `image:` held a `{version}` placeholder Supervisor can't fill, and its versions (`4.0.1-devel.<date>`) were never image tags. Even with an image, `hub/service.sh` read a `dongle` option the apps call `usb_dongle`, so the hub got an empty dongle setting and started with no local dongle. Fixed: release images are also tagged `X.Y.Z` and `X.Y`, test builds `X.Y.Z-dev.<run>`, the apps were corrected (raetha/home-assistant-apps), and (first) `service.sh` read either option name.
- **CI** replaced by one `build.yml` (checks on every push and pull request, test images from `dev`, releases from `main` when the version isn't tagged, sync-dev); actions pinned to commits; Dependabot now covers pip and the base images, into `dev`. `pytest` left the hub image's requirements for `requirements-dev.txt` (pinned, with ruff and pytest-cov).
- Stale: `.coveragerc` omitted a path from before the hub/remote split; `docs/cli-tools.md` used the pre-4.0 image name.
- Followed up the same day: the images' working directory is `/app` (the `-m cli.dongle_tool` examples ran from `/`), `docs/cli-tools.md` uses the current names, and the runtime requirements are pinned exactly. The apps' option was renamed to `dongle` (raetha/home-assistant-apps) and the `usb_dongle` fallback in `hub/service.sh` removed again.
