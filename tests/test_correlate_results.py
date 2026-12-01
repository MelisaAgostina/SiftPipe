import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import blocks.correlate_results as cr
from blocks.correlate_results import _normalize_result_label, _normalize_vuln_label, correlate_results
from blocks.finding_ids import static_finding_id


class TestNormalizeVulnLabel(unittest.TestCase):
    def test_underscores_become_spaces(self):
        self.assertEqual(_normalize_vuln_label("Broken_Access_Control"), "broken access control")

    def test_already_spaced_label_is_lowercased(self):
        self.assertEqual(_normalize_vuln_label("Broken Access Control"), "broken access control")

    def test_non_string_returns_empty(self):
        self.assertEqual(_normalize_vuln_label(None), "")


class TestCorrelateResultsMatching(unittest.TestCase):
    """
    B7/B8 emit underscored vulnerability labels (e.g. "Command_Injection"),
    while B3's static scanner emits spaced ones (e.g. "Injection",
    "Broken Access Control"). Before the label normalization fix, these were
    compared with strict string equality and could never match, so B9 could
    never produce a "Hybrid (Static + Dynamic)" CONFIRMED result.

    Isolated by chdir into a temp directory: every case here supplies both
    B3 and B8 findings directly via pipeline_results, so the disk-fallback
    reads are never hit, but correlate_results() unconditionally writes its
    own B9_correlation.json output (target-scoped, defaults to Mattermost —
    see result_path() in blocks/targets.py) at the end regardless — without
    this isolation these tests were silently writing into the real
    project's results/ directory on every run.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_confirmed_dynamic_with_exact_finding_link_is_hybrid(self):
        static = {"vulnerability": "Injection", "category": "A05", "file": "x.js", "line": 7, "evidence": "eval(x)"}
        pipeline_results = {
            "B3": {"findings": [static]},
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Command_Injection",
                        "target": "t",
                        "result": "confirmed",
                        "evidence": "shell output leaked",
                        "payload_id": "1_1",
                        "static_finding_id": static_finding_id(static),
                    },
                ]
            },
        }

        out = correlate_results(pipeline_results)

        self.assertEqual(out["total_correlated"], 1)
        result = out["results"][0]
        self.assertEqual(result["source"], "Hybrid (Static + Dynamic)")
        self.assertEqual(result["classification"], "CONFIRMED")
        self.assertEqual(result["match_tier"], "exact")
        self.assertEqual(result["confidence"], "REALLY HIGH")

    def test_confirmed_dynamic_in_same_owasp_category_but_no_link_is_not_hybrid(self):
        """Same category used to be enough (tier "owasp"). It no longer links anything."""
        pipeline_results = {
            "B3": {
                "findings": [
                    {"vulnerability": "Injection", "category": "A05", "file": "x.js", "evidence": "eval(userInput)"},
                ]
            },
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Command_Injection",
                        "target": "t",
                        "result": "confirmed",
                        "evidence": "shell output leaked",
                        "payload_id": "1_1",
                    },
                ]
            },
        }

        out = correlate_results(pipeline_results)

        dynamic = [r for r in out["results"] if r["source"] == "Dynamic"]
        static = [r for r in out["results"] if r["source"] == "Static"]
        self.assertEqual(len(dynamic), 1)
        self.assertEqual(dynamic[0]["classification"], "POSSIBLE")
        self.assertEqual(dynamic[0]["match_tier"], "none")
        self.assertEqual(len(static), 1)
        self.assertEqual(static[0]["classification"], "POSSIBLE")

    def test_confirmed_dynamic_without_static_match_stays_dynamic_only(self):
        pipeline_results = {
            "B3": {
                "findings": [
                    # A04 = Cryptographic Failures under OWASP Top 10:2025 (was A02 in 2021)
                    {
                        "vulnerability": "Hardcoded Secret",
                        "category": "A04",
                        "file": "x.js",
                        "evidence": "API_KEY = 'abc123'",
                    },
                ]
            },
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Command_Injection",
                        "target": "t",
                        "result": "confirmed",
                        "evidence": "shell output leaked",
                        "payload_id": "1_1",
                    },
                ]
            },
        }

        out = correlate_results(pipeline_results)

        result = out["results"][0]
        self.assertEqual(result["source"], "Dynamic")
        self.assertEqual(result["classification"], "POSSIBLE")

    def test_discarded_dynamic_with_exact_link_flags_that_static_finding_as_false_positive(self):
        static = {"vulnerability": "Broken Access Control", "category": "A01", "file": "x.js", "line": 3}
        pipeline_results = {
            "B3": {"findings": [static]},
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Broken_Access_Control",
                        "target": "t",
                        "result": "discarded",
                        "evidence": "no anomaly observed",
                        "payload_id": "1_1",
                        "static_finding_id": static_finding_id(static),
                    },
                ]
            },
        }

        out = correlate_results(pipeline_results)

        result = out["results"][0]
        self.assertEqual(result["source"], "Static (False Positive)")
        self.assertEqual(result["classification"], "DESCARTED")

    def test_discarded_dynamic_without_a_link_never_discards_a_static_finding(self):
        pipeline_results = {
            "B3": {
                "findings": [
                    {
                        "vulnerability": "Broken Access Control",
                        "category": "A01",
                        "file": "x.js",
                        "line": 3,
                        "evidence": "missing auth check",
                    },
                ]
            },
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Broken_Access_Control",
                        "target": "t",
                        "result": "discarded",
                        "evidence": "no anomaly observed",
                        "payload_id": "1_1",
                    },
                ]
            },
        }

        out = correlate_results(pipeline_results)

        self.assertFalse([r for r in out["results"] if r["classification"] == "DESCARTED"])
        static = [r for r in out["results"] if r["source"] == "Static"]
        self.assertEqual([r["classification"] for r in static], ["POSSIBLE"])


class TestNormalizeResultLabel(unittest.TestCase):
    def test_known_values_map_as_before(self):
        for given, expected in (
            ("confirmed", "confirmed"),
            ("Confirmado", "confirmed"),
            ("possible", "possible"),
            ("posible", "possible"),
            ("discarded", "discarded"),
            ("Descartado", "discarded"),
            ("false positive", "discarded"),
        ):
            self.assertEqual(_normalize_result_label(given), expected)

    def test_error_and_anything_unknown_is_error_never_discarded(self):
        for given in ("error", "ERROR", "timeout", "maybe", "", "   ", None, 5, ["discarded"], {"result": "x"}):
            with self.subTest(given=given):
                self.assertEqual(_normalize_result_label(given), "error")


class TestNotTestedAttempts(unittest.TestCase):
    """E4/E5: an attempt that failed or could not be judged is "not tested":
    it is shown, it never discards anything, and it is not counted as
    confirmed or discarded."""

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    STATIC = {"vulnerability": "SQL Injection", "cwe_id": "CWE-89", "file": "a.js", "line": 3, "confidence": "high"}

    def _b8(self, **extra):
        entry = {
            "vulnerability": "Injection",
            "cwe_id": "CWE-89",
            "target": "http://x/page",
            "payload": "' OR 1=1",
            "result": "error",
            "evidence": "B7 never obtained a response for this payload",
            "payload_id": "1_1",
            "screenshot_path": "evidence/x/shot.png",
            "video_path": "evidence/x/1_1.webm",
        }
        entry.update(extra)
        return entry

    def _run(self, b8_entries, b3=None):
        return correlate_results(
            {"B3": {"findings": b3 if b3 is not None else [self.STATIC]}, "B8": {"findings": b8_entries}}
        )

    def test_error_attempt_without_a_link_is_listed_as_not_tested(self):
        out = self._run([self._b8()], b3=[])
        self.assertEqual(len(out["results"]), 1)
        entry = out["results"][0]
        self.assertEqual(entry["classification"], "NOT_TESTED")
        self.assertEqual(entry["payload_id"], "1_1")
        self.assertEqual(entry["screenshot_path"], "evidence/x/shot.png")
        self.assertIn("never obtained a response", entry["evidence"])

    def test_error_attempt_linked_to_a_finding_leaves_that_finding_possible(self):
        out = self._run([self._b8(static_finding_id=static_finding_id(self.STATIC))])

        by_class = {}
        for r in out["results"]:
            by_class.setdefault(r["classification"], []).append(r)
        self.assertEqual(len(by_class["NOT_TESTED"]), 1)
        self.assertNotIn("DESCARTED", by_class)
        self.assertNotIn("CONFIRMED", by_class)
        self.assertEqual(len(by_class["POSSIBLE"]), 1)
        self.assertEqual(by_class["POSSIBLE"][0]["source"], "Static")
        self.assertEqual(by_class["NOT_TESTED"][0]["static_finding_id"], static_finding_id(self.STATIC))

    def test_error_attempt_with_same_cwe_decoys_discards_none_of_them(self):
        decoys = [{**self.STATIC, "file": f"f{i}.js", "line": i} for i in range(1, 4)]
        out = self._run([self._b8()], b3=decoys)
        self.assertFalse([r for r in out["results"] if r["classification"] == "DESCARTED"])
        self.assertEqual(len([r for r in out["results"] if r["classification"] == "POSSIBLE"]), 3)

    def test_unknown_result_value_is_not_tested_not_discarded(self):
        out = self._run([self._b8(result="timeout", static_finding_id=static_finding_id(self.STATIC))])
        self.assertFalse([r for r in out["results"] if r["classification"] == "DESCARTED"])
        self.assertEqual(len([r for r in out["results"] if r["classification"] == "NOT_TESTED"]), 1)

    def test_result_missing_entirely_is_not_tested_not_discarded(self):
        entry = self._b8(static_finding_id=static_finding_id(self.STATIC))
        del entry["result"]
        out = self._run([entry])
        self.assertFalse([r for r in out["results"] if r["classification"] == "DESCARTED"])
        self.assertEqual(len([r for r in out["results"] if r["classification"] == "NOT_TESTED"]), 1)

    def test_valid_results_with_an_exact_link_still_work(self):
        link = {"static_finding_id": static_finding_id(self.STATIC)}
        confirmed = correlate_results(
            {"B3": {"findings": [self.STATIC]}, "B8": {"findings": [self._b8(result="confirmed", **link)]}}
        )
        possible = correlate_results(
            {"B3": {"findings": [self.STATIC]}, "B8": {"findings": [self._b8(result="possible", **link)]}}
        )
        discarded = correlate_results(
            {"B3": {"findings": [self.STATIC]}, "B8": {"findings": [self._b8(result="discarded", **link)]}}
        )
        self.assertEqual(confirmed["results"][0]["classification"], "CONFIRMED")
        self.assertEqual(possible["results"][0]["classification"], "POSSIBLE")
        self.assertEqual(possible["results"][0]["match_tier"], "exact")
        self.assertEqual(discarded["results"][0]["classification"], "DESCARTED")

    def test_not_tested_entries_have_a_score_and_severity_like_every_entry(self):
        entry = self._run([self._b8()], b3=[])["results"][0]
        self.assertIsInstance(entry["score"], float)
        self.assertEqual(entry["severity"], "LOW")
        self.assertIn("could not be tested", entry["match_rationale"].lower())


class TestTaxonomyDrivenCorrelation(unittest.TestCase):
    """
    B9's new correlation engine (see fixes.txt SESSION 4): CWE-exact match is
    tried first, then an LLM judge for same-OWASP-category-but-different-CWE
    pairs (only when ask_llm is given), then a legacy text fallback. Runs in
    an isolated temp cwd since these tests exercise the judgments.json
    disk-reuse mechanism, unlike the fixture-only tests above.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    @staticmethod
    def _three_same_cwe_findings():
        return [
            {
                "vulnerability": "SQL Injection",
                "cwe_id": "CWE-89",
                "file": f"f{i}.js",
                "line": 10 + i,
                "confidence": "high",
            }
            for i in range(3)
        ]

    @staticmethod
    def _dynamic(**extra):
        entry = {
            "vulnerability": "Injection",
            "cwe_id": "CWE-89",
            "target": "t",
            "result": "confirmed",
            "evidence": "syntax error near",
            "payload_id": "1_1",
            "confidence": "high",
        }
        entry.update(extra)
        return entry

    def test_shared_cwe_alone_never_links_even_when_it_matches_exactly(self):
        findings = self._three_same_cwe_findings()
        pipeline_results = {"B3": {"findings": findings}, "B8": {"findings": [self._dynamic()]}}

        out = correlate_results(pipeline_results)

        dynamic = [r for r in out["results"] if r["source"] == "Dynamic"]
        self.assertEqual(len(dynamic), 1)
        self.assertEqual(dynamic[0]["classification"], "POSSIBLE")
        self.assertEqual(dynamic[0]["match_tier"], "none")
        self.assertIsNone(dynamic[0]["matched_static_finding"])
        static = [r for r in out["results"] if r["source"] == "Static"]
        self.assertEqual(len(static), 3)
        self.assertTrue(all(r["classification"] == "POSSIBLE" for r in static))

    def test_with_several_same_cwe_findings_only_the_tested_one_changes(self):
        findings = self._three_same_cwe_findings()
        tested = findings[1]
        pipeline_results = {
            "B3": {"findings": findings},
            "B8": {"findings": [self._dynamic(static_finding_id=static_finding_id(tested))]},
        }

        out = correlate_results(pipeline_results)

        hybrid = [r for r in out["results"] if r["source"] == "Hybrid (Static + Dynamic)"]
        self.assertEqual(len(hybrid), 1)
        self.assertEqual(hybrid[0]["classification"], "CONFIRMED")
        self.assertEqual(hybrid[0]["match_tier"], "exact")
        self.assertEqual(hybrid[0]["matched_static_finding"]["file"], "f1.js")
        self.assertEqual(hybrid[0]["matched_static_finding"]["line"], 11)
        untouched = [r for r in out["results"] if r["source"] == "Static"]
        self.assertEqual(len(untouched), 2)
        self.assertTrue(all(r["classification"] == "POSSIBLE" for r in untouched))

    def test_a_link_to_an_id_that_does_not_exist_links_nothing(self):
        findings = self._three_same_cwe_findings()
        pipeline_results = {
            "B3": {"findings": findings},
            "B8": {"findings": [self._dynamic(static_finding_id="sf-doesnotexist")]},
        }

        out = correlate_results(pipeline_results)

        self.assertFalse([r for r in out["results"] if r["source"] == "Hybrid (Static + Dynamic)"])
        self.assertEqual(len([r for r in out["results"] if r["source"] == "Static"]), 3)

    def test_old_static_findings_without_a_saved_id_can_still_be_linked(self):
        """Saved B3 files predate finding ids; the id is derived from file/line/vulnerability."""
        old_style = {"vulnerability": "SQL Injection", "file": "legacy.py", "line": 5, "confidence": "high"}
        self.assertNotIn("finding_id", old_style)
        pipeline_results = {
            "B3": {"findings": [old_style]},
            "B8": {"findings": [self._dynamic(static_finding_id=static_finding_id(old_style))]},
        }

        out = correlate_results(pipeline_results)

        self.assertEqual(out["results"][0]["match_tier"], "exact")

    def test_a_saved_finding_id_is_used_as_is(self):
        stamped = {"vulnerability": "SQL Injection", "file": "a.py", "line": 5, "finding_id": "sf-saved00001"}
        pipeline_results = {
            "B3": {"findings": [stamped]},
            "B8": {"findings": [self._dynamic(static_finding_id="sf-saved00001")]},
        }

        out = correlate_results(pipeline_results)

        self.assertEqual(out["results"][0]["match_tier"], "exact")

    def test_the_ai_judge_is_never_called(self):
        pipeline_results = {
            "B3": {"findings": [{"vulnerability": "Weird Static", "category": "A03", "file": "x.js", "line": 1}]},
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Weird Dynamic",
                        "owasp_category": "A03",
                        "target": "t",
                        "result": "confirmed",
                        "evidence": "database error",
                        "payload_id": "1_1",
                    }
                ]
            },
        }

        def fake_ask_llm(prompt):
            raise AssertionError("B9 must not spend AI calls on matching any more")

        out = correlate_results(pipeline_results, fake_ask_llm)

        self.assertFalse([r for r in out["results"] if r["source"] == "Hybrid (Static + Dynamic)"])
        self.assertEqual(out["judgments"], {})

    def test_old_saved_judgments_are_not_reused(self):
        os.makedirs("results", exist_ok=True)
        with open("results/mattermost_B9_correlation.json", "w", encoding="utf-8") as f:
            json.dump({"judgments": {"1_1|x.js|0": {"verdict": "yes", "rationale": "old"}}}, f)
        pipeline_results = {
            "B3": {"findings": [{"vulnerability": "Weird Static", "category": "A03", "file": "x.js", "line": 1}]},
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Weird Dynamic",
                        "owasp_category": "A03",
                        "target": "t",
                        "result": "confirmed",
                        "payload_id": "1_1",
                    }
                ]
            },
        }

        out = correlate_results(pipeline_results)

        self.assertEqual(out["judgments"], {})
        self.assertFalse([r for r in out["results"] if r["source"] == "Hybrid (Static + Dynamic)"])

    def test_free_text_similarity_never_links(self):
        pipeline_results = {
            "B3": {"findings": [{"vulnerability": "Cross Site Scripting", "file": "x.js", "line": 2}]},
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Cross Site Scripting",
                        "target": "t",
                        "result": "confirmed",
                        "payload_id": "1_1",
                    }
                ]
            },
        }

        out = correlate_results(pipeline_results)

        self.assertFalse([r for r in out["results"] if r["source"] == "Hybrid (Static + Dynamic)"])

    def test_same_cwe_is_shown_as_a_related_note_without_changing_status_or_score(self):
        findings = self._three_same_cwe_findings()
        with_related = correlate_results({"B3": {"findings": findings}, "B8": {"findings": [self._dynamic()]}})
        alone = correlate_results({"B3": {"findings": []}, "B8": {"findings": [self._dynamic()]}})

        related = [r for r in with_related["results"] if r["source"] == "Dynamic"][0]
        baseline = alone["results"][0]
        self.assertEqual(related["score"], baseline["score"])
        self.assertEqual(related["severity"], baseline["severity"])
        self.assertEqual(related["classification"], baseline["classification"])
        self.assertEqual(related["confidence"], baseline["confidence"])
        self.assertEqual(len(related["related_static_findings"]), 3)
        self.assertEqual({r["basis"] for r in related["related_static_findings"]}, {"cwe"})
        self.assertIn("not a link", related["match_rationale"].lower())
        self.assertEqual(baseline["related_static_findings"], [])

    def test_static_only_finding_gets_score_and_untested_classification(self):
        pipeline_results = {
            "B3": {
                "findings": [
                    # A05 = Injection under OWASP Top 10:2025
                    {
                        "vulnerability": "Injection",
                        "category": "A05",
                        "file": "x.js",
                        "evidence": "eval(input)",
                        "confidence": "medium",
                    },
                ]
            },
            "B8": {"findings": []},
        }

        out = correlate_results(pipeline_results)

        result = out["results"][0]
        self.assertEqual(result["source"], "Static")
        self.assertEqual(result["classification"], "POSSIBLE")
        self.assertIn("score", result)
        # An explicit "category" field takes priority over the free-text
        # label fallback (see infer_taxonomy's priority order) — it doesn't
        # get a cwe_id just because "Injection" would map to one via the
        # label table, since the category field is already authoritative.
        self.assertIsNone(result["cwe_id"])
        self.assertEqual(result["owasp_category"], "A05")

    def test_static_only_finding_carries_its_own_explanation_through(self):
        pipeline_results = {
            "B3": {
                "findings": [
                    {
                        "vulnerability": "Injection",
                        "category": "A05",
                        "file": "x.js",
                        "evidence": "eval(input)",
                        "confidence": "medium",
                        "explanation": "input reaches eval() unsanitized, letting an attacker run arbitrary code.",
                    },
                ]
            },
            "B8": {"findings": []},
        }

        out = correlate_results(pipeline_results)

        self.assertEqual(
            out["results"][0]["explanation"],
            "input reaches eval() unsanitized, letting an attacker run arbitrary code.",
        )

    def test_static_finding_with_no_explanation_field_is_none_not_a_crash(self):
        """Old runs' B3 findings predate the explanation field entirely."""
        pipeline_results = {
            "B3": {
                "findings": [
                    {
                        "vulnerability": "Injection",
                        "category": "A05",
                        "file": "x.js",
                        "evidence": "eval(input)",
                        "confidence": "medium",
                    },
                ]
            },
            "B8": {"findings": []},
        }

        out = correlate_results(pipeline_results)

        self.assertIsNone(out["results"][0]["explanation"])

    def test_matched_dynamic_finding_carries_the_matched_static_findings_explanation(self):
        static = {
            "vulnerability": "Injection",
            "category": "A05",
            "file": "x.js",
            "line": 4,
            "evidence": "eval(userInput)",
            "explanation": "userInput is attacker-controlled and reaches eval() directly.",
        }
        pipeline_results = {
            "B3": {"findings": [static]},
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Command_Injection",
                        "target": "t",
                        "result": "confirmed",
                        "evidence": "shell output leaked",
                        "payload_id": "1_1",
                        "static_finding_id": static_finding_id(static),
                    },
                ]
            },
        }

        out = correlate_results(pipeline_results)

        result = out["results"][0]
        self.assertEqual(result["source"], "Hybrid (Static + Dynamic)")
        self.assertEqual(
            result["explanation"],
            "userInput is attacker-controlled and reaches eval() directly.",
        )

    def test_dynamic_only_finding_with_no_static_match_has_no_explanation(self):
        pipeline_results = {
            "B3": {
                "findings": [
                    {
                        "vulnerability": "Hardcoded Secret",
                        "category": "A04",
                        "file": "x.js",
                        "evidence": "API_KEY = 'abc123'",
                    },
                ]
            },
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Command_Injection",
                        "target": "t",
                        "result": "confirmed",
                        "evidence": "shell output leaked",
                        "payload_id": "1_1",
                    },
                ]
            },
        }

        out = correlate_results(pipeline_results)

        result = out["results"][0]
        self.assertEqual(result["source"], "Dynamic")
        self.assertIsNone(result["explanation"])


class TestFindMatchTaxonomyCaching(unittest.TestCase):
    """
    improvements.md flags find_match() recomputing infer_taxonomy() on every
    inner-loop pass instead of once up front - O(dynamic findings x static
    findings) overall. Asserts the real behavior this causes: each static
    finding's taxonomy gets computed more than once when multiple dynamic
    findings each re-check it, rather than the intended once-per-static-
    finding cost the checklist's own proposed fix
    ([(b3, infer_taxonomy(b3)) for b3 in b3_findings], computed once outside
    the loop) would produce.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_each_static_findings_taxonomy_is_computed_only_once(self):
        pipeline_results = {
            "B3": {
                "findings": [
                    {"vulnerability": "Injection", "cwe_id": "CWE-89", "file": "a.go"},
                    {"vulnerability": "XSS", "cwe_id": "CWE-79", "file": "b.go"},
                ]
            },
            "B8": {
                "findings": [
                    {
                        "vulnerability": "Injection",
                        "cwe_id": "CWE-89",
                        "target": "t1",
                        "result": "confirmed",
                        "payload_id": "1_1",
                    },
                    {
                        "vulnerability": "XSS",
                        "cwe_id": "CWE-79",
                        "target": "t2",
                        "result": "confirmed",
                        "payload_id": "1_2",
                    },
                    {"vulnerability": "Unknown", "target": "t3", "result": "confirmed", "payload_id": "1_3"},
                ]
            },
        }

        real_infer_taxonomy = cr.infer_taxonomy
        calls_by_identity = {}

        def counting_infer_taxonomy(finding):
            calls_by_identity[id(finding)] = calls_by_identity.get(id(finding), 0) + 1
            return real_infer_taxonomy(finding)

        with patch.object(cr, "infer_taxonomy", counting_infer_taxonomy):
            cr.correlate_results(pipeline_results)

        b3_finding_ids = {id(f) for f in pipeline_results["B3"]["findings"]}
        call_counts = [count for fid, count in calls_by_identity.items() if fid in b3_finding_ids]

        # Every static finding's taxonomy must have been computed - and
        # exactly once each, not once per dynamic finding that checks it.
        self.assertEqual(len(call_counts), len(pipeline_results["B3"]["findings"]))
        self.assertTrue(
            all(count == 1 for count in call_counts),
            f"expected each static finding's taxonomy computed exactly once, got counts {call_counts}",
        )


if __name__ == "__main__":
    unittest.main()
