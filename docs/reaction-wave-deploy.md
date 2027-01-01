# Reaction wave — deploy & resume runbook (any robot)

How to deploy `PHASE1_FEATURE_REACTION` from the unmerged branch
`phase1/reaction-wave`, resume a stopped session, or bring the feature up on a
**new robot** from this repo alone. Written 2027-01-01 after the first live
test; every step below was executed at least once on Thor.

Prerequisite: the base install per `docs/deploy-thor.md` §3 (app venv, systemd
user unit `reachy-app`, env file `~/.config/reachy-app/reachy-app.env`).
The daemon base URL used below lives in `docs/deploy-thor.md` §4 — the only
place IPs live; this doc never repeats it.

## 1. Env keys

Append-only edits to the env file (back it up first; never print key values):

| Key | Value | What it does |
|---|---|---|
| `PHASE1_FEATURE_REACTION` | `on` | Master toggle (default OFF = ears-only, zero reaction code paths) |
| `PHASE1_ROBOT_DAEMON_URL` | daemon base URL (§4 of deploy-thor.md) | MotionExecutor + sound backend target |
| `PHASE1_FEATURE_AUDIO_IN` | `on` | (already set for V3) mic producer + trigger |
| `PHASE1_MIC_SOURCE` | `sdk` | (already set) the robot's own microphone via WebRTC |

```bash
ENVF=~/.config/reachy-app/reachy-app.env
cp -a $ENVF $ENVF.bak-reaction-$(date +%Y%m%d-%H%M%S)
grep -q '^PHASE1_FEATURE_REACTION=' $ENVF || echo 'PHASE1_FEATURE_REACTION=on' >> $ENVF
grep -q '^PHASE1_ROBOT_DAEMON_URL=' $ENVF || echo 'PHASE1_ROBOT_DAEMON_URL=<daemon base from deploy-thor.md §4>' >> $ENVF
```

## 2. Deploy

```bash
cd <repo>                      # e.g. /home/thor/reachy-mini-app
git fetch origin phase1/reaction-wave
git checkout -B phase1/reaction-wave origin/phase1/reaction-wave
systemctl --user restart reachy-app
sleep 14 && systemctl --user is-active reachy-app   # -> active
```

## 3. Verify (all four must pass before the operator speaks)

1. `curl -s localhost:8042/phase1/status` → HTTP 200 (never 500 — that was
   finding 6, fixed in `62645eb`); `reaction.enabled: true`, `named_drops: 0`.
2. `audio.last_outcome: ok` — the mic converges AFTER the restart recovery
   window (~40 s on Thor; `media_generation` climbs then stabilizes). Wait it
   out; do not restart again mid-recovery.
3. Head pose upright: `GET <daemon>/api/state/present_head_pose` — drooped
   (~24–30° nose-down) → wake, §4 below.
4. Idle motion visible: a subtle constant head movement = the idle loop alive.

## 4. Wake discipline (the droop-pin mechanism)

After ANY restart the head may be drooped. Cure:

```bash
curl -s -X POST <daemon>/api/move/play/wake_up    # transient 400? retry ONCE
```

**If `wake_up` has no effect and moves are ALWAYS running** — the idle loop
captured a drooped base pose at startup and re-issues it every leg (finding 7,
open). The cure breaks the loop:

1. `PHASE1_FEATURE_REACTION=off` in the env + restart (idle thread stops).
2. `wake_up` uncontested → verify pose upright.
3. `PHASE1_FEATURE_REACTION=on` + restart → the idle base is now captured
   upright.

Motors stay `enabled` (daemon-side torque) throughout; the app never requests
a mode change and its exit path never releases torque.

## 5. Acceptance (the operator live test)

1. **Probe first** (gateway lane, independent of the app):
   ```bash
   set -a; . ~/.config/reachy-app/reachy-app.env; set +a
   .venv/bin/python scripts/realtime-duplex-probe.py [phrase.wav]
   ```
   Expect: `transcription` (clean text) → `reply text` (model-generated) →
   `audio deltas: N` → `REPLY AUDIO: WORKS`. The probe feeds the phrase, then
   **trailing silence** — the server VAD commits a turn only on speech followed
   by silence in a continuous stream; never stop the feed mid-session.
2. **Operator speaks** one clear, complete sentence (≥ 6 characters — shorter
   fragments are a deliberate named drop, `move_skipped_fragment`). Expect, in
   order: transcript in `audio.last_transcript` → model reply in
   `reaction.last_reply_text` (~0.25 s from turn-commit) → reply plays through
   the robot's own speaker → a move (nod/shake/tilt) in parallel.
3. **Echo guard**: during playback + 1.5 s the robot does NOT react to its own
   voice (named `self_echo_guard` drops). **No barge-in by design** — wait for
   the reply to finish before speaking again.

## 6. Rollback

`PHASE1_FEATURE_REACTION=off` + restart → ears-only (the V3 audio loop is
unaffected). Env backups: `$ENVF.bak-reaction-*`. No robot state beyond the
app's own session flow is touched by the toggle.

## 7. Safety invariants (tested; do not bypass)

- Every goto leg ≤ 10° — hard clamp in code, table-driven test over the whole
  vocabulary.
- The executor NEVER calls `set_mode`/`disable`/`release` (source-invariant
  test); torque is daemon-owned.
- The idle loop halts on ANY failure (fail-safe: no motion on error, ever).
- Default-off invariant: toggle off → zero reaction code paths run.
- The echo guard is MANDATORY: the realtime session has `aec_mode: none` and
  the CM4 board has NO hardware AEC (measured 2027-01-01: both capture
  channels bit-identical even while the speaker plays — see §10 entry 73,
  `docs/phase1-integrate.md`). Without the guard the robot talks to itself.

## 8. Known costs / open items

- No barge-in during playback + 1.5 s (echo-guard window). True client-side
  AEC (the app holds the reply PCM as a cancellation reference) is the future
  wave that would remove this cost.
- Finding 7 (open): idle-base re-capture per leg, or startup wake, so a
  drooped base can never pin the pose.
- The origin of the first observed droop is not root-caused (the pinning
  mechanism is; the uncontested wake cure is proven).
- AEC vendor-doc/hardware mismatch (lobes docs claim firmware AEC; the board
  does not deliver it) — upstream report pending operator call.
