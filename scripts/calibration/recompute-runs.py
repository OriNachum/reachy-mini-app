"""Recompute run #2 + run #3 headline facts FROM the saved evidence files.
Marks what is file-verified vs what only the session record provides."""
import json
import math
import os

import numpy as np

D = lambda r: None if r is None else round(math.degrees(r), 2)
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.normpath(os.path.join(_HERE, os.pardir, os.pardir))
SO = os.path.join(_REPO_ROOT, "docs", "evidence", "calibration") + os.sep

# ---------------- RUN #2: yaw-calibration-live-samples.json ----------------
d2 = json.load(open(SO + "yaw-calibration-live-samples.json"))
s2 = d2["samples"]
el2 = d2["event_log"]
print("=== RUN #2 (yaw-calibration v2, drift run) ===")
print("n_samples:", len(s2), " event_log events:", len(el2))

# target drift envelope (Euler deg) across all samples that have a target
tp = [s["target_head_pose"] for s in s2 if s.get("target_head_pose")]
hp = [s["head_pose"] for s in s2 if s.get("head_pose")]
def env(lst, k):
    vals = [x[k] for x in lst if x.get(k) is not None]
    return (D(min(vals)), D(max(vals))) if vals else (None, None)
print("target_head_pose envelope (deg):")
for k in ("roll", "pitch", "yaw"):
    print(f"   {k}: min={env(tp,k)[0]}  max={env(tp,k)[1]}")
print("realized head_pose envelope (deg):")
for k in ("roll", "pitch", "yaw"):
    print(f"   {k}: min={env(hp,k)[0]}  max={env(hp,k)[1]}")

# realized-vs-target tracking error during goto phases (max abs delta)
goto = [s for s in s2 if s.get("phase") in ("loop_up","loop_down","hold_plus","hold_minus","loop_back_plus","loop_back_minus","ab_goto") and s.get("head_pose") and s.get("target_head_pose")]
errs = []
for s in goto:
    for k in ("roll","pitch","yaw"):
        a, b = s["head_pose"].get(k), s["target_head_pose"].get(k)
        if a is not None and b is not None:
            errs.append(abs(math.degrees(a-b)))
print(f"goto-phase realized-vs-target |delta| max={max(errs):.2f}deg  (n={len(errs)})" if errs else "no goto samples")


def _cmd_is_15(v):
    return v is not None and abs(v - 1.5) < 1e-9


# event_log checks: first leg + LEG_SKIPPED
first = [e for e in el2 if e.get("tag", "").startswith("loop_up_1.5")
         or (_cmd_is_15(e.get("cmd_deg")) and e.get("event") == "leg_done")]
print("first-leg (cmd=1.5) events:", json.dumps(first[:3]))
skipped = [e for e in el2 if e.get("event")=="leg_skipped"]
dists = [e["dist_deg"] for e in skipped if "dist_deg" in e]
print(f"leg_skipped count={len(skipped)}  dist range={min(dists):.2f}..{max(dists):.2f}deg" if dists else "no skipped")
v2 = d2["verify"]
print("verify:", json.dumps(v2))
print("  end head_pitch deg:", D(v2["head_pitch"]), " rest_pitch deg:", D(v2["rest_pitch_from_matrix"]),
      " residual:", round(D(v2["head_pitch"])-D(v2["rest_pitch_from_matrix"]),2))
print()

# ---------------- RUN #3: stiffness-live-samples.json ----------------
d3 = json.load(open(SO + "stiffness-live-samples.json"))
s3 = d3["samples"]
print("=== RUN #3 (stiffness ladder, clean) ===")
print("n_samples:", len(s3))
print("verify:", json.dumps(d3["verify"]))
# realized yaw spread per rung vs commanded amplitude
rungs = sorted({s["rung_deg"] for s in s3 if s.get("rung_deg") is not None})
print("rungs:", rungs)
for A in rungs:
    ys = [s["head_pose"]["yaw"] for s in s3
          if s.get("rung_deg")==A and s.get("head_pose") and s.get("head_pose").get("yaw") is not None
          and s.get("phase","").startswith("hold")]
    if ys:
        spread = math.degrees(max(ys)-min(ys))
        # commanded spread is +/-A => 2A ; realized fraction:
        frac = spread/(2*A)*100 if A else 0
        print(f"   A={A}: realized yaw spread={spread:.2f}deg  vs commanded 2A={2*A}deg -> {frac:.0f}%")
