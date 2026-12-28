#!/usr/bin/env bash
# deploy/thor/supervise.sh — READ-ONLY health check for the Thor-side app posture.
#
# READ-ONLY contract: this script performs GETs only (daemon status, local
# controls page). No POST, no state change, no motion, no media acquire.
# The host pin comes from the operator config file — NEVER hardcoded here.
#
# Checks:
#   1. daemon reachable (GET /api/daemon/status)
#   2. state == "running"
#   3. backend_status.ready == true
#   4. motor_control_mode — when not enabled: NAMED droop warning
#      ("torque-off: droop risk ~24deg if left unattended")
#   5. media_released — report who holds the media (single-media-owner rule)
#   6. controls page :8042 on localhost (informational — the app may not be
#      running yet; supervise.sh is usable pre-start)
#
# Output: one JSON line + a human summary.
# Exit codes: 0 healthy | 1 unhealthy (reason named) | 2 config missing
#             | 3 missing tool (curl/python3)
#
# Usage: bash deploy/thor/supervise.sh [env-file]
#        (default env file: ~/.config/reachy-app/reachy-app.env)
set -euo pipefail

for tool in curl python3; do
  command -v "$tool" >/dev/null 2>&1 || { echo "UNHEALTHY: missing tool: $tool" >&2; exit 3; }
done

ENV_FILE="${1:-${REACHY_SUPERVISE_ENV:-$HOME/.config/reachy-app/reachy-app.env}}"
if [[ ! -f "$ENV_FILE" ]]; then
  echo "UNHEALTHY: config file not found: $ENV_FILE" >&2
  exit 2
fi

# Source the operator config so the host pin lives only in config (D-discipline:
# config-only hosts). set -a exports everything for the probes below.
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

HOST_PIN="${REACHY_APP_HOST:-}"
if [[ -z "$HOST_PIN" ]]; then
  echo "UNHEALTHY: REACHY_APP_HOST not set in $ENV_FILE" >&2
  exit 2
fi

STATUS_TMP="$(mktemp)"
trap 'rm -f "$STATUS_TMP"' EXIT

CURL_EXIT=0
curl -s --max-time 5 "$HOST_PIN/api/daemon/status" -o "$STATUS_TMP" || CURL_EXIT=$?

rc=0
python3 - "$STATUS_TMP" "$CURL_EXIT" "$HOST_PIN" <<'PY' || rc=$?
import json
import sys
import urllib.request

path, curl_exit, host_pin = sys.argv[1], int(sys.argv[2]), sys.argv[3]

problems = []
warnings = []
status = None
reachable = curl_exit == 0
if reachable:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            status = json.load(fh)
    except Exception:
        reachable = False
        problems.append("daemon answered but body is not valid JSON")
if not reachable and status is None:
    problems.append(f"daemon unreachable at {host_pin} (curl exit {curl_exit})")

state = running = ready = None
motor_mode = media_released = None
version = None
if isinstance(status, dict):
    state = status.get("state")
    version = status.get("version")
    backend = status.get("backend_status") or {}
    ready = backend.get("ready")
    motor_mode = backend.get("motor_control_mode")
    media_released = status.get("media_released")
    if state != "running":
        problems.append(f"state={state!r} (want 'running')")
    if ready is not True:
        problems.append(
            f"backend_status.ready={ready!r} (want true; note: ready=false was "
            "observed as the at-rest resting state — T4)"
        )
    if motor_mode != "enabled":
        warnings.append(
            f"motor_control_mode={motor_mode!r} — torque-off: droop risk "
            "~24deg if left unattended"
        )

# media ownership: report, do not judge (single-media-owner rule — a
# supervised session must never steal media from a running owner).
if media_released is True:
    media_owner = "at rest — no owner holds media (healthy resting posture)"
elif media_released is False:
    media_owner = (
        "media HELD by another owner (e.g. the presence engine) — "
        "single-media-owner rule: do not start a media session over it"
    )
else:
    media_owner = f"media_released={media_released!r} (unknown)"

# Controls page :8042 on localhost — informational, pre-start friendly.
app_page = "not-checked"
try:
    with urllib.request.urlopen("http://127.0.0.1:8042/", timeout=2) as resp:
        app_page = f"up (HTTP {resp.status})"
except Exception:
    app_page = "down (app not running locally, or not yet started)"

healthy = not problems
result = {
    "type": "supervise_health",
    "host_pin": host_pin,
    "daemon_reachable": reachable,
    "state": state,
    "backend_ready": ready,
    "motor_control_mode": motor_mode,
    "media_released": media_released,
    "media_owner": media_owner,
    "app_controls_8042": app_page,
    "daemon_version": version,
    "healthy": healthy,
    "problems": problems,
    "warnings": warnings,
}
print(json.dumps(result, sort_keys=True))

print()
print("=== supervise.sh summary ===")
print(f"host pin      : {host_pin} (from config)")
print(f"daemon        : {'reachable' if reachable else 'UNREACHABLE'}"
      + (f" (v{version})" if version else ""))
print(f"state         : {state}")
print(f"backend ready : {ready}")
print(f"motor mode    : {motor_mode}")
for w in warnings:
    print(f"  WARNING: {w}")
print(f"media owner   : {media_owner}")
print(f"app :8042     : {app_page}")
if problems:
    print("UNHEALTHY reasons:")
    for p in problems:
        print(f"  - {p}")
else:
    print("HEALTHY: daemon running, backend ready.")
sys.exit(0 if healthy else 1)
PY

exit "$rc"