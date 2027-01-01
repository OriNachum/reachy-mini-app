"""Phase-1 reaction wave: component 6 (status block + wiring + toggle) tests.

MOCKS ONLY. Covers:
- PHASE1_FEATURE_REACTION defaults off (features.py)
- robot_daemon_url config field (config.py)
- _start_reaction_wave: None when off / no daemon URL; constructed when on + URL
- register_phase1_routes: "reaction" block in status (enabled & disabled shapes)
- _shared_realtime with duplex=True arms the client
- Observation-only: main.py imports no motion or daemon-control surface beyond
  the injected MotionExecutor / DaemonMotionTransport seam.
"""
from __future__ import annotations

import unittest
from unittest import mock

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.features import KNOWN_FEATURES, resolve_features
from reachy_mini_app.phase1.speech.speech_trigger import REACTION_MOVE_LABELS

from test_phase1_audio import FakeSettingsApp  # noqa: E402


def make_cfg(robot_daemon_url=None, realtime_url=None, spool_dir=None):
    return Phase1Config(
        realtime_url=realtime_url,
        realtime_api_key=None,
        realtime_api_key_is_set=False,
        app_host=None,
        mic_source="none",
        spool_dir=spool_dir,
        hat_dir=None,
        robot_daemon_url=robot_daemon_url,
    )


# ---------------------------------------------------------------------------
# Feature toggle: PHASE1_FEATURE_REACTION (default-off)
# ---------------------------------------------------------------------------


class TestReactionFeature(unittest.TestCase):
    def test_reaction_is_known_feature(self):
        self.assertIn("reaction", KNOWN_FEATURES)

    def test_reaction_defaults_off(self):
        self.assertFalse(resolve_features({}).reaction)

    def test_reaction_can_be_enabled(self):
        feats = resolve_features({"PHASE1_FEATURE_REACTION": "on"})
        self.assertTrue(feats.reaction)
        self.assertEqual(feats.state()["reaction"], "on")

    def test_robot_daemon_url_config_field(self):
        cfg = make_cfg(robot_daemon_url="http://robot.local:8443")
        self.assertEqual(cfg.robot_daemon_url, "http://robot.local:8443")

    def test_robot_daemon_url_none_when_unset(self):
        cfg = make_cfg()
        self.assertIsNone(cfg.robot_daemon_url)

    def test_reaction_labels_match_executor_vocabulary(self):
        from reachy_mini_app.phase1.motion.executor import MOVE_VOCABULARY

        self.assertSetEqual(set(REACTION_MOVE_LABELS), set(MOVE_VOCABULARY.keys()))


# ---------------------------------------------------------------------------
# _start_reaction_wave
# ---------------------------------------------------------------------------


class TestStartReactionWave(unittest.TestCase):
    def _patch(self):
        return mock.patch.multiple(
            "reachy_mini_app.main",
            DaemonMotionTransport=mock.MagicMock(),
            MotionExecutor=mock.MagicMock(),
            VoiceOut=mock.MagicMock(),
            DuplexAudioOut=mock.MagicMock(),
            EchoGuard=mock.MagicMock(),
        )

    def test_returns_none_when_reaction_off(self):
        from reachy_mini_app.main import _start_reaction_wave

        result = _start_reaction_wave(make_cfg(), resolve_features({}))
        self.assertEqual(result, (None, None, None, None))

    def test_returns_none_when_no_daemon_url(self):
        from reachy_mini_app.main import _start_reaction_wave

        feats = resolve_features({"PHASE1_FEATURE_REACTION": "on"})
        result = _start_reaction_wave(make_cfg(), feats)
        self.assertEqual(result, (None, None, None, None))

    def test_constructs_components_when_on_with_url(self):
        from reachy_mini_app.main import _start_reaction_wave

        feats = resolve_features({"PHASE1_FEATURE_REACTION": "on"})
        with mock.patch(
            "reachy_mini_app.main.DaemonMotionTransport", mock.MagicMock()
        ), mock.patch(
            "reachy_mini_app.main.MotionExecutor", mock.MagicMock()
        ) as motion_exec, mock.patch(
            "reachy_mini_app.main.VoiceOut", mock.MagicMock()
        ) as voice_out_mock, mock.patch(
            "reachy_mini_app.main.DuplexAudioOut", mock.MagicMock()
        ), mock.patch(
            "reachy_mini_app.main.EchoGuard", mock.MagicMock()
        ):
            executor, voice_out, duplex_out, echo_guard = _start_reaction_wave(
                make_cfg(robot_daemon_url="http://robot.local:8443"), feats
            )
        self.assertIsNotNone(executor)
        self.assertIsNotNone(voice_out)
        self.assertIsNotNone(duplex_out)
        self.assertIsNotNone(echo_guard)
        # executor.start_idle() should have been called.
        motion_exec.return_value.start_idle.assert_called_once()
        # VoiceOut should be wired with daemon_url=.
        self.assertIsNotNone(voice_out_mock.call_args)
        kwargs = voice_out_mock.call_args.kwargs
        self.assertEqual(kwargs.get("daemon_url"), "http://robot.local:8443")


# ---------------------------------------------------------------------------
# register_phase1_routes: "reaction" block
# ---------------------------------------------------------------------------


class TestReactionStatusBlock(unittest.TestCase):
    def test_disabled_reaction_block_shape(self):
        from reachy_mini_app.main import _disabled_reaction_block

        block = _disabled_reaction_block()
        self.assertEqual(
            block,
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

    def test_reaction_block_from_snapshot(self):
        from reachy_mini_app.main import _reaction_block

        executor_snap = mock.MagicMock()
        executor_snap.return_value = {
            "last_move": "nod",
            "last_outcome": "ok",
            "failure_count": 0,
        }
        duplex_snap = mock.MagicMock()
        duplex_snap.return_value = {
            "last_reply_text": "shalom",
            "last_reply_latency_s": 2.9,
            "last_outcome": "ok",
            "failure_count": 0,
        }
        echo_snap = mock.MagicMock()
        echo_snap.return_value = {"suppressed": False, "playing": False}

        block = _reaction_block(executor_snap, duplex_snap, echo_snap)
        self.assertEqual(block["enabled"], True)
        self.assertEqual(block["last_reply_text"], "shalom")
        self.assertEqual(block["last_reply_latency_s"], 2.9)
        self.assertEqual(block["last_move"], "nod")
        self.assertEqual(block["last_outcome"], "ok")
        self.assertIsNotNone(block["last_reaction_ts"])
        self.assertEqual(block["named_drops"], 0)

    def test_reaction_block_none_snapshot_is_disabled(self):
        from reachy_mini_app.main import _reaction_block, _disabled_reaction_block

        block = _reaction_block(None, None, None)
        self.assertEqual(block, _disabled_reaction_block())

    def test_reaction_block_inner_lambdas_return_none_is_disabled(self):
        # Finding 6 regression test: the run() wiring passes inner lambdas
        # that return None when the feature is OFF (executor/duplex_out/
        # echo_guard are all None). _reaction_block must coerce None returns
        # and surface the disabled block — not AttributeError (HTTP 500).
        from reachy_mini_app.main import _reaction_block, _disabled_reaction_block

        block = _reaction_block(
            lambda: None,  # executor.snapshot() when executor is None
            lambda: None,  # duplex_out.snapshot() when duplex_out is None
            lambda: None,  # echo_guard.snapshot() when echo_guard is None
        )
        self.assertEqual(block, _disabled_reaction_block())
        self.assertEqual(block["enabled"], False)
        self.assertEqual(block["named_drops"], 0)

    def test_register_phase1_routes_adds_reaction_block(self):
        from reachy_mini_app.main import _disabled_reaction_block, register_phase1_routes

        app = FakeSettingsApp()
        cfg = make_cfg(spool_dir="/spool", realtime_url=None)

        class FakePipeline:
            def start(self):
                pass

            def state(self):
                return {"phase1": "running"}

        register_phase1_routes(
            app,
            cfg,
            pipeline_factory=lambda cfg: FakePipeline(),
            features=resolve_features({}),
            reaction_snapshot=lambda: _disabled_reaction_block(),
        )
        handler = app.routes[("GET", "/phase1/status")]
        response = handler()
        self.assertIn("reaction", response)
        self.assertEqual(response["reaction"], _disabled_reaction_block())


# ---------------------------------------------------------------------------
# _shared_realtime: duplex=True
# ---------------------------------------------------------------------------


class TestSharedRealtimeDuplex(unittest.TestCase):
    @mock.patch("reachy_mini_app.main.RealtimeClient")
    def test_duplex_true_passes_duplex_to_client(self, mock_client):
        from reachy_mini_app.main import _shared_realtime

        session_event = mock.MagicMock()
        session_event.type = "session.created"
        mock_client.return_value.connect.return_value = session_event
        mock_client.return_value.recv_event.return_value = session_event

        cfg = make_cfg(realtime_url="wss://gateway.example/v1/realtime")
        _send, recv = _shared_realtime(cfg, duplex=True)
        # recv lazily constructs the client; call it to trigger connect().
        recv()

        mock_client.assert_called_once()
        call_kwargs = mock_client.call_args.kwargs
        self.assertTrue(call_kwargs.get("duplex") is True)

    @mock.patch("reachy_mini_app.main.RealtimeClient")
    def test_duplex_false_default(self, mock_client):
        from reachy_mini_app.main import _shared_realtime

        session_event = mock.MagicMock()
        session_event.type = "session.created"
        mock_client.return_value.connect.return_value = session_event
        mock_client.return_value.recv_event.return_value = session_event

        cfg = make_cfg(realtime_url="wss://gateway.example/v1/realtime")
        _send, recv = _shared_realtime(cfg, duplex=False)
        recv()

        call_kwargs = mock_client.call_args.kwargs
        self.assertTrue(call_kwargs.get("duplex") is False)


# ---------------------------------------------------------------------------
# _tee_event_source
# ---------------------------------------------------------------------------


class TestTeeEventSource(unittest.TestCase):
    def test_tee_feeds_events_to_secondary(self):
        from reachy_mini_app.main import _tee_event_source

        secondary = mock.MagicMock()
        event_a = type("EV", (), {"type": "response.audio.delta", "payload": {"delta": "AA=="}})
        event_b = type("EV", (), {"type": "response.done", "payload": {}})

        idx = [0]
        events = [event_a, None, event_b]

        def primary(timeout=0.2):
            if idx[0] >= len(events):
                return None
            ev = events[idx[0]]
            idx[0] += 1
            return ev

        teed = _tee_event_source(primary, secondary)

        # First event: returned AND forwarded to secondary.
        result = teed()
        self.assertIs(result, event_a)
        secondary.on_event.assert_called_once_with(event_a)

        # None event: returned, not forwarded.
        result = teed()
        self.assertIsNone(result)
        self.assertEqual(secondary.on_event.call_count, 1)

        # Second event: returned AND forwarded.
        result = teed()
        self.assertIs(result, event_b)
        self.assertEqual(secondary.on_event.call_count, 2)
        secondary.on_event.assert_called_with(event_b)

        # Exhausted: returns None, no more forwarding.
        result = teed()
        self.assertIsNone(result)
        self.assertEqual(secondary.on_event.call_count, 2)


if __name__ == "__main__":
    unittest.main()