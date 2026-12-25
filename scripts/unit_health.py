#!/usr/bin/env python3
"""Per-session unit health check (Phase 1 task T3).

Run this before any integration session against a Reachy Mini unit:

  1. HTTP ``/api/daemon/status`` answers and ``state`` is ``running``
  2. ``no_media`` is false (the media subsystem is enabled)
  3. the daemon's media server initialized at boot (``camera_specs_name`` set)
  4. the media half's TCP port answers — OR the unit is in the documented
     resting state (``media_released=true``: pipeline stopped, hardware free
     for direct access; a media session then POSTs ``/api/media/acquire``
     before constructing — see reachy-mini-cli/reachy/robot/media_client.py)

The documented failure mode this gate exists for: the HTTP half answers while
:8443 refuses because the media half never started. That is distinct from the
ordinary resting state (``media_released=true``), which is healthy.

Exit 0 = healthy, start the session. Exit 1 = unhealthy, do not start.

Usage: scripts/unit_health.py [base_url]
       (default: $REACHY_BASE_URL, else http://reachy-mini.local:8000)
"""

import json
import os
import socket
import sys
import urllib.request
from urllib.parse import urlparse

BASE = (
    sys.argv[1]
    if len(sys.argv) > 1
    else os.environ.get("REACHY_BASE_URL", "http://reachy-mini.local:8000")
)
_PARSED = urlparse(BASE)
HOST = _PARSED.hostname or ""
PORT = _PARSED.port or 8000
MEDIA_PORT = PORT + 443  # the media half listens on :8443 when HTTP is :8000


def unhealthy(reason):
    print(f"UNHEALTHY: {reason}")
    sys.exit(1)


try:
    with urllib.request.urlopen(f"{BASE}/api/daemon/status", timeout=5) as resp:
        status = json.load(resp)
except Exception as exc:  # the gate catches every transport failure
    unhealthy(f"{BASE}/api/daemon/status unreachable: {exc}")

if status.get("state") != "running":
    unhealthy(f"state={status.get('state')!r} (want 'running')")

if status.get("no_media"):
    unhealthy("no_media=true — media subsystem disabled on this unit")

if not status.get("camera_specs_name"):
    unhealthy("camera_specs_name unset — the media server never initialized")

_backend = status.get("backend_status", {})
if _backend.get("error"):
    unhealthy(f"backend_status.error set: {_backend['error']!r}")

released = status.get("media_released")
media_open = False
try:
    with socket.create_connection((HOST, MEDIA_PORT), timeout=3):
        media_open = True
except OSError:
    pass

if media_open:
    posture = "media up (pipeline running)"
elif released is True:
    posture = "at rest (released=true) — POST /api/media/acquire before a media session"
else:
    unhealthy(
        f"media port {MEDIA_PORT} refused while media_released={released!r} "
        "— the media half never started (the documented failure mode)"
    )

loop = _backend.get("control_loop_stats", {}).get("mean_control_loop_frequency")
loop_str = f"~{loop:.1f} Hz" if isinstance(loop, (int, float)) else "n/a"
print(
    f"HEALTHY: daemon v{status.get('version')} | state running | loop {loop_str} | "
    f"ready={_backend.get('ready')} (false-at-rest is the observed resting state — T4) | "
    f":{MEDIA_PORT} {'open' if media_open else 'refused (at rest)'} | {posture}"
)
