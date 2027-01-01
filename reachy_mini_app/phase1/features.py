"""Feature toggles for the phase1 runtime — DEFAULT-OFF discipline (W1).

Operator directive: "If a feature is missing a model, we toggle it off
(like vision or lora support)." Every known feature is governed by one env
var, ``PHASE1_FEATURE_<NAME>``, with values ``on``/``off`` (case-insensitive).
UNSET means OFF: a feature without a model stays off by default.

Backing requirement — ON without backing is a named config error at resolve
time, never silent:

* ``vision`` on requires ``PHASE1_VISION_BACKEND`` set; else the error names
  ``vision_unsupported``.
* ``lora_adapters`` on requires ``PHASE1_DECIDER_ADAPTER`` set; else the
  error names ``lora_adapters_unsupported``.
* ``demo_motion`` needs no backing — it gates the scaffold loop itself.
* ``torque_hold`` needs no backing — it gates the hold posture itself. It is
  MUTUALLY EXCLUSIVE with ``demo_motion`` (both assume the motion authority:
  one commands a trajectory, one holds torque without moving); enabling both
  raises ``motion_mode_conflict`` at resolve time, never silent.

"Set" follows the config.py discipline: PRESENCE of the variable name, not
truthiness of its value (a set-but-empty value counts as set).

This module also owns the standing motion cap for the scaffold demo loop:
``DEMO_YAW_CAP_DEG`` / ``DEMO_ANTENNA_CAP_DEG`` (<= 10 deg per move).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

# The known features, in status-route order.
KNOWN_FEATURES = ("vision", "lora_adapters", "demo_motion", "torque_hold", "audio_in", "reaction")

# One env var per feature; values "on"/"off" (case-insensitive), UNSET -> off.
FEATURE_ENV_VARS = {
    "vision": "PHASE1_FEATURE_VISION",
    "lora_adapters": "PHASE1_FEATURE_LORA_ADAPTERS",
    "demo_motion": "PHASE1_FEATURE_DEMO_MOTION",
    "torque_hold": "PHASE1_FEATURE_TORQUE_HOLD",
    "audio_in": "PHASE1_FEATURE_AUDIO_IN",
    "reaction": "PHASE1_FEATURE_REACTION",
}

# Backing env vars: a feature turned on without its backing is a named error.
ENV_VISION_BACKEND = "PHASE1_VISION_BACKEND"
ENV_DECIDER_ADAPTER = "PHASE1_DECIDER_ADAPTER"

# Standing motion cap for the scaffold demo loop: physical motion stays
# <= 10 deg per move even when demo_motion is on.
DEMO_YAW_CAP_DEG = 10.0
DEMO_ANTENNA_CAP_DEG = 10.0

_ON = "on"
_OFF = "off"
_ALLOWED_VALUES = (_ON, _OFF)


@dataclass(frozen=True)
class Features:
    """Resolved feature toggles (frozen: resolve once, read anywhere)."""

    vision: bool
    lora_adapters: bool
    demo_motion: bool
    # Default-off + backward-compatible: existing constructions keep working
    # (torque_hold, audio_in and reaction default False). resolve_features
    # always passes them explicitly.
    torque_hold: bool = False
    audio_in: bool = False
    reaction: bool = False

    def state(self) -> dict[str, str]:
        """Status-route shape: {"vision": "off", "lora_adapters": "off",
        "demo_motion": "off", "torque_hold": "off"} — one "on"/"off" string
        per known feature."""
        return {name: (_ON if getattr(self, name) else _OFF) for name in KNOWN_FEATURES}


def clamp_amplitude(amplitude_deg: float, cap_deg: float) -> float:
    """Clamp a demo-loop amplitude to the standing motion cap (<= cap_deg)."""
    return min(float(amplitude_deg), float(cap_deg))


def _parse_flag(raw: str | None, feature: str, env_name: str) -> bool:
    """Parse one feature toggle. UNSET (raw is None) -> OFF; "on"/"off"
    case-insensitive; any other value -> ValueError naming the feature, the
    env var and the allowed values."""
    if raw is None:
        return False
    value = raw.strip().lower()
    if value not in _ALLOWED_VALUES:
        allowed = ", ".join(_ALLOWED_VALUES)
        raise ValueError(
            f"{feature}: invalid value {raw!r} for {env_name}; "
            f"allowed values: {allowed} (unset means off)"
        )
    return value == _ON


def resolve_features(env: Mapping[str, str] | None = None) -> Features:
    """Resolve the feature toggles from the environment.

    ``env`` defaults to ``os.environ``; tests inject their own mapping.
    UNSET -> OFF (default-off discipline). Raises ValueError on an unknown
    value, or on a feature turned on without its backing (named error at
    resolve time, never silent).
    """
    e: Mapping[str, str] = os.environ if env is None else env

    toggles = {
        feature: _parse_flag(e.get(name), feature, name)
        for feature, name in FEATURE_ENV_VARS.items()
    }

    if toggles["vision"] and ENV_VISION_BACKEND not in e:
        raise ValueError(
            "vision_unsupported: no vision model configured — set "
            f"{ENV_VISION_BACKEND} or keep vision off"
        )
    if toggles["lora_adapters"] and ENV_DECIDER_ADAPTER not in e:
        raise ValueError(
            "lora_adapters_unsupported: no decision adapter configured — set "
            f"{ENV_DECIDER_ADAPTER} or keep lora_adapters off"
        )
    if toggles["demo_motion"] and toggles["torque_hold"]:
        raise ValueError(
            "motion_mode_conflict: demo_motion and torque_hold are mutually "
            "exclusive — both assume the motion authority (one commands a "
            "trajectory, one holds torque without moving); enable exactly one"
        )
    return Features(**toggles)


def motion_posture(features: Features) -> str:
    """Decide the app's motion posture from the resolved toggles.

    Returns exactly one of:

    * ``"demo"`` — ``demo_motion`` on: enable motors AND command the scaffold
      trajectory loop.
    * ``"hold"`` — ``torque_hold`` on (``demo_motion`` off): enable motors to
      pin the present pose and hold torque, but command NO trajectory (the V2
      handoff posture — the app holds the robot without moving it).
    * ``"idle"`` — neither on: this app is not the motion authority; the
      deterministic engine remains so (the W1 supervised posture).

    ``demo_motion`` and ``torque_hold`` are mutually exclusive (enforced at
    resolve time with ``motion_mode_conflict``), so at most one of
    ``"demo"``/``"hold"`` can apply; ``"idle"`` is the neither-on default.
    """
    if features.demo_motion:
        return "demo"
    if features.torque_hold:
        return "hold"
    return "idle"


__all__ = [
    "DEMO_ANTENNA_CAP_DEG",
    "DEMO_YAW_CAP_DEG",
    "ENV_DECIDER_ADAPTER",
    "ENV_VISION_BACKEND",
    "FEATURE_ENV_VARS",
    "KNOWN_FEATURES",
    "Features",
    "clamp_amplitude",
    "motion_posture",
    "resolve_features",
]
