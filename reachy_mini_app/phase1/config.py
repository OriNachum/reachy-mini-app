"""Environment/config resolution for the phase1 runtime (design brief section 1).

Config discipline — PRESENCE, not truthiness: a variable counts as "set"
when its NAME is present in the environment, even when its value is the
empty string. Only *leaving a variable unset* falls through to a default.
Secrets (REACHY_REALTIME_API_KEY, D3) therefore expose two fields:
``realtime_api_key_is_set`` (name present?) and ``realtime_api_key``
(value or None). Callers must branch on presence, never on truthiness,
and must never log or print key values.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

ENV_REALTIME_URL = "REACHY_REALTIME_URL"
ENV_REALTIME_API_KEY = "REACHY_REALTIME_API_KEY"
ENV_APP_HOST = "REACHY_APP_HOST"
ENV_MIC_SOURCE = "PHASE1_MIC_SOURCE"
ENV_SPOOL_DIR = "PHASE1_SPOOL_DIR"
ENV_HAT_DIR = "PHASE1_HAT_DIR"

DEFAULT_MIC_SOURCE = "none"


@dataclass(frozen=True)
class Phase1Config:
    """Resolved phase1 configuration.

    ``realtime_api_key_is_set`` records env PRESENCE of
    REACHY_REALTIME_API_KEY (D3); ``realtime_api_key`` is the value or
    None when unset — an empty-string value is present, stored verbatim,
    and never coerced away. The key value must never be logged or printed.
    """

    realtime_url: str | None
    realtime_api_key: str | None
    realtime_api_key_is_set: bool
    app_host: str | None
    mic_source: str
    spool_dir: str | None
    hat_dir: str | None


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

    return Phase1Config(
        realtime_url=e.get(ENV_REALTIME_URL),
        realtime_api_key=key_value,
        realtime_api_key_is_set=key_present,
        app_host=e.get(ENV_APP_HOST),
        mic_source=mic,
        spool_dir=e.get(ENV_SPOOL_DIR),
        hat_dir=e.get(ENV_HAT_DIR),
    )
