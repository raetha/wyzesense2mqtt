#!/usr/bin/env python3
"""Measure the hub with simulated sensors: start time, CPU per event, idle CPU and messages, memory.

Usage: .venv/bin/python scripts/benchmark.py [sensors ...]      (default: 10 100)

Runs the real hub against tests/simulated_dongle.py, each size in a process of its own.  The figures
include the simulated dongle's and broker's own work.  docs/audits.md has earlier ones to compare with.
"""

import json
import logging
import os
import pathlib
import resource
import subprocess
import sys
import tempfile
import threading
import time

REPO = pathlib.Path(__file__).resolve().parent.parent
EVENTS = 1000
IDLE_SECONDS = 10


def _wait(condition) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        if time.monotonic() > deadline:
            sys.exit("timed out")
        time.sleep(0.005)


def measure(count: int) -> dict:
    sys.path[:0] = [str(REPO / folder) for folder in ("hub", "shared", "tests")]
    import config

    data_dir = tempfile.TemporaryDirectory()
    config.CONFIG_DIR = data_dir.name
    pathlib.Path(data_dir.name, "config.yaml").write_text("mqtt_host: broker\n")

    import bridge
    import dongle_protocol
    import mqtt
    from simulated_dongle import FakeBroker, SimulatedDongle

    macs = [f"S{i:07d}" for i in range(count)]
    dongle, broker = SimulatedDongle("DONGLE01", macs), FakeBroker()
    mqtt.mqtt.Client = lambda *args, **kwargs: broker
    bridge._HEALTH_FILE = pathlib.Path(data_dir.name, "healthy")
    bridge.find_all_dongle_devices = lambda: [dongle.path]

    def _open(self, device):
        self._fd = dongle.open()
        os.set_blocking(self._fd, False)

    def _write(self, data):
        while True:  # the socket pair fills up in a burst, which a real dongle's device doesn't
            try:
                return os.write(self._fd, data)
            except BlockingIOError:
                time.sleep(0.001)

    dongle_protocol.LocalTransport.__init__ = _open
    dongle_protocol.LocalTransport.write = _write
    logging.disable(logging.WARNING)

    started = time.perf_counter()
    hub = bridge.Bridge(logging.getLogger("benchmark"))
    hub.start()
    start_time = time.perf_counter() - started
    start_messages = len(broker.messages)
    threading.Thread(target=hub.run, daemon=True).start()
    for mac in macs:  # the first event of a sensor also publishes its discovery
        dongle.alarm(mac)
    _wait(lambda: sum(t == f"ws2m/sensor/{macs[-1]}" for t, _ in broker.messages[start_messages:]))

    topics = {f"ws2m/sensor/{mac}" for mac in macs}
    seen = len(broker.messages)
    cpu = time.process_time()
    for i in range(EVENTS):
        dongle.alarm(macs[i % count], state=i % 2)
    _wait(lambda: sum(t in topics for t, _ in broker.messages[seen:]) >= EVENTS)
    event_cpu = time.process_time() - cpu

    seen = len(broker.messages)
    cpu = time.process_time()
    time.sleep(IDLE_SECONDS)
    return {
        "sensors": count,
        "start (s)": round(start_time, 2),
        "messages at start": start_messages,
        "CPU per event (ms)": round(event_cpu / EVENTS * 1000, 2),
        "idle CPU (%)": round((time.process_time() - cpu) / IDLE_SECONDS * 100, 2),
        "idle messages": len(broker.messages) - seen,
        "peak memory (MiB)": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024),
    }


if __name__ == "__main__":
    if sys.argv[1:2] == ["--one"]:
        print(json.dumps(measure(int(sys.argv[2]))), flush=True)
        sys.exit()
    for size in sys.argv[1:] or ["10", "100"]:
        subprocess.run([sys.executable, __file__, "--one", size], check=True)
