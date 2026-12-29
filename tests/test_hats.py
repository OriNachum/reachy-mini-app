"""T10 self-test: NFC hat config loader — narrow-only permissions.

Stdlib unittest only. Mocks only — NO network, NO robot, NO daemon.
Invariants asserted: a hat's capabilities must be a SUBSET of the
frozen BASE_CAPABILITIES ceiling (widening raises the named
``hat_permissions_widen_rejected`` error, never silent); adapters
resolve by name against an injectable registry whose DEFAULT is EMPTY
(unregistered -> None + a named ``adapter_unregistered`` note, never a
fabricated model); hat_dir unset -> named ``hat_dir_unconfigured``
error; unknown tag -> named ``hat_not_found`` error; instructions,
voice and preferences pass through verbatim; hat swap = load() again
with no global mutable state. The three example hats
(hats/examples/{chef,pirate,royal}.json, design §6) all load cleanly.
"""

import json
import tempfile
import unittest
from pathlib import Path

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.hats.config_loader import (
    BASE_CAPABILITIES,
    HatConfigError,
    HatConfigLoader,
)

EXAMPLES_DIR = Path(__file__).resolve().parents[1] / "hats" / "examples"
EXAMPLE_TAGS = ("chef", "pirate", "royal")


def make_cfg(hat_dir):
    return Phase1Config(
        realtime_url=None,
        realtime_api_key=None,
        realtime_api_key_is_set=False,
        app_host=None,
        mic_source="none",
        spool_dir=None,
        hat_dir=hat_dir,
    )


def write_hat(dirpath, tag, capabilities=None, **overrides):
    definition = {
        "tag": tag,
        "instructions": f"be the {tag}",
        "voice": {"profile": f"{tag}-voice"},
        "adapters": {"decision": None, "vla": None},
        "permissions": {
            "capabilities": (
                sorted(capabilities) if capabilities is not None else sorted(BASE_CAPABILITIES)
            )
        },
        "preferences": {"movement": "neutral"},
    }
    definition.update(overrides)
    path = Path(dirpath) / f"{tag}.json"
    path.write_text(json.dumps(definition), encoding="utf-8")
    return path


class TestExampleHats(unittest.TestCase):
    """The three example hats of design §6 load cleanly, inside the ceiling."""

    def test_all_examples_load_cleanly(self):
        loader = HatConfigLoader(make_cfg(str(EXAMPLES_DIR)))
        for tag in EXAMPLE_TAGS:
            with self.subTest(tag=tag):
                active = loader.load(tag)
                self.assertEqual(active["tag"], tag)
                self.assertIsInstance(active["instructions"], str)
                self.assertIn("profile", active["voice"])
                self.assertIsInstance(active["preferences"], dict)
                granted = active["permissions"]["capabilities"]
                self.assertLessEqual(set(granted), set(BASE_CAPABILITIES))

    def test_examples_have_distinct_configs(self):
        loader = HatConfigLoader(make_cfg(str(EXAMPLES_DIR)))
        instructions = {tag: loader.load(tag)["instructions"] for tag in EXAMPLE_TAGS}
        voices = {tag: loader.load(tag)["voice"]["profile"] for tag in EXAMPLE_TAGS}
        self.assertEqual(len(set(instructions.values())), len(EXAMPLE_TAGS))
        self.assertEqual(len(set(voices.values())), len(EXAMPLE_TAGS))

    def test_pass_through_verbatim(self):
        loader = HatConfigLoader(make_cfg(str(EXAMPLES_DIR)))
        active = loader.load("chef")
        definition = json.loads((EXAMPLES_DIR / "chef.json").read_text(encoding="utf-8"))
        self.assertEqual(active["instructions"], definition["instructions"])
        self.assertEqual(active["voice"], definition["voice"])
        self.assertEqual(active["preferences"], definition["preferences"])
        self.assertEqual(
            active["permissions"]["capabilities"], sorted(definition["permissions"]["capabilities"])
        )


class TestNarrowingOnly(unittest.TestCase):
    """A hat can never widen permissions; granted = intersection."""

    def test_widening_capability_raises_named_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "sneaky", capabilities=["speech", "self_replicate"])
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("sneaky")
            message = str(ctx.exception)
            self.assertTrue(message.startswith("hat_permissions_widen_rejected:"), message)
            self.assertIn("self_replicate", message)

    def test_widening_raises_even_when_base_injected(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "sneaky", capabilities=["speech", "gravity_well"])
            loader = HatConfigLoader(make_cfg(tmp), base_capabilities=frozenset({"speech"}))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("sneaky")
            self.assertTrue(str(ctx.exception).startswith("hat_permissions_widen_rejected:"))

    def test_narrowing_subset_is_granted_as_intersection(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "quiet", capabilities=["speech"])
            loader = HatConfigLoader(make_cfg(tmp))
            active = loader.load("quiet")
            self.assertEqual(active["permissions"]["capabilities"], ["speech"])
            self.assertLess(set(active["permissions"]["capabilities"]), set(BASE_CAPABILITIES))

    def test_empty_capabilities_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "statue", capabilities=[])
            loader = HatConfigLoader(make_cfg(tmp))
            active = loader.load("statue")
            self.assertEqual(active["permissions"]["capabilities"], [])


class TestErrors(unittest.TestCase):
    """Named errors: unconfigured dir, unknown tag, invalid definition."""

    def test_hat_dir_unset_named_error(self):
        cfg = make_cfg(None)
        with self.assertRaises(HatConfigError) as ctx:
            HatConfigLoader(cfg)
        self.assertTrue(
            str(ctx.exception).startswith("hat_dir_unconfigured: PHASE1_HAT_DIR is not set")
        )

    def test_unknown_tag_named_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("wizard")
            message = str(ctx.exception)
            self.assertTrue(message.startswith("hat_not_found:"), message)
            self.assertIn("wizard", message)

    def test_missing_required_key_names_file_and_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.json"
            path.write_text(json.dumps({"tag": "broken", "instructions": "x"}), encoding="utf-8")
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("broken")
            message = str(ctx.exception)
            self.assertTrue(message.startswith("hat_definition_invalid:"), message)
            self.assertIn("broken.json", message)
            self.assertIn("voice", message)

    def test_unknown_key_names_file_and_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "extra", extra_key="nope")
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("extra")
            message = str(ctx.exception)
            self.assertTrue(message.startswith("hat_definition_invalid:"), message)
            self.assertIn("extra_key", message)

    def test_malformed_json_named_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "bad.json").write_text("{not json", encoding="utf-8")
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("bad")
            self.assertTrue(str(ctx.exception).startswith("hat_definition_invalid:"))

    def test_tag_mismatch_named_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            definition = {
                "tag": "pirate",
                "instructions": "x",
                "voice": {},
                "adapters": {},
                "permissions": {"capabilities": []},
                "preferences": {},
            }
            (Path(tmp) / "chef.json").write_text(json.dumps(definition), encoding="utf-8")
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("chef")
            self.assertTrue(str(ctx.exception).startswith("hat_definition_invalid:"))


class TestAdapterResolution(unittest.TestCase):
    """Adapters resolve by name; default registry is EMPTY (no trained model)."""

    def test_default_empty_registry_resolves_none_with_named_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(
                tmp,
                "named",
                adapters={"decision": "smolvla-decision-v1", "vla": "smolvla-v1"},
            )
            loader = HatConfigLoader(make_cfg(tmp))
            active = loader.load("named")
            self.assertIsNone(active["adapters"]["decision"])
            self.assertIsNone(active["adapters"]["vla"])
            self.assertEqual(
                active["notes"],
                [
                    "adapter_unregistered: decision 'smolvla-decision-v1' "
                    "-> None (no trained model)",
                    "adapter_unregistered: vla 'smolvla-v1' -> None (no trained model)",
                ],
            )

    def test_injected_registry_resolves_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "named", adapters={"decision": "trained-adapter", "vla": None})
            sentinel = object()
            loader = HatConfigLoader(make_cfg(tmp), adapter_registry={"trained-adapter": sentinel})
            active = loader.load("named")
            self.assertIs(active["adapters"]["decision"], sentinel)
            self.assertIsNone(active["adapters"]["vla"])
            self.assertEqual(active["notes"], [])

    def test_null_adapters_pass_through_without_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "plain")
            loader = HatConfigLoader(make_cfg(tmp))
            active = loader.load("plain")
            self.assertEqual(active["adapters"], {"decision": None, "vla": None})
            self.assertEqual(active["notes"], [])


class TestDeciderDomain(unittest.TestCase):
    """The §10 R-LORA seam: the loader returns an explicit decider_domain.

    A hat may name a decider domain via the optional ``decider`` key; when
    absent the domain defaults to ``general``. A present-but-invalid value is
    a named error, never silent. The domain is threaded into GatewayProposer
    by proposer_for_hat (covered in test_phase1_spool.py).
    """

    def test_default_domain_is_general_when_hat_has_no_decider(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "plain")
            loader = HatConfigLoader(make_cfg(tmp))
            active = loader.load("plain")
            self.assertEqual(active["decider_domain"], "general")

    def test_examples_load_with_default_general_domain(self):
        loader = HatConfigLoader(make_cfg(str(EXAMPLES_DIR)))
        for tag in EXAMPLE_TAGS:
            with self.subTest(tag=tag):
                active = loader.load(tag)
                self.assertEqual(active["decider_domain"], "general")

    def test_explicit_decider_field_is_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "specialist", decider="reachy-v1")
            loader = HatConfigLoader(make_cfg(tmp))
            active = loader.load("specialist")
            self.assertEqual(active["decider_domain"], "reachy-v1")

    def test_decider_is_allowed_optional_key(self):
        # A hat carrying a decider field must NOT raise the unknown-key error.
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "withdec", decider="general")
            loader = HatConfigLoader(make_cfg(tmp))
            active = loader.load("withdec")  # must not raise
            self.assertEqual(active["decider_domain"], "general")

    def test_non_string_decider_is_named_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "bad", decider=123)
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("bad")
            message = str(ctx.exception)
            self.assertTrue(message.startswith("hat_definition_invalid:"), message)
            self.assertIn("decider", message)

    def test_blank_string_decider_is_named_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "bad", decider="   ")
            loader = HatConfigLoader(make_cfg(tmp))
            with self.assertRaises(HatConfigError) as ctx:
                loader.load("bad")
            message = str(ctx.exception)
            self.assertTrue(message.startswith("hat_definition_invalid:"), message)
            self.assertIn("decider", message)


class TestNoGlobalState(unittest.TestCase):
    """Hat swap = load() again with the new tag; no global mutable state."""

    def test_swap_returns_new_config_each_time(self):
        loader = HatConfigLoader(make_cfg(str(EXAMPLES_DIR)))
        first = loader.load("pirate")
        second = loader.load("royal")
        third = loader.load("pirate")
        self.assertNotEqual(first["tag"], second["tag"])
        self.assertEqual(first["instructions"], third["instructions"])
        self.assertIsNot(first, third)
        self.assertNotEqual(first["preferences"], second["preferences"])

    def test_two_loaders_are_independent(self):
        loader_a = HatConfigLoader(make_cfg(str(EXAMPLES_DIR)))
        with tempfile.TemporaryDirectory() as tmp:
            write_hat(tmp, "chef", capabilities=["speech"])
            loader_b = HatConfigLoader(make_cfg(tmp))
            a = loader_a.load("chef")
            b = loader_b.load("chef")
            self.assertGreater(
                len(a["permissions"]["capabilities"]), len(b["permissions"]["capabilities"])
            )


if __name__ == "__main__":
    unittest.main()
