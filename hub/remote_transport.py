"""
The connection to a dongle on a ws2m-remote, as a Transport like a local dongle's.

It's ws2m's own, and so not part of the standalone dongle_protocol library.
"""

import json
import logging
import threading
from collections import deque

import dongle_protocol


class RemoteTransport(dongle_protocol.Transport):
    """Transport backed by a WebSocket connection from a ws2m-remote process.

    The remote sends raw HID reports as binary WebSocket messages (dongle→hub
    direction) and receives raw protocol bytes as binary WebSocket messages
    (hub→dongle direction).

    Replay frames collected during the auth handshake are delivered first via
    an in-memory deque before switching to live WebSocket reads.

    JSON text control frames are intercepted and routed:
      - remote_unhealthy / remote_healthy → on_health_change(remote_id, dongle_mac, bool)
      - (all others are logged and discarded)

    The listener constructs the transport without callbacks; Bridge wires
    on_health_change via set_health_callback() when the connection is handed
    off.  Hub→remote control frames (restart, set_dongle, set_log_level) are
    sent with the send_* methods.

    ``closed`` is set once the connection is over, whichever side ended it.
    The listener waits for it: returning from a websockets handler closes the
    connection.
    """

    _log = logging.getLogger("ws2m.transport")

    def __init__(
        self,
        ws_connection,
        remote_id: str,
        dongle_mac: str,
        replay_frames: list[bytes],
        on_health_change=None,
    ):
        self._ws = ws_connection
        self._remote_id = remote_id
        self._dongle_mac = dongle_mac
        self._replay: deque[bytes] = deque(replay_frames)
        self._on_health_change = on_health_change  # Callable[[str, bool], None] | None
        self.closed = threading.Event()

    def set_health_callback(self, on_health_change) -> None:
        """Set the callback invoked on remote_healthy / remote_unhealthy frames."""
        self._on_health_change = on_health_change

    @property
    def remote_id(self) -> str:
        return self._remote_id

    @property
    def dongle_mac(self) -> str:
        return self._dongle_mac

    def read(self) -> bytes:
        if self._replay:
            return self._replay.popleft()
        try:
            msg = self._ws.recv(timeout=1)
        except TimeoutError:
            return b""
        except Exception:
            self.closed.set()
            raise
        if isinstance(msg, str):
            self._handle_control(msg)
            return b""
        return bytes(msg)

    def _handle_control(self, msg: str) -> None:
        """Dispatch an incoming JSON text control frame."""
        try:
            parsed = json.loads(msg)
        except Exception:
            self._log.warning("RemoteTransport: non-JSON text from remote: %s", msg[:120])
            return

        msg_type = parsed.get("type", "")

        if msg_type == "remote_unhealthy":
            self._log.warning("RemoteTransport: remote reported unhealthy: %s", parsed.get("reason", ""))
            if self._on_health_change is not None:
                self._on_health_change(self._remote_id, self._dongle_mac, False)

        elif msg_type == "remote_healthy":
            self._log.info("RemoteTransport: remote reported healthy")
            if self._on_health_change is not None:
                self._on_health_change(self._remote_id, self._dongle_mac, True)

        else:
            self._log.warning("RemoteTransport: unexpected control message from remote: %s", msg[:120])

    def write(self, data: bytes) -> None:
        self._ws.send(data)

    # ------------------------------------------------------------------
    # Hub → remote control frames
    # ------------------------------------------------------------------

    def send_restart(self) -> None:
        """Send a restart command to the remote."""
        self._ws.send(json.dumps({"type": "restart"}))

    def send_dongle(self, value: str) -> None:
        """Send a dongle path update to the remote (effective after remote restart)."""
        self._ws.send(json.dumps({"type": "set_dongle", "value": value}))

    def send_log_level(self, level: str) -> None:
        """Send a log level change to the remote (applied immediately by the remote)."""
        self._ws.send(json.dumps({"type": "set_log_level", "level": level}))

    def close(self) -> None:
        self.closed.set()
        try:
            self._ws.close()
        except Exception:
            pass
