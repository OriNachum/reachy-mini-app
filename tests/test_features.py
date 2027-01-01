"""W1 self-test: the feature-toggle layer (default-off discipline).

Stdlib unittest only — NO network, NO robot, NO motion, NO threads, NO live
unit interaction. Covers: defaults all off; on/off parsing incl.
case-insensitivity; unknown-value ValueError; vision-on-without-backend and
lora-on-without-adapter named errors; demo clamp constants <= 10.0; the
/phase1/status "features" surface on both route shapes.
"""

import os
import unittest
from pathlib import Path
from unittest import mock

from reachy_mini_app.phase1.config import DEFAULT_AUDIO_SAMPLE_HZ, Phase1Config
from reachy_mini_app.phase1.features import (
    DEMO_ANTENNA_CAP_DEG,
    DEMO_YAW_CAP_DEG,
    FEATURE_ENV_VARS,
    KNOWN_FEATURES,
    Features,
    clamp_amplitude,
    motion_posture,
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

ALL_OFF = {
    "vision": "off",
    "lora_adapters": "off",
    "demo_motion": "off",
    "torque_hold": "off",
    "audio_in": "off",
    "reaction": "off",
}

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


#: The example hats shipped with the repo (design §6), used to verify a real
#: hat loads end-to-end through _hat_block.
EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "hats" / "examples"


def make_hat_cfg(hat_tag):
    """A phase1 config with PHASE1_HAT_DIR + PHASE1_HAT_TAG pointed at an
    example hat (spool unset -> no pipeline threads)."""
    return Phase1Config(
        realtime_url=None,
        realtime_api_key=None,
        realtime_api_key_is_set=False,
        app_host=None,
        mic_source="none",
        spool_dir=None,
        hat_dir=str(EXAMPLES_DIR),
        hat_tag=hat_tag,
    )


class TestKnownFeatures(unittest.TestCase):
    def test_known_features_tuple(self):
        self.assertEqual(
            KNOWN_FEATURES,
            ("vision", "lora_adapters", "demo_motion", "torque_hold", "audio_in", "reaction"),
        )

    def test_one_env_var_per_feature(self):
        self.assertEqual(
            FEATURE_ENV_VARS,
            {
                "vision": "PHASE1_FEATURE_VISION",
                "lora_adapters": "PHASE1_FEATURE_LORA_ADAPTERS",
                "demo_motion": "PHASE1_FEATURE_DEMO_MOTION",
                "torque_hold": "PHASE1_FEATURE_TORQUE_HOLD",
                "audio_in": "PHASE1_FEATURE_AUDIO_IN",
                "reaction": "PHASE1_FEATURE_REACTION",
            },
        )


class TestResolveDefaults(unittest.TestCase):
    def test_unset_means_off(self):
        feats = resolve_features({})
        self.assertFalse(feats.vision)
        self.assertFalse(feats.lora_adapters)
        self.assertFalse(feats.demo_motion)
        self.assertFalse(feats.torque_hold)
        self.assertFalse(feats.audio_in)
        self.assertFalse(feats.reaction)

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
            "PHASE1_FEATURE_TORQUE_HOLD": "OFF",
            "PHASE1_FEATURE_REACTION": "off",
            **BACKED,
        }
        feats = resolve_features(env)
        self.assertTrue(feats.vision)
        self.assertFalse(feats.lora_adapters)
        self.assertTrue(feats.demo_motion)
        self.assertFalse(feats.torque_hold)
        self.assertFalse(feats.audio_in)
        self.assertFalse(feats.reaction)
        self.assertEqual(
            feats.state(),
            {
                "vision": "on",
                "lora_adapters": "off",
                "demo_motion": "on",
                "torque_hold": "off",
                "audio_in": "off",
                "reaction": "off",
            },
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
        self.assertFalse(feats.reaction)
        self.assertEqual(
            feats.state(),
            {
                "vision": "off",
                "lora_adapters": "off",
                "demo_motion": "on",
                "torque_hold": "off",
                "audio_in": "off",
                "reaction": "off",
            },
        )

    def test_torque_hold_needs_no_backing(self):
        # torque_hold, like demo_motion, gates the motion posture itself — no
        # model/backing env var required.
        feats = resolve_features({"PHASE1_FEATURE_TORQUE_HOLD": "on"})
        self.assertTrue(feats.torque_hold)
        self.assertFalse(feats.demo_motion)
        self.assertFalse(feats.reaction)
        self.assertEqual(
            feats.state(),
            {
                "vision": "off",
                "lora_adapters": "off",
                "demo_motion": "off",
                "torque_hold": "on",
                "audio_in": "off",
                "reaction": "off",
            },
        )

    def test_demo_motion_and_torque_hold_are_mutually_exclusive(self):
        # Both on -> a named motion_mode_conflict at resolve time, never silent.
        with self.assertRaises(ValueError) as ctx:
            resolve_features(
                {
                    "PHASE1_FEATURE_DEMO_MOTION": "on",
                    "PHASE1_FEATURE_TORQUE_HOLD": "on",
                }
            )
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("motion_mode_conflict:"))
        self.assertIn("demo_motion", msg)
        self.assertIn("torque_hold", msg)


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


class TestMotionPosture(unittest.TestCase):
    """motion_posture: a pure decision (no robot, no motion, no threads).
    demo -> "demo", torque_hold -> "hold", neither -> "idle". Mutual
    exclusivity is enforced by resolve_features (motion_mode_conflict); a
    hand-built both-on Features still degrades to "demo" (defense in depth)."""

    def test_demo_motion_is_demo_posture(self):
        feats = Features(vision=False, lora_adapters=False, demo_motion=True)
        self.assertEqual(motion_posture(feats), "demo")

    def test_torque_hold_is_hold_posture(self):
        feats = Features(vision=False, lora_adapters=False, demo_motion=False, torque_hold=True)
        self.assertEqual(motion_posture(feats), "hold")

    def test_neither_is_idle_posture(self):
        feats = Features(vision=False, lora_adapters=False, demo_motion=False)
        self.assertEqual(motion_posture(feats), "idle")

    def test_demo_wins_over_torque_hold_defense_in_depth(self):
        feats = Features(vision=False, lora_adapters=False, demo_motion=True, torque_hold=True)
        self.assertEqual(motion_posture(feats), "demo")

    def test_posture_from_resolved_env(self):
        hold = resolve_features({"PHASE1_FEATURE_TORQUE_HOLD": "on"})
        demo = resolve_features({"PHASE1_FEATURE_DEMO_MOTION": "on"})
        idle = resolve_features({})
        self.assertEqual(motion_posture(hold), "hold")
        self.assertEqual(motion_posture(demo), "demo")
        self.assertEqual(motion_posture(idle), "idle")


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
            {
                "vision": "off",
                "lora_adapters": "off",
                "demo_motion": "on",
                "torque_hold": "off",
                "audio_in": "off",
                "reaction": "off",
            },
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
                "audio": {
                    "enabled": False,
                    "mic_source": "none",
                    "sample_hz": DEFAULT_AUDIO_SAMPLE_HZ,
                    "last_outcome": None,
                    "last_failure": None,
                    "last_failure_detail": None,
                    "last_audio_peak": 0.0,
                    "proposals_written": 0,
                },
                "reaction": {
                    "enabled": False,
                    "last_reply_text": None,
                    "last_reply_latency_s": None,
                    "last_move": None,
                    "last_outcome": None,
                    "last_reaction_ts": None,
                    "named_drops": 0,
                },
                "hat": {"hat": "not configured"},
            },
        )


@unittest.skipUnless(HAVE_TESTCLIENT, TESTCLIENT_SKIP_REASON)
class TestHatBlock(unittest.TestCase):
    """_hat_block: the /phase1/status hat surface — an example hat loads
    end-to-end (PHASE1_HAT_DIR + PHASE1_HAT_TAG), a bad tag degrades by name,
    unset -> a named "not configured" block. Mirrors the vision degradation
    pattern: a hat error never crashes the runtime."""

    def test_unconfigured_hat_block_is_named(self):
        cfg = make_cfg(None)  # hat_dir None, hat_tag None
        self.assertEqual(main_mod._hat_block(cfg), {"hat": "not configured"})

    def test_example_hat_loads_end_to_end(self):
        # PHASE1_HAT_DIR + PHASE1_HAT_TAG -> the chef example hat loads and
        # its explicit decider_domain (the §10 R-LORA seam) is surfaced.
        block = main_mod._hat_block(make_hat_cfg("chef"))
        self.assertEqual(block["hat"], "active")
        self.assertEqual(block["tag"], "chef")
        self.assertEqual(block["decider_domain"], "general")
        self.assertEqual(block["notes"], [])

    def test_unknown_tag_degrades_by_name(self):
        # A hat that does not exist must NOT crash the runtime; it surfaces
        # the named hat_not_found error.
        block = main_mod._hat_block(make_hat_cfg("nonexistent-hat"))
        self.assertEqual(block["hat"], "error")
        self.assertIn("hat_not_found", block["error"])

    def test_hat_dir_set_but_tag_unset_is_not_configured(self):
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=str(EXAMPLES_DIR),
            hat_tag=None,
        )
        self.assertEqual(main_mod._hat_block(cfg), {"hat": "not configured"})


if __name__ == "__main__":
    unittest.main()
