"""run() motion-posture wiring self-test — the V2 handoff prerequisite (D-B).

Hermetic: NO robot, NO motion, NO network, NO threads, NO live unit.
ReachyMiniApp is instantiated via ``__new__`` (bypassing the SDK __init__'s
localhost probe), ``settings_app`` is a bare FastAPI(), the config/features
resolvers are patched, the robot is a MagicMock, and ``stop_event`` is
pre-set so the tick-loop body never executes. We assert the motion-authority
wiring only:

* ``torque_hold`` ("hold") -> ``enable_motors()`` ONCE, ``set_target()`` NEVER
  (the app holds torque without commanding a trajectory).
* ``demo_motion`` ("demo") -> ``enable_motors()`` ONCE (the trajectory loop is
  unchanged and not exercised here — the loop body is skipped).
* neither ("idle")         -> ``enable_motors()`` NEVER.

``disable_motors()`` is NEVER called by run() on any posture: releasing torque
is the handoff orchestrator's restore step, never this app's exit path.
"""

import threading
import unittest
from unittest import mock

from fastapi import FastAPI

import reachy_mini_app.main as main_mod
from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.features import Features


def _unset_cfg():
    """A phase1 config with everything unset (no spool, no hat, no vision)."""
    return Phase1Config(
        realtime_url=None,
        realtime_api_key=None,
        realtime_api_key_is_set=False,
        app_host=None,
        mic_source="none",
        spool_dir=None,
        hat_dir=None,
    )


def _run_posture(features):
    """Call run() hermetically with the given features; return the robot mock."""
    robot = mock.MagicMock()
    stop_event = threading.Event()
    stop_event.set()  # the tick-loop body never executes
    app = main_mod.ReachyMiniApp.__new__(main_mod.ReachyMiniApp)
    app.settings_app = FastAPI()
    with (
        mock.patch.object(main_mod, "resolve_phase1_config", return_value=_unset_cfg()),
        mock.patch.object(main_mod, "resolve_features", return_value=features),
    ):
        app.run(robot, stop_event)
    return robot


class TestRunMotionPosture(unittest.TestCase):
    def test_torque_hold_enables_motors_once_without_trajectory(self):
        robot = _run_posture(
            Features(
                vision=False,
                lora_adapters=False,
                demo_motion=False,
                torque_hold=True,
            )
        )
        robot.enable_motors.assert_called_once()
        robot.set_target.assert_not_called()
        robot.disable_motors.assert_not_called()

    def test_demo_motion_enables_motors_once(self):
        robot = _run_posture(
            Features(
                vision=False,
                lora_adapters=False,
                demo_motion=True,
                torque_hold=False,
            )
        )
        robot.enable_motors.assert_called_once()
        robot.disable_motors.assert_not_called()

    def test_idle_posture_never_enables_motors(self):
        robot = _run_posture(
            Features(
                vision=False,
                lora_adapters=False,
                demo_motion=False,
                torque_hold=False,
            )
        )
        robot.enable_motors.assert_not_called()
        robot.set_target.assert_not_called()
        robot.disable_motors.assert_not_called()


class TestAppLoggingConfig(unittest.TestCase):
    def test_configure_app_logging_sets_info(self):
        # §10 entry 64 follow-up: the app's INFO records (posture / torque-hold
        # lines) must not be filtered at the logger level — an effective WARNING
        # would drop them. _configure_app_logging sets INFO explicitly.
        import logging

        old = main_mod.LOG.level
        try:
            main_mod._configure_app_logging()
            self.assertEqual(main_mod.LOG.getEffectiveLevel(), logging.INFO)
        finally:
            main_mod.LOG.setLevel(old)


if __name__ == "__main__":
    unittest.main()
