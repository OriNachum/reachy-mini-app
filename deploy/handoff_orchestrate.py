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

    # physical robot, operator-started session — the host is config-only
    # (--physical-host or REACHY_HANDOFF_PHYSICAL_HOST; no built-in default)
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
import signal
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
# The guard script lives in the user-private XDG state dir (same place as
# the lease) — NEVER a publicly writable directory such as /tmp: a
# world-writable script executed via systemd-run is a race/symlink target.
# $HOME is expanded by the remote login shell before ssh runs the command.
GUARD_TMP = "$HOME/.local/state/reachy/handoff-guard.sh"
ENGINE_UNIT = "reachy-runtime.service"

# Config-only physical host (operator directive 2026-12-28: "We don't
# hardcode IP — only config"). There is NO built-in physical-host default
# here: a physical session resolves the host from --physical-host (the
# flag wins) or the REACHY_HANDOFF_PHYSICAL_HOST env var, and fails fast
# if neither is set (see _resolve_physical_host). The module stays
# importable with no env set. SIM_HOST is a loopback default, not a robot
# address, so it intentionally stays a literal.
PHYSICAL_HOST_ENV = "REACHY_HANDOFF_PHYSICAL_HOST"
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
        # Record the interface faithfully: the timeout that would bound the
        # call and any stdin that would be piped to it.
        self.actions.append(f"ssh: {command} (timeout={timeout})")
        if stdin_text is not None:
            self.actions.append(f"ssh-stdin: {len(stdin_text)} bytes")
        if f"stop {ENGINE_UNIT}" in command and "guard" not in command:
            self.engine_active = False
        if f"start {ENGINE_UNIT}" in command:
            self.engine_active = True
        out = "active\n" if self.engine_active else "inactive\n"
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=out, stderr="")

    def local(
        self, command: list[str], env: dict | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess:
        note = "local: " + shlex.join(command) + f" (timeout={timeout})"
        if env is not None:
            note += " [env overridden]"
        self.actions.append(note)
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
    # The payload travels over stdin, so the remote command string contains
    # ONLY constants — no runtime value can reach the remote command line.
    cmd = f"mkdir -p ~/.local/state/reachy && cat > {LEASE_REMOTE}"
    return runner.ssh(cmd, stdin_text=json.dumps(meta)).returncode == 0


def touch_lease(runner) -> bool:
    return runner.ssh(f"touch {LEASE_REMOTE}").returncode == 0


def remove_lease(runner) -> bool:
    return runner.ssh(f"rm -f {LEASE_REMOTE}").returncode == 0


def upload_guard(runner) -> bool:
    script = GUARD_SCRIPT.read_text()
    cmd = f"mkdir -p $HOME/.local/state/reachy && cat > {GUARD_TMP} && chmod 700 {GUARD_TMP}"
    return runner.ssh(cmd, stdin_text=script).returncode == 0


def start_guard(runner, stale_after_s: int) -> bool:
    # argparse types --stale-after as int; validate again at the boundary so
    # only a plain integer can ever reach the remote command line (S8705).
    stale_after_s = int(stale_after_s)
    stop_unit = f"systemctl --user stop {GUARD_UNIT}.service 2>/dev/null"
    # Reset any orphan from a previous session, then start fresh.
    reset = f"{stop_unit}; systemctl --user reset-failed {GUARD_UNIT}.service 2>/dev/null; true"
    if runner.ssh(reset).returncode != 0:
        return False
    prefix = f"systemd-run --user --unit={GUARD_UNIT} -- /bin/bash"
    start = f"{prefix} {GUARD_TMP} {LEASE_REMOTE} {stale_after_s}"
    return runner.ssh(start).returncode == 0


def stop_guard(runner) -> bool:
    cmd = f"systemctl --user stop {GUARD_UNIT}.service 2>/dev/null; rm -f {GUARD_TMP}; true"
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


class _FakeProcess:
    """Dry-run stand-in for subprocess.Popen — nothing is ever executed.

    The methods exist only for Popen interface parity, so the
    orchestrator's real wait/terminate paths run unchanged in dry-run.
    """

    pid = 0
    returncode = 0

    def __init__(self) -> None:
        self.terminations = 0
        self.waits: list[float | None] = []

    def poll(self) -> int:
        """Report an already-exited child (rc=0) so a dry run never blocks."""
        return 0

    def terminate(self) -> None:
        """Counted, not signalled: there is no real process to terminate."""
        self.terminations += 1

    def wait(self, timeout: float | None = None) -> int:
        """Return immediately; the timeout is recorded, not waited on."""
        self.waits.append(timeout)
        return 0


def _launch_runtime(host: str, mic: str | None, dry_run: bool):
    """Start the phase1 runtime as a child process (SessionFlow path)."""
    if dry_run:
        return _FakeProcess()
    env = dict(os.environ, REACHY_APP_HOST=host)
    if mic:
        env["PHASE1_MIC_SOURCE"] = mic
    cmd = [sys.executable, "-m", "reachy_mini_app.main"]
    return subprocess.Popen(cmd, cwd=str(REPO_ROOT), env=env)


def _launch_sim_daemon(dry_run: bool):
    """Sim lane: the loopback daemon. Dry run records, never launches."""
    if dry_run:
        return _FakeProcess()
    default = str(REPO_ROOT / ".venv" / "bin" / "reachy-mini-daemon")
    binary = shutil.which("reachy-mini-daemon") or default
    cmd = [binary, "--sim", "--headless"]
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


class _State:
    """Mutable session state, factored out to keep orchestrate readable."""

    def __init__(self) -> None:
        self.sim_daemon: _FakeProcess | None = None
        self.engine_stopped = False
        self.guard_started = False
        self.lease_written = False
        self.child: _FakeProcess | None = None
        self.hb: Heartbeat | None = None


def _log(msg: str) -> None:
    print(f"[handoff] {msg}", flush=True)


def _bring_sim_up(args, state: _State) -> None:
    """Sim lane: bring the loopback daemon up BEFORE gating it."""
    if args.dry_run or not _port_up(8000):
        state.sim_daemon = _launch_sim_daemon(args.dry_run)
        _log("sim daemon launched")
        if not args.dry_run:
            _wait_for_port(8000)


def _acquire_remote_state(runner, args, host: str, state: _State) -> bool:
    """The droop-lesson order: lease FIRST, then guard, then engine stop."""
    meta = {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "start": time.time(),
        "target": host,
    }
    if not write_lease(runner, meta):
        _log("lease write FAILED — aborting (engine untouched)")
        return False
    state.lease_written = True
    if not upload_guard(runner) or not start_guard(runner, args.stale_after):
        _log("guard start FAILED — aborting (engine untouched)")
        return False
    state.guard_started = True
    if not stop_engine(runner):
        _log("engine stop FAILED — restoring nothing to restore")
        return False
    state.engine_stopped = True
    if engine_is_active(runner):
        _log("engine still active after stop — aborting")
        return False
    return True


def _begin_session(args, runner, host: str, state: _State) -> int | None:
    """Preflight gate, remote state (physical), runtime child, heartbeat.

    Returns an exit code when the session aborts before the wait loop,
    else None.
    """
    if not preflight_gate(runner, host):
        _log(f"preflight gate FAILED for {host} — aborting (no state changed)")
        return 1
    _log(f"preflight gate OK for {host}")
    if args.target == "physical" and not _acquire_remote_state(runner, args, host, state):
        return 1
    state.child = _launch_runtime(host, args.mic, args.dry_run)
    _log(f"runtime launched (pid={state.child.pid})")
    if args.target == "physical":
        state.hb = Heartbeat(runner, args.heartbeat)
        state.hb.start()
    return None


def _watch_session(state: _State) -> int:
    """Wait for the runtime child; watchdog on heartbeat trip (fail-safe)."""
    while True:
        if state.hb is not None and state.hb.tripped.is_set():
            _log("heartbeat tripped — killing runtime (fail-safe)")
            state.child.terminate()
            break
        if state.child.poll() is not None:
            break
        time.sleep(1)
    rc = state.child.wait() if hasattr(state.child, "wait") else 0
    _log(f"runtime exited rc={rc}")
    return rc if isinstance(rc, int) else 0


def _restore_engine(runner, state: _State) -> None:
    """Restore the engine if this session stopped it (the droop lesson)."""
    if not state.engine_stopped:
        return
    ok = restore_engine(runner)
    _log(f"engine restore: {'OK' if ok else 'FAILED'}")
    if not engine_is_active(runner):
        warn = "WARNING: engine not active after restore — "
        warn += "the guard backstop should re-hold; check the robot"
        _log(warn)


def _restore(args, runner, state: _State) -> None:
    """Guaranteed restore path — every exit goes through here."""
    # Once restore begins, ignore further SIGTERM so a second signal cannot
    # interrupt it mid-flight (the droop lesson: restore MUST complete).
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if state.hb is not None:
        state.hb.halt()
    if args.target == "physical":
        _restore_engine(runner, state)
        if state.guard_started:
            stop_guard(runner)
        if state.lease_written:
            remove_lease(runner)
    if state.sim_daemon is not None:
        state.sim_daemon.terminate()
        try:
            state.sim_daemon.wait(timeout=10)
        except Exception:
            pass


def _resolve_physical_host(args) -> str:
    """Resolve the physical host from config only — no built-in default.

    Operator directive 2026-12-28: "We don't hardcode IP — only config".
    The --physical-host flag wins; otherwise the REACHY_HANDOFF_PHYSICAL_HOST
    env var is used. With neither, a physical session fails fast here — before
    any remote action — with an actionable error. The module stays importable
    with no env set; resolution happens at session start only.
    """
    host = args.physical_host or os.environ.get(PHYSICAL_HOST_ENV)
    if not host:
        raise SystemExit(
            "physical target requires a host from config: pass --physical-host "
            f"or set {PHYSICAL_HOST_ENV}; there is no built-in default"
        )
    return host


def orchestrate(args, runner) -> int:
    """One handoff session. Returns a process exit code."""
    host = _resolve_physical_host(args) if args.target == "physical" else args.sim_host
    state = _State()
    try:
        if args.target == "sim" and args.manage_sim_daemon:
            _bring_sim_up(args, state)
        abort = _begin_session(args, runner, host, state)
        if abort is not None:
            return abort
        return _watch_session(state)
    except KeyboardInterrupt:
        _log("interrupted — restoring")
        if state.child is not None:
            state.child.terminate()
        return 130
    finally:
        _restore(args, runner, state)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--target", choices=["physical", "sim"], default="physical")
    p.add_argument(
        "--physical-host",
        default=None,
        help="physical robot host, config-only (or set REACHY_HANDOFF_PHYSICAL_HOST)",
    )
    p.add_argument("--sim-host", default=SIM_HOST)
    p.add_argument("--reachy-alias", default=REMOTE_ALIAS)
    p.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_S)
    p.add_argument("--stale-after", type=int, default=DEFAULT_STALE_AFTER_S)
    p.add_argument(
        "--mic",
        default=None,
        help="PHASE1_MIC_SOURCE (e.g. 'local' on core); unset leaves speech input unconfigured",
    )
    p.add_argument(
        "--manage-sim-daemon",
        action="store_true",
        help="sim mode: start/stop a loopback sim daemon",
    )
    p.add_argument("--dry-run", action="store_true", help="record every action, execute none")
    return p.parse_args(argv)


def _sigterm_handler(signum, frame):
    """Map SIGTERM onto the SIGINT restore path.

    A non-interactive shell without job control sets SIG_IGN on SIGINT for
    background (&) jobs (POSIX), so an operator or monitor reaching this
    orchestrator — background-launched — uses SIGTERM. Raising KeyboardInterrupt
    reuses orchestrate()'s existing ``except KeyboardInterrupt`` -> finally
    ``_restore`` path, so ``kill -TERM <orchestrator>`` restores the engine
    exactly like an interrupt would (§10 entry 64 follow-up).
    """
    raise KeyboardInterrupt


def _install_signal_handlers() -> None:
    signal.signal(signal.SIGTERM, _sigterm_handler)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    _install_signal_handlers()
    if args.dry_run:
        runner = DryRunRunner()
    else:
        runner = SubprocessRunner(args.reachy_alias)
    return orchestrate(args, runner)


if __name__ == "__main__":
    sys.exit(main())
