"""Voice-out to the robot's speaker (D3) — the return leg.

Mechanism recon (read 2026-12-25, B6b):

- Scaffold stock mechanism: ``reachy_mini_app/main.py:71`` keeps a
  ``sound_play_requested`` flag; ``POST /play_sound`` (main.py:84-87) sets
  it; the control tick (main.py:110-113) plays ``wake_up.wav`` via
  ``reachy_mini.media.play_sound(...)`` — an IN-PROCESS SDK call. The SDK
  plays by FILE: ``GStreamerAudio.play_sound`` (media/audio_gstreamer.py:540-565)
  takes an absolute path or an assets-relative name and routes it through a
  GStreamer ``playbin`` to the audio card. A file on disk is required.
- Daemon HTTP route (vendored 1.16.0 semantics): routers are mounted under
  ``/api`` (daemon/app/main.py:394-401), so the media router exposes
  ``POST /api/media/play_sound`` with body ``{"file": ...}`` (media.py:85-118;
  resolution order: absolute daemon path -> assets-relative name -> name in
  ``/tmp/reachy_mini_sounds``), ``POST /api/media/sounds/upload`` multipart
  field ``file`` (media.py:222-234; extension allow-list wav/mp3/ogg/oga/
  opus/flac/m4a/aac, 25 MiB cap, content-probed), plus ``/api/media/stop_sound``
  and ``/api/media/clear_incoming_audio`` (barge-in helper).
- The reply shape (realtime_client.py:151-157): ``AudioChunk.pcm`` is raw
  base64-decoded PCM16 mono LE (24 kHz per the D3 contract) — no container.
  So voice-out must wrap PCM in a WAV container before any file-based
  player can touch it.

Design: the sound backend is INJECTABLE. Two stock backends ship here:

- :class:`SdkSoundBackend` — the scaffold's stock mechanism (in-process
  ``media.play_sound(path)``, Placement B: this process owns media).
- :class:`DaemonHttpSoundBackend` — upload-then-play through the daemon's
  HTTP media route, so this process never opens a second SDK media session.

Per the design brief the mechanism is settled by MEASUREMENT (T7): both
backends are ready; which one production wires is a deploy-time decision
(the daemon URL is not a Phase1Config field today). Nothing here retries:
a backend failure is recorded as a :class:`NamedFailure` and raised once.
"""

from __future__ import annotations

import io
import json
import logging
import math
import os
import shutil
import struct
import tempfile
import urllib.error
import urllib.request
import uuid
import wave
from typing import Any, Protocol

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.speech.realtime_client import NamedFailure

log = logging.getLogger(__name__)

# PCM sample rate for synthesized tones. 24 kHz matches the D3 realtime
# audio-out contract (realtime_client.py:151-157: "24 kHz mono LE"), so a
# tone and a TTS reply travel the same shape end to end.
TONE_SAMPLE_RATE = 24000

# Formats play_reply accepts. Everything else is rejected BEFORE any
# backend call — the daemon's upload allow-list (media.py:33-36) is the
# outer boundary; this is the inner one.
SUPPORTED_FORMATS = frozenset({"pcm16", "wav"})

# Tone discipline (B4b): synthesized audio only, short, modest amplitude.
MAX_TONE_DURATION_S = 10.0
TONE_AMPLITUDE = 0.2  # fraction of full scale; gentle on the speaker


# --------------------------------------------------------------------------
# Typed exceptions + failure recording (the realtime_client pattern:
# every error path appends a NamedFailure; nothing fails silently)
# --------------------------------------------------------------------------


class VoiceOutError(Exception):
    """Base class for all voice-out failures."""


class VoiceOutConfigError(VoiceOutError):
    """No sound backend was wired (neither backend, media, nor daemon_url)."""


class VoiceOutFormatError(VoiceOutError):
    """The audio or format was rejected BEFORE any backend call:
    unknown fmt, non-bytes input, odd-length PCM16, non-RIFF 'wav', or
    invalid tone parameters."""


class VoiceOutBackendError(VoiceOutError):
    """The sound backend failed (SDK call raised, daemon HTTP refused).
    Raised exactly once — there is no retry storm by design."""


class SoundBackend(Protocol):
    """What voice-out needs from a speaker path: play one file."""

    def play(self, file_path: str) -> None: ...


class SdkSoundBackend:
    """The scaffold's stock mechanism: in-process ``media.play_sound(path)``.

    ``media`` is anything exposing ``play_sound(file)`` — the SDK's
    ``ReachyMini.media`` (MediaManager / GStreamerAudio) in production.
    Used when this process owns media (Placement B).
    """

    def __init__(self, media: Any) -> None:
        self._media = media

    def play(self, file_path: str) -> None:
        self._media.play_sound(file_path)


class DaemonHttpSoundBackend:
    """Upload-then-play via the daemon's HTTP media route.

    This process never opens a second SDK media session: the WAV is
    uploaded (multipart, field ``file``) to
    ``POST {daemon_url}/api/media/sounds/upload`` and then played with
    ``POST {daemon_url}/api/media/play_sound`` ``{"file": <name>}``
    (uploaded names resolve inside ``/tmp/reachy_mini_sounds``,
    media.py:103-107).
    """

    def __init__(self, daemon_url: str, timeout: float = 10.0) -> None:
        self._base = daemon_url.rstrip("/")
        self._timeout = timeout

    def _post(self, path: str, data: bytes, content_type: str) -> dict:
        req = urllib.request.Request(
            self._base + path,
            data=data,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # nosec B310
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise VoiceOutBackendError(f"daemon HTTP {exc.code} on {path}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise VoiceOutBackendError(f"daemon HTTP unreachable on {path}: {exc}") from exc
        try:
            return json.loads(body) if body else {}
        except json.JSONDecodeError:
            raise VoiceOutBackendError(f"daemon returned non-JSON on {path}") from None

    def play(self, file_path: str) -> None:
        with open(file_path, "rb") as fh:
            wav_bytes = fh.read()
        filename = os.path.basename(file_path)
        boundary = "phase1-" + uuid.uuid4().hex
        preamble = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("ascii")
        body = preamble + wav_bytes + f"\r\n--{boundary}--\r\n".encode("ascii")
        self._post(
            "/api/media/sounds/upload",
            body,
            f"multipart/form-data; boundary={boundary}",
        )
        self._post(
            "/api/media/play_sound",
            json.dumps({"file": filename}).encode("ascii"),
            "application/json",
        )


# --------------------------------------------------------------------------
# The voice-out path
# --------------------------------------------------------------------------


def _wav_container(pcm16_mono_le: bytes, sample_rate: int = TONE_SAMPLE_RATE) -> bytes:
    """Wrap raw PCM16 mono LE bytes in a RIFF/WAVE container (stdlib wave)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)  # PCM16
        wav.setframerate(sample_rate)
        wav.writeframes(pcm16_mono_le)
    return buf.getvalue()


class VoiceOut:
    """Speaker path for the D3 return leg.

    ``play_reply(audio_bytes, fmt)`` validates format FIRST (before any
    backend call), wraps raw PCM16 in a WAV container, and hands the file
    to the injected :class:`SoundBackend`. ``synthesize_tone`` produces
    PCM16 mono LE with stdlib math only (B4b discipline: synthesized
    audio only — no recorded audio, no mic).

    Backend selection at construction, in order:
    1. explicit ``backend``;
    2. ``media`` object -> :class:`SdkSoundBackend` (stock, Placement B);
    3. ``daemon_url`` -> :class:`DaemonHttpSoundBackend` (upload-then-play);
    4. none -> every play raises :class:`VoiceOutConfigError` (recorded).
    Which one production uses is settled by measurement (T7).
    """

    def __init__(
        self,
        cfg: Phase1Config,
        backend: SoundBackend | None = None,
        *,
        media: Any = None,
        daemon_url: str | None = None,
    ) -> None:
        self._cfg = cfg
        if backend is not None:
            self._backend: SoundBackend | None = backend
        elif media is not None:
            self._backend = SdkSoundBackend(media)
        elif daemon_url:
            self._backend = DaemonHttpSoundBackend(daemon_url)
        else:
            self._backend = None
        self.failures: list[NamedFailure] = []

    # -- internals ----------------------------------------------------------

    def _record(self, kind: str, code: str, message: str) -> None:
        self.failures.append(NamedFailure(kind=kind, code=code, message=message))

    def _require_backend(self) -> SoundBackend:
        if self._backend is None:
            self._record(
                "config",
                "no_backend",
                "no sound backend wired (pass backend=, media=, or daemon_url=)",
            )
            raise VoiceOutConfigError(
                "no sound backend wired: pass backend=, media= (SDK stock), "
                "or daemon_url= (daemon HTTP media route)"
            )
        return self._backend

    def _play_file(self, wav_bytes: bytes) -> None:
        """Write one WAV to a temp dir, hand its path to the backend once.
        Any backend failure is recorded and raised as a single
        VoiceOutBackendError — never retried."""
        backend = self._require_backend()
        tmpdir = tempfile.mkdtemp(prefix="phase1_voice_out_")
        path = os.path.join(tmpdir, "phase1_reply.wav")
        try:
            with open(path, "wb") as fh:
                fh.write(wav_bytes)
            try:
                backend.play(path)
            except Exception as exc:
                self._record("backend", "backend_failed", f"speaker backend failed: {exc}")
                raise VoiceOutBackendError(f"speaker backend failed: {exc}") from exc
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # -- public API ---------------------------------------------------------

    def play_reply(self, audio_bytes: bytes, fmt: str = "pcm16") -> None:
        """Play one reply chunk from the realtime wire (D3 return leg).

        ``fmt`` is ``"pcm16"`` (raw PCM16 mono LE, the AudioChunk shape —
        wrapped in a WAV container here) or ``"wav"`` (already a RIFF/WAVE
        container, passed through after a header check). Format is
        validated BEFORE any backend call; empty audio is a no-op.
        """
        if fmt not in SUPPORTED_FORMATS:
            self._record(
                "format",
                "unsupported_format",
                f"unsupported format {fmt!r}; supported: {sorted(SUPPORTED_FORMATS)}",
            )
            raise VoiceOutFormatError(
                f"unsupported format {fmt!r}; supported: {sorted(SUPPORTED_FORMATS)}"
            )
        if not isinstance(audio_bytes, (bytes, bytearray)):
            self._record(
                "format",
                "bad_audio_type",
                f"audio must be bytes, got {type(audio_bytes).__name__}",
            )
            raise VoiceOutFormatError(f"audio must be bytes, got {type(audio_bytes).__name__}")
        data = bytes(audio_bytes)
        if fmt == "pcm16":
            if len(data) % 2:
                self._record(
                    "format",
                    "odd_pcm_length",
                    f"PCM16 payload has odd length {len(data)}",
                )
                raise VoiceOutFormatError(f"PCM16 payload has odd length {len(data)}")
            if not data:
                log.debug("empty pcm16 reply chunk: nothing to play")
                return
            self._play_file(_wav_container(data))
        else:  # fmt == "wav"
            if not (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"):
                self._record(
                    "format",
                    "bad_wav_header",
                    "fmt='wav' but payload is not RIFF/WAVE",
                )
                raise VoiceOutFormatError("fmt='wav' but payload is not RIFF/WAVE")
            self._play_file(data)

    def synthesize_tone(self, freq_hz: float, duration_s: float) -> bytes:
        """Synthesize one tone as raw PCM16 mono LE (stdlib math only).

        B4b discipline: synthesized audio only — no recorded audio, no
        mic. 5 ms linear fades at both ends keep the click out of the
        speaker. Returns exactly ``2 * TONE_SAMPLE_RATE * duration_s``
        bytes (rounded to whole samples).
        """
        if not (isinstance(freq_hz, (int, float)) and freq_hz > 0):
            self._record("format", "invalid_tone_params", f"freq_hz must be > 0, got {freq_hz!r}")
            raise VoiceOutFormatError(f"freq_hz must be > 0, got {freq_hz!r}")
        if not (isinstance(duration_s, (int, float)) and 0 < duration_s <= MAX_TONE_DURATION_S):
            self._record(
                "format",
                "invalid_tone_params",
                f"duration_s must be in (0, {MAX_TONE_DURATION_S}], got {duration_s!r}",
            )
            raise VoiceOutFormatError(
                f"duration_s must be in (0, {MAX_TONE_DURATION_S}], got {duration_s!r}"
            )
        n = int(round(TONE_SAMPLE_RATE * duration_s))
        fade = min(int(0.005 * TONE_SAMPLE_RATE), n // 2)
        amp = int(TONE_AMPLITUDE * 32767)
        samples = bytearray()
        two_pi_f_over_rate = 2.0 * math.pi * freq_hz / TONE_SAMPLE_RATE
        for i in range(n):
            env = 1.0
            if fade and i < fade:
                env = i / fade
            elif fade and i >= n - fade:
                env = (n - i) / fade
            value = int(amp * env * math.sin(two_pi_f_over_rate * i))
            # Clamp to int16 (defensive: amplitude math cannot exceed it,
            # but PCM16 stays PCM16 by construction, not by hope).
            if value > 32767:
                value = 32767
            elif value < -32768:
                value = -32768
            samples += struct.pack("<h", value)
        return bytes(samples)

    def play_tone(self, freq_hz: float, duration_s: float) -> None:
        """Convenience: synthesize one tone and play it (bounded use, T7)."""
        self.play_reply(self.synthesize_tone(freq_hz, duration_s), "pcm16")
