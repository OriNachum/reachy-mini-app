#!/usr/bin/env python3
"""Presence handoff orchestrator (core side) — item 2.

Mechanism (docs/handoff-design.md, rev 2): lease + heartbeat + transient
guard + engine stop/restore.

Safety invariants (the droop lesson, locked):
  * the lease is written BEFORE the engine is ever stopped;
  * the engine is restored on every exit path (finally);
  * if core dies mid-session, the CM4-side transient guard restores the
    engine once the heartbeat lease goes stale;
  * nothing here commands motion. The only state-changing actions are
    stopping/starting ``reachy-runtime.service`` on the CM4, managing the
    transient guard unit, and (sim mode only) a local simulation daemon.

Usage examples::

    # physical robot, operator-started session
    python deploy/handoff_orchestrate.py --target physical

    # MuJoCo sim lane (loopback daemon, no robot involvement)
    python deploy/handoff_orchestrate.py --target sim --manage-sim-daemon

    # see every remote action without executing any
    python deploy/handoff_orchestrate.py --target physical --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = Path(__file__).resolve().parent / "cm4_guard.sh"

# Remote constants (CM4, user pollen). The lease path lives under the
# user's XDG state dir; the guard unit name is fixed for reset logic.
REMOTE_ALIAS = "reachy"
LEASE_REMOTE = "~/.local/state/reachy/handoff-lease"
GUARD_UNIT = "reachy-handoff-guard"
GUARD_TMP = "/tmp/reachy-handoff-guard.sh"
ENGINE_UNIT = "reachy-runtime.service"

PHYSICAL_HOST = "http://192.168.1.162:8000"
SIM_HOST = "http://127.0.0.1:8000"

DEFAULT_HEARTBEAT_S = 60
DEFAULT_STALE_AFTER_S = 180
HEARTBEAT_FAILURE_LIMIT = 3


# --------------------------------------------------------------------------
# runners (injected for tests / dry-run)
# --------------------------------------------------------------------------


class SubprocessRunner:
    """Real runner: ssh to the CM4 (BatchMode) + local commands."""

    def __init__(self, alias: str = REMOTE_ALIAS):
        self.alias = alias

    def ssh(
        self, command: str, timeout: float = 15.0, stdin_text: str | None = None
    ) -> subprocess.CompletedProcess:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", self.alias, command]
        return subprocess.run(
            cmd, input=stdin_text, capture_output=True, text=True, timeout=timeout, check=False
        )

    def local(
        self, command: list[str], env: dict | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=timeout, check=False
        )


class DryRunRunner:
    """Records what would run; everything answers success.

    Simulated state: the engine starts active, goes inactive on a recorded
    stop, active again on restore — so the orchestrator's own
    active/stopped checks behave as they would live.
    """

    def __init__(self) -> None:
        self.actions: list[str] = []
        self.engine_active = True

    def ssh(
        self, command: str, timeout: float = 15.0, stdin_text: str | None = None
    ) -> subprocess.CompletedProcess:
        self.actions.append(f"ssh: {command}")
        if f"stop {ENGINE_UNIT}" in command and "guard" not in command:
            self.engine_active = False
        if f"start {ENGINE_UNIT}" in command:
            self.engine_active = True
        out = "active\n" if self.engine_active else "inactive\n"
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=out, stderr="")

    def local(
        self, command: list[str], env: dict | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess:
        self.actions.append("local: " + shlex.join(command))
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")


# --------------------------------------------------------------------------
# remote steps (each is a pure-ish function of the runner)
# --------------------------------------------------------------------------


def preflight_gate(runner, base_url: str) -> bool:
    """Run the T3 health gate (scripts/unit_health.py) against the target."""
    env = dict(os.environ, REACHY_BASE_URL=base_url)
    res = runner.local(
        [sys.executable, str(REPO_ROOT / "scripts" / "unit_health.py")], env=env, timeout=30.0
    )
    return res.returncode == 0


def write_lease(runner, meta: dict) -> bool:
    payload = json.dumps(meta)
    cmd = (
        f"mkdir -p ~/.local/state/reachy && " f"printf '%s' {shlex.quote(payload)} > {LEASE_REMOTE}"
    )
    return runner.ssh(cmd).returncode == 0


def touch_lease(runner) -> bool:
    return runner.ssh(f"touch {LEASE_REMOTE}").returncode == 0


def remove_lease(runner) -> bool:
    return runner.ssh(f"rm -f {LEASE_REMOTE}").returncode == 0


def upload_guard(runner) -> bool:
    script = GUARD_SCRIPT.read_text()
    cmd = f"cat > {GUARD_TMP} && chmod 700 {GUARD_TMP}"
    return runner.ssh(cmd, stdin_text=script).returncode == 0


def start_guard(runner, stale_after_s: int) -> bool:
    # Reset any orphan from a previous session, then start fresh.
    reset = (
        f"systemctl --user stop {GUARD_UNIT}.service 2>/dev/null; "
        f"systemctl --user reset-failed {GUARD_UNIT}.service "
        f"2>/dev/null; true"
    )
    if runner.ssh(reset).returncode != 0:
        return False
    start = (
        f"systemd-run --user --unit={GUARD_UNIT} -- "
        f"/bin/bash {GUARD_TMP} {LEASE_REMOTE} {stale_after_s}"
    )
    return runner.ssh(start).returncode == 0


def stop_guard(runner) -> bool:
    cmd = f"systemctl --user stop {GUARD_UNIT}.service 2>/dev/null; " f"rm -f {GUARD_TMP}; true"
    return runner.ssh(cmd).returncode == 0


def engine_is_active(runner) -> bool:
    res = runner.ssh(f"systemctl --user is-active {ENGINE_UNIT}")
    # NB: exact match — "inactive" contains the substring "active".
    return res.returncode == 0 and res.stdout.strip() == "active"


def stop_engine(runner) -> bool:
    return runner.ssh(f"systemctl --user stop {ENGINE_UNIT}").returncode == 0


def restore_engine(runner) -> bool:
    return runner.ssh(f"systemctl --user start {ENGINE_UNIT}").returncode == 0


# --------------------------------------------------------------------------
# heartbeat
# --------------------------------------------------------------------------


class Heartbeat(threading.Thread):
    """Touches the lease every interval_s; counts consecutive failures.

    When failures reach the limit, ``tripped`` is set — the main loop then
    kills the runtime child (fail-safe: never two controllers).
    """

    def __init__(self, runner, interval_s: float, failure_limit: int = HEARTBEAT_FAILURE_LIMIT):
        super().__init__(daemon=True)
        self.runner = runner
        self.interval_s = interval_s
        self.failure_limit = failure_limit
        self.failures = 0
        self.tripped = threading.Event()
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.interval_s):
            ok = False
            try:
                ok = touch_lease(self.runner)
            except Exception:
                ok = False
            if ok:
                self.failures = 0
            else:
                self.failures += 1
                if self.failures >= self.failure_limit:
                    self.tripped.set()
                    return

    def halt(self) -> None:
        self._stop.set()


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------


def _launch_runtime(host: str, mic: str | None, dry_run: bool):
    """Start the phase1 runtime as a child process (SessionFlow path)."""
    env = dict(os.environ, REACHY_APP_HOST=host)
    if mic:
        env["PHASE1_MIC_SOURCE"] = mic
    cmd = [sys.executable, "-m", "reachy_mini_app.main"]
    if dry_run:

        class _FakeChild:
            pid = 0
            returncode = 0

            def poll(self):
                return 0

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        return _FakeChild()
    return subprocess.Popen(cmd, cwd=str(REPO_ROOT), env=env)


def _launch_sim_daemon(dry_run: bool):
    binary = shutil.which("reachy-mini-daemon") or str(
        REPO_ROOT / ".venv" / "bin" / "reachy-mini-daemon"
    )
    cmd = [binary, "--sim", "--headless"]
    if dry_run:

        class _FakeDaemon:
            pid = 0

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

        return _FakeDaemon()
    return subprocess.Popen(cmd)


def _port_up(port: int, timeout: float = 1.0) -> bool:
    import socket as _s

    try:
        with _s.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_for_port(port: int, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _port_up(port):
            return True
        time.sleep(0.5)
    return False


def orchestrate(args, runner) -> int:
    """One handoff session. Returns a process exit code."""
    if args.target == "physical":
        host = args.physical_host
    else:
        host = args.sim_host

    def log(msg):
        print(f"[handoff] {msg}", flush=True)

    sim_daemon = None
    engine_stopped = False
    guard_started = False
    lease_written = False
    child = None
    hb = None

    try:
        # sim lane: bring the loopback daemon up BEFORE gating it.
        if args.target == "sim" and args.manage_sim_daemon:
            if args.dry_run or not _port_up(8000):
                sim_daemon = _launch_sim_daemon(args.dry_run)
                log("sim daemon launched")
                if not args.dry_run:
                    _wait_for_port(8000)

        # 0. preflight: gate the target daemon before touching anything.
        if not preflight_gate(runner, host):
            log(f"preflight gate FAILED for {host} — aborting (no state " f"changed)")
            return 1
        log(f"preflight gate OK for {host}")

        if args.target == "physical":
            # 1. lease FIRST (before the engine is ever stopped)
            meta = {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "start": time.time(),
                "target": host,
            }
            if not write_lease(runner, meta):
                log("lease write FAILED — aborting (engine untouched)")
                return 1
            lease_written = True

            # 2. transient guard
            if not upload_guard(runner) or not start_guard(runner, args.stale_after):
                log("guard start FAILED — aborting (engine untouched)")
                return 1
            guard_started = True

            # 3. stop the engine (graceful: SDK cleanup on SIGTERM)
            if not stop_engine(runner):
                log("engine stop FAILED — restoring nothing to restore")
                return 1
            engine_stopped = True
            if engine_is_active(runner):
                log("engine still active after stop — aborting")
                return 1

        # 4. runtime child (SessionFlow path)
        child = _launch_runtime(host, args.mic, args.dry_run)
        log(f"runtime launched (pid={child.pid})")

        # 5. heartbeat (physical only)
        if args.target == "physical":
            hb = Heartbeat(runner, args.heartbeat)
            hb.start()

        # 6. wait; watchdog on heartbeat trip
        while True:
            if hb is not None and hb.tripped.is_set():
                log("heartbeat tripped — killing runtime (fail-safe)")
                child.terminate()
                break
            if child.poll() is not None:
                break
            time.sleep(1)

        rc = child.wait() if hasattr(child, "wait") else 0
        log(f"runtime exited rc={rc}")
        return rc if isinstance(rc, int) else 0

    except KeyboardInterrupt:
        log("interrupted — restoring")
        if child is not None:
            child.terminate()
        return 130
    finally:
        # 7. guaranteed restore path — every exit goes through here.
        if hb is not None:
            hb.halt()
        if args.target == "physical":
            if engine_stopped:
                ok = restore_engine(runner)
                log(f"engine restore: {'OK' if ok else 'FAILED'}")
                if not engine_is_active(runner):
                    log(
                        "WARNING: engine not active after restore — the "
                        "guard backstop should re-hold; check the robot"
                    )
            if guard_started:
                stop_guard(runner)
            if lease_written:
                remove_lease(runner)
        if sim_daemon is not None:
            sim_daemon.terminate()
            try:
                sim_daemon.wait(timeout=10)
            except Exception:
                pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--target", choices=["physical", "sim"], default="physical")
    p.add_argument("--physical-host", default=PHYSICAL_HOST)
    p.add_argument("--sim-host", default=SIM_HOST)
    p.add_argument("--reachy-alias", default=REMOTE_ALIAS)
    p.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_S)
    p.add_argument("--stale-after", type=int, default=DEFAULT_STALE_AFTER_S)
    p.add_argument(
        "--mic",
        default=None,
        help="PHASE1_MIC_SOURCE (e.g. 'local' on core); " "unset leaves speech input unconfigured",
    )
    p.add_argument(
        "--manage-sim-daemon",
        action="store_true",
        help="sim mode: start/stop a loopback sim daemon",
    )
    p.add_argument("--dry-run", action="store_true", help="record every action, execute none")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        runner = DryRunRunner()
    else:
        runner = SubprocessRunner(args.reachy_alias)
    return orchestrate(args, runner)


if __name__ == "__main__":
    sys.exit(main())
