"""Phase-1 runtime session flow (task B6a).

A media session against a Reachy Mini unit is a lifecycle, not a constructor
call. The T3 health gate (``scripts/unit_health.py``) separates the documented
resting state (``media_released=true``, :8443 refused — healthy) from the
failure mode the gate exists for (HTTP answers while :8443 refuses because the
media half never started). T6a recorded that at-rest construction dies at the
default WebRTC backend (ws to :8443 → ConnectionRefusedError), and that the
SDK's ``no_media`` construction path POSTs ``/api/media/release`` when the
daemon owns media (reachy_mini.py:349-357) — a state-changing side effect a
session must not trigger by accident.

The recorded media-backend rule this flow settles on:

1. Run the T3 health gate first. Gate failure aborts BEFORE any construction
   and before any state-changing call.
2. Read daemon state once (GET /api/daemon/status — read-only).
3. If the unit is at rest (``media_released`` is true), POST
   ``/api/media/acquire`` exactly once (bounded, recorded); a failed acquire
   aborts the session with a named error. If media is already up, no
   state-changing call is made.
4. Construct the app with an EXPLICIT media backend (default ``"webrtc"``:
   with a REACHY_APP_HOST pin the client is remote and the daemon streams via
   WebRTC on :8443, which is up after a successful acquire) plus the host pin.
   Construction is attempted exactly once — no retry storm; failure raises
   ``SessionFlowError`` with a named failure mode.
5. On shutdown, release media (POST /api/media/release) exactly once, and
   only if THIS session acquired it.

Why a subprocess for the gate: ``scripts/unit_health.py`` is written as a
standalone CLI whose exit code IS the contract (0 = healthy, 1 = unhealthy).
Running it as a subprocess keeps the gate usable outside this runtime and keeps
it trivially mockable in tests (the injected ``gate_runner`` never touches the
network or the script).

The class never issues motion commands; the 20 ms control tick in main.py is
untouched.
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GATE_SCRIPT = REPO_ROOT / "scripts" / "unit_health.py"
DEFAULT_BASE_URL = "http://reachy-mini.local:8000"
DEFAULT_MEDIA_BACKEND = "webrtc"


class SessionFlowError(RuntimeError):
    """A named, single-attempt failure of the session lifecycle."""


@dataclass
class SessionDecision:
    """The recorded outcome of the gate/state/decision steps."""

    gate_ok: bool
    media_released: bool | None
    action: str  # "acquire_then_construct" | "construct_direct"
    media_backend: str
    host: str | None


def _default_gate_runner(script: Path, base_url: str) -> bool:
    """Run the T3 gate as a subprocess; True iff it exits 0."""
    proc = subprocess.run(
        [sys.executable, str(script), base_url],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode == 0


def _http_json(url: str, method: str = "GET", timeout: float = 5.0) -> dict:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _default_state_reader(base_url: str) -> dict:
    """Read daemon state — READ-ONLY (GET /api/daemon/status)."""
    return _http_json(f"{base_url}/api/daemon/status")


def _default_acquire(base_url: str) -> bool:
    """POST /api/media/acquire exactly as ws_client._media_request does."""
    try:
        _http_json(f"{base_url}/api/media/acquire", method="POST", timeout=10)
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _default_release(base_url: str) -> bool:
    """POST /api/media/release exactly as ws_client._media_request does."""
    try:
        _http_json(f"{base_url}/api/media/release", method="POST", timeout=10)
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


class SessionFlow:
    """Orchestrates the phase-1 media session lifecycle with injectables.

    Every injectable is a plain callable so tests run with mocks only — no
    network, no daemon, no state-changing calls. ``acquire`` and ``release``
    are each invoked at most once per session, and ``release`` only when this
    session acquired the media.
    """

    def __init__(
        self,
        host: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        media_backend: str = DEFAULT_MEDIA_BACKEND,
        gate_script: Path = DEFAULT_GATE_SCRIPT,
        gate_runner: Callable[[str], bool] | None = None,
        state_reader: Callable[[str], dict] | None = None,
        acquire: Callable[[str], bool] | None = None,
        release: Callable[[str], bool] | None = None,
        app_factory: Callable[..., object] | None = None,
    ) -> None:
        self.host = host
        self.base_url = base_url
        self.media_backend = media_backend
        self._gate_runner = gate_runner or (
            lambda url: _default_gate_runner(gate_script, url)
        )
        self._state_reader = state_reader or _default_state_reader
        self._acquire = acquire or _default_acquire
        self._release = release or _default_release
        self._app_factory = app_factory
        self.acquired = False
        self.released = False
        self.decision: SessionDecision | None = None

    def prepare(self) -> SessionDecision:
        """Gate → state → decision → bounded acquire. No construction here."""
        gate_ok = bool(self._gate_runner(self.base_url))
        if not gate_ok:
            self.decision = SessionDecision(
                gate_ok=False,
                media_released=None,
                action="abort",
                media_backend=self.media_backend,
                host=self.host,
            )
            raise SessionFlowError("health gate failed — session aborted before construction")

        state = self._state_reader(self.base_url)
        media_released = state.get("media_released")

        if media_released is True:
            # At rest: acquire BEFORE construction, bounded to exactly one call.
            if not self._acquire(self.base_url):
                self.decision = SessionDecision(
                    gate_ok=True,
                    media_released=True,
                    action="acquire_failed",
                    media_backend=self.media_backend,
                    host=self.host,
                )
                raise SessionFlowError(
                    "media acquire failed — session aborted before construction"
                )
            self.acquired = True
            action = "acquire_then_construct"
        else:
            # Media already up (or daemon reports otherwise): construct directly,
            # no state-changing call.
            action = "construct_direct"

        self.decision = SessionDecision(
            gate_ok=True,
            media_released=media_released,
            action=action,
            media_backend=self.media_backend,
            host=self.host,
        )
        return self.decision

    def launch(self):
        """Construct via the injected app factory, exactly once.

        The factory must accept ``media_backend=`` and ``host=`` kwargs. A
        construction failure is a named single failure — no retry.
        """
        if self.decision is None or not self.decision.gate_ok:
            raise SessionFlowError("launch before a successful prepare()")
        if self._app_factory is None:
            raise SessionFlowError("no app factory configured")
        try:
            app = self._app_factory(
                media_backend=self.media_backend, host=self.host
            )
        except Exception as exc:
            raise SessionFlowError(
                f"media construction failed ({type(exc).__name__}) — no retry"
            ) from exc
        return app

    def shutdown(self) -> None:
        """Release media exactly once, and only if THIS session acquired it."""
        if self.acquired and not self.released:
            self._release(self.base_url)
            self.released = True
