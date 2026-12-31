"""
Smoke tests for the CLI tools.

Mostly that the argument parsers are wired up, since the underlying modules
have tests of their own, and what each tool says when it can't go on.
"""

import argparse
import pathlib
import re
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# cli/dongle_tool.py
# ---------------------------------------------------------------------------


def test_dongle_tool_help_exits_zero():
    from unittest.mock import patch

    import cli.dongle_tool as dt

    with pytest.raises(SystemExit) as exc:
        with patch("sys.argv", ["dongle_tool", "--help"]):
            dt.build_parser().parse_args(["--help"])
    assert exc.value.code == 0


@pytest.mark.parametrize("cmd", ["list", "pair", "fix", "monitor"])
def test_dongle_tool_subcommands_parse(cmd):
    import cli.dongle_tool as dt

    args = dt.build_parser().parse_args([cmd])
    assert args.command == cmd


def test_dongle_tool_unpair_requires_mac():
    import cli.dongle_tool as dt

    with pytest.raises(SystemExit):
        dt.build_parser().parse_args(["unpair"])


def test_dongle_tool_unpair_accepts_multiple_macs():
    import cli.dongle_tool as dt

    args = dt.build_parser().parse_args(["unpair", "AAAAAAAA", "BBBBBBBB"])
    assert args.mac == ["AAAAAAAA", "BBBBBBBB"]


def test_dongle_tool_chime_parses_all_args():
    import cli.dongle_tool as dt

    args = dt.build_parser().parse_args(["chime", "AAAAAAAA", "3", "2", "5"])
    assert args.mac == "AAAAAAAA"
    assert args.ring_id == "3"
    assert args.repeat_count == "2"
    assert args.volume == "5"


def test_dongle_tool_raw_parses_bytes():
    import cli.dongle_tool as dt

    args = dt.build_parser().parse_args(["raw", "aa,55,43"])
    assert args.bytes == "aa,55,43"


def test_dongle_tool_device_default():
    import cli.dongle_tool as dt

    args = dt.build_parser().parse_args(["list"])
    assert args.device == "auto"


def test_dongle_tool_device_override():
    import cli.dongle_tool as dt

    args = dt.build_parser().parse_args(["--device", "/dev/hidraw1", "list"])
    assert args.device == "/dev/hidraw1"


def test_dongle_tool_unknown_command_exits_nonzero():
    import cli.dongle_tool as dt

    with pytest.raises(SystemExit) as exc:
        dt.build_parser().parse_args(["notacommand"])
    assert exc.value.code != 0


# ---------------------------------------------------------------------------
# cli/mqtt_tool.py
# ---------------------------------------------------------------------------


def test_mqtt_tool_help_exits_zero():
    import sys

    import cli.mqtt_tool as mt

    with pytest.raises(SystemExit) as exc:
        with pytest.MonkeyPatch().context() as mp:
            mp.setattr(sys, "argv", ["mqtt_tool", "--help"])
            mt.build_parser().parse_args(["--help"])
    assert exc.value.code == 0


def test_mqtt_tool_cleanup_discovery_default_args():
    import cli.mqtt_tool as mt

    args = mt.build_parser().parse_args(["cleanup-discovery"])
    assert args.command == "cleanup-discovery"
    assert args.apply is False
    assert args.listen_seconds == 5


def test_mqtt_tool_cleanup_discovery_apply_flag():
    import cli.mqtt_tool as mt

    args = mt.build_parser().parse_args(["cleanup-discovery", "--apply"])
    assert args.apply is True


def test_mqtt_tool_cleanup_discovery_listen_seconds():
    import cli.mqtt_tool as mt

    args = mt.build_parser().parse_args(["cleanup-discovery", "--listen-seconds", "15"])
    assert args.listen_seconds == 15


def test_mqtt_tool_remove_dongle_parses_mac():
    import cli.mqtt_tool as mt

    args = mt.build_parser().parse_args(["remove-dongle", "AABBCCDD"])
    assert args.command == "remove-dongle"
    assert args.mac == "AABBCCDD"
    assert args.apply is False


def test_mqtt_tool_remove_dongle_apply_flag():
    import cli.mqtt_tool as mt

    args = mt.build_parser().parse_args(["remove-dongle", "AABBCCDD", "--apply"])
    assert args.apply is True


def test_mqtt_tool_no_command_exits_nonzero():
    import cli.mqtt_tool as mt

    with pytest.raises(SystemExit) as exc:
        mt.build_parser().parse_args([])
    assert exc.value.code != 0


def test_mqtt_tool_unknown_command_exits_nonzero():
    import cli.mqtt_tool as mt

    with pytest.raises(SystemExit) as exc:
        mt.build_parser().parse_args(["not-a-command"])
    assert exc.value.code != 0


# ---------------------------------------------------------------------------
# cli/mqtt_tool.py — discovery topic identification
# ---------------------------------------------------------------------------


class TestIsOurTopic:
    def _v2_payload(self, mac):
        return {"components": {"state": {"unique_id": f"wyzesense_{mac}_state"}}}

    def test_recognizes_v2_device_topic(self):
        """v2 sensor discovery topics use device_id ws2m_sensor_<mac>."""
        from cli.mqtt_tool import _is_our_topic

        topic = "homeassistant/device/ws2m_sensor_AABBCCDD/config"
        assert _is_our_topic(topic, "ws2m_sensor_AABBCCDD", self._v2_payload("AABBCCDD")) == "AABBCCDD"

    def test_recognizes_v1_per_entity_topic(self):
        from cli.mqtt_tool import _is_our_topic

        topic = "homeassistant/sensor/wyzesense_AABBCCDD/battery/config"
        payload = {"unique_id": "wyzesense_AABBCCDD_battery"}
        assert _is_our_topic(topic, "wyzesense_AABBCCDD", payload) == "AABBCCDD"

    def test_rejects_bridge_device(self):
        from cli.mqtt_tool import _is_our_topic

        topic = "homeassistant/binary_sensor/wyzesense_bridge_AABBCCDD/connection_state/config"
        assert _is_our_topic(topic, "wyzesense_bridge_AABBCCDD", {}) is None

    def test_rejects_foreign_device(self):
        from cli.mqtt_tool import _is_our_topic

        assert _is_our_topic("homeassistant/device/zigbee2mqtt_x/config", "zigbee2mqtt_x", {}) is None

    def test_rejects_mismatched_unique_ids(self):
        from cli.mqtt_tool import _is_our_topic

        payload = {"components": {"state": {"unique_id": "someone_else_entirely"}}}
        topic = "homeassistant/device/ws2m_sensor_AABBCCDD/config"
        assert _is_our_topic(topic, "ws2m_sensor_AABBCCDD", payload) is None


class TestSchemaFromTopic:
    def test_v2_device_topic(self):
        from cli.mqtt_tool import _schema_from_topic

        assert _schema_from_topic("homeassistant/device/ws2m_sensor_AABBCCDD/config", "homeassistant") == "v2"

    def test_v1_per_entity_topic(self):
        from cli.mqtt_tool import _schema_from_topic

        result = _schema_from_topic("homeassistant/sensor/wyzesense_AABBCCDD/battery/config", "homeassistant")
        assert result.startswith("v1")

    def test_respects_custom_hass_root(self):
        from cli.mqtt_tool import _schema_from_topic

        assert _schema_from_topic("ha/discovery/device/ws2m_sensor_X/config", "ha/discovery") == "v2"


# ---------------------------------------------------------------------------
# dongle_tool commands against a mocked dongle (issue #110)
# ---------------------------------------------------------------------------


def _mock_dongle(**kwargs):
    from unittest.mock import MagicMock

    dongle = MagicMock()
    for name, value in kwargs.items():
        setattr(dongle, name, value)
    return dongle


def test_dongle_tool_reset_parses_yes():
    import cli.dongle_tool as dt

    assert dt.build_parser().parse_args(["reset"]).yes is False
    assert dt.build_parser().parse_args(["reset", "--yes"]).yes is True


def test_list_incomplete_shows_received_and_hint(capsys):
    from unittest.mock import MagicMock

    import cli.dongle_tool as dt
    import dongle_protocol as dp

    dongle = _mock_dongle(list=MagicMock(side_effect=dp.SensorListIncomplete(["AAAAAAAA"], 2)))
    dt.cmd_list(dongle, None)
    out = capsys.readouterr().out
    assert "reports 2 sensor(s) paired; 1 could be read" in out
    assert "AAAAAAAA" in out
    assert "reset --yes" in out


def test_unpair_reports_mac_that_was_not_paired(capsys):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import cli.dongle_tool as dt

    dongle = _mock_dongle(count=MagicMock(side_effect=[1, 1, 1, 0]))
    dt.cmd_unpair(dongle, SimpleNamespace(mac=["AAAAAAAA", "BBBBBBBB"]))
    out = capsys.readouterr().out
    assert "Not paired: nothing was removed" in out  # AAAAAAAA: 1 → 1
    assert out.rstrip().endswith("Removed")  # BBBBBBBB: 1 → 0


def test_fix_with_unreadable_slot_removes_invalid_and_points_to_reset(capsys):
    from unittest.mock import MagicMock

    import cli.dongle_tool as dt
    import dongle_protocol as dp

    dongle = _mock_dongle(list=MagicMock(side_effect=dp.SensorListIncomplete(["AAAAAAAA", "\x00" * 8], 3)))
    dt.cmd_fix(dongle, None)
    out = capsys.readouterr().out
    dongle.delete.assert_called_once_with("\x00" * 8)
    assert "1 paired slot(s) never arrived" in out


def test_reset_without_yes_changes_nothing(capsys):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import cli.dongle_tool as dt

    dongle = _mock_dongle(list=MagicMock(return_value=["AAAAAAAA"]))
    dt.cmd_reset(dongle, SimpleNamespace(yes=False))
    dongle.delete_all.assert_not_called()
    assert "--yes" in capsys.readouterr().out


def test_reset_with_yes_unpairs_all_and_confirms(capsys):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import cli.dongle_tool as dt
    import dongle_protocol as dp

    dongle = _mock_dongle(
        list=MagicMock(side_effect=dp.SensorListIncomplete([], 1)),
        count=MagicMock(return_value=0),
    )
    dt.cmd_reset(dongle, SimpleNamespace(yes=True))
    dongle.delete_all.assert_called_once_with()
    assert "no sensors paired" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Input and files that can't be used
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["zz", "", "aa,55,43", "aa,55,43,05,27,00,6f"])
def test_raw_rejects_what_is_not_a_packet(text, capsys):
    import cli.dongle_tool as dt

    dongle = MagicMock()
    dt.cmd_raw(dongle, argparse.Namespace(bytes=text))
    dongle.send_raw.assert_not_called()
    assert "Error" in capsys.readouterr().out


def test_raw_example_in_help_is_a_real_packet():
    import cli.dongle_tool as dt

    example = re.search(r"'([0-9a-f,]+)'", dt.cmd_raw.__doc__)[1]
    dongle = MagicMock()
    dt.cmd_raw(dongle, argparse.Namespace(bytes=example))
    dongle.send_raw.assert_called_once()


@pytest.mark.parametrize("run", ["cleanup", "remove"])
def test_unreadable_sensors_file_stops_the_mqtt_tool(run, sample_config, tmp_dongle_dir, monkeypatch):
    """Going on would take every sensor for an orphan and write an empty file over the user's."""
    import cli.mqtt_tool as mt

    data = pathlib.Path(tmp_dongle_dir)
    (data / "state.yaml").write_text("AAAAAAAA: {dongle: LOCALDGL}\n")
    broken = "AAAAAAAA:\n  name: Front: door\n"
    (data / "sensors.yaml").write_text(broken)
    client = MagicMock()
    monkeypatch.setattr(mt.mqtt, "Client", client)
    with pytest.raises(SystemExit, match="could not be read"):
        if run == "cleanup":
            mt.run_cleanup_discovery(apply=True, listen_seconds=0)
        else:
            mt.run_remove_dongle("LOCALDGL", apply=True)
    client.assert_not_called()
    assert (data / "sensors.yaml").read_text() == broken


def test_mqtt_tool_says_when_the_broker_refuses(sample_config, monkeypatch):
    import cli.mqtt_tool as mt

    client = MagicMock()
    client.loop_start.side_effect = lambda: client.on_connect(
        client, None, None, mt.mqtt.ReasonCode(mt.mqtt.PacketTypes.CONNACK, "Not authorized"), None
    )
    monkeypatch.setattr(mt.mqtt, "Client", lambda *args, **kwargs: client)
    with pytest.raises(SystemExit, match="Not authorized"):
        mt._connect(sample_config)


def test_mqtt_tool_says_when_there_is_no_broker(sample_config, monkeypatch):
    import cli.mqtt_tool as mt

    client = MagicMock()
    client.connect.side_effect = ConnectionRefusedError(111, "Connection refused")
    monkeypatch.setattr(mt.mqtt, "Client", lambda *args, **kwargs: client)
    with pytest.raises(SystemExit, match="Connection refused"):
        mt._connect(sample_config)
