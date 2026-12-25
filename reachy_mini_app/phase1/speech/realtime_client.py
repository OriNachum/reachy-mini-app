"""Gateway /v1/realtime WebSocket client (D3) — STUB.

Design contract: JSON text frames ONLY — {type:
input_audio_buffer.append, audio: <base64 PCM16 mono LE>} at 16000 Hz,
Bearer auth from REACHY_REALTIME_API_KEY on the handshake (presence-
resolved, never printed), answer WS pings, NO binary audio frames.
Consumes session.created / speech_started / speech_stopped /
transcription.completed and named errors (vad_unavailable,
stt_forward_failed). Duplex (response.create) is strictly opt-in per
session (D3 conversation surface); ears-only is the degrade path.
Session-down is a named drop with background reconnect, never raising
into the control tick.
"""
from __future__ import annotations

from reachy_mini_app.phase1.config import Phase1Config


class RealtimeClient:
    """WS client to the gateway /v1/realtime endpoint (D3)."""

    def __init__(self, cfg: Phase1Config, duplex: bool = False) -> None:
        raise NotImplementedError("B-wave: WS handshake + duplex opt-in session")

    def connect(self) -> None:
        raise NotImplementedError("B-wave: open ws(s), Bearer handshake, ping answering")

    def send_audio_append(self, chunk: bytes) -> None:
        raise NotImplementedError("B-wave: base64 PCM16 mono LE append frame")

    def consume_events(self) -> None:
        raise NotImplementedError("B-wave: event consume loop with named drops")
