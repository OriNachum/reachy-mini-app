"""B2 self-test: phase1 config resolution + mic_source resolver.

Stdlib unittest only (pytest is absent from the venv). Covers the
presence-not-truthiness rule for secrets and the config-driven mic
source validation.
"""
import unittest

from reachy_mini_app.phase1.config import Phase1Config, resolve
from reachy_mini_app.phase1.speech.mic_source import MIC_MODES, resolve_mic_source


class ConfigResolutionTests(unittest.TestCase):
    def test_unset_env_yields_none_and_defaults(self):
        cfg = resolve(env={})
        self.assertIsNone(cfg.realtime_url)
        self.assertIsNone(cfg.realtime_api_key)
        self.assertFalse(cfg.realtime_api_key_is_set)
        self.assertIsNone(cfg.app_host)
        self.assertEqual(cfg.mic_source, "none")
        self.assertIsNone(cfg.spool_dir)
        self.assertIsNone(cfg.hat_dir)

    def test_set_env_is_resolved_verbatim(self):
        env = {
            "REACHY_REALTIME_URL": "wss://gateway.example/v1/realtime",
            "REACHY_REALTIME_API_KEY": "secret-value",
            "REACHY_APP_HOST": "orin",
            "PHASE1_MIC_SOURCE": "sdk",
            "PHASE1_SPOOL_DIR": "/mnt/spool",
            "PHASE1_HAT_DIR": "/etc/hats",
        }
        cfg = resolve(env=env)
        self.assertEqual(cfg.realtime_url, env["REACHY_REALTIME_URL"])
        self.assertEqual(cfg.realtime_api_key, "secret-value")
        self.assertTrue(cfg.realtime_api_key_is_set)
        self.assertEqual(cfg.app_host, "orin")
        self.assertEqual(cfg.mic_source, "sdk")
        self.assertEqual(cfg.spool_dir, "/mnt/spool")
        self.assertEqual(cfg.hat_dir, "/etc/hats")

    def test_empty_string_key_is_present_not_unset(self):
        # Presence-not-truthiness: an empty value is SET (is_set True,
        # value ""), never coerced to unset/None, and does not fall
        # through to any default.
        cfg = resolve(env={"REACHY_REALTIME_API_KEY": ""})
        self.assertTrue(cfg.realtime_api_key_is_set)
        self.assertEqual(cfg.realtime_api_key, "")

    def test_unset_key_falls_through_to_none(self):
        cfg = resolve(env={"REACHY_APP_HOST": "orin"})
        self.assertFalse(cfg.realtime_api_key_is_set)
        self.assertIsNone(cfg.realtime_api_key)

    def test_empty_mic_source_is_present_and_stripped_of_default(self):
        # An explicitly empty PHASE1_MIC_SOURCE is *present*, so the
        # default must NOT silently apply; the resolver rejects it.
        cfg = resolve(env={"PHASE1_MIC_SOURCE": ""})
        self.assertEqual(cfg.mic_source, "")

    def test_default_mic_source_applies_only_when_unset(self):
        cfg = resolve(env={"PHASE1_MIC_SOURCE": "local"})
        self.assertEqual(cfg.mic_source, "local")


class MicSourceResolverTests(unittest.TestCase):
    def _cfg(self, mode: str) -> Phase1Config:
        return resolve(env={"PHASE1_MIC_SOURCE": mode})

    def test_valid_modes(self):
        for mode in ("sdk", "local", "none"):
            self.assertEqual(resolve_mic_source(self._cfg(mode)), mode)

    def test_modes_constant(self):
        self.assertEqual(MIC_MODES, ("sdk", "local", "none"))

    def test_unknown_mode_raises(self):
        with self.assertRaises(ValueError):
            resolve_mic_source(self._cfg("usb0"))

    def test_empty_mode_raises(self):
        with self.assertRaises(ValueError):
            resolve_mic_source(self._cfg(""))


if __name__ == "__main__":
    unittest.main()