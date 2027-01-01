"""Environment/config resolution for the phase1 runtime (design brief section 1).

Config discipline — PRESENCE, not truthiness: a variable counts as "set"
when its NAME is present in the environment, even when its value is the
empty string. Only *leaving a variable unset* falls through to a default.
Secrets (REACHY_REALTIME_API_KEY, D3) therefore expose two fields:
``realtime_api_key_is_set`` (name present?) and ``realtime_api_key``
(value or None). Callers must branch on presence, never on truthiness,
and must never log or print key values.

Numeric configs (PHASE1_VISION_SAMPLE_HZ, PHASE1_VISION_TIMEOUT_S) are
parsed with a try/except that falls back to the default on an unset,
unparseable, or non-positive value — a mis-set number must never crash
the runtime.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

ENV_REALTIME_URL = "REACHY_REALTIME_URL"
ENV_REALTIME_API_KEY = "REACHY_REALTIME_API_KEY"
ENV_APP_HOST = "REACHY_APP_HOST"
ENV_MIC_SOURCE = "PHASE1_MIC_SOURCE"
ENV_AUDIO_SAMPLE_HZ = "PHASE1_AUDIO_SAMPLE_HZ"
ENV_SPOOL_DIR = "PHASE1_SPOOL_DIR"
ENV_HAT_DIR = "PHASE1_HAT_DIR"
ENV_HAT_TAG = "PHASE1_HAT_TAG"

# Daemon HTTP base URL for the reaction motion executor and the voice-out
# sound backend. Reuse the session's resolved daemon base URL (REACHY_APP_HOST
# pin via phase1/session.py parse_host_pin) when a pin is set; otherwise this
# knob (PHASE1_ROBOT_DAEMON_URL, config-driven, no default IP literal) is the
# fallback. Unset -> None (no daemon HTTP motion/sound path).
ENV_ROBOT_DAEMON_URL = "PHASE1_ROBOT_DAEMON_URL"

ENV_VISION_BACKEND = "PHASE1_VISION_BACKEND"
ENV_VISION_TIMEOUT = "PHASE1_VISION_TIMEOUT_S"

DEFAULT_MIC_SOURCE = "none"
DEFAULT_AUDIO_SAMPLE_HZ = 10.0
DEFAULT_VISION_SAMPLE_HZ = 0.2
# Nemotron-VL vision inference measured ~10.5 s end-to-end for a 720p frame
# (2026-12-29, Thor -> gateway -> mjolnir worker); the prior 10 s client
# default timed out every sample by a ~0.5 s margin. ~3x headroom here;
# operators may override with PHASE1_VISION_TIMEOUT_S.
DEFAULT_VISION_TIMEOUT_S = 30.0


@dataclass(frozen=True)
class Phase1Config:
    """Resolved phase1 configuration.

    ``realtime_api_key_is_set`` records env PRESENCE of
    REACHY_REALTIME_API_KEY (D3); ``realtime_api_key`` is the value or
    None when unset — an empty-string value is present, stored verbatim,
    and never coerced away. The key value must never be logged or printed.

    ``vision_url`` records env PRESENCE of PHASE1_VISION_BACKEND (the
    vision gateway backend); only unset falls through to None.
    ``vision_api_key_is_set`` records env PRESENCE of
    REACHY_REALTIME_API_KEY — the bearer source is the realtime key, i.e.
    documented reuse of the same gateway, never a separate secret.

    ``vision_timeout`` is the per-request vision-backend timeout in seconds
    (PHASE1_VISION_TIMEOUT_S); unset or unparseable falls through to
    DEFAULT_VISION_TIMEOUT_S. It must exceed the measured VLM inference
    latency or every sample times out.
    """

    realtime_url: str | None
    realtime_api_key: str | None
    realtime_api_key_is_set: bool
    app_host: str | None
    mic_source: str
    spool_dir: str | None
    hat_dir: str | None
    audio_sample_hz: float = DEFAULT_AUDIO_SAMPLE_HZ
    hat_tag: str | None = None
    vision_url: str | None = None
    vision_api_key_is_set: bool = False
    vision_timeout: float = DEFAULT_VISION_TIMEOUT_S
    robot_daemon_url: str | None = None


def resolve(env: Mapping[str, str] | None = None) -> Phase1Config:
    """Resolve phase1 config from the environment.

    ``env`` defaults to ``os.environ``; tests inject their own mapping.
    Each variable is read by PRESENCE (name in env), not by value
    truthiness: set-but-empty stays set-and-empty; only unset falls
    through to a default (mic_source -> "none").
    """
    e: Mapping[str, str] = os.environ if env is None else env

    key_present = ENV_REALTIME_API_KEY in e
    key_value = e[ENV_REALTIME_API_KEY] if key_present else None

    mic = e[ENV_MIC_SOURCE] if ENV_MIC_SOURCE in e else DEFAULT_MIC_SOURCE

    raw_audio_hz = e.get(ENV_AUDIO_SAMPLE_HZ)
    try:
        audio_sample_hz = (
            float(raw_audio_hz) if raw_audio_hz is not None else DEFAULT_AUDIO_SAMPLE_HZ
        )
    except (TypeError, ValueError):
        audio_sample_hz = DEFAULT_AUDIO_SAMPLE_HZ
    if audio_sample_hz <= 0:
        # A non-positive sample rate would starve the loop; treat it as
        # mis-set and fall back to the default rather than crash the lane.
        audio_sample_hz = DEFAULT_AUDIO_SAMPLE_HZ

    vision_url = e.get(ENV_VISION_BACKEND)
    vision_api_key_is_set = key_present  # bearer source = same gateway key

    raw_timeout = e.get(ENV_VISION_TIMEOUT)
    try:
        vision_timeout = float(raw_timeout) if raw_timeout is not None else DEFAULT_VISION_TIMEOUT_S
    except (TypeError, ValueError):
        vision_timeout = DEFAULT_VISION_TIMEOUT_S
    if vision_timeout <= 0:
        # A non-positive timeout would make urlopen misbehave; treat it as
        # mis-set and fall back to the default rather than crash the lane.
        vision_timeout = DEFAULT_VISION_TIMEOUT_S

    return Phase1Config(
        realtime_url=e.get(ENV_REALTIME_URL),
        realtime_api_key=key_value,
        realtime_api_key_is_set=key_present,
        app_host=e.get(ENV_APP_HOST),
        mic_source=mic,
        audio_sample_hz=audio_sample_hz,
        spool_dir=e.get(ENV_SPOOL_DIR),
        hat_dir=e.get(ENV_HAT_DIR),
        hat_tag=e.get(ENV_HAT_TAG),
        vision_url=vision_url,
        vision_api_key_is_set=vision_api_key_is_set,
        vision_timeout=vision_timeout,
        robot_daemon_url=e.get(ENV_ROBOT_DAEMON_URL),
    )
