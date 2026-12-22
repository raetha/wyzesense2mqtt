#!/usr/bin/env bash
# Smoke-test a built image: scripts/test_image.sh hub|remote <image>
#
# hub:    the CLI tools load, and with a Home Assistant app's blank MQTT options the
#         entry point gets the broker from a stand-in Supervisor; options reach the hub.
# remote: the relay and its dependencies load.
# both:   the health check tells a running service from a stopped or hung one, and the test
#         suite passes with the image's own Python and packages (not with QUICK=1).
set -euo pipefail

part=${1:?usage: test_image.sh hub|remote <image>}
image=${2:?usage: test_image.sh hub|remote <image>}

py() { docker run --rm --entrypoint python3 "$image" "$@"; }

# The image's own health command: no file and an old one (a hang) fail, a fresh one passes.
check_health() {
    local cmd
    cmd=$(docker inspect -f '{{index .Config.Healthcheck.Test 1}}' "$image")
    docker run --rm --entrypoint sh -e CMD="$cmd" "$image" -c '
        f=/tmp/ws2m_healthy
        ! sh -c "$CMD" 2> /dev/null || { echo "FAILED: healthy without $f"; exit 1; }
        touch "$f"
        sh -c "$CMD" || { echo "FAILED: unhealthy with a fresh $f"; exit 1; }
        touch -d "2020-01-01 00:00:00" "$f"
        ! sh -c "$CMD" || { echo "FAILED: healthy with an old $f"; exit 1; }
    ' >&2
}
check_health

# What the image lacks (pytest, and for the remote what the hub's side of the tests needs) is added
# from outside; everything it has is its own.
run_test_suite() {
    local root deps wanted
    root=$(cd "$(dirname "$0")/.." && pwd)
    deps=$(mktemp -d)
    wanted=$(grep '^pytest==' "$root/requirements-dev.txt")
    if [ "$part" = remote ]; then
        wanted="$wanted $(grep -E '^(paho-mqtt|PyYAML)==' "$root/hub/requirements.txt" | tr '\n' ' ')"
    fi
    # shellcheck disable=SC2086
    python3 -m pip install -q --disable-pip-version-check --target "$deps" $wanted
    docker run --rm --entrypoint python3 -v "$root:/src:ro" -v "$deps:/deps:ro" -w /src \
        -e PYTHONPATH=/deps -e PYTHONDONTWRITEBYTECODE=1 "$image" -m pytest -q -p no:cacheprovider -o addopts=--tb=short
}
[ -n "${QUICK:-}" ] || run_test_suite

if [ "$part" = remote ]; then
    py __main__.py --help > /dev/null
    py -c "import frame_queue, remote, websockets, zeroconf"
    echo "remote image OK"
    exit 0
fi

py -m cli.dongle_tool --help > /dev/null
py -m cli.mqtt_tool --help > /dev/null

net="ws2m-test-$$"
data=$(mktemp -d)
cleanup() {
    docker rm -f "$net-supervisor" "$net-hub" > /dev/null 2>&1 || true
    docker network rm "$net" > /dev/null 2>&1 || true
}
trap cleanup EXIT
docker network create "$net" > /dev/null

docker run -d --name "$net-supervisor" --network "$net" --network-alias supervisor \
    --entrypoint python3 "$image" -c '
import http.server, json
class Supervisor(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/services/mqtt" and self.headers.get("Authorization") == "Bearer good"
        self.send_response(200 if ok else 400)
        self.end_headers()
        broker = {"host": "core-mosquitto", "port": 1883, "username": "addons", "password": "x"}
        self.wfile.write(json.dumps({"result": "ok", "data": broker} if ok else {"result": "error"}).encode())
http.server.HTTPServer(("", 80), Supervisor).serve_forever()
' > /dev/null

# The WS2M Hub app's default options (Supervisor always writes all of them).
cat > "$data/options.json" << 'JSON'
{
  "mqtt_host": "", "mqtt_port": 1883, "mqtt_username": "", "mqtt_password": "",
  "mqtt_client_id": "ws2m", "mqtt_clean_session": false, "mqtt_keepalive": 60,
  "self_topic_root": "ws2m", "hass_topic_root": "homeassistant", "hass_discovery": true,
  "dongle": "auto", "hub_ws_enabled": false, "log_level": "INFO"
}
JSON
chmod 755 "$data"

# start_hub <supervisor token> <text to wait for in the log>
start_hub() {
    docker rm -f "$net-hub" > /dev/null 2>&1 || true
    docker run -d --name "$net-hub" --network "$net" -e SUPERVISOR_TOKEN="$1" \
        -v "$data/options.json:/data/options.json:ro" "$image" > /dev/null
    for _ in $(seq 30); do
        if docker logs "$net-hub" 2>&1 | grep -F -- "$2" > /dev/null; then return 0; fi
        sleep 1
    done
    echo "FAILED: '$2' never appeared in the hub's log:" >&2
    docker logs "$net-hub" >&2
    docker logs "$net-supervisor" >&2
    exit 1
}

start_hub good "WyzeSense2MQTT $(py -c 'import ws2m_version; print(ws2m_version.BUILD)') starting"
start_hub good "Mosquitto detected — connecting to core-mosquitto:1883"
start_hub good "Could not reach MQTT broker core-mosquitto:1883"
start_hub refused "Supervisor offered no MQTT broker"

# Options that are false or look like a number arrive as they were entered.
sed -i 's/"mqtt_host": ""/"mqtt_host": "broker"/; s/"mqtt_password": ""/"mqtt_password": "0012"/; s/"hass_discovery": true/"hass_discovery": false/' \
    "$data/options.json"
echo 'import config; c = config.load_config()[0]; print(c["mqtt_password"], c["hass_discovery"], c["mqtt_port"])' > "$data/main.py"
got=$(docker run --rm -v "$data/options.json:/data/options.json:ro" -v "$data/main.py:/app/__main__.py:ro" "$image" | tail -1)
if [ "$got" != "0012 False 1883" ]; then
    echo "FAILED: the app's options arrived as: $got" >&2
    exit 1
fi
echo "hub image OK"
