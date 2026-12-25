"""Tests for the phase1 proposal validation bridge (D5 invariants).

No network, no daemon, no live calls — everything is mocked/in-memory by
construction: the module under test performs zero I/O.
"""
from __future__ import annotations

import math
import unittest

from reachy_mini_app.phase1.spool.validation_bridge import (
    Outcome,
    OutcomeKind,
    ValidationBridge,
)

PROPOSER_SOURCE = "gateway-proposer"


def make_proposal(**overrides):
    proposal = {
        "id": "prop-0001",
        "timestamp": 1_700_000_000.0,
        "source": PROPOSER_SOURCE,
        "decision": {
            "choice": "acknowledge",
            "confidence": 0.9,
            "probabilities": {"acknowledge": 0.9},
            "noul": "greeting",
            "motion": {
                "head_pose": {
                    "x": 0.05,
                    "y": 0.0,
                    "z": 0.02,
                    "roll": 0.0,
                    "pitch": 0.05,
                    "yaw": 0.0,
                },
                "antennas": [0.1, -0.1],
                "body_yaw": 0.3,
            },
        },
    }
    proposal.update(overrides)
    return proposal


class TestValidProposal(unittest.TestCase):
    def test_valid_proposal_is_ok(self):
        outcome = ValidationBridge().validate(make_proposal())
        self.assertTrue(outcome.ok)
        self.assertIs(outcome.kind, OutcomeKind.OK)
        self.assertIsNone(outcome.reason)

    def test_decision_without_motion_is_ok(self):
        proposal = make_proposal()
        del proposal["decision"]["motion"]
        self.assertTrue(ValidationBridge().validate(proposal).ok)


class TestSourceInvariant(unittest.TestCase):
    def test_wrong_source_is_rejected(self):
        outcome = ValidationBridge().validate(make_proposal(source="rogue-writer"))
        self.assertIs(outcome.kind, OutcomeKind.REJECT)
        self.assertEqual(outcome.reason, "source_not_proposer")

    def test_missing_source_is_rejected(self):
        proposal = make_proposal()
        del proposal["source"]
        outcome = ValidationBridge().validate(proposal)
        self.assertEqual(outcome.reason, "source_not_proposer")


class TestShapeValidation(unittest.TestCase):
    def test_missing_id_is_rejected(self):
        proposal = make_proposal()
        del proposal["id"]
        outcome = ValidationBridge().validate(proposal)
        self.assertIs(outcome.kind, OutcomeKind.REJECT)
        self.assertEqual(outcome.reason, "missing_id")

    def test_missing_timestamp_is_rejected(self):
        proposal = make_proposal()
        del proposal["timestamp"]
        self.assertEqual(
            ValidationBridge().validate(proposal).reason, "missing_timestamp"
        )

    def test_missing_decision_is_rejected(self):
        proposal = make_proposal()
        del proposal["decision"]
        self.assertEqual(
            ValidationBridge().validate(proposal).reason, "missing_decision"
        )


class TestOutOfBounds(unittest.TestCase):
    def test_antenna_beyond_pi_is_rejected_with_reason(self):
        proposal = make_proposal()
        proposal["decision"]["motion"]["antennas"] = [4.0, 0.0]
        outcome = ValidationBridge().validate(proposal)
        self.assertIs(outcome.kind, OutcomeKind.REJECT)
        self.assertEqual(outcome.reason, "out_of_bounds:antennas[0]=4.0")

    def test_yaw_beyond_urdf_bound_is_rejected(self):
        proposal = make_proposal()
        proposal["decision"]["motion"]["body_yaw"] = 3.0  # > 2.79253
        outcome = ValidationBridge().validate(proposal)
        self.assertIs(outcome.kind, OutcomeKind.REJECT)
        self.assertEqual(outcome.reason, "out_of_bounds:body_yaw=3.0")

    def test_yaw_at_urdf_bound_is_ok(self):
        proposal = make_proposal()
        proposal["decision"]["motion"]["body_yaw"] = 2.79253
        self.assertTrue(ValidationBridge().validate(proposal).ok)

    def test_head_pose_out_of_envelope_is_rejected(self):
        proposal = make_proposal()
        proposal["decision"]["motion"]["head_pose"]["x"] = 0.5
        outcome = ValidationBridge().validate(proposal)
        self.assertIs(outcome.kind, OutcomeKind.REJECT)
        self.assertEqual(outcome.reason, "out_of_bounds:head_pose.x=0.5")

    def test_non_finite_head_pose_is_rejected(self):
        proposal = make_proposal()
        proposal["decision"]["motion"]["head_pose"]["yaw"] = math.nan
        outcome = ValidationBridge().validate(proposal)
        self.assertIs(outcome.kind, OutcomeKind.REJECT)
        self.assertEqual(outcome.reason, "head_pose_not_finite:yaw")

    def test_unknown_motion_key_fails_closed(self):
        proposal = make_proposal()
        proposal["decision"]["motion"]["tail_wag"] = 1.0
        outcome = ValidationBridge().validate(proposal)
        self.assertIs(outcome.kind, OutcomeKind.REJECT)
        self.assertEqual(outcome.reason, "unknown_motion_key:tail_wag")


class TestAbstainPath(unittest.TestCase):
    def test_low_confidence_abstains_with_named_reason(self):
        bridge = ValidationBridge(confidence_floor=0.8)
        proposal = make_proposal()
        proposal["decision"]["confidence"] = 0.3
        outcome = bridge.validate(proposal)
        self.assertIs(outcome.kind, OutcomeKind.ABSTAIN)
        self.assertEqual(outcome.reason, "confidence_below_floor")
        self.assertFalse(outcome.ok)

    def test_confidence_at_floor_is_ok(self):
        bridge = ValidationBridge(confidence_floor=0.9)
        self.assertTrue(bridge.validate(make_proposal()).ok)


class TestCommandRepresentation(unittest.TestCase):
    def test_valid_proposal_yields_daemon_command_shape(self):
        command = ValidationBridge().command_for(make_proposal())
        self.assertIsNotNone(command)
        self.assertEqual(
            set(command),
            {"target_head_pose", "target_antennas", "target_body_yaw"},
        )
        self.assertEqual(
            set(command["target_head_pose"]),
            {"x", "y", "z", "roll", "pitch", "yaw"},
        )
        self.assertEqual(command["target_antennas"], [0.1, -0.1])
        self.assertEqual(command["target_body_yaw"], 0.3)

    def test_invalid_proposal_yields_no_command(self):
        # D5: a failed proposal never becomes a command.
        self.assertIsNone(ValidationBridge().command_for(make_proposal(source="rogue")))
        bad = make_proposal()
        bad["decision"]["motion"]["body_yaw"] = 99.0
        self.assertIsNone(ValidationBridge().command_for(bad))


if __name__ == "__main__":
    unittest.main()