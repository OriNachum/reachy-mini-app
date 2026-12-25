# Phase 1 — Integrate (plan of record)

Companion to [`jetson-thor-socialvla.md`](jetson-thor-socialvla.md) §9 Phase 1 and [`phase0-validation.md`](phase0-validation.md). Stack: main ← PR #2 (plan, merged) ← PR #3 (Phase 0) ← **this PR**.

**Status (2026-12-25): proposal — D2 decided.** D2 was decided by the operator on 2026-12-25 (runtime lives in `reachy-mini-app`); D1, D3–D6 remain up for review in this PR. This PR contains no code — it is the plan of record Phase 1 will be built against.

## 1. Summary

Phase 1 makes the robot *talk and decide* — and nothing else. Four integrations and two pieces of machinery:

1. **Speech through lobes Realtime** — the backend already runs healthy on Thor (`lobes-realtime:thor`, measured in Phase 0). What is missing is the robot-side runtime wiring.
2. **Nemotron 3.5 Decision wired to the behavior engine** through the intent spool — restart the container that exited on Thor, calibrate on Thor, and close OQ-2 by measurement. The runtime itself grows inside this repo's scaffold (D2, decided).
3. **NFC hat configuration** — hat → config (instructions, voice, adapters, permissions); permissions only ever narrow.
4. **The OQ-7 seam built** — the spool transport that lets a Thor-hosted proposer reach a robot-side spool. The architectural keystone.
5. **Machinery:** minimal OTA (sign + version + rollback, demonstrated on one test artifact) and the jev-factory verifier eval suite (the pattern — its first model is untrained).

**What Phase 1 does NOT ship:** learned movement on hardware. The decider's output is *proposals* that flow through the spool and are validated by the deterministic engine — the CM4 backend's joint/velocity limits remain the final validator. A learned policy touches motors only after Phase 4's shadow gate. That gate is the plan's safety design working as intended, not a limitation of this phase.

## 2. Inputs from Phase 0 (measured, not assumed)

| Phase 0 finding | Phase 1 consequence |
|---|---|
| Engine host is the CM4 (control loop measured inside its daemon) | Spool/runtime placement is bounded; the CM4 is the final validator |
| Control loop measured ~45.05 Hz mean vs 50 Hz nominal | Every latency budget computes against the measured rate |
| Daemon lives on the CM4's WiFi (.162); the USB tether to `core` carries no data (power/console only) | §3's "tethered-first localhost" needs an amendment → D1 |
| Media half healthy at probe time (`:8000` + `:8443` both answer) | The wireless path is viable after pin + health checks (D1) |
| `model-gear-decider-general` **Exited (0) 7 weeks ago** on Thor | T8 is restart + calibrate + measure, not build-from-zero |
| Thor lobes realtime healthy; the gateway requires a Bearer key | The speech backend exists; secret handling is a task (T6) |
| `backend_status.ready=false`, `last_alive=null` | T4 establishes what `ready` requires |
| Mic routing unresolved (the XVF3800 on `core`'s USB) | D6's mic source is conditional on the operator's answer |
| **Unit went offline 2026-12-25 ~05:00 UTC** — last seen 5 m before the check; ping / ARP / `:8443` / Tailscale all dead, ~5.5 h after the successful probe | T2: unit power/reachability policy is a task before any deploy work |

## 3. Decisions (this PR)

### D1 — Transport: LAN with `wireless pin` + daemon HTTP

The measured topology overrides §3's same-box assumption: the daemon lives on the CM4's WiFi; the USB tether carries no data. Phase 1's control path is the LAN: `wireless pin` the unit's address to a stable alias, drive the daemon over HTTP (`REACHY_BASE_URL`), and re-run the media-health checks (`:8443` + `media_released`) before every integration session. Both halves were healthy at probe time; the offline event above makes the health check a standing precondition, not a one-time gate.

Proposed §3 amendment (one sentence): *"Phase 0 measurement amended this section: the daemon lives on the CM4's WiFi and the USB tether is power/console-only; Phase 1's control path is the LAN with `wireless pin` plus per-session media-health checks."*

### D2 — Architecture: the runtime lives in reachy-mini-app (decided 2026-12-25)

Phase 1 must explicitly choose (plan §9) where the runtime lives: extend `agent embody`, attach a separate decider process, or run both. **Decision (operator, 2026-12-25): the runtime lives in this repo — `reachy-mini-app`, built on the `ReachyMiniApp` scaffold** (entry point `reachy_mini_app.main:ReachyMiniApp`, controls page on `:8042`), running on the Pollen Robotics Reachy Mini platform. Rationale: the app base is the documented on-robot application — others can understand and pick it up; Phase 1 extends it rather than forking or replacing it. The CLI's `agent` seams (`attach`/`embody`) stay the reference pattern — the loop is AI-agnostic and a mind attaches externally — but the Phase 1 runtime ships inside reachy-mini-app. The decider attaches later as a *proposer* to the spool, not as a second media owner; one SDK media owner at a time stays the conservative rule.

### D3 — Speech path

Runtime → Thor gateway `/v1/realtime` via the documented split-deployment override (`REACHY_REALTIME_URL` as a `ws(s)://` URL), Bearer key via `REACHY_REALTIME_API_KEY`. The voice-out path to the robot's speaker is **a path to establish** (T7): whether the daemon exposes a speaker endpoint or the audio lives unit-side is decided by measurement, not assumption. Known gap carried: lobes' English voice is text-only today; a voice decision is needed before T7 ships voice.

### D4 — Decider on Thor

Restart `model-gear-decider-general`; smoke `POST /v1/systemone` (the documented serving path); calibrate **on Thor** — a Clef NVFP4 build is recorded mis-calibrated on AGX Thor, so calibration is measured, not assumed; measure the event-driven latency budget. **Exit: OQ-2 closed by measurement.**

**Measurement update (2026-12-25, T8):** the restart was executed but the container cannot boot under the current GPU state — vLLM's boot-time free-memory check fails (6.4 GiB free of 122.8 GiB vs 49.1 GiB required at `DECIDER_GPU_MEM_UTIL=0.40`); the GPU is held by other `VLLM::EngineCore` workloads (`mjolnir-vllm`, up 10 days). Two corrections to the plan's assumptions: (1) this container serves **Clef W4A16** (`culture-dev/clef-27b-GPTQ-W4A16-g64`), not Nemotron; (2) Nemotron's `decider:general` is served by mesh member **orin** — the gateway smoke `POST /v1/systemone` returned 200 (`structured_decision`; wall-clock 0.704 s / 0.247 s) via mesh-forwarding, proving the end-to-end serving path (gateway → mesh → decider). The 2026-11-02 clean stop of this container coincides with a `pre-super-worker` compose backup (inference; actor unverified). **OQ-2 is NOT closed:** Thor-local calibration + latency budget need the GPU contention resolved first. Operator decision needed: free the GPU for a Thor decider, adopt orin as the decider host (the mesh path already works), or re-plan the memory-util config. Interim hygiene: the crash-looping container was stopped (returned to Exited; exit code 1 from the killed restart cycle vs the original clean 0).

**Operator decision (2026-12-25): the decider host is orin, for now.** The mesh path is proven end-to-end (gateway → orin's `decider:general`, Nemotron NVFP4 8B, smoke 200 `structured_decision`, 0.704 s / 0.247 s), and Orin carries recorded calibration + latency measurements for this build (docs: ops questions near-calibrated, t=1.14; Nemotron 8B medians ~177.6–213.0 ms). **OQ-2 is closed against the adopted host** by those recorded measurements + today's live smoke; a fresh probe-set calibration run on orin is deferred as optional hardening (bounded task, not a gate). **Placement roadmap (operator):** after the fleet migration, move qwen to spark; after Thor upgrades to 7.2, put the decider on Thor (version string recorded as given). The Thor Clef W4A16 container stays stopped until then.

### D5 — Spool seam (builds OQ-7)

The spool is documented local-only ("none (feeds + spool)"); Phase 1 builds the transport. **Proposal: ssh-mounted dir for bring-up** (fastest, no daemon code change, a documented option), with the **daemon HTTP extension as the hardening target** (a CM4 change, deferred until after exit) and the **forwarded socket rejected** (most moving parts for the same guarantee). The final mechanism is settled in T9 with invariant tests. Invariants that do not move with the mechanism: the spool is proposer-only; the CM4 backend limits remain the final validator; a proposal that fails validation is escalated/abstained, never executed.

### D6 — Runtime placement: core bring-up first, then a unit-deploy slice

- **Placement A (core, no unit code deploy):** the runtime (this repo's `ReachyMiniApp` scaffold) runs on `core` with `REACHY_BASE_URL` → `http://192.168.1.162:8000` — the documented dev-box pattern. It proves the seam + speech-loop logic without touching the unit. The mic source is conditional on the operator's routing answer; if `core`'s XVF3800 is not the robot's array, Placement A hears through `core`'s mic (a bring-up acoustics caveat, recorded).
- **Placement B (unit deploy, native audio):** the runtime runs on the CM4 — native mic + speaker. This is the "deploy onto the Reachy Mini unit" slice; it is gated on T1 (operator access), T2 (reachability policy) and T11 (OTA machinery for delivery).

Sequence: A then B. A de-risks the logic; B makes the robot hear and speak natively.

## 4. Before / after

| Layer | Before (measured today) | After (Phase 1 exit) |
|---|---|---|
| Speech | Runtime exists; mic streams to lobes `/v1/realtime` in principle; no sustained two-way conversation | Robot talks and listens through lobes realtime via Thor (native audio via Placement B) |
| Decision | Decider container exited 7 weeks; no wiring | Decider serves on Thor (`/v1/systemone`), calibrated + latency-measured (OQ-2 closed), proposes intents |
| Seam | Spool local-only, "none (feeds + spool)" | Transport built + invariant-tested (OQ-7 resolved); proposer-only; CM4 limits final |
| Hats | NFC hats documented; config-loading mechanism unbuilt | Hat swap changes the active config (instructions, voice, adapters, permissions); permissions only narrow |
| Delivery | No OTA machinery (a plan requirement only) | Sign + version + rollback demonstrated on one test artifact |
| Verifier | jev-factory pattern documented; first model untrained | Eval suite runs against the decider; gates calibrated (propose / explain / escalate / abstain) |
| Unit access | No SSH key installed; factory password unchanged; unit went offline during planning | Key installed, password changed (operator), reachability policy established |

## 5. Architecture

```mermaid
flowchart LR
  subgraph CM4["Reachy Mini CM4 (.162) — stays daemon-only in Placement A"]
    D["daemon v1.9.0<br>:8000 HTTP · :8443 media"]
    B["50 Hz backend<br>measured ~45 Hz · limits = final validator"]
    M["motors · speaker · mic array"]
    D --- B --- M
  end
  subgraph CORE["core (.140) — Placement A"]
    R["reachy-mini-app runtime<br>spool + validation bridge<br>REACHY_BASE_URL → .162"]
    MIC["mic source (routing answer pending)"]
  end
  subgraph THOR["thor (.146)"]
    G["lobes gateway (Bearer key)"]
    RT["realtime — healthy"]
    DEC["decider /v1/systemone<br>restart + calibrate (D4)"]
  end
  MIC --> R
  R -- "ws /v1/realtime (D3)" --> G
  G --> RT
  DEC -- "proposals via ssh-mount (D5)" --> R
  R -- "daemon HTTP commands" --> D
```

Proposal path: decider (Thor) → spool (core, ssh-mount) → runtime validates → daemon HTTP → CM4. Out-of-bounds rejection is tested in T9; no learned policy touches motors in this phase. Voice-out to the robot's speaker (T7) and Placement B's native audio close the loop on the hardware side.

## 6. Workstreams and tasks

**WS1 — Access & readiness**

- **T1** *(operator, interactive)*: install the SSH key on the CM4 + change the `pollen` factory password — `wireless find` → `ssh` → `passwd` → `authorize`, in the guide's order. Gates Placement B.
- **T2**: unit power/reachability policy. The offline event (2026-12-25 ~05:00 UTC) is recorded; establish the sleep/power behaviour so the unit is reliably reachable for integration. *Acceptance:* the unit stays reachable across an integration session; the policy is written down.
- **T3**: `wireless pin` + per-session media-health checks (D1). *Acceptance:* a stable alias resolves; `:8000` + `:8443` + `media_released` are checked before sessions.
- **T4**: backend-ready state. *Acceptance:* what `ready` requires is documented; the idle engine posture is decided.

**WS2 — Speech**

- **T5**: §3 amendment + plan sync (docs only).
- **T6**: speech bring-up on `core` (Placement A). *Acceptance:* a scripted utterance earns a lobes-synthesised reply through Thor's realtime; latency is logged against the 45 Hz budget.
- **T7**: voice-out to the robot's speaker (mechanism to establish; the unit-side slice is gated on T1). *Acceptance:* the robot's speaker produces lobes-synthesised voice; the voice decision is made (English gap).

**WS3 — Decision + seam**

- **T8**: decider restart + calibration on Thor (D4). *Acceptance:* `/v1/systemone` smoke passes; calibration is measured on Thor; the latency budget is recorded → **OQ-2 closed**.
- **T9**: spool seam build + invariant tests (D5). *Acceptance:* a proposal flows decider → spool → runtime → daemon HTTP; an out-of-bounds proposal is rejected in test; the proposer-only invariant holds; the mechanism is documented (ssh-mount bring-up, HTTP-extension target) → **OQ-7 resolved**.

**WS4 — Hats**

- **T10**: NFC hat config mechanism. *Acceptance:* a hat swap changes the active config; permissions only narrow; hat-selected adapters/voices resolve by name.

**WS5 — Machinery**

- **T11**: minimal OTA (sign + version + rollback). *Acceptance:* one test artifact is signed, delivered, and rolled back.
- **T12**: verifier eval suite (jev-factory pattern). *Acceptance:* the suite runs against the decider; gates are calibrated; the first model remains honestly untrained.

## 7. Exit criteria

From the plan (§9): the robot talks through lobes realtime; the decision model proposes intents through the spool; swapping a hat changes the active configuration.

Phase 0 additions: OQ-2 closed by measurement on Thor; the OQ-7 seam built + invariant-tested; OTA machinery demonstrated; the unit reachability policy established (T2).

## 8. Risks and carried open items

- Mic routing (operator item) decides Placement A's mic source; if `core`'s array is not the robot's, A's audio is bring-up-grade only.
- Bearer-key distribution is secret handling, not a config afterthought.
- English voice is text-only today → the voice decision gates T7's voice.
- All latency math uses the measured ~45 Hz, not the 50 Hz nominal.
- Single media owner: the speech session + decider contention rule must be explicit (T9).
- sshfs fragility is real → the HTTP-extension migration is the hardening target (D5).
- jev-factory's first model is untrained → T12 builds the pattern, not a finished verifier.
- The unit went offline during planning → T2 precedes any deploy work; T1's access flow assumes a reachable unit.
- `wireless find` could not see the unit only because it was offline — the probe path itself is sound (the raw `/api/daemon/status` succeeded at probe time).

## 9. References

- [`phase0-validation.md`](phase0-validation.md) — every measured input above.
- [`jetson-thor-socialvla.md`](jetson-thor-socialvla.md) §3 (transport), §9 (phases), §10 (open questions).
- `reachy-mini-cli/docs/operating-reachy.md` — wireless flow, env table (`REACHY_BASE_URL`, `REACHY_REALTIME_URL`, `REACHY_REALTIME_API_KEY`, `REACHY_TTS_URL`), single-owner rule, sleep/state modes.
- `lobes-cli/docs/decider.md` — `/v1/systemone`, the checkpoints, the Clef NVFP4 mis-calibration record.
- `reachy-mini-cli/reachy/discover/probe.py` — the discovery probe (never raises; 1.0 s default timeout).

## 10. Status updates (execution log)

Append-only. Every entry: date, task id, what changed, evidence.

- **2026-12-25 — D1, D3–D6 approved (operator).** D2 decided the same day (runtime lives in reachy-mini-app). Execution starts; the §3 amendment landed with the approval (T5) in [`jetson-thor-socialvla.md`](jetson-thor-socialvla.md).
- **2026-12-25 — T1 live.** SSH key installed + alias pinned (`reachy`, `reachy-mini` in the managed `/etc/hosts` block); passwordless `ssh reachy` → `pollen@reachy-mini` verified by BatchMode probe. Factory-password change: operator-reported, not independently verified (credentials are not probed).
- **2026-12-25 — T2 partial (policy draft).** Unit rebooted by operator after the offline event; post-boot health verified: daemon v1.9.0 running, control loop ~43–45 Hz, `:8443` OPEN, `media_released=false` (pipeline up). Draft policy: the unit may go dark (the 2026-12-25 offline event's cause is unconfirmed — sleep/power or WiFi drop); every integration session starts with `scripts/unit_health.py`; a dark unit needs an operator power check; the daemon self-recovers on cold boot unattended (observed once — not yet a pattern).
- **2026-12-25 — T3 built.** `scripts/unit_health.py` — the per-session media-health check (`:8000` + `:8443` + `media_released`), exit 0 healthy / 1 unhealthy. Semantics encoded from the daemon source: `media_released=true` is the ordinary resting state (pipeline stopped, hardware free for direct access); `false` = pipeline up; the documented failure mode (`:8443` refusing while the pipeline should be up) fails the gate. Verified live against the unit.
- **2026-12-25 — T4 complete (delegated research).** `backend_status.ready` is a control-loop liveness flag: initialized false, set after the first successful tick (which also stamps `last_alive`); the 1-second staleness detector consumes `last_alive` ("No response from the robot's motor for the last second."). The control loop runs continuously whenever the daemon is up — an app session neither starts nor stops it. Vendored 1.16.0 semantics expect `ready=true` at rest; the shipped unit (daemon 1.9.0) reports `ready=false, last_alive=null` beside a healthy loop — **operational answer: on our shipped unit, ready=false at rest IS the observed resting state**; the 1.9.0 build's exact gating is bounded-unverified (its source isn't available locally). Health gate updated per the recommendation: `backend_status.error` set → FAIL; `ready` reported as info, never gated. Report: `/tmp/opencode/phase1-exec/t4-backend-ready.md` (main-agent re-runs: check_facts all_found 20/20, evidence grade matches vs expected-t4.json, coherence 1.0/0.6/0.8; key citations spot-checked line-for-line against the vendored source).
- **2026-12-25 — T8 complete (delegated ops; OQ-2 bounded, NOT closed).** Decider container on Thor restarted: it cannot boot under GPU contention (6.4/122.8 GiB free vs 49.1 required; `mjolnir-vllm` holds the GPU; crash-looped to restarts=10). Plan-assumption corrections: the container serves **Clef W4A16** (not Nemotron), and Nemotron's `decider:general` lives on **orin** — the gateway smoke returned 200 `structured_decision` (0.704 s / 0.247 s) via mesh-forwarding: the end-to-end serving path is proven. Thor-local calibration + latency budget are blocked pending the operator GPU decision → D4 amended (§3). Interim hygiene: the crash-looping container was stopped (returned to Exited). Report: `/tmp/opencode/phase1-exec/t8-decider-thor.md` (main-agent re-runs: check_facts all_found 21/21, evidence grade matches, coherence 1.0/1.0/0.8; container state + GPU holder spot-checked live on Thor before/after).
- **2026-12-25 — Decider host decision (operator): orin, for now.** Roadmap recorded: qwen → spark after the fleet migration; decider → Thor after Thor upgrades to 7.2 (version string recorded as given). D4 amended: **OQ-2 closed against the adopted host** (live smoke + docs' recorded Orin measurements); a fresh probe-set calibration run on orin is deferred as optional hardening. The Thor Clef W4A16 container stays stopped until the Thor window.
- **2026-12-25 — Runtime design brief complete (delegated research).** Design grounding for the D2 build inside reachy-mini-app: a `phase1/` package (config · speech/{mic_source, realtime_client, voice_out} · spool/{consumer, validation_bridge, proposer} · hats/config_loader) hooked into the scaffold via settings_app routes + worker threads (the 20 ms tick stays socket-free); the speech path is mic-source-agnostic (the routing answer doesn't block the build); the proposer targets the gateway `POST /v1/systemone` → orin (D4). Main-agent verification: evidence grade matches, check_facts all_found 72/72, coherence 1.0/0.8/0.8, ledger clean. Independent grep NARROWS the brief's transport gap: the SDK's `ReachyMini` natively accepts `host` + `connection_mode` ("network" = remote daemon at host:port), and the app base forwards `**kwargs` into it (apps/app.py:148-153) — so `wrapped_run(host="reachy-mini")` can pin the LAN daemon with no scaffold extension; verification task T6a launched (no-motion, no-media-claim). Report: `/tmp/opencode/phase1-exec/runtime-design.md`.
- **2026-12-25 — T6a complete (delegated verification; transport PROVEN, two findings).** With `host="reachy-mini"` the scaffold selects connection mode "network", connects to the CM4 daemon (192.168.1.162:8000), and reads live daemon status through the connected client — the kwargs passthrough is proven, no scaffold extension needed. BUT `wrapped_run` did not complete: construction dies at the default WebRTC media backend (ws to `:8443` → ConnectionRefusedError — the unit is at rest, `:8443` refused). The `no_media` retry was deliberately skipped: it would POST `/api/media/release` (a state-changing call; safety rules honored — verified against reachy_mini.py:349-357). Secondary finding: the negative control FAILED TO BE NEGATIVE — `reachy-mini.local` resolves to the unit via avahi mDNS on core (verified: `getent hosts`), so the pin's value is **determinism** (removing the mDNS dependency), not enabling reachability; D1's rationale refined accordingly. Coding-wave implications: (a) the runtime session flow needs an explicit media-backend decision + acquire-before-session step (the T3 gate), (b) construction at rest is a real failure mode to design around. Report: `/tmp/opencode/phase1-exec/t6a-transport-verify.md` (main-agent re-runs: grade matches, check_facts all_found 14/14, coherence 1.0/0.8/0.8, ledger clean; media-release + mDNS claims spot-verified).
- **2026-12-25 — B3: spool seam implemented + live-smoked (delegated build).** `GatewayProposer` (gateway `POST /v1/systemone`, `X-Lobes-Model: decider:general`; injectable transport + sleep; bounded retries — 503+Retry-After ≤3 attempts, 404 model_not_found/role_infeasible permanent named drop, never a fall-back to general; atomic write-rename with id/timestamp/source stamp; key in-process only, never logged) + `SpoolConsumer` (read-only watcher — exposes NO proposal-write capability structurally; malformed/unknown-source → quarantine-rename, never deleted). Tests: 12/12 green (round-trip, consumer-cannot-write invariant, named drops, bounded retries, key-never-leaks-into-drop-records). **Live smoke: the gateway is reachable from core** (unauthenticated → 401 in 9 ms); a single decision-only POST with the key fetched in-process returned **200 `structured_decision`, 0.563 s, mesh-forwarded to orin (Nemotron NVFP4 8B)** — the proposer's target path is proven from the runtime's actual home box. T9 invariants hold in code + tests. Main-agent re-runs: grade matches, check_facts all_found 19/19, coherence 1.0/1.0/0.8, tests re-run green, ledger in-scope. Report: `/tmp/opencode/phase1-exec/b3-spool.md`.
- **2026-12-25 — B4a: validation bridge implemented (delegated build).** `ValidationBridge.validate()` → Outcome(ok|reject|abstain) — expected failures are outcomes, never exceptions; proposer-only source check; URDF-derived joint bounds (verified by main agent against the URDF: robot.urdf:3118/3198 antenna ±π velocity 8; :3262 yaw_body ±2.79253). Head-pose Cartesian bounds are **not exported as data anywhere in the SDK** (negative finding, recorded) — the bridge uses clearly-labeled synthetic conservative fallbacks and the daemon's PLACO IK remains the FINAL validator (D5; the solver's velocity bounds are "artificially high" for IK convergence — placo_kinematics.py:220-224 — which is exactly why the bridge must not trust them). `command_for()` mirrors the daemon's target-model shape (target_head_pose/target_antennas/target_body_yaw); the module issues ZERO live calls — execution gets wired behind it in the integration wave. Tests: 17 green. Main-agent re-runs: grade matches, check_facts 11/11, coherence 1.0/1.0/0.8, tests green. Report: `/tmp/opencode/phase1-exec/b4a-validation.md`.
- **2026-12-25 — B4b: realtime client implemented; live session WORKS (delegated build).** `RealtimeClient` with injectable ws_factory (lazy `websockets.sync.client` default), presence-resolved Bearer auth, `connect()` consuming `session.created`, `send_utterance()` emitting base64 PCM16 `input_audio_buffer.append` text frames, `recv_event()` structured parsing with typed exceptions + NamedFailure records on every path, `arm_response()`/duplex opt-in `response.create`, key redaction in every exception message. Tests: 23 green (mock transport); full phase1 suite 62/62 green. **Live session (one scripted run, synthesized tone, no mic, no robot): connect 0.034 s, real VAD boundaries (reason "silence"), `transcription.completed` at +0.363 s (empty text expected for a tone); zero failure records; key fetched in-process per B3 discipline, never printed/stored.** Duplex audio-out is mock-tested only (bounded gap, recorded). Main-agent re-runs: grade matches, check_facts 39/39, coherence 1.0/1.0/0.8, tests green, ledger in-scope. Report: `/tmp/opencode/phase1-exec/b4b-realtime.md`.
- **2026-12-25 — B5: spool loop wired end-to-end (delegated build; integration keystone).** `SpoolPipeline` (phase1/pipeline.py) wires consumer → validation_bridge → dry-run sink: OK → dry-run record {proposal_id, decision summary, command_shape from bridge.command_for(), status "dry-run — execution Phase-4-gated"} appended to spool_dir/dry-run.jsonl; reject/abstain → named outcome record ("never executed — escalate/abstain, D5"); muted → named drop held, never deleted. **The dry-run invariant is structurally enforced**: pipeline.py imports no network/daemon/HTTP client (stdlib + phase1 only), and `execute()` unconditionally `raise RuntimeError("execution is Phase-4-gated (D5): this wave has no live path")` — no daemon client, no HTTP call, no flag that turns it on. main.py wiring: config resolved once; `register_phase1_routes()` adds GET /phase1/status + POST /phase1/mute after the existing routes; when PHASE1_SPOOL_DIR is unset the routes answer {"phase1": "not configured"} and NO threads start (scaffold behavior unchanged); pipeline stopped on shutdown; the 20 ms tick stays socket-free (watcher on its own thread). Tests: 12 green (pipeline suite) + full suite 74/74 green — both re-run by main agent. Honest gap recorded: the real SpoolConsumer watcher thread against a live spool dir was not exercised (route tests inject a thread-free pipeline; mocks only, by design). Main-agent re-runs: grade matches, check_facts 22/22, coherence 1.0/0.8/0.8, ledger in-scope. Report: `/tmp/opencode/phase1-exec/b5-pipeline.md`.
- **2026-12-25 — B6a: media session flow implemented (delegated build).** `SessionFlow` (phase1/session.py) settles the media-backend rule T6a surfaced, as a documented five-step contract: (1) T3 health gate runs FIRST as a subprocess (exit code IS the contract; gate failure aborts BEFORE any construction or state-changing call), (2) daemon state read once (read-only GET), (3) at rest (`media_released=true`) → POST `/api/media/acquire` exactly once (bounded; failed acquire → named abort), media already up → no state-changing call, (4) construct once with explicit `media_backend="webrtc"` + host pin (single attempt, no retry storm; the base class reads `self.media_backend` at `wrapped_run` time — app.py:149 — verified by main agent), (5) shutdown releases exactly once, and only if THIS session acquired. All five steps injectable → tests run mocks-only. main.py wiring: SessionFlow used only when `REACHY_APP_HOST` set; default path unchanged; `sys.exit(1)` on `SessionFlowError`. Tests: 10 green (session suite) + full suite 84/84 green — re-run by main agent. Live probe: one read-only GET — daemon `state=running`, `media_released=true`, `no_media=false`, `camera_specs_name="wireless"` (at-rest, exactly T3's resting posture); zero POSTs. **Deferred to T6 (explicit, by design):** live POST acquire, `:8443` coming up after acquire, construction succeeding with explicit webrtc + host pin. Main-agent re-runs: grade matches, check_facts 32/32, coherence 1.0/0.8/0.8, ledger in-scope (session.py/test created via shell — git status confirms exactly the declared scope). Report: `/tmp/opencode/phase1-exec/b6a-session.md`.
- **2026-12-25 — B6b: voice-out implemented; live measurement deferred, basis CORRECTED by main agent (delegated build).** `VoiceOut` (phase1/speech/voice_out.py): injectable `SoundBackend` protocol; `SdkSoundBackend` (stock scaffold mechanism: in-process `media.play_sound`) and `DaemonHttpSoundBackend` (upload-then-play via the daemon's `/api/media/sounds/upload` + `/api/media/play_sound` — endpoints confirmed present in the daemon source: routers/media.py:85); `play_reply` validates format BEFORE any backend call (PCM16→WAV wrap via stdlib `wave`; empty audio = no-op; odd-length PCM / bad WAV header = named rejection); `synthesize_tone` = PCM16 mono LE 24 kHz via stdlib math only (B4b discipline — no recorded audio, no mic); typed errors + NamedFailure records (realtime_client pattern); single backend call, no retry. Tests: 18 green + full suite 102/102 green — re-run by main agent. **Live measurement DEFERRED to T7 — conclusion upheld, stated basis refuted:** the worker's saved probe was an env-var check only and its report claims "no daemon reachable from this machine"; main-agent read-only probe REFUTES that (GET /api/daemon/status → `state=running, media_released=True, camera_specs_name='wireless'` — the daemon IS reachable, same posture as B6a). The accurate basis for deferral per the brief's rule: BOTH stock paths require state-changing calls beyond a single playback (SDK path needs a full media session/acquire; daemon path needs a POST upload to the unit's filesystem), which this wave's safety rules forbid — plus the speaker is unit hardware needing an intentional moment (T7). Worker's genuine finding recorded: `Phase1Config` carries no daemon-URL field (config.py:37-43) — T7 wiring needs one or must adopt session.py's `DEFAULT_BASE_URL` convention. T7 plan recorded: single 440 Hz / 0.5 s / 0.2-amp tone, audio-only, zero motion, verify upload + `{"status": "ok"}`. Main-agent re-runs: grade matches, check_facts 14/14, coherence 1.0/0.8/0.8, ledger in-scope. Report: `/tmp/opencode/phase1-exec/b6b-voice-out.md`.
- **2026-12-25 — Operator decision: full app launch approved ("go given").** The operator approved the operator-gated milestone: launching the runtime with `REACHY_APP_HOST=reachy-mini` (SessionFlow: gate → state → bounded acquire → explicit `webrtc` + host pin → `wrapped_run`). This enters the scaffold's `run()` — the continuous demo-motion loop (head yaw ±30° @ 0.2 Hz, antennas ±25° @ 0.5 Hz, main.py:102-122) — i.e., the FIRST physical motion of the unit under this program. Learned motion stays Phase-4-gated (the pipeline's execution path remains dry-run by construction; `execute()` still raises). Launch is sequenced AFTER T6-sess's session prove-out cycle completes, so two clients never contend for the unit's media state; bounded duration, clean shutdown with release verification, and rest-state restoration are required of the run.
- **2026-12-25 — T6-acc complete: app-free end-to-end acceptance, ALL LEGS GREEN first attempt (delegated run; main-agent instruments re-run).** The full software path proven in one process with real network legs: **realtime** (connect 0.039 s, VAD boundaries reason "silence", transcription.completed +0.33 s — empty text expected for a synthesized tone, 0 failures), **proposer** (POST /v1/systemone → 200 `structured_decision` 0.645 s, mesh-forwarded to orin, gear→"hand" @ confidence 0.9976, Nemotron NVFP4 8B, 0 named drops, proposal written by the proposer with source "gateway-proposer"), **spool** (validation outcome **ok** verbatim/reason null → dry-run record "dry-run — execution Phase-4-gated" with command_shape present, `execute()` never reached by construction, dry-run.jsonl carries exactly 1 record). **Full round-trip 1.468 s** (out-t6-acc/latency.json, inspected by main agent). Zero unit interaction, zero state-changing calls, zero retries, key in-process only (redaction scan never triggered). **Observation recorded for the integration wave:** the dry-run record's `decision_summary.confidence` is null because `structured_decision` nests confidence per-question (the decider said 0.9976) — the bridge's confidence floor must read the nested shape when motion decisions start arriving. Report: `/tmp/opencode/phase1-exec/t6-acc-acceptance.md` (main-agent re-runs: grade matches, check_facts 29/29, coherence 1.0/1.0/0.8; latency.json + dry-run.jsonl inspected directly; ledger 60 entries, zero repo writes).
- **2026-12-25 — T6-sess complete: session lifecycle PROVEN; webrtc construction BLOCKED at producer discovery (delegated run; main-agent instruments re-run + source-verified).** The B6a-deferred cycle ran with REAL defaults (zero injectables): **acquire yes** (exactly one bounded POST, `action=acquire_then_construct`, `flow.acquired=True`) → **:8443 came up** (refused→OK, measured — T6a's ConnectionRefused is gone post-acquire) → **construction NO** → **release yes** (once, finally-guaranteed, `acquired=True released=True`) → **rest restored yes** (`media_released=true`, state running, v1.9.0 — unit safely back at rest, zero motion, `run()` never entered). **The blocker:** construction died `KeyError: 'Producer reachymini not found.'` at webrtc_utils.py:287 — DOWNSTREAM of a working transport (network mode connected, daemon status read, WebRTC backend selected, ws :8443 handshake succeeded). Main-agent source verification: `media_manager.py:225` hardcodes the producer lookup name `"reachymini"` with NO retry/wait (single lookup → immediate KeyError); the client-side producer (`media_server.py:511`, SDK **1.16.0**) registers under that name, but the unit's daemon is **1.9.0** and its signalling server answered the list request WITHOUT a `reachymini` producer — a cross-version registration mismatch (or async-registration race), not disambiguable without a forbidden re-acquire. **Architectural fact (main-agent verified):** this is confined to `_init_webrtc` (the remote camera+audio backend, media_manager.py:211-238); `_init_camera_local`/`_init_audio` are separate paths, and **motion control (`set_target`, reachy_mini.py:612) talks to the daemon control API (:8000), NOT the media manager** — so motion is independent of the media backend. On core (network mode) `_configure_mediamanager` resolves BOTH `webrtc` AND `default`/`auto` to WEBRTC (reachy_mini.py:363-378), so the approved launch config fails safely at construction (acquire→fail→release→rest); the only backends that construct on core are `no_media` (no robot camera/mic) or a fixed webrtc. **Implication:** Phase 1 does not need webrtc streaming (T6-acc proved the audio/decision/spool path app-free; mic_source is config-driven; speaker audio is daemon-HTTP) — the "robot moves" milestone is reachable via a media backend that constructs (likely `no_media`, motion via the control API), with the webrtc producer mismatch a separate bounded item (likely daemon/SDK version alignment). LAUNCH HELD pending operator decision on the media-backend path. Report: `/tmp/opencode/phase1-exec/t6-sess-session.md` (main-agent re-runs: grade matches, check_facts 29/29, coherence 1.0/0.6/0.8; webrtc_utils.py:287 + media_manager.py:200-240 + reachy_mini.py:327-395 source-verified).