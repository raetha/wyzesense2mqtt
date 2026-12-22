"""The version of the hub and the remote, which release together."""

import os

VERSION = "4.1.0"

# What this image was built as, such as 4.1.0-dev.2 for a test build (set by the Dockerfiles).
BUILD = os.environ.get("WS2M_BUILD") or VERSION
