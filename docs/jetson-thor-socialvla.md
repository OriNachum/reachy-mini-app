# Plan: Reachy Mini × Jetson Thor — a social VLA on the Culture network

Status: draft for review · Date: 2026-12-25 · Scope: `reachy-mini-app`, sibling repos `embodiment`, `lobes-cli`, `reachy-mini-cli`, `jev-factory`, Jetson Thor, DGX Spark fleet.

## 1. Summary

Use the Jetson AGX Thor as Reachy Mini's **cognitive and sensorimotor processor**, not just an inference server:

- **Speech** through the [lobes](https://github.com/agentculture/lobes-cli) Realtime API.
- **Quick reactions** (someone is talking; do I know this person?) from a small decision model — **Nemotron 3.5 Decision** — event-driven, beside the conversation.
- **Work cognition** on **Qwen 4 35B hosted on the DGX Spark** until **Nemotron 3.5 Super VL** replaces it. Qwen4 is hosted on Spark *before* any switch, so the operator agent stays online through the migration (`lobes switch`).
- **Learned physical behavior** from a **SocialVLA** — a vision-language-action policy trained for expressive social robots instead of manipulation arms.
- **Hearing through motion** — motor-acoustics dataset plus a small realtime denoiser, so VAD, DOA and barge-in survive movement (§5).
- **Remote delivery** — fine-tunes happen on the Spark fleet; artifacts ship OTA to Thor, shadow-gated and rollbackable (§4).

The research bet: Reachy does not need to learn to pick things up. It needs to learn how to *be present* physically — tracking, gaze, attention sharing, gestures that ride on conversation — and that policy can be learned from interaction data, not factory tasks.

## 2. What already exists (grounding)

Checked locally on 2026-12-25 against each repo's README:

| Repo | Responsibility | What the README establishes |
| --- | --- | --- |
| [embodiment](https://github.com/agentculture/embodiment) | Conversation, memory, turn management | Gwen daemon: realtime voice, memory, interruption; built and running on one rig; t21 acceptance published measured latency (median eos→first audio 1332 ms, 6 of 11 turns superseded) but its formal pass/fail verdict field was never filled; usefulness explicitly unmeasured |
| [lobes-cli](https://github.com/agentculture/lobes-cli) | Model serving, realtime audio, routing | `lobes serve/switch/assess/benchmark`; fleet gateway mode; write verbs dry-run by default; OpenAI-compatible vLLM serving |
| [reachy-mini-cli](https://github.com/agentculture/reachy-mini-cli) | Deterministic 50 Hz behavior engine and physical control | `behavior engine run` presence runtime; mic array with direction-of-arrival, camera, speaker; `agent attach` joins an external agent via the JSONL runtime feed + **intent spool** (voice and pose tools publish-only); the runtime already streams mic audio to a lobes `/v1/realtime` session, and `agent embody` is an optional ears/voice/cue-triggered-mind process beside the runtime (it has not yet held a sustained two-way conversation) |
| [reachy-mini-app](https://github.com/OriNachum/reachy-mini-app) | On-robot application and integration | This repo: scaffolded app, entry point `reachy_mini_app.main:ReachyMiniApp`, controls page on :8042 |
| [jev-factory](https://github.com/agentculture/jev-factory) | Decision-model training and evaluation | Factory for calibrated candidate scorers (propose / explain / escalate / abstain gates); factory exists and is tested, **first model not yet trained** |

The important existing boundary: **the intent spool**. `reachy-mini-cli`'s `agent attach` lets an external agent *propose* intents; the deterministic engine validates and executes. That is exactly the seam a learned policy needs — a SocialVLA proposes movements through the spool; it never commands hardware directly.

## 3. Architecture

```
Reachy Mini Wireless (CM4)                 Jetson AGX Thor
┌──────────────────────────┐               ┌──────────────────────────────┐
│ camera · mic array (DOA) │  Wi-Fi /     │ Embodied intelligence runtime │
│ NFC hats · speaker       │  WebRTC /   │ ┌──────────────────────────┐   │
│ motors                   │  control →  │ │ Speech: lobes Realtime API│   │
│                          │             │ │ Decision: Nemotron 3.5   │   │
│ local deterministic      │             │ │           Decision       │   │
│ controller (50 Hz)       │             │ │ Perception: vision, DOA, │   │
│ watchdog                 │             │ │           world state     │   │
│ intent spool (proposed   │             │ │ VLA: learned physical    │   │
│ intents only)            │             │ │       responses          │   │
└──────────────────────────┘             │ │ Shared state + action    │   │
                                         │ │       arbitration        │   │
                                         │ └──────────────────────────┘   │
                                         └──────────────────────────────┘
                        wired LAN
                 ┌─────────────────────────────┐
                 │ DGX Spark fleet             │
                 │ higher cognition · memory · │
                 │ training · policy improve-  │
                 │ ment · Qwen4 35B (now)      │
                 └─────────────────────────────┘
                 ┌─────────────────────────────┐
                 │ Jetson Orin (optional)      │
                 │ auxiliary speech / embedding │
                 └─────────────────────────────┘
```

Division of labor, stated plainly:

- **The decider chooses what to do. The VLA learns how to physically do it.**
- The conversation LLM does not have to tell Reachy to look alive. The sensorimotor system learns how; the LLM stays busy with words.

**The seam is local today.** The documented attach interface is `agent attach` over a local JSONL feed + intent spool — its transport column reads "none (feeds + spool)". Nothing in reachy-mini-cli's docs describes a network path for a Thor-hosted proposer to reach a robot-side spool, and the box that hosts the 50 Hz engine is not settled in those docs either. Both are open questions (**OQ-7**) that Phase 0 must resolve before Phase 1 commits to the seam.

**Transport: tethered first, wireless after.** Bring-up and data collection run tethered: the daemon speaks plain HTTP (`--transport http`, `REACHY_BASE_URL`, default `http://localhost:8000`), so an app and daemon on one box — the robot's CM4 or a wired dev machine — get a deterministic, Wi-Fi-independent control path, and the USB mic array is on-box. Wireless comes after Phase 2 has proven the media budget: `reachy-mini-cli wireless find/list/pin/ssh` discovers the robot on the LAN, remembers it by `hardware_id`, and pins a stable `/etc/hosts` alias; the app then points `REACHY_BASE_URL` at the pinned name. Two documented caveats travel with wireless: the daemon's media half can fail to start (`:8443` refusing while HTTP answers), and connecting to the daemon's `/ws/sdk` with a media profile releases the daemon's media hardware — one media owner at a time.

**Amendment (2026-12-25 — D1 approved):** Phase 0 measurement amended this section: the daemon lives on the CM4's WiFi and the USB tether carries no data (power/console only); Phase 1's control path is the LAN with `wireless pin` plus per-session media-health checks. Tethered-first remains the default for on-box development.

## 4. Model strategy

| Role | Model | Host | Notes |
| --- | --- | --- | --- |
| Speech / realtime | lobes Realtime API | Spark fleet → Thor routing | Continuous streaming; interruption handling observed once on one rig (`embodiment`: "been interrupted mid-sentence"), with t21 measuring median eos→first audio 1332 ms and a known barge-in finding still open — not "proven" |
| Quick decisions | Nemotron 3.5 Decision | Thor | Event-driven: who is speaking, known person?, attention handoff. Checkpoints are released: `NVIDIA-Nemotron-3.5-Decision-8B-BF16` (~17 GB, the fine-tuning base) and `-8B-NVFP4` (~7.09 GB of weights, native FP4 on Blackwell — Thor is Blackwell). Serving path is documented (`POST /v1/systemone`, both checkpoints measured and serving on an Orin — lobes `docs/decider.md`); open: the event-driven latency budget and calibration on Thor (**OQ-2**) |
| Work cognition | Qwen 4 35B | DGX Spark (via lobes) | Current; the operator agent stays online on Spark during any migration |
| Work cognition (future) | Nemotron 3.5 Super VL | Spark fleet | Replacement candidate; switch via `lobes switch` once hosted and assessed |
| SocialVLA baseline | SmolVLA (450M) | Thor (TensorRT) | First experiment; cheap to fine-tune, LeRobot-native |
| SocialVLA research | GR00T N1.7 (3B) | Thor | NVIDIA's path for Thor is documented; embodiment adaptation required |
| SocialVLA research | Custom VLA | Spark → Thor | Pretrained vision encoder + language embeddings + robot state + small temporal action head; the most interesting research direction |

VLA candidates, with what is checked about them (sources in §12, retrieved 2026-12-25):

- **SmolVLA — 450M.** `lerobot/smolvla_base`, Apache-2.0 (confirmed on the model card, fetched 2026-12-25): multi-view images + proprioceptive state + optional instruction in, continuous flow-matching actions out; explicitly a base model to fine-tune on your own data. SmolVLM2 backbone + ~100M flow-matching action expert; the 450M checkpoint emits 50-step action chunks (per the Renesas X5H runner card — `chunk_size` is a policy flag, not a card default). Pretrained on community LeRobot datasets (mostly SO-100 arms), fine-tunes on a single GPU. **Not trained for Reachy out of the box** — action space and demonstrations must be adapted.
- **GR00T N1.7 — 3B.** `nvidia/GR00T-N1.7-3B`, NVIDIA Open Model License (commercial use allowed), code Apache-2.0. The card now states the VLM backbone is **Cosmos-Reason2-2B**; per-embodiment MLPs index proprioception and decode actions by embodiment ID, with a DiT action head running a flow-matching denoising loop. Third-party summaries report chunks of 40 actions and 16 GB+ inference / 40 GB+ fine-tuning — **those figures are not located in the card itself; treat them as unverified against primary docs**. Documented fine-tune path with a `NEW_EMBODIMENT` embodiment tag in LeRobot format; documented TensorRT deployment on Jetson Thor (Jetson AI Lab tutorial; Seeed reBot arm walkthrough). Fine-tuning capacity on Spark: **OQ-4**.
- **Custom VLA.** Neither SmolVLA nor GR00T should be assumed to work with Reachy. A pretrained vision encoder plus language embeddings, robot state and a small temporal action head is the honest research candidate for a 9-dimension social action space.

### What changes in the think/speak models — config, adapters, or weights

| Layer | Change mechanism | Fine-tune? |
| --- | --- | --- |
| Think (conversation LLM) | Serving swap: `lobes switch` Qwen4 35B → Nemotron 3.5 Super VL | No — role/serving config |
| Speak (voice) | Hat voice profile: lobes' TTS role supports zero-shot voice cloning (`POST /v1/audio/speech`); STT/TTS roles resolve by name on the gateway | No — cloning reference + role config |
| Decide | Hat-selected decision adapter | Yes — jev-factory adapter fine-tune, OTA-delivered |
| Move (VLA) | Policy checkpoint per embodiment | Yes — full fine-tune (SmolVLA / GR00T / custom), OTA-delivered, shadow-gated |
| Hear (denoiser) | Small realtime motor-noise denoiser (§5) | Yes — small model, OTA-delivered |

Persona and behavioral preferences are config (the hat); the conversation model is swapped, not per-robot tuned; fine-tunes are reserved for decision adapters, VLA policies and the denoiser. Known voice gap: lobes' English voice is currently text-only (embodiment README) — an English-speaking robot needs a voice decision before Phase 1 ships.

### Model delivery — remote fine-tune + OTA

The Spark fleet does the training (SmolVLA baselines, decision adapters, the denoiser, later GR00T); nothing is fine-tuned on the robot or on Thor. Trained artifacts — model checkpoints, decision adapters, VLA policies, the denoiser — are versioned and delivered over-the-air to Thor. Rollout is shadow-gated (Phase 4's ≥24 h gate applies to **every** new artifact, not just the first) with rollback to the previous signed artifact. The robot's CM4 stays deterministic firmware: OTA updates models and hat configs, never the 50 Hz controller. The rollback, signing and OTA machinery itself does not exist in any repo yet — building it is Phase 1 work, and until it exists, "rollbackable" is a design requirement, not a property.

## 5. SocialVLA

**Observation + intent → motion trajectory**, then deterministic validation, interpolation and execution:

- **Vision** — scene and people.
- **Language** — intent and context (including hat-conditioned persona).
- **State** — current robot pose.

Proposed action representation (nine dimensions, proposed as an over-parameterization of Reachy Mini's exposed motion — see the design note below):

| Group | Dims |
| --- | --- |
| Head position | X, Y, Z |
| Head orientation | pitch, yaw, roll |
| Antennas | left, right |
| Body | yaw |

Design note: reachy-mini-cli documents Reachy Mini's exposed motion as a head with pitch/yaw **plus a height (linear) axis**, two antennas, and a rotating body; the motion schema also carries roll on the head channel and refers to "the head's millimetre axes" in the plural. Settled by Phase 0 (2026-12-25 — [phase0-validation.md](phase0-validation.md), OQ-3): the vendored SDK's primary head surface is already this parameterization — a 6-DOF pose target (`create_head_pose(x, y, z, roll, pitch, yaw)`; metres+radians at SDK level, mm+degrees via reachy-mini-cli) internally IK'd into six Stewart legs, plus two antenna revolute joints and one body-yaw revolute joint. The nine-dimension vector *is* the SDK's own surface; no collapse and no extra mapping needed. (A joint-space setter exists alongside; the live unit's measured control loop runs ~45 Hz mean against the 50 Hz nominal.) Expectation-setter: with only head, antennas and body yaw exposed, "gestures" in this plan means head-and-antenna choreography — the skills list below is bounded by that.

What it could learn:

- Track a person naturally while talking.
- Look at an object someone points toward.
- Visually search for something.
- Imitate someone's head movements.
- Alternate attention between two people.
- Express uncertainty through movement.
- Coordinate gestures with speech.

The particularly interesting part: movement doesn't have to be explicitly requested. It can be conditioned on the ongoing interaction — the policy reads the *state of the conversation*, not just a command.

**Where this goes further — AVLA (Audio-Vision-Language-Action).** Speech activity, sound direction (the mic array already does DOA), prosody, visual observations and proprioception jointly inform physical behavior, even while the conversational model is still generating a response. That makes the robot's physical presence independent of the conversational LLM.

### Motor acoustics — hearing through motion

Motors make noise, and noise degrades the hearing chain: server-side VAD (Silero) decides sentence boundaries on the streamed mic audio, the DOA orient tiers already fire `NONE->NOISE`, and barge-in depends on clean speech. A moving head and sweeping antennas put motor sound directly into the mic array.

Workstream: record motor acoustics synchronized with motion (mic array + joint states + speaker output), build a motor-noise dataset, and train a **small realtime denoiser** that cleans the mic stream before it reaches VAD/DOA/transcription. Placement (CM4 on-board before streaming vs. a stage in the realtime bridge) and its latency budget are **OQ-9**. This is also an AVLA prerequisite: audio features (speech activity, DOA, prosody) are only as clean as the denoiser makes them. The denoiser is a fine-tune artifact delivered OTA like the rest (§4).

## 6. Hats as physical configuration

Take the NFC hats beyond personality prompts. Each hat selects a configuration:

- Conversation instructions.
- Voice profile.
- Decision-model adapter.
- VLA conditioning or adapter.
- Behavioral preferences.
- Permitted capabilities within fixed safety limits.

Example hats: **Chef** (task assistance, attentive movement), **Pirate** (playful speech, expressive gestures), **Royal** (formal speech, composed movement). Same intelligence, same robot, different behavioral configuration.

The decision adapters can be trained and evaluated through **jev-factory**'s calibrated-scorer gates (propose / explain / escalate / abstain, with separate read-only and mutating thresholds) — the gate structure is exactly the shape a "known person vs stranger vs owner" decision needs. Note: the factory exists and is tested, but its first product model is not yet trained (verified from its README, 2026-12-25).

## 7. Network deployment

| Node | Workload |
| --- | --- |
| Reachy Mini CM4 | Hardware, media, NFC, motion controller, watchdog |
| Jetson Thor | VLA, decider, perception, interaction orchestration |
| Jetson Orin | Optional auxiliary speech and embedding services |
| DGX Sparks | Higher-level reasoning, fine-tuning, evaluation; Qwen4 35B serving now |

Keep the robot-to-Thor connection direct over the LAN. Reachy's SDK supports remote audio and video via WebRTC — with a documented failure mode worth designing around: the daemon's HTTP half can answer while the media half never started (`:8443` refusing), so the media budget must include a media-health check.

Starting performance targets — **targets, not measured results**:

| Loop | Target |
| --- | --- |
| Local motion controller | 50 Hz |
| Visual perception | 10–15 Hz |
| VLA policy updates | 5–10 Hz |
| Decision model | Event-driven |
| Speech | Continuous streaming |
| Higher cognition | Asynchronous |

For calibration, published (not ours) VLA inference timings from the GR00T N1.7 model card: on an H100, ~11.7 Hz eager / ~35.9 Hz full TensorRT; **on an AGX Thor, 6.9 Hz eager / 10.7 Hz full TensorRT** (4 denoising steps, 1 camera) — the published Thor TensorRT figure already meets the top of the "VLA policy updates 5–10 Hz" target above on paper. SmolVLA reports asynchronous inference for ~30% faster response. Our own pipeline-compounded and SmolVLA-on-Thor numbers are unmeasured — **OQ-5**.

## 8. Safety and fallback

- The deterministic controller stays authoritative; the VLA and decider are **proposers** through the intent spool, never hardware commands. The spool seam is documented as local today (OQ-7 covers the cross-LAN transport); until that transport is decided and built, no learned policy may touch the robot at all.
- Wi-Fi disconnect or Thor overload → the robot retains safe local operation: the 50 Hz presence behavior (idle motion, DOA antenna lean, pat response) runs without Thor.
- Learned policies execute only inside bounded validation: joint limits, velocity limits, e-stop, and a shadow-mode agreement report before any policy is allowed to move the robot.
- Hat configurations carry permitted-capability lists inside fixed safety limits; a hat can narrow what a policy may do, never widen it.

### The decision model as behavior verifier

The decision model is served via lobes: `docs/decider.md` documents schema-scored decisions on `POST /v1/systemone`, with both Nemotron 3.5 Decision checkpoints measured and serving `decider:general` on an Orin. The jev-factory harness supplies the calibration-gate pattern (propose / explain / escalate / abstain, separate read-only and mutating thresholds) and the training/eval path for jev-like scorers — its first product model is not yet trained, so the verifier below is a pattern to build on, not a finished component. With that distinction kept, the decision model is also the **verifier of new behavior**, in three places:

1. **Offline gate.** Before a new policy or adapter enters shadow mode, the decision model scores its proposed intents against recorded context; the calibrated distribution must clear the propose / explain / escalate / abstain thresholds (separate read-only and mutating bars) on an eval suite.
2. **Runtime check.** The decider verifies intent classes as they arrive through the spool — known person, hat permissions, safety state — so a misbehaving VLA proposal is escalated or abstained, not executed.
3. **Shadow scoring.** In shadow mode the decision model independently scores every disagreement between policy and engine, feeding the agreement report Phase 4's exit depends on.

Caveat: jev-factory's first product model is not yet trained — the verifier itself is a Phase 1 workstream, not a given. And calibration on this hardware class is a recorded failure mode, not a hypothetical one: lobes' decider docs list a Clef NVFP4 build as "mis-calibrated on the Jetson AGX Thor".

## 9. Development plan

**Phase 0 — Validate the ground (no code).**
Resolve OQ-1…OQ-9 (§10): LAN topology, Thor's current deployment, the Nemotron Decision serving path, Spark fine-tune capacity, wireless media budget, action-space mapping, the LAN intent transport and engine host box, GR00T's embodiment adaptation for Reachy's DOF, and the denoiser's placement and latency budget.
*Exit:* every open question answered or explicitly bounded. **Status (2026-12-25): met** — [`phase0-validation.md`](phase0-validation.md) records the live-probe evidence and the delegated research; four operator action items remain (security password, mic routing, tether type, backend-ready state), none of which block the exit.

**Phase 1 — Integrate.**
- Note what already exists: the runtime streams mic audio to a lobes `/v1/realtime` session today, and `agent embody` already provides ears, voice and a cue-triggered mind beside the engine (not yet a sustained two-way conversation). Phase 1 must explicitly choose: extend `agent embody`, attach a separate decider process, or run both — under reachy-mini-cli's single-SDK-owner conflict rules.
- Run tethered first (daemon at `http://localhost:8000`, USB mic array on-box); move wireless only after `wireless pin` plus media-health checks, and only once OQ-7's transport is resolved.
- Connect Nemotron 3.5 Decision to the behavior engine through `agent attach` / the intent spool, and build the decision-model verifier's eval suite (jev-factory) alongside it.
- Implement NFC-driven configuration (hat → config: instructions, voice, adapters, permissions).
*Exit:* robot talks through lobes realtime; the decision model proposes intents through the spool; swapping a hat changes the active configuration.
*Status (2026-12-25): approved (operator) — D1–D6 settled; the plan of record is [`phase1-integrate.md`](phase1-integrate.md) (PR #4), execution stacked beneath it. The §3 amendment above landed with the approval (T5).*

**Phase 2 — Collect data.**
Extend recording in the style of Pollen Robotics' Marionette teleop app (the HF Space referenced in the vendored SDK — not yet defined anywhere in this repo) with synchronized camera frames, language context, robot state and actions. Record the motor-acoustics dataset (motion-synced mic + joint states + speaker) for the denoiser (§5). Settle the action representation (§5) and log demonstrations in LeRobot format.
*Exit:* dataset format agreed; first synchronized batches recorded.

**Phase 3 — Train the baseline.**
Fine-tune SmolVLA on DGX Spark (single-GPU fine-tuning is documented). Train the small realtime denoiser on the motor-acoustics dataset (placement per OQ-9). Evaluate against the deterministic behavior on agreed social-interaction metrics (metrics to be defined in Phase 2 — OQ-6).
*Exit:* a baseline policy that beats idle deterministic behavior on the agreed metrics, or an honest report of why it doesn't.

**Phase 4 — Shadow deploy on Thor.**
Deploy the policy on Thor (TensorRT), in shadow mode: the policy proposes, the deterministic validator decides, the decision model independently scores every disagreement (verifier role, §8), and everything is logged. Validate bounded physical execution against §8. Every OTA-delivered artifact re-passes this gate, not just the first.
*Exit:* ≥24 h shadow mode with zero unbounded proposals; agreement report reviewed and signed off; bounded execution demonstrably stops at joint/velocity limits and e-stop.

**Phase 5 — Compare and research.**
Compare SmolVLA vs GR00T N1.7 vs deterministic behaviors (GR00T requires the embodiment-MLP adaptation for Reachy's DOF scoped in OQ-8). Experiment with hat-conditioned policies. Begin AVLA exploration on denoised audio (speech activity, DOA, prosody).
*Exit:* comparison report; go/no-go on GR00T for Reachy; AVLA prototype direction chosen.

## 10. Open questions (unverified as of 2026-12-25)

**Phase 0 update (2026-12-25):** all nine answered or explicitly bounded — evidence: [`phase0-validation.md`](phase0-validation.md). OQ-1/3/4/6/8 answered; OQ-2/5/7/9 bounded. The table below is preserved as originally written.

| # | Question | Why it matters |
| --- | --- | --- |
| OQ-1 | Live LAN topology (robot ↔ Thor wired link, Spark fleet, Orin node status) | The whole deployment table assumes it |
| OQ-2 | Nemotron 3.5 Decision: event-driven latency budget on Thor + calibration there. The serving path is documented (`POST /v1/systemone`; both checkpoints measured and serving `decider:general` on an Orin — lobes `docs/decider.md`), but Thor calibration is unproven — a Clef NVFP4 build is recorded mis-calibrated on AGX Thor | Phase 1 depends on it |
| OQ-3 | Action-space mapping: 9-dim Cartesian head vs true joint space | Data collection format depends on it |
| OQ-4 | Spark fine-tune capacity for GR00T (40 GB+ requirement) | Phase 3/5 feasibility |
| OQ-5 | Our own Thor pipeline timings — the GR00T card publishes 6.9 Hz eager / 10.7 Hz TensorRT on AGX Thor, but SmolVLA and the compounded speech+decision+VLA pipeline are unmeasured | The §7 targets are targets |
| OQ-6 | Social-interaction metrics for "beats idle behavior" | Phase 3 exit criterion is otherwise empty |
| OQ-7 | LAN intent transport: how Thor proposals reach a robot-side spool (ssh-mounted spool dir, forwarded socket, or daemon HTTP), and which box hosts the 50 Hz engine + spool | The architectural keystone is documented local-only |
| OQ-8 | GR00T embodiment adaptation: per-embodiment MLPs must be trained for Reachy's degrees of freedom (head pitch/yaw + height, antennas, body yaw) | Phase 5 go/no-go hinges on it |
| OQ-9 | Motor-denoiser placement and latency budget (CM4 on-board before streaming vs. a stage in the realtime bridge); motor-acoustics dataset scope | The hearing chain (server VAD, DOA, barge-in) degrades with motion noise |

Also unverified: Reachy Mini Wireless bandwidth/power for continuous WebRTC media to Thor over Wi-Fi; NFC hat adapter-switching mechanics (custom personalities are documented as supported; the config-loading mechanism is ours to build).

## 11. Risks

- **Pretrained VLAs are manipulation-shaped.** Both candidates were pretrained on arm manipulation data; social head/antenna behavior is a different distribution. The custom-VLA direction exists because of this.
- **Decision-model calibration.** A "do I know this person?" model that is wrong is a social failure, not just a miss. jev-factory's calibrated gates (abstain included) are the mitigation — and calibration failure on this hardware class is recorded, not hypothetical: lobes' decider docs list a Clef NVFP4 build as "mis-calibrated on the Jetson AGX Thor".
- **Latency compounding.** Speech + decision + VLA on one Thor must be measured as a pipeline, not per model. OQ-5.
- **Wireless fragility.** The safety design (§8) assumes Wi-Fi can fail; the media budget must be measured, not assumed.

## 12. References

Retrieved 2026-12-25.

- `nvidia/GR00T-N1.7-3B` model card — https://huggingface.co/nvidia/GR00T-N1.7-3B (architecture, licenses, inference timings, embodiment MLPs)
- Isaac GR00T 1.7 on Jetson Thor — https://www.jetson-ai-lab.com/tutorials/groot_n17_on_thor (TensorRT engine build on Thor, 128 GB unified memory)
- Fine-tune GR00T N1.7 and deploy on Jetson Thor — https://wiki.seeedstudio.com/fine_tune_gr00t_n1.7_for_rebot_arm_and_deploy_on_robotics_j601 (`NEW_EMBODIMENT` fine-tune path, LeRobot dataset format, Thor container)
- SmolVLA — https://huggingface.co/blog/smolvla (450M, `lerobot/smolvla_base`, flow-matching action expert; asynchronous inference ~30% faster response)
- SmolVLA explained — https://www.openrobotics.dev/blog/smolvla (fine-tuning on your own data required; single-GPU fine-tune)
- Local: `reachy-mini-cli` README (intent spool, `agent attach`, 50 Hz behavior engine, DOA mic array, `agent embody`, lobes `/v1/realtime` mic streaming)
- Local: `reachy-mini-cli/docs/operating-reachy.md` (daemon `http` transport, `REACHY_BASE_URL` default `http://localhost:8000`, `wireless` discovery/pin, `/ws/sdk` media-owner caveat, Silero server VAD, DOA `NONE->NOISE` tier)
- Local: `reachy-mini-cli/docs/specs/2026-07-22-realtime-hearing-over-the-lobes-wire.md:121` (the `:8443` media-half failure state: "the daemon's HTTP half answers while :8443 refuses — the media half never started")
- Local: `lobes-cli/docs/decider.md` (schema-scored decisions on `POST /v1/systemone`; Nemotron 3.5 Decision 8B BF16/NVFP4 measured and serving `decider:general` on an Orin; Clef NVFP4 recorded mis-calibrated on AGX Thor)
- Local: `embodiment` README (STT/TTS roles local; Hebrew TTS `notmax123/BlueTTS2.5-onnx`; English voice text-only gap), `lobes-cli` README (audio overlay `lobes init --fleet --audio`; STT + TTS backends with zero-shot voice cloning; realtime bridge), `jev-factory` README (calibrated scorer gates; first model not trained)
- Local: `embodiment/docs/live-test-results/2026-09-22-t21-acceptance.md` (t21 latency figures; verdict placeholder unfilled)
- Nemotron 3.5 Decision model cards — https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Decision-8B-BF16 and https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4 (BF16 fine-tuning base ~17 GB; NVFP4 ~7.09 GB of weights for Blackwell; retrieved via the review pass, 2026-12-25)
- SmolVLA model card — https://huggingface.co/lerobot/smolvla_base (Apache-2.0; multi-view images + state + instruction in, continuous actions out; fine-tune on your own data; fetched 2026-12-25)
- Renesas SmolVLA-450M runner card — https://huggingface.co/Renesas/SmolVLA-450M (50-step chunk output format)
- GR00T N1.7 third-party summary — https://physicalfleet.io/physical-ai-models/nvidia-gr00t-n1-7 (source of the chunks-of-40 / 16 GB+ / 40 GB+ figures; third-party, not primary)
- Marionette teleop app — https://huggingface.co/spaces/RemiFabre/marionette (referenced in the vendored SDK; the recording style Phase 2 extends)