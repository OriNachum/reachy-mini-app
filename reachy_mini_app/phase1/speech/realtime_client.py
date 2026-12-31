"""Gateway /v1/realtime WebSocket client (D3).

Wire contract (lobes-cli docs, read 2026-12-25):

- Connect URL shape: ``ws(s)://<gateway>/v1/realtime`` with session config
  as connect-URL query parameters (``input_sample_rate`` 16000 or 24000,
  default 24000; ``input_audio_format`` pcm16 only; ``input_channels`` 1;
  ``turn_detection`` server_vad). Sources:
  lobes-cli/docs/openai-api.md:541-555, lobes-cli/docs/realtime-pipeline.md:306-321.
- Wire: OpenAI-Realtime-shaped **JSON text events carrying base64 PCM16
  mono little-endian audio, both directions** (issue #151). Audio in is
  ``{"type": "input_audio_buffer.append", "audio": "<base64 PCM16>"}``;
  audio out is ``response.audio.delta`` with a base64 ``delta`` field.
  Raw binary frames are NOT audio — they yield a named
  ``error``/``invalid_wire_event`` event. Sources:
  openai-api.md:524-539, realtime-pipeline.md:334-366.
- Auth: the gateway's opt-in bearer gate rejects a missing/wrong key
  before any tunnel is opened (``Authorization: Bearer <key>``); 401 body
  is OpenAI-shaped ``invalid_api_key``. Source: openai-api.md:628-633,
  openai-api.md:780-795.
- Server events: ``session.created`` right after handshake;
  ``input_audio_buffer.speech_started``/``...speech_stopped`` carrying
  ``at_ms`` and ``reason`` ("silence"|"max_turn" — max_turn is NOT an
  error); ``conversation.item.input_audio_transcription.completed`` with
  the turn's transcript in ``text``; ``error`` with a named ``code``
  (invalid_session_config, vad_unavailable, invalid_wire_event,
  stt_forward_failed, generate_failed, tts_failed, response_timeout).
  Sources: openai-api.md:569-589, realtime-pipeline.md:382-416,
  lobes/realtime/_session.py:244-259,424-441.
- Conversation is opt-in: a session answers nothing until the client sends
  ``response.create`` (session-level, idempotent). Once armed, each
  committed turn yields ``response.created`` → ``response.text.done``
  (reply text in ``text``) → ``response.audio.delta`` × N (base64 PCM16,
  24 kHz, 100 ms frames) → ``response.done``; barge-in yields
  ``response.interrupted``. Sources: openai-api.md:591-619,
  realtime-pipeline.md:437-462.
- Sessions are ephemeral: no resume; reconnect-and-restart is the client
  contract. Source: openai-api.md:623-626.

Key discipline (D3): the Bearer value comes from config
(``Phase1Config.realtime_api_key``), stays in-process only, and is never
logged, printed, or written to any file — exception messages are redacted
of the key value before they surface. Config is presence-resolved: an
unset key sends no Authorization header; a set key (even empty) sends the
header verbatim.

Threading: this client is synchronous and blocking. The design brief puts
WS I/O on worker threads; the control tick stays socket-free.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from reachy_mini_app.phase1.config import Phase1Config

log = logging.getLogger(__name__)

REALTIME_PATH = "/v1/realtime"
DEFAULT_INPUT_SAMPLE_RATE = 16000

# Documented server error codes (openai-api.md:583-589).
SERVER_ERROR_CODES = frozenset(
    {
        "invalid_session_config",
        "vad_unavailable",
        "invalid_wire_event",
        "stt_forward_failed",
        "generate_failed",
        "tts_failed",
        "response_timeout",
    }
)


# --------------------------------------------------------------------------
# Typed exceptions + named failure records (no silent failures)
# --------------------------------------------------------------------------


class RealtimeError(Exception):
    """Base class for all realtime-client failures."""


class RealtimeConfigError(RealtimeError):
    """Configuration problem: missing/invalid URL, or the default WS
    transport's library is not importable. Never carries the key value."""


class RealtimeConnectionError(RealtimeError):
    """The WS transport failed (handshake refused, dropped, timed out).
    The transport's message is redacted of the API key before embedding."""


class RealtimeProtocolError(RealtimeError):
    """The peer spoke a wire this client refuses: a binary frame or
    unparsable text frame. Per contract a binary frame is not audio."""


class RealtimeServerEventError(RealtimeError):
    """A named ``error`` event arrived from the server. Carries the
    documented ``code`` and ``message``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"realtime server error [{code}]: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class NamedFailure:
    """A recorded, named failure. Every error path appends one here;
    nothing fails silently. ``key`` never appears in any field."""

    kind: str  # e.g. "server_error", "protocol", "connection", "config"
    code: str  # named code (server error code or client failure name)
    message: str
    at_monotonic: float = field(default_factory=time.monotonic)


# --------------------------------------------------------------------------
# Structured server events
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerEvent:
    """Parsed server event: ``type`` plus the raw JSON payload."""

    type: str
    payload: Mapping[str, Any]

    @property
    def session_id(self) -> str | None:
        return self.payload.get("session_id")


@dataclass(frozen=True)
class TranscriptResult:
    """A committed turn's transcript (transcription.completed.text)."""

    text: str
    item_id: str | None = None


@dataclass(frozen=True)
class AudioChunk:
    """One ``response.audio.delta`` decoded from base64 to raw PCM16 bytes
    (24 kHz mono LE per contract — audio-out never resamples)."""

    pcm: bytes
    response_id: str | None = None


@dataclass(frozen=True)
class ReplyText:
    """``response.text.done`` — the reply text, verbatim."""

    text: str
    response_id: str | None = None


# --------------------------------------------------------------------------
# URL shaping
# --------------------------------------------------------------------------

_SCHEME_MAP = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}


def normalize_realtime_url(base_url: str, sample_rate: int = DEFAULT_INPUT_SAMPLE_RATE) -> str:
    """Shape the connect URL per contract.

    - ``http(s)://`` is rewritten to ``ws(s)://`` (the ws→wss rule: a
      secure origin becomes wss, a plain origin stays ws).
    - any other scheme is a :class:`RealtimeConfigError`.
    - ``input_sample_rate=<sample_rate>`` is appended unless the caller
      already set it (session config is connect-URL query params, not a
      first message — openai-api.md:541-546).
    """
    parts = urlsplit(base_url)
    scheme = _SCHEME_MAP.get(parts.scheme)
    if scheme is None:
        raise RealtimeConfigError(
            f"REACHY_REALTIME_URL must be ws(s):// (or http(s)://), got {parts.scheme!r}"
        )
    path = parts.path or ""
    if not path.rstrip("/").endswith(REALTIME_PATH):
        path = (path.rstrip("/") + REALTIME_PATH) if path else REALTIME_PATH
    query = parse_qsl(parts.query, keep_blank_values=True)
    if not any(k == "input_sample_rate" for k, _ in query):
        query.append(("input_sample_rate", str(sample_rate)))
    return urlunsplit((scheme, parts.netloc, path, urlencode(query), ""))


# --------------------------------------------------------------------------
# Default WS transport (lazy import)
# --------------------------------------------------------------------------


def _default_ws_factory(url: str, headers: Mapping[str, str]):
    """Build a sync ``websockets`` transport. The import is lazy so tests
    (and installs without the library) never touch it unless a real
    connection is attempted."""
    try:
        from websockets.sync.client import connect as ws_connect
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RealtimeConfigError(
            "default realtime transport needs the 'websockets' package "
            "(pip install websockets); inject a ws_factory instead"
        ) from exc
    conn = ws_connect(url, additional_headers=dict(headers), open_timeout=10)
    return conn


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


class RealtimeClient:
    """Synchronous WS client to the gateway ``/v1/realtime`` endpoint (D3).

    ``ws_factory`` is injectable: a callable ``(url, headers) -> transport``
    where the transport offers ``send(str)``, ``recv(timeout=None)``,
    ``close()``. Tests inject mocks; production uses the lazy
    ``websockets`` default. ``duplex=True`` arms conversation
    (``response.create``) at connect; ears-only is the default.
    """

    def __init__(
        self,
        cfg: Phase1Config,
        duplex: bool = False,
        ws_factory: Callable[[str, Mapping[str, str]], Any] | None = None,
        sample_rate: int = DEFAULT_INPUT_SAMPLE_RATE,
    ) -> None:
        self._cfg = cfg
        self._duplex = duplex
        self._ws_factory = ws_factory if ws_factory is not None else _default_ws_factory
        self._sample_rate = sample_rate
        self._ws: Any = None
        self._connected = False
        self._armed = False
        self._closed = False
        self.failures: list[NamedFailure] = []
        self.session: ServerEvent | None = None

    # -- internal helpers -------------------------------------------------

    def _redact(self, text: str) -> str:
        """Scrub the API key value out of any string before it surfaces.
        The key never appears in logs, exceptions, or failure records."""
        key = self._cfg.realtime_api_key
        if key:
            text = text.replace(key, "***REDACTED***")
        return text

    def _record(self, kind: str, code: str, message: str) -> None:
        self.failures.append(NamedFailure(kind=kind, code=code, message=self._redact(message)))

    def _auth_headers(self) -> dict[str, str]:
        """Presence-resolved auth: unset key -> no header; a set key
        (even empty-string) travels verbatim as the Bearer value."""
        if self._cfg.realtime_api_key is None:
            return {}
        return {"Authorization": f"Bearer {self._cfg.realtime_api_key}"}

    def _require_open(self) -> None:
        # A live transport is the gate — close() drops it to None, so
        # post-close use raises; during connect() the handshake's first
        # recv is allowed while the transport exists.
        if self._ws is None:
            raise RealtimeError("realtime client is not connected")

    def _send_frame(self, frame: Mapping[str, Any]) -> None:
        self._require_open()
        try:
            self._ws.send(json.dumps(frame))
        except Exception as exc:
            self._record("connection", "send_failed", f"ws send failed: {exc}")
            raise RealtimeConnectionError(self._redact(f"ws send failed: {exc}")) from exc

    # -- public API ---------------------------------------------------------

    def connect(self) -> ServerEvent:
        """Open the WS, complete the bearer handshake, and consume the
        first ``session.created`` event (the contract guarantees it right
        after handshake). Arms ``response.create`` when ``duplex``."""
        if self._cfg.realtime_url is None:
            self._record("config", "missing_url", "REACHY_REALTIME_URL is not set")
            raise RealtimeConfigError("REACHY_REALTIME_URL is not set (D3 config missing)")
        url = normalize_realtime_url(self._cfg.realtime_url, self._sample_rate)
        headers = self._auth_headers()
        try:
            self._ws = self._ws_factory(url, headers)
        except RealtimeError:
            raise
        except Exception as exc:
            self._record("connection", "handshake_failed", f"ws handshake failed: {exc}")
            raise RealtimeConnectionError(self._redact(f"ws handshake failed: {exc}")) from exc
        try:
            first = self.recv_event()
        except RealtimeServerEventError:
            # A named error before session.created: invalid_session_config
            # is rejected before any session exists (openai-api.md:583-584).
            raise
        except RealtimeError:
            self._record("protocol", "bad_handshake", "first event was not session.created")
            raise
        if first.type != "session.created":
            self._record(
                "protocol",
                "bad_handshake",
                f"expected session.created first, got {first.type!r}",
            )
            raise RealtimeProtocolError(f"expected session.created first, got {first.type!r}")
        self.session = first
        self._connected = True
        log.info("realtime session established (session_id=%s)", first.session_id)
        if self._duplex:
            self.arm_response()
        return first

    def arm_response(self) -> None:
        """Opt-in duplex (D3): send ``response.create`` once. Session-level
        and idempotent per contract; the client also guards duplicates."""
        self._require_open()
        if self._armed:
            return
        self._send_frame({"type": "response.create"})
        self._armed = True

    def send_utterance(self, pcm16_mono_le: bytes) -> None:
        """Append one PCM16 mono LE chunk as a base64 audio event.

        Chunk size is the client's choice — the server reassembles the
        stream, so odd byte lengths are NOT rejected here (they align on
        the server; realtime-pipeline.md:346-348). Only the frame shape
        is enforced: JSON text, ``input_audio_buffer.append``.
        """
        if not isinstance(pcm16_mono_le, (bytes, bytearray)):
            raise RealtimeError(
                "send_utterance expects raw PCM16 bytes, got " + type(pcm16_mono_le).__name__
            )
        audio = base64.b64encode(bytes(pcm16_mono_le)).decode("ascii")
        self._send_frame({"type": "input_audio_buffer.append", "audio": audio})

    def recv_event(self, timeout: float | None = None, *, allow_error_events: bool = False):
        """Receive and parse one server event.

        Returns a :class:`ServerEvent` (``type`` + raw payload). By default
        a named ``error`` event raises :class:`RealtimeServerEventError`
        (after recording the named failure); with ``allow_error_events``
        the error is returned as a ServerEvent instead. Binary frames and
        unparsable text raise :class:`RealtimeProtocolError` — per contract
        a binary frame is never audio.

        An idle ``recv`` timeout (``TimeoutError`` from the transport, i.e.
        "no event yet") is re-raised bare and is NOT recorded as a failure:
        it is not a connection failure. Only genuine transport errors are
        wrapped into :class:`RealtimeConnectionError` and recorded.
        """
        self._require_open()
        try:
            raw = self._ws.recv(timeout=timeout)
        except RealtimeError:
            raise
        except TimeoutError:
            # Idle poll: "no event yet", NOT a connection failure. Re-raise
            # bare so the caller can return None without resetting the
            # session; do NOT wrap or record "recv_failed".
            raise
        except Exception as exc:
            self._record("connection", "recv_failed", f"ws recv failed: {exc}")
            raise RealtimeConnectionError(self._redact(f"ws recv failed: {exc}")) from exc
        if isinstance(raw, (bytes, bytearray)):
            self._record(
                "protocol",
                "binary_frame",
                "received a binary frame; the #151 wire is JSON text events only",
            )
            raise RealtimeProtocolError(
                "received a binary frame; the #151 wire is JSON text events only"
            )
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            self._record("protocol", "unparsable_text", f"text frame is not JSON: {exc}")
            raise RealtimeProtocolError(f"text frame is not JSON: {exc}") from exc
        if not isinstance(payload, dict) or "type" not in payload:
            self._record("protocol", "missing_type", "event JSON has no 'type' field")
            raise RealtimeProtocolError("event JSON has no 'type' field")
        event = ServerEvent(type=str(payload["type"]), payload=payload)
        if event.type == "error":
            code = str(payload.get("code", "unknown"))
            message = str(payload.get("message", ""))
            self._record("server_error", code, message)
            if not allow_error_events:
                raise RealtimeServerEventError(code, message)
        return event

    # -- structured conveniences -------------------------------------------

    def next_transcript(self, timeout: float | None = None) -> TranscriptResult:
        """Read events until a transcription.completed arrives; returns the
        turn's transcript. Errors raise (and are recorded)."""
        while True:
            event = self.recv_event(timeout=timeout)
            if event.type == "conversation.item.input_audio_transcription.completed":
                return TranscriptResult(
                    text=str(event.payload.get("text", "")),
                    item_id=event.payload.get("item_id"),
                )

    def next_reply(self, timeout: float | None = None) -> tuple[ReplyText, list[AudioChunk]]:
        """Read events until response.done; returns (reply text, audio
        chunks decoded to bytes). Used on armed (duplex) sessions."""
        text = ReplyText("", None)
        chunks: list[AudioChunk] = []
        while True:
            event = self.recv_event(timeout=timeout)
            if event.type == "response.text.done":
                text = ReplyText(
                    text=str(event.payload.get("text", "")),
                    response_id=event.payload.get("response_id"),
                )
            elif event.type == "response.audio.delta":
                delta = event.payload.get("delta")
                if not isinstance(delta, str):
                    self._record(
                        "protocol", "bad_delta", "response.audio.delta lacks base64 'delta'"
                    )
                    raise RealtimeProtocolError("response.audio.delta lacks base64 'delta'")
                chunks.append(
                    AudioChunk(
                        pcm=base64.b64decode(delta),
                        response_id=event.payload.get("response_id"),
                    )
                )
            elif event.type == "response.done":
                return text, chunks

    def close(self) -> None:
        """Tear down the WS. Sessions are ephemeral (no resume): after
        close, a new connect() builds a brand-new session — that is the
        client contract, not a bug to work around."""
        self._closed = True
        self._connected = False
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception as exc:
                self._record("connection", "close_failed", f"ws close failed: {exc}")
            self._ws = None

    def __enter__(self) -> "RealtimeClient":
        self.connect()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()
