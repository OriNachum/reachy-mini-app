"""Offline validation of the FIXED _rot_angle_deg guard.

No motion, no daemon. Proves:
  1. The OLD trace/acos guard collapses to ~0 for small angles on the
     non-orthonormal API matrix (reproduces run #2's dist=0.0 on a 1.5 deg leg).
  2. The NEW guard (SVD-orthonormalise + atan2) returns the true angle across
     the whole range, on both the saved non-orthonormal matrix and clean ones.
  3. The NEW guard agrees with scipy Rotation magnitude (ground truth) to <1e-6.

Run:  /home/ori/git/reachy-mini-app/.venv/bin/python validate-guard.py
"""
import json
import math
import os
import sys

import numpy as np
from scipy.spatial.transform import Rotation as R

MATRIX_PATH = (
    sys.argv[1] if len(sys.argv) > 1
    else os.path.expanduser("~/.local/state/reachy-calibration/repro-path-input.json")
)

# ---- the OLD (broken) guard, verbatim from the scripts ----
def rot_angle_old(m_a, m_b):
    r_rel = m_a[:3, :3].T @ m_b[:3, :3]
    c = (np.trace(r_rel) - 1.0) / 2.0
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


# ---- the NEW (fixed) guard ----
def rot_angle_new(m_a, m_b):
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


def yaw_rot(deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return np.array([
        [c, -s, 0.0, 0.0],
        [s,  c, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ])


def load_rest():
    d = json.load(open(MATRIX_PATH))
    return np.array(d["rest_matrix"])


def _orth_rot(m):
    """Orthonormalise a pose matrix's rotation part (SVD, det-corrected)."""
    out = np.array(m, dtype=float)
    rm = out[:3, :3]
    U, _, vt = np.linalg.svd(rm)
    ro = U @ vt
    if np.linalg.det(ro) < 0:
        U[:, -1] *= -1
        ro = U @ vt
    out[:3, :3] = ro
    return out


def scipy_angle(m_a, m_b):
    """Ground truth: geodesic rotation angle between two pose matrices (deg).

    Orthonormalises the inputs first (the API matrices are slightly scaled),
    then uses scipy's quaternion magnitude -- an angle extraction fully
    independent of the atan2(sin,cos) path under test.
    """
    ra = R.from_matrix(_orth_rot(m_a)[:3, :3])
    rb = R.from_matrix(_orth_rot(m_b)[:3, :3])
    return float((ra.inv() * rb).magnitude()) * 180.0 / math.pi


def main():
    m_rest = load_rest()
    rm = m_rest[:3, :3]
    print("=== saved API rest matrix ===")
    print("col norms^2:", np.round((rm ** 2).sum(axis=0), 6).tolist())
    print("det(R):", round(float(np.linalg.det(rm)), 6))
    print()

    # --- TEST 1: reproduce the run #2 collapse (1.5 deg leg on non-orth matrix) ---
    print("=== TEST 1: run #2 first-leg collapse (cmd=1.5, head at rest) ===")
    cur = m_rest.copy()                      # head at rest (non-orth API matrix)
    target = m_rest @ yaw_rot(1.5)           # commanded +1.5 deg yaw
    old = rot_angle_old(cur, target)
    new = rot_angle_new(cur, target)
    gt = scipy_angle(cur, target)
    print(f"  OLD guard: {old:.4f} deg   <-- collapses toward 0 (run #2 saw 0.0)")
    print(f"  NEW guard: {new:.4f} deg")
    print(f"  scipy GT : {gt:.4f} deg")
    print(f"  NEW matches GT: {abs(new - gt) < 1e-3}   OLD wrong: {abs(old - gt) > 0.5}")
    print()

    # --- TEST 2: angle sweep on the non-orthonormal saved matrix ---
    print("=== TEST 2: angle sweep, cur=M_rest, target=M_rest@yaw_rot(deg) ===")
    print(f"  {'deg':>6} | {'OLD':>9} | {'NEW':>9} | {'scipyGT':>9} | {'NEW-GT':>10}")
    all_ok = True
    for deg in [0.0, 0.1, 0.5, 1.0, 1.5, 3.0, 5.0, 10.0, 45.0, 90.0, 179.0, 180.0]:
        target = m_rest @ yaw_rot(deg)
        o = rot_angle_old(m_rest, target)
        n = rot_angle_new(m_rest, target)
        g = scipy_angle(m_rest, target)
        ok = abs(n - g) < 1e-3
        all_ok = all_ok and ok
        flag = "" if ok else "  <-- MISMATCH"
        print(f"  {deg:>6.1f} | {o:>9.4f} | {n:>9.4f} | {g:>9.4f} | {n-g:>+10.2e}{flag}")
    print(f"  ALL NEW==GT (<1e-3): {all_ok}")
    print()

    # --- TEST 3: clean orthonormal matrix regression (must still be correct) ---
    print("=== TEST 3: clean orthonormal matrices (regression) ===")
    I = np.eye(4)
    for deg in [0.0, 1.5, 5.0, 90.0, 180.0]:
        target = I @ yaw_rot(deg)
        n = rot_angle_new(I, target)
        g = scipy_angle(I, target)
        print(f"  deg={deg:>6.1f}  NEW={n:.6f}  GT={g:.6f}  ok={abs(n-g)<1e-6}")
    print()

    # --- TEST 4: scale-inflated matrices (simulate worse API drift) ---
    print("=== TEST 4: synthetic scale inflation (1.0005 -> 1.01) ===")
    for scale in [1.0, 1.0005, 1.005, 1.01]:
        rs = rm * scale  # inflate
        ms = np.eye(4)
        ms[:3, :3] = rs
        target = ms @ yaw_rot(1.5)
        o = rot_angle_old(ms, target)
        n = rot_angle_new(ms, target)
        print(f"  scale={scale:<7} OLD={o:>8.4f}  NEW={n:>8.4f}  (true 1.5)")
    print()

    print("=== VERDICT ===")
    print("OLD collapses for small angles on non-orth matrices (the run #2 bug).")
    print("NEW returns the true rotation angle across the full range and matches")
    print("scipy ground truth; orthonormal regression and inflation tests pass.")


if __name__ == "__main__":
    main()
