<!-- Durable copy of the reviewed design (rev 2). Review: PR #9.
     Source of truth for operator decisions D1-D4, O1. -->

# Presence handoff + deployment design — REVISION 2

**Status: DESIGN APPROVED (operator) — nothing installed on the robot.**
Approvals: 2026-12-27 rev-1 recommendations (all) + rev-2 target revision;
2026-12-28 D4 confirmed. Decisions D1–D4 settled; O1 RESOLVED 2026-12-30 (Thor-local spool; §10 entry 68). Physical waves
(V2/V3) remain gated on operator go.
Rev 2 date: 2026-12-27. Rev 1 (2026-12-27): CM4 unit deploy (Placement B),
approved by operator with all recommendations (D1 git-based delivery,
D2 voice-out deferred, D3 conflict drop-in approved, O1 spool locality
open). **Rev 2 supersedes the target** by operator directive the same day:
*"On blocks — install on core and connect via network. We can also use
the simulation mujoco."* — i.e. the CM4-side blockers (disk 90%, no uv,
Python 3.13) are sidestepped: the runtime runs on **core** (this machine,
verified: tailscale self = `100.95.106.3 core`) and reaches the robot
daemon **over the network**. Rev 1's safety values are kept: mutual
exclusion, the hand-back contract (never engine-off + detorqued
unattended), SessionFlow gating, review-before-deploy.

---

## 1. Facts verified for rev 2 (2026-12-27, read-only + bounded smoke)

| Fact | Value | Source |
|---|---|---|
| "core" identity | THIS machine (`ori-EliteMini-Series`); tailscale self = `core` @ 100.95.106.3 | `tailscale status --self` |
| Repo + venv on core | `/home/ori/git/reachy-mini-app` with working `.venv` (python 3.12, SDK ≥1.16) | workspace |
| Network path proven | calibration scripts ran the runtime side against `http://192.168.1.162:8000` (SessionFlow path, `connection_mode="network"`) over months of runs | §10 evidence |
| MuJoCo sim lane | `reachy-mini-daemon --sim --headless` → `state=running`, motors `enabled`, binds 127.0.0.1 (non-wireless configs stay loopback), graceful shutdown observed | smoke test 2026-12-27 (`/tmp/opencode/sim-daemon-smoke.log`) |
| mujoco package | 4.2.0 installed into the dev venv (additive, reversible) | pip install |
| Daemon sim flags | `--sim` (MuJoCo backend), `--mockup-sim` (lighter mock), `--headless`; `SimulationMode.MUJOCO` | SDK `daemon/app/main.py` |
| Physical robot | daemon holds `:8000`+`:8443` at 192.168.1.162; CLI engine `reachy-runtime.service` (user unit) drives it; `Conflicts=` pattern already in use there | rev-1 probes |
| Audio on core | `PHASE1_MIC_SOURCE=local` consumes core's own audio device (XVF3800 on core's USB) — NOT the robot's array; acoustic caveat inherited from D6 | `mic_source.py` |

Inherited (session-recorded, not re-verified): droop scare (~24° detorqued
unattended); engine `systemctl stop/start` empirically graceful; T1 live,
T2 partial, T11 not built.

## 2. Revised topology

```
core (this machine)                          CM4 robot (192.168.1.162)
┌─────────────────────────────┐              ┌──────────────────────┐
│ reachy_mini_app runtime     │  network     │ reachy-mini-daemon   │
│  REACHY_APP_HOST=…:8000    │◄────────────►│  :8000 / :8443       │
│  SessionFlow gate path      │   LAN IP     │                      │
│                             │   literal    │ reachy-runtime      │
│ handoff orchestrator        │──ssh──────►│  (CLI engine, user    │
│  stop engine → run → restore│  (T1 key)   │   unit) = boot       │
│  + heartbeat thread         │              │  torque enabler      │
└─────────────────────────────┘              └──────────────────────┘
                                              + TRANSIENT guard unit
                                                (lease staleness →
                                                 restore engine)
```

- **Runtime on core**, started per session (operator-started, see D4),
  connected via `REACHY_APP_HOST=http://192.168.1.162:8000` — the exact
  SessionFlow path already proven by every calibration run.
- **No persistent code on the CM4.** The only CM4-side artifact is a
  *transient* guard unit started via `systemd-run --user` per handoff and
  stopped after. Nothing is installed, enabled, or left behind on the
  robot. (Rev 1's CM4 unit + drop-in are withdrawn.)
- **Handoff = item-2 Stop model, orchestrator-driven:** stop engine →
  run → restore, with a crash-proof safety net (§3).
- **Sim lane:** a MuJoCo daemon on core's loopback gives a hardware-free
  test target for the same runtime + SessionFlow path (V0/V1 waves).

## 3. Handoff mechanism (lease + heartbeat + transient guard)

The droop lesson demands the engine be restored even if core dies
mid-handoff. Mechanism, all bounded:

**Orchestrator (core side, per handoff session), in order:**
1. Preflight: `ssh reachy` BatchMode OK; daemon healthy
   (`scripts/unit_health.py` gate against the target host).
2. Write **lease** on CM4: `~/.local/state/reachy/handoff-lease`
   (metadata: pid, start time, target). *Lease exists before the engine
   is ever stopped.*
3. Start **transient guard** on CM4:
   `systemd-run --user --unit=reachy-handoff-guard -- bash -c '<guard>'`.
4. Stop engine: `ssh reachy systemctl --user stop reachy-runtime`;
   verify `is-active` → inactive.
5. Launch runtime child: `REACHY_APP_HOST=… python -m reachy_mini_app.main`
   (SessionFlow: gate → acquire-if-at-rest → producer-wait → construct).
6. **Heartbeat thread**: every 60 s `ssh reachy touch <lease>` (bounded
   timeout). Heartbeat fails N consecutive times (default 3 = 180 s) →
   orchestrator kills the runtime child and goes to restore.
7. Wait child exit / signal (SIGTERM/SIGINT → terminate child, wait).
8. **finally (guaranteed, every path):** stop heartbeat → restore engine
   (`ssh reachy systemctl --user start reachy-runtime`, verify active) →
   stop guard unit → remove lease. If restore fails: loud journal +
   non-zero exit; the guard is the backstop.

**Guard (CM4 side, transient):** loop every 15 s; if lease absent → exit
(clean end). If lease mtime older than `STALE_AFTER` (default 180 s =
3 missed heartbeats) → `systemctl --user start reachy-runtime.service`
(the boot torque-enabler re-holds the head), remove lease, journal the
event. Guard never commands motion; its only write is starting the
engine.

**Failure modes (recorded, not papered):**
- Core crashes/panics mid-session → heartbeats stop → lease goes stale →
  guard restores engine within ~STALE_AFTER. Head re-held by the CLI
  engine. Bounded unattended window: ~3 min (vs unbounded in rev-1's
  manual model; rev 1's ExecStopPost covered clean exits only).
- Orchestrator dies between steps 2–4 (engine stopped, no runtime) →
  same stale-lease path restores the engine.
- Heartbeat thread dies but runtime lives → orchestrator kills runtime
  and restores (fail-safe direction: never two controllers).
- Guard itself killed → lease stays; next handoff's preflight detects
  stale lease/orphan guard unit and resets it (`systemctl --user
  stop/reset-failed reachy-handoff-guard`).
- Engine restored while runtime still running (double-controller) →
  impossible by construction: restore is only reached after the child
  exits, or after the orchestrator kills it (step 6).

Defaults: `HEARTBEAT=60 s`, `STALE_AFTER=180 s` — tunable via
orchestrator flags; both recorded in the handoff journal line.

## 4. Session wiring (unchanged from rev 1, now on core)

`REACHY_APP_HOST` set → SessionFlow path: health gate first (aborts
before any state-changing call if the daemon is unhealthy — covers T2's
dark-unit reality), media acquired exactly once if at rest, producer-wait
(wave-2 race), construct with explicit backend, release exactly once on
shutdown. Media acquire/release is also the media-layer half of mutual
exclusion: only one controller exists at a time, so the CLI engine's
face-detect camera and the runtime's WebRTC can never both own the
pipeline.

## 5. Audio

- **Mic:** `PHASE1_MIC_SOURCE=local` on core consumes core's own device
  (XVF3800 on core's USB). D6 caveat stands: this is not the robot's
  array; bring-up acoustics recorded. (The robot's mic stays available
  via the CM4 audio tee for the house-side senses skill — unchanged.)
- **Voice-out:** D2 stands (deferred to the audio wave; both stock
  backends ship in code).
- **Sim lane:** no audio hardware needed; speech loop testable with a
  stub/quiet mic source (`none`) or core's mic.

## 6. Delivery

- **Core:** the repo is already here; updates = `git pull` + venv sync.
  `mujoco` added to the dev venv for the sim lane (additive).
- **CM4: no delivery at all** — the guard is an inline bash string via
  `systemd-run`. Rev 1's git-clone-to-CM4 path is withdrawn.
- D1 (git-based, T11 later) stands for core; the T11 gating concern
  largely dissolves for this shape because no code lands on the robot.
  Recorded in §10 when the deviation is executed.

## 7. Validation waves (no motion without operator go)

- **V0 — sim static (core only, zero robot):** sim daemon up
  (`reachy-mini-daemon --sim --headless`, loopback); runtime against it;
  SessionFlow gate + routes (`/phase1/status`, `/phase1/mute`) answer;
  spool unconfigured → "not configured" (safe default until O1 — since
  resolved, §10 entry 68).
- **V1 — sim logic:** speech loop with stub/quiet mic; spool pipeline
  with a test proposal; bounded sim moves (MuJoCo — no physical risk)
  under the usual motion discipline.
- **V2 — physical handoff (operator go):** orchestrator full cycle against
  the real daemon: engine stopped → runtime up (motors enabled pin pose,
  no commanded trajectory) → engine restored; plus the crash drill
  (`kill -9` orchestrator mid-session → guard restores engine within
  STALE_AFTER; observe head held, journal event).
- **V3 — physical audio (operator go for speaker moments):** voice policy
  applies (melody / attentive-TTS rules).
- Item-3 calibration re-run stays gated on its open root cause — this
  design does not unblock it.

## 8. Rollback

- Core side: stop the orchestrator/runtime; nothing persists (no core
  services installed by this design; V0's sim daemon is manual).
- CM4 side: the guard is transient — `systemctl --user stop
  reachy-handoff-guard` + lease removal is total cleanup; the robot's
  units are never modified (rev 1's drop-in withdrawn).
- End state equals today: CLI engine drives, daemon healthy.

## 9. Decisions / open items

- **D4 — start mode: DECIDED (operator, 2026-12-28):** orchestrator is
  **operator-started per session** — no boot autostart on core, because a
  boot autostart that stops the robot's engine on every core reboot is
  aggressive. A managed service can be added later if wanted.
- **Physical host is config-only (operator directive, 2026-12-28):** *"We
  don't hardcode IP — only config."* The orchestrator carries NO built-in
  physical-host default. A physical session resolves the host from
  `--physical-host` (the flag wins) or the `REACHY_HANDOFF_PHYSICAL_HOST`
  env var, and fails fast if neither is set. The former hardcoded-LAN-IP
  residual (Sonar S1313/S5332 on `deploy/handoff_orchestrate.py`) is
  removed — not obfuscated, not suppressed. The sim lane's loopback host
  is unaffected.
- **D1/D2/D3/O1 from rev 1:** D1 stands (core); D2 stands (deferred);
  D3 withdrawn (no drop-in needed in this shape); **O1 RESOLVED 2026-12-30
  (§10 entry 68): Thor-local spool.** The runtime's spool is runtime/
  observational state (dry-run-only), NOT durable agent state; the durable
  models stay on orin. sshfs (spool-on-orin) was rejected on robustness — a
  dropped mount is a SILENT failure the consumer would miss. `PHASE1_SPOOL_DIR`
  = `/home/thor/.local/state/reachy-spool` on Thor (absolute path; systemd
  EnvironmentFile does not expand `~`); `PHASE1_HAT_DIR` stays unset until a
  hat is configured. Applying on Thor is gated on operator go.
- Tunables: `HEARTBEAT=60 s`, `STALE_AFTER=180 s` (defaults recorded).

## 10. Out of scope

Item-3 calibration re-run (blocked); learned movement (Phase-4 gate);
thor-side changes (gateway vision, spark lane — separate reviews); the
CLI engine's code (untouched — its unit is never modified in this shape);
house-side senses skill (unchanged).