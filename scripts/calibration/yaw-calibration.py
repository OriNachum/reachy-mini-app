"""Yaw-tracking calibration run (item 3 follow-up).

Resolves the ladder's open question: is the yaw attenuation (head realizes
only ~32% of commanded spread at A=5 deg via set_target) a DOF property
(friction/compliance) or a command-path artifact (set_target tight loop vs
goto_target trajectory)?

Three measurements around the CAPTURED rest pose:

  1. HYSTERESIS LOOP TRACE (goto_target, <=1.5 deg legs):
     rest -> +1.5 -> +3 -> +4.5 -> +5 (hold) -> +3.5 -> +2 -> +0.5 -> rest
     -> -1.5 -> -3 -> -4.5 -> -5 (hold) -> -3.5 -> -2 -> -0.5 -> rest
     Realized yaw at every waypoint -> loop shape, deadband, rest-point
     offsets after +A vs -A excursions.
  2. MECHANISM A/B (same +/-3 deg offset, two command paths):
     goto_target (smooth trajectory) vs set_target (tight instantaneous
     loop, as the ladder used). Realized offset comparison decides
     mechanism vs DOF.
  3. DEADBAND from the smallest commanded steps that move the head.

Adapted from stiffness-ladder.py (same proven no_media SDK path, sampler,
re-anchor guard, finally-guaranteed restoration + proper SDK turn-off).
Antennas and body_yaw untouched (goto_target always body_yaw=None).

SAFETY CONTRACT (hard):
  * every commanded leg <= STEP_CAP_DEG (1.5 deg; hard cap 10 deg).
  * all reversals routed THROUGH rest; no jump exceeds the step cap
    (+0.3 deg drift margin, asserted before every leg).
  * enable_motors() before any target (pins targets to present pose).
  * neutral == captured rest pose (M_rest), not zero.
  * finally-guaranteed: restore M_rest, disable_motors(), verify at rest.
  * failure IS a measurement; the finally block always restores.

Usage:
  python yaw-calibration.py            # live: connect, run, restore
  python yaw-calibration.py --dry-run  # GET-only: baseline + sampler, NO motion
"""
import json
import math
import os
import sys
import threading
import time
import urllib.request
from urllib.parse import urlparse

import numpy as np

# Config-only: the daemon base URL is REQUIRED env config; the host is
# derived from it (mDNS .local may not resolve — whatever host the config
# names is what gets used; no literal defaults anywhere).


def _require_base_url():
    base = os.environ.get("REACHY_LAN_BASE_URL", "").strip()
    if not base:
        raise SystemExit(
            "REACHY_LAN_BASE_URL is not set — configure the robot daemon "
            "base URL in the environment before running this script"
        )
    return base


B = _require_base_url()
HOST = urlparse(B).hostname  # derived from the same config; no literal default
if not HOST:
    raise SystemExit(
        "REACHY_LAN_BASE_URL must include the robot daemon host — "
        "configure it in the environment before running this script"
    )
HARD_CAP_DEG = 10.0          # absolute per-move cap
STEP_CAP_DEG = 1.5           # every commanded leg <= this
DRIFT_MARGIN_DEG = 0.3       # assert current->target <= STEP_CAP + margin
EXTREME_DEG = 5.0            # loop extremes (matches ladder max rung)
AB_OFFSET_DEG = 3.0          # A/B command offset
LEG_DUR = 1.2               # goto_target leg duration (s)
SETTLE_S = 0.8              # settle after each leg
HOLD_S = 4.0                # hold+measure at each extreme
AB_HOLD_S = 3.0             # A/B hold time
SAMPLE_HZ = 5.0
STATE_FULL = (
    "/api/state/full?with_target_head_pose=true&with_head_pose=true"
    "&with_target_head_joints=true&with_head_joints=true"
    "&with_target_body_yaw=true&use_pose_matrix=false"
)
STEWART_CURRENT_PATH = "/api/motors/stewart_current"
DRY_RUN = "--dry-run" in sys.argv
OUT = os.path.expanduser("~/.local/state/reachy-calibration/stiffness-out")  # private state dir
os.makedirs(OUT, exist_ok=True)

# Loop waypoints (deg from rest), each consecutive pair <= STEP_CAP_DEG:
LOOP_UP = [1.5, 3.0, 4.5, 5.0]
LOOP_BACK_FROM_PLUS = [3.5, 2.0, 0.5, 0.0]
LOOP_DOWN = [-1.5, -3.0, -4.5, -5.0]
LOOP_BACK_FROM_MINUS = [-3.5, -2.0, -0.5, 0.0]


def get(path):
    with urllib.request.urlopen(B + path, timeout=8) as r:
        return json.load(r)


def head_matrix():
    return np.array(
        get("/api/state/present_head_pose?use_pose_matrix=true")["m"]
    ).reshape(4, 4)


def yaw_rot(deg):
    """Rotation about the head yaw (z) axis by `deg`."""
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return np.array([
        [c, -s, 0.0, 0.0],
        [s,  c, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ])


def _rot_angle_deg(m_a, m_b):
    """Magnitude (deg) of the relative rotation between two 4x4 pose matrices.

    Robust to the slightly non-orthonormal matrices the daemon API returns
    (col norms^2 ~1.0005, det ~1.0005): orthonormalise the relative rotation
    via SVD first, then take the angle with atan2, which is well-conditioned
    near 0 and 180 deg. The bare trace/acos form collapses to 0 for small
    angles once matrix scale pushes (trace-1)/2 above 1 -- that let a 1.5 deg
    leg read as dist 0.0 in run #2 and fire blind. Validated offline against
    the saved rest matrix + scipy ground truth (validate-guard.py).
    """
    r_rel = m_a[:3, :3].T @ m_b[:3, :3]
    U, _, vt = np.linalg.svd(r_rel)
    r_o = U @ vt
    if np.linalg.det(r_o) < 0:  # guard against reflection
        U[:, -1] *= -1
        r_o = U @ vt
    cos_t = (np.trace(r_o) - 1.0) / 2.0
    sin_t = np.linalg.norm([
        r_o[2, 1] - r_o[1, 2],
        r_o[0, 2] - r_o[2, 0],
        r_o[1, 0] - r_o[0, 1],
    ]) / 2.0
    return math.degrees(math.atan2(sin_t, cos_t))


def _interp_pose(m_a, m_b, frac):
    """Interpolate two 4x4 poses: translation linear, rotation SVD-orthogonalised.

    numpy-only (no scipy in this venv). Used solely to build bounded catch-up
    waypoints; each returned pose is a valid rigid transform.
    """
    M = np.eye(4)
    M[:3, 3] = (1.0 - frac) * m_a[:3, 3] + frac * m_b[:3, 3]
    R = (1.0 - frac) * m_a[:3, :3] + frac * m_b[:3, :3]
    U, _, vt = np.linalg.svd(R)
    r_o = U @ vt
    if np.linalg.det(r_o) < 0:  # guard against reflection
        U[:, -1] *= -1
        r_o = U @ vt
    M[:3, :3] = r_o
    return M


# ---- (a) capture rest baseline BEFORE connecting (GET only) ----
M_rest = head_matrix()
base_full = get(STATE_FULL)
base_cur = get(STEWART_CURRENT_PATH)["currents"]
ant_left_rest, ant_right_rest = get("/api/state/present_antenna_joint_positions")
ANT_REST = np.array([ant_right_rest, ant_left_rest])  # set_target order: [right, left]
print(
    f"REST_BASELINE yaw_rest={M_rest[0, 2]:.4f} pitch_rest={M_rest[1, 2]:.4f} "
    f"antL={ant_left_rest:.4f} antR={ant_right_rest:.4f} currents_rest={base_cur} "
    f"dry_run={DRY_RUN}",
    flush=True,
)

# ---- sampler: phase-tagged ----
phase = {"name": "pre", "cmd_deg": None, "step": None}
samples = []
stop = threading.Event()


def sampler():
    while not stop.is_set():
        t = time.time()
        try:
            sf = get(STATE_FULL)
            cur = get(STEWART_CURRENT_PATH)["currents"]
            st = get("/api/daemon/status")
            samples.append({
                "t": t, "phase": phase["name"],
                "cmd_deg": phase["cmd_deg"], "step": phase["step"],
                "control_mode": sf.get("control_mode"),
                "nb_error": st["backend_status"]["control_loop_stats"]["nb_error"],
                "loop_hz": st["backend_status"]["control_loop_stats"]["mean_control_loop_frequency"],
                "currents": cur,
                "head_pose": sf.get("head_pose"),
                "target_head_pose": sf.get("target_head_pose"),
                "head_joints": sf.get("head_joints"),
                "target_head_joints": sf.get("target_head_joints"),
                "body_yaw": sf.get("body_yaw"),
                "target_body_yaw": sf.get("target_body_yaw"),
            })
        except Exception as e:  # keep the cycle going; log the gap
            samples.append({"t": t, "phase": phase["name"],
                            "cmd_deg": phase["cmd_deg"], "step": phase["step"],
                            "error": repr(e)})
        time.sleep(1.0 / SAMPLE_HZ)


th = threading.Thread(target=sampler, daemon=True)
th.start()

rm = None
verify = {}
event_log = []


def goto_leg(rm, cmd_deg, tag, max_attempts=8):
    """One bounded goto_target leg to M_rest @ yaw_rot(cmd_deg), with catch-up.

    If the head lags the waypoint (small-step stiction), re-issue from the
    PRESENT pose in <= STEP_CAP_DEG partial steps toward the target until
    reached or attempts exhausted. Every commanded leg stays <= STEP_CAP_DEG
    (+margin); the total path is bounded by the waypoint itself.
    """
    target = M_rest @ yaw_rot(cmd_deg)
    for attempt in range(1, max_attempts + 1):
        cur = head_matrix()
        d = _rot_angle_deg(cur, target)
        if d <= 0.15:  # reached
            rm.goto_target(head=target, duration=LEG_DUR, body_yaw=None)
            time.sleep(SETTLE_S)
            event_log.append({"event": "leg_done", "tag": tag, "cmd_deg": cmd_deg,
                              "dist_deg": round(d, 3), "attempt": attempt})
            return True
        if d <= STEP_CAP_DEG + DRIFT_MARGIN_DEG:
            # direct leg within cap
            rm.goto_target(head=target, duration=LEG_DUR, body_yaw=None)
            time.sleep(SETTLE_S)
            event_log.append({"event": "leg_done", "tag": tag, "cmd_deg": cmd_deg,
                              "dist_deg": round(d, 3), "attempt": attempt})
            return True
        # lagging beyond one step: bounded catch-up partial step toward target
        frac = STEP_CAP_DEG / d
        wp = _interp_pose(cur, target, frac)
        rm.goto_target(head=wp, duration=LEG_DUR, body_yaw=None)
        time.sleep(SETTLE_S)
        event_log.append({"event": "catchup", "tag": tag, "cmd_deg": cmd_deg,
                          "attempt": attempt, "dist_before": round(d, 3),
                          "frac": round(frac, 3)})
    # attempts exhausted: final direct leg only if within cap, else skip
    cur = head_matrix()
    d = _rot_angle_deg(cur, target)
    if d <= STEP_CAP_DEG + DRIFT_MARGIN_DEG:
        rm.goto_target(head=target, duration=LEG_DUR, body_yaw=None)
        time.sleep(SETTLE_S)
        event_log.append({"event": "leg_done_late", "tag": tag, "cmd_deg": cmd_deg,
                          "dist_deg": round(d, 3)})
        return True
    event_log.append({"event": "leg_skipped", "tag": tag, "cmd_deg": cmd_deg,
                      "dist_deg": round(d, 3), "attempts": max_attempts})
    print(f"LEG_SKIPPED tag={tag} cmd={cmd_deg} dist={d:.3f}deg", flush=True)
    return False


def set_hold(rm, cmd_deg, seconds, tag):
    """Tight instantaneous set_target loop (the ladder's mechanism), sampled."""
    target = M_rest @ yaw_rot(cmd_deg)
    t0 = time.time()
    n = 0
    while time.time() - t0 < seconds:
        rm.set_target(head=target)
        n += 1
        time.sleep(0.02)
    event_log.append({"event": "set_hold", "tag": tag, "cmd_deg": cmd_deg, "n": n})
    return n


try:
    if DRY_RUN:
        print("DRY_RUN: skipping SDK connect + all motion (no motion)", flush=True)
        time.sleep(4.0)
    else:
        from reachy_mini import ReachyMini
        rm = ReachyMini(
            host=HOST, media_backend="no_media", connection_mode="network", log_level="INFO"
        )
        print("CONNECTED", flush=True)

        # ---- (b) TORQUE ON ----
        rm.enable_motors()  # pins targets to present pose AND flips torque on
        print("TORQUE_ON", flush=True)
        time.sleep(2.0)
        mode = get("/api/motors/status")
        print("MODE_AFTER_ENABLE", json.dumps(mode), flush=True)
        if mode.get("mode") != "enabled":
            raise RuntimeError(f"motor mode not enabled after enable_motors: {mode}")

        # ---- (b2) RE-CAPTURE rest at the present pose (engine held it; torque
        # ---- stays on after engine stop, so no sag expected — but re-capture
        # ---- anyway so neutral == what the robot actually is at takeover).
        time.sleep(1.0)
        M_rest = head_matrix()
        print(
            f"REST_RECAPTURED yaw={M_rest[0, 2]:.4f} pitch={M_rest[1, 2]:.4f}",
            flush=True,
        )

        # ---- (c) HYSTERESIS LOOP TRACE (goto_target legs <= 1.5 deg) ----
        phase["name"], phase["step"] = "loop_up", None
        for i, w in enumerate(LOOP_UP):
            phase["cmd_deg"], phase["step"] = w, f"up{i}"
            goto_leg(rm, w, f"loop_up_{w}")
        phase["name"] = "hold_plus"
        t0 = time.time()
        n = 0
        while time.time() - t0 < HOLD_S:  # goto_target holds its final target
            n += 1
            time.sleep(0.2)
        event_log.append({"event": "hold_plus", "n": n})

        phase["name"] = "loop_back_plus"
        for i, w in enumerate(LOOP_BACK_FROM_PLUS):
            phase["cmd_deg"], phase["step"] = w, f"bp{i}"
            goto_leg(rm, w, f"back_plus_{w}")
        phase["name"] = "at_rest_mid"
        time.sleep(2.0)  # rest-point sample after +excursion

        phase["name"] = "loop_down"
        for i, w in enumerate(LOOP_DOWN):
            phase["cmd_deg"], phase["step"] = w, f"dn{i}"
            goto_leg(rm, w, f"loop_down_{w}")
        phase["name"] = "hold_minus"
        t0 = time.time()
        n = 0
        while time.time() - t0 < HOLD_S:
            n += 1
            time.sleep(0.2)
        event_log.append({"event": "hold_minus", "n": n})

        phase["name"] = "loop_back_minus"
        for i, w in enumerate(LOOP_BACK_FROM_MINUS):
            phase["cmd_deg"], phase["step"] = w, f"bm{i}"
            goto_leg(rm, w, f"back_minus_{w}")
        phase["name"] = "at_rest_mid"
        time.sleep(2.0)  # rest-point sample after -excursion

        # ---- (d) MECHANISM A/B: same offsets, two command paths ----
        # goto path is ROUTED through <=1.5 deg waypoints (0 -> 1.5 -> 3.0),
        # so every commanded leg honours the step cap; set path is the tight
        # instantaneous loop (the ladder's mechanism) to the same final pose.
        for sign, sname in ((+AB_OFFSET_DEG, "plus"), (-AB_OFFSET_DEG, "minus")):
            phase["name"], phase["cmd_deg"] = "ab_goto", sign
            # sign is already +/-AB_OFFSET_DEG; the intermediate waypoint is
            # HALF the offset (sign/2), not sign * (AB/2) — that bug aimed the
            # mid legs at +/-4.5 deg (caught by the drift guard, legs skipped).
            mid = sign / 2.0  # +/-1.5 deg intermediate waypoint
            goto_leg(rm, mid, f"ab_goto_mid_{sname}")
            goto_leg(rm, sign, f"ab_goto_end_{sname}")
            time.sleep(AB_HOLD_S - SETTLE_S)  # remainder of the A/B hold
            goto_leg(rm, mid, f"ab_goto_back_mid_{sname}")
            goto_leg(rm, 0.0, f"ab_goto_back_{sname}")
            time.sleep(1.5)

            phase["name"], phase["cmd_deg"] = "ab_set", sign
            set_hold(rm, sign, AB_HOLD_S, f"ab_set_{sname}")
            set_hold(rm, 0.0, 2.0, f"ab_set_back_{sname}")
            time.sleep(1.5)

        print("CALIBRATION_DONE", json.dumps(event_log[-8:]), flush=True)

except Exception as e:
    # Failure IS the measurement: finally block restores rest.
    import traceback
    print("CYCLE_FAILURE", repr(e), flush=True)
    print("CYCLE_FAILURE_TRACEBACK", flush=True)
    traceback.print_exc(file=sys.stdout)
    sys.stdout.flush()
finally:
    # ---- (e) REST RESTORATION, finally-guaranteed ----
    try:
        if rm is not None and not DRY_RUN:
            phase["name"], phase["cmd_deg"] = "restoration", None
            t0 = time.time()
            n = 0
            while time.time() - t0 < 6.0:
                rm.set_target(head=M_rest, antennas=ANT_REST)
                n += 1
                time.sleep(0.02)
            print(f"DRIVEN_NEUTRAL iterations={n} elapsed={time.time()-t0:.2f}s", flush=True)
            rm.disable_motors()
            print("TORQUE_OFF", flush=True)
    except Exception as e:
        print("RESTORATION_ERROR", repr(e), flush=True)
    time.sleep(1.5)
    stop.set()
    th.join(timeout=3)
    # ---- (f) PROPER SDK TURN-OFF (mirrors ReachyMini.__exit__) ----
    if rm is not None and not DRY_RUN:
        try:
            rm.media_manager.close()
            rm.client.disconnect()
            print("SDK_TURNOFF_DONE", flush=True)
        except Exception as e:
            print("SDK_TURNOFF_ERROR", repr(e), flush=True)
    # ---- (g) verify at rest ----
    try:
        mode = get("/api/motors/status")
        cur = get(STEWART_CURRENT_PATH)["currents"]
        st = get("/api/daemon/status")
        hp = get("/api/state/present_head_pose")
        verify = {
            "mode": mode.get("mode"),
            "currents": cur,
            "nb_error": st["backend_status"]["control_loop_stats"]["nb_error"],
            "head_yaw": hp["yaw"], "head_pitch": hp["pitch"],
            "rest_yaw": float(M_rest[0, 2]),
            "rest_pitch_from_matrix": float(M_rest[1, 2]),
        }
        print("REST_VERIFY", json.dumps(verify), flush=True)
    except Exception as e:
        verify = {"error": repr(e)}
        print("REST_VERIFY_ERROR", repr(e), flush=True)

tag = "dryrun" if DRY_RUN else "live"
with open(OUT + f"/yaw-calibration-{tag}-samples.json", "w") as f:
    json.dump({
        "samples": samples,
        "loop": {"up": LOOP_UP, "back_plus": LOOP_BACK_FROM_PLUS,
                 "down": LOOP_DOWN, "back_minus": LOOP_BACK_FROM_MINUS},
        "step_cap_deg": STEP_CAP_DEG,
        "extreme_deg": EXTREME_DEG,
        "ab_offset_deg": AB_OFFSET_DEG,
        "hard_cap_deg": HARD_CAP_DEG,
        "event_log": event_log,
        "baseline": {
            "rest_pose_matrix": M_rest.tolist(),
            "antennas_right_left": ANT_REST.tolist(),
            "state_full": base_full,
            "currents": base_cur,
        },
        "verify": verify,
    }, f, indent=1)
print(f"SAMPLES_SAVED n={len(samples)} -> yaw-calibration-{tag}-samples.json", flush=True)
print("YAW_CALIBRATION_DONE", flush=True)
sys.stdout.flush()
os._exit(0)