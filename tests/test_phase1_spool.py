"""B3 self-test: spool seam (proposer + consumer).

Stdlib unittest only, mock transport only — NO network, NO robot.
Covers: round-trip (mock decision -> proposer writes -> consumer reads +
dispatches), the consumer-cannot-write invariant, named drops for
malformed / unknown-source files (quarantined, never deleted), and the
bounded-backoff + named-drop error paths (404 model_not_found /
role_infeasible, 503 backend_unavailable + Retry-After — never a silent
retry storm).
"""

import json
import os
import tempfile
import unittest

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.spool.consumer import (
    DROP_MALFORMED,
    DROP_UNKNOWN_SOURCE,
    SpoolConsumer,
)
from reachy_mini_app.phase1.spool.proposer import (
    MODEL_HEADER,
    PROPOSAL_SOURCE,
    GatewayProposer,
    NamedDrop,
    ProposerDropError,
    derive_gateway_url,
    proposer_for_hat,
)


def make_cfg(spool_dir: str) -> Phase1Config:
    return Phase1Config(
        realtime_url=None,
        realtime_api_key=None,
        realtime_api_key_is_set=False,
        app_host=None,
        mic_source="none",
        spool_dir=spool_dir,
        hat_dir=None,
    )


# The documented response shape (decider.md worked example: choice with
# probabilities/confidence + noul).
MOCK_DECISION = {
    "model": "nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4",
    "answers": {
        "gear": {
            "type": "choice",
            "choice": "worker",
            "confidence": 0.9412,
            "probabilities": {"hand": 0.0258, "worker": 0.9412},
        },
        "urgent": {"type": "noul", "noul": 0.019},
    },
    "usage": {"input_tokens": 299, "output_tokens": 0},
}


class FakeResponse:
    def __init__(self, status_code: int, body=None, headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers if headers is not None else {}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeTransport:
    """Injectable transport mock: records every call, replays responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
            }
        )
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        response = self.responses[index]
        if isinstance(response, Exception):
            raise response
        return response


class RoundTripTests(unittest.TestCase):
    def test_round_trip_proposer_writes_consumer_dispatches(self):
        with tempfile.TemporaryDirectory() as spool:
            transport = FakeTransport([FakeResponse(200, MOCK_DECISION)])
            proposer = GatewayProposer(
                make_cfg(spool),
                gateway_url="http://gateway.example:8000",
                api_key="test-key",
                transport=transport,
            )
            decision = proposer.request_decision(
                "state: pick a gear",
                [{"name": "gear", "type": "choice"}],
            )
            self.assertEqual(decision, MOCK_DECISION)

            # The wire shape: documented path + domain header, body carries
            # no routable model.
            call = transport.calls[0]
            self.assertEqual(call["method"], "POST")
            self.assertEqual(call["url"], "http://gateway.example:8000/v1/systemone")
            self.assertEqual(call["headers"]["X-Lobes-Model"], MODEL_HEADER)
            body = json.loads(call["body"])
            self.assertNotIn("model", body)
            self.assertEqual(body["state"], "state: pick a gear")

            path = proposer.write_proposal(decision)
            self.assertTrue(os.path.exists(path))
            with open(path, encoding="utf-8") as fh:
                proposal = json.load(fh)
            self.assertEqual(proposal["source"], PROPOSAL_SOURCE)
            self.assertTrue(proposal["id"])
            self.assertIsInstance(proposal["timestamp"], (int, float))
            self.assertEqual(proposal["decision"], MOCK_DECISION)

            # Consumer reads it and dispatches (no writes by the consumer).
            received = []
            consumer = SpoolConsumer(make_cfg(spool), dispatch=received.append)
            dispatched = consumer.scan_once()
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(received[0]["decision"], MOCK_DECISION)
            self.assertEqual(received[0]["id"], proposal["id"])
            self.assertEqual(consumer.named_drop_counts, {})

    def test_request_decision_passes_questions_through_byte_identical(self):
        # T3 (guard, passes on old AND new): request_decision serializes
        # questions byte-identically into the body; the questions object is
        # passed through, never reshaped.
        questions = {
            "acknowledge": {
                "type": "choice",
                "instructions": "should the robot acknowledge the user's utterance?",
                "criteria": {
                    "yes": "the utterance is addressed to the robot or clearly warrants a response",
                    "no": "background noise, not addressed to the robot, or does not warrant a response",
                },
            }
        }
        with tempfile.TemporaryDirectory() as spool:
            transport = FakeTransport([FakeResponse(200, MOCK_DECISION)])
            proposer = GatewayProposer(
                make_cfg(spool),
                gateway_url="http://gateway.example:8000",
                transport=transport,
            )
            proposer.request_decision("state: pick", questions)
            raw_body = transport.calls[0]["body"]
            expected = (
                json.dumps({"state": "state: pick", "questions": questions}).encode("utf-8")
            )
            self.assertEqual(raw_body, expected)
            body = json.loads(raw_body)
            self.assertEqual(body["questions"], questions)
            self.assertNotIn("model", body)

    def test_gateway_url_derived_from_realtime_url(self):
        cfg = Phase1Config(
            realtime_url="wss://gateway.example:8000/v1/realtime",
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=None,
        )
        self.assertEqual(derive_gateway_url(cfg.realtime_url), "https://gateway.example:8000")


class ConsumerCannotWriteTests(unittest.TestCase):
    def test_consumer_has_no_write_proposal_capability(self):
        with tempfile.TemporaryDirectory() as spool:
            consumer = SpoolConsumer(make_cfg(spool))
            self.assertFalse(hasattr(consumer, "write_proposal"))
            self.assertFalse(hasattr(SpoolConsumer, "write_proposal"))
            write_attrs = [name for name in dir(consumer) if name.startswith("write")]
            self.assertEqual(write_attrs, [])
            # Positive control: the proposer IS the writer.
            self.assertTrue(hasattr(GatewayProposer, "write_proposal"))

    def test_consumer_default_sink_is_a_queue(self):
        with tempfile.TemporaryDirectory() as spool:
            consumer = SpoolConsumer(make_cfg(spool))
            self.assertIsNotNone(consumer.queue)


class NamedDropTests(unittest.TestCase):
    def _write_file(self, spool: str, name: str, payload) -> str:
        path = os.path.join(spool, name)
        with open(path, "w", encoding="utf-8") as fh:
            if isinstance(payload, str):
                fh.write(payload)
            else:
                json.dump(payload, fh)
        return path

    def test_malformed_proposal_is_named_dropped_and_quarantined(self):
        with tempfile.TemporaryDirectory() as spool:
            bad = self._write_file(spool, "bad.json", {"id": "", "nope": True})
            consumer = SpoolConsumer(make_cfg(spool))
            consumer.scan_once()
            self.assertEqual(consumer.named_drop_counts.get(DROP_MALFORMED), 1)
            self.assertEqual([d.name for d in consumer.named_drops], [DROP_MALFORMED])
            # Never deleted: the file is quarantined under drops/.
            self.assertFalse(os.path.exists(bad))
            quarantined = os.path.join(spool, "drops", f"bad.{DROP_MALFORMED}.json")
            self.assertTrue(os.path.exists(quarantined))
            with open(quarantined, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"id": "", "nope": True})

    def test_unparsable_file_is_named_dropped_not_deleted(self):
        with tempfile.TemporaryDirectory() as spool:
            bad = self._write_file(spool, "junk.json", "{not json")
            consumer = SpoolConsumer(make_cfg(spool))
            consumer.scan_once()
            self.assertEqual(consumer.named_drop_counts.get("unreadable_proposal"), 1)
            self.assertTrue(
                os.path.exists(os.path.join(spool, "drops", "junk.unreadable_proposal.json"))
            )
            self.assertTrue(os.path.exists(bad) is False)

    def test_unknown_source_is_named_dropped(self):
        with tempfile.TemporaryDirectory() as spool:
            foreign = {
                "id": "abc123",
                "timestamp": 1.0,
                "source": "someone-elses-writer",
                "decision": {"answers": {}},
            }
            path = self._write_file(spool, "foreign.json", foreign)
            received = []
            consumer = SpoolConsumer(make_cfg(spool), dispatch=received.append)
            consumer.scan_once()
            self.assertEqual(consumer.named_drop_counts.get(DROP_UNKNOWN_SOURCE), 1)
            self.assertEqual(received, [])  # never dispatched
            self.assertFalse(os.path.exists(path))
            self.assertTrue(
                os.path.exists(os.path.join(spool, "drops", f"foreign.{DROP_UNKNOWN_SOURCE}.json"))
            )


class ErrorPathTests(unittest.TestCase):
    def test_503_retry_after_is_bounded_backoff_then_named_drop(self):
        sleeps = []
        transport = FakeTransport(
            [
                FakeResponse(503, {"code": "backend_unavailable"}, headers={"Retry-After": "2"}),
            ]
        )
        proposer = GatewayProposer(
            make_cfg(None),
            gateway_url="http://gateway.example:8000",
            transport=transport,
            max_attempts=3,
            backoff_base_seconds=0.5,
            max_backoff_seconds=30.0,
            sleep=sleeps.append,
        )
        with self.assertRaises(ProposerDropError) as ctx:
            proposer.request_decision("state", [])
        drop = ctx.exception.drop
        self.assertIsInstance(drop, NamedDrop)
        self.assertEqual(drop.name, "backend_unavailable")
        # NO retry storm: exactly max_attempts calls, bounded.
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(len(sleeps), 3)
        self.assertTrue(all(0 < s <= 30.0 for s in sleeps))
        # Retry-After honoured: first backoff is at least the header value.
        self.assertGreaterEqual(sleeps[0], 2.0)
        self.assertEqual([d.name for d in proposer.named_drops], ["backend_unavailable"])

    def test_404_model_not_found_is_never_retried(self):
        transport = FakeTransport([FakeResponse(404, {"code": "model_not_found"})])
        proposer = GatewayProposer(
            make_cfg(None),
            gateway_url="http://gateway.example:8000",
            transport=transport,
            max_attempts=5,
            sleep=lambda _s: None,
        )
        with self.assertRaises(ProposerDropError) as ctx:
            proposer.request_decision("state", [])
        self.assertEqual(ctx.exception.drop.name, "model_not_found")
        self.assertEqual(len(transport.calls), 1)  # permanent: one attempt
        self.assertEqual([d.name for d in proposer.named_drops], ["model_not_found"])

    def test_404_role_infeasible_is_never_retried(self):
        transport = FakeTransport([FakeResponse(404, {"code": "role_infeasible"})])
        proposer = GatewayProposer(
            make_cfg(None),
            gateway_url="http://gateway.example:8000",
            transport=transport,
            max_attempts=5,
            sleep=lambda _s: None,
        )
        with self.assertRaises(ProposerDropError) as ctx:
            proposer.request_decision("state", [])
        self.assertEqual(ctx.exception.drop.name, "role_infeasible")
        self.assertEqual(len(transport.calls), 1)

    def test_transport_error_is_bounded_not_a_storm(self):
        transport = FakeTransport([ConnectionError("boom")])
        proposer = GatewayProposer(
            make_cfg(None),
            gateway_url="http://gateway.example:8000",
            transport=transport,
            max_attempts=3,
            sleep=lambda _s: None,
        )
        with self.assertRaises(ProposerDropError) as ctx:
            proposer.request_decision("state", [])
        self.assertEqual(ctx.exception.drop.name, "backend_unavailable")
        self.assertEqual(len(transport.calls), 3)

    def test_api_key_never_leaks_into_drop_records(self):
        transport = FakeTransport([FakeResponse(503, {"code": "backend_unavailable"})])
        proposer = GatewayProposer(
            make_cfg(None),
            gateway_url="http://gateway.example:8000",
            api_key="super-secret-key",
            transport=transport,
            max_attempts=2,
            sleep=lambda _s: None,
        )
        with self.assertRaises(ProposerDropError):
            proposer.request_decision("state", [])
        blob = json.dumps([d.__dict__ for d in proposer.named_drops]) + str(
            [d for d in proposer.named_drops]
        )
        self.assertNotIn("super-secret-key", blob)
        # The key travels to the transport in-process only (header present).
        self.assertEqual(transport.calls[0]["headers"]["Authorization"], "Bearer super-secret-key")


class TestDeciderDomainSeam(unittest.TestCase):
    """The §10 R-LORA seam: a hat's decider_domain threads into the proposer.

    GatewayProposer accepts an explicit decider_domain and stamps it on the
    X-Lobes-Model header (default ``general`` — backward compatible); the
    /v1/systemone wire body stays byte-identical. proposer_for_hat builds a
    proposer from a loaded hat config, threading its decider_domain. Mock
    transport only — NO network.
    """

    def test_default_domain_is_general_backward_compatible(self):
        with tempfile.TemporaryDirectory() as spool:
            transport = FakeTransport([FakeResponse(200, MOCK_DECISION)])
            proposer = GatewayProposer(
                make_cfg(spool),
                gateway_url="http://gateway.example:8000",
                transport=transport,
            )
            proposer.request_decision("state", [{"name": "q", "type": "choice"}])
            call = transport.calls[0]
            self.assertEqual(call["headers"]["X-Lobes-Model"], MODEL_HEADER)
            self.assertEqual(MODEL_HEADER, "decider:general")

    def test_explicit_domain_is_stamped_on_header(self):
        with tempfile.TemporaryDirectory() as spool:
            transport = FakeTransport([FakeResponse(200, MOCK_DECISION)])
            proposer = GatewayProposer(
                make_cfg(spool),
                decider_domain="reachy-v1",
                gateway_url="http://gateway.example:8000",
                transport=transport,
            )
            proposer.request_decision("state", [{"name": "q", "type": "choice"}])
            self.assertEqual(transport.calls[0]["headers"]["X-Lobes-Model"], "decider:reachy-v1")

    def test_body_unchanged_with_custom_domain(self):
        # The wire body carries no routable model regardless of the domain.
        with tempfile.TemporaryDirectory() as spool:
            transport = FakeTransport([FakeResponse(200, MOCK_DECISION)])
            proposer = GatewayProposer(
                make_cfg(spool),
                decider_domain="reachy-v1",
                gateway_url="http://gateway.example:8000",
                transport=transport,
            )
            proposer.request_decision("state: x", [{"name": "gear", "type": "choice"}])
            body = json.loads(transport.calls[0]["body"])
            self.assertNotIn("model", body)
            self.assertEqual(body["state"], "state: x")

    def test_seam_function_threads_hat_domain_into_proposer(self):
        # proposer_for_hat: a loaded hat config's decider_domain reaches the
        # proposer's header.
        with tempfile.TemporaryDirectory() as spool:
            transport = FakeTransport([FakeResponse(200, MOCK_DECISION)])
            hat_config = {"tag": "specialist", "decider_domain": "reachy-v1"}
            proposer = proposer_for_hat(
                make_cfg(spool),
                hat_config,
                gateway_url="http://gateway.example:8000",
                transport=transport,
            )
            proposer.request_decision("state", [{"name": "q", "type": "choice"}])
            self.assertEqual(transport.calls[0]["headers"]["X-Lobes-Model"], "decider:reachy-v1")

    def test_seam_function_default_hat_domain_is_general(self):
        with tempfile.TemporaryDirectory() as spool:
            transport = FakeTransport([FakeResponse(200, MOCK_DECISION)])
            hat_config = {"tag": "chef", "decider_domain": "general"}
            proposer = proposer_for_hat(
                make_cfg(spool),
                hat_config,
                gateway_url="http://gateway.example:8000",
                transport=transport,
            )
            proposer.request_decision("state", [{"name": "q", "type": "choice"}])
            self.assertEqual(transport.calls[0]["headers"]["X-Lobes-Model"], MODEL_HEADER)


if __name__ == "__main__":
    unittest.main()
