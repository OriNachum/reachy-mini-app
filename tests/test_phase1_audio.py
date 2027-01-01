"""V3 audio wave tests — mocks only, ZERO live calls.

Covers the required API surface (SPEC items 1-5): MicSource protocol +
SdkMicSource degradation, MicCaptureProducer happy path / PCM16 mono LE
formatting + sample-rate handling / named mic_source_unavailable degradation /
single-take enforcement / sample-hz bound and clamp, SpeechTrigger firing on a
transcription event -> request_decision -> write_proposal / named trigger
failures (no silent retry), the default-off invariant (feature unset -> no
producer/trigger started, status block reports disabled), the /phase1/status
audio block shape, config/feature wiring, and the observation-only import
invariant (the new modules import no motion or daemon-control surface).

Every transport/sink/proposer/event-source is injected, so no socket/HTTP/
daemon/gateway call ever happens in this file, and nothing the tests import
makes a live call.
"""

from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
from unittest import mock

import numpy as np
from test_phase1_realtime import MockFactory, MockWebSocket, session_created

from reachy_mini_app.main import (
    _audio_block,
    _disabled_audio_block,
    _shared_realtime,
    _start_audio_wave,
    register_phase1_routes,
    LAST_TRANSCRIPT_MAX_CHARS,
)
from reachy_mini_app.phase1.config import (
    DEFAULT_AUDIO_SAMPLE_HZ,
    ENV_AUDIO_SAMPLE_HZ,
    Phase1Config,
)
from reachy_mini_app.phase1.config import resolve as resolve_config
from reachy_mini_app.phase1.features import (
    FEATURE_ENV_VARS,
    KNOWN_FEATURES,
    Features,
    resolve_features,
)
from reachy_mini_app.phase1.speech.mic_capture import (
    CONVERSION_FAILURE,
    LOG,
    MAX_SAMPLE_HZ,
    MIC_SOURCE_UNAVAILABLE,
    REALTIME_INPUT_SAMPLE_RATE,
    SINK_FAILURE,
    MicCaptureProducer,
    MicSource,
    SdkMicSource,
    to_pcm16_mono_le,
)
from reachy_mini_app.phase1.speech.realtime_client import RealtimeConnectionError
from reachy_mini_app.phase1.speech.speech_trigger import (
    DEFAULT_QUESTIONS,
    EMPTY_TRANSCRIPT,
    PROPOSER_DROP,
    SpeechTrigger,
)
from reachy_mini_app.phase1.spool.proposer import GatewayProposer, NamedDrop, ProposerDropError

KEY = "sk-audio-test-secret-do-not-log"


# ---------------------------------------------------------------------------
# Fakes (every seam is injected; no network, no threads beyond what the SUT
# starts explicitly and stops in the same test)
# ---------------------------------------------------------------------------


class FakeMicSource:
    """A MicSource stand-in returning a scripted float32 capture."""

    def __init__(self, audio, input_sample_rate=REALTIME_INPUT_SAMPLE_RATE):
        self.audio = audio
        self.input_sample_rate = lambda: input_sample_rate
        self.calls = 0

    def sample(self):
        self.calls += 1
        return self.audio


class EmptyMicSource:
    """A MicSource that always returns None (device has no data)."""

    def sample(self):
        return None


class RaisingMicSource:
    """A MicSource whose sample() raises (flaky backend)."""

    def sample(self):
        raise OSError("audio device blew up")


class FakeSink:
    """An injectable sink recording the PCM16 chunks pushed to it."""

    def __init__(self, fail=False):
        self.chunks = []
        self.fail = fail

    def __call__(self, pcm: bytes):
        if self.fail:
            raise OSError("sink blew up")
        self.chunks.append(bytes(pcm))


class FakeProposer:
    """An injectable proposer stand-in recording request_decision/write_proposal."""

    def __init__(self, decision=None, raise_decision=None, raise_write=None):
        self.decision = decision if decision is not None else {"choice": "yes"}
        self.raise_decision = raise_decision
        self.raise_write = raise_write
        self.decision_calls = []
        self.write_calls = []

    def request_decision(self, state, questions):
        self.decision_calls.append((state, questions))
        if self.raise_decision is not None:
            raise self.raise_decision
        return self.decision

    def write_proposal(self, decision):
        self.write_calls.append(decision)
        if self.raise_write is not None:
            raise self.raise_write
        return "/spool/proposal-abc.json"


class _FakeResponse:
    """Minimal stand-in for a requests.Response (status_code + json)."""

    def __init__(self, status_code: int, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {}

    def json(self):
        return self._body


class FakeEventSource:
    """An injectable event source returning scripted server events, then None."""

    def __init__(self, events):
        self.events = list(events)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if not self.events:
            return None
        return self.events.pop(0)


class FakeRealtimeClient:
    """A RealtimeClient stand-in that records calls; NEVER touches a network.

    Scripted via class attributes (reset in each test's setUp): connect_raises
    / send_raises / recv_raises / recv_events. Every instance is recorded in
    ``instances`` so a test can assert the producer's sink and the trigger's
    event source share ONE client (the whole point of _shared_realtime).
    """

    instances: list = []
    connect_raises = None
    send_raises = None
    recv_raises = None
    recv_events: list = []

    def __init__(self, cfg, ws_factory=None, **kwargs):
        self.cfg = cfg
        self.ws_factory = ws_factory
        self.sent = []
        self.connected = False
        self.closed = False
        FakeRealtimeClient.instances.append(self)

    def connect(self):
        if FakeRealtimeClient.connect_raises is not None:
            raise FakeRealtimeClient.connect_raises
        self.connected = True
        return None

    def send_utterance(self, pcm):
        if FakeRealtimeClient.send_raises is not None:
            raise FakeRealtimeClient.send_raises
        self.sent.append(bytes(pcm))

    def recv_event(self, timeout=None, **kwargs):
        if FakeRealtimeClient.recv_raises is not None:
            raise FakeRealtimeClient.recv_raises
        if FakeRealtimeClient.recv_events:
            return FakeRealtimeClient.recv_events.pop(0)
        return None

    def close(self):
        self.closed = True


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


# ---------------------------------------------------------------------------
# Config: PHASE1_AUDIO_SAMPLE_HZ
# ---------------------------------------------------------------------------


class TestAudioConfig(unittest.TestCase):
    def test_audio_sample_hz_default(self):
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=None,
        )
        self.assertEqual(cfg.audio_sample_hz, DEFAULT_AUDIO_SAMPLE_HZ)

    def test_audio_sample_hz_from_env(self):
        env = {ENV_AUDIO_SAMPLE_HZ: "25.0"}
        cfg = resolve_config(env)
        self.assertEqual(cfg.audio_sample_hz, 25.0)

    def test_audio_sample_hz_unparseable_falls_back(self):
        env = {ENV_AUDIO_SAMPLE_HZ: "not-a-number"}
        cfg = resolve_config(env)
        self.assertEqual(cfg.audio_sample_hz, DEFAULT_AUDIO_SAMPLE_HZ)

    def test_audio_sample_hz_non_positive_falls_back(self):
        env = {ENV_AUDIO_SAMPLE_HZ: "0"}
        cfg = resolve_config(env)
        self.assertEqual(cfg.audio_sample_hz, DEFAULT_AUDIO_SAMPLE_HZ)


# ---------------------------------------------------------------------------
# Feature toggle: PHASE1_FEATURE_AUDIO_IN (default-off)
# ---------------------------------------------------------------------------


class TestAudioFeature(unittest.TestCase):
    def test_audio_in_known_feature_and_env_var(self):
        self.assertIn("audio_in", KNOWN_FEATURES)
        self.assertEqual(FEATURE_ENV_VARS["audio_in"], "PHASE1_FEATURE_AUDIO_IN")

    def test_audio_in_defaults_off(self):
        self.assertFalse(resolve_features({}).audio_in)

    def test_audio_in_can_be_enabled(self):
        feats = resolve_features({"PHASE1_FEATURE_AUDIO_IN": "on"})
        self.assertTrue(feats.audio_in)
        self.assertEqual(feats.state()["audio_in"], "on")

    def test_features_backward_compatible(self):
        # Existing constructions without audio_in still work (defaults False).
        feats = Features(vision=False, lora_adapters=False, demo_motion=False)
        self.assertFalse(feats.audio_in)


# ---------------------------------------------------------------------------
# MicSource / SdkMicSource
# ---------------------------------------------------------------------------


class TestMicSource(unittest.TestCase):
    def test_protocol_is_structural(self):
        self.assertIsInstance(MicSource, type)

    def test_sdk_mic_source_none_backend(self):
        src = SdkMicSource(None, None)
        self.assertIsNone(src.sample())
        self.assertEqual(src.input_sample_rate(), REALTIME_INPUT_SAMPLE_RATE)

    def test_sdk_mic_source_returns_audio(self):
        audio = np.array([0.5, -0.5], dtype=np.float32)
        src = SdkMicSource(lambda: audio, lambda: 16000)
        out = src.sample()
        self.assertEqual(out.dtype, np.float32)
        self.assertEqual(src.input_sample_rate(), 16000)

    def test_sdk_mic_source_empty_sample_is_none(self):
        src = SdkMicSource(lambda: np.array([], dtype=np.float32))
        self.assertIsNone(src.sample())

    def test_sdk_mic_source_raising_backend_is_none_no_crash(self):
        src = SdkMicSource(RaisingMicSource().sample)
        self.assertIsNone(src.sample())


# ---------------------------------------------------------------------------
# Conversion: float32 -> PCM16 mono LE
# ---------------------------------------------------------------------------


class TestConversion(unittest.TestCase):
    def test_mono_pcm16_mono_le_shape(self):
        audio = np.array([0.5, -0.5, 1.0, -1.0], dtype=np.float32)
        pcm = to_pcm16_mono_le(audio, 24000, 24000)
        self.assertEqual(len(pcm), 8)  # 4 samples x 2 bytes
        values = struct.unpack("<4h", pcm)
        self.assertEqual(values[0], int(0.5 * 32767))
        self.assertEqual(values[2], 32767)
        self.assertEqual(values[3], -32767)

    def test_stereo_downmixed_to_mono(self):
        stereo = np.array([[1.0, 1.0], [-1.0, -1.0]], dtype=np.float32)
        pcm = to_pcm16_mono_le(stereo, 24000, 24000)
        # mean across channels (axis=1) -> [1.0, -1.0] -> 2 samples -> 4 bytes
        self.assertEqual(len(pcm), 4)
        values = struct.unpack("<2h", pcm)
        self.assertEqual(values[0], 32767)
        self.assertEqual(values[1], -32767)

    def test_resample_to_realtime_rate(self):
        # 1 second of tone at 16000 Hz -> resampled to 24000 Hz.
        audio = np.zeros(16000, dtype=np.float32)
        pcm = to_pcm16_mono_le(audio, 16000, 24000)
        self.assertEqual(len(pcm), 2 * 24000)  # 24000 samples x 2 bytes

    def test_clips_to_int16_range(self):
        audio = np.array([2.0, -2.0], dtype=np.float32)  # out of [-1, 1]
        pcm = to_pcm16_mono_le(audio, 24000, 24000)
        values = struct.unpack("<2h", pcm)
        self.assertEqual(values[0], 32767)
        self.assertEqual(values[1], -32767)


# ---------------------------------------------------------------------------
# MicCaptureProducer
# ---------------------------------------------------------------------------


class TestMicCaptureProducer(unittest.TestCase):
    def _make(
        self, source=None, sample_hz=None, sink=None, input_sample_rate=REALTIME_INPUT_SAMPLE_RATE
    ):
        if source is None:
            source = FakeMicSource(
                np.array([0.25, -0.25], dtype=np.float32), input_sample_rate=input_sample_rate
            )
        sink = FakeSink() if sink is None else sink
        return (
            MicCaptureProducer(
                mic_source=source,
                sink=sink,
                sample_hz=sample_hz,
                input_sample_rate=REALTIME_INPUT_SAMPLE_RATE,
            ),
            source,
            sink,
        )

    def tearDown(self):
        MicCaptureProducer._active = None

    def test_happy_path_pushes_pcm16_to_sink(self):
        producer, source, sink = self._make()
        producer._tick()
        self.assertEqual(len(sink.chunks), 1)
        pcm = sink.chunks[0]
        self.assertEqual(len(pcm), 4)  # 2 samples x 2 bytes
        self.assertEqual(source.calls, 1)
        snap = producer.snapshot()
        self.assertEqual(snap["last_outcome"], "ok")
        self.assertEqual(snap["counts"]["ok"], 1)

    def test_pcm16_mono_le_and_sample_rate_handling(self):
        # Source at 16000 Hz, producer target 24000 Hz -> resampled output.
        source = FakeMicSource(np.zeros(16000, dtype=np.float32), input_sample_rate=16000)
        producer, _, sink = self._make(source=source)
        producer._tick()
        self.assertEqual(len(sink.chunks), 1)
        self.assertEqual(len(sink.chunks[0]), 2 * 24000)  # resampled to 24 kHz

    def test_named_degradation_mic_source_unavailable_no_crash(self):
        producer, _, sink = self._make(source=EmptyMicSource())
        producer._tick()
        self.assertEqual(sink.chunks, [])
        snap = producer.snapshot()
        self.assertEqual(snap["last_outcome"], MIC_SOURCE_UNAVAILABLE)
        self.assertEqual(snap["last_failure"], MIC_SOURCE_UNAVAILABLE)
        self.assertEqual(snap["counts"][MIC_SOURCE_UNAVAILABLE], 1)

    def test_raising_backend_degrades_no_crash(self):
        # A raising SDK backend is caught by SdkMicSource -> mic_source_unavailable.
        producer, _, sink = self._make(source=SdkMicSource(RaisingMicSource().sample))
        producer._tick()
        self.assertEqual(sink.chunks, [])
        self.assertEqual(producer.snapshot()["last_outcome"], MIC_SOURCE_UNAVAILABLE)

    def test_single_take_enforcement(self):
        producer_a, _, _ = self._make()
        producer_a.start()
        self.assertIsNotNone(producer_a._thread)
        producer_b, _, _ = self._make()
        with self.assertRaises(RuntimeError) as ctx:
            producer_b.start()
        self.assertIn("single_take_violated", str(ctx.exception))
        # producer_b must not have started a thread.
        self.assertIsNone(producer_b._thread)
        producer_a.stop()

    def test_stop_is_bounded(self):
        producer, _, _ = self._make(sample_hz=1.0)
        producer.start()
        self.assertIsNotNone(producer._thread)
        producer.stop(timeout=5.0)
        self.assertIsNone(producer._thread)

    def test_sample_hz_clamp_up_to_max(self):
        producer, _, _ = self._make(sample_hz=999.0)
        self.assertEqual(producer.sample_hz, MAX_SAMPLE_HZ)

    def test_sample_hz_clamp_negative_to_zero(self):
        producer, _, _ = self._make(sample_hz=-3.0)
        self.assertEqual(producer.sample_hz, 0.0)

    def test_sample_hz_default_from_env(self):
        with mock.patch.dict(os.environ, {ENV_AUDIO_SAMPLE_HZ: "7.0"}, clear=False):
            producer, _, _ = self._make(sample_hz=None)
            self.assertEqual(producer.sample_hz, 7.0)

    def test_sink_failure_recorded_not_propagated(self):
        sink = FakeSink(fail=True)
        producer, _, _ = self._make(sink=sink)
        producer._tick()
        self.assertEqual(producer.snapshot()["last_outcome"], "sink_failure")

    def test_sink_failure_persists_detail_and_outcome(self):
        sink = FakeSink(fail=True)
        producer, _, _ = self._make(sink=sink)
        with self.assertLogs(LOG, level="WARNING") as cm:
            producer._tick()
        snap = producer.snapshot()
        self.assertEqual(snap["last_outcome"], SINK_FAILURE)
        self.assertIsNotNone(snap["last_failure_detail"])
        self.assertIn("OSError", snap["last_failure_detail"])
        self.assertIn("sink blew up", snap["last_failure_detail"])
        # exc_info traceback reached the journal.
        self.assertTrue(any("send_utterance failed" in line for line in cm.output))

    def test_conversion_failure_persists_detail_and_outcome(self):
        # Conversion raises -> producer records CONVERSION_FAILURE with the
        # exception detail persisted (never lost into the pcm arg).
        producer, _, _ = self._make()
        with (
            mock.patch(
                "reachy_mini_app.phase1.speech.mic_capture.to_pcm16_mono_le",
                side_effect=ValueError("bad sample layout"),
            ),
            self.assertLogs(LOG, level="WARNING") as cm,
        ):
            producer._tick()
        snap = producer.snapshot()
        self.assertEqual(snap["last_outcome"], CONVERSION_FAILURE)
        self.assertIsNotNone(snap["last_failure_detail"])
        self.assertIn("ValueError", snap["last_failure_detail"])
        self.assertIn("bad sample layout", snap["last_failure_detail"])
        self.assertTrue(any("conversion to PCM16 failed" in line for line in cm.output))

    def test_audio_peak_exposed_for_silence_and_full_scale(self):
        # Silence -> peak ~0.0.
        producer, _, _ = self._make(source=FakeMicSource(np.zeros(100, dtype=np.float32)))
        producer._tick()
        self.assertAlmostEqual(producer.snapshot()["last_audio_peak"], 0.0, places=6)
        # Full-scale -> peak ~1.0.
        producer, _, _ = self._make(source=FakeMicSource(np.array([1.0, -1.0], dtype=np.float32)))
        producer._tick()
        self.assertAlmostEqual(producer.snapshot()["last_audio_peak"], 1.0, places=6)
        # Mid amplitude -> proportional peak.
        producer, _, _ = self._make(source=FakeMicSource(np.array([0.5, -0.5], dtype=np.float32)))
        producer._tick()
        self.assertAlmostEqual(producer.snapshot()["last_audio_peak"], 0.5, places=6)


# ---------------------------------------------------------------------------
# SpeechTrigger
# ---------------------------------------------------------------------------


class TestSpeechTrigger(unittest.TestCase):
    def _transcript_event(self, text="hello robot"):
        return type(
            "EV",
            (),
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "payload": {"text": text},
            },
        )()

    def test_trigger_fires_request_decision_and_write_proposal(self):
        proposer = FakeProposer()
        events = [self._transcript_event("hello robot")]
        trigger = SpeechTrigger(event_source=FakeEventSource(events), proposer=proposer)
        trigger._tick()
        self.assertEqual(trigger.proposals_written, 1)
        self.assertEqual(len(proposer.decision_calls), 1)
        state, questions = proposer.decision_calls[0]
        self.assertEqual(state, "hello robot")
        self.assertEqual(questions, DEFAULT_QUESTIONS)
        self.assertEqual(len(proposer.write_calls), 1)
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], "ok")
        self.assertEqual(snap["proposals_written"], 1)
        self.assertIsNone(snap["last_failure"])

    def test_trigger_transcript_bounded_to_max_context(self):
        long_text = "x" * 300
        proposer = FakeProposer()
        trigger = SpeechTrigger(
            event_source=FakeEventSource([self._transcript_event(long_text)]),
            proposer=proposer,
        )
        trigger._tick()
        state, _ = proposer.decision_calls[0]
        self.assertEqual(len(state), 200)
        self.assertEqual(state, "x" * 200)

    def test_empty_transcript_is_a_named_drop_no_retry(self):
        proposer = FakeProposer()
        trigger = SpeechTrigger(
            event_source=FakeEventSource([self._transcript_event("")]), proposer=proposer
        )
        trigger._tick()
        self.assertEqual(trigger.proposals_written, 0)
        self.assertEqual(proposer.decision_calls, [])
        self.assertEqual(proposer.write_calls, [])
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], EMPTY_TRANSCRIPT)
        self.assertEqual(snap["last_failure"], EMPTY_TRANSCRIPT)

    def test_proposer_drop_is_a_named_drop_no_retry(self):
        drop = NamedDrop("backend_unavailable", "down", 1)
        proposer = FakeProposer(raise_decision=ProposerDropError(drop))
        trigger = SpeechTrigger(
            event_source=FakeEventSource([self._transcript_event("hello")]), proposer=proposer
        )
        trigger._tick()
        self.assertEqual(trigger.proposals_written, 0)
        self.assertEqual(proposer.write_calls, [])
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], PROPOSER_DROP)
        # No retry: request_decision called exactly once.
        self.assertEqual(len(proposer.decision_calls), 1)

    def test_write_failure_is_a_named_drop_no_retry(self):
        proposer = FakeProposer(raise_write=OSError("spool full"))
        trigger = SpeechTrigger(
            event_source=FakeEventSource([self._transcript_event("hello")]), proposer=proposer
        )
        trigger._tick()
        self.assertEqual(trigger.proposals_written, 0)
        snap = trigger.snapshot()
        self.assertEqual(snap["last_outcome"], "write_failure")

    def test_non_trigger_events_are_ignored(self):
        proposer = FakeProposer()
        non_trigger = type("EV", (), {"type": "input_audio_buffer.speech_started", "payload": {}})()
        trigger = SpeechTrigger(
            event_source=FakeEventSource([non_trigger, self._transcript_event("hello robot")]),
            proposer=proposer,
        )
        trigger._tick()  # consumes speech_started, ignored
        self.assertEqual(trigger.proposals_written, 0)
        trigger._tick()  # consumes transcription.completed -> fires
        self.assertEqual(trigger.proposals_written, 1)

    def test_stop_is_bounded(self):
        proposer = FakeProposer()
        trigger = SpeechTrigger(event_source=FakeEventSource([]), proposer=proposer)
        trigger.start()
        self.assertIsNotNone(trigger._thread)
        trigger.stop(timeout=5.0)
        self.assertIsNone(trigger._thread)


# ---------------------------------------------------------------------------
# Decider wire shape (T1/T2)
# ---------------------------------------------------------------------------


class TestDeciderWireShape(unittest.TestCase):
    """T1/T2: the captured POST body carries questions as the decider.md
    contract dict (keyed by name, {type, instructions, criteria}), never a
    list of {q,type,options}. Mock transport only — no network."""

    def _transcript_event(self, text="hello robot"):
        return type(
            "EV",
            (),
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "payload": {"text": text},
            },
        )()

    def _capture_post(self, questions):
        """Drive SpeechTrigger -> real GatewayProposer -> capture transport;
        return the captured raw body bytes."""
        captured = {}
        decision = {"model": "clef", "answers": {}, "usage": {}}

        def transport(method, url, headers, body, timeout):
            captured["body"] = body
            captured["headers"] = dict(headers)
            return _FakeResponse(200, decision)

        with tempfile.TemporaryDirectory() as spool:
            cfg = Phase1Config(
                realtime_url=None,
                realtime_api_key=None,
                realtime_api_key_is_set=False,
                app_host=None,
                mic_source="none",
                spool_dir=spool,
                hat_dir=None,
            )
            proposer = GatewayProposer(
                cfg, gateway_url="http://gateway.example:8000", transport=transport
            )
            trigger = SpeechTrigger(
                event_source=FakeEventSource([self._transcript_event("hello robot")]),
                proposer=proposer,
            )
            trigger._tick()
        return captured

    def test_wire_questions_is_dict_not_list(self):
        # T1 (wire, FAIL-on-old): end-to-end shape. Old code sends a list of
        # {q,type,options} -> this must FAIL; the fix sends the contract dict.
        captured = self._capture_post(DEFAULT_QUESTIONS)
        self.assertEqual(captured["headers"]["X-Lobes-Model"], "decider:general")
        body = json.loads(captured["body"])
        self.assertNotIn("model", body)  # body carries no routable model
        questions = body["questions"]
        self.assertFalse(isinstance(questions, list))  # no top-level list questions
        self.assertIsInstance(questions, dict)
        self.assertIn("acknowledge", questions)
        q = questions["acknowledge"]
        self.assertEqual(q["type"], "choice")
        self.assertIsInstance(q["instructions"], str)
        self.assertGreater(len(q["instructions"]), 0)
        self.assertIsInstance(q["criteria"], dict)
        self.assertGreater(len(q["criteria"]), 0)
        self.assertSetEqual(set(q["criteria"].keys()), {"yes", "no"})
        for opt, desc in q["criteria"].items():
            self.assertIsInstance(opt, str)
            self.assertIsInstance(desc, str)
        self.assertNotIn("q", q)
        self.assertNotIn("options", q)

    def test_default_questions_satisfies_decider_schema(self):
        # T2 (contract schema, FAIL-on-old): DEFAULT_QUESTIONS itself matches
        # the decider.md schema; old code (list of {q,type,options}) fails.
        self.assertIsInstance(DEFAULT_QUESTIONS, dict)
        for name, q in DEFAULT_QUESTIONS.items():
            self.assertIsInstance(name, str)
            self.assertIn(q["type"], {"choice", "noul"})
            if q["type"] == "choice":
                self.assertIsInstance(q["instructions"], str)
                self.assertGreater(len(q["instructions"]), 0)
                self.assertIsInstance(q["criteria"], dict)
                self.assertGreater(len(q["criteria"]), 0)
                for opt, desc in q["criteria"].items():
                    self.assertIsInstance(opt, str)
                    self.assertIsInstance(desc, str)
            self.assertNotIn("q", q)
            self.assertNotIn("options", q)


# ---------------------------------------------------------------------------
# Wiring / status surface
# ---------------------------------------------------------------------------


class TestAudioWiring(unittest.TestCase):
    def test_default_off_no_producer_trigger_disabled_block(self):
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=None,
        )
        features = Features(
            vision=False, lora_adapters=False, demo_motion=False, torque_hold=False, audio_in=False
        )
        producer, trigger, mic_source, failure = _start_audio_wave(cfg, features, object())
        self.assertIsNone(producer)
        self.assertIsNone(trigger)
        self.assertIsNone(failure)
        block = _audio_block(producer, trigger, mic_source, failure)
        self.assertEqual(block["enabled"], False)
        self.assertEqual(block["proposals_written"], 0)
        self.assertIsNone(block["last_failure"])

    def test_disabled_audio_block_shape(self):
        block = _disabled_audio_block()
        self.assertEqual(
            block,
            {
                "enabled": False,
                "mic_source": "none",
                "sample_hz": DEFAULT_AUDIO_SAMPLE_HZ,
                "last_outcome": None,
                "last_failure": None,
                "last_failure_detail": None,
                "last_audio_peak": 0.0,
                "proposals_written": 0,
            },
        )

    def test_audio_block_from_producer_trigger(self):
        source = FakeMicSource(np.array([0.1], dtype=np.float32))
        sink = FakeSink()
        producer = MicCaptureProducer(mic_source=source, sink=sink, sample_hz=0.5)
        producer.start()
        try:
            proposer = FakeProposer()
            trigger = SpeechTrigger(event_source=FakeEventSource([]), proposer=proposer)
            trigger.start()
            try:
                block = _audio_block(producer, trigger, "sdk", None)
                self.assertEqual(block["enabled"], True)
                self.assertEqual(block["mic_source"], "sdk")
                self.assertEqual(block["sample_hz"], 0.5)
                self.assertEqual(block["proposals_written"], 0)
                self.assertIsNone(block["last_failure"])
            finally:
                trigger.stop()
        finally:
            producer.stop()

    def test_audio_unsupported_when_no_usable_mic_source(self):
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=None,
        )
        features = Features(
            vision=False, lora_adapters=False, demo_motion=False, torque_hold=False, audio_in=True
        )
        producer, trigger, mic_source, failure = _start_audio_wave(cfg, features, object())
        self.assertIsNone(producer)
        self.assertIsNone(trigger)
        self.assertEqual(mic_source, "none")
        self.assertEqual(failure, "audio_unsupported")
        block = _audio_block(producer, trigger, mic_source, failure)
        self.assertEqual(block["enabled"], False)
        self.assertEqual(block["last_failure"], "audio_unsupported")

    def test_register_phase1_routes_adds_disabled_audio_block(self):
        app = FakeSettingsApp()
        features = Features(
            vision=False, lora_adapters=False, demo_motion=False, torque_hold=False, audio_in=False
        )
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir="/spool",
            hat_dir=None,
        )

        class FakePipeline:
            def start(self):
                pass

            def state(self):
                return {"phase1": "running"}

        register_phase1_routes(
            app,
            cfg,
            pipeline_factory=lambda cfg: FakePipeline(),
            features=features,
            vision_snapshot=lambda: {"enabled": False},
            audio_snapshot=lambda: _disabled_audio_block(),
        )
        handler = app.routes[("GET", "/phase1/status")]
        response = handler()
        self.assertIn("audio", response)
        self.assertEqual(response["audio"]["enabled"], False)
        self.assertEqual(response["audio"]["proposals_written"], 0)
        # values only: no key, no url
        serialized = json.dumps(response)
        self.assertNotIn("key", serialized)
        self.assertNotIn("http", serialized)
        self.assertNotIn("REDACTED", serialized)

    def _transcript_event_obj(self, text="hello robot"):
        return type(
            "EV",
            (),
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "payload": {"text": text},
            },
        )()

    def test_audio_block_exposes_last_transcript_after_transcription_event(self):
        # Wave 2.7: feeding a conversation.item.input_audio_transcription.completed
        # event through the trigger surfaces the transcript text as
        # "last_transcript" in the /phase1/status audio block.
        source = FakeMicSource(np.array([0.1], dtype=np.float32))
        sink = FakeSink()
        producer = MicCaptureProducer(mic_source=source, sink=sink, sample_hz=0.5)
        producer.start()
        try:
            proposer = FakeProposer()
            trigger = SpeechTrigger(
                event_source=FakeEventSource([self._transcript_event_obj()]),
                proposer=proposer,
            )
            trigger.start()
            try:
                trigger._tick()
                block = _audio_block(producer, trigger, "sdk", None)
                self.assertEqual(block["last_transcript"], "hello robot")
                self.assertEqual(trigger.snapshot()["last_transcript"], "hello robot")
            finally:
                trigger.stop()
        finally:
            producer.stop()

    def test_audio_block_last_transcript_truncated_to_bound(self):
        # The exposed transcript is truncated to LAST_TRANSCRIPT_MAX_CHARS so an
        # unbounded transcript cannot bloat the endpoint.
        source = FakeMicSource(np.array([0.1], dtype=np.float32))
        sink = FakeSink()
        producer = MicCaptureProducer(mic_source=source, sink=sink, sample_hz=0.5)
        producer.start()
        try:
            proposer = FakeProposer()
            long_text = "x" * 500
            trigger = SpeechTrigger(
                event_source=FakeEventSource([self._transcript_event_obj(long_text)]),
                proposer=proposer,
            )
            trigger.start()
            try:
                trigger._tick()
                block = _audio_block(producer, trigger, "sdk", None)
                self.assertEqual(len(block["last_transcript"]), LAST_TRANSCRIPT_MAX_CHARS)
                self.assertEqual(block["last_transcript"], "x" * LAST_TRANSCRIPT_MAX_CHARS)
            finally:
                trigger.stop()
        finally:
            producer.stop()

    def test_audio_block_empty_transcript_does_not_blank_previous(self):
        # An empty transcription.completed event must not blank a good previous
        # last_transcript (silence-by-erosion is not acceptable).
        source = FakeMicSource(np.array([0.1], dtype=np.float32))
        sink = FakeSink()
        producer = MicCaptureProducer(mic_source=source, sink=sink, sample_hz=0.5)
        producer.start()
        try:
            proposer = FakeProposer()
            good = self._transcript_event_obj("good transcript")
            empty = self._transcript_event_obj("")
            trigger = SpeechTrigger(
                event_source=FakeEventSource([good, empty]), proposer=proposer
            )
            trigger.start()
            try:
                trigger._tick()  # good transcript -> last_transcript set
                trigger._tick()  # empty -> must NOT blank
                block = _audio_block(producer, trigger, "sdk", None)
                self.assertEqual(block["last_transcript"], "good transcript")
            finally:
                trigger.stop()
        finally:
            producer.stop()


# ---------------------------------------------------------------------------
# Observation-only import invariant
# ---------------------------------------------------------------------------


class TestObservationOnly(unittest.TestCase):
    def test_audio_modules_import_no_motion_or_daemon_control(self):
        import inspect

        import reachy_mini_app.phase1.speech.mic_capture as mc
        import reachy_mini_app.phase1.speech.speech_trigger as st

        for mod in (mc, st):
            src = inspect.getsource(mod)
            for line in src.splitlines():
                stripped = line.strip()
                if stripped.startswith(("import ", "from ")):
                    self.assertNotIn("reachy_mini.daemon", stripped)
                    self.assertNotIn("reachy_mini.motion", stripped)
                    self.assertNotIn("daemon_control", stripped)


def _realtime_cfg(url="wss://realtime.invalid/ws", mic_source="sdk"):
    """A Phase1Config for _shared_realtime / _start_audio_wave tests.

    The URL is a non-resolving .invalid host; with RealtimeClient patched to
    FakeRealtimeClient it is never dialed (zero live calls).
    """
    return Phase1Config(
        realtime_url=url,
        realtime_api_key=KEY,
        realtime_api_key_is_set=True,
        app_host=None,
        mic_source=mic_source,
        spool_dir=None,
        hat_dir=None,
    )


class TestSharedRealtime(unittest.TestCase):
    """_shared_realtime: ONE shared client; recv drives the connect; send is passive."""

    def setUp(self):
        FakeRealtimeClient.instances = []
        FakeRealtimeClient.connect_raises = None
        FakeRealtimeClient.send_raises = None
        FakeRealtimeClient.recv_raises = None
        FakeRealtimeClient.recv_events = []

    def test_no_url_returns_none_pair(self):
        send, recv = _shared_realtime(_realtime_cfg(url=None))
        self.assertIsNone(send)
        self.assertIsNone(recv())  # event source returns None (mute: nothing to read)

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_send_before_connect_raises_named_no_storm(self):
        send, _recv = _shared_realtime(_realtime_cfg())
        # send is PASSIVE: not connected yet -> named failure, and it never
        # triggers a connect (no send-side retry storm against a dead gateway).
        with self.assertRaises(RealtimeConnectionError):
            send(b"\x00\x01" * 10)
        self.assertEqual(FakeRealtimeClient.instances, [])

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_recv_connects_and_send_shares_one_client(self):
        send, recv = _shared_realtime(_realtime_cfg())
        FakeRealtimeClient.recv_events = [object()]
        event = recv()
        self.assertIsNotNone(event)
        self.assertEqual(len(FakeRealtimeClient.instances), 1)  # recv drove the connect
        client = FakeRealtimeClient.instances[0]
        self.assertTrue(client.connected)
        send(b"\x00\x01" * 10)  # now connected -> uses the SAME client
        self.assertEqual(len(FakeRealtimeClient.instances), 1)  # still ONE shared client
        self.assertEqual(client.sent, [b"\x00\x01" * 10])

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_recv_swallows_error_returns_none_and_resets(self):
        _send, recv = _shared_realtime(_realtime_cfg())
        FakeRealtimeClient.recv_events = [object()]
        recv()  # connect
        client = FakeRealtimeClient.instances[0]
        FakeRealtimeClient.recv_raises = OSError("ws died")
        self.assertIsNone(recv())  # recv_event raises -> swallowed -> None
        self.assertTrue(client.closed)  # reset closed the dead client

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_connect_failure_recv_returns_none_no_crash(self):
        send, recv = _shared_realtime(_realtime_cfg())
        FakeRealtimeClient.connect_raises = OSError("gateway down")
        self.assertIsNone(recv())  # connect raises -> swallowed -> None (trigger alive)
        with self.assertRaises(RealtimeConnectionError):
            send(b"x")  # still passive-named (never connected)

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_recv_idle_timeout_keeps_session_alive(self):
        # T1 (closure, FAIL-on-old): an idle TimeoutError returns None and does
        # NOT reset the session; the same client stays connected and a
        # following send() still works. The next poll then returns the event.
        send, recv = _shared_realtime(_realtime_cfg())
        FakeRealtimeClient.recv_events = [{"type": "session.created"}]
        self.assertIsNotNone(recv())  # connect succeeds
        client = FakeRealtimeClient.instances[0]
        self.assertTrue(client.connected)
        # idle poll: TimeoutError -> None, NO reset
        FakeRealtimeClient.recv_raises = TimeoutError("idle poll")
        self.assertIsNone(recv())
        self.assertFalse(client.closed)  # session NOT reset
        send(b"\x00\x01" * 10)  # send still works on the SAME connected client
        self.assertEqual(client.sent, [b"\x00\x01" * 10])
        # second poll: event arrives
        FakeRealtimeClient.recv_raises = None
        FakeRealtimeClient.recv_events = [{"type": "input_audio_buffer.speech_stopped"}]
        self.assertIsNotNone(recv())

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_recv_genuine_connection_error_still_resets(self):
        # T2 (closure, guard: passes on old AND new): a genuine connection
        # error (OSError) still resets the client and returns None; send stays
        # passive-named and never reconnects.
        send, recv = _shared_realtime(_realtime_cfg())
        FakeRealtimeClient.recv_events = [{"type": "session.created"}]
        recv()  # connect
        client = FakeRealtimeClient.instances[0]
        FakeRealtimeClient.recv_raises = OSError("ws died")
        self.assertIsNone(recv())  # swallowed -> None
        self.assertTrue(client.closed)  # reset closed the dead client
        with self.assertRaises(RealtimeConnectionError) as ctx:
            send(b"x")  # passive-named, never connected
        self.assertIn("not connected yet", str(ctx.exception))

    def test_recv_idle_storm_reconnects_once(self):
        # T4 (closure, storm regression, FAIL-on-old): N idle recv() ticks must
        # call the ws factory exactly ONCE (old code reconnects once per tick
        # after each idle-timeout reset).
        mock = MockWebSocket([session_created()])
        factory = MockFactory(mock)
        send, recv = _shared_realtime(_realtime_cfg(), ws_factory=factory)
        for _ in range(5):
            self.assertIsNone(recv())  # idle poll -> None
        self.assertEqual(len(factory.calls), 1, "no reconnect storm on idle timeout")


class TestAudioSinkWiring(unittest.TestCase):
    """_start_audio_wave wires the producer sink to the shared gateway client (Path B)."""

    def setUp(self):
        FakeRealtimeClient.instances = []
        FakeRealtimeClient.connect_raises = None
        FakeRealtimeClient.send_raises = None
        FakeRealtimeClient.recv_raises = None
        FakeRealtimeClient.recv_events = []

    def _reachy(self):
        reachy = mock.Mock()
        reachy.media.get_audio_sample.return_value = np.array([0.1, -0.2], dtype=np.float32)
        reachy.media.get_input_audio_samplerate.return_value = REALTIME_INPUT_SAMPLE_RATE
        return reachy

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_sink_wired_to_shared_client(self):
        features = Features(
            vision=False,
            lora_adapters=False,
            demo_motion=False,
            torque_hold=False,
            audio_in=True,
        )
        producer, trigger, mic_source, failure = _start_audio_wave(
            _realtime_cfg(mic_source="sdk"), features, self._reachy()
        )
        producer.stop()
        trigger.stop()
        try:
            self.assertIsNotNone(producer)
            self.assertIsNotNone(trigger)
            self.assertEqual(mic_source, "sdk")
            self.assertIsNone(failure)
            # the fix: the producer's sink is now WIRED (old code left sink=None)
            # and the trigger's event source is the shared recv. Send/recv
            # correctness itself is proven race-free in TestSharedRealtime and
            # test_producer_tick_sends_to_shared_client below.
            self.assertIsNotNone(producer._sink)
            self.assertIsNotNone(trigger._event_source)
        finally:
            producer.stop()
            trigger.stop()

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_producer_tick_sends_to_shared_client(self):
        """End-to-end sink path, race-free: no threads; drive _tick by hand.

        mic sample -> PCM16 -> shared send -> the SAME client recv connected.
        """
        send, recv = _shared_realtime(_realtime_cfg())
        # no scripted events: recv() still drives the connect, returns None
        self.assertIsNone(recv())
        self.assertEqual(len(FakeRealtimeClient.instances), 1)
        source = FakeMicSource(np.array([0.1, -0.2], dtype=np.float32))
        producer = MicCaptureProducer(mic_source=source, sink=send, sample_hz=0)
        producer._tick()  # one iteration (the unit-test seam), no thread started
        client = FakeRealtimeClient.instances[0]
        self.assertEqual(len(client.sent), 1)  # the producer's PCM reached the client
        self.assertTrue(client.sent[0])  # non-empty PCM16 bytes
        snap = producer.snapshot()
        self.assertEqual(snap["last_outcome"], "ok")

    @mock.patch("reachy_mini_app.main.RealtimeClient", FakeRealtimeClient)
    def test_no_url_sink_none_but_wave_starts(self):
        features = Features(
            vision=False,
            lora_adapters=False,
            demo_motion=False,
            torque_hold=False,
            audio_in=True,
        )
        producer, trigger, mic_source, failure = _start_audio_wave(
            _realtime_cfg(url=None, mic_source="sdk"), features, self._reachy()
        )
        producer.stop()
        trigger.stop()
        try:
            self.assertIsNotNone(producer)  # capture still runs (local)
            self.assertIsNone(producer._sink)  # no gateway URL -> no sink
            self.assertIsNone(failure)
            self.assertEqual(mic_source, "sdk")
        finally:
            producer.stop()
            trigger.stop()


if __name__ == "__main__":
    unittest.main()
