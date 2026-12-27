"""NFC hat -> active config loader — STUB.

Design contract: an NFC hat selects the active config (instructions,
voice, adapters, permissions). Permissions only ever NARROW what the
base config allows (T10); a hat can never widen permissions.
"""

from __future__ import annotations

from typing import Any

from reachy_mini_app.phase1.config import Phase1Config


class HatConfigLoader:
    """Resolve an NFC hat to an active config; permissions only narrow (T10)."""

    def __init__(self, cfg: Phase1Config) -> None:
        raise NotImplementedError("B-wave: hat tag -> active config resolution")

    def load(self, hat_tag: str) -> dict[str, Any]:
        raise NotImplementedError(
            "B-wave: instructions/voice/adapters/permissions; narrowing only (T10)"
        )
