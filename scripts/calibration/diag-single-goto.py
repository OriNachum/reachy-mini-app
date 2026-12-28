"""Minimal single-goto diagnostic (item 3 root-cause isolation).

ONE bounded goto (+CMD_DEG yaw) from a clean captured rest, with the engine
already stopped, sampling the RECORDED target_head_pose and the REALIZED
head_pose at high resolution through the move and a hold.

Question this answers: with clean control (no competing writer, no chained
catch-up), does a SINGLE goto_target land the recorded target at exactly
M_rest @ yaw_rot(CMD) (pure yaw), or does pitch/roll appear and drift like
run #2's goto-only phases?

  * target lands pure + head tracks  -> single-goto path clean; run #2 drift
    came from the chaining/catch-up structure (overlapping/interrupted gotos).
  * target drifts in pitch/roll       -> even a single goto is wrong; the fault
    is in the write/IK/start-pose, not the chaining.

SAFETY CONTRACT (hard, mirrors yaw-calibration.py):
  * commanded move <= STEP_CAP_DEG (1.5 deg; hard cap 10).
  * enable_motors() before any target; assert motor mode == enabled.
  * neutral == captured rest pose (M_rest), not zero.
  * finally-guaranteed: restore M_rest, disable_motors(), verify at rest.
  * proper SDK turn-off (media_manager.close + client.disconnect).

Usage: python diag-single-goto.py            # live
       python diag-single-goto.py --dry-run  # GET-only, no motion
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


def _require_base_url():
    """Config-only: the daemon base URL is REQUIRED env config, no defaults."""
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
HARD_CAP_DEG = 10.0
STEP_CAP_DEG = 1.5           # the single commanded move
CMD_DEG = 1.5                # one small yaw move from rest
GOTO_DUR = 1.2
HOLD_S = 6.0                 # observe recorded-target stability after the move
SAMPLE_HZ = 10.0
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
    return np.array(get("/api/state/present_head_pose?use_pose_matrix=true")["m"]).reshape(4, 4)


def yaw_rot(deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return np.array([
        [c, -s, 0.0, 0.0],
        [s,  c, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ])


# ---- (a) baseline BEFORE connecting (GET only) ----
M_rest = head_matrix()
base_full = get(STATE_FULL)
base_cur = get(STEWART_CURRENT_PATH)["currents"]
ant_left_rest, ant_right_rest = get("/api/state/present_antenna_joint_positions")
ANT_REST = np.array([ant_right_rest, ant_left_rest])
print(
    f"REST_BASELINE yaw_rest={M_rest[0,2]:.4f} pitch_rest={M_rest[1,2]:.4f} "
    f"dry_run={DRY_RUN}", flush=True,
)

# ---- sampler: phase-tagged, high-res ----
phase = {"name": "pre", "note": None}
samples = []
stop = threading.Event()


def sampler():
    while not stop.is_set():
        t = time.time()
        try:
            sf = get(STATE_FULL)
            cur = get(STEWART_CURRENT_PATH)["currents"]
            hp = sf.get("head_pose") or {}
            tp = sf.get("target_head_pose") or {}
            samples.append({
                "t": t, "phase": phase["name"], "note": phase["note"],
                "control_mode": sf.get("control_mode"),
                "realized": {"roll": hp.get("roll"), "pitch": hp.get("pitch"),
                             "yaw": hp.get("yaw")},
                "target": {"roll": tp.get("roll"), "pitch": tp.get("pitch"),
                           "yaw": tp.get("yaw")},
                "head_joints": sf.get("head_joints"),
                "target_head_joints": sf.get("target_head_joints"),
                "currents": cur,
            })
        except Exception as e:
            samples.append({"t": t, "phase": phase["name"], "note": phase["note"],
                            "error": repr(e)})
        time.sleep(1.0 / SAMPLE_HZ)


th = threading.Thread(target=sampler, daemon=True)
th.start()

rm = None
verify = {}
event_log = []


try:
    if DRY_RUN:
        print("DRY_RUN: no SDK connect, no motion", flush=True)
        time.sleep(3.0)
    else:
        from reachy_mini import ReachyMini
        rm = ReachyMini(
            host=HOST, media_backend="no_media", connection_mode="network", log_level="INFO"
        )
        print("CONNECTED", flush=True)

        # ---- (b) TORQUE ON, assert position control ----
        rm.enable_motors()
        print("TORQUE_ON", flush=True)
        time.sleep(2.0)
        mode = get("/api/motors/status")
        print("MODE_AFTER_ENABLE", json.dumps(mode), flush=True)
        if mode.get("mode") != "enabled":
            raise RuntimeError(f"motor mode not enabled after enable_motors: {mode}")

        # ---- (b2) RE-CAPTURE rest at present pose ----
        time.sleep(1.0)
        M_rest = head_matrix()
        # target vs present right after enable_motors (enable pins target=present)
        sf0 = get(STATE_FULL)
        tp0 = sf0.get("target_head_pose") or {}
        hp0 = sf0.get("head_pose") or {}
        event_log.append({"event": "post_enable", "target": tp0, "realized": hp0})
        print(
            f"REST_RECAPTURED yaw={M_rest[0,2]:.4f} pitch={M_rest[1,2]:.4f} "
            f"post_enable_target_pitch={tp0.get('pitch')} yaw={tp0.get('yaw')}", flush=True,
        )

        # ---- (c) SINGLE GOTO +CMD_DEG yaw ----
        target = M_rest @ yaw_rot(CMD_DEG)
        phase["name"], phase["note"] = "goto", f"cmd={CMD_DEG}"
        t_goto0 = time.time()
        rm.goto_target(head=target, duration=GOTO_DUR, body_yaw=None)
        dt = time.time() - t_goto0
        event_log.append({"event": "goto_done", "cmd_deg": CMD_DEG, "elapsed_s": round(dt, 3)})
        print(f"GOTO_DONE cmd={CMD_DEG} elapsed={dt:.3f}s", flush=True)

        # ---- (d) HOLD: observe recorded-target stability ----
        phase["name"], phase["note"] = "hold", f"cmd={CMD_DEG}"
        t1 = time.time()
        n = 0
        while time.time() - t1 < HOLD_S:
            n += 1
            time.sleep(0.1)
        event_log.append({"event": "hold_done", "n": n})
        print(f"HOLD_DONE n={n}", flush=True)

        # ---- (e) RETURN TO REST via set_target (the proven clean write path) ----
        phase["name"], phase["note"] = "return", "to_rest"
        t2 = time.time()
        m = 0
        while time.time() - t2 < 2.0:
            rm.set_target(head=M_rest, antennas=ANT_REST)
            m += 1
            time.sleep(0.02)
        event_log.append({"event": "return_done", "n": m})
        print(f"RETURN_DONE n={m}", flush=True)

        print("DIAG_DONE", json.dumps(event_log), flush=True)

except Exception as e:
    import traceback
    print("DIAG_FAILURE", repr(e), flush=True)
    traceback.print_exc(file=sys.stdout)
    sys.stdout.flush()
finally:
    # ---- finally-guaranteed restoration ----
    try:
        if rm is not None and not DRY_RUN:
            phase["name"], phase["note"] = "restoration", None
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
    if rm is not None and not DRY_RUN:
        try:
            rm.media_manager.close()
            rm.client.disconnect()
            print("SDK_TURNOFF_DONE", flush=True)
        except Exception as e:
            print("SDK_TURNOFF_ERROR", repr(e), flush=True)
    try:
        mode = get("/api/motors/status")
        cur = get(STEWART_CURRENT_PATH)["currents"]
        st = get("/api/daemon/status")
        hp = get("/api/state/present_head_pose")
        verify = {
            "mode": mode.get("mode"), "currents": cur,
            "nb_error": st["backend_status"]["control_loop_stats"]["nb_error"],
            "head_yaw": hp["yaw"], "head_pitch": hp["pitch"],
            "rest_yaw": float(M_rest[0, 2]),
        }
        print("REST_VERIFY", json.dumps(verify), flush=True)
    except Exception as e:
        verify = {"error": repr(e)}
        print("REST_VERIFY_ERROR", repr(e), flush=True)

tag = "dryrun" if DRY_RUN else "live"
with open(OUT + f"/diag-single-goto-{tag}-samples.json", "w") as f:
    json.dump({
        "samples": samples,
        "cmd_deg": CMD_DEG, "goto_dur": GOTO_DUR, "step_cap_deg": STEP_CAP_DEG,
        "event_log": event_log,
        "baseline": {
            "rest_pose_matrix": M_rest.tolist(),
            "antennas_right_left": ANT_REST.tolist(),
            "state_full": base_full, "currents": base_cur,
        },
        "verify": verify,
    }, f, indent=1)
print(f"SAMPLES_SAVED n={len(samples)} -> diag-single-goto-{tag}-samples.json", flush=True)
print("DIAG_SINGLE_GOTO_DONE", flush=True)
sys.stdout.flush()
os._exit(0)
