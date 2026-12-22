"""
Tests for scripts/ and the workflows: what gets published, under which version, with which rights.
"""

import pathlib
import re
import sys

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dev_build as tb  # noqa: E402
import rebuild  # noqa: E402


def test_test_build_version_is_the_next_one():
    assert tb.base_version("4.1.0", released=False) == "4.1.0"
    assert tb.base_version("4.0.9", released=True) == "4.0.10"


def test_test_build_numbers_continue_per_version():
    tags = ["dev", "4.0.4-dev.2", "v4.0.4-dev.10", "4.0.3-dev.71", "4.0.40-dev.99", "4.0.4"]
    assert tb.next_build("4.0.4", tags) == "4.0.4-dev.11"
    assert tb.next_build("4.0.5", tags) == "4.0.5-dev.1"


@pytest.mark.parametrize(
    "comparison, expected",
    [
        ({"status": "identical"}, False),
        ({"status": "ahead", "files": [{"filename": "README.md"}, {"filename": "tests/test_mqtt.py"}]}, False),
        ({"status": "ahead", "files": [{"filename": "README.md"}, {"filename": "hub/mqtt.py"}]}, True),
        ({"status": "ahead", "files": [{"filename": "docs/x.py", "previous_filename": "shared/x.py"}]}, True),
        ({"status": "ahead", "files": [{"filename": "docs/x.md"}] * 300}, True),
        ({"status": "diverged", "files": []}, True),
        ({}, True),
    ],
)
def test_test_build_only_when_the_images_change(comparison, expected):
    assert tb.ships(comparison) is expected


def test_rebuilds_are_numbered_per_release():
    tags = ["latest", "4.1", "4.1.0", "4.1.0-dev.7", "4.1.0-r2", "4.1.0-r10", "4.1.01-r50"]
    assert rebuild.next_rebuild("4.1.0", tags) == "4.1.0-r11"
    assert rebuild.next_rebuild("4.1.1", tags) == "4.1.1-r1"


def test_a_rebuild_lists_what_changed():
    old = {"python": "3.15.3", "busybox (Alpine)": "1.38.0-r9", "gone (Alpine)": "1-r0"}
    new = {"python": "3.15.3", "busybox (Alpine)": "1.38.0-r13", "ifaddr (Python)": "0.2"}
    assert rebuild.differences(old, new) == [
        ("busybox (Alpine)", "1.38.0-r9", "1.38.0-r13"),
        ("gone (Alpine)", "1-r0", "removed"),
        ("ifaddr (Python)", "not included", "0.2"),
    ]
    assert rebuild.differences(old, old) == []


def test_a_rebuild_is_only_published_after_the_tests():
    jobs = yaml.safe_load((ROOT / ".github/workflows/rebuild.yml").read_text())["jobs"]
    assert "test" in jobs["publish"]["needs"] and "if" not in jobs["publish"]
    tested = {(m["part"], m["platform"]) for m in jobs["test"]["strategy"]["matrix"]["include"]}
    built = {
        (step["id"], platform)
        for step in jobs["build"]["steps"]
        if step.get("id") in ("hub", "remote")
        for platform in step["with"]["platforms"].split(",")
    }
    assert tested == built


WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_rules(path):
    workflow = yaml.safe_load(path.read_text())
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        for step in job["steps"]:
            if uses := step.get("uses"):
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", uses), f"{name}: {uses} is not pinned to a commit"
                if uses.startswith("actions/checkout@") and name != "sync-dev":
                    assert step["with"]["persist-credentials"] is False, name
            assert "${{" not in step.get("run", ""), f"{name}: pass expressions to scripts through env"


def test_the_gate_needs_every_check():
    jobs = yaml.safe_load((ROOT / ".github/workflows/build.yml").read_text())["jobs"]
    publishing = {"images", "release", "notify-ha-apps", "sync-dev"}
    assert set(jobs["ci"]["needs"]) == set(jobs) - publishing - {"ci"}
