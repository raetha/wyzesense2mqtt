# Contributing

Bug reports, fixes and protocol findings are all welcome.

- **Issues:** include the ws2m version, how you run it (Docker, Home Assistant app, systemd) and the log with `log_level: DEBUG`. Remove your MQTT password if it's in there; PINs entered on a keypad are masked. For a sensor that isn't handled correctly, a capture helps most: see [docs/contributing-hid-captures.md](docs/contributing-hid-captures.md).
- **Pull requests** go against the `dev` branch.
- **Before opening one**, run `bash scripts/run_tests.sh` (lint and tests; it makes its own virtual environment). `tests/test_end_to_end.py` runs the real hub and remote against a simulated dongle, so most changes can be tested without hardware.
- **Add a line** under `## [Unreleased]` in [CHANGELOG.md](CHANGELOG.md) for anything users would notice, and update the documentation it affects.

CI also builds both images and starts them. The first time you contribute, GitHub waits for the maintainer to approve that run.

How the project is laid out, tested and released is in [docs/development.md](docs/development.md).
