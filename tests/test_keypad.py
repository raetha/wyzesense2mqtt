"""Tests for keypad.py — what a keypad is told, and when."""

import logging
import time

import keypad
import pytest

MAC = "KPADKPAD"


@pytest.fixture()
def responder(monkeypatch):
    monkeypatch.setattr(keypad, "REPLY_SECONDS", 0.05)
    sent = []
    responder = keypad.KeypadResponder(lambda mac, data: sent.append(data.hex(" ")), logging.getLogger("test"))
    responder.sent = sent
    yield responder
    responder.stop()


def _with_alarm(responder, state):
    responder.alarm_state(MAC, state)
    responder.sent.clear()


def _wait_for_timeout(responder):
    deadline = time.monotonic() + 5
    while responder._requests and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not responder._requests


@pytest.mark.parametrize(
    ("state", "told"),
    [
        ("disarmed", "03 01 04 00"),
        ("arming", "03 01 04 00"),
        ("armed_night", "03 02 04 00"),
        ("armed_vacation", "03 03 04 00"),
        ("pending", "03 04 01 00"),
        ("triggered", "03 04 01 00"),
    ],
)
def test_alarm_state_is_passed_on(responder, state, told):
    responder.alarm_state(MAC, state)
    assert responder.sent == [told]


def test_unusable_alarm_state_keeps_the_last_one(responder):
    _with_alarm(responder, "armed_away")
    responder.alarm_state(MAC, "unavailable")
    responder.motion(MAC)
    assert responder.sent == ["0b 03 04"]


def test_nothing_is_claimed_before_the_alarm_state_is_known(responder):
    """Telling a keypad "disarmed" while the alarm is on would be worse than no answer."""
    responder.motion(MAC)
    responder.pin_started(MAC)
    for mode in ("disarmed", "armed_home", "armed_away"):
        responder.button(MAC, mode)
    assert responder.pin(MAC, valid=True) == "disarmed"
    assert responder.sent == [] and not responder._requests


def test_motion_and_pin_entry_are_told_the_state(responder):
    _with_alarm(responder, "armed_home")
    responder.motion(MAC)
    responder.pin_started(MAC)
    assert responder.sent == ["0b 02 04", "07 02"]


def test_arming_is_confirmed_when_the_alarm_arms(responder):
    _with_alarm(responder, "disarmed")
    responder.button(MAC, "armed_away")
    assert responder.sent == []
    responder.alarm_state(MAC, "arming")
    assert responder.sent == ["03 03 02 00"]


def test_arming_asks_for_a_pin_when_the_alarm_does_not_arm(responder):
    _with_alarm(responder, "disarmed")
    responder.button(MAC, "armed_home")
    _wait_for_timeout(responder)
    assert responder.sent == ["03 01 04 ff"]
    assert responder.pin(MAC, valid=True) == "armed_home"
    responder.alarm_state(MAC, "armed_home")
    assert responder.sent[1:] == ["03 02 04 00"]


def test_disarm_asks_for_a_pin(responder):
    _with_alarm(responder, "armed_away")
    responder.button(MAC, "disarmed")
    assert responder.sent == ["03 03 04 ff"]
    assert responder.pin(MAC, valid=True) == "disarmed"
    responder.alarm_state(MAC, "disarmed")
    assert responder.sent[1:] == ["03 01 04 00"]


def test_wrong_pin_is_refused_and_the_next_one_is_for_the_same_button(responder):
    _with_alarm(responder, "disarmed")
    responder.button(MAC, "armed_away")
    _wait_for_timeout(responder)
    responder.sent.clear()
    assert responder.pin(MAC, valid=False) == "armed_away"
    assert responder.sent == ["09 00"]
    assert responder.pin(MAC, valid=True) == "armed_away"


def test_pin_by_itself_disarms_during_the_entry_delay(responder):
    _with_alarm(responder, "pending")
    assert responder.pin(MAC, valid=True) == "disarmed"
    responder.alarm_state(MAC, "triggered")
    assert responder.sent == []
    responder.alarm_state(MAC, "disarmed")
    assert responder.sent == ["03 01 04 00"]


def test_valid_pin_is_refused_when_the_alarm_stays_on(responder):
    """The keypad must not look as if it had disarmed the alarm."""
    _with_alarm(responder, "armed_away")
    responder.pin(MAC, valid=True)
    _wait_for_timeout(responder)
    assert responder.sent == ["09 00"]


def test_pin_by_itself_with_the_alarm_off(responder):
    _with_alarm(responder, "disarmed")
    responder.pin(MAC, valid=True)
    assert responder.sent == ["03 ff ff 00"]


def test_choice_runs_out(responder, monkeypatch):
    monkeypatch.setattr(keypad, "CHOICE_SECONDS", 0)
    _with_alarm(responder, "disarmed")
    responder.button(MAC, "armed_away")
    _wait_for_timeout(responder)
    assert responder.pin(MAC, valid=True) == "disarmed"


def test_panic_button_gets_no_answer(responder):
    _with_alarm(responder, "disarmed")
    responder.button(MAC, "triggered")
    responder.button(MAC, "unknown")
    assert responder.sent == [] and not responder._requests


def test_a_newer_button_replaces_the_waiting_one(responder):
    _with_alarm(responder, "disarmed")
    responder.button(MAC, "armed_away")
    responder.button(MAC, "armed_home")
    _wait_for_timeout(responder)
    assert responder.sent == ["03 01 04 ff"]
    assert responder.pin(MAC, valid=True) == "armed_home"
