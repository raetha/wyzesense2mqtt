"""
A simulated WyzeSense dongle and MQTT broker connection, for tests that run the real hub and remote.

SimulatedDongle answers the protocol's commands (docs/protocol.md) over a socket pair whose datagrams
stand in for HID reports.  FakeBroker replaces the paho client: it records what is published and
delivers commands to the callbacks the hub registered.
"""

import os
import socket
import struct
import threading
import time
from unittest.mock import MagicMock

from conftest import make_alarm_payload, make_keypad_payload

SYNC, ASYNC = 0x43, 0x53


def _packet(cmd_type: int, cmd_id: int, payload: bytes) -> bytes:
    data = struct.pack(">HBBB", 0x55AA, cmd_type, len(payload) + 3, cmd_id) + payload
    return data + struct.pack(">H", sum(data) & 0xFFFF)


class SimulatedDongle:
    def __init__(self, mac: str, sensors: list[str]):
        self.mac = mac
        self.sensors = list(sensors)
        self.path = f"/sim/{mac}"  # where the hub finds it; change it to plug it in elsewhere
        self.plugged = True
        self.scanning = False
        self.keypad_replies: list[bytes] = []
        self.scan_result: tuple[str, int] | None = None  # (mac, type) to pair when a scan starts
        self._host, self._device = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        threading.Thread(target=self._run, daemon=True).start()

    def open(self) -> int:
        """Return a file descriptor that reads and writes like the dongle's /dev/hidraw node."""
        return os.dup(self._host.fileno())

    def alarm(self, mac: str, **fields) -> None:
        fields.setdefault("timestamp_ms", int(time.time() * 1000))
        self.send(ASYNC, 0x19, make_alarm_payload(mac, **fields))

    def heartbeat(self, mac: str, **fields) -> None:
        self.alarm(mac, event=0xA1, **fields)

    def keypad(self, mac: str, **fields) -> None:
        self.send(ASYNC, 0x55, make_keypad_payload(mac, **fields))

    def send(self, cmd_type: int, cmd_id: int, payload: bytes = b"") -> None:
        packet = _packet(cmd_type, cmd_id, payload)
        self._device.send((bytes([len(packet)]) + packet).ljust(64, b"\0"))

    def _run(self) -> None:
        while data := self._device.recv(256):
            while len(data) >= 7:
                cmd_type, length, cmd_id = data[2], data[3], data[4]
                if (cmd_type, cmd_id) == (ASYNC, 0xFF):
                    data = data[7:]
                    continue
                payload, data = data[5 : length + 2], data[length + 4 :]
                self._answer(cmd_type, cmd_id, payload)

    def _answer(self, cmd_type: int, cmd_id: int, payload: bytes) -> None:
        if cmd_type == SYNC:
            self.send(SYNC, cmd_id + 1, {0x27: b"\x01", 0x02: b"E" * 16, 0x04: self.mac.encode()}[cmd_id])
        elif cmd_id == 0x16:
            self.send(ASYNC, 0x17, b"0.0.0.47 V1.8 Dongle UD3U")
        elif cmd_id == 0x14:
            self.send(ASYNC, 0x15)
        elif cmd_id == 0x2E:
            self.send(ASYNC, 0x2F, bytes([len(self.sensors)]))
        elif cmd_id == 0x30:
            for mac in self.sensors:
                self.send(ASYNC, 0x31, mac.encode("latin-1"))
        elif cmd_id == 0x25:
            mac = payload.decode("latin-1")
            if mac in self.sensors:
                self.sensors.remove(mac)
            self.send(ASYNC, 0x26, payload + b"\xff")
        elif cmd_id == 0x53:
            self.keypad_replies.append(payload)  # the real one doesn't answer either
        elif cmd_id == 0x1C:
            self.scanning = payload == b"\x01"
            self.send(ASYNC, 0x1D)
            if payload == b"\x01" and self.scan_result:
                mac, sensor_type = self.scan_result
                self.sensors.append(mac)
                self.send(ASYNC, 0x20, b"\xa3" + mac.encode() + bytes([sensor_type, 23]))
        elif cmd_id in (0x21, 0x23):
            self.send(ASYNC, cmd_id + 1, payload[:8])


class FakeBroker:
    """Stands in for paho's Client: connects at once and remembers every message."""

    def __init__(self):
        self.messages: list[tuple[str, str]] = []
        self.callbacks: dict = {}
        self.will: tuple[str, str] | None = None
        self.subscribed: set[str] = set()
        self.connected_flag = False

    def __getattr__(self, name):
        return lambda *args, **kwargs: None

    def loop_start(self) -> None:
        threading.Thread(target=self.on_connect, args=(self, None, None, 0, None), daemon=True).start()

    def will_set(self, topic, payload=None, qos=0, retain=False) -> None:
        self.will = (topic, payload)

    def subscribe(self, topic, qos=0) -> None:
        self.subscribed.update([topic] if isinstance(topic, str) else [t for t, _ in topic])

    def message_callback_add(self, topic, callback) -> None:
        self.callbacks[topic] = callback

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.messages.append((topic, payload or ""))
        return MagicMock(rc=0)

    def send(self, topic: str, payload: str) -> None:
        """Deliver a command, as if Home Assistant had published it."""
        assert topic in self.subscribed, f"the hub did not subscribe to {topic}"
        self.callbacks[topic](self, None, MagicMock(topic=topic, payload=payload.encode()))

    def last(self, topic: str) -> str | None:
        return next((p for t, p in reversed(self.messages) if t == topic), None)

    def seen(self, topic: str, text: str, after: int = 0) -> bool:
        return any(t == topic and text in p for t, p in self.messages[after:])
