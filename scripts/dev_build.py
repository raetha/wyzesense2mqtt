#!/usr/bin/env python3
"""Decide whether a push to dev publishes a test build, and which version it gets.

  python3 scripts/dev_build.py [--github] [--force]

A test build is published only when what the images contain changed since the last one, so nobody is
offered an update that installs the same thing again.  When that can't be told (no earlier build, a
registry or API problem, a rewritten dev), it is published anyway.

Versions are <next version>-dev.<n>: the expected next version from shared/ws2m_version.py, or the next patch
while that one is already released, and one more than the last test build of that version.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request

from release_notes import tag_exists, version

IMAGE = "raetha/ws2m-hub"
REGISTRY = "https://ghcr.io"
REPO = "raetha/wyzesense2mqtt"
SHIPPED = ("docker/", "hub/", "remote/", "shared/")
# GitHub lists at most this many files in a comparison
MAX_FILES = 300


def base_version(current: str, released: bool) -> str:
    if not released:
        return current
    major, minor, patch = current.split(".")
    return f"{major}.{minor}.{int(patch) + 1}"


def next_build(base: str, tags: list[str]) -> str:
    """One past the highest <base>-dev.<n> among *tags* (a leading v is accepted), or 1."""
    numbers = [int(m[1]) for tag in tags if (m := re.fullmatch(rf"v?{re.escape(base)}-dev\.(\d+)", tag))]
    return f"{base}-dev.{max(numbers, default=0) + 1}"


def ships(comparison: dict) -> bool:
    """True if a GitHub comparison changes what the images contain, or can't tell."""
    files = comparison.get("files", [])
    if comparison.get("status") == "identical":
        return False
    if comparison.get("status") != "ahead" or len(files) >= MAX_FILES:
        return True
    return any(name.startswith(SHIPPED) for f in files for name in (f["filename"], f.get("previous_filename", "")))


def _get(url: str, token: str | None = None, accept: str = "application/json") -> tuple[dict, str]:
    headers = {"Accept": accept} | ({"Authorization": f"Bearer {token}"} if token else {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return json.load(response), response.headers.get("Link", "")


class Registry:
    """Anonymous reads of a public image on ghcr.io."""

    def __init__(self) -> None:
        self._token = _get(f"{REGISTRY}/token?scope=repository:{IMAGE}:pull")[0]["token"]

    def tags(self) -> list[str]:
        tags: list[str] = []
        path = f"/v2/{IMAGE}/tags/list?n=1000"
        while path:
            page, link = _get(REGISTRY + path, self._token)
            tags += page["tags"] or []
            path = m[1] if (m := re.match(r"<([^>]+)>", link)) else ""
        return tags

    def commit_of(self, tag: str) -> str:
        """The commit an image was built from, from its org.opencontainers.image.revision label."""
        accept = ", ".join(
            f"application/vnd.{kind}+json"
            for kind in ("oci.image.index.v1", "docker.distribution.manifest.list.v2", "oci.image.manifest.v1")
        )
        manifest, _ = _get(f"{REGISTRY}/v2/{IMAGE}/manifests/{tag}", self._token, accept)
        if "manifests" in manifest:
            amd64 = next(m for m in manifest["manifests"] if m["platform"]["architecture"] == "amd64")
            manifest, _ = _get(f"{REGISTRY}/v2/{IMAGE}/manifests/{amd64['digest']}", self._token, accept)
        config, _ = _get(f"{REGISTRY}/v2/{IMAGE}/blobs/{manifest['config']['digest']}", self._token)
        return config["config"]["Labels"]["org.opencontainers.image.revision"]


def changed_since_last_build(registry: Registry) -> bool:
    last = registry.commit_of("dev")
    head = os.environ.get("GITHUB_SHA", "dev")
    out = subprocess.run(
        ["gh", "api", f"repos/{REPO}/compare/{last}...{head}"], capture_output=True, text=True, check=True, timeout=60
    )
    return ships(json.loads(out.stdout))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--github", action="store_true", help="also write publish and version to $GITHUB_OUTPUT")
    ap.add_argument("--force", action="store_true", help="publish even if nothing that ships changed")
    args = ap.parse_args()

    current = version()
    base = base_version(current, tag_exists(current))
    # Without the registry there is no number to continue from, so a failure here fails the job.
    registry = Registry()
    build = next_build(base, registry.tags())
    try:
        publish = args.force or changed_since_last_build(registry)
    except Exception as exc:
        print(f"could not compare with the last test build, publishing anyway: {exc}", file=sys.stderr)
        publish = True
    print(f"test build {build}" if publish else "nothing that ships changed since the last test build")
    if args.github:
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write(f"publish={'true' if publish else 'false'}\ntest_version={build}\n")


if __name__ == "__main__":
    main()
