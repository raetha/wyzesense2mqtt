---
name: Bug report
about: Something doesn't work as it should
title: ''
labels: ''
assignees: ''

---

**What happens, and what did you expect?**

**How to reproduce it**

**Your setup**

- ws2m version (the first line of its log):
- How you run it (Docker, Home Assistant app, systemd):
- Dongle, and the sensors it's about:
- Is a remote involved?

**Log**

With `log_level: DEBUG`, around the time it happened. Check that your MQTT password isn't in it.

For a sensor that isn't handled correctly, a [capture](https://github.com/raetha/wyzesense2mqtt/blob/main/docs/contributing-hid-captures.md) helps most.
