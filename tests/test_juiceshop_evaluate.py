"""
scripts/juiceshop_evaluate.py - Phase 4 scoring of a SiftPipe run against
Juice Shop's answer key. Synthetic answer key / B3 output / snapshots only;
the file-selection recomputation (b3_files_read) is passed in explicitly.
"""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
_spec = importlib.util.spec_from_file_location("juiceshop_evaluate", ROOT / "scripts" / "juiceshop_evaluate.py")
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def challenge(key, category="Injection", locations=(), snippets=(), disabled=False):
    locs = [{"file": f, "line": n, "in_scan_scope": True} for f, n in locations]
    return {
        "key": key,
        "name": key,
        "category": category,
        "disabled_in_docker": disabled,
        "code_locations": locs,
        "snippets": [{"file": f, "start": s, "end": e} for f, s, e in snippets],
        "static_ground_truth_in_scope": bool(locs),
    }


ANSWER_KEY = {
    "juice_shop_version": "20.5.0",
    "source_commit": "abc",
    "challenges": [
        challenge("loginAdmin", locations=[("routes/login.ts", 34)], snippets=[("routes/login.ts", 17, 56)]),
        challenge("unionSqli", locations=[("routes/search.ts", 23)]),  # no snippet: exact line only
        challenge("metrics", "Observability", locations=[("server.ts", 769)], snippets=[("server.ts", 760, 775)]),
        challenge("restfulXss", "XSS", locations=[("routes/x.ts", 5)], disabled=True),
        challenge("scoreBoard", "Miscellaneous"),
        challenge("adminSection", "Broken Access Control"),
    ],
}
FILES_READ = ["routes/login.ts", "routes/search.ts"]


def b3(*findings):
    return {"status": "complete", "findings": [{"finding_id": f"sf-{i}", **f} for i, f in enumerate(findings)]}


class TestStatic(unittest.TestCase):
    def test_windows_style_b3_path_is_normalized(self):
        self.assertEqual(
            ev.normalize_finding_path("benchmarks/juiceshop/sanitized-src\\routes\\login.ts"), "routes/login.ts"
        )

    def test_line_inside_juice_shops_snippet_counts_even_if_not_exact(self):
        r = ev.evaluate_static(ANSWER_KEY, b3({"file": "x/sanitized-src/routes/login.ts", "line": 30}), FILES_READ)
        row = next(c for c in r["challenges"] if c["key"] == "loginAdmin")
        self.assertTrue(row["found"])
        self.assertFalse(row["found_exact_line"])

    def test_line_outside_snippet_is_only_a_same_file_match(self):
        r = ev.evaluate_static(ANSWER_KEY, b3({"file": "x/sanitized-src/routes/login.ts", "line": 70}), FILES_READ)
        row = next(c for c in r["challenges"] if c["key"] == "loginAdmin")
        self.assertFalse(row["found"])
        self.assertTrue(row["found_same_file"])
        self.assertEqual(r["findings_unmatched"], 1)

    def test_without_a_snippet_only_the_exact_vuln_line_counts(self):
        r = ev.evaluate_static(
            ANSWER_KEY,
            b3(
                {"file": "x/sanitized-src/routes/search.ts", "line": 24},
                {"file": "x/sanitized-src/routes/search.ts", "line": 23},
            ),
            FILES_READ,
        )
        row = next(c for c in r["challenges"] if c["key"] == "unionSqli")
        self.assertEqual(row["matching_findings"], ["sf-1"])

    def test_challenges_sharing_one_region_count_as_one_flaw(self):
        key = dict(ANSWER_KEY)
        key["challenges"] = ANSWER_KEY["challenges"] + [
            challenge("loginJim", locations=[("routes/login.ts", 34)], snippets=[("routes/login.ts", 17, 56)])
        ]
        r = ev.evaluate_static(key, b3({"file": "x/sanitized-src/routes/login.ts", "line": 34}), FILES_READ)
        self.assertEqual(r["recall_all_eligible"]["found"], 2)  # two challenges...
        self.assertEqual(r["regions_all"], {"found": 1, "of": 3})  # ...one flaw
        region = next(g for g in r["regions"] if g["file"] == "routes/login.ts")
        self.assertEqual(region["challenges"], ["loginAdmin", "loginJim"])

    def test_denominators_exclude_docker_disabled_and_unlocated_challenges(self):
        r = ev.evaluate_static(ANSWER_KEY, b3(), FILES_READ)
        self.assertEqual(r["recall_all_eligible"], {"found": 0, "of": 3})
        # server.ts isn't among the files B3 read.
        self.assertEqual(r["recall_in_files_read"], {"found": 0, "of": 2})


class TestDynamic(unittest.TestCase):
    @staticmethod
    def snap(*solved):
        keys = [c["key"] for c in ANSWER_KEY["challenges"]]
        return {"status": "success", "data": [{"key": k, "solved": k in solved} for k in keys]}

    def test_only_challenges_solved_between_snapshots_count_as_solved_by_attacks(self):
        r = ev.evaluate_dynamic(ANSWER_KEY, self.snap("scoreBoard"), self.snap("scoreBoard", "loginAdmin"))
        self.assertEqual([c["key"] for c in r["solved_by_attacks"]["challenges"]], ["loginAdmin"])
        self.assertEqual(r["solved_before_attacks"]["count"], 1)

    def test_docker_disabled_challenges_are_excluded_and_counted_separately(self):
        r = ev.evaluate_dynamic(ANSWER_KEY, self.snap(), self.snap("restfulXss"))
        self.assertEqual(r["eligible_challenges"], 5)
        self.assertEqual(r["disabled_in_docker"], 1)
        self.assertEqual(r["solved_by_attacks"]["count"], 0)

    def test_b8_verdicts_are_summarized_side_by_side(self):
        b8 = {"findings": [{"result": "confirmed"}, {"result": "discarded"}, {"result": "discarded"}]}
        r = ev.evaluate_dynamic(ANSWER_KEY, self.snap(), self.snap(), b8)
        self.assertEqual(r["siftpipe_b8_verdicts"], {"confirmed": 1, "discarded": 2})


if __name__ == "__main__":
    unittest.main()
