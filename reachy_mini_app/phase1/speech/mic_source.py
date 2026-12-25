"""Config-driven mic source resolver (design brief sections 1 and 2a).

Mic routing is UNRESOLVED (operator item): the answer changes config,
never code. The mode is read from Phase1Config.mic_source and validated
here; this module performs no audio I/O in this wave.

Modes (exactly one reader consumes the audio device — single-take rule,
brief F15/F16):

- "sdk": the runtime's own SDK media backend; valid only when this
  process owns media (Placement B).
- "local": core's own audio device (XVF3800 on core's USB, or any
  ALSA/sounddevice input) selected by config name.
- "none": mute — a named quiet state (default).
"""
from __future__ import annotations

from reachy_mini_app.phase1.config import Phase1Config

MIC_MODES: tuple[str, ...] = ("sdk", "local", "none")


def resolve_mic_source(cfg: Phase1Config) -> str:
    """Return the validated mic mode ("sdk" | "local" | "none").

    Raises ValueError for any unknown mode — including an explicitly
    empty-string value, which is *present* and therefore invalid, rather
    than silently defaulting (presence-not-truthiness).
    """
    mode = cfg.mic_source
    if mode not in MIC_MODES:
        raise ValueError(
            f"unknown mic source {mode!r}; expected one of {MIC_MODES}"
        )
    return mode
