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
from typing import Any, Callable, Protocol

from reachy_mini_app.phase1.spool.proposer import ProposerDropError

LOG = logging.getLogger(__name__)

# Bounded default question dict (hat-driven questions are a later refinement;
# keep it minimal and documented here). Shape per lobes-cli/docs/decider.md:
# a dict keyed by question name; each question carries type ("choice"|"noul"),
# instructions (str) and, for choice, a criteria dict of option -> description.
DEFAULT_QUESTIONS: dict[str, Any] = {
    "acknowledge": {
        "type": "choice",
        "instructions": "should the robot acknowledge the user's utterance?",
        "criteria": {
            "yes": "the utterance is addressed to the robot or clearly warrants a response",
            "no": "background noise, not addressed to the robot, or does not warrant a response",
        },
    }
}

MAX_CONTEXT = 200
MAX_OUTCOMES = 50

EMPTY_TRANSCRIPT = "empty_transcript"
PROPOSER_DROP = "proposer_drop"
WRITE_FAILURE = "write_failure"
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
        self.proposals_written = 0
        self._counts = {"ok": 0, EMPTY_TRANSCRIPT: 0, PROPOSER_DROP: 0, WRITE_FAILURE: 0}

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
        try:
            path = self._proposer.write_proposal(decision)
        except Exception as exc:  # write failure is a named drop, never retried
            self._record(WRITE_FAILURE, text, None, failure=f"{type(exc).__name__}: {exc}")
            return
        self._record("ok", text, path)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(0.2)

    def _record(
        self,
        outcome_name: str,
        transcript: str | None,
        path: str | None,
        failure: str | None = None,
    ) -> None:
        with self._lock:
            entry = {
                "ts": self._clock(),
                "outcome": outcome_name,
                "transcript": transcript,
                "proposal_path": path,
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
            elif outcome_name == PROPOSER_DROP:
                self._counts[PROPOSER_DROP] += 1
                self._last_failure = failure or PROPOSER_DROP
            elif outcome_name == WRITE_FAILURE:
                self._counts[WRITE_FAILURE] += 1
                self._last_failure = failure or WRITE_FAILURE
            else:
                self._counts["ok"] += 1
                self.proposals_written += 1
                self._last_failure = None

    # -- status -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_outcome": self._last_outcome,
                "last_failure": self._last_failure,
                "last_transcript": self._last_transcript,
                "last_proposal_path": self._last_proposal_path,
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
    "PROPOSER_DROP",
    "TRANSCRIPTION_COMPLETED",
    "WRITE_FAILURE",
    "EventSource",
    "Proposer",
    "SpeechTrigger",
]
