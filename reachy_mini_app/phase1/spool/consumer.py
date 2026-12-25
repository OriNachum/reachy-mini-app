"""Read-only spool directory watcher (D5) — STUB.

Design contract: watches the spool dir brought up as an ssh-mount (D5);
READ-ONLY — never writes proposals (the proposer is the only writer);
picks up new proposal files and hands them to the validation bridge.
"""
from __future__ import annotations

from reachy_mini_app.phase1.config import Phase1Config


class SpoolConsumer:
    """READ-ONLY watcher on the spool dir; never writes proposals (D5)."""

    def __init__(self, cfg: Phase1Config) -> None:
        raise NotImplementedError("B-wave: ssh-mount spool watcher (read-only)")

    def start(self) -> None:
        raise NotImplementedError("B-wave: watch loop dispatching proposals to validation_bridge")
