"""Offline validation of the re-anchor math — NO motion, GET + pure numpy only.

Replicates the helper functions from stiffness-ladder.py and checks them against
the robot's ACTUAL current sagged pose, so we catch interpolation/cap bugs before
the live run. Asserts:
  1. _rot_angle_deg(sagged, INIT) is the expected ~sag magnitude.
  2. Every waypoint step displacement is <= step_cap_deg (8 deg < 10 deg hard cap).
  3. Every waypoint is a valid rigid transform (det(R)=+1, R orthonormal, bottom row [0,0,0,1]).
  4. The final waypoint equals INIT (np.eye(4)) to numerical precision.
"""
import json
import math
import os
import urllib.request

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


def get(path):
    with urllib.request.urlopen(B + path, timeout=8) as r:
        return json.load(r)


def head_matrix():
    return np.array(get("/api/state/present_head_pose?use_pose_matrix=true")["m"]).reshape(4, 4)


# ---- replicated helpers (must match stiffness-ladder.py) ----
def _interp_pose(m_a, m_b, frac):
    M = np.eye(4)
    M[:3, 3] = (1.0 - frac) * m_a[:3, 3] + frac * m_b[:3, 3]
    R = (1.0 - frac) * m_a[:3, :3] + frac * m_b[:3, :3]
    U, _, vt = np.linalg.svd(R)
    r_o = U @ vt
    if np.linalg.det(r_o) < 0:
        U[:, -1] *= -1
        r_o = U @ vt
    M[:3, :3] = r_o
    return M


def _rot_angle_deg(m_a, m_b):
    # SVD-orthonormalise the relative rotation, then atan2 (stable near 0/180).
    # The bare trace/acos form collapses to 0 for small angles on the API's
    # slightly non-orthonormal matrices. See validate-guard.py.
    r_rel = m_a[:3, :3].T @ m_b[:3, :3]
    U, _, vt = np.linalg.svd(r_rel)
    r_o = U @ vt
    if np.linalg.det(r_o) < 0:
        U[:, -1] *= -1
        r_o = U @ vt
    cos_t = (np.trace(r_o) - 1.0) / 2.0
    sin_t = np.linalg.norm([
        r_o[2, 1] - r_o[1, 2],
        r_o[0, 2] - r_o[2, 0],
        r_o[1, 0] - r_o[0, 1],
    ]) / 2.0
    return math.degrees(math.atan2(sin_t, cos_t))


def main():
    m_sag = head_matrix()
    print("CURRENT sagged pose (matrix elements used as rest-pose proxies):")
    print("  M[1,2](pitch-proxy)=%.4f  M[0,2](yaw-proxy)=%.4f" % (m_sag[1, 2], m_sag[0, 2]))
    print("  translation=%s" % np.round(m_sag[:3, 3], 4).tolist())

    m_init = np.eye(4)
    total_deg = _rot_angle_deg(m_sag, m_init)
    step_cap_deg = 8.0
    n_steps = max(1, math.ceil(total_deg / step_cap_deg))
    print("\nRE-ANCHOR PLAN: total_rot=%.2f deg -> n_steps=%d (cap %.1f deg/step)"
          % (total_deg, n_steps, step_cap_deg))

    # 1. total angle sanity
    assert 0 < total_deg < 90, f"total_rot {total_deg} implausible"

    prev = m_sag
    max_step = 0.0
    for i in range(1, n_steps + 1):
        wp = _interp_pose(m_sag, m_init, i / n_steps)
        # 2. step displacement from previous pose
        step = _rot_angle_deg(prev, wp)
        max_step = max(max_step, step)
        # 3. valid rigid transform
        R = wp[:3, :3]
        det = np.linalg.det(R)
        orth = np.abs(R.T @ R - np.eye(3)).max()
        bottom = np.abs(wp[3, :] - np.array([0, 0, 0, 1])).max()
        assert abs(det - 1.0) < 1e-9, f"step {i}: det(R)={det}"
        assert orth < 1e-9, f"step {i}: R not orthonormal (err {orth})"
        assert bottom < 1e-9, f"step {i}: bottom row wrong"
        assert step <= step_cap_deg + 1e-6, f"step {i}: {step:.2f} deg EXCEEDS cap {step_cap_deg}"
        print("  step %d/%d: rot_step=%.2f deg  pitch=%.4f yaw=%.4f  det=%.6f orth_err=%.1e"
              % (i, n_steps, step, wp[1, 2], wp[0, 2], det, orth))
        prev = wp

    # 4. final waypoint == INIT
    final = _interp_pose(m_sag, m_init, 1.0)
    assert np.abs(final - m_init).max() < 1e-9, "final waypoint != INIT"

    print("\nMAX step displacement = %.2f deg (cap %.1f, hard cap 10.0)" % (max_step, step_cap_deg))
    assert max_step <= 10.0, "exceeds HARD cap"
    print("\nVALIDATION PASSED: re-anchor math is bounded, rigid, and lands on INIT.")


if __name__ == "__main__":
    main()
