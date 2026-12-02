import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from blocks.human_review import run_human_review, save_validated_payloads


class TestRunHumanReview(unittest.TestCase):
    """
    run_human_review() reads/writes target-scoped paths under results/ (see
    result_path() in blocks/targets.py; defaults to Mattermost here since no
    target_profile is passed), so tests run inside an isolated temp cwd
    rather than the real project results/ directory.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    @patch("builtins.input", return_value="")
    def test_missing_validated_file_leaves_b6_unset(self, _mock_input):
        pipeline_results = {}

        run_human_review(pipeline_results)

        self.assertNotIn("B6", pipeline_results)

    @patch("builtins.input", return_value="")
    def test_validated_file_present_populates_pipeline_results(self, _mock_input):
        os.makedirs("results", exist_ok=True)
        validated = [{"target": "post_textbox", "payloads": ["<script>alert(1)</script>"]}]
        with open("results/mattermost_validated_payloads.json", "w", encoding="utf-8") as f:
            json.dump(validated, f)

        pipeline_results = {}
        run_human_review(pipeline_results)

        self.assertEqual(pipeline_results["B6"]["status"], "complete")
        self.assertEqual(pipeline_results["B6"]["total_validated"], 1)
        self.assertEqual(pipeline_results["B6"]["payloads"], validated)

    @patch("builtins.input", return_value="")
    def test_console_path_drops_known_destructive_payloads_from_the_file_b7_reads(self, _mock_input):
        """The reviewer hand-writes this file, so the filter has to run here
        too, and on the file itself: B7 reads it directly, not pipeline_results."""
        os.makedirs("results", exist_ok=True)
        path = "results/mattermost_validated_payloads.json"
        validated = [
            {"target": "a", "payloads": ["<b>x</b>", "'; DROP TABLE users;--"]},
            {"target": "b", "payloads": ["; rm -rf /"]},
        ]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

        pipeline_results = {}
        run_human_review(pipeline_results)

        on_disk = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk, [{"target": "a", "payloads": ["<b>x</b>"]}])
        self.assertEqual(pipeline_results["B6"]["payloads"], on_disk)
        self.assertNotIn("DROP", Path(path).read_text(encoding="utf-8"))

    @patch("builtins.input", return_value="")
    def test_console_path_keeps_the_dict_wrapper_shape_when_filtering(self, _mock_input):
        os.makedirs("results", exist_ok=True)
        path = "results/mattermost_validated_payloads.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {"status": "complete", "comment": "c", "payloads": [{"target": "a", "payloads": ["; reboot", "ok"]}]}, f
            )

        run_human_review({})

        on_disk = json.loads(Path(path).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["comment"], "c")
        self.assertEqual(on_disk["payloads"], [{"target": "a", "payloads": ["ok"]}])

    @patch("builtins.input", return_value="")
    def test_console_path_leaves_a_clean_file_untouched(self, _mock_input):
        os.makedirs("results", exist_ok=True)
        path = Path("results/mattermost_validated_payloads.json")
        text = json.dumps([{"target": "a", "payloads": ["<b>x</b>"]}], indent=1)
        path.write_text(text, encoding="utf-8")

        run_human_review({})

        self.assertEqual(path.read_text(encoding="utf-8"), text)


class TestSaveValidatedPayloads(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_destructive_payloads_are_dropped_and_emptied_groups_omitted(self):
        from blocks.targets import MATTERMOST

        groups = [
            {"target": "a", "payloads": ["ok", "'; TRUNCATE TABLE t;--"]},
            {"target": "b", "payloads": ["; mkfs /dev/sda"]},
        ]

        result = save_validated_payloads(MATTERMOST, groups, "note")

        saved = json.loads(Path("results/mattermost_validated_payloads.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["payloads"], [{"target": "a", "payloads": ["ok"]}])
        self.assertEqual(result["payloads"], saved["payloads"])
        self.assertEqual(result["total_validated"], 1)


if __name__ == "__main__":
    unittest.main()
