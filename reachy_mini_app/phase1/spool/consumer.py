"""Read-only spool directory watcher (D5).

Design contract: watches the spool dir brought up as an ssh-mount (D5);
READ-ONLY — never writes proposals (the proposer is the only writer);
picks up new proposal files and hands them to the validation bridge
(via an injected dispatch callback; a queue is the default sink).

Read-only enforcement: this module exposes NO proposal-write capability
(structurally asserted in tests/test_phase1_spool.py). The only file
mutation is QUARANTINE: a malformed or unknown-source file is moved
(rename, never deleted) into ``<spool_dir>/drops/`` with its drop name
appended, counted per name and logged by name. Quarantine is not a
proposal write — it removes bad input from the read path without ever
fabricating one.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.spool.proposer import PROPOSAL_SOURCE

LOG = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 0.5

# Named drop reasons (never silent; counted + logged by name).
DROP_MALFORMED = "malformed_proposal"
DROP_UNKNOWN_SOURCE = "unknown_source"
DROP_UNREADABLE = "unreadable_proposal"


@dataclass
class NamedDrop:
    name: str
    path: str = ""
    detail: str = ""


class SpoolConsumer:
    """READ-ONLY watcher on the spool dir; never writes proposals (D5).

    ``dispatch`` is an injectable callback ``dispatch(proposal: dict) ->
    None`` (the validation bridge in production). Without one, valid
    proposals are enqueued on ``self.queue`` for the runtime to drain.
    ``scan_once()`` performs one synchronous pass (unit-test seam);
    ``start()`` runs the same pass on a poll thread until ``stop()``.
    """

    def __init__(
        self,
        cfg: Phase1Config,
        dispatch: Callable[[dict[str, Any]], None] | None = None,
        expected_source: str = PROPOSAL_SOURCE,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not cfg.spool_dir:
            raise ValueError("spool_unconfigured: PHASE1_SPOOL_DIR is not set")
        self.cfg = cfg
        self.spool_dir = cfg.spool_dir
        self._dispatch = dispatch
        self.expected_source = expected_source
        self.poll_interval = float(poll_interval)
        self._sleep = sleep
        self.queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.named_drop_counts: dict[str, int] = {}
        self.named_drops: list[NamedDrop] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Run the watch loop on a daemon thread until stop()."""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="spool-consumer",
                                        daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
            except Exception:  # never raise into the runtime's loops
                LOG.exception("spool scan failed")
            self._sleep(self.poll_interval)

    # -- read path ----------------------------------------------------------

    def scan_once(self) -> list[dict[str, Any]]:
        """One synchronous pass over the spool dir. Returns the proposals
        dispatched this pass. Malformed / unknown-source files are named
        drops and quarantined — never deleted, never executed."""
        dispatched: list[dict[str, Any]] = []
        if not os.path.isdir(self.spool_dir):
            return dispatched
        for name in sorted(os.listdir(self.spool_dir)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(self.spool_dir, name)
            if os.path.isdir(path):
                continue  # drops/ subdir and any other dirs are not proposals
            proposal = self._read_and_validate(path)
            if proposal is not None:
                self._dispatch_proposal(proposal)
                dispatched.append(proposal)
        return dispatched

    def _read_and_validate(self, path: str) -> dict[str, Any] | None:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError) as exc:
            self._named_drop(DROP_UNREADABLE, path, f"{type(exc).__name__}: {exc}")
            self._quarantine(path, DROP_UNREADABLE)
            return None
        problem = _validate_proposal(raw)
        if problem is not None:
            self._named_drop(DROP_MALFORMED, path, f"invalid {problem}")
            self._quarantine(path, DROP_MALFORMED)
            return None
        assert isinstance(raw, dict)
        if raw.get("source") != self.expected_source:
            self._named_drop(DROP_UNKNOWN_SOURCE, path,
                             f"source={raw.get('source')!r} != expected "
                             f"{self.expected_source!r}")
            self._quarantine(path, DROP_UNKNOWN_SOURCE)
            return None
        return raw

    def _dispatch_proposal(self, proposal: dict[str, Any]) -> None:
        if self._dispatch is not None:
            self._dispatch(proposal)
        else:
            self.queue.put(proposal)

    # -- named drops (counted + logged by name; quarantine, never delete) ---

    def _named_drop(self, name: str, path: str, detail: str) -> None:
        self.named_drop_counts[name] = self.named_drop_counts.get(name, 0) + 1
        self.named_drops.append(NamedDrop(name=name, path=path, detail=detail))
        LOG.warning("consumer named drop: %s (%s) %s", name, os.path.basename(path),
                    detail)

    def _quarantine(self, path: str, reason: str) -> None:
        """Move a bad file into <spool_dir>/drops/ under a name carrying the
        drop reason. Rename only — nothing is ever deleted."""
        drops_dir = os.path.join(self.spool_dir, "drops")
        os.makedirs(drops_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(path))[0]
        dest = os.path.join(drops_dir, f"{stem}.{reason}.json")
        counter = 1
        while os.path.exists(dest):
            dest = os.path.join(drops_dir, f"{stem}.{reason}.{counter}.json")
            counter += 1
        os.replace(path, dest)

    # -- read-side drain (queue sink default) --------------------------------

    def drain(self) -> list[dict[str, Any]]:
        """Drain everything currently queued (read-side only)."""
        items: list[dict[str, Any]] = []
        while True:
            try:
                items.append(self.queue.get_nowait())
            except queue.Empty:
                return items


def _validate_proposal(raw: Any) -> str | None:
    """Shape check: id (non-empty str), timestamp (number), source (str),
    decision (object). Returns the offending field name, or None when the
    proposal is well-formed and its source is the expected marker."""
    if not isinstance(raw, dict):
        return "shape"
    proposal_id = raw.get("id")
    if not isinstance(proposal_id, str) or not proposal_id:
        return "id"
    if not isinstance(raw.get("timestamp"), (int, float)):
        return "timestamp"
    source = raw.get("source")
    if not isinstance(source, str) or not source:
        return "source"
    if not isinstance(raw.get("decision"), dict):
        return "decision"
    return None
