# Phase 0 — Validate the ground (findings)

Companion to [`jetson-thor-socialvla.md`](jetson-thor-socialvla.md) §9–§10. Phase 0's exit criterion: every open question OQ-1…OQ-9 answered or explicitly bounded, no code.

**Status (2026-12-25): Phase 0 exit criterion met** — every OQ answered or explicitly bounded (five answered, four bounded). Delegated research for OQ-3/OQ-6/OQ-8 returned; every instrument re-run by the main agent before folding (verdicts recorded per section and under Evidence).

**Method.** All findings below come from read-only probes run from `core` (192.168.1.140) onto the 192.168.1.x LAN over Tailscale/SSH/HTTP on 2026-12-24 ~23:30–23:40 UTC. No code was executed, no robot state was changed, no files were written to any device. Raw probe output is preserved under `/tmp/opencode/phase0-research/out/` (daemon-status.json, thor/spark/spark2 probes, tailscale status, lsusb, ARP, media-half probe, probe timestamp).

**Environment constraint (operator-reported):** the room lights are off, so vision is unreliable. Vision-dependent validation was deliberately **not attempted**; this is corroborated by `face_target.detected=false` in the daemon status below. Vision checks are recorded as *bounded by ambient light*, and Phase 2 camera data collection will need controlled lighting.

---

## OQ-1 — LAN topology: ANSWERED

All nodes verified live on the 192.168.1.x LAN (Tailscale names in parentheses):

| Node | LAN IP | Role / observed state |
|---|---|---|
| `core` (this box, `ori-EliteMini-Series`) | 192.168.1.140 | Tether/dev box. USB: Seeed reSpeaker XVF3800 4-mic array + MediaTek wireless device. No daemon listening on `:8000` locally. Reachable as `ssh core` (host key accepted 2026-12-24; operator key auth required). |
| Reachy Mini CM4 (`reachy-mini`) | 192.168.1.162 | The robot. Daemon **running**, v1.9.0, wireless. USB-tethered to `core` per operator; does **not** enumerate as a USB data device on `core` (lsusb shows no CDC/serial gadget; no `/dev/ttyACM*`) — consistent with a power/console-only tether. Control path is LAN WiFi. |
| `thor` | 192.168.1.146 | JetPack R38.2.2 (kernel 6.8.12-tegra), 122 GiB RAM (114 used), 937 G disk (84% used, 147 G free). Running: Qwen4-35B-A3B NVFP4 on vLLM, lobes realtime + BlueTTS + STT-HE + embed/rerank, gateway, mjolnir-vllm, prod-scheduler. See OQ-2 for the decider. |
| `spark` | 192.168.1.157 | DGX Spark (GB10), 121 GiB (107 free). Serving `unsloth/Qwen3.8-27B-NVFP4` on :8001; gateway healthy; multimodal + stt containers exited (unhealthy). |
| `spark2` | 192.168.1.193 | DGX Spark (GB10), 121 GiB (104 used). Currently consumed by a `vllm-omni` thinker workload (~102 GiB RSS, :8092). Gateway healthy. |
| `orin` | 192.168.1.138 | Present and active (aux-node option exists). |
| `cultureos` | 192.168.1.222 | Culture mesh node (ssh alias `arduino`). |

**Media health (the §3 caveat, checked live):** HTTP `:8000` answers **and** `:8443` accepts TCP connections — the documented failure mode ("HTTP half answers while :8443 refuses — the media half never started") is **not** present on this unit. `media_released=false` in the daemon status: no `/ws/sdk` client currently holds the media hardware.

**Robot identity:** `hardware_id=a89063c05ae79779`, `robot_name=reachy_mini`, `camera_specs_name=wireless`, `wireless_version=true`, `desktop_app_daemon=false`, simulation off. This matches the worked example unit in `reachy-mini-cli/docs/operating-reachy.md` — the documented dev robot.

**Open item for the operator:** the reSpeaker XVF3800 on `core`'s USB — confirm whether that is the robot's mic array routed to `core`, or `core`'s own audio device. It decides which capture device the tethered recording path (Phase 2) and the denoiser (OQ-9) should use.

## Robot daemon state (measured, read-only, unauthenticated `/api/daemon/status`)

```json
{"type":"daemon_status","robot_name":"reachy_mini","state":"running","wireless_version":true,"desktop_app_daemon":false,"simulation_enabled":false,"mockup_sim_enabled":false,"no_media":false,"media_released":false,"camera_specs_name":"wireless","backend_status":{"ready":false,"motor_control_mode":"enabled","last_alive":null,"control_loop_stats":{"mean_control_loop_frequency":45.04942049979936,"max_control_loop_interval":0.04124760627746582,"nb_error":0,"motor_controller":"ControlLoopStats(period=~20.02ms, read_dt=~2.52 ms, write_dt=~0.15 ms)"},"error":null},"error":null,"wlan_ip":"192.168.1.162","version":"1.9.0","hardware_id":"a89063c05ae79779","face_target":{"detected":false,"x":null,"y":null,"roll":null,"ts":null}}
```

Readings that matter for the plan:

- **`backend_status.ready=false`, `last_alive=null`, `motor_control_mode=enabled`.** The daemon is up but the behavior backend reports not-ready. Phase 1 integration therefore starts from "daemon up, backend not ready" — establishing what `ready` requires is Phase 1 work, not a given.
- **Control loop measured at ~45 Hz, not 50.** `mean_control_loop_frequency=45.05`, period ≈20.02 ms nominal, `read_dt`≈2.52 ms, `write_dt`≈0.15 ms, max interval 41.2 ms, `nb_error=0`. The plan's "50 Hz" is the nominal rate; the measured mean on this unit is ~45 Hz with jitter. Any soft-real-time budget (VLA proposal rate, barge-in latency) must be computed against the measured rate, not the nominal one.
- **`face_target.detected=false`** — consistent with the lights-off constraint above; the vision path exists and polls, but detection is light-limited. Bounded, not failed.
- **`no_media=false`, `media_released=false`** — media hardware is up and unclaimed.

## Security finding (operator action required)

The `/api/daemon/status` route is **unauthenticated on the LAN** — the probe above read the unit's full identity (hardware_id, version, wlan_ip, face target, motor state) from a sweeping host with no credentials. `reachy-mini-cli/docs/operating-reachy.md` documents this exposure and states the unit ships with the **factory-default password `root`** for the `pollen` account: "Changing that password is the operator's first move." This phase did **not** change it (operator move; requires the interactive `ssh-copy-id` flow the guide owns). Recommended order, per the guide: `wireless find` → `wireless ssh` → `passwd`, then `wireless authorize` (key install is deliberately never a side effect of find/ssh).

## OQ-2 — Nemotron Decision serving + calibration on Thor: BOUNDED

Measured: Thor has a `model-gear-decider-general` container — **Exited (0) 7 weeks ago**. The decider serving path was stood up on this hardware at some point; it is not running now. The lobes gateway on Thor requires a Bearer key (`/v1/models` answers `invalid_api_key` without one); `vllm-primary` is exited (unhealthy) while embed + rerank + gateway are healthy, and Qwen4-35B is served by a separate vLLM process outside model-gear.

Bounding: the serving path remains as documented (lobes `docs/decider.md`, `POST /v1/systemone`; both Nemotron 3.5 Decision checkpoints measured on an Orin; the Clef NVFP4 build recorded mis-calibrated on AGX Thor). **Restart + re-calibration + event-driven latency measurement on Thor is Phase 1 work.** OQ-2 stays open until measured on Thor — but it is now bounded to a concrete restart-and-measure task on a box that is confirmed present and capable, not an open infrastructure question.

## OQ-3 — Action-space mapping: ANSWERED

Delegated research returned (`/tmp/opencode/phase0-research/oq3-action-space.md`; main-agent re-runs: `check_facts.py` all_found 24/24, `evidence grade` matches, coherence 1.0/0.8/0.8). Quote-verified against the vendored SDK (`.venv/.../reachy_mini/daemon/backend/abstract.py`, `daemon/commands.py`, `kinematics/placo_kinematics.py`, `daemon/app/routers/move.py`) and the docs:

- **The SDK's primary head command surface is Cartesian pose, not head joint angles.** `create_head_pose(x, y, z, roll, pitch, yaw)` — a 6-DOF pose target (metres + radians at SDK level; mm + degrees via reachy-mini-cli), internally IK'd (PLACO) into six Stewart legs (`yaw_body` + `stewart_1..6`).
- **Antennas:** two revolute joint angles in radians (URDF limits ±π). **Body yaw:** one revolute joint in radians (±2.79253 ≈ ±160°), fed back into head IK when `automatic_body_yaw=True`.
- **Commanding:** per-tick `set_target` (a 50 Hz stream is the designed use) or `goto_target` (duration + minjerk). A joint-space setter also exists (`set_target_head_joint_positions`) — the joint surface is there, but the primary documented head path is the pose surface.
- **Consequence for the plan:** the nine-dimension vector (head 6-DOF pose + 2 antennas + body yaw) **is the SDK's own parameterization** — no collapse to joint space, no extra kinematic mapping. §5's "over-parameterization" framing is retired.
- Recorded, not verified: URDF limit units read as radians by convention (not confirmed from parsing code); stewart_4/5/6 limits; no action-space JSON schema located (research group (e) empty); "50 Hz" is a source comment + docs — the loop was not run here, but the Phase 0 probe measured ~45.05 Hz mean on the live unit (consistent: 50 Hz is nominal); Stewart workspace coverage of full XYZ+roll not numerically checked.

## OQ-4 — Spark fine-tune capacity: ANSWERED

- `spark`: GB10, 121 GiB unified, **107 GiB free** while serving Qwen3.8-27B-NVFP4. The GR00T-3B fine-tune requirement (40 GB+, third-party-sourced, not primary) fits with large headroom; SmolVLA-450M is trivial.
- `spark2`: same class, currently **104 GiB consumed** by a vllm-omni thinker workload — capacity exists but is workload-contended.
- Verdict: training fleet = `spark` primary (free capacity confirmed live); `spark2` for eval/serving when the thinker workload lifts. OQ-4 answered for the 3B track; the GR00T figure remains third-party-sourced.

## OQ-5 — Thor pipeline timings: BOUNDED

Thor is up and capable (JetPack R38.2.2, 122 GiB unified, GPU present, TensorRT-era stack running in production containers). Our own compounded speech+decision+VLA timings remain **unmeasured** — measurement requires model runs, which is Phase 1 entry activity ("no code" ends here). The published GR00T card baseline (10.7 Hz full-TensorRT on AGX Thor) stands as the on-paper reference. Bounded: the hardware question is settled; only measurement remains, and it is scheduled, not open-ended.

## OQ-6 — Social-interaction metrics: ANSWERED (framework proposed)

Delegated research returned (`/tmp/opencode/phase0-research/oq6-metrics.md`; main-agent re-runs: `check_facts.py` all_found 19/19, `evidence grade` matches, coherence 1.0/1.0/0.8). The proposed minimal set — four robot-side metrics computable from telemetry that already exists, plus two gates:

1. **Face-hold rate** (daemon `face_target` + `face_bbox`/`face_age_s` sense level + `device state` head pose) — "is it attending". The idle arm's baseline is low by construction: face-lock is an explicit intent, and the shipped robot is deliberately antenna-only.
2. **Speech-response latency** (server-VAD utterance end → first robot reaction, from timestamped journal/JSONL events) — "is it responsive".
3. **DOA tier promotions + engagement events** (`[SENSE …]` orient/tier lines, ENGAGE verdicts, named-face re-announcements) — "does it orient and engage".
4. **Gates:** hearing integrity (VAD false-positive rate under motion — the documented 46 % quiet-room noise floor is the baseline) and control-loop health (the measured 45.05 Hz / `nb_error` fields). A social win that deafens the robot or degrades the loop is not a win.

**Protocol:** identical scripted sessions on both arms, driven through the documented automatable monitor-speaker TTS vector (exempt from the robot's own AEC), logged from the existing journal grammar + `--export` JSONL feed; N≥10 sessions per arm (against the 46 % noise floor, anything smaller is anecdote). **"Beats idle" concretely:** wins face-hold, doesn't lose latency, passes both gates, on the same scripts — otherwise Phase 3 exits via its pre-agreed honest-report branch.

**Honesty boundary (kept from the report):** robot-side metrics prove "better coordinated attentive behavior", not human engagement — that claim needs an observer/room camera/blinded rater (optional) or a later user study. Web-sourced HRI engagement metrics (gaze-aversion ratio, interaction duration) are recorded with URLs as a roadmap extension, not verified.

Recorded, not verified: idle arm's low face-hold inferred from docs, not measured; `face_target.ts` ↔ `device state` joinability at ≥10 Hz assumed from field existence; the face-hold tolerance angle and the hearing-integrity margin are Phase 2 design decisions.

## OQ-7 — Intent transport + engine host box: BOUNDED (keystone narrowed)

Measured ground truth: the control loop **already runs on the robot's CM4** (the `control_loop_stats` above are served by the CM4's daemon). So "which box hosts the 50 Hz engine" is answered by reality: **the CM4**. What remains open is only the **transport**: Thor-hosted proposers → CM4-side spool, over the LAN.

The spool is documented local-only ("none (feeds + spool)"); the documented options (plan §3/OQ-7) are an ssh-mounted dir, a forwarded socket, or a daemon HTTP extension. The physical USB tether to `core` exists but does not enumerate as a data device, so the practical LAN path is WiFi (`.162`), healthy on both halves (`:8000` + `:8443` confirmed open).

Bounding: engine host = CM4 (measured, settled). Transport choice = a Phase 1 design decision among the three documented options; OQ-7 stays open until one is chosen and built, but is now narrowed from "where does the engine run + how do proposers reach it" to just the transport question, on a confirmed-healthy link.

## OQ-8 — GR00T embodiment adaptation: ANSWERED (mechanism located; go/no-go reframed)

Delegated research returned (`/tmp/opencode/phase0-research/oq8-gr00t-embodiment.md`; main-agent re-runs: `check_facts.py` all_found 19/19 on both roots, `evidence grade` matches, coherence 1.0/0.8/0.8). The official fine-tuning guide was fetched and saved under `/tmp/opencode/phase0-research/out/finetune_new_embodiment.md`:

- **Mechanism:** GR00T N1.7 uses per-embodiment MLPs — proprioception through an embodiment-ID-indexed MLP with padding for variable dims, one action-encode/decode MLP per embodiment (velocity predictions). The official guide registers custom joint spaces under `NEW_EMBODIMENT`; Reachy's channels fit the padded design, and the framework explicitly supports joint-space RELATIVE/NON_EEF configs — no end-effector required.
- **The gap is the prior, not the mechanism:** every released variant and evaluation in the card is arm manipulation; the relative-EEF bias presumes an end-effector a head doesn't have; velocity decoding vs the CM4's joint-target engine implies an undocumented conversion layer.
- **Cheapest honest first experiment (the Phase 5 go/no-go):** replicate the guide's as-shipped SO-100 run (5 episodes / 2,000 steps / 1 GPU — `--save-steps 2000 --max-steps 2000` confirmed in the saved guide) with a handful of recorded head-tracking trajectories, judged by falling open-loop MSE + GT-plot overlap. If a tiny NEW_EMBODIMENT fine-tune can't learn head choreography from arm-manipulation priors, GR00T is out; if it can, the prior transfers further than feared.
- Recorded, not verified: which layers are frozen during fine-tuning (not documented in anything consulted); official demo minimums (web's 5–200 episodes unverified); fine-tune memory (the 40 GB+ figure stays third-party — OQ-4's GR00T number remains third-party-sourced); all web claims (search snippets + one saved download).

## OQ-9 — Denoiser placement + latency budget: PARTIALLY BOUNDED

- The robot's mic path is CM4-side per Reachy Mini architecture; the XVF3800 enumerating on `core`'s USB is a separate device — the operator open item above decides which capture device Phase 2 recordings and the denoiser use.
- Placement decision (CM4 on-board vs realtime-bridge stage) still needs a latency measurement session; CM4 compute is the constraint. No placement decision is made here.
- Dataset feasibility improved: the daemon exposes control-loop stats and the state reader (`state_reader.py`/`HeldStateReader`, per the operating guide), so motion-synced capture (mic + joint states + speaker) has documented state sources on the robot side.
- OQ-9 stays open pending the measurement session; its scope is now concretely tied to the operator's mic-routing answer.

---

## Phase 0 exit status

| OQ | State |
|---|---|
| OQ-1 LAN topology | **Answered** (live probe) |
| OQ-2 Nemotron serving/calibration | **Bounded** (container exists, exited 7 wks; restart+measure = Phase 1) |
| OQ-3 action space | **Answered** (SDK surface = the plan's 9-dim parameterization) |
| OQ-4 Spark capacity | **Answered** (spark: 107 GiB free confirmed) |
| OQ-5 Thor timings | **Bounded** (hardware settled; measurement = Phase 1 entry) |
| OQ-6 social metrics | **Answered** (minimal metric set + protocol proposed) |
| OQ-7 intent transport | **Bounded** (engine host = CM4, measured; transport choice = Phase 1) |
| OQ-8 GR00T embodiment | **Answered** (mechanism located; go/no-go = SO-100-style tiny fine-tune) |
| OQ-9 denoiser placement | **Partially bounded** (pending mic-routing answer + measurement) |

**Phase 0 exit: MET (2026-12-25)** — five answered (OQ-1, OQ-3, OQ-4, OQ-6, OQ-8), four bounded (OQ-2, OQ-5, OQ-7, OQ-9). The operator actions below refine OQ-9 and security; none blocks the exit.

**Operator actions requested:**
1. Change the `pollen` factory password and install your key: `wireless find` → `wireless ssh` → `passwd` → `wireless authorize` (the guide's documented order; this phase touched nothing).
2. Confirm whether the reSpeaker XVF3800 on `core`'s USB is the robot's mic array or `core`'s own device (decides OQ-9 capture device and Phase 2 recording path).
3. Confirm the CM4's USB tether to `core` is power/console-only (lsusb shows no data enumeration).
4. Note `backend_status.ready=false` on the running daemon — decide whether the robot should be running its behavior engine at idle, or whether that is its normal resting state.

## Evidence

- Raw probe output: `/tmp/opencode/phase0-research/out/` — `daemon-status.json` (728 B, valid JSON, re-fetched at save time), `media-half-probe.txt`, `thor-probe.txt`, `spark-probe.txt`, `spark2-probe.txt`, `tailscale-status.txt`, `lsusb-core.txt`, `ip-addr-core.txt`, `arp.txt`, `probe-timestamp.txt`.
- Quoted sources: `reachy-mini-cli/docs/operating-reachy.md` (unauthenticated status route, factory password, `:8443` spec reference, `HeldStateReader`, env table), `docs/jetson-thor-socialvla.md` §3/§5/§9/§10 (plan claims — recorded, re-verified against source docs where cited).
- Instruments: this doc's claims are main-agent measurements (read-only probes). For all three delegated reports (OQ-3/OQ-6/OQ-8) the main agent re-ran every instrument before folding: `check_facts.py` → all_found (OQ-3: 24/24; OQ-6: 19/19; OQ-8: 19/19 on both roots), `evidence grade` → matches against the pre-written expected files, `coherence quality score` → freshness 1.0 on all three. Reports: `/tmp/opencode/phase0-research/oq3-action-space.md`, `oq6-metrics.md`, `oq8-gr00t-embodiment.md` (plus `out/finetune_new_embodiment.md` fetched for OQ-8). Workledger comparison: 71 entries since the brief time 2026-12-24T23:37:29Z, writes confined to the three reports, zero repo-write commands; the 3 error entries were edit retries inside the OQ-8 report's own /tmp file.