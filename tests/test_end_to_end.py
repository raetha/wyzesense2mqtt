"""
The real hub and remote together, with simulated dongles and no mocks between them.
"""

import importlib.util
import logging
import os
import pathlib
import socket
import threading
import time

import pytest
import yaml
from simulated_dongle import FakeBroker, SimulatedDongle

REPO = pathlib.Path(__file__).resolve().parent.parent


def wait_for(condition, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


@pytest.fixture()
def remote_module(monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "remote"))
    spec = importlib.util.spec_from_file_location("remote_under_test", REPO / "remote" / "remote.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_HEALTH_FILE", pathlib.Path(os.devnull + "-ws2m-test"))
    monkeypatch.setattr(module.Remote, "_health_loop", lambda self: self._stop.wait())
    return module


@pytest.fixture()
def start_hub(tmp_config_dir, monkeypatch):
    import bridge as bridge_module
    import config
    import dongle_protocol
    import mqtt

    broker = FakeBroker()
    monkeypatch.setattr(mqtt.mqtt, "Client", lambda *args, **kwargs: broker)
    monkeypatch.setattr(bridge_module, "_HEALTH_FILE", tmp_config_dir / "healthy")
    bridges = []

    def _start(dongles, sensors=None, **cfg):
        by_path = {f"/sim/{d.mac}": d for d in dongles}

        def _open(self, device):
            self._fd = by_path[device].open()
            os.set_blocking(self._fd, False)

        monkeypatch.setattr(bridge_module, "find_all_dongle_devices", lambda: list(by_path))
        monkeypatch.setattr(dongle_protocol.LocalTransport, "__init__", _open)
        pathlib.Path(config.config_path("config.yaml")).write_text(yaml.safe_dump({"mqtt_host": "broker"} | cfg))
        if sensors:
            pathlib.Path(config.config_path("sensors.yaml")).write_text(yaml.safe_dump(sensors))
        bridge = bridge_module.Bridge(logging.getLogger("test"))
        bridge.start()
        threading.Thread(target=bridge.run, daemon=True).start()
        bridges.append(bridge)
        return bridge, broker

    yield _start
    for bridge in bridges:
        bridge._restart_requested.set()
        wait_for(lambda b=bridge: all(w._stopped for w in b._workers), "the hub to stop")


@pytest.fixture()
def hub_with_remote(start_hub, remote_module, tmp_path, monkeypatch):
    """A hub with a dongle of its own, and a remote that has just been adopted."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    local, relayed = SimulatedDongle("LOCALDGL", ["LOCALSEN"]), SimulatedDongle("REMOTDGL", ["REMOTSEN"])
    bridge, broker = start_hub([local], hub_ws_enabled=True, hub_ws_port=port, hub_ws_mdns=False)
    wait_for(lambda: bridge._ws_listener._server, "the listener")
    broker.send(f"ws2m/hub/{bridge._hub_id}/remote_pair", "30")

    def _open(self):
        self._fd = relayed.open()
        self.dongle_ok = True

    monkeypatch.setattr(remote_module.DongleRelay, "_open_hid", _open)
    monkeypatch.setattr(remote_module, "find_all_dongle_devices", lambda: ["/sim/remote"])
    remote = remote_module.Remote(
        hub_url=f"ws://127.0.0.1:{port}",
        remote_id="test-remote",
        data_dir=tmp_path / "remote",
        reconnect_delay_initial=0.2,
        reconnect_delay_max=0.4,
    )
    thread = threading.Thread(target=remote.run, daemon=True)
    thread.start()
    wait_for(lambda: broker.last("ws2m/dongle/REMOTDGL/status") == "online", "the remote dongle")
    yield bridge, broker, local, relayed
    remote.stop()
    thread.join(timeout=5)


def remote_worker(bridge):
    return next(w for w in bridge._workers if w.dongle_mac == "REMOTDGL")


def test_remote_stays_connected_and_relays_events(hub_with_remote):
    bridge, broker, _local, relayed = hub_with_remote
    start = len(broker.messages)
    time.sleep(1)
    assert not broker.seen("ws2m/dongle/REMOTDGL/status", "offline", after=start)
    relayed.alarm("REMOTSEN", state=1)
    wait_for(lambda: broker.seen("ws2m/sensor/REMOTSEN", '"state": "open"', after=start), "the event")
    assert broker.last(f"ws2m/hub/{bridge._hub_id}/connected_remotes") == "1"


def test_remote_reconnects_and_its_sensors_are_not_orphaned(hub_with_remote):
    bridge, broker, _local, relayed = hub_with_remote
    worker = remote_worker(bridge)
    old = worker._transport
    old._ws.close()
    worker.check_health()
    relayed.alarm("REMOTSEN", state=1)  # arrives while disconnected, or is replayed
    wait_for(lambda: worker._transport is not old and worker._initialized, "the reconnect")

    assert bridge._workers.count(worker) == 1 and len(bridge._workers) == 2
    assert not worker.failed
    start = len(broker.messages)
    relayed.alarm("REMOTSEN", state=0)
    wait_for(lambda: broker.seen("ws2m/sensor/REMOTSEN", '"state": "closed"', after=start), "events after it")
    bridge._sweep_orphaned_sensors()
    assert "stale_since" not in bridge._registry.state["REMOTSEN"]


def test_removing_a_remote_leaves_local_sensors_alone(hub_with_remote):
    bridge, broker, local, relayed = hub_with_remote
    for dongle, mac in ((local, "LOCALSEN"), (relayed, "REMOTSEN")):
        dongle.alarm(mac)
        wait_for(lambda m=mac: broker.last(f"homeassistant/device/ws2m_sensor_{m}/config"), f"{mac} in HA")
    broker.send("ws2m/remote/test-remote/remove", "remove")
    assert broker.last("homeassistant/device/ws2m_sensor_REMOTSEN/config") == ""
    assert broker.last("homeassistant/device/ws2m_sensor_LOCALSEN/config")


@pytest.mark.parametrize(
    "disturb",
    [
        lambda dongle: dongle.alarm("LOCALSEN", state=7),
        lambda dongle: dongle.send(0x53, 0x19, b"\0" * 20),
        lambda dongle: dongle._device.send(b"\0" * 64),
        lambda dongle: dongle.alarm("\0" * 8),
    ],
    ids=["impossible state", "short packet", "empty report", "null MAC"],
)
def test_a_bad_packet_does_not_end_the_dongle(start_hub, disturb):
    dongle = SimulatedDongle("LOCALDGL", ["LOCALSEN"])
    bridge, broker = start_hub([dongle])
    disturb(dongle)
    start = len(broker.messages)
    dongle.alarm("LOCALSEN")
    wait_for(lambda: broker.seen("ws2m/sensor/LOCALSEN", '"state": "open"', after=start), "the next event", 1.5)
    bridge._workers[0].check_health()
    assert not bridge._workers[0].failed


def test_a_command_that_fails_does_not_end_mqtt(start_hub, tmp_config_dir):
    import config

    dongle = SimulatedDongle("LOCALDGL", ["LOCALSEN"])
    bridge, broker = start_hub([dongle], sensors={"LOCALSEN": {"name": "Door", "class": "door"}})
    broker.send("ws2m/dongle/LOCALDGL/remove", "not a MAC")
    broken = pathlib.Path(config.config_path("sensors.yaml"))
    broken.write_text("LOCALSEN:\n  name: [Door\n")
    broker.send(f"ws2m/hub/{bridge._hub_id}/reload", "reload")
    assert bridge._registry.sensors["LOCALSEN"]["name"] == "Door"
    assert broken.read_text() == "LOCALSEN:\n  name: [Door\n"


def test_pairing_does_not_hold_up_events_and_registers_the_sensor(start_hub):
    dongle = SimulatedDongle("LOCALDGL", ["LOCALSEN"])
    bridge, broker = start_hub([dongle])
    dongle.scan_result = ("NEWSENSR", 1)
    broker.send("ws2m/dongle/LOCALDGL/scan", "scan")
    start = len(broker.messages)
    dongle.alarm("LOCALSEN")
    wait_for(lambda: broker.seen("ws2m/sensor/LOCALSEN", '"state": "open"', after=start), "an event meanwhile", 1.5)
    counts = f"ws2m/hub/{bridge._hub_id}/paired_sensors"
    wait_for(lambda: broker.last(counts) == "2", "the new sensor to be counted")
    assert bridge._registry.owner_of("NEWSENSR") == "LOCALDGL"

    broker.send(f"ws2m/hub/{bridge._hub_id}/cleanup_orphaned_sensors", "cleanup")
    assert "NEWSENSR" in bridge._registry.sensors
    broker.send("ws2m/dongle/LOCALDGL/remove", "NEWSENSR")
    assert broker.last(counts) == "1"


def test_nothing_is_published_while_nothing_changes(start_hub):
    bridge, broker = start_hub([SimulatedDongle("LOCALDGL", [])])
    start = len(broker.messages)
    for _ in range(3):
        bridge._update_hub_health(bridge._workers)
    assert broker.messages[start:] == []
