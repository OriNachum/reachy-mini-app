"""B4b — RealtimeClient contract tests (stdlib unittest, mock ws transport,
NO network).

Contract sources (lobes-cli docs, read 2026-12-25):
- openai-api.md:524-566 (base64 PCM16 JSON text wire, append event,
  session config as connect-URL query params)
- openai-api.md:569-619 (event sequence, named error codes, opt-in
  response.create, response.audio.delta)
- realtime-pipeline.md:334-366 (binary frames are NOT audio)
- openai-api.md:780-795 (bearer gate)
"""

from __future__ import annotations

import base64
import json
import sys
import unittest

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.speech.realtime_client import (
    DEFAULT_INPUT_SAMPLE_RATE,
    NamedFailure,
    RealtimeClient,
    RealtimeConfigError,
    RealtimeConnectionError,
    RealtimeProtocolError,
    RealtimeServerEventError,
    normalize_realtime_url,
)

KEY = "test-key-do-not-log"


def make_cfg(url: str | None = "http://thor:8000", key: str | None = KEY, **over) -> Phase1Config:
    defaults = dict(
        realtime_url=url,
        realtime_api_key=key,
        realtime_api_key_is_set=key is not None,
        app_host=None,
        mic_source="none",
        spool_dir=None,
        hat_dir=None,
    )
    defaults.update(over)
    return Phase1Config(**defaults)


def session_created(session_id: str = "sess-1") -> str:
    return json.dumps(
        {
            "type": "session.created",
            "session_id": session_id,
            "session": {"input_sample_rate": 16000},
        }
    )


class MockWebSocket:
    """In-memory transport: records sent frames, replays scripted inbound
    events. Stands in for the websockets sync connection."""

    def __init__(self, inbound: list[str | bytes] | None = None) -> None:
        self.sent: list[str] = []
        self.inbound: list[str | bytes] = list(inbound or [])
        self.closed = False

    def send(self, data: str) -> None:
        assert isinstance(data, str), "the #151 wire is JSON text frames only"
        self.sent.append(data)

    def recv(self, timeout: float | None = None):
        if not self.inbound:
            raise TimeoutError("mock ws: no more inbound events")
        item = self.inbound.pop(0)
        return item

    def close(self) -> None:
        self.closed = True


class MockFactory:
    """ws_factory recording (url, headers); returns a prepared MockWebSocket."""

    def __init__(self, mock: MockWebSocket) -> None:
        self.mock = mock
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, headers):
        self.calls.append((url, dict(headers)))
        return self.mock


def connected_client(
    inbound=None, duplex: bool = False, key: str | None = KEY, url: str | None = "http://thor:8000"
):
    mock = MockWebSocket([session_created()] + list(inbound or []))
    factory = MockFactory(mock)
    client = RealtimeClient(make_cfg(url=url, key=key), duplex=duplex, ws_factory=factory)
    client.connect()
    return client, mock, factory


# --------------------------------------------------------------------------
# 1. Connect framing: URL shape (ws→wss rules) + auth header
# --------------------------------------------------------------------------


class TestConnectFraming(unittest.TestCase):
    def test_url_shape_rules(self):
        self.assertEqual(
            normalize_realtime_url("http://thor:8000"),
            "ws://thor:8000/v1/realtime?input_sample_rate=16000",
        )
        self.assertEqual(
            normalize_realtime_url("https://gw.example"),
            "wss://gw.example/v1/realtime?input_sample_rate=16000",
        )
        self.assertEqual(
            normalize_realtime_url("ws://thor:8000"),
            "ws://thor:8000/v1/realtime?input_sample_rate=16000",
        )
        self.assertEqual(
            normalize_realtime_url("wss://thor:8000"),
            "wss://thor:8000/v1/realtime?input_sample_rate=16000",
        )
        # existing input_sample_rate is kept, not duplicated
        self.assertEqual(
            normalize_realtime_url("ws://thor:8000/v1/realtime?input_sample_rate=24000"),
            "ws://thor:8000/v1/realtime?input_sample_rate=24000",
        )
        with self.assertRaises(RealtimeConfigError):
            normalize_realtime_url("ftp://thor:8000")

    def test_connect_uses_normalized_url_and_bearer_header(self):
        client, mock, factory = connected_client()
        url, headers = factory.calls[0]
        self.assertEqual(url, "ws://thor:8000/v1/realtime?input_sample_rate=16000")
        self.assertEqual(headers.get("Authorization"), f"Bearer {KEY}")
        self.assertEqual(client.session.type, "session.created")
        client.close()

    def test_connect_without_key_sends_no_auth_header(self):
        client, mock, factory = connected_client(key=None)
        self.assertNotIn("Authorization", factory.calls[0][1])
        client.close()

    def test_connect_requires_url(self):
        client = RealtimeClient(make_cfg(url=None), ws_factory=MockFactory(MockWebSocket()))
        with self.assertRaises(RealtimeConfigError):
            client.connect()
        self.assertEqual(client.failures[0].code, "missing_url")

    def test_handshake_first_event_must_be_session_created(self):
        inbound = [
            json.dumps({"type": "error", "code": "invalid_session_config", "message": "bad rate"})
        ]
        mock = MockWebSocket(inbound)
        client = RealtimeClient(make_cfg(), ws_factory=MockFactory(mock))
        with self.assertRaises(RealtimeServerEventError):
            client.connect()
        self.assertEqual(client.failures[-1].code, "invalid_session_config")
        mock2 = MockWebSocket([json.dumps({"type": "session.updated"})])
        client2 = RealtimeClient(make_cfg(), ws_factory=MockFactory(mock2))
        with self.assertRaises(RealtimeProtocolError):
            client2.connect()


# --------------------------------------------------------------------------
# 2. Append-event encoding: base64 PCM16 shape
# --------------------------------------------------------------------------


class TestAppendEncoding(unittest.TestCase):
    def test_send_utterance_is_base64_pcm16_append_event(self):
        client, mock, _ = connected_client()
        pcm = bytes(range(256)) * 4  # 1024 bytes of PCM16-ish data
        client.send_utterance(pcm)
        frame = json.loads(mock.sent[-1])
        self.assertEqual(frame["type"], "input_audio_buffer.append")
        self.assertEqual(base64.b64decode(frame["audio"]), pcm)
        client.close()

    def test_odd_length_chunk_is_accepted_by_client(self):
        # Contract: chunk size is the client's choice; the server
        # reassembles (realtime-pipeline.md:346-348) — no client-side
        # sample-alignment enforcement.
        client, mock, _ = connected_client()
        client.send_utterance(b"\x01")
        frame = json.loads(mock.sent[-1])
        self.assertEqual(base64.b64decode(frame["audio"]), b"\x01")
        client.close()

    def test_send_rejects_non_bytes(self):
        client, _, _ = connected_client()
        with self.assertRaises(Exception):
            client.send_utterance("not bytes")
        client.close()

    def test_send_when_closed_raises_typed_error(self):
        client, mock, _ = connected_client()
        client.close()
        self.assertTrue(mock.closed)
        with self.assertRaises(Exception) as ctx:
            client.send_utterance(b"\x00\x00")
        self.assertIn("not connected", str(ctx.exception))


# --------------------------------------------------------------------------
# 3. Response parsing: audio + transcript events
# --------------------------------------------------------------------------


class TestResponseParsing(unittest.TestCase):
    def test_transcript_event_parses_to_structured_result(self):
        inbound = [
            json.dumps({"type": "input_audio_buffer.speech_started", "at_ms": 32}),
            json.dumps(
                {"type": "input_audio_buffer.speech_stopped", "at_ms": 960, "reason": "silence"}
            ),
            json.dumps(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": "item-1",
                    "text": "shalom world",
                }
            ),
        ]
        client, _, _ = connected_client(inbound)
        started = client.recv_event()
        self.assertEqual(started.type, "input_audio_buffer.speech_started")
        stopped = client.recv_event()
        self.assertEqual(stopped.payload["reason"], "silence")
        self.assertEqual(stopped.payload["at_ms"], 960)
        result = client.next_transcript()
        self.assertEqual(result.text, "shalom world")
        self.assertEqual(result.item_id, "item-1")
        client.close()

    def test_audio_delta_decodes_to_bytes_and_reply_text(self):
        pcm = b"\x00\x10" * 2400  # 100 ms @ 24 kHz = 4800 bytes (contract chunk size)
        inbound = [
            json.dumps({"type": "response.created", "response_id": "r-1"}),
            json.dumps({"type": "response.text.done", "response_id": "r-1", "text": "hello human"}),
            json.dumps(
                {
                    "type": "response.audio.delta",
                    "response_id": "r-1",
                    "delta": base64.b64encode(pcm).decode("ascii"),
                }
            ),
            json.dumps({"type": "response.done", "response_id": "r-1"}),
        ]
        client, _, _ = connected_client(inbound)
        text, chunks = client.next_reply()
        self.assertEqual(text.text, "hello human")
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].pcm, pcm)
        self.assertEqual(len(chunks[0].pcm), 4800)
        client.close()

    def test_bad_delta_field_is_named_protocol_failure(self):
        inbound = [json.dumps({"type": "response.audio.delta", "delta": 123})]
        client, _, _ = connected_client(inbound)
        with self.assertRaises(RealtimeProtocolError):
            client.next_reply()
        self.assertEqual(client.failures[-1].code, "bad_delta")
        client.close()


# --------------------------------------------------------------------------
# 4. Error event handling: typed exception + named failure record
# --------------------------------------------------------------------------


class TestErrorEvents(unittest.TestCase):
    def test_error_event_raises_typed_and_records_named_failure(self):
        inbound = [
            json.dumps(
                {"type": "error", "code": "vad_unavailable", "message": "silero failed to load"}
            )
        ]
        client, _, _ = connected_client(inbound)
        with self.assertRaises(RealtimeServerEventError) as ctx:
            client.recv_event()
        self.assertEqual(ctx.exception.code, "vad_unavailable")
        self.assertEqual(ctx.exception.message, "silero failed to load")
        failure: NamedFailure = client.failures[-1]
        self.assertEqual(failure.kind, "server_error")
        self.assertEqual(failure.code, "vad_unavailable")
        client.close()

    def test_error_event_can_be_returned_not_raised(self):
        inbound = [
            json.dumps(
                {"type": "error", "code": "stt_forward_failed", "message": "parakeet unreachable"}
            )
        ]
        client, _, _ = connected_client(inbound)
        event = client.recv_event(allow_error_events=True)
        self.assertEqual(event.type, "error")
        self.assertEqual(event.payload["code"], "stt_forward_failed")
        self.assertEqual(len(client.failures), 1)  # still recorded — never silent
        client.close()

    def test_binary_frame_is_not_audio(self):
        mock = MockWebSocket([session_created(), b"\x01\x02\x03\x04"])
        client = RealtimeClient(make_cfg(), ws_factory=MockFactory(mock))
        client.connect()
        with self.assertRaises(RealtimeProtocolError):
            client.recv_event()
        self.assertEqual(client.failures[-1].code, "binary_frame")
        client.close()

    def test_unparsable_text_frame_is_named_failure(self):
        mock = MockWebSocket([session_created(), "this is not json"])
        client = RealtimeClient(make_cfg(), ws_factory=MockFactory(mock))
        client.connect()
        with self.assertRaises(RealtimeProtocolError):
            client.recv_event()
        self.assertEqual(client.failures[-1].code, "unparsable_text")
        client.close()

    def test_recv_idle_timeout_re_raises_bare_no_recv_failed_recorded(self):
        # T3 (client, FAIL-on-old): an idle transport TimeoutError is re-raised
        # bare, never wrapped into RealtimeConnectionError, and never recorded
        # as a "recv_failed" failure.
        mock = MockWebSocket([session_created()])
        client = RealtimeClient(make_cfg(), ws_factory=MockFactory(mock))
        client.connect()  # consumes session.created; inbound now exhausted
        # idle transport -> bare TimeoutError re-raised, not wrapped/recorded
        with self.assertRaises(TimeoutError):
            client.recv_event()
        self.assertFalse(any(f.code == "recv_failed" for f in client.failures))
        client.close()

    def test_api_key_never_leaks_into_records_or_errors(self):
        # A transport that echoes the key back in its failure message must
        # not let it surface: redaction scrubs it everywhere.
        class LeakyFactory:
            def __init__(self, mock):
                self.mock = mock

            def __call__(self, url, headers):
                raise OSError(f"handshake refused, header was {headers.get('Authorization')}")

        mock = MockWebSocket()
        client = RealtimeClient(make_cfg(), ws_factory=LeakyFactory(mock))
        with self.assertRaises(RealtimeConnectionError) as ctx:
            client.connect()
        self.assertNotIn(KEY, str(ctx.exception))
        self.assertIn("***REDACTED***", str(ctx.exception))
        self.assertNotIn(KEY, client.failures[-1].message)


# --------------------------------------------------------------------------
# 5. Duplex opt-in (response.create)
# --------------------------------------------------------------------------


class TestDuplexOptIn(unittest.TestCase):
    def test_ears_only_by_default_no_response_create(self):
        client, mock, _ = connected_client()
        self.assertFalse(any(json.loads(f)["type"] == "response.create" for f in mock.sent))
        client.close()

    def test_duplex_arms_response_create_at_connect(self):
        client, mock, _ = connected_client(duplex=True)
        arms = [json.loads(f) for f in mock.sent if json.loads(f)["type"] == "response.create"]
        self.assertEqual(len(arms), 1)
        client.close()

    def test_arm_is_idempotent(self):
        client, mock, _ = connected_client()
        client.arm_response()
        client.arm_response()
        arms = [f for f in mock.sent if json.loads(f)["type"] == "response.create"]
        self.assertEqual(len(arms), 1)
        client.close()

    def test_arm_before_connect_raises(self):
        client = RealtimeClient(make_cfg(), ws_factory=MockFactory(MockWebSocket()))
        with self.assertRaises(Exception):
            client.arm_response()


# --------------------------------------------------------------------------
# 6. Default transport: lazy import, clear config error without the library
# --------------------------------------------------------------------------


class TestDefaultTransport(unittest.TestCase):
    def test_default_factory_raises_clear_config_error_without_websockets(self):
        from reachy_mini_app.phase1.speech import realtime_client as rc

        real_modules = {
            name: sys.modules.get(name)
            for name in ("websockets", "websockets.sync", "websockets.sync.client")
        }
        try:
            for name in real_modules:
                sys.modules[name] = None  # makes 'from ... import' raise ImportError
            with self.assertRaises(RealtimeConfigError) as ctx:
                rc._default_ws_factory("ws://thor:8000/v1/realtime", {})
            self.assertIn("websockets", str(ctx.exception))
            self.assertIn("ws_factory", str(ctx.exception))
        finally:
            for name, mod in real_modules.items():
                if mod is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = mod

    def test_default_sample_rate_constant_is_16000(self):
        self.assertEqual(DEFAULT_INPUT_SAMPLE_RATE, 16000)


if __name__ == "__main__":
    unittest.main()
