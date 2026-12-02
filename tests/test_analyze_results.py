import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from blocks import pipeline
from blocks.analyze_results import _is_llm_result_usable, _load_previous_analysis, analyze_results
from blocks.llm import LEGACY_PARSE_ERROR_LABEL, PARSE_ERROR_LABEL, is_llm_error


class TestIsLlmResultUsable(unittest.TestCase):
    def test_none_entry_is_not_usable(self):
        self.assertFalse(_is_llm_result_usable(None, "t", "p"))

    def test_api_error_placeholder_is_not_usable(self):
        entry = {"vulnerability": "API Error", "result": "confirmed", "target": "t", "payload": "p"}
        self.assertFalse(_is_llm_result_usable(entry, "t", "p"))

    def test_parse_error_placeholder_is_not_usable(self):
        entry = {"vulnerability": PARSE_ERROR_LABEL, "result": "discarded", "target": "t", "payload": "p"}
        self.assertFalse(_is_llm_result_usable(entry, "t", "p"))

    def test_legacy_spanish_parse_error_placeholder_is_still_not_usable(self):
        # Old B8_dynamic.json files on disk may still carry the pre-translation label.
        entry = {"vulnerability": LEGACY_PARSE_ERROR_LABEL, "result": "discarded", "target": "t", "payload": "p"}
        self.assertFalse(_is_llm_result_usable(entry, "t", "p"))

    def test_every_placeholder_ask_llm_can_really_emit_is_not_usable(self):
        # The contract test the original bug lacked: instead of hand-typing the
        # label a failure "should" have, provoke both real failure paths in
        # pipeline.ask_llm and feed what it actually returns to the check.
        parse_failure = json.JSONDecodeError("bad", "not json", 0)
        parse_failure.raw_text = "not json"
        for exc in (parse_failure, RuntimeError("429")):
            with patch.object(pipeline, "call_llm_json", side_effect=exc):
                placeholder = pipeline.ask_llm("prompt")
            self.assertTrue(is_llm_error(placeholder), placeholder)
            entry = {**placeholder, "result": "confirmed", "target": "t", "payload": "p"}
            self.assertFalse(_is_llm_result_usable(entry, "t", "p"), placeholder)

    def test_unrecognized_result_label_is_not_usable(self):
        entry = {"vulnerability": "XSS", "result": "pending", "target": "t", "payload": "p"}
        self.assertFalse(_is_llm_result_usable(entry, "t", "p"))

    def test_real_classification_is_usable(self):
        entry = {"vulnerability": "XSS", "result": "confirmed", "target": "t", "payload": "p"}
        self.assertTrue(_is_llm_result_usable(entry, "t", "p"))

    def test_stale_entry_for_a_different_target_is_not_usable(self):
        # Same payload_id, but the id was reassigned to a different field in
        # this run — e.g. a restore-mode run whose crawl order shifted since
        # the on-disk cache was last written. Reusing it would silently
        # attach an unrelated page's verdict/screenshot to this run's finding.
        entry = {"vulnerability": "XSS", "result": "confirmed", "target": "http://x/old-page", "payload": "p"}
        self.assertFalse(_is_llm_result_usable(entry, "http://x/new-page", "p"))

    def test_stale_entry_for_a_different_payload_is_not_usable(self):
        entry = {"vulnerability": "XSS", "result": "confirmed", "target": "t", "payload": "old payload"}
        self.assertFalse(_is_llm_result_usable(entry, "t", "new payload"))


class TestLoadPreviousAnalysis(unittest.TestCase):
    def test_missing_file_returns_empty_dict(self):
        self.assertEqual(_load_previous_analysis("nope.json"), {})

    def test_indexes_findings_by_payload_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b8.json"
            path.write_text(
                json.dumps(
                    {
                        "findings": [
                            {"payload_id": "1_1", "result": "confirmed"},
                            {"payload_id": "1_2", "result": "discarded"},
                        ]
                    }
                ),
                encoding="utf-8",
            )

            previous = _load_previous_analysis(str(path))

            self.assertEqual(previous["1_1"]["result"], "confirmed")
            self.assertEqual(previous["1_2"]["result"], "discarded")

    def test_corrupt_json_returns_empty_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b8.json"
            path.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(_load_previous_analysis(str(path)), {})


class TestAnalyzeResults(unittest.TestCase):
    """
    analyze_results() reads/writes target-scoped paths under results/ (see
    result_path() in blocks/targets.py; defaults to Mattermost here since no
    target_profile is passed), so tests run inside an isolated temp cwd.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _b7_finding(self, pid, anomaly, vuln="Injection"):
        return {
            "payload_id": pid,
            "endpoint": "http://x/town-square",
            "payload": "' OR 1=1",
            "vulnerability": vuln,
            "cwe_id": "CWE-89",
            "owasp_category": "A05",
            "evidence": "database error",
            "status_code": 500,
            "anomaly_detected": anomaly,
            "detections": ["SQLi"] if anomaly else [],
            "screenshot_path": f"results/dynamic/screenshot_{pid}.png",
            # B7's proof of which reply this attempt got (see dynamic_injector.py).
            "reply_verified": True,
            "reply_sha256": "fp-1",
        }

    def test_no_anomaly_findings_are_discarded_without_calling_llm(self):
        pipeline_results = {"B7": {"findings": [self._b7_finding("1_1", anomaly=False)]}}
        calls = []

        def fake_ask_llm(prompt):
            calls.append(prompt)
            raise AssertionError("LLM should not be called for anomaly-free findings")

        out = analyze_results(pipeline_results, fake_ask_llm)

        self.assertEqual(calls, [])
        finding = out["B8"]["findings"][0]
        self.assertEqual(finding["result"], "discarded")
        self.assertIn("LLM call skipped", finding["evidence"])
        self.assertEqual(finding["cwe_id"], "CWE-89")
        self.assertEqual(finding["owasp_category"], "A05")

    def test_inconclusive_finding_gets_error_result_without_calling_llm(self):
        """
        A B7 finding B7 itself couldn't get a real response for (page.goto()
        timeout, etc. - marked `inconclusive` by dynamic_injector.py) must
        not collapse into the same "discarded" bucket as a payload that was
        actually submitted and found clean - that's exactly what made a
        real network hiccup look like "0 vulnerabilities found" instead of
        "N attempts never reached the target".
        """
        finding = self._b7_finding("1_1", anomaly=False)
        finding["inconclusive"] = True
        finding["status_code"] = None
        finding["error"] = "Page.goto: Timeout 15000ms exceeded."
        pipeline_results = {"B7": {"findings": [finding]}}

        def fake_ask_llm(prompt):
            raise AssertionError("LLM should not be called for an inconclusive finding")

        out = analyze_results(pipeline_results, fake_ask_llm)

        result = out["B8"]["findings"][0]
        self.assertEqual(result["result"], "error")
        self.assertIn("Timeout 15000ms exceeded", result["evidence"])

    def test_anomalous_finding_calls_llm_and_records_result(self):
        pipeline_results = {"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}

        def fake_ask_llm(prompt):
            return {
                "payload_id": "1_1",
                "target": "t",
                "payload": "p",
                "result": "confirmed",
                "vulnerability": "Injection",
                "confidence": "high",
                "evidence": "500 + SQL error",
            }

        out = analyze_results(pipeline_results, fake_ask_llm)

        finding = out["B8"]["findings"][0]
        self.assertEqual(finding["result"], "confirmed")
        self.assertTrue(Path("results/mattermost_B8_dynamic.json").exists())
        # cwe_id/owasp_category aren't part of the LLM's response shape here —
        # they must be carried through from the B7 finding via setdefault().
        self.assertEqual(finding["cwe_id"], "CWE-89")
        self.assertEqual(finding["owasp_category"], "A05")

    def test_rerun_reuses_prior_successful_classification_without_calling_llm(self):
        os.makedirs("results", exist_ok=True)
        with open("results/mattermost_B8_dynamic.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "findings": [
                        {
                            "payload_id": "1_1",
                            "result": "confirmed",
                            "vulnerability": "Injection",
                            "target": "http://x/town-square",
                            "payload": "' OR 1=1",
                            "reply_sha256": "fp-1",  # same reply as this run's B7 finding
                        }
                    ]
                },
                f,
            )

        pipeline_results = {"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}
        calls = []

        def fake_ask_llm(prompt):
            calls.append(prompt)
            raise AssertionError("LLM should not be called for an already-classified payload")

        out = analyze_results(pipeline_results, fake_ask_llm)

        self.assertEqual(calls, [])
        self.assertEqual(out["B8"]["findings"][0]["result"], "confirmed")

    def _write_previous(self, **extra):
        os.makedirs("results", exist_ok=True)
        entry = {
            "payload_id": "1_1",
            "result": "confirmed",
            "vulnerability": "Injection",
            "target": "http://x/town-square",
            "payload": "' OR 1=1",
        }
        entry.update(extra)
        with open("results/mattermost_B8_dynamic.json", "w", encoding="utf-8") as f:
            json.dump({"findings": [entry]}, f)

    def _fresh_verdict(self, calls):
        def fake_ask_llm(prompt):
            calls.append(prompt)
            return {
                "payload_id": "1_1",
                "target": "http://x/town-square",
                "payload": "' OR 1=1",
                "result": "discarded",
                "vulnerability": "Injection",
                "confidence": "low",
                "evidence": "freshly evaluated",
            }

        return fake_ask_llm

    def test_rerun_does_not_reuse_a_verdict_made_on_a_different_reply(self):
        # Same payload_id/target/payload, but the reply B7 captured this time
        # is not the one the old verdict was based on (E6).
        self._write_previous(reply_sha256="old-reply")
        calls = []
        out = analyze_results({"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}, self._fresh_verdict(calls))
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["B8"]["findings"][0]["evidence"], "freshly evaluated")

    def test_rerun_does_not_reuse_an_old_verdict_that_has_no_reply_fingerprint(self):
        # Verdicts saved before fingerprints existed were based on whatever
        # reply the old capture grabbed - they cannot count as evidence now.
        self._write_previous()
        calls = []
        analyze_results({"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}, self._fresh_verdict(calls))
        self.assertEqual(len(calls), 1)

    def test_rerun_does_not_reuse_when_this_runs_b7_finding_has_no_fingerprint(self):
        self._write_previous(reply_sha256="fp-1")
        finding = self._b7_finding("1_1", anomaly=True)
        del finding["reply_sha256"]
        calls = []
        analyze_results({"B7": {"findings": [finding]}}, self._fresh_verdict(calls))
        self.assertEqual(len(calls), 1)

    def test_b8_entries_carry_the_reply_fingerprint_from_b7_not_from_the_llm(self):
        calls = []

        def fake_ask_llm(prompt):
            calls.append(prompt)
            return {"result": "confirmed", "confidence": "high", "evidence": "x", "reply_sha256": "llm-made-this-up"}

        out = analyze_results({"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}, fake_ask_llm)
        self.assertEqual(out["B8"]["findings"][0]["reply_sha256"], "fp-1")

    def test_b8_entries_carry_the_static_finding_id_from_b7_not_from_the_llm(self):
        finding = self._b7_finding("1_1", anomaly=True)
        finding["static_finding_id"] = "sf-from-b7"

        def fake_ask_llm(prompt):
            return {"result": "confirmed", "confidence": "high", "evidence": "x", "static_finding_id": "sf-llm-fake"}

        out = analyze_results({"B7": {"findings": [finding]}}, fake_ask_llm)
        self.assertEqual(out["B8"]["findings"][0]["static_finding_id"], "sf-from-b7")

    def test_b8_entries_without_a_link_have_none_even_if_the_llm_invents_one(self):
        def fake_ask_llm(prompt):
            return {"result": "confirmed", "confidence": "high", "evidence": "x", "static_finding_id": "sf-llm-fake"}

        out = analyze_results({"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}, fake_ask_llm)
        self.assertIsNone(out["B8"]["findings"][0]["static_finding_id"])

    def test_no_anomaly_and_inconclusive_entries_keep_the_link_too(self):
        clean = self._b7_finding("1_1", anomaly=False)
        clean["static_finding_id"] = "sf-1"
        failed = self._b7_finding("1_2", anomaly=False)
        failed.update({"inconclusive": True, "status_code": None, "static_finding_id": "sf-2"})

        out = analyze_results({"B7": {"findings": [clean, failed]}}, lambda p: self.fail("no LLM call expected"))

        self.assertEqual([f["static_finding_id"] for f in out["B8"]["findings"]], ["sf-1", "sf-2"])

    def test_reused_verdict_takes_the_link_from_this_runs_b7_not_the_old_entry(self):
        self._write_previous(reply_sha256="fp-1", static_finding_id="sf-old")
        finding = self._b7_finding("1_1", anomaly=True)
        finding["static_finding_id"] = "sf-new"
        out = analyze_results({"B7": {"findings": [finding]}}, lambda p: self.fail("reuse expected"))
        self.assertEqual(out["B8"]["findings"][0]["result"], "confirmed")
        self.assertEqual(out["B8"]["findings"][0]["static_finding_id"], "sf-new")

    def _analyze_with(self, answer, fingerprint="fp-1"):
        def fake_ask_llm(prompt):
            if isinstance(answer, Exception):
                raise answer
            return answer

        finding = self._b7_finding("1_1", anomaly=True)
        finding["reply_sha256"] = fingerprint
        return analyze_results({"B7": {"findings": [finding]}}, fake_ask_llm)

    def test_ai_call_that_raises_keeps_the_attempt_as_error_instead_of_dropping_it(self):
        out = self._analyze_with(RuntimeError("connection reset"))
        self.assertEqual(len(out["B8"]["findings"]), 1)
        finding = out["B8"]["findings"][0]
        self.assertEqual(finding["result"], "error")
        self.assertEqual(finding["payload_id"], "1_1")
        self.assertIn("connection reset", finding["evidence"])

    def test_ai_answer_without_a_result_is_error_not_discarded(self):
        out = self._analyze_with({"confidence": "high", "evidence": "looks fine"})
        self.assertEqual(out["B8"]["findings"][0]["result"], "error")

    def test_ai_answer_with_an_unknown_result_is_error_not_discarded(self):
        out = self._analyze_with({"result": "maybe-vulnerable", "confidence": "high", "evidence": "x"})
        self.assertEqual(out["B8"]["findings"][0]["result"], "error")

    def test_ai_answer_that_is_not_an_object_is_error(self):
        out = self._analyze_with(["confirmed"])
        self.assertEqual(out["B8"]["findings"][0]["result"], "error")

    def test_ai_answer_that_is_unparsable_text_is_error(self):
        out = self._analyze_with("this is not json")
        self.assertEqual(out["B8"]["findings"][0]["result"], "error")

    def test_valid_results_are_kept_and_normalised(self):
        for given, expected in (("confirmed", "confirmed"), (" Possible ", "possible"), ("DISCARDED", "discarded")):
            with self.subTest(given=given):
                # own fingerprint per case: the same reply would (correctly) reuse the saved verdict
                out = self._analyze_with({"result": given, "confidence": "high", "evidence": "x"}, f"fp-{given}")
                self.assertEqual(out["B8"]["findings"][0]["result"], expected)

    def test_error_entries_are_never_reused_as_a_verdict_on_rerun(self):
        self._write_previous(result="error", reply_sha256="fp-1")
        calls = []
        analyze_results({"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}, self._fresh_verdict(calls))
        self.assertEqual(len(calls), 1)

    def test_rerun_retries_a_prior_api_error_placeholder(self):
        os.makedirs("results", exist_ok=True)
        with open("results/mattermost_B8_dynamic.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "findings": [
                        {
                            "payload_id": "1_1",
                            "result": "confirmed",
                            "vulnerability": "API Error",
                            "target": "http://x/town-square",
                            "payload": "' OR 1=1",
                        }
                    ]
                },
                f,
            )

        pipeline_results = {"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}
        calls = []

        def fake_ask_llm(prompt):
            calls.append(prompt)
            return {
                "payload_id": "1_1",
                "target": "t",
                "payload": "p",
                "result": "possible",
                "vulnerability": "Injection",
                "confidence": "medium",
                "evidence": "retried successfully",
            }

        out = analyze_results(pipeline_results, fake_ask_llm)

        self.assertEqual(len(calls), 1)
        self.assertEqual(out["B8"]["findings"][0]["result"], "possible")

    def test_rerun_does_not_reuse_a_stale_entry_whose_target_has_changed(self):
        # Restore mode skips clear_results_folder(), so an older run's
        # B8_dynamic.json can still be on disk. If this run's own target
        # list assigned payload_id "1_1" to a different field/page than the
        # cached entry did, the cache must be ignored and re-classified
        # against this run's real B7 finding instead of silently inheriting
        # the old page's verdict and screenshot.
        os.makedirs("results", exist_ok=True)
        with open("results/mattermost_B8_dynamic.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "findings": [
                        {
                            "payload_id": "1_1",
                            "result": "confirmed",
                            "vulnerability": "Injection",
                            "target": "http://x/some-other-page",
                            "payload": "different payload",
                        }
                    ]
                },
                f,
            )

        pipeline_results = {"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}
        calls = []

        def fake_ask_llm(prompt):
            calls.append(prompt)
            return {
                "payload_id": "1_1",
                "target": "http://x/town-square",
                "payload": "' OR 1=1",
                "result": "discarded",
                "vulnerability": "Injection",
                "confidence": "low",
                "evidence": "freshly evaluated, not reused",
            }

        out = analyze_results(pipeline_results, fake_ask_llm)

        self.assertEqual(len(calls), 1)
        finding = out["B8"]["findings"][0]
        self.assertEqual(finding["target"], "http://x/town-square")
        self.assertEqual(finding["evidence"], "freshly evaluated, not reused")

    def test_ask_llm_error_placeholder_still_gets_a_valid_result_field(self):
        # main.py's ask_llm() catches every exception (including Anthropic 429
        # rate limits) and returns {"vulnerability": "API Error", "evidence": ...}
        # with no "result" key at all — analyze_results() must still write a
        # valid result value, since the frontend's B8Finding.result is typed
        # as non-optional and un-guarded (f.result.toUpperCase()).
        pipeline_results = {"B7": {"findings": [self._b7_finding("1_1", anomaly=True)]}}

        def fake_ask_llm(prompt):
            return {"vulnerability": "API Error", "evidence": "Error code: 429 - rate limit reached"}

        out = analyze_results(pipeline_results, fake_ask_llm)

        finding = out["B8"]["findings"][0]
        # A failed AI review is "error" (not tested): never a verdict, and in
        # particular never "discarded". "error" is also a valid B8Finding.result.
        self.assertEqual(finding["result"], "error")
        self.assertEqual(finding["vulnerability"], "API Error")

    def test_no_b7_findings_produces_empty_b8_without_calling_llm(self):
        pipeline_results = {"B7": {"findings": []}}

        def fake_ask_llm(prompt):
            raise AssertionError("LLM should not be called")

        out = analyze_results(pipeline_results, fake_ask_llm)

        self.assertEqual(out["B8"]["total_analyzed"], 0)

    def test_falls_back_to_disk_when_b7_missing_from_pipeline_results(self):
        os.makedirs("results", exist_ok=True)
        with open("results/mattermost_B7_dynamic_attacks.json", "w", encoding="utf-8") as f:
            json.dump({"findings": [self._b7_finding("1_1", anomaly=False)]}, f)

        out = analyze_results({}, lambda prompt: (_ for _ in ()).throw(AssertionError("no LLM call expected")))

        self.assertEqual(out["B8"]["total_analyzed"], 1)
        self.assertEqual(out["B8"]["findings"][0]["result"], "discarded")


class TestAnalyzeResultsDeterministicResult(unittest.TestCase):
    """
    An IDOR-probe item carries a deterministic_result ("confirmed" or
    "discarded") written by the live ID-swap check (B7's dynamic_injector),
    not a judgment call the LLM needs to make. B8 must write that verdict
    straight through and skip the LLM call entirely - no Anthropic spend
    for a result that's already certain.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _idor_finding(self, deterministic_result, anomaly, inconclusive=False):
        return {
            "payload_id": "idor_userA123",
            "endpoint": "/api/v4/x",
            "payload": "GET ... as account B",
            "vulnerability": "Broken_Access_Control",
            "cwe_id": "CWE-639",
            "owasp_category": "A01",
            "evidence": "evidence text",
            "status_code": 403,
            "anomaly_detected": anomaly,
            "inconclusive": inconclusive,
            "deterministic_result": deterministic_result,
            "reply_verified": True,
            "static_finding_id": "sf-1",
        }

    def test_deterministic_discarded_skips_the_llm_call(self):
        pipeline_results = {"B7": {"findings": [self._idor_finding("discarded", anomaly=False)]}}

        def fake_ask_llm(prompt):
            raise AssertionError("LLM should not be called for a deterministic result")

        out = analyze_results(pipeline_results, fake_ask_llm)
        finding = out["B8"]["findings"][0]
        self.assertEqual(finding["result"], "discarded")
        self.assertEqual(finding["confidence"], "high")
        self.assertEqual(finding["static_finding_id"], "sf-1")

    def test_deterministic_confirmed_skips_the_llm_call(self):
        pipeline_results = {"B7": {"findings": [self._idor_finding("confirmed", anomaly=True)]}}

        def fake_ask_llm(prompt):
            raise AssertionError("LLM should not be called for a deterministic result")

        out = analyze_results(pipeline_results, fake_ask_llm)
        self.assertEqual(out["B8"]["findings"][0]["result"], "confirmed")

    def test_inconclusive_wins_over_a_stray_deterministic_result(self):
        # inconclusive and deterministic_result together must never happen in
        # practice (a network failure never also carries a certain verdict),
        # but ordering must still hold if it does: inconclusive is checked
        # first, so this never reaches the deterministic-result branch.
        #
        # deterministic_result is deliberately set to "confirmed" here (an
        # invalid combination with inconclusive=True per the documented
        # invariant - the two should never both indicate something at once)
        # precisely so this test can tell the branches apart: with
        # deterministic_result=None, the deterministic-result guard
        # (`det_result in ("confirmed", "discarded")`) could never fire
        # regardless of branch order, so the test would pass even if the
        # branches were accidentally swapped. A concrete "confirmed" value
        # means the deterministic branch WOULD produce "confirmed" if it ran
        # first - so asserting "error" here actually proves inconclusive is
        # checked first.
        finding = self._idor_finding("confirmed", anomaly=False, inconclusive=True)
        finding["status_code"] = None
        finding["error"] = "idor_seed.json missing"
        pipeline_results = {"B7": {"findings": [finding]}}

        out = analyze_results(pipeline_results, lambda prompt: (_ for _ in ()).throw(AssertionError("no LLM call")))
        self.assertEqual(out["B8"]["findings"][0]["result"], "error")


if __name__ == "__main__":
    unittest.main()
