"""Phase-1 reaction wave: SpeechTrigger move question + fragment gate tests.

MOCKS ONLY. Covers: the ``move`` decider question wired with the executor's
vocabulary labels, the transcript fragment gate (< 6 chars -> move_skipped_fragment,
no move, proposal path kept), and the move choice captured in the trigger
snapshot. The trigger stays observation-only: it never imports the motion
executor; a test asserts the labels match the executor's vocabulary keys.
"""

from __future__ import annotations

import unittest

from reachy_mini_app.phase1.speech.speech_trigger import (
    DEFAULT_QUESTIONS,
    EMPTY_TRANSCRIPT,
    MIN_TRANSCRIPT_CHARS,
    MOVE_QUESTION,
    MOVE_SKIP_FRAGMENT,
    REACTION_MOVE_LABELS,
    SELF_ECHO_GUARD,
    TRANSCRIPTION_COMPLETED,
    SpeechTrigger,
)

from test_phase1_audio import FakeEventSource, FakeProposer  # noqa: E402

from reachy_mini_app.phase1.speech.echo_guard import EchoGuard  # noqa: E402

# Motion executor vocabulary (imported only in the test, never by speech_trigger).
from reachy_mini_app.phase1.motion.executor import MOVE_VOCABULARY  # noqa: E402


def _transcript_event(text="hello robot"):
    return type("EV", (), {"type": TRANSCRIPTION_COMPLETED, "payload": {"text": text}})()


class TestMoveQuestionWiring(unittest.TestCase):
    def test_questions_dict_contains_move_with_vocab_labels(self):
        self.assertIn(MOVE_QUESTION, DEFAULT_QUESTIONS)
        q = DEFAULT_QUESTIONS[MOVE_QUESTION]
        self.assertEqual(q["type"], "choice")
        self.assertIsInstance(q["criteria"], dict)
        self.assertSetEqual(set(q["criteria"].keys()), set(REACTION_MOVE_LABELS))

    def test_trigger_labels_match_executor_vocabulary(self):
        # The labels the trigger proposes are exactly the executor's vocabulary.
        self.assertSetEqual(set(REACTION_MOVE_LABELS), set(MOVE_VOCABULARY.keys()))

    def test_move_question_satisfies_decider_schema(self):
        q = DEFAULT_QUESTIONS[MOVE_QUESTION]
        self.assertIsInstance(q["instructions"], str)
        self.assertGreater(len(q["instructions"]), 0)
        for label, desc in q["criteria"].items():
            self.assertIsInstance(label, str)
            self.assertIsInstance(desc, str)


class TestMoveChoiceAndFragmentGate(unittest.TestCase):
    def _decision(self, move_choice="nod"):
        return {
            "answers": {
                "acknowledge": {"type": "choice", "choice": "yes"},
                MOVE_QUESTION: {"type": "choice", "choice": move_choice},
            }
        }

    def test_move_choice_captured_in_snapshot(self):
        proposer = FakeProposer(decision=self._decision("shake"))
        trigger = SpeechTrigger(
            event_source=FakeEventSource([_transcript_event("hello robot")]), proposer=proposer
        )
        trigger._tick()
        snap = trigger.snapshot()
        self.assertEqual(snap["last_move"], "shake")
        self.assertEqual(snap["last_outcome"], "ok")
        self.assertEqual(trigger.proposals_written, 1)

    def test_move_none_records_no_move(self):
        proposer = FakeProposer(decision=self._decision("none"))
        trigger = SpeechTrigger(
            event_source=FakeEventSource([_transcript_event("hello robot")]), proposer=proposer
        )
        trigger._tick()
        self.assertIsNone(trigger.snapshot()["last_move"])
        self.assertEqual(trigger.snapshot()["last_outcome"], "ok")

    def test_fragment_gate_named_drop_no_move_proposal_still_written(self):
        # Short transcript (< MIN_TRANSCRIPT_CHARS): move skipped, but the
        # non-empty transcript keeps the proposal path (component 5).
        proposer = FakeProposer(decision=self._decision("nod"))
        trigger = SpeechTrigger(
            event_source=FakeEventSource([_transcript_event("hi")]), proposer=proposer
        )
        trigger._tick()
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], MOVE_SKIP_FRAGMENT)
        self.assertIsNone(snap["last_move"])
        # Proposal path still written for a non-empty transcript.
        self.assertEqual(proposer.write_calls, [proposer.decision])

    def test_long_transcript_fires_move_and_writes_proposal(self):
        proposer = FakeProposer(decision=self._decision("nod"))
        trigger = SpeechTrigger(
            event_source=FakeEventSource([_transcript_event("hello robot, please nod")]), proposer=proposer
        )
        trigger._tick()
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], "ok")
        self.assertEqual(snap["last_move"], "nod")
        self.assertEqual(proposer.write_calls, [proposer.decision])

    def test_empty_transcript_still_skips_proposal(self):
        # Component 5: empty transcript records EMPTY_TRANSCRIPT only, no write.
        proposer = FakeProposer()
        trigger = SpeechTrigger(
            event_source=FakeEventSource([_transcript_event("")]), proposer=proposer
        )
        trigger._tick()
        self.assertEqual(trigger.snapshot()["last_outcome"], EMPTY_TRANSCRIPT)
        self.assertEqual(proposer.write_calls, [])
        self.assertEqual(trigger.proposals_written, 0)

    def test_decider_failure_no_move_audio_unaffected(self):
        drop = type("D", (), {})()
        proposer = FakeProposer(
            decision=self._decision("nod"), raise_decision=OSError("decider down")
        )
        trigger = SpeechTrigger(
            event_source=FakeEventSource([_transcript_event("hello robot")]), proposer=proposer
        )
        trigger._tick()
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], "proposer_drop")
        self.assertIsNone(snap["last_move"])
        self.assertEqual(proposer.write_calls, [])  # no write on decision failure


class TestEchoGuardSuppression(unittest.TestCase):
    """Component 3: transcript inside the echo-guard window initiates NO
    reaction (no move, no speak, no spool write) and is recorded as
    self_echo_guard. The mic stream keeps flowing (producer never stopped)."""

    def _trigger(self, suppressed: bool):
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: 0.0)
        if suppressed:
            guard.mark_playback_started()  # inside the window
        decision = {
            "answers": {
                "acknowledge": {"type": "choice", "choice": "yes"},
                MOVE_QUESTION: {"type": "choice", "choice": "nod"},
            }
        }
        proposer = FakeProposer(decision=decision)
        trigger = SpeechTrigger(
            event_source=FakeEventSource([_transcript_event("hello robot")]),
            proposer=proposer,
            echo_guard=guard,
        )
        return trigger, guard

    def test_transcript_inside_window_named_suppression_no_move(self):
        trigger, guard = self._trigger(suppressed=True)
        trigger._tick()
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], SELF_ECHO_GUARD)
        self.assertIsNone(snap["last_move"])
        # No proposal written: no reaction initiated from echoed voice.
        self.assertEqual(trigger.proposals_written, 0)
        self.assertEqual(guard.snapshot()["suppressed"], True)

    def test_transcript_after_window_reaction_proceeds(self):
        trigger, guard = self._trigger(suppressed=False)
        trigger._tick()
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], "ok")
        self.assertEqual(snap["last_move"], "nod")
        self.assertEqual(trigger.proposals_written, 1)


if __name__ == "__main__":
    unittest.main()
