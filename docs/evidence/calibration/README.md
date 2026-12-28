# Calibration evidence — item 3 (stiffness / yaw-tracking), 2026-12-27

Raw run artifacts cited by `docs/phase1-integrate.md` §10 entries of
2026-12-27 (guard-fix entry, run #2 entry, run #3 entry). These are the
authoritative records behind the recomputed facts; `scripts/calibration/`
holds the scripts that produced and re-analyzed them.

Provenance: captured from `/tmp/opencode/phase1-exec/` on the operator's
orin host (the working directory for the item-3 calibration work), which
drove the robot CM4 daemon at `http://192.168.1.162:8000` over the CLI
engine's exclusive-control handoff (`systemctl stop/start reachy-runtime`
around each run). All runs executed 2026-12-27 under operator motion-go.

## Scripts (`scripts/calibration/`)

| File | What it is |
|---|---|
| `yaw-calibration.py` | Run #2 — yaw-calibration v2 (waypoint bug `mid = sign / 2.0` fixed; bounded catch-up `_interp_pose`, `max_attempts=8`). Carries the FIXED `_rot_angle_deg` guard (SVD-orthonormalise + atan2). Drift mechanism left OPEN in §10. |
| `stiffness-ladder.py` | Run #3 — stiffness ladder: re-anchor to captured rest pose, then rungs A=0.5/1/2/3/4/5° with hold/transit. Guard fixed identically. |
| `validate-reanchor.py` | Offline validation of the re-anchor math (bounded 3-step re-anchor from a rotated pose back to rest). Guard fixed identically. |
| `validate-guard.py` | Guard-fix validation harness (run on CM4 `/venvs/mini_daemon/bin/python` — needs scipy). OLD trace/acos collapses to 0° on the non-orthonormal API matrix; NEW matches scipy ground truth to ~1e-14°. |
| `diag-single-goto.py` | Single-goto diagnostic (operator motion-go): one pure +1.5° yaw goto with a 6 s hold. Proved command path clean; head realizes ~28% and stalls (yaw stiction). |
| `recompute-runs.py` | Recomputes the run #2/#3 headline facts from the saved evidence files; the grounding for the §10 entries (file-verified vs recorded-not-re-derived). |

Motion discipline enforced by all scripts: ≤10° per move (calibration steps
≤1.5°), neutral = captured rest pose, `enable_motors()` before `set_target`,
finally-guaranteed restore + `disable_motors()`, SDK turn-off
(`media_manager.close()` + `client.disconnect()`), never a hard shutdown.

## Configuration — REQUIRED, no defaults (operator directive: config-only)

The network scripts (`yaw-calibration.py`, `stiffness-ladder.py`,
`validate-reanchor.py`, `diag-single-goto.py`) read the robot daemon base
URL from the environment. There are NO hardcoded IP/URL defaults anywhere
in the scripts — unset config fails fast at startup with an actionable
error. The SDK host is derived from the same config (no second variable).

| Env var | Meaning | Default |
|---|---|---|
| `REACHY_LAN_BASE_URL` | Full robot daemon base URL | REQUIRED — none |

Example (2026-12-27 runs used the CM4 daemon at `http://192.168.1.162:8000`;
substitute your robot's current address — never bake it into code):

```bash
export REACHY_LAN_BASE_URL="http://192.168.1.162:8000"
python scripts/calibration/yaw-calibration.py
```

The offline scripts (`recompute-runs.py`, `validate-guard.py`) never touch
the network and require no configuration.

## Evidence files

| File | Run | Contents |
|---|---|---|
| `yaw-calibration-live-samples.json` | #2 | 1645 samples + 214-event log + baseline matrix + verify. The authoritative failure record: blind first leg (`dist_deg=0.0` under the broken guard), 23 `leg_skipped` (6.72–29.62°), target-drift envelope, realized tracking, end residual −6.63°, clean exit. |
| `live-calibration2.log` | #2 | Console log of run #2 (window CM4 17:01:35–17:08:44 UTC). |
| `stiffness-live-samples.json` | #3 | 389 samples — re-anchor 22.93°→near-neutral, ladder rungs, clean exit. |
| `live-run3.log` | #3 | Console log of run #3 (REANCHOR, LADDER_DONE, REST_VERIFY). |
| `analysis-per-rung.json` | #3 | Per-rung analysis (A, dyaw, error p/m, cp/cm, dI_vec); realized yaw spread 32% at A=5°. |
| `diag-single-goto-live-samples.json` | diag | 138 samples — the single-goto diagnostic evidence (clean target, realized stall at ~0.47°). |

## Known data gap

An earlier yaw-calibration attempt (pre-v2 script, console log
`live-calibration.log`, n=210, `DRIFT_EXCEED` guard messages) was
OVERWRITTEN by run #2's output — same output filename. Only its console log
survived; it is NOT persisted here and is deliberately NOT logged in §10
(out of the approved scope for the run #2/#3 entries). Its facts, if ever
recovered, would be console-log-only.