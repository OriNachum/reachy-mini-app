"""Duplex audio-out: play the model-generated reply through the robot's speaker.

Consumes the realtime duplex stream event-by-event: buffers
``response.audio.delta`` PCM between ``response.created`` and ``response.done``,
captures ``response.text.done`` text, and on ``response.done`` (or end-of-audio
flush) wraps the buffer in a WAV container (24 kHz mono PCM16) and plays it
through the existing :class:`reachy_mini_app.phase1.speech.voice_out.VoiceOut`
(path: upload ``/api/media/sounds/upload`` then ``/api/media/play_sound`` when
the :class:`DaemonHttpSoundBackend` is wired).

The voice-out backend is injected (mock in tests; production wires
``DaemonHttpSoundBackend`` against the daemon's HTTP media route), so no socket,
HTTP, or robot is involved in unit tests.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from typing import Any, Callable, Mapping, Protocol

from reachy_mini_app.phase1.speech.echo_guard import EchoGuard

log = logging.getLogger(__name__)

#: Run-away cap on the reply audio buffer: 60 s of 24 kHz mono PCM16.
#: Excess is a named drop (the reply is not played).
CAP_SECONDS = 60.0
CAP_BYTES = int(CAP_SECONDS * 24000 * 2)  # 24 kHz x 2 bytes x 60 s

#: PCM16 mono at 24 kHz = 2 bytes/sample * 24000 samples/sec = 48000 bytes/sec.
PCM16_MONO_24K_BYTES_PER_SEC = 24000 * 2

RESPONSE_CREATED = "response.created"
RESPONSE_TEXT_DONE = "response.text.done"
RESPONSE_AUDIO_DELTA = "response.audio.delta"
RESPONSE_DONE = "response.done"

#: Named drops (never silent, never retried).
DUPLEX_BUFFER_CAP = "duplex_buffer_cap"
DUPLEX_PLAYBACK_FAILED = "duplex_playback_failed"

#: Named suppression surfaced in the status block (echo guard).
SELF_ECHO_GUARD = "self_echo_guard"


class DuplexEventSource(Protocol):
    """One bounded read of a realtime server event (may return None)."""

    def __call__(self) -> Any | None:  # pragma: no cover - protocol
        ...


class VoiceOutLike(Protocol):
    """What duplex-out needs: play one PCM16 reply (wrapped to WAV inside)."""

    def play_reply(
        self, audio_bytes: bytes, fmt: str = "pcm16"
    ) -> None:  # pragma: no cover - protocol
        ...


def _event_payload(event: Any) -> Mapping[str, Any]:
    """Pull the payload dict from a ServerEvent-like or raw dict event."""
    if event is None:
        return {}
    payload = getattr(event, "payload", None)
    if isinstance(payload, Mapping):
        return payload
    if isinstance(event, Mapping):
        return event
    return {}


def _event_type(event: Any) -> str:
    if event is None:
        return ""
    return str(getattr(event, "type", event.get("type") if isinstance(event, Mapping) else ""))


class DuplexAudioOut:
    """Incremental duplex reply consumer.

    Feed one server event at a time via :meth:`on_event` (the same stream the
    trigger reads). Between ``response.created`` and ``response.done`` the PCM
    deltas are buffered and ``response.text.done`` text is captured. On
    ``response.done`` the buffer is wrapped in a 24 kHz mono PCM16 WAV and
    played through the injected voice-out backend. :meth:`flush` plays any
    partially-received buffer (end-of-audio guard).

    Every failure path is a named drop recorded in :attr:`failures`; nothing
    fails silently and nothing is retried.
    """

    def __init__(
        self,
        voice_out: VoiceOutLike,
        cap_seconds: float = CAP_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        echo_guard: EchoGuard | None = None,
    ) -> None:
        self._voice_out = voice_out
        self._cap_bytes = int(float(cap_seconds) * 24000 * 2)
        self._clock = clock
        self._buffer: bytearray = bytearray()
        self._receiving = False
        self._reply_text = ""
        self._reply_t0: float | None = None
        self._echo_guard = echo_guard

        self.last_reply_text: str | None = None
        self.last_reply_latency_s: float | None = None
        self.last_outcome: str | None = None
        self.failures: list[dict[str, Any]] = []
        #: Turn-level echo suppression: set by the trigger when a transcription
        #: lands inside the echo-guard window; consumed by the next
        #: response.created to skip that reply's playback.
        self._suppress_next_reply: bool = False

    # -- public control -----------------------------------------------------

    def mark_next_reply_suppressed(self) -> None:
        """Mark the next reply (response.created/response.done cycle) as
        suppressed: its playback will be skipped with a named self_echo_guard
        drop. Consumed by exactly one reply cycle."""
        self._suppress_next_reply = True

    # -- event pump ---------------------------------------------------------

    def on_event(self, event: Any) -> None:
        """Process one server event. Call for every event on the duplex stream."""
        etype = _event_type(event)
        payload = _event_payload(event)

        if etype == RESPONSE_CREATED:
            if self._suppress_next_reply:
                # The trigger flagged this turn as an echo: skip playback.
                self._suppress_next_reply = False
                self._record(SELF_ECHO_GUARD, "echoed turn: reply playback skipped")
                return
            self._start_reply()
            return
        if not self._receiving:
            # Reply events outside a turn are ignored.
            return
        if etype == RESPONSE_TEXT_DONE:
            self._reply_text = str(payload.get("text", ""))
            return
        if etype == RESPONSE_AUDIO_DELTA:
            self._consume_delta(payload)
            return
        if etype == RESPONSE_DONE:
            self._finish_reply()
            return

    def flush(self) -> None:
        """Play any partially received buffer (end-of-audio / shutdown guard)."""
        if self._receiving and self._buffer:
            self._play(bytes(self._buffer))
        self._receiving = False
        self._buffer = bytearray()

    # -- internals ----------------------------------------------------------

    def _start_reply(self) -> None:
        self._buffer = bytearray()
        self._reply_text = ""
        self._receiving = True
        self._reply_t0 = self._clock()
        self.last_outcome = None

    def _consume_delta(self, payload: Mapping[str, Any]) -> None:
        delta = payload.get("delta")
        if not isinstance(delta, str):
            self._record(DUPLEX_PLAYBACK_FAILED, "response.audio.delta lacks base64 'delta'")
            self._receiving = False
            return
        pcm = base64.b64decode(delta)
        if len(self._buffer) + len(pcm) > self._cap_bytes:
            detail = (
                f"reply buffer would exceed {self._cap_bytes} bytes "
                f"({CAP_SECONDS}s); dropping reply"
            )
            self._record(DUPLEX_BUFFER_CAP, detail)
            self._receiving = False
            self._buffer = bytearray()
            return
        self._buffer.extend(pcm)

    def _finish_reply(self) -> None:
        if not self._receiving:
            return
        self._play(bytes(self._buffer))
        self._receiving = False
        self._buffer = bytearray()

    def _play(self, pcm: bytes) -> None:
        t0 = self._reply_t0 or self._clock()
        try:
            self._voice_out.play_reply(pcm, "pcm16")
        except Exception as exc:  # backend failure: named, single, no retry
            self._record(DUPLEX_PLAYBACK_FAILED, f"voice-out backend failed: {exc}")
            return
        self.last_reply_text = self._reply_text or None
        self.last_reply_latency_s = self._clock() - t0
        self.last_outcome = "ok"
        log.info("duplex reply played: %d bytes, text=%r", len(pcm), self.last_reply_text)
        # Notify the echo guard: playback starts now and runs for the
        # buffered PCM duration (24 kHz mono PCM16 = 48000 bytes/sec).
        # The daemon's play_sound returns 200 on ACCEPT, so suppression must
        # be duration-based: playing for duration_s, then cooldown_s after.
        if self._echo_guard is not None and pcm:
            duration_s = len(pcm) / PCM16_MONO_24K_BYTES_PER_SEC
            self._echo_guard.mark_playback_started()
            timer = threading.Timer(
                duration_s,
                self._echo_guard.mark_playback_ended,
            )
            timer.daemon = True
            timer.start()

    def _record(self, name: str, detail: str = "") -> None:
        self.failures.append({"name": name, "detail": detail, "at_monotonic": self._clock()})
        self.last_outcome = name
        log.warning("duplex audio-out named drop: %s %s", name, detail)

    # -- status -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "last_reply_text": self.last_reply_text,
            "last_reply_latency_s": self.last_reply_latency_s,
            "last_outcome": self.last_outcome,
            "buffer_bytes": len(self._buffer),
            "failures": list(self.failures),
            "failure_count": len(self.failures),
        }


__all__ = [
    "CAP_SECONDS",
    "CAP_BYTES",
    "DUPLEX_BUFFER_CAP",
    "DUPLEX_PLAYBACK_FAILED",
    "PCM16_MONO_24K_BYTES_PER_SEC",
    "RESPONSE_AUDIO_DELTA",
    "RESPONSE_CREATED",
    "RESPONSE_DONE",
    "RESPONSE_TEXT_DONE",
    "SELF_ECHO_GUARD",
    "DuplexAudioOut",
    "DuplexEventSource",
    "VoiceOutLike",
]
