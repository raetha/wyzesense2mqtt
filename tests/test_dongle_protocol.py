"""
Tests for dongle_protocol.py — packet framing/parsing and sensor event parsing.

All tests are pure (no USB hardware required).  Byte payloads are constructed
synthetically using the same struct layouts as the production code.
"""

import logging
import os
import struct
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from conftest import (
    make_alarm_payload,
    make_climate_payload,
    make_leak_v2_payload,
    make_packet_bytes,
)

# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------


def test_bytes_to_hex_normal():
    from dongle_protocol import bytes_to_hex

    assert bytes_to_hex(b"\xaa\x55\x53") == "aa,55,53"


def test_bytes_to_hex_none():
    from dongle_protocol import bytes_to_hex

    assert bytes_to_hex(None) == "<None>"


def test_bytes_to_hex_empty():
    from dongle_protocol import bytes_to_hex

    assert bytes_to_hex(b"") == "<None>"


# ---------------------------------------------------------------------------
# Packet framing — factory methods produce parseable bytes
# ---------------------------------------------------------------------------


def _round_trip(pkt):
    """Serialise a Packet to bytes via send() then parse back with Packet.parse()."""
    import tempfile

    from dongle_protocol import Packet

    # Write to a temp file so we can use os.write / os.read
    with tempfile.TemporaryFile() as f:
        fd = f.fileno()
        pkt.send(fd)
        f.seek(0)
        raw = f.read()

    return Packet.parse(raw), raw


@pytest.mark.parametrize(
    "factory,kwargs",
    [
        ("get_version", {}),
        ("inquiry", {}),
        ("get_mac", {}),
        ("get_key", {}),
        ("enable_scan", {}),
        ("disable_scan", {}),
        ("get_sensor_count", {}),
        ("finish_auth", {}),
        ("del_all_sensors", {}),
    ],
)
def test_packet_round_trip_no_payload(factory, kwargs):
    from dongle_protocol import Packet

    original = getattr(Packet, factory)(**kwargs)
    parsed, _ = _round_trip(original)
    assert parsed is not None
    assert parsed.cmd == original.cmd


def test_packet_round_trip_get_enr():
    from dongle_protocol import Packet

    r = b"\x30" * 16
    pkt = Packet.get_enr(r)
    parsed, _ = _round_trip(pkt)
    assert parsed is not None
    assert parsed.payload == r


def test_packet_round_trip_get_sensor_list():
    from dongle_protocol import Packet

    pkt = Packet.get_sensor_list(5)
    parsed, _ = _round_trip(pkt)
    assert parsed is not None
    assert parsed.payload == b"\x05"


def test_packet_round_trip_del_sensor_ascii():
    from dongle_protocol import Packet

    pkt = Packet.del_sensor("AAAAAAAA")
    parsed, _ = _round_trip(pkt)
    assert parsed is not None
    assert parsed.payload == b"AAAAAAAA"


def test_packet_round_trip_play_chime():
    from dongle_protocol import Packet

    pkt = Packet.play_chime("AAAAAAAA", ring_id=3, repeat_count=2, volume=5)
    parsed, _ = _round_trip(pkt)
    assert parsed is not None
    assert parsed.payload == b"AAAAAAAA" + bytes([3, 2, 5])


def test_packet_play_chime_volume_clamped():
    """Volume is clamped to 1–9."""
    from dongle_protocol import Packet

    pkt_low = Packet.play_chime("AAAAAAAA", ring_id=1, repeat_count=1, volume=0)
    pkt_high = Packet.play_chime("AAAAAAAA", ring_id=1, repeat_count=1, volume=99)
    assert pkt_low.payload[-1] == 1
    assert pkt_high.payload[-1] == 9


def test_packet_length_property():
    from dongle_protocol import Packet

    pkt = Packet.del_sensor("AAAAAAAA")  # 8-byte payload
    # length = payload_len + 7
    assert pkt.length == 8 + 7


# ---------------------------------------------------------------------------
# Packet.parse error cases
# ---------------------------------------------------------------------------


def test_parse_too_short_raises_eoferror():
    from dongle_protocol import Packet

    with pytest.raises(EOFError):
        Packet.parse(b"\x55\xaa\x53")  # only 3 bytes


def test_parse_bad_magic_returns_none():
    from dongle_protocol import Packet

    result = Packet.parse(b"\xde\xad\x53\x02\x00\x00\x00")
    assert result is None


def test_parse_bad_checksum_returns_none():
    from dongle_protocol import Packet

    # Build a valid packet then corrupt the checksum
    data = make_packet_bytes(0x43, 0x27, b"")  # CMD_INQUIRY
    corrupted = data[:-2] + bytes([0xFF, 0xFF])
    result = Packet.parse(corrupted)
    assert result is None


def test_parse_truncated_raises_eoferror():
    from dongle_protocol import Packet

    data = make_packet_bytes(0x53, 0x2E, b"")  # CMD_GET_SENSOR_COUNT
    # Remove the last byte so the declared length doesn't match
    with pytest.raises(EOFError):
        Packet.parse(data[:-1])


def test_parse_valid_packet_succeeds():
    from dongle_protocol import Packet

    data = make_packet_bytes(0x43, 0x27, b"")  # CMD_INQUIRY
    pkt = Packet.parse(data)
    assert pkt is not None
    assert pkt.cmd == Packet.CMD_INQUIRY


# ---------------------------------------------------------------------------
# SensorEvent — v1 alarm parsing
# ---------------------------------------------------------------------------


def test_sensor_event_contact_open():
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(
        mac="AAAAAAAA",
        event=0xA2,  # EVENT_ALARM
        sensor_type=0x01,  # SENSOR_TYPE_SWITCH
        battery=80,
        state=1,  # open
        signal_strength=50,
        timestamp_ms=1_700_000_000_000,
    )
    ev = SensorEvent.from_packet(payload)

    assert ev.mac == "AAAAAAAA"
    assert ev.event == "alarm"
    assert ev.sensor_type == "switch"
    assert ev.state == "open"
    # raw=80, switch (CR1632 3V): voltage=80/32.0=2.5V; range 2.4–3.2V → ~13%
    assert ev.battery_voltage == pytest.approx(2.5, abs=0.001)
    assert ev.signal_strength == -50  # negated
    assert abs(ev.timestamp - 1_700_000_000.0) < 0.001


def test_sensor_event_contact_closed():
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(mac="AAAAAAAA", sensor_type=0x01, state=0)
    ev = SensorEvent.from_packet(payload)
    assert ev.state == "closed"


def test_sensor_event_motion_active():
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(mac="BBBBBBBB", sensor_type=0x02, state=1)
    ev = SensorEvent.from_packet(payload)
    assert ev.sensor_type == "motion"
    assert ev.state == "active"


def test_sensor_event_motion_inactive():
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(mac="BBBBBBBB", sensor_type=0x02, state=0)
    ev = SensorEvent.from_packet(payload)
    assert ev.state == "inactive"


def test_sensor_event_heartbeat():
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(
        mac="AAAAAAAA",
        event=0xA1,  # EVENT_HEARTBEAT
        sensor_type=0x01,
        battery=65,
        signal_strength=40,
    )
    ev = SensorEvent.from_packet(payload)
    assert ev.event == "status"
    # raw=65, switch (3V): voltage=65/32.0=2.03V; below v_min 2.4V → 0%
    assert ev.battery_voltage == pytest.approx(2.03125, abs=0.001)
    assert ev.signal_strength == -40


@pytest.mark.parametrize(
    ("sensor_type", "state", "expected"),
    [
        (0x01, 0, "closed"),
        (0x01, 1, "open"),
        (0x0E, 1, "open"),
        (0x0E, 7, None),
        (0x02, 1, None),  # the byte means something else for motion and leak sensors
        (0x0F, 1, None),
        (0x03, 1, None),
    ],
)
def test_heartbeat_state_is_only_used_for_contact_sensors(sensor_type, state, expected):
    from dongle_protocol import SensorEvent

    ev = SensorEvent.from_packet(make_alarm_payload(event=0xA1, sensor_type=sensor_type, state=state))
    assert ev.event == "status"
    assert getattr(ev, "state", None) == expected


def test_heartbeat_of_unknown_age_has_no_state():
    """The dongle's clock wasn't set yet, so a remote may be replaying an old one."""
    from dongle_protocol import SensorEvent

    ev = SensorEvent.from_packet(make_alarm_payload(event=0xA1, state=1, timestamp_ms=5000))
    assert not hasattr(ev, "state")
    assert SensorEvent.from_packet(make_alarm_payload(state=1, timestamp_ms=5000)).state == "open"


def test_sensor_event_v2_contact_open():
    """V2 contact sensor (switchv2) alarm."""
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(
        mac="CCCCCCCC",
        event=0xA2,
        sensor_type=0x0E,  # SENSOR_TYPE_SWITCH_V2
        battery=50,  # raw; doubled by SensorEvent.__init__ for V2 contact
        state=1,
        signal_strength=35,
    )
    ev = SensorEvent.from_packet(payload)
    assert ev.sensor_type == "switchv2"
    assert ev.state == "open"
    # raw=50, switchv2 (AAA 1.5V, doubled→100): voltage=100/32.0=3.125V; range 1.8–3.2V → ~95%
    assert ev.battery_voltage == pytest.approx(3.125, abs=0.001)


def test_sensor_event_v2_contact_battery_capped_at_100():
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(mac="CCCCCCCC", sensor_type=0x0E, battery=90)
    ev = SensorEvent.from_packet(payload)
    # raw=90, switchv2 doubles→180: voltage=180/32.0=5.625V (above typical max — pct capped by bridge)
    assert abs(ev.battery_voltage - 5.625) < 0.001


def test_sensor_event_motion_v2():
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(mac="DDDDDDDD", sensor_type=0x0F, state=1)
    ev = SensorEvent.from_packet(payload)
    assert ev.sensor_type == "motionv2"
    assert ev.state == "active"


# ---------------------------------------------------------------------------
# SensorEvent — v1 climate parsing
# ---------------------------------------------------------------------------


def test_sensor_event_climate():
    from dongle_protocol import SensorEvent

    payload = make_climate_payload(
        mac="CCCCCCCC",
        event=0xE8,
        sensor_type=0x07,  # SENSOR_TYPE_CLIMATE
        battery=90,
        temp_hi=22,
        temp_lo=50,
        humidity=55,
        signal_strength=60,
    )
    ev = SensorEvent.from_packet(payload)

    assert ev.mac == "CCCCCCCC"
    assert ev.event == "status"
    assert ev.sensor_type == "climate"
    assert ev.temperature == "72.50"  # °C beside a chip at 18 °C, given in °F
    assert ev.humidity == 55
    # raw=90, climate (CR2450 3V): voltage=90/32.0=2.8125V; range 2.4–3.2V → ~52%
    assert ev.battery_voltage == pytest.approx(2.8125, abs=0.001)
    assert ev.signal_strength == -60  # now correctly from offset 9


def test_sensor_event_climate_temp_decimal():
    from dongle_protocol import SensorEvent

    payload = make_climate_payload(temp_hi=18, temp_lo=75)
    ev = SensorEvent.from_packet(payload)
    assert ev.temperature == "65.75"


@pytest.mark.parametrize(
    ("die_temp", "reading", "fahrenheit"),
    [
        # °C: captured by HclX/wyzesense2mqtt-rs
        (21, (21, 46), "70.63"),
        (24, (24, 6), "75.31"),
        (24, (25, 9), "77.16"),
        (24, (25, 60), "78.08"),
        # °F: the reading of #85, which came without the chip temperature
        (29, (85, 45), "85.45"),
        (21, (70, 0), "70.00"),
        (0, (32, 0), "32.00"),
        (-15, (5, 0), "5.00"),
        # the chip is some degrees off, and the units still can't be confused
        (28, (21, 0), "69.80"),
        (28, (70, 0), "70.00"),
        (8, (0, 50), "32.90"),
        (45, (104, 0), "104.00"),
    ],
)
def test_climate_unit_is_told_by_the_chip_temperature(die_temp, reading, fahrenheit):
    from dongle_protocol import SensorEvent

    payload = make_climate_payload(die_temp=die_temp & 0xFF, temp_hi=reading[0], temp_lo=reading[1])
    assert SensorEvent.from_packet(payload).temperature == fahrenheit


def test_leak_sensor_temperature_stays_in_celsius():
    from dongle_protocol import SensorEvent

    payload = make_climate_payload(sensor_type=0x03, die_temp=22, temp_hi=22, temp_lo=50)
    assert SensorEvent.from_packet(payload).temperature == "22.50"


# ---------------------------------------------------------------------------
# SensorEvent — v2 leak parsing
# ---------------------------------------------------------------------------


def test_sensor_event_leak_dry():
    from dongle_protocol import SensorEvent

    payload = make_leak_v2_payload(
        mac="DDDDDDDD",
        event=0xEA,
        sensor_type=0x03,
        battery=75,
        state=0,  # dry
        probe_state=0,
        probe_available=1,
        signal_strength=45,
    )
    ev = SensorEvent.from_packet_v2(payload)

    assert ev.mac == "DDDDDDDD"
    assert ev.event == "alarm"
    assert ev.sensor_type == "leak"
    assert ev.state == "dry"
    assert ev.probe_state == "dry"
    assert ev.probe_available is True
    # raw=75, leak (CR2450 3V): voltage=75/32.0=2.34375V; below v_min 2.4V → 0%
    assert ev.battery_voltage == pytest.approx(2.34375, abs=0.001)
    assert ev.signal_strength == -45


def test_sensor_event_leak_wet():
    from dongle_protocol import SensorEvent

    payload = make_leak_v2_payload(state=1, probe_state=1)
    ev = SensorEvent.from_packet_v2(payload)
    assert ev.state == "wet"
    assert ev.probe_state == "wet"


def test_sensor_event_leak_probe_not_available():
    from dongle_protocol import SensorEvent

    payload = make_leak_v2_payload(probe_available=0)
    ev = SensorEvent.from_packet_v2(payload)
    assert ev.probe_available is False


# ---------------------------------------------------------------------------
# SensorEvent — unknown event type falls back gracefully
# ---------------------------------------------------------------------------


def test_sensor_event_unknown_type_does_not_raise():
    from dongle_protocol import SensorEvent

    # Use a valid alarm payload layout but with an unknown sensor_type byte
    payload = make_alarm_payload(mac="AAAAAAAA", event=0xA2, sensor_type=0xFF)
    ev = SensorEvent.from_packet(payload)
    # Should not raise; produces an "unknown:A2" event with raw field
    assert "unknown" in ev.event
    assert hasattr(ev, "raw")


def test_sensor_event_unknown_event_byte():
    from dongle_protocol import SensorEvent

    # Build a packet with an event byte not in the known set (0xA1/0xA2/0xE8)
    payload = make_alarm_payload(mac="AAAAAAAA", event=0xBB, sensor_type=0x01)
    ev = SensorEvent.from_packet(payload)
    assert "unknown" in ev.event


# ---------------------------------------------------------------------------
# Packet factory methods not yet covered
# ---------------------------------------------------------------------------


def test_packet_get_sensor_r1():
    from dongle_protocol import Packet

    r1 = b"Ok5HPNQ4lf77u754"
    pkt = Packet.get_sensor_r1("AAAAAAAA", r1)
    assert isinstance(pkt, Packet)
    assert pkt.payload == b"AAAAAAAA" + r1


def test_packet_verify_sensor():
    from dongle_protocol import Packet

    pkt = Packet.verify_sensor("AAAAAAAA")
    assert isinstance(pkt, Packet)
    assert pkt.payload[:8] == b"AAAAAAAA"


def test_packet_sync_time_ack():
    from dongle_protocol import Packet

    pkt = Packet.sync_time_ack()
    assert isinstance(pkt, Packet)
    assert len(pkt.payload) == 8  # struct.pack(">Q", ...)


def test_packet_async_ack():
    from dongle_protocol import Packet

    pkt = Packet.async_ack(Packet.CMD_GET_DONGLE_VERSION)
    assert pkt.cmd == Packet.ASYNC_ACK
    # payload is an int for ACK packets
    assert isinstance(pkt.payload, int)


def test_packet_str_ack():
    from dongle_protocol import Packet

    pkt = Packet.async_ack(Packet.CMD_GET_DONGLE_VERSION)
    s = str(pkt)
    assert "ACK" in s


def test_packet_str_normal():
    from dongle_protocol import Packet

    pkt = Packet.get_sensor_count()
    s = str(pkt)
    assert "Cmd=" in s
    assert "Payload=" in s


def test_packet_del_sensor_bytes_variant():
    from dongle_protocol import Packet

    mac_bytes = b"AAAAAAAA"
    pkt = Packet.del_sensor(mac_bytes)
    assert pkt.payload == mac_bytes


# ---------------------------------------------------------------------------
# Packet.parse — ASYNC_ACK path
# ---------------------------------------------------------------------------


def test_parse_async_ack_packet():
    """Verify that an ASYNC_ACK packet round-trips through parse correctly."""
    from dongle_protocol import _TYPE_ASYNC, Packet, _checksum

    # Build a valid ASYNC_ACK frame manually
    # Header: AA 55 | cmd_type=53 | b2=FF | cmd_id=FF | checksum
    cmd_type = _TYPE_ASYNC
    cmd_id_ack = 0xFF
    b2 = Packet.CMD_GET_DONGLE_VERSION & 0xFF  # inner cmd byte

    pkt_bytes = struct.pack(">HB", 0xAA55, cmd_type)
    pkt_bytes += struct.pack("BB", b2, cmd_id_ack)
    pkt_bytes += struct.pack(">H", 0)  # placeholder checksum
    # Recompute checksum
    cs = _checksum(pkt_bytes[:-2])
    pkt_bytes = pkt_bytes[:-2] + struct.pack(">H", cs)

    parsed = Packet.parse(pkt_bytes)
    assert parsed is not None
    assert parsed.cmd == Packet.ASYNC_ACK
    # One that arrives in two reports must be waited for, not end the dongle's thread.
    with pytest.raises(EOFError):
        Packet.parse(pkt_bytes[:6])


# ---------------------------------------------------------------------------
# SensorEvent.__str__
# ---------------------------------------------------------------------------


def test_sensor_event_str_contains_key_fields():
    from dongle_protocol import SensorEvent

    ev = SensorEvent("alarm", "AAAAAAAA", 1700000000.0, sensor_type="switch", state="open", battery=80)
    s = str(ev)
    assert "alarm" in s
    assert "AAAAAAAA" in s
    assert "open" in s
    assert "battery" in s


# ---------------------------------------------------------------------------
# Non-ASCII MAC decode paths
# ---------------------------------------------------------------------------


def test_sensor_event_non_ascii_mac_in_alarm():
    """Non-ASCII MAC bytes in a v1 packet are decoded via latin-1 rather than
    raising UnicodeDecodeError.  The dongle should never produce such MACs in
    normal operation, but the bridge should not crash if it encounters one.
    """
    from dongle_protocol import SensorEvent

    mac_bytes = b"\x80\x81\x82\x83\x84\x85\x86\x87"
    timestamp_ms = 1_700_000_000_000
    header = struct.pack(">QB8sB", timestamp_ms, 0xA2, mac_bytes, 0x01)
    body = struct.pack(">BBBBBHB", 0, 50, 0, 0, 0, 1, 30)
    payload = header + body

    # Should not raise; MAC is decoded as latin-1 and falls through to _parse_unknown
    ev = SensorEvent.from_packet(payload)
    assert ev.mac == mac_bytes.decode("latin-1")


# ---------------------------------------------------------------------------
# Keypad events
# ---------------------------------------------------------------------------

# What follows the 10-byte header in packets captured between a Wyze Hub and its keypads
KEYPAD_CAPTURES = {
    "disarm": "08 17 87 00 02 01 00 8B 7A 13",
    "panic": "08 17 89 00 02 04 00 8B 8C 14",
    "pin_start": "07 17 8C 00 06 FF 8B 7B 13",
    "pin_1234": "0A 17 89 00 08 01 02 03 04 8B 7C 14",
    "motion": "08 11 92 00 0A 01 00 A1 2C 38",
}


def _captured_keypad_event(name: str):
    from dongle_protocol import SensorEvent

    return SensorEvent.from_packet_v2(b"\xeaKPADKPAD\x05" + bytes.fromhex(KEYPAD_CAPTURES[name]))


@pytest.mark.parametrize(
    ("capture", "event", "battery", "signal", "fields"),
    [
        ("disarm", "keypad_mode", 87, -19, {"alarm_mode": "disarmed"}),
        ("panic", "keypad_mode", 88, -20, {"alarm_mode": "triggered"}),
        ("pin_start", "keypad_pin_start", 90, -19, {}),
        ("pin_1234", "keypad_pin_confirm", 88, -20, {"pin": "1234"}),
        ("motion", "keypad_motion", 94, -56, {"motion": "active"}),
    ],
)
def test_captured_keypad_events(capture, event, battery, signal, fields):
    ev = _captured_keypad_event(capture)
    assert (ev.event, ev.sensor_type, ev.battery, ev.signal_strength) == (event, "keypad", battery, signal)
    assert ev.battery_voltage is None  # a scale of its own, not a voltage
    assert {name: getattr(ev, name) for name in fields} == fields


@pytest.mark.parametrize(
    ("sub_event", "data", "field", "value"),
    [
        (0x02, b"\x02\x00", "alarm_mode", "armed_home"),
        (0x02, b"\x03\x00", "alarm_mode", "armed_away"),
        (0x02, b"\x00\x00", "alarm_mode", "unknown"),
        (0x02, b"\xff\x00", "alarm_mode", "unknown:FF"),
        (0x0A, b"\x00\x00", "motion", "inactive"),
        (0x08, b"", "pin", ""),
        (0x08, bytes([0, 9, 0, 9, 0, 9, 0, 9]), "pin", "09090909"),
        (0x0C, b"\x01\x00", "alarm_raw", 0x01),
    ],
)
def test_keypad_event_fields(sub_event, data, field, value):
    from conftest import make_keypad_payload
    from dongle_protocol import SensorEvent

    assert getattr(SensorEvent.from_packet_v2(make_keypad_payload(sub_event=sub_event, data=data)), field) == value


@pytest.mark.parametrize(
    "data", ["", "08", "08 17 87 00 02 01", "FF 17 87 00 02 01 00 8B 7A 13", "08 17 87 00 FF 01 00 8B 7A 13"]
)
def test_keypad_event_that_makes_no_sense_is_unknown(data):
    from dongle_protocol import SensorEvent

    ev = SensorEvent.from_packet_v2(b"\xeaKPADKPAD\x05" + bytes.fromhex(data))
    assert ev.event.startswith("unknown:")


def test_keypad_pin_never_reaches_the_log(caplog):
    """People post DEBUG logs in bug reports."""
    from dongle_protocol import Dongle, Packet

    pin_packet = Packet(Packet.NOTIFY_SENSOR_ALARM2, b"\xeaKPADKPAD\x05" + bytes.fromhex(KEYPAD_CAPTURES["pin_1234"]))
    data = b"\x55\xaa" + pin_packet.to_bytes()[2:-2]
    report = data + struct.pack(">H", sum(data))
    dongle = Dongle.__new__(Dongle)
    dongle._transport = MagicMock()
    dongle._exit_event = threading.Event()
    dongle._lock = threading.Lock()
    dongle._last_exception = None
    events = []

    def _event(_dongle, event):
        events.append(event)
        logging.getLogger("ws2m.dongle").debug("event %s", event)
        dongle._exit_event.set()

    dongle._event_handler = _event
    dongle._handlers = {Packet.NOTIFY_SENSOR_ALARM2: dongle._on_sensor_alarm2}
    # In two halves, so that the packet is also logged before it is whole
    dongle._transport.read.side_effect = [b"\x16" + report[:22], bytes([len(report) - 22]) + report[22:]]
    with caplog.at_level(logging.DEBUG):
        dongle._worker()

    assert events[0].pin == "1234"
    assert "**,**,**,**" in caplog.text
    assert "01,02" not in caplog.text and "03,04" not in caplog.text and "1234" not in caplog.text


def test_keypad_sensor_type_name():
    """SENSOR_TYPE_KEYPAD (0x05) maps to 'keypad' in SENSOR_TYPE_NAMES."""
    from dongle_protocol import SENSOR_TYPE_KEYPAD, SENSOR_TYPE_NAMES

    assert SENSOR_TYPE_NAMES[SENSOR_TYPE_KEYPAD] == "keypad"


@pytest.mark.parametrize(
    ("mac", "data", "packet"),
    [
        ("77C066C0", "03 03 04 FF", "AA 55 53 11 53 37 37 43 30 36 36 43 30 E9 04 03 03 04 FF 05 6C"),
        ("77C066C0", "09 00", "AA 55 53 0F 53 37 37 43 30 36 36 43 30 E9 02 09 00 04 68"),
        ("77C0CE7F", "07 04", "AA 55 53 0F 53 37 37 43 30 43 45 37 46 E9 02 07 04 04 90"),
        ("77C51779", "0B 02 04", "AA 55 53 10 53 37 37 43 35 31 37 37 39 E9 03 0B 02 04 04 70"),
    ],
)
def test_keypad_reply_is_what_the_hub_sends(mac, data, packet):
    """Captured from a Wyze Hub by HclX/wyzesense2mqtt-rs."""
    from dongle_protocol import Packet

    assert Packet.keypad_reply(mac, bytes.fromhex(data)).to_bytes() == bytes.fromhex(packet)


def test_keypad_reply_waits_for_no_answer():
    """The dongle sends none, so waiting would hold up MQTT and report a failure each time."""
    from dongle_protocol import Dongle

    dongle = Dongle.__new__(Dongle)
    dongle._transport = MagicMock()
    started = time.monotonic()
    dongle.send_keypad_reply("KPADKPAD", b"\x09\x00")
    assert time.monotonic() - started < 0.5
    dongle._transport.write.assert_called_once()


# ---------------------------------------------------------------------------
# The dongle's clock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dongle_ms", [0, 12_345, 4_000_000_000_000])
def test_implausible_event_time_is_replaced(dongle_ms):
    """The dongle counts from about zero until the host answers its time request."""
    from dongle_protocol import SensorEvent

    ev = SensorEvent.from_packet(make_alarm_payload("AAAAAAAA", timestamp_ms=dongle_ms))
    assert abs(ev.timestamp - time.time()) < 5


def test_plausible_event_time_is_kept():
    from dongle_protocol import SensorEvent

    sent = int(time.time() * 1000) - 60_000
    assert SensorEvent.from_packet(make_alarm_payload("AAAAAAAA", timestamp_ms=sent)).timestamp == sent / 1000


# ---------------------------------------------------------------------------
# die_temp, from alarm/heartbeat/climate offset 0
# ---------------------------------------------------------------------------


def test_alarm_event_has_die_temp():
    """die_temp is extracted from offset 0 of alarm event data."""
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(sensor_type=0x01, die_temp=25)
    ev = SensorEvent.from_packet(payload)
    assert ev.die_temp == 25


def test_heartbeat_event_has_die_temp():
    """die_temp is present on heartbeat (status) events."""
    from dongle_protocol import SensorEvent

    payload = make_alarm_payload(event=0xA1, sensor_type=0x01, die_temp=18)
    ev = SensorEvent.from_packet(payload)
    assert ev.event == "status"
    assert ev.die_temp == 18


def test_climate_event_has_die_temp():
    """die_temp is extracted from offset 0 of climate event data."""
    from dongle_protocol import SensorEvent

    payload = make_climate_payload(die_temp=22)
    ev = SensorEvent.from_packet(payload)
    assert ev.die_temp == 22


# ---------------------------------------------------------------------------
# battery_voltage — AON_BATMON raw/32.0 conversion
# ---------------------------------------------------------------------------


def test_battery_voltage_none_for_chime_type():
    """Chime has no battery_v_min/max; battery_voltage is set, battery is None."""
    from dongle_protocol import SensorEvent

    # Construct minimal event directly — chime doesn't send alarm packets normally
    ev = SensorEvent("status", "CHIMCHIM", 0.0, sensor_type="chime", battery_raw=64)
    assert ev.battery_voltage == pytest.approx(2.0, abs=0.001)


def test_diagnostic_components_include_battery_voltage():
    """battery_voltage entity is present in diagnostic components (non-chime sensors)."""
    import mqtt as mqtt_module

    components = mqtt_module._build_diagnostic_components("motion")
    assert "battery_voltage" in components
    assert components["battery_voltage"]["device_class"] == "voltage"
    assert components["battery_voltage"]["unit_of_measurement"] == "V"


def test_diagnostic_components_include_die_temp():
    """die_temp entity is present in diagnostic components and disabled by default."""
    import mqtt as mqtt_module

    components = mqtt_module._build_diagnostic_components("motion")
    assert "die_temp" in components
    assert components["die_temp"]["device_class"] == "temperature"
    assert components["die_temp"]["enabled_by_default"] is False


def test_leak_components_include_probe_state_when_probe_available():
    """probe_state entity is included when probe_available=True (default)."""
    import mqtt as mqtt_module

    components = mqtt_module._build_leak_sensor_components(
        "DDDDDDDD", {}, "wyzesense2mqtt/DDDDDDDD", probe_available=True
    )
    assert "probe_state" in components


def test_leak_components_exclude_probe_state_when_no_probe():
    """probe_state entity is omitted when probe_available=False."""
    import mqtt as mqtt_module

    components = mqtt_module._build_leak_sensor_components(
        "DDDDDDDD", {}, "wyzesense2mqtt/DDDDDDDD", probe_available=False
    )
    assert "probe_state" not in components
    assert "state" in components
    assert "temperature" in components
    assert "humidity" in components


# ---------------------------------------------------------------------------
# LocalTransport (defined in dongle_protocol.py)
# ---------------------------------------------------------------------------


class TestLocalTransport:
    """LocalTransport wraps an OS file descriptor obtained via os.open."""

    def test_open_calls_os_open(self, monkeypatch):
        from dongle_protocol import LocalTransport

        with patch("dongle_protocol.os.open", return_value=7) as mock_open:
            t = LocalTransport("/dev/hidraw0")
            mock_open.assert_called_once_with("/dev/hidraw0", os.O_RDWR | os.O_NONBLOCK)
            assert t._fd == 7

    def test_read_delegates_to_os_read(self, monkeypatch):
        from dongle_protocol import LocalTransport

        payload = b"\xaa" * 64
        with patch("dongle_protocol.os.open", return_value=5):
            t = LocalTransport("/dev/hidraw0")
        with patch("dongle_protocol.os.read", return_value=payload) as mock_read:
            result = t.read()
        mock_read.assert_called_once_with(5, 0x40)
        assert result == payload

    def test_write_delegates_to_os_write(self, monkeypatch):
        from dongle_protocol import LocalTransport

        data = b"\xaa\x55\x43\x03\x04\x01\x49"
        with patch("dongle_protocol.os.open", return_value=5):
            t = LocalTransport("/dev/hidraw0")
        with patch("dongle_protocol.os.write", return_value=len(data)) as mock_write:
            t.write(data)
        mock_write.assert_called_once_with(5, data)

    def test_close_calls_os_close_once(self):
        from dongle_protocol import LocalTransport

        with patch("dongle_protocol.os.open", return_value=5):
            t = LocalTransport("/dev/hidraw0")
        with patch("dongle_protocol.os.close") as mock_close:
            t.close()
            t.close()  # second call is a no-op
        mock_close.assert_called_once_with(5)

    def test_remote_id_is_none(self):
        from dongle_protocol import LocalTransport

        with patch("dongle_protocol.os.open", return_value=5):
            t = LocalTransport("/dev/hidraw0")
        # LocalTransport has no remote_id attribute — that lives on RemoteTransport
        assert not hasattr(t, "remote_id")


# ---------------------------------------------------------------------------
# Dongle.list() / count() — an incomplete list (issue #110)
# ---------------------------------------------------------------------------


def _bare_dongle(count: int, sent: list[bytes]):
    """A Dongle with no transport: the count reply is *count*; the list sends *sent*, then times out."""
    import dongle_protocol as dp

    dongle = dp.Dongle.__new__(dp.Dongle)
    dongle._do_simple_command = lambda pkt, timeout=2: dp.Packet(pkt.cmd + 1, bytes([count]))

    def _do_command(pkt, handler, timeout=2):
        import threading

        done = threading.Event()
        for mac in sent:
            handler(dp.Packet(pkt.cmd + 1, mac), done)
        if not done.is_set():
            raise TimeoutError("Dongle command timed out")

    dongle._do_command = _do_command
    return dongle


def test_list_returns_all_sensors_when_complete():
    dongle = _bare_dongle(2, [b"AAAAAAAA", b"BBBBBBBB"])
    assert dongle.list() == ["AAAAAAAA", "BBBBBBBB"]
    assert dongle.count() == 2


def test_list_incomplete_keeps_received_macs():
    import dongle_protocol as dp

    dongle = _bare_dongle(4, [b"777D8B6F", b"777D8C76", b"77A89797"])
    with pytest.raises(dp.SensorListIncomplete) as exc:
        dongle.list()
    assert exc.value.sensors == ["777D8B6F", "777D8C76", "77A89797"]
    assert exc.value.expected == 4
    assert isinstance(exc.value, TimeoutError)  # callers catching TimeoutError still do


def test_list_incomplete_with_nothing_received():
    import dongle_protocol as dp

    dongle = _bare_dongle(1, [])
    with pytest.raises(dp.SensorListIncomplete) as exc:
        dongle.list()
    assert exc.value.sensors == []
    assert exc.value.expected == 1
