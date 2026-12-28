"""Per-leg stiffness read: micro-reversal ladder (item 3).

Decomposes the 4.61-degree direction-dependent head-yaw hysteresis into three
candidate mechanisms by walking a LADDER of bounded reversal amplitudes around
the CAPTURED rest pose:

  backlash        gear deadband at reversal; persists as a roughly fixed angle
                  as amplitude A -> 0, and flips sign with reversal direction.
  servo elasticity position-control steady-state error; scales with held offset
                  and load -> per-leg stiffness k = d(current)/d(angle).
  leg-column      gravity-driven structural deflection; direction-dependent
                  hold current (the "direction-dependent" part of the finding).

Adapted from pin461-cycle.py (proven no_media SDK path + finally-guaranteed
rest restoration). Antennas and body_yaw are untouched.

SAFETY CONTRACT (hard):
  * every single commanded set_target displacement is <= the rung amplitude A
    (ladder max 5 deg; hard cap 10 deg). All reversals are routed THROUGH the
    captured rest pose, so no move ever exceeds A.
  * enable_motors() before any set_target (pins targets to present pose).
  * neutral == captured rest pose (M_rest), not zero.
  * finally-guaranteed: restore M_rest, disable_motors(), verify at rest.
  * failure IS a measurement; the finally block always restores.

Usage:
  python stiffness-ladder.py            # live: connect, run ladder, restore
  python stiffness-ladder.py --dry-run  # GET-only: baseline + sampler, NO motion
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
HARD_CAP_DEG = 10.0                     # absolute per-move cap
LADDER_DEG = [0.5, 1.0, 2.0, 3.0, 4.0, 5.0]  # reversal amplitudes (<= cap)
HOLD_S = 4.0                            # settle+measure at each extreme
TRANSIT_S = 2.0                         # settle after each routed transit
INTER_RUNG_S = 2.0                     # settle between rungs
SAMPLE_HZ = 5.0                         # sampler cadence
STATE_FULL = (
    "/api/state/full?with_target_head_pose=true&with_head_pose=true"
    "&with_target_head_joints=true&with_head_joints=true"
    "&with_target_body_yaw=true&use_pose_matrix=false"
)
STEWART_CURRENT_PATH = "/api/motors/stewart_current"
DRY_RUN = "--dry-run" in sys.argv
OUT = os.path.expanduser("~/.local/state/reachy-calibration/stiffness-out")  # private state dir
os.makedirs(OUT, exist_ok=True)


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


def _interp_pose(m_a, m_b, frac):
    """Interpolate two 4x4 poses: translation linear, rotation SVD-orthogonalised.

    numpy-only (no scipy in this venv). Used solely to build bounded waypoints
    for the re-anchor; each returned pose is a valid rigid transform.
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


def reanchor_to_init(rm, m_sag, step_cap_deg=8.0, step_dur=2.0, settle=0.6):
    """Bounded recovery of the head from m_sag toward INIT_HEAD_POSE (np.eye(4)).

    Splits the total rotation into ceil(angle/step_cap_deg) goto_target legs so
    NO single commanded displacement exceeds step_cap_deg (8 deg < 10 deg hard
    cap). Returns the re-captured present pose = the new neutral baseline.
    """
    m_init = np.eye(4)
    total_deg = _rot_angle_deg(m_sag, m_init)
    n_steps = max(1, math.ceil(total_deg / step_cap_deg))
    print(
        f"REANCHOR_START total_rot={total_deg:.2f}deg steps={n_steps} "
        f"sag_pitch={m_sag[1, 2]:.4f}",
        flush=True,
    )
    for i in range(1, n_steps + 1):
        wp = _interp_pose(m_sag, m_init, i / n_steps)
        # body_yaw=None -> keep the base where it is (contract: body_yaw untouched).
        # goto_target's default body_yaw=0.0 would otherwise rotate the base.
        rm.goto_target(head=wp, duration=step_dur, body_yaw=None)
        time.sleep(settle)
        now = head_matrix()
        print(
            f"REANCHOR step {i}/{n_steps} done pitch={now[1, 2]:.4f} "
            f"yaw={now[0, 2]:.4f}",
            flush=True,
        )
    return head_matrix()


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
phase = {"name": "pre", "rung": None, "dir": None}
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
                "rung_deg": phase["rung"], "dir": phase["dir"],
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
                            "rung_deg": phase["rung"], "dir": phase["dir"],
                            "error": repr(e)})
        time.sleep(1.0 / SAMPLE_HZ)


th = threading.Thread(target=sampler, daemon=True)
th.start()

rm = None
verify = {}
rung_log = []
try:
    if DRY_RUN:
        # GET-only path: exercise baseline + sampler, NO SDK, NO motion.
        print("DRY_RUN: skipping SDK connect + all set_target (no motion)", flush=True)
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

        # ---- (b2) RE-ANCHOR: robot has been torque-off/sagged; recover the head
        # ---- toward neutral in bounded steps so the ladder has a clean baseline.
        # ---- Re-capture M_rest to the post-re-anchor pose (the new neutral).
        phase["name"], phase["dir"] = "reanchor", None
        M_rest = reanchor_to_init(rm, M_rest)
        # re-capture baseline post-re-anchor so saved evidence matches the pose /
        # currents the ladder actually starts from (was torque-off/sagged before).
        base_full = get(STATE_FULL)
        base_cur = get(STEWART_CURRENT_PATH)["currents"]
        print(
            f"REANCHOR_DONE new_rest yaw={M_rest[0, 2]:.4f} pitch={M_rest[1, 2]:.4f}",
            flush=True,
        )

        # ---- (c) micro-reversal ladder ----
        for A in LADDER_DEG:
            if A > HARD_CAP_DEG:
                raise RuntimeError(f"ladder amplitude {A} exceeds hard cap {HARD_CAP_DEG}")
            M_plus = M_rest @ yaw_rot(+A)
            M_minus = M_rest @ yaw_rot(-A)

            # +A extreme (loaded), hold & measure
            phase["name"], phase["rung"], phase["dir"] = "hold_plus", A, "+A"
            t0 = time.time()
            n = 0
            while time.time() - t0 < HOLD_S:
                rm.set_target(head=M_plus)
                n += 1
                time.sleep(0.02)
            rung_log.append({"rung": A, "phase": "hold_plus", "n": n})

            # transit +A -> rest (reversal under load; deadband shows here)
            phase["name"], phase["dir"] = "transit_back", "+A->rest"
            t0 = time.time()
            n = 0
            while time.time() - t0 < TRANSIT_S:
                rm.set_target(head=M_rest)
                n += 1
                time.sleep(0.02)
            rung_log.append({"rung": A, "phase": "transit_plus_to_rest", "n": n})

            # -A extreme (loaded), hold & measure
            phase["name"], phase["rung"], phase["dir"] = "hold_minus", A, "-A"
            t0 = time.time()
            n = 0
            while time.time() - t0 < HOLD_S:
                rm.set_target(head=M_minus)
                n += 1
                time.sleep(0.02)
            rung_log.append({"rung": A, "phase": "hold_minus", "n": n})

            # transit -A -> rest
            phase["name"], phase["dir"] = "transit_fwd", "-A->rest"
            t0 = time.time()
            n = 0
            while time.time() - t0 < TRANSIT_S:
                rm.set_target(head=M_rest)
                n += 1
                time.sleep(0.02)
            rung_log.append({"rung": A, "phase": "transit_minus_to_rest", "n": n})

            # settle between rungs
            phase["name"], phase["dir"] = "inter_rung", None
            time.sleep(INTER_RUNG_S)

        print("LADDER_DONE", json.dumps(rung_log), flush=True)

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
            phase["name"], phase["dir"] = "restoration", None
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
    # ---- (f) PROPER SDK TURN-OFF SEQUENCE (mirrors ReachyMini.__exit__):
    # ---- close media manager + disconnect the client so the SDK's background
    # ---- threads (websocket receive / media) terminate cleanly. This is the
    # ---- intended "turn-off via sdk"; the old os._exit force-kill skipped it.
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
with open(OUT + f"/stiffness-{tag}-samples.json", "w") as f:
    json.dump({
        "samples": samples,
        "ladder_deg": LADDER_DEG,
        "hard_cap_deg": HARD_CAP_DEG,
        "rung_log": rung_log,
        "baseline": {
            "rest_pose_matrix": M_rest.tolist(),
            "antennas_right_left": ANT_REST.tolist(),
            "state_full": base_full,
            "currents": base_cur,
        },
        "verify": verify,
    }, f, indent=1)
print(f"SAMPLES_SAVED n={len(samples)} -> stiffness-{tag}-samples.json", flush=True)
print("STIFFNESS_LADDER_DONE", flush=True)
# The proper turn-off (media close + client disconnect) already ran in the finally
# block above, which terminates the SDK's background threads. os._exit is retained
# ONLY as a safety net so a lingering non-daemon thread can never hang the process;
# it is no longer the mechanism that turns the robot off.
sys.stdout.flush()
os._exit(0)