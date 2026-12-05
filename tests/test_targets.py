import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from blocks.targets import JUICESHOP, MATTERMOST, NAVIQ, TARGETS, _build_targets, discovery_evidence_dir, get_target


class TestJuiceShopHiddenUnlessEnabled(unittest.TestCase):
    """
    Juice Shop (third target) must be invisible everywhere in the pipeline
    unless JUICESHOP_ENABLED is exactly "true" - including api.py's
    TARGETS.values() listing (the UI's target picker reads that directly,
    not get_target()), so the gate has to live in the TARGETS dict itself,
    not just inside get_target(). _build_targets() is the testable builder
    the module-level TARGETS assignment calls at import time; tests call it
    directly with an injected flag instead of needing to reload the module
    to flip the env var before import time runs.
    """

    def test_hidden_by_default(self):
        targets = _build_targets(juiceshop_enabled=False)
        self.assertNotIn("juiceshop", targets)

    def test_visible_when_enabled(self):
        targets = _build_targets(juiceshop_enabled=True)
        self.assertIn("juiceshop", targets)
        self.assertIs(targets["juiceshop"], JUICESHOP)

    def test_mattermost_and_naviq_always_present_either_way(self):
        for enabled in (True, False):
            targets = _build_targets(juiceshop_enabled=enabled)
            self.assertIs(targets["mattermost"], MATTERMOST)
            self.assertIs(targets["naviq"], NAVIQ)

    def test_reads_the_real_env_var_when_not_overridden(self):
        with patch.dict("os.environ", {"JUICESHOP_ENABLED": "true"}):
            self.assertIn("juiceshop", _build_targets())
        with patch.dict("os.environ", {"JUICESHOP_ENABLED": "false"}):
            self.assertNotIn("juiceshop", _build_targets())
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("JUICESHOP_ENABLED", None)
            self.assertNotIn("juiceshop", _build_targets())  # unset == disabled, not a crash

    def test_get_target_raises_a_clear_error_for_juiceshop_when_hidden(self):
        hidden = _build_targets(juiceshop_enabled=False)
        with patch("blocks.targets.TARGETS", hidden):
            with self.assertRaisesRegex(ValueError, "Unknown target"):
                get_target("juiceshop")

    def test_module_level_targets_is_whatever_build_targets_produces(self):
        # Guards against someone reintroducing a second, out-of-sync TARGETS
        # dict literal instead of calling _build_targets() - this would fail
        # if the module-level assignment drifted from the builder.
        self.assertEqual(set(TARGETS), set(_build_targets(juiceshop_enabled="juiceshop" in TARGETS)))


class TestDiscoveryEvidenceDir(unittest.TestCase):
    """
    B4's discovery video/error-screenshots need the same per-run, per-target
    scoping evidence_dir() already gives B7 — real bug: discover_attack_surface()
    wrote them to a fixed results/videos/{target}/... path with no run_id at
    all, so every new run of the same target overwrote the previous run's
    capture, and Fresh Reset's wipe of results/ destroyed them outright.
    """

    def test_scoped_under_evidence_dir_by_target_and_run(self):
        self.assertEqual(discovery_evidence_dir("naviq", 23), "evidence/naviq/23/discovery")

    def test_different_runs_of_same_target_get_different_dirs(self):
        self.assertNotEqual(discovery_evidence_dir("naviq", 23), discovery_evidence_dir("naviq", 24))

    def test_different_targets_get_different_dirs(self):
        self.assertNotEqual(discovery_evidence_dir("naviq", 23), discovery_evidence_dir("mattermost", 23))


if __name__ == "__main__":
    unittest.main()
