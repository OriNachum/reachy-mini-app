"""Tests for the Thor app-supervision unit (deploy/reachy-app.service).

D-M3 makes the app a supervised systemd service (Restart=on-failure + boot
autostart). These tests are HERMETIC — no robot, no Thor, no network. They
check the unit's required directives and the operator's standing security
invariant (no hardcoded IP/URL — the daemon host lives in the env file, i.e.
config-only). Live behaviour is validated on Thor at install (gated).
"""

from __future__ import annotations

import re
from pathlib import Path

_UNIT = Path(__file__).resolve().parent.parent / "deploy" / "reachy-app.service"


def test_unit_exists():
    assert _UNIT.is_file(), "deploy/reachy-app.service must exist"


def test_unit_is_a_supervised_oneshot_style_service():
    text = _UNIT.read_text()
    assert "Type=simple" in text
    # The operator's D-M3 spec: crash -> restart, with a bounded retry rate.
    assert "Restart=on-failure" in text
    assert "RestartSec=" in text
    # Boot autostart as a *user* service (thor; linger enabled) — default.target,
    # not the system multi-user.target.
    assert "WantedBy=default.target" in text
    # Graceful stop (the app's finally path does the SDK turn-off).
    assert "TimeoutStopSec=" in text


def test_unit_wires_config_and_media_prereq():
    text = _UNIT.read_text()
    # The app's config (incl. REACHY_APP_HOST) comes from the env file — config,
    # not a literal in the unit.
    assert "EnvironmentFile=%h/.config/reachy-app/reachy-app.env" in text
    # GST_PLUGIN_PATH is a media-stack prereq that is NOT in the env file.
    assert "Environment=GST_PLUGIN_PATH=/usr/local/lib/gstreamer-1.0" in text
    # Direct venv python so systemd supervises the real app process.
    assert "ExecStart=%h/reachy-mini-app/.venv/bin/python -m reachy_mini_app.main" in text
    assert "WorkingDirectory=%h/reachy-mini-app" in text


def test_unit_has_no_hardcoded_ip_or_url():
    # Operator directive: "We don't hardcode IP — only config." The daemon host
    # is in the env file; the unit carries no network literal.
    text = _UNIT.read_text()
    assert "http://" not in text
    assert "https://" not in text
    # No IPv4 dotted-quad literal anywhere (Documentation paths are file: refs).
    assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text)


def test_unit_is_supervision_not_motion():
    # The unit only runs the app; it must not itself command motion or wake.
    text = _UNIT.read_text().lower()
    assert "wake_up" not in text
    assert "/api/move/" not in text
