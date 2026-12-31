# Wyze Sense V2 Keypad

The Wyze Sense V2 Keypad (`WSKP1`) is supported as a bridge device. This page explains what ws2m publishes when the keypad is active, and how to use that data in Home Assistant — either with raw automations or with the [Alarmo](https://github.com/nielsfaber/alarmo) alarm integration.

---

## How the keypad is bridged

ws2m is a **bridge**: it publishes what the keypad reports over the USB dongle, checks PINs against the list you give it, and passes the alarm's state back to the keypad. All alarm logic (entry and exit delays, arming, what a valid PIN does) belongs in Home Assistant or Alarmo.

The keypad's messages are read as the Wyze Hub's were captured by others; nobody has yet reported trying it with ws2m on a real keypad. If you have one, please [tell us how it goes](https://github.com/raetha/wyzesense2mqtt/issues).

The keypad sends these events:

| Event | When | What ws2m publishes |
|---|---|---|
| **Mode** | A button is pressed (Disarm, Home, Away, or the panic button on the side) | `alarm_mode` = `armed_away` / `armed_home` / `disarmed` / `triggered` |
| **Motion** | The motion sensor in the keypad notices someone, or no longer does | `motion` = `active` / `inactive` |
| **PIN start** | Someone starts entering a PIN (no digits yet) | Logged only; no MQTT publish |
| **PIN confirm** | Someone finishes entering a PIN | `pin_valid` = `true`/`false` on `…/sensor/<mac>/pin` |

---

## MQTT topics

All topics use the configured `self_topic_root` (default `ws2m`). Replace `<mac>` with the keypad's 8-character MAC address.

### State topic

```
ws2m/sensor/<mac>
```

ws2m publishes JSON here on every mode or motion event. The payload always contains the field relevant to that event type, plus battery and signal diagnostics.

**Mode event example:**
```json
{
  "alarm_mode": "armed_away",
  "battery": 87,
  "signal_strength": -55
}
```

**Motion event example:**
```json
{
  "motion": "active",
  "battery": 87,
  "signal_strength": -55
}
```

### PIN topic

```
ws2m/sensor/<mac>/pin
```

Published on every PIN confirm event. PIN validation against your configured PIN list happens in ws2m; the result is published here for automations to act on.

```json
{
  "pin_valid": true,
  "battery": 87,
  "signal_strength": -55
}
```

> **Security note:** ws2m never publishes or logs the PIN digits, only `pin_valid`.

### Command topic

```
ws2m/sensor/<mac>/set
```

Publish the alarm's state here whenever it changes: ws2m shows it on the keypad's alarm panel in Home Assistant and [tells the keypad](#what-the-keypad-shows). It takes the states of any Home Assistant alarm panel, such as `disarmed`, `arming`, `armed_home`, `armed_away`, `pending` or `triggered`.

ws2m repeats the state on the state topic as `{"alarm_mode": "…"}`, without `battery`. That's how an automation can tell it from a pressed button.

### Availability topic

```
ws2m/sensor/<mac>/status   →  "online" / "offline"   (sensor heartbeat)
ws2m/dongle/<dongle_mac>/status →  "online" / "offline"   (dongle connectivity)
ws2m/hub/<uuid>/status     →  "online" / "offline"   (ws2m itself)
```

The keypad is marked unavailable in HA if any of them goes offline (`availability_mode: all`).

---

## Home Assistant discovery

When Home Assistant discovery is enabled, ws2m publishes a device-based config topic that creates the following entities automatically:

| Entity | Type | Notes |
|---|---|---|
| Alarm control panel | `alarm_control_panel` | Reflects `alarm_mode`; accepts commands |
| Motion | `binary_sensor` (motion) | From the keypad's built-in PIR |
| PIN count | `sensor` | Number of PINs currently configured |
| Arm PIN capture | `button` | Arms ws2m to capture the next hardware PIN entry |
| Clear all PINs | `button` | Removes all configured PINs from `sensors.yaml` |
| Sensor name | `text` | Rename the keypad device in HA |
| Battery | `sensor` (battery %) | Diagnostic |
| Signal strength | `sensor` (dBm) | Diagnostic; disabled by default |
| Remove sensor | `button` | Config button to unpair |

---

## Configuring PINs

PINs can be managed from either the Home Assistant device page or by editing `sensors.yaml` directly.

### Managing PINs from Home Assistant (recommended)

Each keypad device in HA has three PIN management entities:

- **PIN count** — a sensor showing how many PINs are currently configured.
- **Arm PIN capture** — press this button, then enter the new PIN on the keypad. ws2m adds the next PIN anyone enters, however much later, so do it right away.
- **Clear all PINs** — removes every configured PIN from `sensors.yaml`. After that every PIN counts as valid until you add one.

### Managing PINs via sensors.yaml

Add a `pins` key to the keypad entry in `sensors.yaml`. This controls which PINs are considered valid when ws2m publishes `pin_valid` to the PIN topic.

```yaml
KPADKPAD:
  name: Front Door Keypad
  sensor_type: keypad
  pins:
    - "1234"
    - "5678"
```

If `pins` is omitted or empty, **every PIN counts as valid** (`pin_valid: true`). Add at least one before an automation disarms on a valid PIN, or anyone can.

A single PIN can also be given as a plain string rather than a list:

```yaml
pins: "1234"
```

> **Note:** Put PINs in quotes. Without them, YAML drops a leading zero (`0123` isn't `"0123"`).

---

## Using it with an alarm

Two things have to be connected: the keypad's buttons and PINs to your alarm, and your alarm's state to the keypad. The automations below work with any `alarm_control_panel`, such as [Alarmo](https://github.com/nielsfaber/alarmo) (recommended, since it handles entry and exit delays, sirens and notifications) or Home Assistant's own manual alarm. Replace `<mac>` and `alarm_control_panel.my_alarm`.

### From the keypad to the alarm

The buttons arm it, or set it off with the panic button:

```yaml
alias: Keypad buttons
triggers:
  - trigger: mqtt
    topic: ws2m/sensor/<mac>
conditions:
  # Only a button's message has "battery"; the alarm's own state, repeated here by ws2m, doesn't.
  - condition: template
    value_template: >
      {{ 'battery' in trigger.payload_json and
         trigger.payload_json.alarm_mode | default in ('armed_home', 'armed_away', 'triggered') }}
actions:
  - action: >
      alarm_control_panel.alarm_{{ {'armed_home': 'arm_home', 'armed_away': 'arm_away', 'triggered': 'trigger'}[trigger.payload_json.alarm_mode] }}
    target:
      entity_id: alarm_control_panel.my_alarm
mode: queued
```

A valid PIN disarms it. **[Add a PIN](#configuring-pins) first:** without any, every PIN counts as valid. The Disarm button isn't used here, since it doesn't ask for a PIN by itself.

```yaml
alias: Keypad PIN disarms
triggers:
  - trigger: mqtt
    topic: ws2m/sensor/<mac>/pin
conditions:
  - condition: template
    value_template: "{{ trigger.payload_json.pin_valid }}"
actions:
  - action: alarm_control_panel.alarm_disarm
    target:
      entity_id: alarm_control_panel.my_alarm
    data:
      code: "1234" # a code your alarm accepts; leave "data" out if it needs none
```

ws2m checks the PIN and never passes the digits on, so the alarm can't check them itself.

### From the alarm to the keypad

```yaml
alias: Alarm state to keypad
triggers:
  - trigger: state
    entity_id: alarm_control_panel.my_alarm
actions:
  - action: mqtt.publish
    data:
      topic: ws2m/sensor/<mac>/set
      payload: "{{ trigger.to_state.state }}"
```

With Alarmo you can use its MQTT settings instead: enable MQTT there and set the **state topic** to `ws2m/sensor/<mac>/set`. That's the topic Alarmo publishes its state to. Leave its command topic alone: the keypad's messages aren't commands Alarmo understands, which is what the first automation is for.

---

## Known limitations

### What the keypad shows

When it gets the alarm's state on the command topic, ws2m sends the keypad the message the Wyze Hub uses for it. The keypad knows four states:

| Alarm state | Sent as |
|---|---|
| `disarmed`, `arming`, `disarming` | disarmed |
| `armed_home`, `armed_night` | home |
| `armed_away`, `armed_vacation`, `armed_custom_bypass` | away |
| `pending`, `triggered` | alarm |

The Wyze Hub also answers each button, asks for a PIN after one, and tells the keypad the state when its motion sensor wakes it. ws2m doesn't do that yet, so the keypad's own lights and sounds may not follow what you do on it. If you have a keypad and can test this, please open an issue; [`docs/protocol.md`](protocol.md) has what is known.

### `CMD_PLAY_CHIME` does not apply to the keypad

The `CMD_PLAY_CHIME` command (`0x53/0x70`) sends audio to paired **Wyze Sense Chime** accessories (the plug-in chime unit), not to the keypad.  These are separate device types and the commands are unrelated.

---

## Troubleshooting

**The keypad shows up as `unknown` type in HA.**  
Edit `sensors.yaml` and set `sensor_type: keypad` for the keypad MAC, then press **Reload config** on the hub's device page or restart ws2m.

**`pin_valid` is always `false`.**  
Check the `pins` list in `sensors.yaml`, with the PINs in quotes. The **PIN count** sensor on the HA device page shows how many ws2m has.

**Motion events stop arriving.**  
The keypad PIR has a cooldown period of roughly 60 seconds between `active` events. If the sensor is quiet for more than 4 hours, ws2m will mark it offline — this is normal availability timeout behaviour and does not affect the alarm control panel entity.
