"""Gateway decider proposer — the spool's only writer (D4) — STUB.

Design contract (D4): the decider host is orin; the proposer targets the
GATEWAY POST /v1/systemone with header X-Lobes-Model: decider:general
(the gateway forwards a decider-host domain once to the verified mesh
member announcing it). The answer is a structured decision, not prose;
on success the proposer writes the proposal into the spool (proposer-
only writer, D5). Error handling: 404 model_not_found / role_infeasible
and 503 backend_unavailable with Retry-After -> backoff + named drop,
never a silent retry storm.
"""
from __future__ import annotations

from typing import Any

from reachy_mini_app.phase1.config import Phase1Config


class GatewayProposer:
    """Ask the gateway for a decision (D4) and write proposals into the spool."""

    def __init__(self, cfg: Phase1Config) -> None:
        raise NotImplementedError("B-wave: gateway client with X-Lobes-Model: decider:general")

    def request_decision(self, state: str, questions: list[dict[str, Any]]) -> dict[str, Any]:
        raise NotImplementedError("B-wave: POST /v1/systemone; structured decision out")

    def write_proposal(self, decision: dict[str, Any]) -> None:
        raise NotImplementedError("B-wave: spool write (proposer-only writer, D5)")
