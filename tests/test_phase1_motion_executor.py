"""Phase-1 reaction wave: MotionExecutor unit tests.

MOCKS ONLY: every daemon call goes through an injectable MotionTransport;
zero sockets, zero HTTP, zero robot. Covers the required API surface:
happy path (read -> goto -> poll -> return leg, call order), the hard
<= 10 deg clamp over the whole vocabulary (incl. oversized requested deltas),
the forbidden-call source invariant (no set_mode/disable/release surface),
goto timeout -> named failure + stop(), unknown move, and the idle
constant-moving loop (start/stop, failure halt -> no motion on error).
"""

from __future__ import annotations

import inspect
import math
import unittest

from reachy_mini_app.phase1.motion.executor import (
    CLAMP_DEG,
    DAEMON_GOTO,
    DAEMON_GET_POSE,
    DAEMON_RUNNING,
    DAEMON_STOP,
    EXECUTOR_GOTO_FAILED,
    EXECUTOR_GOTO_TIMEOUT,
    EXECUTOR_IDLE_FAILED,
    EXECUTOR_UNKNOWN_MOVE,
    MOVE_NONE,
    MOVE_NOD,
    MOVE_SHAKE,
    MOVE_TILT_LEFT,
    MOVE_TILT_RIGHT,
    MOVE_VOCABULARY,
    MotionExecutor,
)


class SteppableClock:
    """A clock the test drives; ``sleep`` advances it so poll loops run
    instantly instead of waiting real time."""

    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class FakeTransport:
    """Injectable MotionTransport stand-in.

    Applies each goto's head_pose to its stored pose (so the return leg reads
    the moved pose) and scripts /api/move/running responses. ``running`` may
    be a list of booleans (popped in order, then False/idle once exhausted)
    or a plain bool (returned every time, e.g. True = never idle -> timeout).
    ``goto_event`` is set on every goto so tests can synchronize the idle thread.
    """

    def __init__(
        self,
        pose: dict[str, float] | None = None,
        running: list[bool] | bool | None = None,
        goto_raises: Exception | None = None,
        pose_raises: Exception | None = None,
        running_raises: Exception | None = None,
    ) -> None:
        import threading

        self.pose = dict(pose) if pose is not None else {
            "x": 0.0, "y": 0.0, "z": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0,
        }
        self._running = running if running is not None else [False]
        self.goto_calls: list[dict[str, object]] = []
        self.stop_calls = 0
        self.get_present_pose_calls = 0
        self.is_running_calls = 0
        self.goto_raises = goto_raises
        self.pose_raises = pose_raises
        self.running_raises = running_raises
        self.last_uuid = "uuid-1"
        self.goto_event = threading.Event()

    # -- MotionTransport API ----------------------------------------------

    def get_present_pose(self) -> dict[str, float]:
        self.get_present_pose_calls += 1
        if self.pose_raises is not None:
            raise self.pose_raises
        return dict(self.pose)

    def goto(self, head_pose, duration, interpolation):
        self.goto_calls.append(
            {"head_pose": dict(head_pose), "duration": duration, "interpolation": interpolation}
        )
        self.goto_event.set()
        if self.goto_raises is not None:
            raise self.goto_raises
        # Apply the target as the new present pose (realistic daemon behaviour).
        self.pose = dict(head_pose)
        self.last_uuid += "-next"
        return self.last_uuid

    def is_running(self) -> bool:
        self.is_running_calls += 1
        if self.running_raises is not None:
            raise self.running_raises
        if isinstance(self._running, list):
            if not self._running:
                return False
            return self._running.pop(0)
        return bool(self._running)

    def stop(self) -> None:
        self.stop_calls += 1


def make_executor(
    transport: FakeTransport | None = None,
    clock: SteppableClock | None = None,
    **over,
) -> tuple[MotionExecutor, FakeTransport, SteppableClock]:
    transport = transport or FakeTransport()
    clock = clock or SteppableClock()
    # sleep advances the clock so bounded poll loops terminate instantly.
    kw = dict(transport=transport, clock=clock, sleep=clock.advance)
    kw.update(over)
    return MotionExecutor(**kw), transport, clock


# --------------------------------------------------------------------------
# 1. Happy path: read -> goto -> poll -> return leg, call order
# --------------------------------------------------------------------------


class TestHappyPath(unittest.TestCase):
    def test_nod_executes_outbound_and_return_leg_in_order(self):
        transport = FakeTransport(running=[True, False, True, False])
        executor, transport, clock = make_executor(transport)
        outcome = executor.execute(MOVE_NOD)
        self.assertEqual(outcome, "ok")
        self.assertEqual(executor.last_move, MOVE_NOD)
        # Two legs: outbound (pitch -8 deg) + return (pitch +8 deg).
        self.assertEqual(len(transport.goto_calls), 2)
        outbound, ret = transport.goto_calls
        self.assertAlmostEqual(
            outbound["head_pose"]["pitch"], math.radians(-8.0), places=6
        )
        self.assertAlmostEqual(outbound["head_pose"]["yaw"], 0.0, places=6)
        # Return leg brings the head back to the pre-move pose (pitch 0).
        self.assertAlmostEqual(ret["head_pose"]["pitch"], 0.0, places=6)
        self.assertEqual(outbound["interpolation"], "minjerk")
        self.assertEqual(outbound["duration"], executor._leg_duration_s)
        # Call order: pose -> goto(outbound) -> poll -> pose -> goto(return) -> poll.
        self.assertEqual(transport.get_present_pose_calls, 2)
        self.assertEqual(transport.is_running_calls, 4)
        self.assertEqual(executor.last_outcome, "ok")
        self.assertEqual(executor.failures, [])

    def test_shake_and_tilts_are_single_bounded_legs(self):
        for name, axis in ((MOVE_SHAKE, "yaw"), (MOVE_TILT_LEFT, "roll"), (MOVE_TILT_RIGHT, "roll")):
            with self.subTest(move=name):
                transport = FakeTransport(running=[True, False, True, False])
                executor, transport, _ = make_executor(transport)
                self.assertEqual(executor.execute(name), "ok")
                outbound = transport.goto_calls[0]
                expected = {"yaw": 8.0, "roll": 8.0}.get(axis, -8.0)
                sign = 1.0 if name in (MOVE_SHAKE, MOVE_TILT_LEFT) else -1.0
                self.assertAlmostEqual(
                    outbound["head_pose"][axis], math.radians(sign * 8.0), places=6
                )
                # Return leg brings it back to 0.
                self.assertAlmostEqual(transport.goto_calls[1]["head_pose"][axis], 0.0, places=6)

    def test_none_is_a_noop_move(self):
        transport = FakeTransport()
        executor, transport, _ = make_executor(transport)
        self.assertEqual(executor.execute(MOVE_NONE), "ok")
        self.assertEqual(transport.goto_calls, [])  # no motion commanded
        self.assertEqual(executor.last_move, MOVE_NONE)
        self.assertEqual(executor.last_outcome, "ok")


# --------------------------------------------------------------------------
# 2. Clamp table over the whole vocabulary (<= 10 deg per leg)
# --------------------------------------------------------------------------


class TestClamp(unittest.TestCase):
    def test_every_vocabulary_delta_is_bounded_by_clamp(self):
        for name, delta in MOVE_VOCABULARY.items():
            for axis, deg in delta.items():
                self.assertLessEqual(abs(deg), CLAMP_DEG, f"{name}.{axis} = {deg}")

    def test_oversized_requested_delta_is_clamped_not_sent(self):
        # A requested 25 deg pitch and -30 deg yaw must be clamped to +/- 10
        # before reaching the goto payload.
        transport = FakeTransport(running=[True, False, True, False])
        executor, transport, _ = make_executor(
            transport,
            vocab={"weird": {"pitch": 25.0, "yaw": -30.0}},
        )
        self.assertEqual(executor.execute("weird"), "ok")
        outbound = transport.goto_calls[0]
        self.assertAlmostEqual(outbound["head_pose"]["pitch"], math.radians(10.0), places=6)
        self.assertAlmostEqual(outbound["head_pose"]["yaw"], math.radians(-10.0), places=6)
        ret = transport.goto_calls[1]
        self.assertAlmostEqual(ret["head_pose"]["pitch"], 0.0, places=6)
        self.assertAlmostEqual(ret["head_pose"]["yaw"], 0.0, places=6)

    def test_clamp_applies_to_negative_overshoot(self):
        transport = FakeTransport(running=[True, False, True, False])
        executor, transport, _ = make_executor(
            transport, vocab={"deep": {"pitch": -20.0}}
        )
        self.assertEqual(executor.execute("deep"), "ok")
        self.assertAlmostEqual(
            transport.goto_calls[0]["head_pose"]["pitch"], math.radians(-10.0), places=6
        )


# --------------------------------------------------------------------------
# 3. Forbidden-call source invariant (no set_mode / disable / release surface)
# --------------------------------------------------------------------------


class TestSourceInvariant(unittest.TestCase):
    def test_executor_never_calls_torque_release_or_mode_change(self):
        """Mirror the audio lane's import invariant: scan the executor source
        (outside docstrings/comments) for any forbidden motion/torque surface;
        the four allowed daemon endpoints must be the only ones present."""
        import reachy_mini_app.phase1.motion.executor as ex_mod

        source = inspect.getsource(ex_mod)
        forbidden = ("set_mode", "disable_motors", "release_torque", "set_torque",
                     "/api/motors/", "disable_motors")
        in_docstring = False
        for raw in source.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            # Track docstring blocks so the design commentary (which names the
            # forbidden endpoints) is not flagged as a violation.
            if '"""' in stripped or "'''" in stripped:
                in_docstring = not in_docstring
                continue
            if in_docstring:
                continue
            code = raw.split("#", 1)[0].strip()
            if not code:
                continue
            for token in forbidden:
                self.assertNotIn(token, code, f"forbidden surface in code: {token!r} in {code!r}")
        # Import lines: no daemon-control / motion SDK surface.
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith(("import ", "from ")):
                for bad in ("reachy_mini.daemon", "reachy_mini.motion", "daemon_control",
                            "set_mode", "disable_motors"):
                    self.assertNotIn(bad, stripped)
        # The only /api/ motion endpoints used are the four allowed ones.
        for endpoint in (DAEMON_GET_POSE, DAEMON_GOTO, DAEMON_RUNNING, DAEMON_STOP):
            self.assertIn(endpoint, source)


# --------------------------------------------------------------------------
# 4. Goto timeout -> named failure + stop() (and no further motion)
# --------------------------------------------------------------------------


class TestTimeout(unittest.TestCase):
    def test_goto_timeout_is_named_failure_and_aborts(self):
        # is_running always True (never idle): the bounded poll elapses ->
        # timeout + stop() + named failure.
        transport = FakeTransport(running=True)
        clock = SteppableClock()
        executor, transport, clock = make_executor(
            transport, clock=clock,
            leg_duration_s=0.1, poll_extra_s=0.2, poll_interval_s=0.05,
        )
        outcome = executor.execute(MOVE_NOD)
        self.assertEqual(outcome, EXECUTOR_GOTO_TIMEOUT)
        self.assertEqual(transport.stop_calls, 1)
        names = [f["name"] for f in executor.failures]
        self.assertIn(EXECUTOR_GOTO_TIMEOUT, names)
        self.assertEqual(executor.last_outcome, EXECUTOR_GOTO_TIMEOUT)

    def test_pose_read_failure_is_named_and_halts(self):
        from reachy_mini_app.phase1.motion.executor import EXECUTOR_POSE_READ_FAILED

        transport = FakeTransport(pose_raises=OSError("daemon down"))
        executor, transport, _ = make_executor(transport)
        self.assertEqual(executor.execute(MOVE_NOD), EXECUTOR_POSE_READ_FAILED)
        self.assertEqual(transport.goto_calls, [])
        self.assertEqual(executor.failures[-1]["name"], EXECUTOR_POSE_READ_FAILED)
        self.assertEqual(executor.last_outcome, EXECUTOR_POSE_READ_FAILED)


# --------------------------------------------------------------------------
# 5. Unknown move
# --------------------------------------------------------------------------


class TestUnknownMove(unittest.TestCase):
    def test_unknown_move_is_named_failure_no_motion(self):
        transport = FakeTransport()
        executor, transport, _ = make_executor(transport)
        self.assertEqual(executor.execute("no_such_move"), EXECUTOR_UNKNOWN_MOVE)
        self.assertEqual(transport.goto_calls, [])
        self.assertEqual(executor.failures[-1]["name"], EXECUTOR_UNKNOWN_MOVE)
        self.assertIsNone(executor.last_move)


# --------------------------------------------------------------------------
# 6. Idle constant-moving loop: start/stop, failure halt (no motion on error)
# --------------------------------------------------------------------------


class TestIdleLoop(unittest.TestCase):
    def test_idle_runs_one_leg_and_stops_on_stop_idle(self):
        transport = FakeTransport(running=[False])
        clock = SteppableClock()
        executor, transport, clock = make_executor(
            transport, clock=clock,
            idle_leg_duration_s=0.1, poll_extra_s=0.2, poll_interval_s=0.05,
        )
        executor.start_idle()
        self.assertTrue(executor.idle_running)
        # Wait for the idle thread to actually issue a goto leg (thread-sync).
        self.assertTrue(transport.goto_event.wait(timeout=5.0), "idle leg never ran")
        executor.stop_idle(timeout=5.0)
        self.assertFalse(executor.idle_running)
        self.assertIsNone(executor._idle_thread)
        self.assertGreaterEqual(len(transport.goto_calls), 1)  # the idle leg ran
        self.assertTrue(all(g["interpolation"] == "minjerk" for g in transport.goto_calls))

    def test_idle_failure_haltsthe_loop_no_motion_on_error(self):
        # is_running always True (never idle): the first idle leg times out
        # and the idle loop records a named failure and STOPS (fail-safe).
        transport = FakeTransport(running=True)
        clock = SteppableClock()
        executor, transport, clock = make_executor(
            transport, clock=clock,
            idle_leg_duration_s=0.1, poll_extra_s=0.2, poll_interval_s=0.05,
        )
        executor.start_idle()
        executor.stop_idle(timeout=10.0)
        self.assertFalse(executor.idle_running)
        self.assertIsNone(executor._idle_thread)
        names = [f["name"] for f in executor.failures]
        self.assertIn(EXECUTOR_IDLE_FAILED, names, names)
        self.assertIn(EXECUTOR_GOTO_TIMEOUT, names)

    def test_pause_and_resume_flags(self):
        executor, _, _ = make_executor()
        self.assertFalse(executor._pause_idle.is_set())
        executor.pause_idle()
        self.assertTrue(executor._pause_idle.is_set())
        executor.resume_idle()
        self.assertFalse(executor._pause_idle.is_set())


if __name__ == "__main__":
    unittest.main()
