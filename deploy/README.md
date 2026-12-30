# deploy/ — presence handoff (item 2)

The runtime runs on **core** (the dev box) and reaches the robot daemon
**over the network**; the CM4 receives **no persistent code** from the
handoff. The only handoff CM4-side artifact is a *transient* guard unit
started per handoff session. Design of record:
[`docs/handoff-design.md`](../docs/handoff-design.md) (rev 2, operator-reviewed).

> **One exception — the boot torque enabler** (below): the permanent-controller
> migration (D-M1) adds a minimal, *persistent* CM4 boot artifact so the head
> does not droop once the CLI engine is retired. It is not part of the handoff
> and is install-gated (a robot-state change).

## Pieces

| File | Role |
|---|---|
| `handoff_orchestrate.py` | Core-side orchestrator: lease → guard → stop engine → run runtime (SessionFlow path) → heartbeat → guaranteed restore. `--target physical` for the robot, `--target sim` for the MuJoCo lane. |
| `cm4_guard.sh` | Transient CM4 guard (`systemd-run --user`): if the handoff lease goes stale (core died), restores `reachy-runtime.service` — the boot torque-enabler re-holds the head. Never commands motion. |

## Boot torque enabler (migration D-M1 — NOT part of the handoff)

| File | Role |
|---|---|
| `cm4_boot_torque.sh` | CM4 oneshot: waits for the daemon, then enables torque via the daemon's **HTTP motor-mode endpoint** (`POST /api/motors/set_mode/enabled`) — equivalent to the SDK's `enable_motors()` (both reach `backend.set_motor_control_mode(Enabled)`), but needs no SDK client and no media pipeline. **Torque only: no `wake_up`, no trajectory.** Strictly best-effort (always exits 0; never blocks boot). |
| `reachy-boot-torque.service` | System oneshot unit (`User=pollen`, `After=reachy-backend-init.service`, `WantedBy=multi-user.target`) that runs the script at boot. |

**Why it exists (Gap 1).** The wireless CM4 daemon boots with
`motor_control_mode=disabled` and `--no-wake-up-on-start`; the CLI engine
(`reachy-runtime.service`) is the *only* thing that calls `enable_motors()` at
startup. With the engine retired (the migration's end state), nothing would
torque the head at boot and it would droop ~24°. This oneshot is the boot
droop backstop. Torque is daemon-held and survives the oneshot's exit.

**Mechanism — why HTTP, not the SDK (changed 2026-12-29 at install,
measured).** The enabler torques via the daemon's HTTP motor-mode endpoint
(`POST /api/motors/set_mode/enabled`), *not* the `reachy_mini` SDK. The two are
equivalent — the SDK's `enable_motors()` sends `SetTorqueCmd(on=True, ids=None)`,
whose daemon handler (`daemon/commands.py`) calls
`backend.set_motor_control_mode(Enabled)`, the exact same backend call the HTTP
router (`daemon/app/routers/motors.py`) makes. The HTTP path is used because the
SDK's `ReachyMini()` constructor eagerly builds a WebRTC media pipeline that
requires the `webrtcsrc` GStreamer Rust element, which is **not installed on this
CM4** (measured 2026-12-29: *"Failed to create webrtcsrc element"*) — so the SDK
path cannot connect there at all, while the enabler only needs torque. Torque does
not require media (verified: `set_motor_control_mode` has no media dependency in
any backend; the daemon sets it at startup with no media client). The HTTP path
needs no SDK, no GStreamer, and no venv — just `curl`, which the script already
uses.

**Safety.** It enables torque and commands **no motion** — `wake_up` is physical
head motion the vendor plays so the *engine* can move the head
(`media_client.py:622-639`); a static holder does not play it. Any failure is
logged and ignored (exit 0), so a not-yet-ready daemon or a refused request can
never wedge boot.

**Install (GATED — robot-state change; operator go required).** Not installed by
this PR. To install on the CM4:

```bash
# copy artifacts (from a checkout on the CM4, or scp)
sudo install -m 0755 deploy/cm4_boot_torque.sh /usr/local/bin/reachy-boot-torque.sh
sudo install -m 0644 deploy/reachy-boot-torque.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable reachy-boot-torque.service
# verify: reboot (or `sudo systemctl start reachy-boot-torque.service`), then
#   systemctl status reachy-boot-torque.service   # expect "active (exited)"
#   curl -s http://localhost:8000/api/motors/status   # expect {"mode":"enabled"}
```

Rationale + the droop/hand-back contract: [`docs/migration-permanent-controller.md`](../docs/migration-permanent-controller.md).

## App supervision (migration D-M3 — NOT part of the handoff)

| File | Role |
|---|---|
| `reachy-app.service` | Thor **user** service (runs as `thor`, linger enabled): runs the app via the venv python with `Restart=on-failure` + boot autostart. Loads the operator env file via `EnvironmentFile=` and sets `GST_PLUGIN_PATH`. |

**Why it exists (D-M3).** The app is becoming the *permanent controller*
(replacing the CM4 CLI engine). D-M3 makes it a supervised service — restart
on crash, autostart at boot. This **revisits D4** (operator-started →
autostart); the operator confirmed D-M3 on 2026-12-29.

**Safety + sequencing (read this before enabling).** The unit is *prepared*
here; **enablement is a gated switchover coordinated with engine retirement
(Phase 2).** The app and the engine are **mutually exclusive** (media is
single-consumer; the handoff stops the engine to run the app), so enabling app
autostart while the engine is live would mean two controllers. The switchover
(operator go) stops + disables `reachy-runtime.service` (CM4) **and** enables +
starts `reachy-app.service` (Thor) *together*. The CM4 boot torque enabler
(D-M1) holds the head at boot regardless, so a late app start is never a droop
risk.

**Install (GATED — robot-state change; operator go required).** Not installed
by this PR. On Thor, as `thor`:

```bash
install -m 0644 deploy/reachy-app.service ~/.config/systemd/user/
systemctl --user daemon-reload
# enable+start ONLY as part of the Phase 2 switchover (see above) — never while
# the CM4 engine is still the controller:
#   systemctl --user enable --now reachy-app.service
```

**Config notes.**
- `REACHY_APP_HOST`, keys, and feature toggles come from
  `~/.config/reachy-app/reachy-app.env` (config-only — the unit hardcodes no
  IP/URL; a test enforces this).
- For the permanent-controller role the operator sets the posture in the env
  file (e.g. `PHASE1_FEATURE_TORQUE_HOLD=on` so the app holds torque;
  `PHASE1_FEATURE_DEMO_MOTION` stays `off`). The enabler is the boot backstop
  either way.
- A user unit cannot order after `tailscaled`; the app reaches the daemon over
  tailscale and self-heals via `Restart=` until the link is up.

**Optional CM4 watchdog** — deferred (not in this PR). Daemon-side torque
persistence + the D-M1 enabler already cover the droop case.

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

- No boot autostart of the *runtime* (operator-started per session — D4; D-M3
  supervision revisits this). The boot torque enabler above is a separate,
  migration-owned CM4 boot service — the one persistent CM4 artifact.
- No code delivery to the CM4 (the guard is uploaded per session to the
  user-private state dir `~/.local/state/reachy/`, never `/tmp`, and is
  removed after; nothing is installed or enabled on the robot).
- No motion: the runtime child owns all motor behavior (SessionFlow +
  the phase1 motion discipline); the orchestrator only manages which
  controller exists.
- `PHASE1_SPOOL_DIR` — **O1 RESOLVED (2026-12-30, §10 entry 68): Thor-local
  spool** (`/home/thor/.local/state/reachy-spool`; sshfs rejected — a dropped
  mount is a silent failure). Uncomment on operator go; until then the spool
  routes answer "not configured", the safe default.

## Validation status

- Unit tests: `tests/test_handoff_orchestrate.py` (ordering, heartbeat
  trip, sim isolation, guard script content) — part of the repo suite.
- Sim daemon smoke: `reachy-mini-daemon --sim --headless` verified
  2026-12-27 (`state=running`, motors `enabled`, loopback bind, graceful
  shutdown).
- Physical waves (V2 handoff + crash drill, V3 audio) require operator
  go — see the design doc's validation plan.