"""Speech→proposal trigger for the V3 receive-side audio wave (default-OFF
``audio_in`` feature).

Consumes realtime server events from an injectable event source (speech
started/stopped, transcription.completed). On a
``conversation.item.input_audio_transcription.completed`` trigger event it
builds ``state`` (the transcript + a bounded context string) and
``questions`` (a bounded default dict; hat-driven questions are a later
refinement — kept minimal and documented here), then calls
``proposer.request_decision(state, questions)`` and, on success,
``proposer.write_proposal(decision)``.

Every failure path is a NAMED drop (empty transcript, proposer drop, write
failure) — no silent retry, no retry storm. The proposer itself performs
bounded attempts (``phase1/spool/proposer.py``); the trigger makes exactly
one ``request_decision`` and one ``write_proposal`` per trigger event.

Observation/proposal-only invariant: this module NEVER imports or calls any
motion or daemon-control surface. Proposals are dry-run only
(``pipeline.execute()`` always raises — that invariant is unchanged).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Mapping, Protocol

from reachy_mini_app.phase1.speech.echo_guard import EchoGuard
from reachy_mini_app.phase1.spool.proposer import ProposerDropError

LOG = logging.getLogger(__name__)

# Bounded default question dict (hat-driven questions are a later refinement;
# keep it minimal and documented here). Shape per lobes-cli/docs/decider.md:
# a dict keyed by question name; each question carries type ("choice"|"noul"),
# instructions (str) and, for choice, a criteria dict of option -> description.
#
# The ``move`` question labels mirror the MotionExecutor vocabulary
# (reachy_mini_app/phase1/motion/executor.py MOVE_VOCABULARY) plus ``none``.
# They are defined here as literals so this module stays observation-only: it
# never imports the motion executor or any daemon-control surface. The runtime
# wires the executor to these same labels.
REACTION_MOVE_LABELS = ("nod", "shake", "tilt_left", "tilt_right", "none")

DEFAULT_QUESTIONS: dict[str, Any] = {
    "acknowledge": {
        "type": "choice",
        "instructions": "should the robot acknowledge the user's utterance?",
        "criteria": {
            "yes": "the utterance is addressed to the robot or clearly warrants a response",
            "no": "background noise, not addressed to the robot, or does not warrant a response",
        },
    },
    "move": {
        "type": "choice",
        "instructions": "which predefined move should the robot make in response to the utterance?",
        "criteria": {label: f"execute the {label} move" for label in REACTION_MOVE_LABELS},
    },
}

MAX_CONTEXT = 200
MAX_OUTCOMES = 50

EMPTY_TRANSCRIPT = "empty_transcript"
PROPOSER_DROP = "proposer_drop"
WRITE_FAILURE = "write_failure"
MOVE_QUESTION = "move"
MOVE_SKIP_FRAGMENT = "move_skipped_fragment"
# Moves fire only on transcripts at least this long; shorter fragments are a
# named drop and no move is proposed/executed.
MIN_TRANSCRIPT_CHARS = 6
#: Named suppression: a transcription landing inside the echo-guard window
#: (playback + cooldown) initiates no reaction and is recorded as this.
SELF_ECHO_GUARD = "self_echo_guard"
TRANSCRIPTION_COMPLETED = "conversation.item.input_audio_transcription.completed"


class EventSource(Protocol):
    """One bounded read of a realtime server event.

    May return ``None`` when no event is available. Implementations never
    block forever and never raise into the trigger loop.
    """

    def __call__(self) -> Any | None:  # pragma: no cover - protocol
        ...


class Proposer(Protocol):
    """The decider proposer seam: request_decision + write_proposal."""

    def request_decision(
        self, state: str, questions: dict[str, Any]
    ) -> dict[str, Any]:  # pragma: no cover - protocol
        ...

    def write_proposal(self, decision: dict[str, Any]) -> str:  # pragma: no cover - protocol
        ...


class SpeechTrigger:
    """Bounded event loop: read a server event, and on
    ``conversation.item.input_audio_transcription.completed`` turn the
    transcript into a decider proposal (dry-run only).

    ``start()``/``stop()`` manage a bounded daemon thread; ``_tick()`` is the
    synchronous unit-test seam (processes one event, never raises out).
    """

    def __init__(
        self,
        event_source: EventSource,
        proposer: Proposer,
        clock: Callable[[], float] = time.monotonic,
        max_outcomes: int = MAX_OUTCOMES,
        echo_guard: EchoGuard | None = None,
        duplex_out: Any = None,
    ) -> None:
        self._event_source = event_source
        self._proposer = proposer
        self._clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._outcomes: list[dict[str, Any]] = []
        self._max_outcomes = max_outcomes
        self._last_outcome: str | None = None
        self._last_failure: str | None = None
        self._last_transcript: str | None = None
        self._last_proposal_path: str | None = None
        self._last_move: str | None = None
        self._echo_guard = echo_guard
        self._duplex_out = duplex_out
        self.proposals_written = 0
        self._counts = {
            "ok": 0,
            EMPTY_TRANSCRIPT: 0,
            PROPOSER_DROP: 0,
            WRITE_FAILURE: 0,
            MOVE_SKIP_FRAGMENT: 0,
            SELF_ECHO_GUARD: 0,
        }

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="speech-trigger", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Bounded stop: signal the loop and join with a timeout."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            self._thread = None

    # -- one iteration (unit-test seam; also drives the watcher loop) ------

    def _tick(self) -> None:
        """Process one server event; only transcription.completed triggers."""
        event = self._event_source()
        if event is None:
            return
        event_type = getattr(event, "type", None)
        if event_type != TRANSCRIPTION_COMPLETED:
            return  # not a trigger event; speech_started/stopped are observed only
        payload = getattr(event, "payload", {}) or {}
        text = str(payload.get("text", ""))
        if not text:
            self._record(EMPTY_TRANSCRIPT, None, None)
            return
        # Echo guard (component 3, mandatory: aec_mode == none). A
        # transcription landing inside the echo-guard window (reply playback +
        # cooldown) initiates NO reaction — no move, no new speak, no spool
        # write — and is recorded as the named suppression self_echo_guard.
        # The mic stream itself keeps flowing (producer never stopped).
        if self._echo_guard is not None and self._echo_guard.is_suppressed():
            # Echoed turn: record the named suppression and mark the NEXT
            # reply (response.created/response.done cycle) for playback skip.
            # DuplexAudioOut consumes this flag on response.created so the
            # robot never speaks its own echoed voice.
            self._record(SELF_ECHO_GUARD, text, None)
            if self._duplex_out is not None:
                self._duplex_out.mark_next_reply_suppressed()
            return
        state = text[:MAX_CONTEXT]
        questions = dict(DEFAULT_QUESTIONS)
        try:
            decision = self._proposer.request_decision(state, questions)
        except ProposerDropError as exc:  # named drop: bounded attempts exhausted inside
            self._record(PROPOSER_DROP, text, None, failure=str(exc))
            return
        except Exception as exc:  # any proposer failure is a named drop, never silent
            self._record(PROPOSER_DROP, text, None, failure=f"{type(exc).__name__}: {exc}")
            return
        # Extract the decider's move choice (the MotionExecutor labels live in
        # REACTION_MOVE_LABELS; the runtime maps a non-"none" choice to a move).
        move_choice = self._extract_move(decision)
        # ``none`` is the explicit no-move label: normalize to no move.
        if not move_choice or move_choice == "none":
            move_choice = None
        # Transcript-quality gate for moves: fragments never fire a move, but a
        # non-empty transcript still keeps the existing proposal path (component 5).
        fragment = len(text) < MIN_TRANSCRIPT_CHARS
        if fragment:
            self._record(MOVE_SKIP_FRAGMENT, text, None, move_choice=None)
        try:
            path = self._proposer.write_proposal(decision)
        except Exception as exc:  # write failure is a named drop, never retried
            self._record(WRITE_FAILURE, text, None, failure=f"{type(exc).__name__}: {exc}")
            return
        if not fragment:
            self._record("ok", text, path, move_choice=move_choice)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(0.2)

    def _extract_move(self, decision: Mapping[str, Any]) -> str | None:
        """Read the decider's ``move`` answer choice from the structured
        decision body (``answers.<name>.choice``). Returns ``None`` when
        absent or not a choice."""
        answers = decision.get("answers") or {}
        if not isinstance(answers, Mapping):
            return None
        move_answer = answers.get(MOVE_QUESTION)
        if isinstance(move_answer, Mapping):
            choice = move_answer.get("choice")
            return str(choice) if choice is not None else None
        return None

    def _record(
        self,
        outcome_name: str,
        transcript: str | None,
        path: str | None,
        failure: str | None = None,
        move_choice: str | None = None,
    ) -> None:
        with self._lock:
            entry = {
                "ts": self._clock(),
                "outcome": outcome_name,
                "transcript": transcript,
                "proposal_path": path,
                "move_choice": move_choice,
            }
            if len(self._outcomes) >= self._max_outcomes:
                self._outcomes.pop(0)
            self._outcomes.append(entry)
            self._last_outcome = outcome_name
            if transcript:
                # Keep the most recent NON-EMPTY transcript: an empty
                # transcription.completed event must not blank a good previous one.
                self._last_transcript = transcript
            self._last_proposal_path = path
            if outcome_name == EMPTY_TRANSCRIPT:
                self._counts[EMPTY_TRANSCRIPT] += 1
                self._last_failure = EMPTY_TRANSCRIPT
                self._last_move = None
            elif outcome_name == MOVE_SKIP_FRAGMENT:
                self._counts[MOVE_SKIP_FRAGMENT] += 1
                self._last_failure = MOVE_SKIP_FRAGMENT
                self._last_move = None
            elif outcome_name == SELF_ECHO_GUARD:
                self._counts[SELF_ECHO_GUARD] += 1
                self._last_failure = SELF_ECHO_GUARD
                self._last_move = None
            elif outcome_name == PROPOSER_DROP:
                self._counts[PROPOSER_DROP] += 1
                self._last_failure = failure or PROPOSER_DROP
                self._last_move = None
            elif outcome_name == WRITE_FAILURE:
                self._counts[WRITE_FAILURE] += 1
                self._last_failure = failure or WRITE_FAILURE
                self._last_move = None
            else:
                self._counts["ok"] += 1
                self.proposals_written += 1
                self._last_failure = None
                self._last_move = move_choice

    # -- status -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_outcome": self._last_outcome,
                "last_failure": self._last_failure,
                "last_transcript": self._last_transcript,
                "last_proposal_path": self._last_proposal_path,
                "last_move": self._last_move,
                "proposals_written": self.proposals_written,
                "outcomes": list(self._outcomes),
                "counts": dict(self._counts),
            }

    def __enter__(self) -> "SpeechTrigger":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


__all__ = [
    "DEFAULT_QUESTIONS",
    "EMPTY_TRANSCRIPT",
    "MAX_CONTEXT",
    "MAX_OUTCOMES",
    "MIN_TRANSCRIPT_CHARS",
    "MOVE_QUESTION",
    "MOVE_SKIP_FRAGMENT",
    "PROPOSER_DROP",
    "REACTION_MOVE_LABELS",
    "SELF_ECHO_GUARD",
    "TRANSCRIPTION_COMPLETED",
    "WRITE_FAILURE",
    "EventSource",
    "Proposer",
    "SpeechTrigger",
]
