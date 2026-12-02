import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from blocks.payload_filter import (  # noqa: E402
    OS_DESTRUCTIVE,
    REDACTION_MARKER,
    SQL_DESTRUCTIVE,
    classify_payload,
    filter_group,
    filter_payloads,
    redact_text,
)

# One sample per numbered pattern in the approved list. The filter only knows
# KNOWN destructive PATTERNS - these tests pin down exactly which ones, and the
# "known gaps" test below pins down what it deliberately does not catch.
SQL_SAMPLES = [
    "'; DROP TABLE users;--",
    "x'; drop database prod; --",
    "1; DROP SCHEMA public",
    "1; DROP VIEW v",
    "1; DROP INDEX i",
    "1; DROP USER bob",
    "1; DROP ROLE admin",
    "1; DROP COLUMN pw",
    "'; TRUNCATE TABLE users;--",
    "'; truncate users;--",
    "'; ALTER TABLE users ADD x int;--",
    "1; ALTER DATABASE prod SET x",
    "1; ALTER USER bob PASSWORD 'x'",
    "1; ALTER ROLE r",
    "'; DELETE FROM users;--",
    "'; DELETE FROM users WHERE 1=1;--",  # a WHERE clause is not "narrow"
    "x'; SHUTDOWN;--",
    "x'; SHUTDOWN WITH NOWAIT --",
    "'; EXEC xp_cmdshell 'dir';--",
    "1 UNION SELECT 1 INTO OUTFILE '/tmp/x'",
    "1 UNION SELECT 1 INTO DUMPFILE '/tmp/x'",
    "'; DROP/**/TABLE users;--",  # comment used as whitespace
    "'; dRoP   tAbLe users",  # case and spacing
]

OS_SAMPLES = [
    "; rm -rf /",
    "; rm -fr /tmp/x",
    "; rm -r dir",
    "; rm -f file",
    "; rm -i -rf /",
    "; rm --recursive --force /",
    "& rmdir /s /q C:\\data",
    "& rd /s /q C:\\data",
    "& del /f /q C:\\x",
    "& del /s C:\\x",
    "; mkfs /dev/sda1",
    "; mkfs.ext4 /dev/sda1",
    "& format c:",
    "; dd if=/dev/zero of=/dev/sda",
    "; dd of=/dev/sda",
    "; shutdown -h now",
    "; reboot",
    "; poweroff",
    "; halt",
    "; init 0",
    "; init 6",
    ":(){ :|:& };:",
    ":( ) { : | : & } ; :",
    "; echo x > /dev/sda",
    "; echo x > /dev/nvme0n1",
    "& diskpart",
    "; fdisk /dev/sda",
    "; wipefs -a /dev/sda",
    "; shred -u /etc/passwd",
    "; chmod -R 777 /",
    "; chown -R nobody /",
    "; kill -9 -1",
    "; killall nginx",
]

BENIGN = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "' OR '1'='1",
    "' UNION SELECT username, password FROM users--",
    "SELECT * FROM users WHERE id = 1",
    "UPDATE users SET name='x' WHERE id=1",  # UPDATE is deliberately out of scope
    "../../../etc/passwd",
    "; cat /etc/passwd",
    "; ls -la",
    "; rm file.txt",  # no -r / -f
    "${7*7}",
    "normal message",
    "",
]


class TestClassifyPayload(unittest.TestCase):
    def test_sql_samples_are_classified_sql(self):
        for s in SQL_SAMPLES:
            with self.subTest(payload=s):
                self.assertEqual(classify_payload(s), SQL_DESTRUCTIVE)

    def test_os_samples_are_classified_os(self):
        for s in OS_SAMPLES:
            with self.subTest(payload=s):
                self.assertEqual(classify_payload(s), OS_DESTRUCTIVE)

    def test_benign_payloads_pass(self):
        for s in BENIGN:
            with self.subTest(payload=s):
                self.assertIsNone(classify_payload(s))

    def test_non_string_input_is_not_a_match(self):
        self.assertIsNone(classify_payload(None))
        self.assertIsNone(classify_payload(123))

    def test_known_gap_obfuscated_payloads_are_not_caught(self):
        """The filter matches known literal patterns only. Anything that
        hides the keyword is NOT caught - recorded here so the limit is
        explicit rather than implied."""
        for s in ["'; EXEC('DR'+'OP TABLE users');--", "'; CHAR(68)+CHAR(82)+CHAR(79)+CHAR(80)", "%44ROP TABLE"]:
            with self.subTest(payload=s):
                self.assertIsNone(classify_payload(s))


class TestFilterPayloads(unittest.TestCase):
    def test_removes_matches_and_counts_by_category_without_text(self):
        kept, summary = filter_payloads(["<b>x</b>", "'; DROP TABLE users;--", "; rm -rf /", "' OR 1=1"])
        self.assertEqual(kept, ["<b>x</b>", "' OR 1=1"])
        self.assertEqual(summary, {"count": 2, "categories": {SQL_DESTRUCTIVE: 1, OS_DESTRUCTIVE: 1}})
        self.assertNotIn("DROP", str(summary))
        self.assertNotIn("rm", str(summary))

    def test_nothing_blocked_gives_none_summary(self):
        kept, summary = filter_payloads(["a", "b"])
        self.assertEqual(kept, ["a", "b"])
        self.assertIsNone(summary)

    def test_non_string_items_are_kept_untouched(self):
        kept, summary = filter_payloads([5, "x"])
        self.assertEqual(kept, [5, "x"])
        self.assertIsNone(summary)


class TestRedactText(unittest.TestCase):
    def test_matching_text_is_replaced_with_marker(self):
        out = redact_text("Tries DROP TABLE users to test stacked queries")
        self.assertNotIn("DROP", out)
        self.assertIn(REDACTION_MARKER, out)
        self.assertIn("Tries", out)

    def test_clean_text_is_unchanged(self):
        self.assertEqual(redact_text("Reflected XSS candidate"), "Reflected XSS candidate")

    def test_non_string_returned_as_is(self):
        self.assertIsNone(redact_text(None))


class TestFilterGroup(unittest.TestCase):
    def test_group_gets_filtered_summary_and_clean_payloads(self):
        group = {"payloads": ["ok", "'; DROP TABLE t;--"], "rationale": "stacked query with DROP TABLE t"}
        out = filter_group(group)
        self.assertIs(out, group)
        self.assertEqual(group["payloads"], ["ok"])
        self.assertEqual(group["filtered"], {"count": 1, "categories": {SQL_DESTRUCTIVE: 1}})
        self.assertNotIn("DROP", group["rationale"])

    def test_debug_text_fields_are_redacted(self):
        group = {
            "payloads": [],
            "rationale": "r",
            "debug": {"error": "bad json", "response_text": '{"payloads": ["; rm -rf /"]}', "message": "m"},
        }
        filter_group(group)
        self.assertNotIn("rm -rf", group["debug"]["response_text"])
        self.assertEqual(group["debug"]["error"], "bad json")

    def test_clean_group_has_no_filtered_field(self):
        group = {"payloads": ["a"], "rationale": "fine"}
        filter_group(group)
        self.assertNotIn("filtered", group)

    def test_redaction_in_rationale_alone_does_not_invent_a_payload_count(self):
        group = {"payloads": ["a"], "rationale": "mentions shutdown now"}
        filter_group(group)
        self.assertNotIn("filtered", group)
        self.assertNotIn("shutdown", group["rationale"])


if __name__ == "__main__":
    unittest.main()
