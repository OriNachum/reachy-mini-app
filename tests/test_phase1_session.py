"""Tests for the phase-1 session flow (B6a).

Mocks only: no network, no daemon, no state-changing calls. Every injectable
of SessionFlow is a plain callable; these tests replace them with
recording stubs.
"""

import unittest
from unittest import mock

from reachy_mini_app.phase1.session import (
    SessionFlow,
    SessionFlowError,
    parse_host_pin,
)


class ParseHostPinTest(unittest.TestCase):
    """INT-3 fix: the pin must normalize into SDK-ready bare host + port
    and feed the gate/state/acquire HTTP path."""

    def test_url_shape(self):
        self.assertEqual(
            parse_host_pin("http://100.68.142.13:8000"),
            ("100.68.142.13", 8000, "http://100.68.142.13:8000"),
        )

    def test_bare_host_defaults_to_fixed_port(self):
        self.assertEqual(
            parse_host_pin("robot.local"),
            ("robot.local", 8000, "http://robot.local:8000"),
        )

    def test_host_port_pair(self):
        self.assertEqual(
            parse_host_pin("192.168.1.162:8000"),
            ("192.168.1.162", 8000, "http://192.168.1.162:8000"),
        )

    def test_explicit_https_scheme_is_kept(self):
        self.assertEqual(
            parse_host_pin("https://robot.local:8443"),
            ("robot.local", 8443, "https://robot.local:8443"),
        )

    def test_flow_with_pinned_base_url_gates_against_the_pin(self):
        gate_urls = []
        _host, _port, base_url = parse_host_pin("http://robot.local:8000")
        flow = SessionFlow(
            host="robot.local",
            base_url=base_url,
            gate_runner=lambda url: gate_urls.append(url) or False,
            state_reader=mock.Mock(return_value={"media_released": True}),
            acquire=mock.Mock(return_value=True),
            app_factory=RecordingFactory(),
        )
        with self.assertRaises(SessionFlowError):
            flow.prepare()
        self.assertEqual(gate_urls, ["http://robot.local:8000"])


class RecordingFactory:
    """Records calls and kwargs; returns a fake app or raises on demand."""

    def __init__(self, exc=None):
        self.calls = []
        self.exc = exc

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        return mock.Mock(name="fake_app")


class GateFailureTest(unittest.TestCase):
    def test_abort_before_construction_and_no_state_calls(self):
        state_reader = mock.Mock(return_value={"media_released": True})
        acquire = mock.Mock(return_value=True)
        factory = RecordingFactory()
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: False,
            state_reader=state_reader,
            acquire=acquire,
            release=mock.Mock(return_value=True),
            app_factory=factory,
        )
        with self.assertRaises(SessionFlowError):
            flow.prepare()
        state_reader.assert_not_called()
        acquire.assert_not_called()
        self.assertEqual(factory.calls, [])
        self.assertEqual(flow.decision.action, "abort")


class RestingStateTest(unittest.TestCase):
    def test_resting_state_acquires_once_then_records_decision(self):
        acquire = mock.Mock(return_value=True)
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=acquire,
            release=mock.Mock(return_value=True),
        )
        decision = flow.prepare()
        acquire.assert_called_once()
        self.assertTrue(flow.acquired)
        self.assertEqual(decision.action, "acquire_then_construct")
        self.assertEqual(decision.media_backend, "webrtc")
        self.assertEqual(decision.host, "robot.local")

    def test_acquire_failure_aborts_with_named_error(self):
        release = mock.Mock(return_value=True)
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: False,
            release=release,
        )
        with self.assertRaises(SessionFlowError) as ctx:
            flow.prepare()
        self.assertIn("acquire failed", str(ctx.exception))
        self.assertFalse(flow.acquired)
        flow.shutdown()
        release.assert_not_called()


class MediaUpTest(unittest.TestCase):
    def test_media_up_constructs_direct_without_state_changes(self):
        acquire = mock.Mock(return_value=True)
        release = mock.Mock(return_value=True)
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": False},
            acquire=acquire,
            release=release,
        )
        decision = flow.prepare()
        acquire.assert_not_called()
        self.assertFalse(flow.acquired)
        self.assertEqual(decision.action, "construct_direct")
        flow.shutdown()
        release.assert_not_called()


class ShutdownReleaseTest(unittest.TestCase):
    def test_release_exactly_once_only_if_acquired(self):
        release = mock.Mock(return_value=True)
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: True,
            release=release,
        )
        flow.prepare()
        flow.shutdown()
        flow.shutdown()
        release.assert_called_once()
        self.assertTrue(flow.released)

    def test_no_release_when_not_acquired(self):
        release = mock.Mock(return_value=True)
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": False},
            acquire=mock.Mock(return_value=True),
            release=release,
        )
        flow.prepare()
        flow.shutdown()
        flow.shutdown()
        release.assert_not_called()


class ConstructionTest(unittest.TestCase):
    def test_construction_failure_is_named_and_not_retried(self):
        factory = RecordingFactory(exc=ConnectionRefusedError("refused"))
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: True,
            release=mock.Mock(return_value=True),
            app_factory=factory,
            producer_ready=lambda: True,
        )
        flow.prepare()
        with self.assertRaises(SessionFlowError) as ctx:
            flow.launch()
        self.assertIn("ConnectionRefusedError", str(ctx.exception))
        self.assertIn("no retry", str(ctx.exception))
        self.assertEqual(len(factory.calls), 1)

    def test_factory_receives_explicit_backend_and_host_pin(self):
        factory = RecordingFactory()
        flow = SessionFlow(
            host="robot.local",
            media_backend="webrtc",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: True,
            release=mock.Mock(return_value=True),
            app_factory=factory,
            producer_ready=lambda: True,
        )
        flow.prepare()
        flow.launch()
        self.assertEqual(factory.calls, [{"media_backend": "webrtc", "host": "robot.local"}])

    def test_launch_before_prepare_raises(self):
        flow = SessionFlow(
            host="robot.local",
            app_factory=RecordingFactory(),
        )
        with self.assertRaises(SessionFlowError):
            flow.launch()


class ProducerReadinessTest(unittest.TestCase):
    def test_wait_for_producer_proceeds_when_ready(self):
        probe = mock.Mock(return_value=True)
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: True,
            release=mock.Mock(return_value=True),
            producer_ready=probe,
        )
        flow.prepare()
        flow.wait_for_producer()  # must not raise
        probe.assert_called_once()

    def test_wait_for_producer_times_out_with_named_error(self):
        probe = mock.Mock(return_value=False)
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: True,
            release=mock.Mock(return_value=True),
            producer_ready=probe,
        )
        flow.prepare()
        with self.assertRaises(SessionFlowError) as ctx:
            flow.wait_for_producer()
        self.assertIn("reachymini", str(ctx.exception))
        self.assertIn("not ready", str(ctx.exception))

    def test_launch_producer_not_ready_aborts_before_construction(self):
        factory = RecordingFactory()
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: True,
            release=mock.Mock(return_value=True),
            app_factory=factory,
            producer_ready=lambda: False,
        )
        flow.prepare()
        with self.assertRaises(SessionFlowError):
            flow.launch()
        self.assertEqual(factory.calls, [])  # construction never attempted

    def test_prepare_captures_wlan_ip_as_signalling_host(self):
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {
                "media_released": True,
                "wlan_ip": "10.0.0.5",
            },
            acquire=lambda url: True,
            release=mock.Mock(return_value=True),
            producer_ready=lambda: True,
        )
        flow.prepare()
        self.assertEqual(flow._signalling_host, "10.0.0.5")

    def test_signalling_host_falls_back_to_pin_without_wlan_ip(self):
        flow = SessionFlow(
            host="robot.local",
            gate_runner=lambda url: True,
            state_reader=lambda url: {"media_released": True},
            acquire=lambda url: True,
            release=mock.Mock(return_value=True),
            producer_ready=lambda: True,
        )
        flow.prepare()
        self.assertEqual(flow._signalling_host, "robot.local")


class DefaultsTest(unittest.TestCase):
    def test_default_backend_is_webrtc_and_gate_script_exists(self):
        from pathlib import Path

        from reachy_mini_app.phase1.session import (
            DEFAULT_GATE_SCRIPT,
            DEFAULT_MEDIA_BACKEND,
        )

        self.assertEqual(DEFAULT_MEDIA_BACKEND, "webrtc")
        self.assertTrue(Path(DEFAULT_GATE_SCRIPT).is_file())


if __name__ == "__main__":
    unittest.main()
