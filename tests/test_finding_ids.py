import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from blocks.finding_ids import static_finding_id


class TestStaticFindingId(unittest.TestCase):
    BASE = {"file": "src/a.py", "line": 12, "vulnerability": "SQL Injection"}

    def test_same_finding_gets_the_same_id_every_time(self):
        self.assertEqual(static_finding_id(self.BASE), static_finding_id(dict(self.BASE)))

    def test_id_has_a_recognisable_prefix(self):
        self.assertTrue(static_finding_id(self.BASE).startswith("sf-"))

    def test_different_line_file_or_vulnerability_gives_a_different_id(self):
        ids = {
            static_finding_id(self.BASE),
            static_finding_id({**self.BASE, "line": 13}),
            static_finding_id({**self.BASE, "file": "src/b.py"}),
            static_finding_id({**self.BASE, "vulnerability": "XSS"}),
        }
        self.assertEqual(len(ids), 4)

    def test_other_fields_do_not_change_the_id(self):
        self.assertEqual(
            static_finding_id(self.BASE),
            static_finding_id({**self.BASE, "evidence": "changed", "confidence": "low", "explanation": "x"}),
        )

    def test_windows_and_posix_paths_and_string_lines_give_the_same_id(self):
        self.assertEqual(
            static_finding_id(self.BASE),
            static_finding_id({"file": r"src\a.py", "line": "12", "vulnerability": " sql injection "}),
        )

    def test_a_saved_finding_id_wins(self):
        self.assertEqual(static_finding_id({**self.BASE, "finding_id": "sf-saved"}), "sf-saved")

    def test_missing_fields_do_not_crash(self):
        self.assertTrue(static_finding_id({}).startswith("sf-"))


if __name__ == "__main__":
    unittest.main()
