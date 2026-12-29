"""Tests for the CM4 boot torque enabler (deploy/).

The enabler is the migration's (D-M1) boot droop backstop: a oneshot that
enables torque at boot so the head does not droop once the CLI engine is
retired. These tests are HERMETIC — no robot, no daemon, no motion, no
network. They check the script's *content* for the safety invariant
(torque-only, never wake/motion) and its syntax, plus the unit's required
directives. Live behaviour is validated on the CM4 at install (gated), not
here.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

_DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
_SCRIPT = _DEPLOY / "cm4_boot_torque.sh"
_UNIT = _DEPLOY / "reachy-boot-torque.service"


def _executable_lines(text: str) -> str:
    """Return the script's content with full-line comments stripped.

    The header/comments *mention* ``wake_up`` to explain why it is excluded;
    we inspect only executable content so those mentions do not trip the
    safety assertions below.
    """
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_script_exists_and_is_valid_bash():
    assert _SCRIPT.is_file(), "deploy/cm4_boot_torque.sh must exist"
    # Syntax-only check (bash -n never executes the script).
    subprocess.run(["bash", "-n", str(_SCRIPT)], check=True)


def test_script_is_torque_only_and_never_wakes_or_moves():
    code = _executable_lines(_SCRIPT.read_text())
    # The wake/motion surfaces must NEVER appear in executable code:
    #   - the daemon's wake endpoint,
    #   - the SDK's wake method,
    #   - any /api/move/ motion endpoint at all.
    assert "/api/move/play/wake_up" not in code
    assert ".wake_up(" not in code
    assert "/api/move/" not in code
    # What it DOES do: enable torque via the daemon's motor-mode endpoint.
    # POST set_mode/enabled == the SDK's enable_motors(): both reach
    # backend.set_motor_control_mode(Enabled) (daemon/commands.py +
    # routers/motors.py). It sets the motor control mode (position hold); it
    # plays no motion.
    assert "/api/motors/set_mode/enabled" in code


def test_script_does_not_depend_on_the_sdk_media_stack():
    # The SDK's ReachyMini() constructor eagerly builds a WebRTC pipeline that
    # needs the `webrtcsrc` GStreamer Rust element — NOT installed on the CM4
    # (measured 2026-12-29), so the SDK path cannot connect there. The enabler
    # torques via the daemon HTTP API instead and must not import the SDK.
    code = _executable_lines(_SCRIPT.read_text())
    assert "ReachyMini" not in code
    assert "reachy_mini" not in code


def test_unit_is_a_boot_oneshot_running_as_pollen():
    text = _UNIT.read_text()
    assert "Type=oneshot" in text
    assert "User=pollen" in text
    assert "WantedBy=multi-user.target" in text
    assert "ExecStart=/usr/local/bin/reachy-boot-torque.sh" in text
    # The unit itself must not reference wake/motion either.
    assert "wake" not in text.lower()
    assert "/api/move/" not in text
