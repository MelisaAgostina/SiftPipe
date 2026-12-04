"""
scripts/juiceshop_sanitize_source.py - Phase 3. The sanitized Juice Shop copy
B3 scans must (1) keep every line number identical to the original, so the
answer key's file:line ground truth lines up with B3's findings, (2) remove
the CTF game layer, and (3) never remove a ground-truth vulnerable line.
Fixtures copy the real shapes found in Juice Shop v20.5.0's source.
"""

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "juiceshop_sanitize_source", ROOT / "scripts" / "juiceshop_sanitize_source.py"
)
san = importlib.util.module_from_spec(_spec)
sys.modules["juiceshop_sanitize_source"] = san
_spec.loader.exec_module(san)


def lines_of(text):
    return text.split("\n")


class TestLineNumbersArePreserved(unittest.TestCase):
    SOURCE = "\n".join(
        [
            "import * as challengeUtils from '../lib/challengeUtils'",
            "import { challenges, users } from '../data/datacache'",
            "// vuln-code-snippet start loginAdminChallenge",
            "export function login () {",
            "  challengeUtils.solveIf(challenges.weakPasswordChallenge, () => {",
            "    return req.body.password === 'admin123'",
            "  })",
            "  models.sequelize.query(`SELECT * FROM Users WHERE email = '${req.body.email}'`) // vuln-code-snippet vuln-line loginAdminChallenge",
            "  if (challengeUtils.notSolved(challenges.dbSchemaChallenge)) {",
            "    let solved = true",
            "    UserModel.findAll()",
            "  }",
            "  if (utils.isChallengeEnabled(challenges.fileWriteChallenge)) {",
            "    await extractZipBuffer(file.buffer)",
            "  }",
            "}",
            "// vuln-code-snippet end loginAdminChallenge",
            "",
        ]
    )

    def setUp(self):
        self.out, self.stats = san.sanitize_text(self.SOURCE)
        self.lines = lines_of(self.out)

    def test_same_number_of_lines(self):
        self.assertEqual(len(self.lines), len(lines_of(self.SOURCE)))

    def test_ground_truth_vulnerable_line_keeps_its_line_number_and_code(self):
        self.assertEqual(
            self.lines[7], "  models.sequelize.query(`SELECT * FROM Users WHERE email = '${req.body.email}'`)"
        )

    def test_markers_are_stripped(self):
        self.assertNotIn("vuln-code-snippet", self.out)

    def test_multi_line_bookkeeping_statement_is_blanked(self):
        self.assertEqual(self.lines[4:7], ["", "", ""])
        self.assertNotIn("admin123", self.out)

    def test_solved_check_block_is_blanked_entirely(self):
        self.assertEqual(self.lines[8:12], ["", "", "", ""])

    def test_feature_switch_keeps_the_real_feature_switched_on(self):
        self.assertEqual(self.lines[12], "  if (true) {")
        self.assertEqual(self.lines[13], "    await extractZipBuffer(file.buffer)")

    def test_imports(self):
        self.assertEqual(self.lines[0], "")
        self.assertEqual(self.lines[1], "import { users } from '../data/datacache'")

    def test_crlf_line_endings_survive(self):
        out, _ = san.sanitize_text("a()\r\nchallengeUtils.solve(challenges.x)\r\nb()\r\n")
        self.assertEqual(out, "a()\r\n\r\nb()\r\n")


class TestRulesAddedAfterMeasuringLeftovers(unittest.TestCase):
    def test_comment_mentioning_challenges_is_removed_but_code_before_it_stays(self):
        out, _ = san.sanitize_text(
            "/* Checks for challenges solved by abusing SSTi and SSRF bugs */\n"
            "app.use(express.json()) // needed for the challenge\n"
            "/* a normal comment */\n"
        )
        self.assertEqual(lines_of(out)[:3], ["", "app.use(express.json())", "/* a normal comment */"])

    def test_block_comment_stays_well_formed(self):
        out, _ = san.sanitize_text("/* first line about a challenge\n * middle\n * last challenge line */\n")
        self.assertEqual(lines_of(out)[:3], ["/*", " * middle", "*/"])

    def test_detection_wiring_call_is_blanked(self):
        out, _ = san.sanitize_text(
            "app.use('/support/logs', verify.accessControlChallenges())\napp.use('/support/logs', serveLogFiles())\n"
        )
        self.assertEqual(lines_of(out)[:2], ["", "app.use('/support/logs', serveLogFiles())"])

    def test_regex_literal_with_double_slash_does_not_swallow_following_code(self):
        # Real bug caught before any B3 run (routes/updateUserProfile.ts): "//"
        # inside /^https?:\/\// was read as a comment, the closing brackets
        # after it were never counted, and blanking ran on through the real
        # profile-update code below the bookkeeping call.
        src = (
            "challengeUtils.solveIf(challenges.csrfChallenge, () => {\n"
            "  return req.headers.origin?.includes(url.replace(/^https?:\\/\\//, '')) &&\n"
            "    req.body.username !== user.username\n"
            "})\n"
            "const savedUser = await user.update({ username: req.body.username })\n"
        )
        out, _ = san.sanitize_text(src)
        self.assertEqual(
            lines_of(out)[:5], ["", "", "", "", "const savedUser = await user.update({ username: req.body.username })"]
        )


class TestSafety(unittest.TestCase):
    def test_refuses_to_blank_a_ground_truth_vulnerable_line(self):
        src = "challengeUtils.solveIf(challenges.x, () => true) // vuln-code-snippet vuln-line xChallenge\n"
        with self.assertRaises(ValueError):
            san.sanitize_text(src)

    def test_build_refuses_an_output_dir_not_named_sanitized_src(self):
        with self.assertRaises(ValueError):
            san.build("anywhere", str(ROOT))


class TestScope(unittest.TestCase):
    def test_app_code_is_in_scope(self):
        for p in (
            "routes/login.ts",
            "lib/insecurity.ts",
            "models/user.ts",
            "frontend/src/app/app.routing.ts",
            "server.ts",
        ):
            self.assertTrue(san.in_scope(p), p)

    def test_game_layer_tests_and_answer_files_are_out(self):
        for p in (
            "data/static/codefixes/loginAdminChallenge_1_correct.ts",
            "test/server/loginSpec.ts",
            "routes/login.spec.ts",
            "lib/challengeUtils.ts",
            "frontend/src/app/score-board/score-board.component.ts",
            "frontend/src/app/Services/code-snippet.service.ts",
            "routes/verify.ts",
            "routes/vulnCodeSnippet.ts",
            "rsn/rsn.ts",
            "frontend/src/main.ts",
            "lib/insecurity.js",
        ):
            self.assertFalse(san.in_scope(p), p)


if __name__ == "__main__":
    unittest.main()
