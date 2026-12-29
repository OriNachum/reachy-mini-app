"""Wave B phase1 vision consumer tests — mocks only, ZERO live calls.

Covers the required API surface (SPEC items 1-5): VisionClient happy path +
named failures (gateway_error / timeout / auth_missing / bad_response), the
key-never-in-exception discipline, VisionWorker sampling bound + clamp,
frame_source_unavailable degradation, the /phase1/status vision block shape,
the default-off invariant, and the observation-only import invariant.

The transport is injected everywhere, so no socket/HTTP/daemon/gateway call
ever happens in this file.
"""

from __future__ import annotations

import json
import os
import socket
import unittest
import urllib.error
from unittest import mock

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.features import Features
from reachy_mini_app.phase1.vision import (
    DEFAULT_SAMPLE_HZ,
    FrameSource,
    SdkFrameSource,
    VisionAuthMissingError,
    VisionBadResponseError,
    VisionClient,
    VisionGatewayError,
    VisionTimeoutError,
    VisionWorker,
)
from reachy_mini_app.phase1.vision.client import DEFAULT_MODEL, DEFAULT_PROMPT
from reachy_mini_app.phase1.vision.worker import TEXT_MAX
from reachy_mini_app.main import (
    _disabled_vision_block,
    _start_vision_worker,
    _vision_block,
    register_phase1_routes,
)

KEY = "sk-vision-test-secret-do-not-log"
JPEG = b"\xff\xd8\xff\xe0 fake-jpeg"


class FakeTransport:
    """Injectable (url, headers, body, timeout) -> (status, body)."""

    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, body, timeout))
        if self.exc is not None:
            raise self.exc
        return self.response


class FakeClient:
    """Injectable VisionClient stand-in returning a fixed outcome."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    def describe_image(self, jpeg_bytes, prompt=DEFAULT_PROMPT):
        self.calls.append((jpeg_bytes, prompt))
        return dict(self.outcome)


class BoomClient:
    """Injectable VisionClient stand-in that raises a typed failure."""

    def __init__(self, exc):
        self.exc = exc

    def describe_image(self, jpeg_bytes, prompt=DEFAULT_PROMPT):
        raise self.exc


class FakeSource:
    def __init__(self, jpeg):
        self.jpeg = jpeg

    def get_jpeg(self):
        return self.jpeg


class FakeWorker:
    def __init__(self, snap):
        self._snap = snap

    def snapshot(self):
        return dict(self._snap)


class FakePipeline:
    def start(self):
        pass

    def state(self):
        return {"phase1": "running"}


class FakeSettingsApp:
    """Minimal stand-in for the settings app: records route handlers."""

    def __init__(self):
        self.routes = {}

    def get(self, path):
        def deco(fn):
            self.routes[("GET", path)] = fn
            return fn

        return deco

    def post(self, path):
        def deco(fn):
            self.routes[("POST", path)] = fn
            return fn

        return deco


# --------------------------------------------------------------------------
# VisionClient
# --------------------------------------------------------------------------


class TestVisionClient(unittest.TestCase):
    def test_happy_path_outcome_and_request_shape(self):
        body = json.dumps(
            {
                "choices": [{"message": {"content": "A cat on a mat"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            }
        ).encode("utf-8")
        transport = FakeTransport(response=(200, body))
        client = VisionClient(
            "http://gw.local", lambda: KEY, transport=transport, model=DEFAULT_MODEL
        )
        outcome = client.describe_image(JPEG, prompt="What is in this image?")
        self.assertEqual(
            outcome,
            {
                "ok": True,
                "text": "A cat on a mat",
                "finish_reason": "stop",
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        )
        # Request shape: OpenAI-shaped, image as data: URL, bearer present.
        url, headers, req_body, timeout = transport.calls[0]
        self.assertEqual(url, "http://gw.local/v1/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(headers["Content-Type"], "application/json")
        payload = json.loads(req_body)
        self.assertEqual(payload["model"], DEFAULT_MODEL)
        content = payload["messages"][0]["content"]
        image_part = [p for p in content if p.get("type") == "image_url"][0]
        self.assertTrue(image_part["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        text_part = [p for p in content if p.get("type") == "text"][0]
        self.assertEqual(text_part["text"], "What is in this image?")
        self.assertEqual(timeout, client.timeout)

    def test_auth_missing_no_key_no_transport_call(self):
        transport = FakeTransport(response=(200, b"{}"))
        client = VisionClient("http://gw.local", lambda: None, transport=transport)
        with self.assertRaises(VisionAuthMissingError):
            client.describe_image(JPEG)
        self.assertEqual(transport.calls, [])

    def test_gateway_error_http_500(self):
        transport = FakeTransport(response=(500, b'{"error":"overloaded"}'))
        client = VisionClient("http://gw.local", lambda: KEY, transport=transport)
        with self.assertRaises(VisionGatewayError) as ctx:
            client.describe_image(JPEG)
        self.assertIn("HTTP 500", str(ctx.exception))

    def test_transport_failure_is_gateway_error(self):
        transport = FakeTransport(exc=urllib.error.URLError("connection refused"))
        client = VisionClient("http://gw.local", lambda: KEY, transport=transport)
        with self.assertRaises(VisionGatewayError):
            client.describe_image(JPEG)

    def test_timeout_is_typed_timeout_error(self):
        transport = FakeTransport(exc=socket.timeout("connect timed out"))
        client = VisionClient("http://gw.local", lambda: KEY, transport=transport)
        with self.assertRaises(VisionTimeoutError):
            client.describe_image(JPEG)

    def test_bad_response_not_json(self):
        transport = FakeTransport(response=(200, b"not json at all"))
        client = VisionClient("http://gw.local", lambda: KEY, transport=transport)
        with self.assertRaises(VisionBadResponseError):
            client.describe_image(JPEG)

    def test_bad_response_missing_choices(self):
        transport = FakeTransport(response=(200, b'{"ok": true}'))
        client = VisionClient("http://gw.local", lambda: KEY, transport=transport)
        with self.assertRaises(VisionBadResponseError):
            client.describe_image(JPEG)

    def test_key_never_in_exception_text(self):
        def boom(url, headers, body, timeout):
            raise urllib.error.URLError(f"upstream refused {KEY}")

        client = VisionClient("http://gw.local", lambda: KEY, transport=boom)
        with self.assertRaises(VisionGatewayError) as ctx:
            client.describe_image(JPEG)
        text = str(ctx.exception)
        self.assertNotIn(KEY, text)
        self.assertIn("REDACTED", text)


# --------------------------------------------------------------------------
# VisionWorker
# --------------------------------------------------------------------------


class TestVisionWorker(unittest.TestCase):
    def _make(self, sample_hz=None, source_jpeg=JPEG, client_outcome=None):
        source = FakeSource(source_jpeg)
        if client_outcome is None:
            client_outcome = {"ok": True, "text": "ok-text"}
        client = FakeClient(client_outcome)
        return VisionWorker(source, client, sample_hz=sample_hz), source, client

    def test_sample_hz_clamp_up_to_one(self):
        w, _, _ = self._make(sample_hz=5.0)
        self.assertEqual(w.sample_hz, 1.0)

    def test_sample_hz_clamp_negative_to_zero(self):
        w, _, _ = self._make(sample_hz=-3.0)
        self.assertEqual(w.sample_hz, 0.0)

    def test_sample_hz_default_zero_point_two(self):
        w, _, _ = self._make(sample_hz=None)
        self.assertEqual(w.sample_hz, DEFAULT_SAMPLE_HZ)

    def test_sample_hz_from_env_default_when_unset(self):
        with mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop("PHASE1_VISION_SAMPLE_HZ", None)
            w, _, _ = self._make(sample_hz=None)
            self.assertEqual(w.sample_hz, DEFAULT_SAMPLE_HZ)

    def test_tick_records_ok_outcome(self):
        w, source, client = self._make()
        w._tick()
        snap = w.snapshot()
        self.assertEqual(snap["last_outcome"], "ok")
        self.assertEqual(snap["observations_count"], 1)
        self.assertEqual(snap["observations"][0]["text"], "ok-text")
        self.assertEqual(snap["counts"]["ok"], 1)
        # observability: the successful description is surfaced, and a success
        # leaves no stale failure name.
        self.assertEqual(snap["last_text"], "ok-text")
        self.assertIsNone(snap["last_failure"])
        self.assertEqual(source.jpeg, JPEG)  # frame was consumed

    def test_tick_records_frame_source_unavailable_no_crash(self):
        w, source, client = self._make(source_jpeg=None)
        w._tick()
        snap = w.snapshot()
        self.assertEqual(snap["last_outcome"], "frame_source_unavailable")
        self.assertEqual(snap["last_failure"], "frame_source_unavailable")
        self.assertEqual(snap["counts"]["frame_source_unavailable"], 1)
        self.assertEqual(client.calls, [])  # client never invoked

    def test_tick_records_client_failure_no_crash(self):
        w, source, _ = self._make(client_outcome=None)
        w._client = BoomClient(VisionGatewayError("gateway_error: down"))
        w._tick()
        snap = w.snapshot()
        self.assertEqual(snap["last_outcome"], "failure")
        self.assertEqual(snap["last_failure"], "VisionGatewayError")
        self.assertEqual(snap["counts"]["failure"], 1)

    def test_last_failure_cleared_on_success(self):
        # Regression guard for the stale-last_failure defect: a failure sets
        # the name; a subsequent success clears it so the status surface stays
        # self-consistent (last_outcome=ok => last_failure=None).
        w, _, _ = self._make(source_jpeg=None)
        w._tick()
        self.assertEqual(w.snapshot()["last_failure"], "frame_source_unavailable")
        w._frame_source.jpeg = JPEG  # supply a frame so the next tick succeeds
        w._tick()
        snap = w.snapshot()
        self.assertEqual(snap["last_outcome"], "ok")
        self.assertIsNone(snap["last_failure"])
        self.assertEqual(snap["last_text"], "ok-text")

    def test_last_text_persists_across_failure(self):
        # last_text is the last *successful* description; it must survive a
        # later failure (last_outcome disambiguates freshness for the reader).
        w, _, _ = self._make()
        w._tick()
        self.assertEqual(w.snapshot()["last_text"], "ok-text")
        w._client = BoomClient(VisionGatewayError("gateway_error: down"))
        w._tick()
        snap = w.snapshot()
        self.assertEqual(snap["last_outcome"], "failure")
        self.assertEqual(snap["last_failure"], "VisionGatewayError")
        self.assertEqual(snap["last_text"], "ok-text")  # persisted, not cleared

    def test_last_text_bounded_to_text_max(self):
        # The status endpoint is network-exposed; last_text must stay bounded.
        long_text = "x" * (TEXT_MAX + 50)
        w, _, _ = self._make(client_outcome={"ok": True, "text": long_text})
        w._tick()
        snap = w.snapshot()
        self.assertEqual(snap["last_text"], "x" * TEXT_MAX)
        self.assertEqual(len(snap["last_text"]), TEXT_MAX)

    def test_sdk_frame_source_none_manager(self):
        src = SdkFrameSource(None)
        self.assertIsNone(src.get_jpeg())

    def test_stop_is_bounded(self):
        w, _, _ = self._make(sample_hz=1.0)
        w.start()
        self.assertIsNotNone(w._thread)
        w.stop(timeout=5.0)
        self.assertIsNone(w._thread)


# --------------------------------------------------------------------------
# Wiring / status surface
# --------------------------------------------------------------------------


class TestVisionStatus(unittest.TestCase):
    def test_disabled_block_shape(self):
        block = _disabled_vision_block()
        self.assertEqual(
            block,
            {
                "enabled": False,
                "backend_set": False,
                "sample_hz": DEFAULT_SAMPLE_HZ,
                "last_outcome": None,
                "last_failure": None,
                "last_text": None,
                "observations_count": 0,
            },
        )

    def test_vision_block_from_worker(self):
        worker = FakeWorker(
            {
                "sample_hz": 0.5,
                "last_outcome": "ok",
                "last_failure": None,
                "last_text": "a cat on a mat",
                "observations_count": 3,
            }
        )
        block = _vision_block(worker)
        self.assertEqual(
            block,
            {
                "enabled": True,
                "backend_set": True,
                "sample_hz": 0.5,
                "last_outcome": "ok",
                "last_failure": None,
                "last_text": "a cat on a mat",
                "observations_count": 3,
            },
        )

    def test_vision_block_none_is_disabled(self):
        self.assertEqual(_vision_block(None), _disabled_vision_block())

    def test_default_off_no_worker_disabled_block(self):
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=None,
        )
        features = Features(vision=False, lora_adapters=False, demo_motion=False)
        self.assertIsNone(_start_vision_worker(cfg, features, object()))
        self.assertEqual(_vision_block(None), _disabled_vision_block())

    def test_vision_on_without_backend_starts_no_worker(self):
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=None,
            vision_url=None,
        )
        features = Features(vision=True, lora_adapters=False, demo_motion=False)
        self.assertIsNone(_start_vision_worker(cfg, features, object()))

    def test_register_phase1_routes_adds_vision_block(self):
        app = FakeSettingsApp()
        features = Features(vision=False, lora_adapters=False, demo_motion=False)
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir="/spool",
            hat_dir=None,
        )
        register_phase1_routes(
            app,
            cfg,
            pipeline_factory=lambda cfg: FakePipeline(),
            features=features,
            vision_snapshot=lambda: _disabled_vision_block(),
        )
        handler = app.routes[("GET", "/phase1/status")]
        response = handler()
        self.assertIn("vision", response)
        self.assertEqual(response["vision"]["enabled"], False)
        self.assertEqual(response["vision"]["observations_count"], 0)
        # values only: no key, no url
        self.assertNotIn("key", json.dumps(response))
        self.assertNotIn("http", json.dumps(response))


# --------------------------------------------------------------------------
# Observation-only import invariant
# --------------------------------------------------------------------------


class TestObservationOnly(unittest.TestCase):
    def test_vision_modules_import_no_daemon_control(self):
        import inspect

        import reachy_mini_app.phase1.vision.client as vc
        import reachy_mini_app.phase1.vision.worker as vw

        for mod in (vc, vw):
            src = inspect.getsource(mod)
            for line in src.splitlines():
                stripped = line.strip()
                if stripped.startswith(("import ", "from ")):
                    self.assertNotIn("reachy_mini.daemon", stripped)
                    self.assertNotIn("reachy_mini.motion", stripped)
                    self.assertNotIn("daemon_control", stripped)
        # The FrameSource protocol is structural (no SDK import).
        self.assertIsInstance(FrameSource, type)


if __name__ == "__main__":
    unittest.main()
