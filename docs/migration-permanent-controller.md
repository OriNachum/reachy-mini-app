<!-- PROPOSAL — awaiting operator review. Nothing applied; no robot state touched.
     Source of truth for decisions D-M1..D-M4. Supersedes nothing; builds on
     docs/handoff-design.md (rev 2) + the V2 handoff validation (§10 entry 64). -->

# Migration plan — reachy-mini-app as the permanent robot controller (retire the legacy engine)

**Status: PROPOSAL — prepared for operator review, NOT applied.**
Date: 2026-12-29. Builds on the V2 handoff validation (§10 entry 64): the app was
proven able to *be* the motion authority (torque-hold), the engine stopped + restored
cleanly, no droop. This plan is the path from "app can control" to "app is the
permanent controller" — and what that honestly costs.

**Operator decisions (recorded):** D-M2 **RESOLVED 2026-12-29 — accept static holder**
until the decision wave lands (no behavior port; matches the objective). D-M1 /
D-M3 / D-M4 remain open — Phase 0's read-only verification informs D-M1, and D-M3
revisits D4 (operator-started → autostart).

---

## 1. Goal and motivation

Operator objective (verbatim, deployment objective): *"The robot side or cm4 has the
daemon and support side, for top efficiency and responsiveness."*

Measured this session (2026-12-29, CM4 `reachy-mini`):

| Component | CPU | Role |
|---|---|---|
| `reachy behavior engine run` (user unit) | **164 %** | behavior/presence loop + boot torque enabler |
| `reachy-mini-daemon` | **101 %** | motor control, media, camera (the robot's core) |
| CM4 load (engine running) | **7.4 – 13.8** (4 cores) | — |
| CM4 load (engine stopped, app torque-hold) | **1.60** | near-idle |

The engine is the dominant CPU consumer. Retiring it moves the CM4 toward
*daemon + support only* (the objective) and drops load by ~5–8×. The mechanism to
do so safely is **validated** (§10 entry 64).

## 2. What the engine actually does — the honest cost

The engine (`reachy-runtime.service`, user unit, **enabled at boot**) has TWO roles:

- **(a) Boot torque enabler.** `docs/handoff-design.md` (rev 1/2) records it as the
  *"boot torque enabler"* — it energizes the motors at CM4 boot. Motors are NOT
  energized by default at boot; without the engine the robot is **detorqued → ~24°
  droop** (the inherited droop scare). *(To be verified in Phase 0: does the daemon
  energize motors at boot independently, or is the engine the sole enabler?)*
- **(b) Behavior / presence loop.** The vendor symbolic runtime (presence, reactions,
  expressions) — the robot's current observable behavior.

Retiring the engine loses **both**. The app replaces **(a)** via `torque_hold`
(`enable_motors()` — proven this session), but **not (b)**: the app's motion postures
only *hold/pin* (`demo_motion` is a sinusoidal scaffold, not rich behavior). The
app's real behavior home is the **decision / spool / proposer pipeline** — which is
*not configured* (`PHASE1_SPOOL_DIR` unset per O1, proposer dry-run, decider domain
blocked on a trained LoRA adapter — §10 entries 62–63).

## 3. The two gaps retirement forces you to fill

- **Gap 1 — Boot torque enabler (droop backstop).** After the engine is retired,
  *something* must energize the motors at CM4 boot or the robot droops on every boot.
  Candidates:
  - **(i)** a lightweight CM4 boot service that calls `enable_motors()` and holds
    (near-idle, ~load 0 — the same posture as the app's `torque_hold`); or
  - **(ii)** daemon config to energize motors at boot (if the daemon supports it —
    Phase 0 must verify); or
  - **(iii)** the app energizes them — **insufficient alone**: the app runs on *Thor*
    and is operator-started (D4, no autostart), so it cannot cover a CM4 boot.

  **Phase 0 verification (2026-12-29, read-only — Gap 1 CONFIRMED REAL; fix = option
  (i)).** The daemon (`reachy-mini-daemon.service`, launched `--no-autostart`) boots with
  `motor_control_mode=disabled` **and** `--no-wake-up-on-start` (vendor cli comments:
  `reachy/robot/sdk_transport.py:352`, `media_client.py:610`; observed on ReachyMiniOS
  v0.2.3 / daemon 1.9.0 — the USB daemon boots enabled, the wireless one does not).
  `reachy-backend-init.service` (system oneshot, `After=reachy-mini-daemon`) POSTs
  `/api/daemon/start?wake_up=true` → backend `running`, but does **not** torque. The
  **presence loop is what enables torque at startup** — `enable_motors()` →
  `_set_torque(True)` → `SetTorqueCmd` (`sdk_transport.py:358`; `media_client.py:615`
  logs "motors enabled (torque on)"). The engine/demo-mode *is* that presence loop. So
  retiring the engine with no replacement leaves the robot **detorqued at every boot →
  droop (~24°)**. Fix = **(i)**: a lightweight CM4 oneshot enabler calling `enable_motors()`
  after the daemon + backend-init (mirroring the vendor pattern), near-idle, reversible —
  a "support" service, consistent with the objective. (Torque-on alone suffices for a
  static holder: `enable_motors` pins the present pose, no target needed; `wake_up` /
  target-responsiveness is a Phase 3 behavior concern, not a droop concern.)
- **Gap 2 — Behavior.** Until the decision-model wave lands, the robot is a **static
  torque holder** (inert). If behavior is needed sooner: keep the engine (contradicts
  the objective) or port a minimal behavior into the app (a wave of its own).

## 4. Droop / hand-back contract (the safety core)

- **Torque persistence (VERIFIED this session).** Motor state is *daemon-side* and
  survives client death: a crashed or SIGTERM-stopped `torque_hold` app leaves the
  motors **enabled** (static hold, no droop). Confirmed: app SIGTERM → daemon still
  reported `motors: enabled` → no droop; engine restore took over cleanly.
- **The only droop paths** are an explicit `disable_motors()`, a motor-control-mode
  reset, or power loss. Retiring the engine does **not** introduce runtime droop
  (motors stay enabled while the app holds).
- **Boot is the exception** — motors default detorqued at boot. That is exactly
  **Gap 1**; the boot-enabler replacement *is* the droop backstop. **Do not retire the
  engine before Gap 1 is filled and verified.**
- **Crash backstop (replaces the transient handoff guard).** The handoff guard
  (lease staleness → engine restore) does not apply to a permanent controller.
  Replacement: run the app as a **systemd service on Thor** with `Restart=on-failure`
  (auto-restart → re-energize motors). In the crash gap the robot is a static hold
  (no droop). Optional hardening: a CM4-side watchdog that alerts / re-energizes if
  motor state drops.
- **Safe-stop procedure.** To detorque intentionally, call `disable_motors()` only
  while physically supporting the head in a safe pose — never leave it detorqued and
  unattended (the standing invariant).

## 5. Migration steps (phased — each with verify + rollback)

**Phase 0 — Prerequisites (read-only + code/config; NO robot state change).**
- ~~Verify the daemon's boot motor behavior~~ **DONE 2026-12-29 (read-only): daemon
  boots detorqued; the presence loop (not backend-init) torques — see §3 Gap 1.** This
  determined the Gap 1 fix → lightweight CM4 oneshot enabler (option i).
- Decide the Gap 1 mechanism (lightweight CM4 enabler vs daemon config).
- Decide app supervision (systemd unit on Thor, `Restart=on-failure`).
- Land the two code follow-ups from §10 entry 64 as small PRs (in scope, no motion-go):
  orchestrator SIGTERM handling (or `setsid`/`systemd-run` launch); app logging handler
  (INFO currently dropped).

**Phase 1 — App as permanent controller, engine kept as fallback (reversible).**
- Start the app on Thor with `PHASE1_FEATURE_TORQUE_HOLD=on` as a systemd service.
- Keep the engine unit **installed but stopped** (not disabled) — fallback.
- Verify: app holds torque, engine inactive, CM4 load drops, no droop.
- Rollback: restart the engine, stop the app. *(This is the validated V2 path in
  reverse — low risk.)*

**Phase 2 — Retire the engine (only after Gap 1 is filled + verified).**
- Stop + **disable** the engine unit (removes boot autostart).
- Install the Gap 1 boot torque enabler; verify it energizes motors at boot.
- Test (controlled CM4 reboot or enabler dry-run): motors energize at boot, **no
  droop**.
- Verify end state: CM4 = daemon + support, load ≈ daemon-only, app holds torque.
- Rollback: re-enable the engine.

**Phase 3 — Behavior wave (the endgame; gated on blocked prerequisites).**
- The app's decision / spool / proposer pipeline becomes the behavior home.
- Gated on: trained LoRA adapter, served decider domain, spool locality (O1), V3
  audio. Until then the robot is a static holder (or a minimal ported behavior).

## 6. Decision points for the operator

| # | Decision | Options |
|---|---|---|
| D-M1 | Gap 1 boot-enabler mechanism | **Phase 0 verified → recommend lightweight CM4 oneshot enabler** (`enable_motors` after daemon + backend-init, mirroring `sdk_transport.py:352-365`); daemon-config alternative not needed. Installing it is a robot-state change → gated (prepared in-repo, applied on operator go). |
| D-M2 | Behavior posture until the decision wave | **RESOLVED (operator, 2026-12-29): accept static holder** — no behavior port until the decision wave lands |
| D-M3 | App supervision | systemd service on Thor (`Restart=on-failure`) + optional CM4 watchdog; **revisits D4** (operator-started → autostart) |
| D-M4 | Sequencing | proceed with Phase 0 now (no robot state); gate Phase 1–2 on your review |

## 7. What this migration does NOT fix

- **See:** robot-side WebRTC video-RTP delivery (entry 61) — a vendor-daemon issue,
  independent of the engine.
- **Hear / speak:** the V3 audio wave (entry 53 receive defect; voice-out deferred, D2).
- **React / act coherently:** the decision-model wave (blocked prerequisites).
- This migration is about **who holds torque** and **CM4 efficiency** — not about
  perception or behavior capability.

## 8. Recommendation

The mechanism is validated and the objective (CM4 = daemon + support) is achievable.
But retiring the engine forces filling **Gap 1** (boot torque enabler — droop backstop)
and accepting **Gap 2** (static holder until the behavior wave). **Recommendation:**
proceed with **Phase 0** now (read-only verify + code follow-ups, no robot state), and
**gate the engine retirement (Phase 2) on Gap 1 being filled and verified** — never
retire the engine before the boot enabler is in place (boot droop risk). If you want
the CPU win immediately and accept an inert robot, Phase 1 is reversible and low-risk;
the full behavior return is Phase 3.