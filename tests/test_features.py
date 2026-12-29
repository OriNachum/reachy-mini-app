"""W1 self-test: the feature-toggle layer (default-off discipline).

Stdlib unittest only — NO network, NO robot, NO motion, NO threads, NO live
unit interaction. Covers: defaults all off; on/off parsing incl.
case-insensitivity; unknown-value ValueError; vision-on-without-backend and
lora-on-without-adapter named errors; demo clamp constants <= 10.0; the
/phase1/status "features" surface on both route shapes.
"""

import os
import unittest
from unittest import mock

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.features import (
    DEMO_ANTENNA_CAP_DEG,
    DEMO_YAW_CAP_DEG,
    FEATURE_ENV_VARS,
    KNOWN_FEATURES,
    Features,
    clamp_amplitude,
    resolve_features,
)

try:  # route tests need fastapi + httpx (TestClient); skip honestly if absent
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import reachy_mini_app.main as main_mod

    HAVE_TESTCLIENT = True
    TESTCLIENT_SKIP_REASON = ""
except Exception as exc:  # pragma: no cover - environment-dependent
    HAVE_TESTCLIENT = False
    TESTCLIENT_SKIP_REASON = f"TestClient unavailable: {exc}"

ALL_OFF = {"vision": "off", "lora_adapters": "off", "demo_motion": "off"}

BACKED = {
    "PHASE1_VISION_BACKEND": "test-backend",
    "PHASE1_DECIDER_ADAPTER": "test-adapter",
}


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


class TestKnownFeatures(unittest.TestCase):
    def test_known_features_tuple(self):
        self.assertEqual(KNOWN_FEATURES, ("vision", "lora_adapters", "demo_motion"))

    def test_one_env_var_per_feature(self):
        self.assertEqual(
            FEATURE_ENV_VARS,
            {
                "vision": "PHASE1_FEATURE_VISION",
                "lora_adapters": "PHASE1_FEATURE_LORA_ADAPTERS",
                "demo_motion": "PHASE1_FEATURE_DEMO_MOTION",
            },
        )


class TestResolveDefaults(unittest.TestCase):
    def test_unset_means_off(self):
        feats = resolve_features({})
        self.assertFalse(feats.vision)
        self.assertFalse(feats.lora_adapters)
        self.assertFalse(feats.demo_motion)

    def test_state_shape_all_off(self):
        self.assertEqual(resolve_features({}).state(), ALL_OFF)

    def test_features_is_frozen(self):
        feats = resolve_features({})
        with self.assertRaises(AttributeError):
            feats.vision = True


class TestToggleParsing(unittest.TestCase):
    def test_on_off_case_insensitive(self):
        env = {
            "PHASE1_FEATURE_VISION": "ON",
            "PHASE1_FEATURE_LORA_ADAPTERS": "Off",
            "PHASE1_FEATURE_DEMO_MOTION": "on",
            **BACKED,
        }
        feats = resolve_features(env)
        self.assertTrue(feats.vision)
        self.assertFalse(feats.lora_adapters)
        self.assertTrue(feats.demo_motion)
        self.assertEqual(
            feats.state(),
            {"vision": "on", "lora_adapters": "off", "demo_motion": "on"},
        )

    def test_unknown_value_raises_naming_feature_and_allowed_values(self):
        for bad in ("maybe", "1", "yes", "", "  "):
            for feature, name in FEATURE_ENV_VARS.items():
                with self.subTest(value=bad, feature=feature):
                    with self.assertRaises(ValueError) as ctx:
                        resolve_features({name: bad, **BACKED})
                    msg = str(ctx.exception)
                    self.assertIn(feature, msg)
                    self.assertIn(name, msg)
                    self.assertIn("on", msg)
                    self.assertIn("off", msg)

    def test_default_resolution_reads_os_environ(self):
        env = {"PHASE1_FEATURE_DEMO_MOTION": "on"}
        with mock.patch.dict(os.environ, env, clear=True):
            feats = resolve_features()
        self.assertTrue(feats.demo_motion)
        self.assertFalse(feats.vision)


class TestBackingRequirements(unittest.TestCase):
    def test_vision_on_without_backend_raises_named_error(self):
        with self.assertRaises(ValueError) as ctx:
            resolve_features({"PHASE1_FEATURE_VISION": "on"})
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("vision_unsupported:"))
        self.assertIn("no vision model configured", msg)

    def test_vision_on_with_backend_present_counts_as_backed(self):
        # config.py discipline: PRESENCE of the name, not truthiness — a
        # set-but-empty value still counts as "set".
        feats = resolve_features({"PHASE1_FEATURE_VISION": "on", "PHASE1_VISION_BACKEND": ""})
        self.assertTrue(feats.vision)

    def test_lora_on_without_adapter_raises_named_error(self):
        with self.assertRaises(ValueError) as ctx:
            resolve_features({"PHASE1_FEATURE_LORA_ADAPTERS": "on"})
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("lora_adapters_unsupported:"))
        self.assertIn("no decision adapter", msg)

    def test_lora_on_with_adapter_present_counts_as_backed(self):
        feats = resolve_features(
            {"PHASE1_FEATURE_LORA_ADAPTERS": "on", "PHASE1_DECIDER_ADAPTER": "x"}
        )
        self.assertTrue(feats.lora_adapters)

    def test_demo_motion_needs_no_backing(self):
        feats = resolve_features({"PHASE1_FEATURE_DEMO_MOTION": "on"})
        self.assertTrue(feats.demo_motion)
        self.assertEqual(
            feats.state(),
            {"vision": "off", "lora_adapters": "off", "demo_motion": "on"},
        )


class TestDemoCapConstants(unittest.TestCase):
    def test_caps_are_at_most_ten_degrees(self):
        self.assertLessEqual(DEMO_YAW_CAP_DEG, 10.0)
        self.assertLessEqual(DEMO_ANTENNA_CAP_DEG, 10.0)
        self.assertEqual(DEMO_YAW_CAP_DEG, 10.0)
        self.assertEqual(DEMO_ANTENNA_CAP_DEG, 10.0)

    def test_clamp_reduces_scaffold_amplitudes_to_the_cap(self):
        # The scaffold loop ships 30 deg yaw / 25 deg antennas; clamped they
        # must sit at (never above) the standing 10 deg cap.
        self.assertEqual(clamp_amplitude(30.0, DEMO_YAW_CAP_DEG), 10.0)
        self.assertEqual(clamp_amplitude(25.0, DEMO_ANTENNA_CAP_DEG), 10.0)

    def test_clamp_preserves_amplitudes_below_the_cap(self):
        self.assertEqual(clamp_amplitude(5.0, DEMO_YAW_CAP_DEG), 5.0)
        self.assertEqual(clamp_amplitude(0.0, DEMO_ANTENNA_CAP_DEG), 0.0)


class _StubPipeline:
    """Thread-free pipeline stub: register_phase1_routes only needs
    start()/stop()/state() plus the muted attribute for the mute route."""

    def __init__(self, state):
        self._state = dict(state)
        self.started = False
        self.muted = False

    def start(self):
        self.started = True

    def stop(self):
        pass

    def mute(self):
        self.muted = True

    def unmute(self):
        self.muted = False

    def state(self):
        return dict(self._state)


@unittest.skipUnless(HAVE_TESTCLIENT, TESTCLIENT_SKIP_REASON)
class TestPhase1StatusFeatures(unittest.TestCase):
    def test_status_configured_gains_features(self):
        app = FastAPI()
        stub = _StubPipeline({"phase1": "running", "counts": {"ok": 0, "reject": 0, "abstain": 0}})
        returned = main_mod.register_phase1_routes(
            app,
            make_cfg("/tmp/unused-by-stub-spool-dir"),
            pipeline_factory=lambda cfg: stub,
            features=Features(vision=False, lora_adapters=False, demo_motion=True),
        )
        self.assertIs(returned, stub)
        self.assertTrue(stub.started)

        body = TestClient(app).get("/phase1/status").json()
        self.assertEqual(body["phase1"], "running")
        self.assertEqual(body["counts"], {"ok": 0, "reject": 0, "abstain": 0})
        self.assertEqual(
            body["features"],
            {"vision": "off", "lora_adapters": "off", "demo_motion": "on"},
        )

    def test_status_unconfigured_gains_features(self):
        app = FastAPI()
        with mock.patch.dict(os.environ, {}, clear=True):
            returned = main_mod.register_phase1_routes(app, make_cfg(None))
        self.assertIsNone(returned)  # no pipeline, no threads

        body = TestClient(app).get("/phase1/status").json()
        self.assertEqual(
            body,
            {
                "phase1": "not configured",
                "features": ALL_OFF,
                "vision": {
                    "enabled": False,
                    "backend_set": False,
                    "sample_hz": 0.2,
                    "last_outcome": None,
                    "last_failure": None,
                    "last_text": None,
                    "observations_count": 0,
                },
            },
        )


if __name__ == "__main__":
    unittest.main()
