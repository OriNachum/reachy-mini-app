"""Mic-capture producer for the V3 receive-side audio wave (default-OFF
``audio_in`` feature).

Mirrors the vision lane (``phase1/vision/worker.py``): a ``MicSource``
protocol, an SDK-backed source (``SdkMicSource`` over an injectable
MediaManager-like callable), and a bounded producer loop
(``MicCaptureProducer``) that converts float32 captures to PCM16 mono LE at
the realtime input rate and pushes them to an injectable sink (production
sink = ``realtime_client.send_utterance``).

Observation/proposal-only invariant: this module NEVER imports or calls any
motion or daemon-control surface. It only reads audio and forwards PCM16.

Single-take rule (brief F15/F16): exactly one reader consumes the audio
device. ``MicCaptureProducer`` enforces that only one producer is active at
a time; ``SdkMicSource`` is that one reader over the SDK's
``get_audio_sample()``, which under the app's media setup taps the WebRTC
receive path (``webrtc_client_gstreamer.py:115``, ``"audio_recorder"``
pipeline) — capture arrives over WebRTC, not a local USB device (§10 entry
53). When audio does not arrive (intermittent entry-53 negotiation failure),
the producer degrades gracefully with the named failure
``mic_source_unavailable`` (no crash, no retry storm).
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Protocol

import numpy as np

LOG = logging.getLogger(__name__)

DEFAULT_SAMPLE_HZ = 10.0
MAX_SAMPLE_HZ = 50.0
MAX_OUTCOMES = 50
REALTIME_INPUT_SAMPLE_RATE = 24000  # realtime contract default (realtime_client.py)

MIC_SOURCE_UNAVAILABLE = "mic_source_unavailable"
SINGLE_TAKE_VIOLATED = "single_take_violated"
CONVERSION_FAILURE = "conversion_failure"
SINK_FAILURE = "sink_failure"

# Recovery (wave 2) named outcomes, surfaced on /phase1/status alongside the
# above. A new media handle is a new episode; consumers key failure latches on
# the generation bump that accompanies MEDIA_RECOVERED (#176 lesson).
MEDIA_STALE_DETECTED = "media_stale_detected"
MEDIA_DROPPED = "media_dropped"
MEDIA_RECOVERED = "media_recovered"
RECOVERY_FAILED = "recovery_failed"


class MicSource(Protocol):
    """A mic source: ``sample() -> numpy float32 array | None``.

    One bounded read of the audio device. May return ``None`` when no data
    is available. Implementations must be bounded (never block forever) and
    never raise into the producer loop.
    """

    def sample(self) -> np.ndarray | None:  # pragma: no cover - protocol
        ...


class MicSourceUnavailableError(RuntimeError):
    """Named failure: no mic source available (mic_source_unavailable)."""


class SingleTakeError(RuntimeError):
    """Named failure: a second producer tried to own the audio device
    (single_take_violated)."""


class SdkMicSource:
    """Wraps a MediaManager-like callable (injectable for tests).

    The wrapped callable exposes ``get_audio_sample() -> Optional[numpy
    float32 array]`` (``reachy_mini.media.media_manager.MediaManager``,
    media_manager.py:286, delegating to ``self.audio.get_audio_sample()``)
    and ``get_input_audio_samplerate() -> int`` (media_manager.py:298). Under
    the app's media setup the audio backend taps the WebRTC receive path
    (``webrtc_client_gstreamer.py:115``, ``"audio_recorder"``), so capture
    arrives over WebRTC — not a local USB device (§10 entry 53).

    An absent backend, an empty sample, or a raised exception yields ``None``
    (treated as ``mic_source_unavailable`` by the producer) — no crash, no
    retry storm.
    """

    def __init__(
        self,
        get_audio_sample: Callable[[], np.ndarray | None] | None = None,
        get_input_audio_samplerate: Callable[[], int] | None = None,
        input_sample_rate: int = REALTIME_INPUT_SAMPLE_RATE,
    ) -> None:
        self._get_audio_sample = get_audio_sample
        self._get_input_audio_samplerate = get_input_audio_samplerate
        self._input_sample_rate = int(input_sample_rate)

    def sample(self) -> np.ndarray | None:
        get = self._get_audio_sample
        if get is None:
            return None
        try:
            audio = get()
        except Exception:  # flaky backend: never crash the producer
            LOG.warning("mic source raised; treating as unavailable")
            return None
        if audio is None or getattr(audio, "size", 0) == 0:
            return None
        return np.asarray(audio, dtype=np.float32)

    def input_sample_rate(self) -> int:
        """The device's input sample rate, or the configured default."""
        get = self._get_input_audio_samplerate
        if get is None:
            return self._input_sample_rate
        try:
            rate = int(get())
        except Exception:  # flaky backend: fall back to the default
            LOG.warning(
                "input sample rate query failed; using default %d",
                self._input_sample_rate,
            )
            return self._input_sample_rate
        return rate if rate > 0 else self._input_sample_rate


# ---------------------------------------------------------------------------
# Adapter: app's existing media manager -> AudioPump duck type
# ---------------------------------------------------------------------------


class AudioPumpMediaAdapter:
    """Wrap the app's existing media manager so :class:`reachy.behavior.audio_pump.AudioPump`
    can drain it continuously.

    Duck type AudioPump needs: ``audio() -> float32 ndarray | None`` plus an
    optional free ``connected`` predicate (absent => "assume live"). We expose
    both, delegating to the app's single owned ``MediaManager`` — no second
    :class:`reachy_mini.ReachyMini` client is constructed (the SDK is
    single-consumer).

    The real SDK liveness surface is ``MediaManager.audio``: it is ``None``
    exactly when the audio backend is not initialized
    (``reachy_mini.media.media_manager.MediaManager`` logs "Audio system is
    not initialized." and returns ``None``), so ``audio is not None`` is the
    "live" verdict. The SDK media surface has no ``connected`` attribute, so
    we derive it from that attribute rather than inventing one.
    """

    def __init__(self, media: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self._media = media
        self._clock = clock
        # Last non-empty read time, stamped ONLY by the AudioPump drain thread
        # (the sole caller of media.get_audio_sample() via this adapter). Cheap
        # record; the drain thread never does recovery work inline.
        self._last_non_empty: float | None = None

    def audio(self) -> np.ndarray | None:
        if self._media is None:
            return None
        get = getattr(self._media, "get_audio_sample", None)
        if get is None:
            return None
        try:
            audio = get()
        except Exception:  # a flaky backend is "no audio", never a crash
            LOG.warning("media.get_audio_sample raised; treating as unavailable")
            return None
        if audio is not None and getattr(audio, "size", 0) != 0:
            # Stamped on the drain thread: last time the device produced audio.
            self._last_non_empty = self._clock()
        return audio

    @property
    def last_audio_t(self) -> float | None:
        """Monotonic time of the last non-empty read, or None if none yet.

        Written only on the AudioPump drain thread; read cheaply by the
        off-thread recovery supervisor. A float store/load is atomic under the
        GIL and the drain thread is the sole writer, so no lock is needed.
        """
        return self._last_non_empty

    def reset_staleness(self) -> None:
        """Clear the last-read time (called after a successful re-warm)."""
        self._last_non_empty = None

    @property
    def connected(self) -> bool:
        if self._media is None:
            return False
        # Real SDK liveness surface: MediaManager.audio is None iff the audio
        # backend is not initialized.
        return getattr(self._media, "audio", None) is not None

    def input_sample_rate(self) -> int:
        if self._media is None:
            return REALTIME_INPUT_SAMPLE_RATE
        get = getattr(self._media, "get_input_audio_samplerate", None)
        if get is None:
            return REALTIME_INPUT_SAMPLE_RATE
        try:
            rate = int(get())
        except Exception:  # flaky backend: fall back to the default
            LOG.warning(
                "input sample rate query failed; using default %d",
                REALTIME_INPUT_SAMPLE_RATE,
            )
            return REALTIME_INPUT_SAMPLE_RATE
        return rate if rate > 0 else REALTIME_INPUT_SAMPLE_RATE


class PumpMicSource:
    """A :class:`MicSource` over an :class:`AudioPump`.

    The pump owns ALL audio acquisition on its background daemon thread; the
    tick thread does zero audio I/O — ``sample()`` is a pure latch swap
    returning ``pump.take()``. Also exposes ``input_sample_rate()`` (the
    producer calls it for ``to_pcm16_mono_le``) and ``close()`` so the pump's
    background thread follows the producer's stop.
    """

    def __init__(self, pump: Any, adapter: AudioPumpMediaAdapter) -> None:
        self._pump = pump
        self._adapter = adapter

    def sample(self) -> np.ndarray | None:
        return self._pump.take()

    def input_sample_rate(self) -> int:
        return self._adapter.input_sample_rate()

    def close(self) -> None:
        self._pump.close()


# ---------------------------------------------------------------------------
# Conversion: float32 capture -> PCM16 mono LE at the realtime input rate
# ---------------------------------------------------------------------------


def _resample_linear(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Linearly resample one channel of audio from src_rate to dst_rate."""
    if src_rate == dst_rate or audio.size == 0:
        return audio
    duration = audio.size / float(src_rate)
    n_dst = max(1, int(round(duration * float(dst_rate))))
    x_src = np.linspace(0.0, 1.0, num=audio.size, endpoint=False)
    x_dst = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    return np.interp(x_dst, x_src, audio)


def to_pcm16_mono_le(audio: np.ndarray, src_rate: int, dst_rate: int) -> bytes:
    """Convert a float32 capture (possibly stereo) to PCM16 mono LE bytes.

    Mono = mean across channels; linear resample when src_rate != dst_rate;
    clip to [-1, 1] and scale to int16 little-endian. Bounded and
    deterministic.
    """
    mono = np.asarray(audio, dtype=np.float32)
    if mono.ndim > 1:
        mono = mono.mean(axis=1)
    mono = _resample_linear(mono, int(src_rate), int(dst_rate))
    mono = np.clip(mono, -1.0, 1.0)
    pcm = (mono * 32767.0).astype(np.dtype("<i2"))
    return pcm.tobytes()


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------


class MicCaptureProducer:
    """Bounded capture loop: read a MicSource, convert to PCM16 mono LE at the
    realtime input rate, push to an injectable sink.

    ``sample_hz`` comes from PHASE1_AUDIO_SAMPLE_HZ (default DEFAULT_SAMPLE_HZ,
    hard clamp to MAX_SAMPLE_HZ). Outcomes live in a capped deque;
    ``snapshot()`` is thread-safe for the /phase1/status route; ``stop()`` is
    bounded.

    Single-take: only one producer may be active at a time; a second
    ``start()`` raises SingleTakeError (single_take_violated).
    """

    _active_lock = threading.Lock()
    _active: "MicCaptureProducer | None" = None

    def __init__(
        self,
        mic_source: MicSource,
        sink: Callable[[bytes], None] | None = None,
        sample_hz: float | None = None,
        input_sample_rate: int = REALTIME_INPUT_SAMPLE_RATE,
        clock: Callable[[], float] = time.monotonic,
        max_outcomes: int = MAX_OUTCOMES,
    ) -> None:
        self._mic_source = mic_source
        self._sink = sink
        self._input_sample_rate = int(input_sample_rate)
        self._clock = clock
        if sample_hz is None:
            sample_hz = self._env_sample_hz()
        self._sample_hz = self._clamp_hz(float(sample_hz))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._outcomes: Deque[dict[str, Any]] = deque(maxlen=max_outcomes)
        self._last_outcome: str | None = None
        self._last_failure: str | None = None
        self._last_pcm: bytes | None = None
        # Most recent sink/conversion exception detail (type + message).
        # Cleared on a successful tick so a stale detail never misleads.
        self._last_failure_detail: str | None = None
        # Peak amplitude (max abs normalized sample, 0.0-1.0) of the most
        # recent chunk with audio; 0.0 when no audio was captured.
        self._last_audio_peak: float = 0.0
        self._counts = {
            "ok": 0,
            MIC_SOURCE_UNAVAILABLE: 0,
            SINGLE_TAKE_VIOLATED: 0,
            CONVERSION_FAILURE: 0,
            SINK_FAILURE: 0,
        }

    # -- env / hz -----------------------------------------------------------

    @staticmethod
    def _env_sample_hz() -> float:
        try:
            return float(os.environ.get("PHASE1_AUDIO_SAMPLE_HZ", DEFAULT_SAMPLE_HZ))
        except (TypeError, ValueError):
            return DEFAULT_SAMPLE_HZ

    @staticmethod
    def _clamp_hz(hz: float) -> float:
        hz = max(0.0, float(hz))
        return min(hz, MAX_SAMPLE_HZ)

    @property
    def sample_hz(self) -> float:
        return self._sample_hz

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        with self._active_lock:
            if MicCaptureProducer._active is not None and MicCaptureProducer._active is not self:
                raise SingleTakeError(
                    "single_take_violated: a producer already owns the audio device"
                )
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mic-capture-producer", daemon=True)
        try:
            self._thread.start()
        except Exception:
            self._thread = None
            raise
        with self._active_lock:
            MicCaptureProducer._active = self

    def stop(self, timeout: float = 5.0) -> None:
        """Bounded stop: signal the loop and join with a timeout."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            self._thread = None
        with self._active_lock:
            if MicCaptureProducer._active is self:
                MicCaptureProducer._active = None
        # Close the source's background pump (if any) so its drain thread
        # follows the producer's stop rather than outliving it.
        close = getattr(self._mic_source, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # a source close must never wedge producer stop
                LOG.warning("mic source close raised; ignoring")

    def swap_source(self, new_source: MicSource) -> None:
        """Atomically replace the mic source and close the old one (its pump).

        Used by the recovery supervisor to swap onto a freshly re-warmed media
        handle. The producer instance stays the same, so the single-take rule
        keeps holding across the swap; the old pump is closed, not leaked.
        """
        with self._lock:
            old = self._mic_source
            self._mic_source = new_source
        if old is not None:
            close = getattr(old, "close", None)
            if close is not None:
                try:
                    close()
                except Exception:  # a source close must never wedge recovery
                    LOG.warning("recovery: old mic source close raised; ignoring")

    # -- one iteration (unit-test seam; also drives the watcher loop) ------

    def _tick(self) -> None:
        """Sample once, convert, push to the sink; record one outcome.

        The chunk's peak amplitude (max abs normalized sample, 0.0-1.0) is
        computed from the float capture on every tick with audio and surfaced
        via last_audio_peak. No per-chunk logging is emitted; the orchestrator
        samples the status field instead.
        """
        audio = self._mic_source.sample()
        if audio is None:
            self._record(MIC_SOURCE_UNAVAILABLE, None, detail=None, peak=0.0)
            return
        # Peak of the normalized float capture (already in [-1, 1]). Computing
        # here (before PCM16 conversion) avoids re-decoding bytes and works
        # whether or not conversion/sink later fail, so energy stays visible
        # even when the send path breaks.
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if not math.isfinite(peak) or peak < 0.0:
            peak = 0.0
        peak = min(1.0, peak)
        try:
            pcm = to_pcm16_mono_le(
                audio,
                self._mic_source.input_sample_rate(),
                self._input_sample_rate,
            )
        except Exception as exc:  # never crash the loop on a bad conversion
            LOG.warning("mic conversion to PCM16 failed: %s", exc, exc_info=True)
            self._record(
                CONVERSION_FAILURE,
                None,
                detail=f"{type(exc).__name__}: {exc}",
                peak=peak,
            )
            return
        sink = self._sink
        if sink is not None:
            try:
                sink(pcm)
            except Exception as exc:  # sink failure is recorded, never propagated
                LOG.warning("mic sink send_utterance failed: %s", exc, exc_info=True)
                self._record(
                    SINK_FAILURE,
                    None,
                    detail=f"{type(exc).__name__}: {exc}",
                    peak=peak,
                )
                return
        self._record("ok", pcm, detail=None, peak=peak)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._tick()
            if self._sample_hz > 0:
                self._stop.wait(1.0 / self._sample_hz)
            else:
                self._stop.wait(0.2)

    def _record(
        self,
        outcome_name: str,
        pcm: bytes | None,
        detail: str | None = None,
        peak: float | None = None,
    ) -> None:
        with self._lock:
            entry = {
                "ts": self._clock(),
                "outcome": outcome_name,
                "pcm_bytes": len(pcm) if pcm else 0,
            }
            self._outcomes.append(entry)
            self._last_outcome = outcome_name
            self._last_pcm = pcm
            if outcome_name == MIC_SOURCE_UNAVAILABLE:
                self._counts[MIC_SOURCE_UNAVAILABLE] += 1
                self._last_failure = MIC_SOURCE_UNAVAILABLE
                # No exception detail for a source degradation; leave any
                # earlier sink/conversion detail in place (still relevant).
            elif outcome_name in (CONVERSION_FAILURE, SINK_FAILURE, SINGLE_TAKE_VIOLATED):
                self._counts[outcome_name] += 1
                self._last_failure = outcome_name
                self._last_failure_detail = detail
            else:
                self._counts["ok"] += 1
                self._last_failure = None
                # A success clears any stale failure detail.
                self._last_failure_detail = None
            self._last_audio_peak = peak if peak is not None else 0.0

    # -- status -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_outcome": self._last_outcome,
                "last_failure": self._last_failure,
                "last_failure_detail": self._last_failure_detail,
                "last_pcm_bytes": len(self._last_pcm) if self._last_pcm else 0,
                "last_audio_peak": self._last_audio_peak,
                "outcomes_count": len(self._outcomes),
                "outcomes": list(self._outcomes),
                "counts": dict(self._counts),
                "sample_hz": self._sample_hz,
            }

    def __enter__(self) -> "MicCaptureProducer":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


__all__ = [
    "CONVERSION_FAILURE",
    "DEFAULT_SAMPLE_HZ",
    "MAX_OUTCOMES",
    "MAX_SAMPLE_HZ",
    "MEDIA_DROPPED",
    "MEDIA_RECOVERED",
    "MEDIA_STALE_DETECTED",
    "MIC_SOURCE_UNAVAILABLE",
    "REALTIME_INPUT_SAMPLE_RATE",
    "RECOVERY_FAILED",
    "SINGLE_TAKE_VIOLATED",
    "SINK_FAILURE",
    "AudioPumpMediaAdapter",
    "MicCaptureProducer",
    "MicSource",
    "MicSourceUnavailableError",
    "PumpMicSource",
    "SingleTakeError",
    "SdkMicSource",
    "to_pcm16_mono_le",
]
