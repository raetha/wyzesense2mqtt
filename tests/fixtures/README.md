# Test fixtures

`hid_capture.bin` holds HID frames as a WyzeSense dongle sends them, for `tests/test_fixtures.py`: the start-up handshake and two contact sensor events. It's synthetic; a real capture can replace it, with `EXPECTED_EVENTS` in that test changed to match. Without the file those tests are skipped.

One frame per record, as `tools/capture_hid.py` writes them:

```
[1 byte: frame length N][N bytes: raw HID frame data]
```

MAC addresses must be placeholders: `AAAAAAAA` for the first sensor, `BBBBBBBB` for the second and so on, and `DONGLE01` for the dongle. The capture tool asks for the real ones and replaces them. A capture with a keypad in it also holds the PINs entered.
