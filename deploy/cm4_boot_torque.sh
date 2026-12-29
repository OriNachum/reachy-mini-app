#!/usr/bin/env bash
# reachy-boot-torque — oneshot boot droop backstop (migration D-M1 / Gap 1).
#
# WHY: the wireless CM4 daemon boots with motor_control_mode=disabled and
# --no-wake-up-on-start. The CLI engine (reachy-runtime.service) is the only
# thing that calls enable_motors() at startup. Once the engine is retired (the
# migration's end state), nothing would torque the head at boot and it would
# droop ~24° under gravity. This oneshot is the replacement: wait for the
# daemon, enable torque, exit. Torque persists daemon-side after we exit
# (verified: torque is daemon-held, survives client death).
#
# WHAT IT DOES NOT DO: it does NOT play wake_up and commands NO trajectory.
# wake_up is physical head motion — the vendor plays it so the ENGINE can move
# the head out of sleep mode (root cause: reachy-mini-cli media_client.py
# :622-639, live 2026-08-11). A static holder only needs torque to resist
# gravity; adding wake here would be unauthorized motion. enable_motors()
# holds the pose; nothing moves.
#
# PATTERN: mirrors the vendor's own boot torque-up (reachy-mini-cli
# sdk_transport.py:348-363) — construct, acquire media if released, enable.
#
# SAFETY: strictly best-effort. A not-yet-ready daemon, a missing SDK, or any
# error is logged and we exit 0 — this must NEVER block boot or hold the robot
# hostage. The log line states the outcome; the unit stays "active (exited)".
set -u

# The CLI venv carries the reachy_mini SDK on this CM4 (verified 2026-12-29).
# Overridable so the unit need not hardcode a user-specific path.
ENABLER_PYTHON="${REACHY_ENABLER_PYTHON:-/home/pollen/git/reachy-mini-cli/.venv/bin/python}"
# Daemon readiness probe (localhost; the daemon is co-located on the CM4).
DAEMON_PROBE="${REACHY_DAEMON_PROBE:-http://localhost:8000/api/daemon/status}"
WAIT_TIMEOUT_S="${REACHY_ENABLER_WAIT_TIMEOUT_S:-90}"

log() { printf 'reachy-boot-torque: %s\n' "$*"; }

# 1) Wait for the daemon to answer (it may still be coming up when we run).
deadline=$(( $(date +%s) + WAIT_TIMEOUT_S ))
ready=0
while [ "$(date +%s)" -lt "$deadline" ]; do
    if curl -sf --max-time 3 "$DAEMON_PROBE" >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 2
done
if [ "$ready" -ne 1 ]; then
    log "daemon not ready within ${WAIT_TIMEOUT_S}s; not torquing (best-effort)"
    exit 0
fi

# 2) Enable torque via the SDK. Best-effort: never fail the boot.
if [ ! -x "$ENABLER_PYTHON" ]; then
    log "python interpreter missing ($ENABLER_PYTHON); not torquing (best-effort)"
    exit 0
fi

"$ENABLER_PYTHON" - <<'PY'
import sys


def warn(msg: str) -> None:
    print(f"reachy-boot-torque: {msg}", file=sys.stderr)


try:
    from reachy_mini import ReachyMini
except Exception as err:  # noqa: BLE001
    warn(f"SDK not importable ({err}); not torquing (best-effort)")
    sys.exit(0)

try:
    mini = ReachyMini()
except Exception as err:  # noqa: BLE001
    warn(f"could not connect to daemon ({err}); not torquing (best-effort)")
    sys.exit(0)

# Mirror sdk_transport.py: acquire media only if it is released (a oneshot has
# no other claim; we exit right after, returning it to the daemon's refcount).
try:
    if getattr(mini, "media_released", False):
        acquire = getattr(mini, "acquire_media", None)
        if acquire is not None:
            acquire()
except Exception as err:  # noqa: BLE001
    warn(f"acquire_media failed (continuing to torque): {err}")

try:
    enable = getattr(mini, "enable_motors", None)
    if enable is not None:
        enable()
        print("reachy-boot-torque: torque enabled (motors enabled)")
    else:
        warn("SDK exposes no enable_motors; not torquing (best-effort)")
except Exception as err:  # noqa: BLE001
    warn(f"enable_motors failed ({err}); head may droop until a controller connects")

# Always exit 0: a boot droop backstop must never block boot on its own failure.
sys.exit(0)
PY

exit 0