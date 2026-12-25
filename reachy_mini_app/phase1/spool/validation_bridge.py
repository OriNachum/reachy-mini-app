"""Proposal -> CM4-limits validation -> daemon command (D5) — STUB.

Design contract, D5 invariants encoded from day one:
1. CM4 limits are the FINAL validator of every proposal.
2. A failed proposal escalates or abstains — it is NEVER executed.
3. Only proposals from the proposer arrive (spool is proposer-only);
   the bridge itself never writes proposals.
"""
from __future__ import annotations

from typing import Any


class ValidationBridge:
    """Validate a proposal against CM4 limits, then issue a daemon HTTP command."""

    def validate(self, proposal: dict[str, Any]) -> bool:
        raise NotImplementedError("B-wave: CM4-limits validation (final validator, D5)")

    def dispatch(self, proposal: dict[str, Any]) -> None:
        raise NotImplementedError(
            "B-wave: daemon HTTP command; failure => escalate/abstain, never execute (D5)"
        )
