"""SpoolPipeline — wires consumer -> validation_bridge -> dry-run sink (B5).

Design contract (D5 + Phase-1 wave B5):

1. The spool loop is READ-ONLY up to the sink: SpoolConsumer picks up
   proposals, ValidationBridge returns an Outcome, and the pipeline
   appends a structured record of what WOULD happen. A validated proposal
   produces a DRY-RUN record (proposal id, decision summary, the
   ``command_for()`` SHAPE, timestamp, status) — never a daemon command.
2. This module has NO execution path: there is no daemon client, no HTTP
   call, and no flag that enables one. ``execute()`` exists only to be
   documented — it ALWAYS raises. Live execution is Phase-4-gated behind
   the shadow gate; the CM4 backend's limits are the final validator.
3. All I/O runs on the consumer's watcher thread (consumer.start()); the
   runtime's 20 ms control tick stays socket-free. The default sink
   appends JSONL under the spool dir (``<spool_dir>/dry-run.jsonl``).
4. Muting pauses validation: while muted, every drained proposal is a
   NAMED drop (``pipeline_muted``) — counted, logged, recorded. Never
   silent, never executed.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from typing import Any, Callable

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.spool.consumer import SpoolConsumer
from reachy_mini_app.phase1.spool.validation_bridge import (
    Outcome,
    OutcomeKind,
    ValidationBridge,
)

LOG = logging.getLogger(__name__)

# The only status a validated proposal may ever carry in this wave.
DRY_RUN_STATUS = "dry-run — execution Phase-4-gated"

# Named drop used while the pipeline is muted (never silent drops).
DROP_MUTED = "pipeline_muted"

# How many recent records state() keeps for the /phase1/status route.
RECENT_TAIL = 20


class JsonlSink:
    """Default sink: appends one JSON object per line to ``path``.

    Thread-safe (the watcher thread writes; status readers only copy).
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()

    def __call__(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")


class SpoolPipeline:
    """consumer -> validation bridge -> dry-run sink.

    Injectables (``consumer_factory``, ``bridge``, ``sink``, ``clock``) let
    tests run on mocks with no network and no threads. In production the
    default factory builds a SpoolConsumer on ``cfg.spool_dir`` and the
    default sink is ``<spool_dir>/dry-run.jsonl``.

    ``start()``/``stop()`` manage the consumer's watcher thread only; the
    runtime's control tick is untouched. ``run_once()`` is the synchronous
    unit-test seam: it drains the consumer queue and processes one batch.
    """

    def __init__(
        self,
        cfg: Phase1Config,
        bridge: ValidationBridge | None = None,
        sink: Callable[[dict[str, Any]], None] | None = None,
        consumer_factory: (
            Callable[[Phase1Config, Callable[[dict[str, Any]], None]], SpoolConsumer]
            | None
        ) = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not cfg.spool_dir:
            raise ValueError("spool_unconfigured: PHASE1_SPOOL_DIR is not set")
        self.cfg = cfg
        self.bridge = bridge if bridge is not None else ValidationBridge()
        self.sink: Callable[[dict[str, Any]], None] = (
            sink if sink is not None else JsonlSink(os.path.join(cfg.spool_dir, "dry-run.jsonl"))
        )
        self.clock = clock if clock is not None else time.time
        self.proposals_seen = 0
        self.counts = {"ok": 0, "reject": 0, "abstain": 0}
        self.muted = False
        self.named_drop_counts: dict[str, int] = {}
        self._recent: deque[dict[str, Any]] = deque(maxlen=RECENT_TAIL)
        factory = consumer_factory if consumer_factory is not None else _default_consumer_factory
        self.consumer = factory(cfg, self._handle_proposal)

    # -- lifecycle (watcher thread only; the tick stays socket-free) --------

    def start(self) -> None:
        """Start the consumer's watcher thread."""
        self.consumer.start()

    def stop(self) -> None:
        """Stop the consumer's watcher thread."""
        self.consumer.stop()

    def mute(self) -> None:
        self.muted = True
        LOG.warning("phase1 pipeline muted — proposals will be named drops")

    def unmute(self) -> None:
        self.muted = False

    # -- processing ----------------------------------------------------------

    def run_once(self) -> list[dict[str, Any]]:
        """One synchronous batch: drain the consumer queue, process each
        proposal. Returns the records written (unit-test seam)."""
        written: list[dict[str, Any]] = []
        for proposal in self.consumer.drain():
            record = self._handle_proposal(proposal)
            if record is not None:
                written.append(record)
        return written

    def _handle_proposal(self, proposal: dict[str, Any]) -> dict[str, Any] | None:
        """Validate one proposal and sink its record. Never raises into the
        watcher thread; never executes anything (D5)."""
        self.proposals_seen += 1
        try:
            if self.muted:
                return self._named_drop_record(DROP_MUTED, proposal)
            outcome = self.bridge.validate(proposal)
            if outcome.ok:
                return self._dry_run_record(proposal)
            return self._outcome_record(outcome, proposal)
        except Exception:  # never raise into the runtime's loops
            LOG.exception("phase1 pipeline failed to process a proposal")
            return None

    # -- records (shapes only; nothing here is ever executed) ----------------

    def _dry_run_record(self, proposal: dict[str, Any]) -> dict[str, Any]:
        decision = proposal.get("decision") or {}
        motion = decision.get("motion") or {}
        record = {
            "proposal_id": proposal.get("id"),
            "timestamp": self.clock(),
            "status": DRY_RUN_STATUS,
            "decision_summary": {
                "has_motion": bool(motion),
                "motion_keys": sorted(motion.keys()),
                "confidence": decision.get("confidence"),
            },
            "command_shape": self.bridge.command_for(proposal),
        }
        self.counts["ok"] += 1
        self._recent.append(record)
        self.sink(record)
        return record

    def _outcome_record(self, outcome: Outcome, proposal: dict[str, Any]) -> dict[str, Any]:
        kind = outcome.kind.value  # "reject" | "abstain"
        record = {
            "proposal_id": proposal.get("id"),
            "timestamp": self.clock(),
            "outcome": kind,
            "reason": outcome.reason,
            "status": f"{kind} — never executed (escalate/abstain, D5)",
        }
        self.counts[kind] += 1
        self._recent.append(record)
        self.sink(record)
        return record

    def _named_drop_record(self, name: str, proposal: dict[str, Any]) -> dict[str, Any]:
        self.named_drop_counts[name] = self.named_drop_counts.get(name, 0) + 1
        record = {
            "proposal_id": proposal.get("id"),
            "timestamp": self.clock(),
            "outcome": "muted",
            "reason": name,
            "status": f"{name} — held while muted, never executed",
        }
        self._recent.append(record)
        self.sink(record)
        LOG.warning("phase1 named drop: %s (%s)", name, proposal.get("id"))
        return record

    # -- phase-4 gate ---------------------------------------------------------

    def execute(self, proposal: dict[str, Any]) -> None:
        """PHASE-4-GATED — structurally unreachable live path.

        This wave has NO execution path: a validated proposal only ever
        produces a dry-run record. This method ALWAYS raises; there is no
        daemon client, no HTTP call, and no flag that turns it on. Live
        execution waits for Phase 4's shadow gate (D5).
        """
        raise RuntimeError(
            "execution is Phase-4-gated (D5): this wave has no live path"
        )

    # -- state for the /phase1/status route ----------------------------------

    def state(self) -> dict[str, Any]:
        consumer_drops = dict(getattr(self.consumer, "named_drop_counts", {}) or {})
        merged = dict(consumer_drops)
        for name, count in self.named_drop_counts.items():
            merged[name] = merged.get(name, 0) + count
        return {
            "phase1": "muted" if self.muted else "running",
            "proposals_seen": self.proposals_seen,
            "counts": dict(self.counts),
            "named_drops": merged,
            "recent": list(self._recent),
        }


def _default_consumer_factory(
    cfg: Phase1Config, dispatch: Callable[[dict[str, Any]], None]
) -> SpoolConsumer:
    return SpoolConsumer(cfg, dispatch=dispatch)


__all__ = [
    "DROP_MUTED",
    "DRY_RUN_STATUS",
    "JsonlSink",
    "SpoolPipeline",
]