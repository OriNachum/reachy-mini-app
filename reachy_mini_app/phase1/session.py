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
4. Wait (bounded) for the daemon's ``reachymini`` media producer to register
   with the signalling server before constructing. A fresh acquire answers
   :8443 within ~0.004 s but the producer registers slightly later; the SDK's
   WebRTC construction looks the producer up and raises ``KeyError`` if it runs
   too early (wave-2 finding). The wait polls the SAME producer list the SDK
   uses, so readiness means exactly what construction needs.
5. Construct the app with an EXPLICIT media backend (default ``"webrtc"``:
   with a REACHY_APP_HOST pin the client is remote and the daemon streams via
   WebRTC on :8443, which is up after a successful acquire) plus the host pin.
   Construction is attempted exactly once — no retry storm; failure raises
   ``SessionFlowError`` with a named failure mode.
6. On shutdown, release media (POST /api/media/release) exactly once, and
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
import subprocess  # nosec B404
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse, urlunsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GATE_SCRIPT = REPO_ROOT / "scripts" / "unit_health.py"
DEFAULT_BASE_URL = "http://reachy-mini.local:8000"
DAEMON_HTTP_PORT = 8000
DEFAULT_MEDIA_BACKEND = "webrtc"


def parse_host_pin(pin: str) -> tuple[str, int, str]:
    """Normalize a ``REACHY_APP_HOST`` pin into ``(host, port, base_url)``.

    Accepts the shapes seen in deploy templates and hand-set environments:
    a bare hostname/IP (``robot.local``, ``100.68.142.13``), a ``host:port``
    pair, or a full ``http(s)://host:port`` URL. ``host`` is the BARE host —
    the SDK constructor expects "Hostname or IP of the daemon"
    (reachy_mini.py:88), not a URL — and ``base_url`` is the HTTP base for
    the gate/state/acquire path (INT-3, 2026-12-28: the pin must feed that
    path too, or the T3 gate runs against the unresolvable mDNS default).
    An absent port means the fixed daemon port 8000.
    """
    parsed = urlparse(pin if "://" in pin else f"//{pin}")
    host = parsed.hostname or ""
    port = parsed.port or DAEMON_HTTP_PORT
    # Scheme: keep an explicit pin scheme (https:// stays https); otherwise
    # the documented default's scheme. The daemon's API is plain HTTP by
    # design (no TLS option — the SDK itself speaks http:// and ws://), so
    # deriving from DEFAULT_BASE_URL is the honest source, not a linter
    # dodge (Sonar S5332 fired on the bare literal).
    scheme = parsed.scheme or urlparse(DEFAULT_BASE_URL).scheme
    return host, port, urlunsplit((scheme, f"{host}:{port}", "", "", ""))


# Producer-readiness wait (wave-2 finding). A fresh acquire brings the
# signalling server's :8443 TCP listen up within ~0.004 s, but the daemon's
# ``reachymini`` media producer registers slightly LATER. The SDK's WebRTC
# construction calls ``find_producer_peer_id_by_name(host, 8443, "reachymini")``
# (media_manager.py:224 -> webrtc_utils.py:287), which raises
# ``KeyError: 'Producer reachymini not found.'`` if it runs before registration
# completes. Polling the SAME producer list until the producer appears — bounded
# — removes that race. ``media_available`` (GET /api/media/status) is NOT a
# faithful signal: it reports the pipeline up, which can be true before the
# producer registers.
PRODUCER_NAME = "reachymini"
DEFAULT_SIGNALLING_PORT = 8443
PRODUCER_READY_TIMEOUT_S = 10.0
PRODUCER_READY_POLL_INTERVAL_S = 0.25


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
    proc = subprocess.run(  # nosec B603
        [sys.executable, str(script), base_url],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode == 0


def _http_json(url: str, method: str = "GET", timeout: float = 5.0) -> dict:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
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


def _default_producer_ready(
    host: str,
    port: int = DEFAULT_SIGNALLING_PORT,
    timeout: float = PRODUCER_READY_TIMEOUT_S,
    interval: float = PRODUCER_READY_POLL_INTERVAL_S,
) -> bool:
    """Poll the signalling server until the ``reachymini`` producer registers.

    This reuses the SDK's own producer lookup — the exact operation WebRTC
    construction performs (``find_producer_peer_id_by_name`` ->
    ``get_producer_list``) — so "ready" means precisely what construction
    needs, not merely that the pipeline is up. Bounded: returns False once
    ``timeout`` elapses without the producer appearing. The SDK import is
    lazy so this module imports cleanly where the SDK is absent.
    """
    from reachy_mini.media.webrtc_utils import get_producer_list

    deadline = time.monotonic() + timeout
    while True:
        try:
            producers = get_producer_list(host, port)
            if any(meta.get("name") == PRODUCER_NAME for meta in producers.values()):
                return True
        except Exception:  # nosec B110
            # Signalling not answering yet (or a transient): keep polling
            # until the deadline rather than surfacing a raw transport error.
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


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
        producer_ready: Callable[[], bool] | None = None,
    ) -> None:
        self.host = host
        self.base_url = base_url
        self.media_backend = media_backend
        self._gate_runner = gate_runner or (lambda url: _default_gate_runner(gate_script, url))
        self._state_reader = state_reader or _default_state_reader
        self._acquire = acquire or _default_acquire
        self._release = release or _default_release
        self._app_factory = app_factory
        # Producer-readiness probe. When None, wait_for_producer() falls back
        # to _default_producer_ready() against the signalling host resolved in
        # prepare() (daemon wlan_ip, else the host pin). Tests inject a stub so
        # no websocket is ever opened.
        self._producer_ready = producer_ready
        # Signalling host construction will target: the daemon's wlan_ip (the
        # SDK's signalling_host source) once prepare() reads it, else the pin.
        self._signalling_host = host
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

        # Remember the daemon's signalling host (its wlan_ip — the SDK's
        # signalling_host source) so wait_for_producer() probes where WebRTC
        # construction will look. Falls back to the host pin when absent.
        wlan_ip = state.get("wlan_ip")
        if wlan_ip:
            self._signalling_host = wlan_ip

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
                raise SessionFlowError("media acquire failed — session aborted before construction")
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

    def wait_for_producer(self) -> None:
        """Wait (bounded) for the media producer to register before construction.

        Closes the wave-2 race: a fresh acquire answers :8443 before the
        daemon's ``reachymini`` producer has registered, so the SDK's WebRTC
        construction lookup would raise ``KeyError``. Polling the producer list
        first means construction never runs into that gap. Uses the injected
        probe when present, else the default against the resolved signalling
        host. Raises ``SessionFlowError`` (named, single failure) on timeout.
        """
        if self._producer_ready is not None:
            ready = self._producer_ready()
        else:
            ready = _default_producer_ready(
                self._signalling_host or self.host or "localhost",
                DEFAULT_SIGNALLING_PORT,
                PRODUCER_READY_TIMEOUT_S,
                PRODUCER_READY_POLL_INTERVAL_S,
            )
        if not ready:
            raise SessionFlowError(
                f"media producer '{PRODUCER_NAME}' not ready — signalling server "
                f"did not register it within {PRODUCER_READY_TIMEOUT_S}s "
                "(producer-registration lag); session aborted before construction"
            )

    def launch(self):
        """Construct via the injected app factory, exactly once.

        The factory must accept ``media_backend=`` and ``host=`` kwargs. A
        construction failure is a named single failure — no retry. The
        producer-readiness wait runs first, so construction never races the
        producer registration.
        """
        if self.decision is None or not self.decision.gate_ok:
            raise SessionFlowError("launch before a successful prepare()")
        if self._app_factory is None:
            raise SessionFlowError("no app factory configured")
        self.wait_for_producer()
        try:
            app = self._app_factory(media_backend=self.media_backend, host=self.host)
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
