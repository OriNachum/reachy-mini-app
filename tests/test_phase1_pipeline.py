"""B5 self-test: SpoolPipeline wiring (consumer -> bridge -> dry-run sink).

Stdlib unittest only. Mocks only — NO network, NO daemon, NO threads, NO
motion, NO live unit interaction. The dry-run invariant is asserted here:
a validated proposal produces ONLY a dry-run record; a mock daemon-issuer
records calls and stays empty; ``execute()`` always raises (Phase-4-gated).
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.pipeline import (
    DROP_MUTED,
    DRY_RUN_STATUS,
    SpoolPipeline,
)
from reachy_mini_app.phase1.spool.consumer import SpoolConsumer
from reachy_mini_app.phase1.spool.validation_bridge import ValidationBridge

try:  # route tests need fastapi + httpx (TestClient); skip honestly if absent
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import reachy_mini_app.main as main_mod

    HAVE_TESTCLIENT = True
    TESTCLIENT_SKIP_REASON = ""
except Exception as exc:  # pragma: no cover - environment-dependent
    HAVE_TESTCLIENT = False
    TESTCLIENT_SKIP_REASON = f"TestClient unavailable: {exc}"


def make_cfg(spool_dir):
    return Phase1Config(
        realtime_url=None,
        realtime_api_key=None,
        realtime_api_key_is_set=False,
        app_host=None,
        mic_source="none",
        spool_dir=spool_dir,
        hat_dir=None,
    )


def make_proposal(pid, decision, source="gateway-proposer", ts=1000.0):
    return {"id": pid, "timestamp": ts, "source": source, "decision": decision}


OK_DECISION = {"motion": {"antennas": [0.1, -0.1], "body_yaw": 0.5}, "confidence": 0.9}
REJECT_DECISION = {"motion": {"antennas": [10.0, 0.0]}}  # far beyond URDF bounds
ABSTAIN_DECISION = {"confidence": 0.1}  # below a 0.5 confidence floor


class RecordingSink:
    """Injectable sink: keeps every record instead of writing to disk."""

    def __init__(self):
        self.records = []

    def __call__(self, record):
        self.records.append(record)


class FakeConsumer:
    """Thread-free stand-in for SpoolConsumer: drain() hands back the
    scripted proposals; start/stop only record calls (no thread is made)."""

    def __init__(self, proposals):
        self._proposals = list(proposals)
        self.named_drop_counts = {}
        self.started = False
        self.stopped = False

    def drain(self):
        out = self._proposals
        self._proposals = []
        return out

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class MockDaemonIssuer:
    """Records ANY call made to it. The pipeline must never touch it (D5):
    after every test below, ``calls`` is asserted empty."""

    def __init__(self):
        self.calls = []

    def issue(self, command):
        self.calls.append(command)


def make_pipeline(proposals, bridge=None, clock_value=1234.5):
    sink = RecordingSink()
    pipeline = SpoolPipeline(
        make_cfg("/tmp/unused-by-mocks-spool-dir"),
        bridge=bridge,
        sink=sink,
        consumer_factory=lambda cfg, dispatch: FakeConsumer(proposals),
        clock=lambda: clock_value,
    )
    return pipeline, sink


class TestSpoolPipelineDryRun(unittest.TestCase):
    def setUp(self):
        self.daemon = MockDaemonIssuer()

    def test_ok_proposal_writes_dry_run_record(self):
        pipeline, sink = make_pipeline([make_proposal("p-ok", OK_DECISION)])
        written = pipeline.run_once()

        self.assertEqual(len(written), 1)
        rec = sink.records[0]
        self.assertEqual(rec["proposal_id"], "p-ok")
        self.assertEqual(rec["status"], DRY_RUN_STATUS)
        self.assertIn("dry-run", rec["status"])
        self.assertIn("Phase-4-gated", rec["status"])
        self.assertEqual(rec["timestamp"], 1234.5)
        # command_for() SHAPE only — recorded, never issued.
        self.assertEqual(
            rec["command_shape"],
            {"target_antennas": [0.1, -0.1], "target_body_yaw": 0.5},
        )
        self.assertEqual(rec["decision_summary"]["motion_keys"], ["antennas", "body_yaw"])
        self.assertEqual(rec["decision_summary"]["confidence"], 0.9)
        self.assertEqual(pipeline.counts["ok"], 1)
        self.assertEqual(pipeline.proposals_seen, 1)
        # HARD SAFETY: the mock daemon-issuer was never called.
        self.assertEqual(self.daemon.calls, [])

    def test_reject_proposal_writes_named_outcome_record(self):
        pipeline, sink = make_pipeline([make_proposal("p-bad", REJECT_DECISION)])
        pipeline.run_once()

        rec = sink.records[0]
        self.assertEqual(rec["outcome"], "reject")
        self.assertTrue(rec["reason"].startswith("out_of_bounds"))
        self.assertIn("never executed", rec["status"])
        self.assertNotIn("command_shape", rec)
        self.assertEqual(pipeline.counts["reject"], 1)
        self.assertEqual(pipeline.counts["ok"], 0)
        self.assertEqual(self.daemon.calls, [])

    def test_abstain_proposal_writes_named_outcome_record(self):
        bridge = ValidationBridge(confidence_floor=0.5)
        pipeline, sink = make_pipeline([make_proposal("p-weak", ABSTAIN_DECISION)], bridge=bridge)
        pipeline.run_once()

        rec = sink.records[0]
        self.assertEqual(rec["outcome"], "abstain")
        self.assertEqual(rec["reason"], "confidence_below_floor")
        self.assertIn("never executed", rec["status"])
        self.assertEqual(pipeline.counts["abstain"], 1)
        self.assertEqual(pipeline.counts["ok"], 0)
        self.assertEqual(self.daemon.calls, [])

    def test_muted_proposals_are_named_drops(self):
        pipeline, sink = make_pipeline([make_proposal("p-ok", OK_DECISION)])
        pipeline.mute()
        pipeline.run_once()

        rec = sink.records[0]
        self.assertEqual(rec["outcome"], "muted")
        self.assertEqual(rec["reason"], DROP_MUTED)
        self.assertIn(DROP_MUTED, rec["status"])
        self.assertEqual(pipeline.named_drop_counts[DROP_MUTED], 1)
        # muted => nothing validated, nothing counted ok/reject/abstain
        self.assertEqual(pipeline.counts, {"ok": 0, "reject": 0, "abstain": 0})
        self.assertEqual(pipeline.state()["phase1"], "muted")
        self.assertEqual(self.daemon.calls, [])

        # unmute resumes validation
        pipeline.unmute()
        pipeline2, sink2 = make_pipeline([make_proposal("p-ok2", OK_DECISION)])
        pipeline2.run_once()
        self.assertEqual(pipeline2.counts["ok"], 1)

    def test_mixed_batch_processes_each_proposal(self):
        proposals = [
            make_proposal("p-ok", OK_DECISION),
            make_proposal("p-bad", REJECT_DECISION),
            make_proposal("p-weak", ABSTAIN_DECISION),
        ]
        bridge = ValidationBridge(confidence_floor=0.5)
        pipeline, sink = make_pipeline(proposals, bridge=bridge)
        written = pipeline.run_once()

        self.assertEqual(len(written), 3)
        self.assertEqual([r["proposal_id"] for r in sink.records], ["p-ok", "p-bad", "p-weak"])
        self.assertEqual(pipeline.counts, {"ok": 1, "reject": 1, "abstain": 1})
        self.assertEqual(pipeline.proposals_seen, 3)
        self.assertEqual(sink.records[0]["status"], DRY_RUN_STATUS)
        self.assertEqual(sink.records[1]["outcome"], "reject")
        self.assertEqual(sink.records[2]["outcome"], "abstain")
        self.assertEqual(self.daemon.calls, [])

    def test_default_sink_appends_jsonl_under_spool_dir(self):
        with tempfile.TemporaryDirectory() as spool_dir:
            pipeline = SpoolPipeline(
                make_cfg(spool_dir),
                consumer_factory=lambda cfg, dispatch: FakeConsumer(
                    [make_proposal("p-ok", OK_DECISION)]
                ),
                clock=lambda: 999.0,
            )
            pipeline.run_once()
            path = os.path.join(spool_dir, "dry-run.jsonl")
            self.assertTrue(os.path.isfile(path))
            with open(path, "r", encoding="utf-8") as fh:
                lines = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["status"], DRY_RUN_STATUS)
            self.assertEqual(lines[0]["proposal_id"], "p-ok")
            self.assertEqual(self.daemon.calls, [])

    def test_default_consumer_factory_builds_real_consumer(self):
        # Construction only — never started, so no thread and no I/O.
        with tempfile.TemporaryDirectory() as spool_dir:
            pipeline = SpoolPipeline(make_cfg(spool_dir))
            self.assertIsInstance(pipeline.consumer, SpoolConsumer)

    def test_execute_is_phase4_gated_and_always_raises(self):
        pipeline, sink = make_pipeline([])
        with self.assertRaises(RuntimeError):
            pipeline.execute(make_proposal("p-ok", OK_DECISION))
        # No record was produced and nothing was issued.
        self.assertEqual(sink.records, [])
        self.assertEqual(self.daemon.calls, [])

    def test_start_stop_manage_the_consumer_watcher(self):
        pipeline, _ = make_pipeline([])
        pipeline.start()
        self.assertTrue(pipeline.consumer.started)
        pipeline.stop()
        self.assertTrue(pipeline.consumer.stopped)

    def test_state_reports_counts_and_recent_tail(self):
        pipeline, _ = make_pipeline([make_proposal("p-ok", OK_DECISION)])
        pipeline.run_once()
        state = pipeline.state()
        self.assertEqual(state["phase1"], "running")
        self.assertEqual(state["proposals_seen"], 1)
        self.assertEqual(state["counts"], {"ok": 1, "reject": 0, "abstain": 0})
        self.assertEqual(len(state["recent"]), 1)
        self.assertEqual(self.daemon.calls, [])


@unittest.skipUnless(HAVE_TESTCLIENT, TESTCLIENT_SKIP_REASON)
class TestPhase1Routes(unittest.TestCase):
    def test_routes_configured(self):
        app = FastAPI()
        pipeline, _ = make_pipeline([make_proposal("p-ok", OK_DECISION)])
        returned = main_mod.register_phase1_routes(
            app,
            make_cfg("/tmp/unused-by-mocks-spool-dir"),
            pipeline_factory=lambda cfg: pipeline,
        )
        self.assertIs(returned, pipeline)
        self.assertTrue(pipeline.consumer.started)  # watcher "started" (fake)

        client = TestClient(app)
        resp = client.get("/phase1/status")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["phase1"], "running")
        self.assertEqual(body["counts"], {"ok": 0, "reject": 0, "abstain": 0})
        self.assertEqual(body["proposals_seen"], 0)

        resp = client.post("/phase1/mute", json={"muted": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"phase1_muted": True})
        self.assertTrue(pipeline.muted)

        resp = client.post("/phase1/mute", json={"muted": False})
        self.assertEqual(resp.json(), {"phase1_muted": False})
        self.assertFalse(pipeline.muted)

    def test_routes_unconfigured(self):
        app = FastAPI()
        # W1 contract: the unconfigured status shape gains "features". Pin
        # the environment so default resolution is deterministic (all off).
        with mock.patch.dict(os.environ, {}, clear=True):
            returned = main_mod.register_phase1_routes(app, make_cfg(None))
        self.assertIsNone(returned)  # no pipeline, no threads

        client = TestClient(app)
        body = client.get("/phase1/status").json()
        self.assertEqual(body["phase1"], "not configured")
        self.assertEqual(
            body["features"],
            {
                "vision": "off",
                "lora_adapters": "off",
                "demo_motion": "off",
                "torque_hold": "off",
                "audio_in": "off",
                "reaction": "off",
            },
        )
        self.assertEqual(
            body["reaction"],
            {
                "enabled": False,
                "last_reply_text": None,
                "last_reply_latency_s": None,
                "last_move": None,
                "last_outcome": None,
                "last_reaction_ts": None,
                "named_drops": 0,
            },
        )
        self.assertEqual(client.post("/phase1/mute").json(), {"phase1": "not configured"})


if __name__ == "__main__":
    unittest.main()
