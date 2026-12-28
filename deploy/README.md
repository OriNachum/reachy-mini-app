# deploy/ — presence handoff (item 2)

The runtime runs on **core** (the dev box) and reaches the robot daemon
**over the network**; the CM4 receives **no persistent code**. The only
CM4-side artifact is a *transient* guard unit started per handoff session.
Design of record: [`docs/handoff-design.md`](../docs/handoff-design.md)
(rev 2, operator-reviewed).

## Pieces

| File | Role |
|---|---|
| `handoff_orchestrate.py` | Core-side orchestrator: lease → guard → stop engine → run runtime (SessionFlow path) → heartbeat → guaranteed restore. `--target physical` for the robot, `--target sim` for the MuJoCo lane. |
| `cm4_guard.sh` | Transient CM4 guard (`systemd-run --user`): if the handoff lease goes stale (core died), restores `reachy-runtime.service` — the boot torque-enabler re-holds the head. Never commands motion. |

## Safety invariants (the droop lesson)

- The lease is written **before** the engine is ever stopped.
- The engine is restored on **every** exit path (finally).
- Core crash mid-session → heartbeats stop → lease goes stale → the guard
  restores the engine within `--stale-after` seconds (default 180).
- Heartbeat failure trips the orchestrator → it kills the runtime and
  restores (never two controllers).
- Nothing here commands motion; the robot's units are never modified.

## Usage

**The physical host is config-only** (operator directive 2026-12-28: "We
don't hardcode IP — only config"). There is **no built-in default**: a
physical session resolves the host from `--physical-host` (the flag wins)
or the `REACHY_HANDOFF_PHYSICAL_HOST` environment variable, and fails fast
if neither is set. Set it in your environment (or shell profile); the
example IP below is illustrative only.

```bash
# The physical host is config-only — set it once (or pass --physical-host):
export REACHY_HANDOFF_PHYSICAL_HOST="http://<robot-host>:8000"

# see every action without executing any (safe first step)
.venv/bin/python deploy/handoff_orchestrate.py --target physical --dry-run

# physical robot session (operator start; T1 ssh key required)
.venv/bin/python deploy/handoff_orchestrate.py --target physical --mic local

# MuJoCo sim lane — no robot involved, loopback daemon (no host config needed)
.venv/bin/python deploy/handoff_orchestrate.py --target sim --manage-sim-daemon
```

Tunables: `--heartbeat 60` (seconds between lease touches),
`--stale-after 180` (guard threshold = 3 missed heartbeats by default).

## What this does NOT do

- No boot autostart anywhere (operator-started per session — D4).
- No code delivery to the CM4 (the guard is uploaded per session to the
  user-private state dir `~/.local/state/reachy/`, never `/tmp`, and is
  removed after; nothing is installed or enabled on the robot).
- No motion: the runtime child owns all motor behavior (SessionFlow +
  the phase1 motion discipline); the orchestrator only manages which
  controller exists.
- `PHASE1_SPOOL_DIR` stays unset until O1 (spool state locality) is
  decided — the spool routes then answer "not configured", the safe
  default.

## Validation status

- Unit tests: `tests/test_handoff_orchestrate.py` (ordering, heartbeat
  trip, sim isolation, guard script content) — part of the repo suite.
- Sim daemon smoke: `reachy-mini-daemon --sim --headless` verified
  2026-12-27 (`state=running`, motors `enabled`, loopback bind, graceful
  shutdown).
- Physical waves (V2 handoff + crash drill, V3 audio) require operator
  go — see the design doc's validation plan.