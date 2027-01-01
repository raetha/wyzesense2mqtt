"""
Answers a Wyze Sense keypad in the Wyze Hub's place.

A keypad doesn't know the alarm's state or whether a PIN was right: it asks, and waits for the
answer (docs/protocol.md §7.1).  The alarm itself is Home Assistant's, so a button or a valid PIN is
answered once the alarm has done what it asks for, or after REPLY_SECONDS if it hasn't.
"""

import functools
import logging
import threading
import time
from dataclasses import dataclass

# How long the alarm has to do what a button or PIN asks for.
REPLY_SECONDS = 2

# How long the PIN that follows a button still belongs to that button.
CHOICE_SECONDS = 60

# The alarm states a keypad can ask for, as the action an automation has to take.
ACTIONS: dict[str, str] = {"disarmed": "disarm", "armed_home": "arm_home", "armed_away": "arm_away"}

# What to tell a keypad for each alarm state of Home Assistant.  It knows four, and the Wyze Hub
# goes on saying "disarmed" during an exit delay.
_MODES: dict[str, int] = {
    "disarmed": 0x01,
    "arming": 0x01,
    "disarming": 0x01,
    "armed_home": 0x02,
    "armed_night": 0x02,
    "armed_away": 0x03,
    "armed_vacation": 0x03,
    "armed_custom_bypass": 0x03,
    "pending": 0x04,
    "triggered": 0x04,
}
_MODE_ALARM = 0x04

_PHASE_ENTRY = 0x01  # entry delay, or the alarm sounding
_PHASE_EXIT = 0x02  # exit delay starting
_PHASE_STEADY = 0x04

_WRONG_PIN = b"\x09\x00"
_NOTHING_TO_DO = b"\x03\xff\xff\x00"  # a PIN that no button asked for, with the alarm off


def _status(state: str) -> tuple[int, int]:
    mode = _MODES[state]
    return mode, _PHASE_ENTRY if mode == _MODE_ALARM else _PHASE_STEADY


def _confirmation(wanted: str, state: str | None) -> bytes | None:
    """The answer once the alarm's *state* fulfils what was *wanted*, or None while it doesn't."""
    if state is None:
        return None
    if wanted == "disarmed":
        return _status_reply(*_status(state)) if state == "disarmed" else None
    if state == "arming":
        return _status_reply(_MODES[wanted], _PHASE_EXIT)
    return _status_reply(*_status(state)) if _MODES[state] == _MODES[wanted] else None


def _status_reply(mode: int, phase: int, ask_pin: bool = False) -> bytes:
    return bytes([0x03, mode, phase, 0xFF if ask_pin else 0x00])


@dataclass(eq=False)
class _Request:
    """A button or valid PIN that waits for the alarm."""

    wanted: str
    with_pin: bool
    timer: threading.Timer


class KeypadResponder:
    """Decides what each keypad is told, and when.

    *send* is called as ``send(mac, data)``; it must return at once, since it's called on the dongle's
    thread too.  Tell the responder about a button or PIN before publishing it, or the alarm
    may be faster.
    """

    def __init__(self, send, logger: logging.Logger):
        self._send = send
        self._logger = logger
        self._lock = threading.RLock()
        self._alarm: dict[str, str] = {}  # keypad MAC → the alarm's last known state
        self._choices: dict[str, tuple[str, float]] = {}  # keypad MAC → (state its button asked for, until when)
        self._requests: dict[str, _Request] = {}

    def alarm_state(self, mac: str, state: str) -> None:
        """Take in the alarm's state, and tell the keypad."""
        if state not in _MODES:
            self._logger.debug(f"Keypad {mac}: {state!r} isn't a state to tell it")
            return
        with self._lock:
            self._alarm[mac] = state
            request = self._requests.get(mac)
            if request is None:
                self._send(mac, _status_reply(*_status(state)))
            elif reply := _confirmation(request.wanted, state):
                self._end_request(mac)
                self._send(mac, reply)

    def button(self, mac: str, wanted: str) -> None:
        """Answer a button. The Wyze Hub doesn't answer the panic button."""
        if wanted not in ACTIONS:
            return
        with self._lock:
            self._end_request(mac)
            self._choices.pop(mac, None)
            if not self._knows_alarm(mac):
                return
            if wanted == "disarmed":
                self._ask_pin(mac, wanted)
            else:
                self._request(mac, wanted, with_pin=False)

    def pin_started(self, mac: str) -> None:
        with self._lock:
            if self._knows_alarm(mac):
                self._send(mac, bytes([0x07, _MODES[self._alarm[mac]]]))

    def pin(self, mac: str, valid: bool) -> str:
        """Answer a PIN. Returns the alarm state it's for: the last button's, otherwise disarmed."""
        with self._lock:
            self._end_request(mac)
            choice, until = self._choices.get(mac, ("", 0.0))
            chosen = bool(choice) and time.monotonic() < until
            wanted = choice if chosen else "disarmed"
            if not valid:
                self._send(mac, _WRONG_PIN)
                return wanted
            self._choices.pop(mac, None)
            if not self._knows_alarm(mac):
                return wanted
            if not chosen and self._alarm[mac] == "disarmed":
                self._send(mac, _NOTHING_TO_DO)
            else:
                self._request(mac, wanted, with_pin=True)
            return wanted

    def motion(self, mac: str) -> None:
        """Answer someone coming near, which wakes the keypad."""
        with self._lock:
            if self._knows_alarm(mac):
                self._send(mac, bytes([0x0B, *_status(self._alarm[mac])]))

    def stop(self) -> None:
        with self._lock:
            for mac in list(self._requests):
                self._end_request(mac)

    def _knows_alarm(self, mac: str) -> bool:
        if mac in self._alarm:
            return True
        self._logger.debug(f"Keypad {mac}: not answered, the alarm's state hasn't been received yet")
        return False

    def _ask_pin(self, mac: str, wanted: str) -> None:
        self._choices[mac] = (wanted, time.monotonic() + CHOICE_SECONDS)
        self._send(mac, _status_reply(*_status(self._alarm[mac]), ask_pin=True))

    def _request(self, mac: str, wanted: str, with_pin: bool) -> None:
        if reply := _confirmation(wanted, self._alarm[mac]):
            self._send(mac, reply)
            return
        timer = threading.Timer(REPLY_SECONDS, functools.partial(self._expire, mac))
        timer.daemon = True
        self._requests[mac] = _Request(wanted, with_pin, timer)
        timer.start()

    def _end_request(self, mac: str) -> None:
        if request := self._requests.pop(mac, None):
            request.timer.cancel()

    def _expire(self, mac: str) -> None:
        with self._lock:
            request = self._requests.get(mac)
            # A timer that was cancelled too late finds a newer request, or none.
            if request is None or request.timer is not threading.current_thread():
                return
            del self._requests[mac]
            if request.with_pin:
                self._logger.info(f"Keypad {mac}: the alarm didn't become {request.wanted} after a valid PIN")
                self._send(mac, _WRONG_PIN)
            else:
                self._ask_pin(mac, request.wanted)
