"""Voice-out to the robot's speaker (D3) — STUB.

Design contract: prefer the daemon's HTTP media route
(POST /api/media/play_sound, upload-then-play) so this process never
opens a second SDK media session; the SDK play_sound path is used ONLY
when this process owns media (Placement B). Per D3 the voice-out path
is decided by measurement, not assumption (brief F29/F30: shipped unit
runs daemon 1.9.0 while vendored 1.16.0 semantics differ — T7 settles
it by measurement).
"""
from __future__ import annotations

from reachy_mini_app.phase1.config import Phase1Config


class VoiceOut:
    """Speaker path: daemon HTTP media route, SDK playback only under Placement B."""

    def __init__(self, cfg: Phase1Config, owns_media: bool = False) -> None:
        raise NotImplementedError("B-wave: media-route selection by measurement (T7)")

    def play(self, audio: bytes) -> None:
        raise NotImplementedError("B-wave: upload-then-play via daemon HTTP media route")
