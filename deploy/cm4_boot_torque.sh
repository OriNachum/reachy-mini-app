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
# gravity; adding wake here would be unauthorized motion. Enabling the motor
# control mode holds the pose; nothing moves.
#
# MECHANISM (changed 2026-12-29 at install, measured): torque is enabled via
# the daemon's HTTP motor-mode endpoint (POST /api/motors/set_mode/enabled),
# NOT via the reachy_mini SDK. The two are equivalent — the SDK's
# enable_motors() sends SetTorqueCmd(on=True, ids=None), whose daemon handler
# (daemon/commands.py) calls backend.set_motor_control_mode(Enabled), the exact
# same backend call the HTTP router (daemon/app/routers/motors.py) makes. The
# HTTP path is used because the SDK's ReachyMini() constructor eagerly builds a
# WebRTC media pipeline that requires the `webrtcsrc` GStreamer Rust element,
# which is NOT installed on this CM4 (measured 2026-12-29: "Failed to create
# webrtcsrc element"), so the SDK path cannot connect here at all. The HTTP
# path needs no SDK client and no media pipeline — torque does not require
# media (verified: set_motor_control_mode has no media dependency in any
# backend, and the daemon sets it at startup with no media client).
#
# SAFETY: strictly best-effort. A not-yet-ready daemon, a refused request, or
# any error is logged and we exit 0 — this must NEVER block boot or hold the
# robot hostage. The log line states the outcome; the unit stays "active
# (exited)".
set -u

# Daemon readiness probe (localhost; the daemon is co-located on the CM4).
# Overridable so the unit need not hardcode a host-specific value.
DAEMON_PROBE="${REACHY_DAEMON_PROBE:-http://localhost:8000/api/daemon/status}"
# Torque surface: the daemon's motor-mode endpoint. POST set_mode/enabled ==
# the SDK's enable_motors() (see MECHANISM above). Torque-only: this sets the
# motor control mode (position hold at the current pose); it plays no motion.
MOTOR_MODE_URL="${REACHY_MOTOR_MODE_URL:-http://localhost:8000/api/motors/set_mode/enabled}"
# Status surface: read back the mode to confirm the torque request took.
MOTOR_STATUS_URL="${REACHY_MOTOR_STATUS_URL:-http://localhost:8000/api/motors/status}"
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

# 2) Enable torque via the daemon's motor-mode endpoint (torque-only, no motion).
# Best-effort: a refused/failed request is logged and we exit 0 — never wedge boot.
if ! curl -sf --max-time 5 -X POST "$MOTOR_MODE_URL" >/dev/null 2>&1; then
    log "set_mode/enabled request failed; not torquing (best-effort)"
    exit 0
fi

# 3) Read the mode back to confirm the torque request took (best-effort logging;
#    never fail the boot on a verification hiccup).
mode="$(curl -sf --max-time 3 "$MOTOR_STATUS_URL" 2>/dev/null || true)"
case "$mode" in
    *'"mode":"enabled"'*)
        log "torque enabled (motors enabled)"
        ;;
    *)
        log "torque requested but mode not confirmed (status: ${mode:-unreachable}); head may droop until a controller connects"
        ;;
esac

# Always exit 0: a boot droop backstop must never block boot on its own failure.
exit 0