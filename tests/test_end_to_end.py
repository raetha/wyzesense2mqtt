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
from unittest.mock import MagicMock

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
        def _open(self, device):
            self.dongle = next((d for d in dongles if d.plugged and d.path == device), None)
            if self.dongle is None:
                raise FileNotFoundError(2, "No such file or directory", device)
            self._fd = self.dongle.open()
            os.set_blocking(self._fd, False)

        def _read(self):
            if not self.dongle.plugged:
                raise OSError(19, "No such device")
            return real_read(self)

        real_read = dongle_protocol.LocalTransport.read
        monkeypatch.setattr(bridge_module, "find_all_dongle_devices", lambda: [d.path for d in dongles if d.plugged])
        monkeypatch.setattr(dongle_protocol.LocalTransport, "__init__", _open)
        monkeypatch.setattr(dongle_protocol.LocalTransport, "read", _read)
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


def test_remotes_stay_paired_while_the_listener_is_off(hub_with_remote):
    bridge, broker, _local, relayed = hub_with_remote
    relayed.alarm("REMOTSEN")
    wait_for(lambda: broker.last("homeassistant/device/ws2m_sensor_REMOTSEN/config"), "the sensor in HA")
    switch = f"ws2m/hub/{bridge._hub_id}/ws_enabled/set"

    broker.send(switch, "false")
    assert broker.last("ws2m/remote/test-remote/status") == "offline"
    assert broker.last("ws2m/dongle/REMOTDGL/status") == "offline"
    assert broker.last("ws2m/sensor/REMOTSEN/status") == "offline"
    assert broker.last("homeassistant/device/ws2m_sensor_REMOTSEN/config")

    bridge._remote_pairing_expires = 0  # so that only its token lets the remote back in
    start = len(broker.messages)
    broker.send(switch, "true")
    wait_for(lambda: broker.seen("ws2m/dongle/REMOTDGL/status", "online", after=start), "the remote dongle")
    wait_for(lambda: broker.last("ws2m/sensor/REMOTSEN/status") == "online", "its sensor")
    assert broker.last("ws2m/remote/test-remote/status") == "online"
    relayed.alarm("REMOTSEN", state=1)
    wait_for(lambda: broker.seen("ws2m/sensor/REMOTSEN", '"state": "open"', after=start), "events")


def test_a_paired_remote_that_is_away_can_be_removed(start_hub, tmp_config_dir):
    import config

    token = pathlib.Path(config.CONFIG_DIR, "remotes", "gone-remote", "token")
    token.parent.mkdir(parents=True)
    token.write_text("secret")
    _bridge, broker = start_hub([SimulatedDongle("LOCALDGL", [])])
    broker.send("ws2m/remote/gone-remote/remove", "remove")
    assert not token.exists()
    assert broker.last("homeassistant/device/ws2m_remote_gone-remote/config") == ""


def test_removing_a_remote_leaves_local_sensors_alone(hub_with_remote):
    bridge, broker, local, relayed = hub_with_remote
    for dongle, mac in ((local, "LOCALSEN"), (relayed, "REMOTSEN")):
        dongle.alarm(mac)
        wait_for(lambda m=mac: broker.last(f"homeassistant/device/ws2m_sensor_{m}/config"), f"{mac} in HA")
    broker.send("ws2m/remote/test-remote/remove", "remove")
    assert broker.last("homeassistant/device/ws2m_sensor_REMOTSEN/config") == ""
    left = {topic for topic, _ in broker.messages if "/dongle/REMOTDGL/" in topic or "/remote/test-remote/" in topic}
    assert not {topic for topic in left if broker.last(topic)}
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


def test_failed_pairing_ends_the_scan(start_hub, monkeypatch):
    """Otherwise the dongle goes on accepting any sensor put in pairing mode."""
    import dongle_protocol

    dongle = SimulatedDongle("LOCALDGL", [])
    _bridge, broker = start_hub([dongle])
    monkeypatch.setattr(dongle_protocol.Dongle, "_get_sensor_r1", MagicMock(side_effect=TimeoutError))
    dongle.scan_result = ("NEWSENSR", 0x01)
    broker.send("ws2m/dongle/LOCALDGL/scan", "scan")
    wait_for(lambda: dongle.scanning, "the scan")
    wait_for(lambda: not dongle.scanning, "the end of the scan")


def test_sensor_stays_online_when_the_dongle_clock_is_wrong(start_hub):
    dongle = SimulatedDongle("LOCALDGL", ["AAAAAAAA"])
    bridge, broker = start_hub([dongle])
    dongle.alarm("AAAAAAAA", state=1, timestamp_ms=5000)
    wait_for(lambda: broker.seen("ws2m/sensor/AAAAAAAA", '"state": "open"'), "the event")
    start = len(broker.messages)
    bridge._workers[0].check_sensor_availability()
    assert not broker.seen("ws2m/sensor/AAAAAAAA/status", "offline", after=start)


def test_keypad_works_end_to_end(start_hub):
    dongle = SimulatedDongle("LOCALDGL", ["KPADKPAD"])
    _bridge, broker = start_hub([dongle], sensors={"KPADKPAD": {"sensor_type": "keypad", "pins": [1234]}})

    dongle.keypad("KPADKPAD", sub_event=0x02, data=b"\x03\x00")
    wait_for(lambda: broker.seen("ws2m/sensor/KPADKPAD", '"alarm_mode": "armed_away"'), "the button")
    for digits, valid in ((b"\x01\x02\x03\x05", "false"), (b"\x01\x02\x03\x04", "true")):
        dongle.keypad("KPADKPAD", sub_event=0x08, data=digits)
        wait_for(lambda v=valid: f'"pin_valid": {v}' in (broker.last("ws2m/sensor/KPADKPAD/pin") or ""), "the PIN")

    broker.send("ws2m/sensor/KPADKPAD/clear_pins", "clear")
    dongle.keypad("KPADKPAD", sub_event=0x08, data=b"\x01\x02\x03\x04")
    wait_for(lambda: '"pin_valid": false' in broker.last("ws2m/sensor/KPADKPAD/pin"), "no PIN to be valid")

    broker.send("ws2m/sensor/KPADKPAD/set", "armed_night")
    wait_for(lambda: dongle.keypad_replies, "the answer to the keypad")
    assert dongle.keypad_replies == [b"KPADKPAD" + bytes.fromhex("E9 04 03 02 04 00")]


def test_pin_capture_ends_by_itself(start_hub, monkeypatch):
    import bridge as bridge_module

    dongle = SimulatedDongle("LOCALDGL", ["KPADKPAD"])
    bridge, broker = start_hub([dongle], sensors={"KPADKPAD": {"sensor_type": "keypad", "pins": None}})
    pins = lambda: bridge._registry.sensors["KPADKPAD"]["pins"]  # noqa: E731

    monkeypatch.setattr(bridge_module, "PIN_CAPTURE_SECONDS", 0)
    broker.send("ws2m/sensor/KPADKPAD/add_pin", "arm")
    dongle.keypad("KPADKPAD", sub_event=0x08, data=b"\x01\x02\x03\x04")
    wait_for(lambda: broker.last("ws2m/sensor/KPADKPAD/pin"), "the PIN")
    assert pins() == []

    monkeypatch.setattr(bridge_module, "PIN_CAPTURE_SECONDS", 120)
    broker.send("ws2m/sensor/KPADKPAD/add_pin", "arm")
    dongle.keypad("KPADKPAD", sub_event=0x08, data=b"\x01\x02\x03\x04")
    wait_for(lambda: pins() == ["1234"], "the PIN to be added")


def test_lost_dongle_can_be_cleaned_up(start_hub):
    dongle, other = SimulatedDongle("LOSTDNGL", ["AAAAAAAA"]), SimulatedDongle("LOCALDGL", ["BBBBBBBB"])
    bridge, broker = start_hub([dongle, other])
    dongle.plugged = False
    wait_for(lambda: any(w.failed or w.check_health() for w in bridge._workers), "the loss")
    broker.send(f"ws2m/hub/{bridge._hub_id}/cleanup_removed_dongles", "")
    wait_for(lambda: "AAAAAAAA" not in bridge._registry.sensors, "the clean-up")
    assert broker.last("homeassistant/device/ws2m_dongle_LOSTDNGL/config") == ""
    assert "BBBBBBBB" in bridge._registry.sensors and [w.dongle_mac for w in bridge._workers] == ["LOCALDGL"]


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


def test_a_dongle_that_comes_back_elsewhere_is_used_again(start_hub):
    """Unplugged and plugged in again: another /dev node, the same dongle."""
    dongle, other = SimulatedDongle("LOCALDGL", ["LOCALSEN"]), SimulatedDongle("OTHERDGL", ["OTHERSEN"])
    bridge, broker = start_hub([dongle, other])
    dongle.alarm("LOCALSEN")
    wait_for(lambda: broker.last("ws2m/sensor/LOCALSEN/status") == "online", "the sensor")

    dongle.plugged = False
    lost = next(w for w in bridge._workers if w.dongle_mac == "LOCALDGL")
    wait_for(lambda: lost.check_health() or lost.failed, "the hub to notice")
    assert broker.last("ws2m/dongle/LOCALDGL/status") == "offline"
    assert broker.last("ws2m/sensor/LOCALSEN/status") == "offline"
    bridge._open_missing_dongles(bridge._resolve_device_paths(quiet=True))
    assert lost in bridge._workers

    dongle.plugged, dongle.path = True, "/sim/elsewhere"
    bridge._open_missing_dongles(bridge._resolve_device_paths(quiet=True))
    assert sorted(w.dongle_mac for w in bridge._workers) == ["LOCALDGL", "OTHERDGL"]
    assert broker.last("ws2m/dongle/LOCALDGL/status") == "online"
    assert broker.last("ws2m/sensor/LOCALSEN/status") == "online", "without waiting for its next message"
    start = len(broker.messages)
    dongle.alarm("LOCALSEN", state=0)
    wait_for(lambda: broker.seen("ws2m/sensor/LOCALSEN", '"state": "closed"', after=start), "events again")
    broker.send("ws2m/dongle/LOCALDGL/remove", "LOCALSEN")
    assert dongle.sensors == [], "commands reach the dongle where it is now"


def test_a_dongle_that_cannot_be_opened_does_not_hold_up_the_others(start_hub, monkeypatch):
    stuck, working = SimulatedDongle("STUCKDGL", []), SimulatedDongle("LOCALDGL", ["LOCALSEN"])
    monkeypatch.setattr(stuck, "open", lambda: os.open("/dev/null", os.O_RDWR))  # takes commands, never answers
    bridge, broker = start_hub([stuck, working])
    assert [w.dongle_mac for w in bridge._workers] == ["LOCALDGL"]
    assert list(bridge._dongle_errors) == ["/sim/STUCKDGL"]
    assert broker.last(f"ws2m/hub/{bridge._hub_id}/health") == "healthy"


def test_a_hub_whose_only_dongle_cannot_be_opened_is_degraded(start_hub):
    bridge, broker = start_hub([], dongle="/sim/gone")
    assert broker.last(f"ws2m/hub/{bridge._hub_id}/health") == "degraded"


def test_everything_is_published_again_after_the_broker_lost_it(start_hub):
    dongle = SimulatedDongle("LOCALDGL", ["LOCALSEN"])
    bridge, broker = start_hub([dongle])
    dongle.alarm("LOCALSEN")
    config = "homeassistant/device/ws2m_sensor_LOCALSEN/config"
    wait_for(lambda: broker.last(config), "the sensor in HA")
    before = {topic for topic, payload in broker.messages if payload and topic != "ws2m/sensor/LOCALSEN"}

    broker.messages.clear()
    broker.loop_start()  # connects again
    wait_for(lambda: broker.last("ws2m/sensor/LOCALSEN/status") == "online", "the sensor again")
    wait_for(lambda: before <= {topic for topic, _ in broker.messages}, "the rest")


def test_pairing_shows_as_over_after_a_restart(start_hub):
    bridge, broker = start_hub([SimulatedDongle("LOCALDGL", [])])
    assert broker.last(f"ws2m/hub/{bridge._hub_id}/remote_pairing") == "inactive"


def test_the_broker_is_told_what_to_say_when_the_hub_dies(start_hub, tmp_config_dir):
    data = tmp_config_dir / "config"
    token = data / "remotes" / "old-remote" / "token"
    token.parent.mkdir(parents=True)
    token.write_text("secret")
    (data / "state.yaml").write_text(yaml.safe_dump({"SENSOR01": {"dongle": "GONE_DGL", "online": True}}))
    bridge, broker = start_hub([SimulatedDongle("LOCALDGL", ["LOCALSEN"])])
    status = f"ws2m/hub/{bridge._hub_id}/status"
    assert broker.will == (status, "offline")
    first = [topic for topic, _ in broker.messages].index(status)
    assert broker.messages[first][1] == "online"
    earlier = dict(broker.messages[:first])
    assert earlier["ws2m/dongle/GONE_DGL/status"] == earlier["ws2m/remote/old-remote/status"] == "offline"
    bridge._restart_requested.set()
    wait_for(lambda: broker.last(status) == "offline", "the hub to say goodbye")
