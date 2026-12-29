# Vision media path — design of record

Companion to [`phase1-integrate.md`](phase1-integrate.md) (plan of record, §10 = execution log),
[`deploy-thor.md`](deploy-thor.md) (runbook), and [`handoff-design.md`](handoff-design.md).
This doc is the **as-built design** for one subsystem: how a camera frame travels from the
robot to Nemotron-VL, what is measured about that path today, and the operator-confirmed
fix design for the break in it.

**Status (2026-12-29): fix confirmed in design, implementation pending a runtime probe.**
The frame path is broken and root-caused to one component (the SDK's video-pipeline
construction); the robot, daemon, gateway, and model are all independently proven healthy.

## 1. System context

```
 Reachy Mini (CM4)              Thor (Jetson)                         Lobes gateway
 ┌─────────────────┐  WebRTC   ┌──────────────────────┐   bearer    ┌───────────────┐
 │ vendor daemon   │◄─────────►│ reachy-mini-app      │◄───────────►│ :8000         │
 │ :8000 (HTTP)    │  H264+OPUS│  :8042 (status API)  │   OpenAI    │ /v1/...       │
 │  camera/motion  │           │  SDK MediaManager    │   shape     │ WORKER lane:  │
 │  torque state   │           │  phase1/vision       │             │ nemotron-3.5- │
 └─────────────────┘           └──────────────────────┘             │ super-vl      │
                                                                       └───────────────┘
 supervision: read-only cron (*/5) on Thor → GET /phase1/status + daemon probes
 config: ~/.config/reachy-app/reachy-app.env (mode 600); secrets via `grant`, in-process only
```

Design rules that bind this subsystem (from the program's standing constraints):

- No hardcoded IP/URL literals; hosts come from config only.
- Secrets never printed or stored by app code; bearer resolved in-process via `grant`.
- The app is **observation-only** on the vision lane: zero `reachy_mini` daemon-control
  imports in `phase1/vision/` (grep + test verified, PR #24). Motion is a separate wave
  with an explicit operator motion-go.
- Single media owner: the app and any other media consumer (e.g. a presence engine)
  cannot hold the camera at once; one yields.

## 2. The frame path, link by link

| # | Link | Component | Status |
|---|------|-----------|--------|
| 1 | Robot captures + publishes video | CM4 daemon, WebRTC | **proven** — H264 pt=97 constrained-baseline offered and negotiated; RTP flowing |
| 2 | WebRTC session to Thor | SDK `webrtcsrc` client | **proven** — ICE connected, pipeline PLAYING, no teardown |
| 3 | Video pad → video pipeline | SDK `_webrtcsrc_pad_added_cb` | **BROKEN** — the chain is never built (below) |
| 4 | Pipeline → JPEG frame | `get_frame_jpeg()` | returns `None` (consequence of #3) |
| 5 | Frame → VLM observation | `SdkFrameSource` → `VisionWorker` (0.2 Hz) | **proven** — samples on schedule, degrades by name (`frame_source_unavailable`) |
| 6 | Observation → Nemotron | `VisionClient` → gateway WORKER lane | **proven** — bearer smoke through gateway → "Red", 377 tokens (§10 entry 55) |

The break is exactly one link: **#3**. Everything upstream of it delivers encoded video to
the client; everything downstream of it is ready to consume decoded frames.

## 3. Root cause — what is measured vs. what is hypothesis

**Measured** (bounded `GST_DEBUG` capture, `/tmp/webrtc-debug.log` on Thor, 2026-12-28):

- Both tracks negotiate: audio OPUS pt=100 and video H264 pt=97; transceivers configured,
  pads present, ICE connected, pipeline reaches PLAYING and stays there.
- Video RTP **is received** — sticky caps event on the video pad carries
  `media=video, payload=97, H264, ssrc=1419998435`.
- The video pipeline elements (`videoconvert`, `videoscale`, `videorate`, `appsink_video`)
  are **never created** — zero log hits across the capture. `get_frame_jpeg()` → `None`.
- Audio send works (separate explicit OPUS sink-pad search finds `sink_0` pt=100).
  Audio receive fails `not-negotiated (-4)` on `nicesrc0` — a **separate, known defect**
  (§10 entry 53), queued for the V3 audio wave, not this fix.

**Falsified hypothesis** (this is why the doc records it): the earlier inference that the
callback's name check (`pad.get_name().startswith("video")`) never matches because
webrtcsrc pads are named `src_*`. `gst-inspect-1.0 webrtcsrc` on Thor shows the SRC pad
templates are **`video_%u` / `audio_%u`** (plus `req_*` variants) — the name check *can*
match. Pad naming on the live client (`src_0`/`src_1` seen in the debug log) belongs to a
different element than the one the callback is wired to; the runtime probe settles which
pads the callback actually sees.

**Confirmed mechanism (probe-landed 2026-12-29 — the confirmation gate is satisfied; two bounded runs, robot idle, no motion, media acquire/release identical to the app's own flow; logs `/tmp/probe-pads.log` and `/tmp/probe-pads2.log` on Thor):**

- **Probe run 1** (wrapper logged, SDK routing not exercised): unlinked `video_0` caps = `application/x-rtp, media=video, payload=97, H264, packetization-mode=1, constrained-baseline`; `audio_0` caps = `application/x-rtp, OPUS, pt=100`. **webrtcsrc hands the consumer encoded media.** webrtcsrc contains a lazy internal decode path (`rtph264depay0`, `h264parse0`, `decodebin3-1`, `nvv4l2decoder4`) that is *not* wired to the output pad.
- **Probe run 2** (delegated to the untouched production routing): pad-added fires for `video_0`/`audio_0` (names match the SDK's `startswith` check — the video branch **is** entered); the SDK's chain **is** built (`queue1`, `videoconvert0`, `videoscale0`, `videorate0` all present in the pipeline); but `video_0` ends up **linked=True with caps=None** — the link happened at pad-added time, before caps existed, and negotiated nothing. `read()` → `None` ×2 — identical to production (`frame_source_unavailable`).
- **Therefore two compounding defects:** (1) the SDK links at pad-added time before caps exist, so the negotiated link is empty; (2) even with caps present, the chain has no depayloader/decoder, so encoded `application/x-rtp` can never negotiate into `videoconvert`. The audio pad behaved differently (negotiated to raw S16LE 16 kHz/stereo once linked — webrtcsrc's internal OPUS decode activated); the audio-receive `not-negotiated` on `nicesrc0` remains entry 53's defect, queued for the V3 wave.

**Post-fix verification + a corrected mechanism (probe v3/v4/v5 + a local binding probe, 2026-12-29 — §10 entry 59):** the override shipped (PR #28–#33) and the chain is now **verified correct on-wire** — the pad links, the decode chain builds, every hop reads `linked=True`, zero pipeline errors. Two findings refined the picture:

- **A one-line truthiness bug sabotaged the first five deploys (measured, then fixed in PR #33).** `Gst.Pad.link()` returns a `Gst.PadLinkReturn` **enum**, and `PadLinkReturn.OK` has value `0` and is **falsy** in PyGObject. The override's `if not pad.link(...)` was exactly inverted — it tore down *successful* links and silently proceeded on *refused* ones. That is why earlier runs reported "link failed" against peers that actually linked, and "built" a chain that was never connected. Fixed by comparing `!= Gst.PadLinkReturn.OK`; the test fake now returns the genuine enum so every success-path test guards against a regression.
- **"Linking stops the push" was a false hypothesis, refuted by probe v5.** Probe v3 (06:11) saw `video_0` push 1629 RTP buffers/6 s while effectively unlinked; probes v4/v5 (06:41–06:46) saw **zero** — and in v5 the *unlinked* pad also saw zero, with the pipeline failing `nicesrc0: not-linked` (entry 53's receive-transport defect, now on the video side). The real variable is **robot/transport state over time**, not the app's chain. **The frame path is blocked upstream of the override, at the robot/transport** — the robot stopped streaming video, and the daemon exposes no video-track status surface to observe why from Thor. The override is correct and stays; the acceptance flip (`last_outcome`) is pending robot-side video delivery (V3 wave / operator-authorized robot-side recovery).

## 4. Fix design — app-level override (operator-confirmed)

Operator directive (verbatim, 2026-12-29): *"But old code can be controlled by our app.
So we retain and and use it for now?"* → *"I confirm that change."*

Design: **retain the vendor SDK untouched; install the corrected routing as a startup
override in `reachy-mini-app`** — the same pattern already shipped for
`app.daemon_on_localhost = False` (pin boundary normalization).

1. **Where:** a small module (e.g. `reachy_mini_app/media_override.py`) applied at app
   start, before `MediaManager` constructs the WEBRTC backend. No edits to site-packages;
   no fork dependency for the "for now" period.
2. **What it does:** replaces/wraps the pad-added handler so a received pad is classified
   by **media type (caps)**, not by name prefix. For video pads the override builds a
   chain that can actually negotiate the offered caps — decoded path
   (`... → depayloader → parser → decoder → videoconvert → ... → appsink(BGR)`) when the
   pad carries encoded media, passing through unchanged when it carries raw video.
   **Decoder choice (resolved, probe-time fact):** Thor carries `avdec_h264`,
   `openh264dec`, `rtph264depay`, `h264parse` (gst-inspect, 2026-12-29). The override
   prefers `avdec_h264` (system-memory output, negotiates directly into `videoconvert`),
   falls back to `openh264dec`, and **deliberately excludes `nvv4l2decoder`** — its NVMM
   output would need an `nvvidconv` hop, and 720p30 CPU decode is trivial on Thor.
   Implementation: `reachy_mini_app/media_override.py` (caps-driven construction with a
   bounded 15 s caps wait; audio pads delegate to the untouched SDK handler; every
   failure path degrades by name), with mock-only tests in `tests/test_media_override.py`.
3. **Contract preserved:** the override must leave `get_frame_jpeg()` semantics intact —
   `SdkFrameSource`, `VisionWorker`, and every downstream consumer are unchanged and
   already proven. The override only fixes link #3.
4. **Failure behavior preserved:** if the override cannot build a negotiable chain, the
   lane degrades by name (`frame_source_unavailable`) exactly as today — no crash, no
   retry storm, no silent state.
5. **Cleanup path (later, not now):** the same fix lands as a patch to the SDK fork
   (`OriNachum/reachy_mini`) once the probe confirms the mechanism; the override is then
   removed. The fork patch is the proper home; the override is the operator-chosen
   interim.
6. **Verification — ACHIEVED (2026-12-29, §10 entry 60):** the flip landed. `/phase1/status`
   vision `last_outcome` changed from `frame_source_unavailable` / `VisionTimeoutError` to
   `ok` and is sustained (observations climbing, zero transport errors). The last blocker was
   a measured timeout margin — 10.52 s of Nemotron-VL inference vs the 10.0 s client default —
   fixed in PR #35 (30 s default + `PHASE1_VISION_TIMEOUT_S` knob).

## 5. Safety and operational constraints (unchanged by this fix)

- The fix is app-side and **cannot move the robot**: no daemon-control imports in the
  vision lane, `demo_motion=off`. Motion waves always require an explicit operator
  motion-go; physical motion ≤ 10° per move; calibration ≤ 1.5°.
- Robot handling procedure if robot-side state ever changes: **sleep flow via SDK first
  (`/api/move/play/goto_sleep`), then torque release is safe "as needed"** (operator
  grant). Never leave the robot engine-off + detorqued unattended (~24° droop).
- At record time the robot is idle and safe: motors `enabled` (torque held), head at rest,
  app-lock `free`, no presence engine running anywhere checked.
- The supervised session runs per runbook §6 (foreground/D4 discipline); the debug
  capture instance must be replaced by a clean start (no `GST_DEBUG`) as part of the
  fix deploy.

## 6. What stays open

| Item | State |
|---|---|
| Runtime probe (which pads the callback sees, with caps) | **landed 2026-12-29** — five bounded runs (v1–v5); mechanism confirmed then corrected (§3); logs on Thor |
| Decoder availability on Thor (`avdec_h264` / `openh264dec`) | **resolved** — both present; `avdec_h264` preferred (§4) |
| Media override (the chain fix itself) | **implemented + verified correct on-wire** (PR #28–#33): pad links, decode chain builds, all hops `linked=True`, zero pipeline errors; `PadLinkReturn.OK` truthiness bug fixed + regression-pinned (§3) |
| Frame-path acceptance (`last_outcome` flips from `frame_source_unavailable`) | **LANDED 2026-12-29 (§10 entry 60, PR #35)** — `last_outcome` flipped to `ok` and is sustained (observations climbing, zero transport errors); the full chain is proven end-to-end. The last blocker was a measured timeout margin (10.52 s inference vs the 10.0 s default), fixed (30 s + `PHASE1_VISION_TIMEOUT_S`). Residual risk: entry 53's `nicesrc0` receive defect is **intermittent** — it strikes some restarts (→ a `frame_source_unavailable` session); V3 wave queued |
| Audio-receive `not-negotiated` on `nicesrc0` (entry 53) | separate defect, V3 audio wave, operator go |
| SDK-fork patch carrying the same fix | **unblocked** — the override is proven end-to-end (frames flowing, `ok`); the cleanup may now proceed to carry the fix into `OriNachum/reachy_mini` |
| Visible robot behavior (actuation/motion wave) | not built; operator motion-go required |
| Item-3 calibration re-run | needs controlled motion re-test + operator go |