"""Proposal -> CM4-limits validation (D5 invariant engine).

Design contract (D5), encoded from day one:

1. The CM4 backend's joint/velocity limits are the FINAL validator of every
   proposal. This bridge validates against the best bounds available as data
   (the URDF joint limits the SDK ships) and DEFERS final authority to the
   daemon: a proposal passing here is not a motion order, and a proposal
   failing here never becomes one.
2. A proposal that fails validation escalates/abstains — it is NEVER
   executed. ``validate`` returns an Outcome; expected failures are
   outcomes, never exceptions.
3. The spool is proposer-only: anything not stamped ``gateway-proposer``
   is rejected outright. The bridge itself never writes proposals and never
   issues commands — this module makes ZERO live calls (no daemon, no
   gateway). ``command_for`` only builds the daemon command dict a valid
   proposal WOULD produce, for tests/wiring to assert shape; a later wave
   wires execution behind this module.

Limits recon (2026-12-25, recorded in /tmp/opencode/phase1-exec/out-b4a/):

- Joint limits ARE exported as data in the vendored URDF
  (reachy_mini/descriptions/reachy_mini/urdf/robot.urdf):
  * right_antenna / left_antenna: lower=-pi, upper=+pi, velocity=8 (lines
    3118, 3198)
  * yaw_body: lower=-2.79253, upper=+2.79253, velocity=8 (line 3262)
  * stewart_1..6 (neck): per-joint ranges, velocity=8
- The head pose is a 6-DOF CARTESIAN target (create_head_pose,
  reachy_mini/utils/__init__.py:14-39). NO Cartesian workspace bounds are
  exported as data anywhere in the SDK; the neck's reachable envelope is
  enforced daemon-side by the PLACO IK (and the kinematics solver's own
  velocity limits are deliberately artificial — placo_kinematics.py:220-224
  sets them "artificially high" for IK convergence). So head-pose bounds
  below are SYNTHETIC, conservative fallbacks, overridable at construction,
  and the daemon remains the final authority (that is the D5 design).
- The daemon's own target model names the fields
  target_head_pose / target_antennas / target_body_yaw
  (reachy_mini/daemon/app/models.py:117-137); command_for mirrors that
  shape.
"""
from __future__ import annotations

import dataclasses
import enum
import math
from typing import Any, Mapping

# Source marker stamped by the proposer (proposer.py PROPOSAL_SOURCE);
# the consumer validates it (D5: spool is proposer-only).
PROPOSER_SOURCE = "gateway-proposer"

# --- URDF-derived bounds (robot.urdf lines 3118/3198/3262) -----------------
URDF_ANTENNA_BOUNDS: tuple[float, float] = (-math.pi, math.pi)
URDF_YAW_BODY_BOUNDS: tuple[float, float] = (-2.79253, 2.79253)

# --- Synthetic head-pose envelope (NOT exported as data; daemon defers) ----
# Conservative metres/radians fallback so out-of-envelope targets are caught
# before the daemon; the daemon's IK remains the FINAL validator (D5).
DEFAULT_HEAD_POSE_BOUNDS: Mapping[str, tuple[float, float]] = {
    "x": (-0.15, 0.15),
    "y": (-0.15, 0.15),
    "z": (-0.10, 0.10),
    "roll": (-math.pi, math.pi),
    "pitch": (-math.pi, math.pi),
    "yaw": (-math.pi, math.pi),
}

_HEAD_POSE_KEYS = ("x", "y", "z", "roll", "pitch", "yaw")


class OutcomeKind(enum.Enum):
    OK = "ok"
    REJECT = "reject"
    ABSTAIN = "abstain"


@dataclasses.dataclass(frozen=True)
class Outcome:
    """Result of validating a proposal. Expected failures are outcomes,
    never exceptions (D5: failure => escalate/abstain, never execute)."""

    kind: OutcomeKind
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.kind is OutcomeKind.OK


class ValidationBridge:
    """Validate a proposal against CM4 limits and return an Outcome.

    This module issues NO commands and makes NO network calls. It returns
    outcomes; a later integration wave wires execution behind them.
    """

    def __init__(
        self,
        confidence_floor: float = 0.0,
        antenna_bounds: tuple[float, float] = URDF_ANTENNA_BOUNDS,
        yaw_bounds: tuple[float, float] = URDF_YAW_BODY_BOUNDS,
        head_pose_bounds: Mapping[str, tuple[float, float]] = DEFAULT_HEAD_POSE_BOUNDS,
    ) -> None:
        self.confidence_floor = confidence_floor
        self.antenna_bounds = antenna_bounds
        self.yaw_bounds = yaw_bounds
        self.head_pose_bounds = dict(head_pose_bounds)

    # -- validation ---------------------------------------------------------

    def validate(self, proposal: dict[str, Any]) -> Outcome:
        """Return ok / reject(reason) / abstain(reason) for a proposal."""
        if not isinstance(proposal, Mapping):
            return Outcome(OutcomeKind.REJECT, "proposal_not_mapping")

        # (a) proposer-only invariant (D5): anything else is rejected.
        if proposal.get("source") != PROPOSER_SOURCE:
            return Outcome(OutcomeKind.REJECT, "source_not_proposer")

        # (b) shape validation.
        proposal_id = proposal.get("id")
        if not (isinstance(proposal_id, str) and proposal_id):
            return Outcome(OutcomeKind.REJECT, "missing_id")
        timestamp = proposal.get("timestamp")
        if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
            return Outcome(OutcomeKind.REJECT, "missing_timestamp")
        decision = proposal.get("decision")
        if not isinstance(decision, Mapping):
            return Outcome(OutcomeKind.REJECT, "missing_decision")

        # (c) motion parameters, if the decision carries any, are checked
        # against the bounds above; malformed or unbounded motion fails
        # closed.
        outcome = self._validate_decision(decision)
        if outcome is not None:
            return outcome

        # (d) abstain path: a decision below the configured confidence
        # floor is abstained, never executed.
        confidence = decision.get("confidence")
        if confidence is not None:
            if not _is_finite_number(confidence):
                return Outcome(OutcomeKind.REJECT, "confidence_not_finite")
            if confidence < self.confidence_floor:
                return Outcome(OutcomeKind.ABSTAIN, "confidence_below_floor")

        return Outcome(OutcomeKind.OK)

    def _validate_decision(self, decision: Mapping[str, Any]) -> Outcome | None:
        """Validate the motion part of a decision, if present.

        Returns None when the decision is valid or carries no motion
        parameters, else a reject Outcome.
        """
        motion = decision.get("motion")
        if motion is None:
            return None
        if not isinstance(motion, Mapping):
            return Outcome(OutcomeKind.REJECT, "motion_not_mapping")

        for key in motion:
            if key not in ("head_pose", "antennas", "body_yaw"):
                return Outcome(OutcomeKind.REJECT, f"unknown_motion_key:{key}")

        if "head_pose" in motion:
            outcome = self._validate_head_pose(motion["head_pose"])
            if outcome is not None:
                return outcome
        if "antennas" in motion:
            outcome = self._validate_antennas(motion["antennas"])
            if outcome is not None:
                return outcome
        if "body_yaw" in motion:
            outcome = self._validate_scalar(
                motion["body_yaw"], self.yaw_bounds, "body_yaw"
            )
            if outcome is not None:
                return outcome
        return None

    def _validate_head_pose(self, head_pose: Any) -> Outcome | None:
        if not isinstance(head_pose, Mapping):
            return Outcome(OutcomeKind.REJECT, "head_pose_not_mapping")
        missing = [k for k in _HEAD_POSE_KEYS if k not in head_pose]
        if missing:
            return Outcome(
                OutcomeKind.REJECT, "head_pose_missing:" + ",".join(missing)
            )
        for key in _HEAD_POSE_KEYS:
            value = head_pose[key]
            if not _is_finite_number(value):
                return Outcome(OutcomeKind.REJECT, f"head_pose_not_finite:{key}")
            outcome = self._validate_scalar(value, self.head_pose_bounds[key], f"head_pose.{key}")
            if outcome is not None:
                return outcome
        return None

    def _validate_antennas(self, antennas: Any) -> Outcome | None:
        if not isinstance(antennas, (list, tuple)) or len(antennas) != 2:
            return Outcome(OutcomeKind.REJECT, "antennas_not_pair")
        for index, value in enumerate(antennas):
            if not _is_finite_number(value):
                return Outcome(OutcomeKind.REJECT, f"antennas_not_finite:{index}")
            outcome = self._validate_scalar(value, self.antenna_bounds, f"antennas[{index}]")
            if outcome is not None:
                return outcome
        return None

    def _validate_scalar(
        self, value: Any, bounds: tuple[float, float], name: str
    ) -> Outcome | None:
        lower, upper = bounds
        if not (lower <= value <= upper):
            return Outcome(OutcomeKind.REJECT, f"out_of_bounds:{name}={value}")
        return None

    # -- command representation (NO live calls; shape only) ----------------

    def command_for(self, proposal: dict[str, Any]) -> dict[str, Any] | None:
        """The daemon HTTP command body this proposal WOULD produce, or
        None when the proposal is not ok (D5: never executed on failure).

        Mirrors the daemon's target model fields (models.py:117-137):
        target_head_pose / target_antennas / target_body_yaw. Only the
        targets the decision actually carries appear. This helper performs
        no I/O.
        """
        outcome = self.validate(proposal)
        if not outcome.ok:
            return None
        decision = proposal.get("decision") or {}
        motion = decision.get("motion") or {}
        command: dict[str, Any] = {}
        if "head_pose" in motion:
            command["target_head_pose"] = {k: motion["head_pose"][k] for k in _HEAD_POSE_KEYS}
        if "antennas" in motion:
            command["target_antennas"] = list(motion["antennas"])
        if "body_yaw" in motion:
            command["target_body_yaw"] = motion["body_yaw"]
        return command


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)