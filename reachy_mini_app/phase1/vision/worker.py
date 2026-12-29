"""VisionWorker — bounded observation loop for the phase1 vision toggle.

Observation-only invariant: this module never imports or calls any
motion/daemon-control surface. Frames come from a :class:`FrameSource`;
descriptions come from a :class:`VisionClient`. Nothing here moves the robot.

Design:
- :class:`FrameSource` protocol: ``get_jpeg() -> bytes | None`` (bounded,
  may return ``None`` when no frame is available — never blocks forever).
- :class:`SdkFrameSource` wraps a MediaManager ``get_frame_jpeg`` callable
  (injectable for tests); an absent/flaky source surfaces the named failure
  ``frame_source_unavailable`` (no crash, no retry storm).
- :class:`VisionWorker` runs a bounded sampling loop
  (``PHASE1_VISION_SAMPLE_HZ`` env, default 0.2, hard clamp <= 1.0 Hz),
  records the last observations in a capped deque, and exposes a thread-safe
  :meth:`snapshot()` for the /phase1/status route plus a bounded
  :meth:`stop()`.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Protocol

LOG = logging.getLogger(__name__)

DEFAULT_SAMPLE_HZ = 0.2
MAX_SAMPLE_HZ = 1.0
MAX_OBSERVATIONS = 50
TEXT_MAX = 200


class FrameSource(Protocol):
    """A frame source: ``get_jpeg() -> bytes | None``.

    May return ``None`` when no frame is available. Implementations must be
    bounded (never block forever) and never raise into the watcher loop.
    """

    def get_jpeg(self) -> bytes | None:  # pragma: no cover - protocol
        ...


class FrameSourceUnavailableError(RuntimeError):
    """Named failure: no frame source available (``frame_source_unavailable``)."""


class SdkFrameSource:
    """Wraps a MediaManager ``get_frame_jpeg`` callable (injectable for tests).

    ``get_jpeg()`` returns the JPEG bytes or ``None``. When the wrapped
    callable is absent or raises, surfaces the named failure
    ``frame_source_unavailable`` (no crash, no retry storm).
    """

    def __init__(self, get_frame_jpeg: Callable[[], bytes | None] | None) -> None:
        self._get = get_frame_jpeg

    def get_jpeg(self) -> bytes | None:
        if self._get is None:
            return None
        try:
            return self._get()
        except Exception:  # never crash the watcher on a flaky camera
            LOG.warning("vision frame source raised; treating as unavailable")
            return None


class VisionWorker:
    """Bounded sampling loop: grab a JPEG, describe it via a VisionClient,
    record the outcome.

    ``sample_hz`` is read from ``PHASE1_VISION_SAMPLE_HZ`` (default 0.2, hard
    clamp <= 1.0). Observations live in a capped deque; :meth:`snapshot()` is
    thread-safe for the /phase1/status route; :meth:`stop()` is bounded.
    """

    def __init__(
        self,
        frame_source: FrameSource,
        client: Any,
        sample_hz: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_observations: int = MAX_OBSERVATIONS,
    ) -> None:
        self._frame_source = frame_source
        self._client = client
        self._clock = clock
        self._max_observations = max_observations
        if sample_hz is None:
            sample_hz = self._env_sample_hz()
        self._sample_hz = self._clamp_hz(sample_hz)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._observations: Deque[dict[str, Any]] = deque(maxlen=max_observations)
        self._last_outcome: str | None = None
        self._last_failure: str | None = None
        self._last_text: str | None = None
        self._counts = {"ok": 0, "failure": 0, "frame_source_unavailable": 0}

    # -- env / hz -----------------------------------------------------------

    @staticmethod
    def _env_sample_hz() -> float:
        try:
            return float(os.environ.get("PHASE1_VISION_SAMPLE_HZ", DEFAULT_SAMPLE_HZ))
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
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="vision-worker", daemon=True)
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
        """Sample one frame and record one observation (never raises out)."""
        jpeg = self._frame_source.get_jpeg()
        if jpeg is None:
            self._record("frame_source_unavailable", None, None)
            return
        try:
            outcome = self._client.describe_image(jpeg)
        except Exception as exc:  # typed failure from the client -> recorded
            self._record("failure", None, None, failure_name=type(exc).__name__)
            return
        self._record("ok", outcome.get("text", ""), outcome.get("usage"))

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
        text: str | None,
        usage: Any,
        failure_name: str | None = None,
    ) -> None:
        with self._lock:
            entry = {
                "ts": self._clock(),
                "outcome": outcome_name,
                "text": (text or "")[:TEXT_MAX],
                "usage": usage,
            }
            self._observations.append(entry)
            self._last_outcome = outcome_name
            if outcome_name == "frame_source_unavailable":
                self._counts["frame_source_unavailable"] += 1
                self._last_failure = "frame_source_unavailable"
            elif outcome_name == "failure":
                self._counts["failure"] += 1
                self._last_failure = failure_name or "failure"
            else:
                self._counts["ok"] += 1
                # A success clears any stale failure name (last_failure now
                # reflects only the current state, not history) and records
                # the latest description so the status surface can show what
                # the robot last saw, not just outcome counts. last_text is
                # the last *successful* description; it persists across later
                # failures (last_outcome disambiguates freshness).
                self._last_failure = None
                self._last_text = (text or "")[:TEXT_MAX]

    # -- status -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_outcome": self._last_outcome,
                "last_failure": self._last_failure,
                "last_text": self._last_text,
                "observations_count": len(self._observations),
                "observations": list(self._observations),
                "counts": dict(self._counts),
                "sample_hz": self._sample_hz,
            }

    def __enter__(self) -> "VisionWorker":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


__all__ = [
    "DEFAULT_SAMPLE_HZ",
    "MAX_SAMPLE_HZ",
    "FrameSource",
    "FrameSourceUnavailableError",
    "SdkFrameSource",
    "VisionWorker",
]
