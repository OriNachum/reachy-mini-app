"""Tests for the presence-handoff orchestrator (deploy/).

These cover the SAFETY-CRITICAL ordering and the fail-safe paths only —
the tests never touch a robot: every remote action goes through an
injected runner (DryRunRunner / a failing fake), so nothing executes.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))

import handoff_orchestrate as ho  # noqa: E402

# Config-only physical host (operator directive 2026-12-28): the
# orchestrator carries no built-in default, so the physical-path tests
# supply the host via config (env). The placeholder is deliberately NOT
# an IP or URL literal (keeps the security scan clean); dry-run never
# dials it, so its value is irrelevant to the assertions below.
os.environ.setdefault("REACHY_HANDOFF_PHYSICAL_HOST", "handoff-test.local")


def _args(target: str = "physical", **kw):
    argv = ["--target", target, "--dry-run"]
    for k, v in kw.items():
        argv += [f"--{k.replace('_', '-')}", str(v)]
    return ho.parse_args(argv)


class _FailingRunner:
    """Every remote call fails — the heartbeat must trip."""

    def ssh(self, command, timeout=15.0, stdin_text=None):
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom")

    def local(self, command, env=None, timeout=60.0):
        return subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="boom")


def test_sigterm_maps_to_restore_path():
    # §10 entry 64 follow-up: a background-launched orchestrator cannot be
    # SIGINTed (POSIX sets SIG_IGN for background jobs in a no-job-control
    # shell), so SIGTERM must reuse the interrupt -> guaranteed-restore path.
    old = signal.getsignal(signal.SIGTERM)
    try:
        ho._install_signal_handlers()
        assert signal.getsignal(signal.SIGTERM) is ho._sigterm_handler
        raised = False
        try:
            ho._sigterm_handler(signal.SIGTERM, None)
        except KeyboardInterrupt:
            raised = True
        assert raised, "SIGTERM handler must raise KeyboardInterrupt (the restore trigger)"
    finally:
        signal.signal(signal.SIGTERM, old)


def test_restore_ignores_sigterm_midflight():
    # The guaranteed restore path must not be interruptible by a second SIGTERM
    # (the droop lesson: restore completes). Default _State => _restore is a
    # remote no-op; we only assert the SIGTERM disposition it installs.
    old = signal.getsignal(signal.SIGTERM)
    try:
        ho._restore(_args("physical"), ho.DryRunRunner(), ho._State())
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, old)


def test_guard_script_restores_engine_and_watches_lease():
    script = ho.GUARD_SCRIPT.read_text()
    # The guard's ONLY state-changing action is starting the engine.
    assert "systemctl --user start reachy-runtime.service" in script
    assert "systemctl --user stop" not in script  # never stops anything
    # It watches lease mtime against the stale threshold.
    assert "stat -c %Y" in script
    assert "STALE_AFTER" in script
    # Syntax check.
    res = subprocess.run(["bash", "-n", str(ho.GUARD_SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_dry_run_physical_orders_lease_before_stop_and_restores():
    runner = ho.DryRunRunner()
    rc = ho.orchestrate(_args("physical"), runner)
    assert rc == 0
    joined = "\n".join(runner.actions)

    i_lease = next(i for i, a in enumerate(runner.actions) if "handoff-lease" in a and "mkdir" in a)
    i_guard_up = next(
        i for i, a in enumerate(runner.actions) if "systemd-run" in a and ho.GUARD_UNIT in a
    )
    i_stop = next(i for i, a in enumerate(runner.actions) if f"stop {ho.ENGINE_UNIT}" in a)
    i_restore = next(i for i, a in enumerate(runner.actions) if f"start {ho.ENGINE_UNIT}" in a)
    # NB: search AFTER the restore — the guard reset in start_guard also
    # contains "stop reachy-handoff-guard".
    i_guard_down = next(
        i for i, a in enumerate(runner.actions) if i > i_restore and f"stop {ho.GUARD_UNIT}" in a
    )
    i_lease_gone = next(
        i
        for i, a in enumerate(runner.actions)
        if i > i_restore and "rm -f" in a and "handoff-lease" in a
    )

    # The droop-lesson ordering: lease + guard BEFORE the engine is
    # stopped; restore AFTER; cleanup last.
    assert i_lease < i_guard_up < i_stop < i_restore
    assert i_restore < i_guard_down
    assert i_guard_down < i_lease_gone
    assert "reachy-runtime.service" in joined


def test_heartbeat_trips_on_consecutive_failures():
    hb = ho.Heartbeat(_FailingRunner(), interval_s=0.05, failure_limit=3)
    hb.start()
    hb.tripped.wait(timeout=5.0)
    hb.halt()
    assert hb.tripped.is_set()
    assert hb.failures >= 3


def test_sim_mode_touches_nothing_remote():
    runner = ho.DryRunRunner()
    rc = ho.orchestrate(_args("sim"), runner)
    assert rc == 0
    assert not any(a.startswith("ssh:") for a in runner.actions), runner.actions
