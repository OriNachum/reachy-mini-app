#!/usr/bin/env bash
# Transient handoff guard — runs on the CM4 via `systemd-run --user`
# (started by deploy/handoff_orchestrate.py on core, stopped after).
#
# Purpose: the droop lesson. If the core-side orchestrator dies mid-session
# (crash, reboot, panic), the CM4's CLI engine would stay stopped and the
# head would droop ~24° under gravity once torque is released. This guard
# watches the handoff lease: if its mtime goes stale (heartbeats stopped),
# it restores reachy-runtime.service — the boot torque-enabler — which
# re-holds the head.
#
# Invariants:
#   - never commands motion; the only action is starting the engine unit;
#   - exits cleanly when the lease is absent (clean handoff end);
#   - args: $1 = lease path, $2 = stale-after seconds.
set -u

LEASE="${1:-$HOME/.local/state/reachy/handoff-lease}"
STALE_AFTER="${2:-180}"
POLL_S=15

while true; do
    sleep "$POLL_S"

    if [[ ! -e "$LEASE" ]]; then
        # Lease gone = the orchestrator ended the session cleanly.
        exit 0
    fi

    now=$(date +%s)
    mtime=$(stat -c %Y "$LEASE" 2>/dev/null || echo 0)
    age=$(( now - mtime ))

    if [[ "$age" -gt "$STALE_AFTER" ]]; then
        echo "reachy-handoff-guard: lease stale (${age}s > ${STALE_AFTER}s) — restoring reachy-runtime" >&2
        systemctl --user start reachy-runtime.service
        rm -f "$LEASE"
        exit 0
    fi
done