"""MotionExecutor: predefined move vocabulary over the daemon's HTTP motion
contract, plus an idle "constant moving" loop.

Daemon HTTP only, and only these calls:
  GET  /api/state/present_head_pose  (read present pose)
  POST /api/move/goto                (bounded leg, minjerk)
  GET  /api/move/running             (poll until idle)
  POST /api/move/stop                (abort on timeout)

It must NEVER call /api/motors/set_mode or any disable/torque-release path:
the daemon owns torque and the app never requests a mode change.

Default-off feature PHASE1_FEATURE_REACTION gates construction in main.py;
this module itself has no feature toggle (it is constructed only when the
feature is on).
"""

from __future__ import annotations

import logging
import math
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Protocol

log = logging.getLogger(__name__)

#: Daemon HTTP endpoints this module may call. Anything else (notably
#: /api/motors/set_mode) is a source-invariant violation.
DAEMON_GET_POSE = "/api/state/present_head_pose"
DAEMON_GOTO = "/api/move/goto"
DAEMON_RUNNING = "/api/move/running"
DAEMON_STOP = "/api/move/stop"

#: Hard clamp on every move-leg delta component (degrees). A requested delta
#: beyond this is clamped, never sent. Every vocabulary entry is <= this.
CLAMP_DEG = 10.0

#: Default seconds per goto leg (reaction and idle legs).
DEFAULT_LEG_DURATION_S = 1.7
#: Idle leg duration (seconds) for the constant-moving oscillation.
DEFAULT_IDLE_LEG_DURATION_S = 8.0
#: Poll bound above the leg duration before a goto is declared timed out.
DEFAULT_POLL_EXTRA_S = 5.0
#: Idle poll interval between /api/move/running checks.
DEFAULT_IDLE_POLL_INTERVAL_S = 0.2
#: Idle oscillation amplitude (degrees) about the captured base pose.
DEFAULT_IDLE_AMPLITUDE_DEG = 3.0

MOVE_NONE = "none"
MOVE_NOD = "nod"
MOVE_SHAKE = "shake"
MOVE_TILT_LEFT = "tilt_left"
MOVE_TILT_RIGHT = "tilt_right"

#: Predefined move vocabulary: name -> pose delta in DEGREES
#: (roll/pitch/yaw; x/y/z unused). Every single goto leg is <= CLAMP_DEG;
#: the executor hard-clamps anything larger before it reaches the daemon.
MOVE_VOCABULARY: dict[str, dict[str, float]] = {
    MOVE_NONE: {},
    MOVE_NOD: {"pitch": -8.0},
    MOVE_SHAKE: {"yaw": 8.0},
    MOVE_TILT_LEFT: {"roll": 8.0},
    MOVE_TILT_RIGHT: {"roll": -8.0},
}

_POSE_KEYS = ("x", "y", "z", "roll", "pitch", "yaw")
_RADIAN_KEYS = ("roll", "pitch", "yaw")


# --------------------------------------------------------------------------
# Named failures (executor_failure vocabulary). Never silent, never retried.
# --------------------------------------------------------------------------

EXECUTOR_UNKNOWN_MOVE = "executor_unknown_move"
EXECUTOR_POSE_READ_FAILED = "executor_pose_read_failed"
EXECUTOR_GOTO_FAILED = "executor_goto_failed"
EXECUTOR_GOTO_TIMEOUT = "executor_goto_timeout"
EXECUTOR_STOP_FAILED = "executor_stop_failed"
EXECUTOR_IDLE_FAILED = "executor_idle_failed"


class MotionError(Exception):
    """Base class for motion-executor failures."""


class MotionTransport(Protocol):
    """Injectable daemon-motion transport (mock in tests; production adapter
    is :class:`DaemonMotionTransport`).

    get_present_pose() -> {x,y,z,roll,pitch,yaw}
    goto(head_pose, duration, interpolation) -> uuid
    is_running() -> bool              (falsy when the daemon is idle)
    stop() -> None
    """

    def get_present_pose(self) -> dict[str, float]:  # pragma: no cover - protocol
        ...

    def goto(
        self, head_pose: dict[str, float], duration: float, interpolation: str
    ) -> str:  # pragma: no cover - protocol
        ...

    def is_running(self) -> bool:  # pragma: no cover - protocol
        ...

    def stop(self) -> None:  # pragma: no cover - protocol
        ...


class DaemonMotionTransport:
    """Production transport over the daemon's HTTP contract (urllib, no SDK).

    ``base_url`` is config-driven (no IP literal here): it comes from the
    session's resolved daemon base URL / PHASE1_ROBOT_DAEMON_URL. The module
    never constructs a URL itself.
    """

    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    def _post_json(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        import json

        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self._base + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(  # nosec B310 - daemon URL is config-driven, no user input
                req, timeout=self._timeout
            ) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:  # pragma: no cover - network
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise MotionError(f"daemon HTTP {exc.code} on {path}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:  # pragma: no cover - network
            raise MotionError(f"daemon HTTP unreachable on {path}: {exc}") from exc
        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise MotionError(f"daemon returned non-JSON on {path}") from exc

    def _get_json(self, path: str) -> Any:
        req = urllib.request.Request(self._base + path, method="GET")
        try:
            with urllib.request.urlopen(  # nosec B310 - daemon URL is config-driven, no user input
                req, timeout=self._timeout
            ) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as exc:  # pragma: no cover - network
            raise MotionError(f"daemon HTTP unreachable on {path}: {exc}") from exc
        import json

        try:
            return json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise MotionError(f"daemon returned non-JSON on {path}") from exc

    # -- MotionTransport API ------------------------------------------------

    def get_present_pose(self) -> dict[str, float]:
        pose = self._get_json(DAEMON_GET_POSE)
        if not isinstance(pose, dict):
            raise MotionError("present_head_pose is not an object")
        return {k: float(pose[k]) for k in _POSE_KEYS if k in pose}

    def goto(self, head_pose: dict[str, float], duration: float, interpolation: str) -> str:
        reply = self._post_json(
            DAEMON_GOTO,
            {"head_pose": head_pose, "duration": float(duration), "interpolation": interpolation},
        )
        uuid = reply.get("uuid")
        if not uuid:
            raise MotionError(f"goto returned no uuid: {reply!r}")
        return str(uuid)

    def is_running(self) -> bool:
        running = self._get_json(DAEMON_RUNNING)
        return bool(running)

    def stop(self) -> None:
        self._post_json(DAEMON_STOP, {})  # pragma: no cover - network


def _clamp_deg(value: float, limit: float = CLAMP_DEG) -> float:
    return max(-limit, min(limit, float(value)))


def _clamp_delta(delta: Mapping[str, float], limit: float = CLAMP_DEG) -> dict[str, float]:
    return {k: _clamp_deg(v, limit) for k, v in delta.items()}


def _pose_from_dict(pose: Mapping[str, float]) -> dict[str, float]:
    return {k: float(pose.get(k, 0.0)) for k in _POSE_KEYS}


# --------------------------------------------------------------------------
# Executor
# --------------------------------------------------------------------------


class MotionExecutor:
    """Executes predefined moves and the idle constant-moving loop.

    ``execute(name)`` reads the present pose, clamps the vocabulary delta,
    POSTs a goto, polls /api/move/running until idle (bounded by duration +
    POLL_EXTRA, else abort + named timeout), then performs the return leg
    (reverse delta, same duration). Returns an outcome name: "ok" or a named
    :data:`EXECUTOR_*` failure.

    The idle loop ("constant moving") oscillates yaw +/- IDLE_AMPLITUDE_DEG
    about a captured base pose via goto while the feature is enabled. It is
    paused during reply playback / reaction moves and resumed after. On any
    failure it records a named failure and STOPS (fail-safe: no motion on
    error, ever).
    """

    def __init__(
        self,
        transport: MotionTransport,
        vocab: Mapping[str, Mapping[str, float]] | None = None,
        clamp_deg: float = CLAMP_DEG,
        leg_duration_s: float = DEFAULT_LEG_DURATION_S,
        poll_extra_s: float = DEFAULT_POLL_EXTRA_S,
        poll_interval_s: float = DEFAULT_IDLE_POLL_INTERVAL_S,
        idle_leg_duration_s: float = DEFAULT_IDLE_LEG_DURATION_S,
        idle_amplitude_deg: float = DEFAULT_IDLE_AMPLITUDE_DEG,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.transport = transport
        self._vocab = dict(vocab) if vocab is not None else dict(MOVE_VOCABULARY)
        self._clamp_deg = float(clamp_deg)
        self._leg_duration_s = float(leg_duration_s)
        self._poll_extra_s = float(poll_extra_s)
        self._poll_interval_s = float(poll_interval_s)
        self._idle_leg_duration_s = float(idle_leg_duration_s)
        self._idle_amplitude_deg = float(idle_amplitude_deg)
        self._clock = clock
        self._sleep = sleep

        self._stop_idle = threading.Event()
        self._pause_idle = threading.Event()  # set => idle paused (status flag)
        self._idle_go = threading.Event()  # set => idle loop may proceed
        self._idle_thread: threading.Thread | None = None
        self._idle_lock = threading.Lock()

        self.failures: list[dict[str, Any]] = []
        self.last_move: str | None = None
        self.last_outcome: str | None = None
        self.last_goto_payload: dict[str, Any] | None = None
        self.last_goto_uuid: str | None = None
        self.idle_running = False

    # -- recording ----------------------------------------------------------

    def _record(self, name: str, detail: str = "") -> None:
        entry = {
            "name": name,
            "detail": detail,
            "at_monotonic": self._clock(),
        }
        self.failures.append(entry)
        self.last_outcome = name
        log.warning("motion executor named failure: %s %s", name, detail)

    # -- low-level leg: absolute target -> goto -> poll ---------------------

    def _goto_abs(self, target: dict[str, float], duration_s: float) -> str:
        """POST one goto and poll until idle. Returns 'ok' or a named failure."""
        try:
            self.last_goto_uuid = self.transport.goto(target, duration_s, "minjerk")
        except Exception as exc:  # transport/network failure is a named failure
            self._record(EXECUTOR_GOTO_FAILED, f"goto failed: {exc}")
            return EXECUTOR_GOTO_FAILED
        self.last_goto_payload = {"head_pose": dict(target), "duration": duration_s}
        deadline = self._clock() + duration_s + self._poll_extra_s
        while self._clock() < deadline:
            try:
                running = self.transport.is_running()
            except Exception as exc:
                self._record(EXECUTOR_GOTO_FAILED, f"poll failed: {exc}")
                return EXECUTOR_GOTO_FAILED
            if not running:
                self.last_outcome = "ok"
                return "ok"
            self._sleep(self._poll_interval_s)
        # Bounded poll elapsed without idle: abort + named timeout.
        try:
            self.transport.stop()
        except Exception as exc:
            self._record(EXECUTOR_STOP_FAILED, f"stop failed: {exc}")
        self._record(
            EXECUTOR_GOTO_TIMEOUT, f"leg did not idle within {duration_s + self._poll_extra_s}s"
        )
        return EXECUTOR_GOTO_TIMEOUT

    def _goto_delta(self, delta_deg: Mapping[str, float], duration_s: float) -> str:
        """Read present pose, apply clamped delta (radians for angles), goto."""
        try:
            pose = self.transport.get_present_pose()
        except Exception as exc:
            self._record(EXECUTOR_POSE_READ_FAILED, f"present pose read failed: {exc}")
            return EXECUTOR_POSE_READ_FAILED
        target = _pose_from_dict(pose)
        for key, value in delta_deg.items():
            if key in _RADIAN_KEYS:
                target[key] = float(pose.get(key, 0.0)) + math.radians(
                    _clamp_deg(value, self._clamp_deg)
                )
            else:
                target[key] = float(pose.get(key, 0.0)) + float(value)
        return self._goto_abs(target, duration_s)

    # -- public: reaction move (outbound leg + return leg) ------------------

    def execute(self, name: str) -> str:
        """Execute one predefined reaction move: outbound leg, then the return
        leg (reverse delta, same duration) back to the pre-move pose.

        Returns an outcome name ("ok" or a named EXECUTOR_* failure). The
        outbound move is recorded as ``last_move``. A failure on either leg
        halts there (no further motion for this call).
        """
        delta = self._vocab.get(name)
        if delta is None:
            self.last_move = None
            self._record(EXECUTOR_UNKNOWN_MOVE, f"no such move: {name!r}")
            return EXECUTOR_UNKNOWN_MOVE
        clamped = _clamp_delta(delta, self._clamp_deg)
        # ``none`` (empty delta) is a deliberate no-op: no motion commanded.
        if not clamped:
            self.last_move = name
            self.last_outcome = "ok"
            return "ok"
        self.last_move = name
        self.last_outcome = None

        outcome = self._goto_delta(clamped, self._leg_duration_s)
        if outcome != "ok":
            return outcome

        reverse = {k: -v for k, v in clamped.items()}
        return self._goto_delta(reverse, self._leg_duration_s)

    # -- idle "constant moving" loop ----------------------------------------

    def start_idle(self) -> None:
        """Start the idle constant-moving thread (no-op if already running)."""
        with self._idle_lock:
            if self._idle_thread is not None:
                return
            self._stop_idle.clear()
            self._pause_idle.clear()  # not paused
            self._idle_go.set()  # loop may proceed
            self.idle_running = True
            self._idle_thread = threading.Thread(
                target=self._run_idle, name="motion-idle", daemon=True
            )
            self._idle_thread.start()

    def stop_idle(self, timeout: float = 5.0) -> None:
        """Bounded stop of the idle loop (signals stop + join)."""
        with self._idle_lock:
            self._stop_idle.set()
            self._idle_go.set()  # unblock a paused loop so it can see stop
            thread = self._idle_thread
            self._idle_thread = None
            self.idle_running = False
        if thread is not None:
            thread.join(timeout=timeout)

    def pause_idle(self) -> None:
        """Pause the idle loop (reply playback / reaction move in progress)."""
        self._pause_idle.set()
        self._idle_go.clear()  # loop blocks at the next iteration boundary

    def resume_idle(self) -> None:
        """Resume the idle loop after playback / reaction move."""
        self._pause_idle.clear()
        self._idle_go.set()

    def _run_idle(self) -> None:
        """Idle loop: oscillate yaw +/- IDLE_AMPLITUDE_DEG about a captured
        base pose. Any failure halts the loop (fail-safe)."""
        base: dict[str, float] | None = None
        sign = 1.0
        while not self._stop_idle.is_set():
            self._idle_go.wait()  # blocks while paused; proceeds when resumed
            if self._stop_idle.is_set():
                break
            if base is None:
                try:
                    base = self.transport.get_present_pose()
                except Exception as exc:
                    self._record(EXECUTOR_IDLE_FAILED, f"idle pose read failed: {exc}")
                    return  # loop stops: no motion on error
            target = _pose_from_dict(base)
            target["yaw"] = float(base.get("yaw", 0.0)) + math.radians(
                sign * self._idle_amplitude_deg
            )
            outcome = self._goto_abs(target, self._idle_leg_duration_s)
            if outcome != "ok":
                # A leg failed (already recorded specifically); halt the loop.
                self._record(EXECUTOR_IDLE_FAILED, f"idle leg halted: {outcome}")
                return  # loop stops: fail-safe, no motion on error
            sign = -sign
            # Yield between legs (bounds the loop when legs complete instantly).
            self._sleep(self._poll_interval_s)
        self.idle_running = False

    # -- status -------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        with self._idle_lock:
            return {
                "last_move": self.last_move,
                "last_outcome": self.last_outcome,
                "failures": list(self.failures),
                "failure_count": len(self.failures),
                "idle_running": self.idle_running and self._idle_thread is not None,
                "idle_paused": self._pause_idle.is_set(),
                "last_goto_payload": self.last_goto_payload,
                "last_goto_uuid": self.last_goto_uuid,
            }


__all__ = [
    "CLAMP_DEG",
    "DAEMON_GET_POSE",
    "DAEMON_GOTO",
    "DAEMON_RUNNING",
    "DAEMON_STOP",
    "DEFAULT_IDLE_AMPLITUDE_DEG",
    "DEFAULT_IDLE_LEG_DURATION_S",
    "DEFAULT_LEG_DURATION_S",
    "DEFAULT_POLL_EXTRA_S",
    "EXECUTOR_GOTO_FAILED",
    "EXECUTOR_GOTO_TIMEOUT",
    "EXECUTOR_IDLE_FAILED",
    "EXECUTOR_POSE_READ_FAILED",
    "EXECUTOR_STOP_FAILED",
    "EXECUTOR_UNKNOWN_MOVE",
    "MOVE_NONE",
    "MOVE_NOD",
    "MOVE_SHAKE",
    "MOVE_TILT_LEFT",
    "MOVE_TILT_RIGHT",
    "MOVE_VOCABULARY",
    "DaemonMotionTransport",
    "MotionError",
    "MotionExecutor",
    "MotionTransport",
    "_clamp_delta",
]
