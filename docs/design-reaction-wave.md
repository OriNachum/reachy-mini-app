# Reaction wave — design of record (DRAFT, pending operator review)

Companion to [`phase1-integrate.md`](phase1-integrate.md) (§10 = execution log).
Status: **DRAFT — opened for operator review, not merged as final, nothing built or executed.**

## 1. Requirement (operator, verbatim)

> "note it should be either automatic, or the agent should be able to decide
> by hearing to wake up"

and the standing expectation demonstrated 2027-01-01: when the operator speaks
to the robot, the robot **reacts** — visibly and audibly. Today it does neither
by design: the app listens and proposes, and never acts (no motion executor,
no speech output wired). This wave closes that gap in small, individually
approved steps.

## 2. Measured foundation (all proven 2027-01-01, §10 entry 72)

| Capability | State | Evidence |
|---|---|---|
| Voice in | **proven live** | operator utterance → VAD segmentation → STT transcript `לפתור לי פה` exposed via `last_transcript`; 3 proposals written (dry-run gated) |
| Robot voice out | **proven live, operator-confirmed** | gateway TTS (Hebrew) → WAV → daemon `sounds/upload` + `play_sound` → **heard by the operator** through the robot's own speaker, with the app holding WebRTC media (daemon local-play coexists with the app's media hold — no conflict) |
| Wake move | **proven live, operator-go'd** | vendor `POST /api/move/play/wake_up`: pitch +27.5° → −0.9°, motors `enabled` throughout, `/api/move/running` empty after; abort path `/api/move/stop` available |
| Droop behavior | **measured** | post-boot torque-off window sags the head ~24-27°; daemon torque-enable then HOLDS whatever pose (droop-included) — the exact state this wave must not leave unattended |
| Decision lane | built, coin-flip-prone on fragments | decider `acknowledge` answered with conf 0.547 on a 4-char fragment vs 0.9196 on a full phrase — wake decisions need a transcript-quality gate |

## 3. Design

### 3.1 Reaction intents

One consumer, two intent kinds, both emitted by the existing speech trigger's
decision path (no new perception lane):

- **`wake`** — raise the head from a drooped/sleep pose (vendor choreography).
- **`speak`** — audible acknowledgement through the robot's own speaker.

The trigger already sends bounded `questions` to the decider per utterance.
The wave adds question dimensions (`wake`, `speak` — choice + confidence) to
the SAME decider round-trip; the wire shape is the established `questions`
dict (wave 2.5). No new model, no new service.

### 3.2 Decision gates (false-wake defence)

1. **Transcript-quality gate:** reactions fire only when the transcript meets
   a minimum length (default ≥ 6 chars — measured: fragments of 4 chars gave
   decider coin-flips; full phrases gave 0.92).
2. **Confidence threshold:** `wake`/`speak` fire only above a configured
   confidence (default 0.7; measured coin-flip zone is ≤ 0.55).
3. **Hysteresis:** a `wake` intent is skipped when the head is already
   upright (pose read via daemon `/api/state/present_head_pose`, pitch within
   a neutral band) or when a wake executed within a cooldown window
   (default 60 s). No wake-on-wake storms.
4. **Named drops:** every suppressed reaction is a named outcome in the
   status block (`wake_skipped_upright`, `wake_skipped_fragment`, …) — the
   established named-degradation discipline; never silent.

### 3.3 Executors

- **Motion seam (new, minimal, default-off):** a `MotionExecutor` whose ONLY
  permitted operations this wave are vendor choreographies via the daemon API
  (`play/wake_up` this wave; `play/goto_sleep` only as the operator-directed
  hand-back move). No free-form `set_target` joint control in this wave — that
  stays a later wave with the ≤10°/move discipline enforced in code.
  Pre/post pose read; `/api/move/stop` wired as the abort. **Never releases
  torque**: the executor never calls a disable path; motors stay `enabled`
  before, during, after (the droop rule).
- **Sound seam (exists):** `voice_out.py` already designs `SdkSoundBackend`
  (in-process) and `DaemonHttpSoundBackend` (upload-then-play). The demo
  proved the daemon backend live; this wave wires it through the app with the
  TTS client (gateway `/v1/audio/speech`, PCM→WAV wrap) as the audio source.

### 3.4 Acknowledgement content — operator decision needed

Two options (recommendation: A first):

- **A. Fixed phrase set** (e.g. `אני כאן`, `שומע אותך`) — deterministic,
  testable, zero latency beyond TTS; no content risk.
- **B. Decider-generated reply** — richer, but adds a generation lane,
  content review, and latency; defer to a later wave if wanted.

### 3.5 Automatic wake (the "automatic" half of the requirement)

At startup / torque-enable, the app reads the head pose; if the pitch is
outside the neutral band (drooped), it executes the same `wake` choreography
once, then holds. This cures the exact 2027-01-01 incident (robot booted
drooped and stayed drooped until the operator intervened). Still default-off
until the operator enables it; it requires NO hearing — it is the safety half.

### 3.6 Feature toggle + status

- `PHASE1_FEATURE_REACTION` — default **off** (default-off discipline). Off =
  zero reaction code paths run; the speech lane keeps its current
  proposal-only behaviour untouched.
- `/phase1/status` gains a `reaction` block: `{enabled, last_intent,
  last_outcome, last_reaction_ts, named_drops}` — values only, no keys, no
  IPs.

### 3.7 Governance — operator decision needed (the hard one)

The standing rule is: **the mic path is observation/proposal-only; motion and
speaker moments need operator go.** This wave deliberately crosses that
boundary — voice-decided wake IS motion-on-hearing. Two governance models:

- **A. Standing go:** enabling `PHASE1_FEATURE_REACTION=on` IS the go; the
  agent then decides per-utterance within the hard rails (quality gate,
  confidence, hysteresis, vendor moves only, torque never released). This
  matches "the agent should be able to decide by hearing".
- **B. Per-moment go:** every wake/speak still needs an explicit operator
  confirmation at runtime. Safer, but defeats the requirement.

Recommendation: **A**, with the rails in §3.2-3.3 as non-negotiable code
invariants (tested), because the rails — not the judgement — are what keep it
safe. The operator's word is the final call.

## 4. Wave split (each step approved individually before dispatch)

| Wave | Content | Depends on | Risk |
|---|---|---|---|
| **R3 — automatic boot wake** | §3.5: pose-read + one vendor `wake_up` at startup when drooped; toggle + status | nothing new | lowest — no hearing, no judgement, cures the measured incident |
| **R2 — spoken acknowledgement** | §3.3 sound seam wired + §3.4 option A phrases + TTS client; toggle + status | proven TTS/daemon path | low — sound only, no motion |
| **R1 — voice-decided wake** | §3.1-3.3: decider `wake` dimension + gates + MotionExecutor (vendor move only) + hysteresis | R3 (executor), operator governance answer (§3.7) | medium — crosses the mic→motion boundary; the rails must be tested first |
| **R4 — head-turn-toward-voice** | direction-of-arrival + fine joint control (≤10°/move in code) | R1 | parked — needs the motion seam grown past vendor choreography |

Recommended order **R3 → R2 → R1** (ascending risk; R3 alone already fixes
the visible "robot looks dead at boot" problem).

## 5. Acceptance criteria (per wave, all measured)

- **R3:** reboot the robot with the head drooped → head upright within 60 s
  of daemon up, motors `enabled` throughout, zero operator input; toggle off
  → no motion at all; status `reaction` block names the outcome.
- **R2:** operator utterance (≥ gate length, conf ≥ threshold) → audible
  Hebrew acknowledgement within 10 s; `/api/media/stop_sound` aborts; no key
  material in logs/status; toggle off → silence.
- **R1:** speak a wake-style phrase from a drooped pose → head rises; casual
  speech → NO wake (named drop visible); fragment speech → no wake (quality
  gate); two utterances within cooldown → one wake (hysteresis); motors
  `enabled` at all times; toggle off → no motion path exists.

## 6. Risks and honest gaps

- **False wakes** (ambient speech/TV): mitigated by §3.2 gates, not eliminated;
  the toggle is the kill switch.
- **Decider quality on Hebrew fragments** is measured-weak (conf 0.547 on 4
  chars) — the length gate is a band-aid; better STT segmentation is a
  separate concern.
- **Vendor choreography opacity:** `wake_up` is a black-box move; we control
  start/abort/pose-read, not the trajectory. The ≤10°/move discipline cannot
  be verified inside a vendor choreography — recorded as an accepted limit
  for R1 (same category as the handoff's `goto_sleep` usage).
- **Media-hold interaction:** the demo proved daemon local-play works while
  the app holds WebRTC media; a future SDK-side change could alter that —
  R2's tests must re-prove it, not assume it.
- **Nothing here is built.** No code paths, no toggles, no robot state. This
  document is the review surface only.

## 7. Open questions for the operator

1. §3.4 — acknowledgement content: fixed phrases (recommended first) or
   generated replies?
2. §3.7 — governance model: standing go on toggle (recommended) or per-moment?
3. §4 — wave order: R3 → R2 → R1 as recommended, or R1 first (the hearing
   half is what was asked for)?
4. R4 parked — confirm, or keep it visible in the wave list?