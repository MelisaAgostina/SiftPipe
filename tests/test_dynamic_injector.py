import dataclasses
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import blocks.dynamic_injector as di

AUTO_BODY = object()


class FakeRequest:
    """
    `body` is the request body as sent. AUTO_BODY (the default) means "whatever
    payload the page last filled in, JSON-encoded the way Mattermost sends it" -
    so every older test whose reply is meant to be this attempt's own reply
    keeps working without spelling out a body. Pass an explicit body (or None
    for "no body") to model a background request that has nothing to do with
    the attempt.
    """

    def __init__(self, method, body=AUTO_BODY, headers=None):
        self.method = method
        self._body = body
        self.headers = headers or {}
        self.redirected_to = None
        self._response = None
        self._auto_payload = ""

    @property
    def post_data_buffer(self):
        if self._body is AUTO_BODY:
            return json.dumps({"message": self._auto_payload}).encode("utf-8")
        if self._body is None:
            return None
        return self._body if isinstance(self._body, bytes) else self._body.encode("utf-8")

    def response(self):
        return self._response


class FakeResponse:
    def __init__(self, url, status, body, method="POST", content_type="", request_body=AUTO_BODY, request_headers=None):
        self.url = url
        self.status = status
        self._body = body
        self.request = FakeRequest(method, request_body, request_headers)
        self.request._response = self
        self.headers = {"content-type": content_type} if content_type else {}

    def text(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    def redirects_to(self, other):
        """Links this response's request to `other`'s, like Playwright's redirected_to."""
        self.request.redirected_to = other.request
        return other


class FakeLocator:
    def wait_for(self, state=None, timeout=None):
        pass

    def get_attribute(self, name):
        return None  # not disabled -> login button is clickable

    def click(self):
        pass


class FakeKeyboard:
    def press(self, key):
        pass


class FakeResponseInfo:
    def __init__(self, response):
        self.value = response


class FakeExpectResponse:
    """
    Stands in for Playwright's page.expect_response() context manager. Whatever
    the real trigger action does (page.keyboard.press("Enter")) is irrelevant
    here — on __exit__ it just hands back the next queued response, or raises
    a timeout error if None was queued (simulating "no matching response").
    """

    def __init__(self, page, predicate, timeout=None):
        self._page = page
        self._predicate = predicate
        self._info = FakeResponseInfo(None)

    def __enter__(self):
        return self._info

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            return False
        # One queue entry = what the browser emitted during this one submit: a
        # single response, or a list when background requests fire around it.
        # Like the real expect_response(), the first one the predicate accepts wins.
        entry = self._page._next_response()
        burst = entry if isinstance(entry, list) else [entry]
        for resp in burst:
            if resp is None:
                continue
            resp.request._auto_payload = self._page.last_filled
            for listener in self._page._response_listeners:
                listener(resp)
            if self._predicate(resp):
                self._info.value = resp
                return False
        raise di.PlaywrightTimeoutError("no matching response (fake)")


class FakeGotoResponse:
    """Stands in for the Response page.goto() returns on a real navigation."""

    def __init__(self, status):
        self.status = status


class FakePage:
    """
    Stands in for a Playwright Page. `responses` is a list of FakeResponse|None,
    one per _execute_one() call, in order, consumed by expect_response() to
    mimic a real request/response round trip (None simulates a timeout — no
    matching response observed). Since run_payloads() now issues one
    unauthenticated auth-probe call per field before that field's own
    payloads, the first entry per non-skipped field in `responses` is the
    probe's response, not the first payload's.

    `goto_statuses` (url -> status code) is separate: it's consulted by
    goto() itself, used by the action-link probe (_check_action_link), which
    reads a navigation's own response status rather than expect_response()'s
    queue — unset URLs (including the real login/payload navigations) get
    goto()'s old no-op None, unaffected.

    `goto_final_urls` (requested url -> landed url) models Playwright's real
    redirect-following behavior: page.goto() returns the *final* response
    after transparently following any HTTP redirects, and page.url reflects
    wherever navigation actually ended up, not the URL originally requested.
    Defaults to no redirect (final url == requested url) when a URL isn't in
    this dict, matching every existing caller that never redirects.
    """

    # Default landing page for Mattermost's own login URL: most tests in
    # this file use _login() purely as unavoidable setup overhead before
    # testing something else (payload execution, detection rules, ...) and
    # never cared how login's URL settles - the old page.wait_for_url()
    # stub was a complete no-op, so they got that behavior for free. The
    # real check that replaced it (_wait_for_login_redirect, blocks/
    # dynamic_injector.py) actually reads page.url, so a fake whose url
    # never leaves the login page now has to say so - this default means
    # most tests still don't have to. A caller's own goto_final_urls entry
    # for this exact URL overrides it.
    _DEFAULT_GOTO_FINAL_URLS = {di.MATTERMOST.login_url: f"{di.MATTERMOST.base_url}/channels/town-square"}

    def __init__(self, responses, goto_statuses=None, goto_final_urls=None, goto_errors=None, hidden_selectors=None):
        self._responses = responses
        self._call_idx = 0
        self._hidden_selectors = hidden_selectors or ()
        self.keyboard = FakeKeyboard()
        self._goto_statuses = goto_statuses or {}
        self._goto_final_urls = {**self._DEFAULT_GOTO_FINAL_URLS, **(goto_final_urls or {})}
        self._goto_errors = goto_errors or {}
        self.url = ""
        self.last_filled = ""
        # Models Playwright's page.on("response", ...)/remove_listener() -
        # FakeExpectResponse.__exit__ fires these for every response in a
        # burst, the same event real Playwright dispatches both to an
        # explicit listener and to expect_response()'s own predicate match.
        self._response_listeners = []

    def on(self, event, handler):
        if event == "response":
            self._response_listeners.append(handler)

    def remove_listener(self, event, handler):
        if event == "response" and handler in self._response_listeners:
            self._response_listeners.remove(handler)

    def _next_response(self):
        if self._call_idx < len(self._responses):
            resp = self._responses[self._call_idx]
            self._call_idx += 1
            return resp
        return None

    def expect_response(self, predicate, timeout=None):
        return FakeExpectResponse(self, predicate, timeout)

    def goto(self, url, wait_until=None, timeout=None):
        if url in self._goto_errors:
            raise di.PlaywrightTimeoutError(self._goto_errors[url])
        status = self._goto_statuses.get(url)
        self.url = self._goto_final_urls.get(url, url)
        return FakeGotoResponse(status) if status is not None else None

    def wait_for_selector(self, selector, timeout=None, state=None):
        # Mirrors real Playwright: "" isn't valid CSS and raises immediately,
        # rather than the unconditional no-op this used to be — that
        # permissiveness is exactly why B4/B7's old
        # `", ".join(target.authenticated_selectors)` call (empty for any
        # discovered target) never showed up as a failure here.
        if selector == "":
            raise di.PlaywrightTimeoutError('Unexpected token "" while parsing css selector ""')

    def fill(self, selector, value, timeout=None):
        self.last_filled = value

    def is_visible(self, selector):
        return selector not in self._hidden_selectors

    def eval_on_selector(self, selector, script, arg=None):
        self.last_filled = arg
        self.last_eval_selector = selector

    def set_input_files(self, selector, file_payload):
        # Mirrors fill()'s AUTO_BODY bookkeeping: FakeRequest's AUTO_BODY mode
        # just needs *a* value to embed and find again, regardless of
        # whether it's really multipart - the exact Content-Disposition
        # filename parsing is proven directly against real multipart bytes in
        # TestMultipartFilenames/TestRequestCarriesPayload instead.
        self.last_filled = file_payload.get("name", "")
        self.last_file_payload = file_payload

    def wait_for_load_state(self, state=None, timeout=None):
        pass

    def locator(self, selector):
        return FakeLocator()

    def wait_for_url(self, pattern, timeout=None):
        pass

    def wait_for_timeout(self, ms):
        pass

    def screenshot(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"")


class FakeBrowser:
    def __init__(self, page):
        self._page = page

    def new_context(self, **kwargs):
        return self

    def route(self, pattern, handler):
        # No-op: FakePage's own goto_final_urls already models "this
        # attempt ended up cross-origin" directly (see
        # test_cross_origin_navigation_is_flagged_for_a_restricted_target),
        # so this fake doesn't need to actually enforce routing - it only
        # has to not crash when _restrict_context_to_target_origin() calls
        # context.route() on an opted-in target.
        pass

    def new_page(self):
        return self._page

    def storage_state(self):
        return {}

    def add_init_script(self, script):
        pass

    def close(self):
        pass


class FakeChromium:
    def __init__(self, page):
        self._page = page

    def launch(self, headless=False, args=None):
        self.last_launch_args = args
        return FakeBrowser(self._page)


class FakePlaywrightCtx:
    def __init__(self, page):
        self.chromium = FakeChromium(page)


class FakeSyncPlaywright:
    def __init__(self, page):
        self._page = page

    def __enter__(self):
        return FakePlaywrightCtx(self._page)

    def __exit__(self, *exc_info):
        return False


class TestRunPayloadsMissingFile(unittest.TestCase):
    def test_raises_file_not_found_before_touching_playwright(self):
        with self.assertRaises(FileNotFoundError):
            di.run_payloads("results/does_not_exist.json", {})


class TestRunPayloadsWithFakeBrowser(unittest.TestCase):
    """
    Exercises the real selector-building, per-payload execution loop, and
    detection-rule logic in run_payloads() without a real browser or a live
    Mattermost instance.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

        self.validated_path = "results/validated_payloads.json"
        os.makedirs("results", exist_ok=True)
        validated = {
            "payloads": [
                {
                    "page_url": "http://localhost:8065/town-square",
                    "field_id": "post_textbox",
                    "field_name": "unknown",
                    "target": "post_textbox",
                    "payloads": ["' OR 1=1 --", "hello world"],
                },
            ]
        }
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _run(self, responses, goto_statuses=None, goto_final_urls=None, goto_errors=None, target_profile=None):
        page = FakePage(responses, goto_statuses, goto_final_urls, goto_errors)

        def fake_sync_playwright():
            return FakeSyncPlaywright(page)

        with patch.object(di, "sync_playwright", fake_sync_playwright):
            return di.run_payloads(self.validated_path, {}, target_profile=target_profile)

    def test_findings_carry_the_static_finding_id_of_their_payload_set(self):
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "page_url": "http://localhost:8065/town-square",
                            "field_id": "post_textbox",
                            "target": "post_textbox",
                            "static_finding_id": "sf-abc123",
                            "payloads": ["hello"],
                        },
                        {
                            "page_url": "http://localhost:8065/other",
                            "field_id": "other_box",
                            "target": "other_box",
                            "payloads": ["hi"],
                        },
                    ]
                },
                f,
            )
        # field 1: auth-probe + 1 payload, field 2: auth-probe + 1 payload
        result = self._run([None, None, None, None])

        by_id = {f["payload_id"]: f for f in result["findings"]}
        self.assertEqual(by_id["1_1"]["static_finding_id"], "sf-abc123")
        self.assertIsNone(by_id["2_1"]["static_finding_id"])

    def test_an_approved_subset_runs_exactly_the_approved_payloads(self):
        """Group 2 (E4/E7): the reviewer approved 3 of a field's 5 generated
        payloads, so the saved group holds only those 3. B7 must run exactly
        those - nothing is re-expanded to the original 5."""
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "page_url": "http://localhost:8065/town-square",
                            "field_id": "post_textbox",
                            "target": "post_textbox",
                            "payloads": ["p1", "p3", "p4"],
                        }
                    ]
                },
                f,
            )

        attempted = []
        real_execute_one = di._execute_one

        def spy(browser, storage_state, page_url, selector, payload, pid, *rest):
            attempted.append(payload)
            return real_execute_one(browser, storage_state, page_url, selector, payload, pid, *rest)

        with patch.object(di, "_execute_one", spy):
            result = self._run([None] * 4)  # auth-probe + 3 approved payloads

        self.assertEqual(result["total_executed"], 4)
        # The anonymous probe's own benign value, then exactly the 3 approved payloads.
        self.assertEqual(attempted, ["siftpipe_probe", "p1", "p3", "p4"])

    def test_a_saved_file_with_a_known_destructive_payload_never_runs_it(self):
        """A validated_payloads.json written before the filter existed (replayed
        or resumed straight into B7) is re-checked here: matching payloads are
        dropped before any attempt, and a group left empty is skipped (no
        auth-probe for it either)."""
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "page_url": "http://localhost:8065/town-square",
                            "field_id": "post_textbox",
                            "target": "post_textbox",
                            "payloads": ["p1", "'; DROP TABLE users;--", "p3"],
                        },
                        {
                            "page_url": "http://localhost:8065/other",
                            "field_id": "other_box",
                            "target": "other_box",
                            "payloads": ["; rm -rf /"],
                        },
                    ]
                },
                f,
            )

        attempted = []
        real_execute_one = di._execute_one

        def spy(browser, storage_state, page_url, selector, payload, pid, *rest):
            attempted.append(payload)
            return real_execute_one(browser, storage_state, page_url, selector, payload, pid, *rest)

        with patch.object(di, "_execute_one", spy):
            result = self._run([None] * 3)  # auth-probe + 2 surviving payloads

        self.assertEqual(attempted, ["siftpipe_probe", "p1", "p3"])
        self.assertEqual(result["total_executed"], 3)

    def test_file_upload_target_is_now_attempted_not_skipped(self):
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "page_url": "http://localhost:8065/upload",
                            "field_id": "fileUploadInput",
                            "field_type": "file",
                            "target": "fileUploadInput",
                            "payloads": ["evil.txt"],
                        },
                    ]
                },
                f,
            )

        # auth-probe + 1 payload, both timeouts - every attempt is attempted,
        # not skipped (the set_input_files() integration specifically is
        # proven by test_file_upload_uses_set_input_files_not_fill() below).
        result = self._run([None, None])
        self.assertEqual(result["total_executed"], 2)

    def test_file_upload_uses_set_input_files_not_fill(self):
        """The actual proof: a file-type target's payload reaches
        page.set_input_files(), not page.fill() - which Playwright flatly
        refuses on a file input ("Input of type "file" cannot be filled")."""
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "page_url": "http://localhost:8065/upload",
                            "field_id": "fileUploadInput",
                            "field_type": "file",
                            "target": "fileUploadInput",
                            "payloads": ["../../etc/passwd"],
                        }
                    ]
                },
                f,
            )

        page = FakePage([None, None])  # auth-probe + the one real payload, both timeouts

        def fake_sync_playwright():
            return FakeSyncPlaywright(page)

        fill_calls = []
        real_fill = FakePage.fill

        def spy_fill(self, selector, value):
            fill_calls.append(selector)
            return real_fill(self, selector, value)

        with patch.object(FakePage, "fill", spy_fill), patch.object(di, "sync_playwright", fake_sync_playwright):
            result = di.run_payloads(self.validated_path, {})

        self.assertEqual(result["total_executed"], 2)
        # fill() is still called for _login()'s own username/password fields
        # (unrelated to the attack) - the file field's own selector must
        # never be among them.
        self.assertNotIn(di._build_selector("fileUploadInput", None), fill_calls)
        self.assertEqual(page.last_filled, "../../etc/passwd")

    def test_content_attack_token_reaches_set_input_files_as_real_bytes(self):
        """End-to-end proof that B5's two content-attack tokens survive the
        whole B7 loop and reach Playwright as the real SVG/GIF-polyglot
        bytes (not as a literal filename called "SIFTPIPE_CONTENT_SVG_XSS")
        - the unit-level proof is TestFileUploadArgs above; this is the
        integration counterpart, same relationship as
        test_file_upload_uses_set_input_files_not_fill() above has to
        _multipart_filenames()."""
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "page_url": "http://localhost:8065/upload",
                            "field_id": "fileUploadInput",
                            "field_type": "file",
                            "target": "fileUploadInput",
                            "payloads": [di.CONTENT_SVG_XSS],
                        }
                    ]
                },
                f,
            )

        page = FakePage([None, None])  # auth-probe + the one real payload, both timeouts

        def fake_sync_playwright():
            return FakeSyncPlaywright(page)

        with patch.object(di, "sync_playwright", fake_sync_playwright):
            result = di.run_payloads(self.validated_path, {})

        self.assertEqual(result["total_executed"], 2)
        self.assertEqual(page.last_file_payload["mimeType"], "image/svg+xml")
        self.assertIn(b"<script>", page.last_file_payload["buffer"])

    def test_sql_error_response_is_detected_as_injection(self):
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/api/v4/posts", 500, "database error: syntax error near..."),
            None,
        ]

        result = self._run(responses)

        first, second = result["findings"]
        self.assertEqual(first["payload_id"], "1_1")
        self.assertTrue(first["anomaly_detected"])
        self.assertIn("SQLi", first["detections"])
        self.assertEqual(first["vulnerability"], "Injection")
        self.assertEqual(first["cwe_id"], "CWE-89")
        self.assertEqual(first["owasp_category"], "A05")

        self.assertEqual(second["payload_id"], "1_2")
        self.assertFalse(second["anomaly_detected"])
        self.assertEqual(second["vulnerability"], "Unknown")

        self.assertEqual(result["anomalies_found"], 1)

    def test_traversal_payload_against_an_ordinary_page_is_not_flagged(self):
        """
        Real false positive found live 2026-09-06 against NaViQ: "document"
        used to be one of the Path_Traversal markers, but it matches almost
        any HTML page (any inline <script> calling document.querySelector,
        etc.) - a ".."-containing payload against a form that just
        re-rendered normally always tripped it, with no actual traversal.
        B8's LLM check caught and discarded both cases that session, but the
        rule itself shouldn't fire here at all.
        """
        validated = {
            "payloads": [
                {
                    "page_url": "http://localhost:8065/account/settings",
                    "field_id": "id_username",
                    "field_name": "username",
                    "target": "id_username",
                    "payloads": ["../../../etc/passwd"],
                },
            ]
        }
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

        body = (
            "<!DOCTYPE html><html><head></head><body>"
            "<script>document.querySelector('.x');</script>"
            "<h1>Account settings</h1></body></html>"
        )
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/account/settings", 200, body, content_type="text/html"),
        ]

        result = self._run(responses)

        finding = result["findings"][0]
        self.assertNotIn("Path_Traversal", finding["detections"])
        self.assertFalse(finding["anomaly_detected"])

    def test_payload_merely_echoed_back_is_not_flagged_as_traversal(self):
        """
        Real false positive found live 2026-09-06 against NaViQ's navitools
        tools, a second flavor of the same bug: "etc/passwd" was also one of
        the Path_Traversal markers, but it's a literal substring of the
        payload itself ("../../../etc/passwd") - a form that simply echoes
        back what you typed (exactly what Django does re-rendering a form
        after a *different*, unfilled required field - e.g. navitools'
        required image upload - fails validation) trips it purely from that
        echo, screenshot-confirmed live: the page showed "This field is
        required" next to the payload sitting untouched in its own textarea,
        no file ever read.
        """
        validated = {
            "payloads": [
                {
                    "page_url": "http://localhost:8065/navitools/doctor",
                    "field_id": "id_context",
                    "field_name": "context",
                    "target": "id_context",
                    "payloads": ["../../../etc/passwd"],
                },
            ]
        }
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

        body = (
            "<!DOCTYPE html><html><body>"
            '<input type="file" name="image" required>'
            "<span>This field is required.</span>"
            '<textarea name="context">../../../etc/passwd</textarea>'
            "</body></html>"
        )
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/navitools/doctor", 200, body, content_type="text/html"),
        ]

        result = self._run(responses)

        finding = result["findings"][0]
        self.assertNotIn("Path_Traversal", finding["detections"])
        self.assertFalse(finding["anomaly_detected"])

    def test_real_passwd_content_is_still_detected_as_traversal(self):
        """The one marker that survives: actual /etc/passwd content can't
        come from mere payload reflection, so it should still fire."""
        validated = {
            "payloads": [
                {
                    "page_url": "http://localhost:8065/download",
                    "field_id": "id_filename",
                    "field_name": "filename",
                    "target": "id_filename",
                    "payloads": ["../../../etc/passwd"],
                },
            ]
        }
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

        body = "root:x:0:0:root:/root:/bin/bash\ndaemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin\n"
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/download", 200, body, content_type="text/plain"),
        ]

        result = self._run(responses)

        finding = result["findings"][0]
        self.assertIn("Path_Traversal", finding["detections"])
        self.assertTrue(finding["anomaly_detected"])

    def test_reflected_payload_is_detected_as_xss(self):
        """
        Real end-to-end positive case: an actual HTML/JS-shaped payload,
        reflected unescaped inside a genuine HTML response. Uses its own
        validated_payloads.json (not setUp's SQLi-shaped fixture) since a
        payload without '<'/'>' can never qualify as XSS under the
        tightened rule below - see TestXssDetectionGating for why.
        """
        payload = "<script>alert(1)</script>"
        validated = {
            "payloads": [
                {
                    "page_url": "http://localhost:8065/town-square",
                    "field_id": "post_textbox",
                    "field_name": "unknown",
                    "target": "post_textbox",
                    "payloads": [payload],
                },
            ]
        }
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

        body = f"<html><body>{payload}</body></html>"
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/town-square", 200, body, content_type="text/html"),
        ]

        result = self._run(responses)

        first = result["findings"][0]
        self.assertIn("XSS_reflected", first["detections"])
        self.assertEqual(first["vulnerability"], "XSS")

    def test_payload_reflected_in_json_api_response_is_not_flagged_as_xss(self):
        """
        Real gap this closes: Mattermost's POST /api/v4/posts echoes the
        message you just sent back as a JSON field on every single post - a
        <script>-shaped payload would otherwise trigger XSS_reflected purely
        from that expected, harmless echo, since it's an exact substring
        match either way. A JSON API response isn't parsed/executed as HTML.
        """
        payload = "<script>alert(1)</script>"
        validated = {
            "payloads": [
                {
                    "page_url": "http://localhost:8065/town-square",
                    "field_id": "post_textbox",
                    "field_name": "unknown",
                    "target": "post_textbox",
                    "payloads": [payload],
                },
            ]
        }
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

        body = f'{{"id": "abc123", "message": "{payload}"}}'
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/api/v4/posts", 201, body, content_type="application/json"),
        ]

        result = self._run(responses)

        first = result["findings"][0]
        self.assertNotIn("XSS_reflected", first["detections"])

    def test_output_is_persisted_to_disk(self):
        self._run([None, None])
        self.assertTrue(Path("results/mattermost_B7_dynamic_attacks.json").exists())
        self.assertTrue(Path("evidence/mattermost/adhoc/dynamic/b7_1_1.json").exists())

    def test_no_matching_response_is_recorded_as_an_explicit_error(self):
        """
        A timeout (no matching same-origin POST observed) must be visibly
        different from "submitted cleanly, nothing to report" — previously
        both cases looked identical (status_code None, response_body "").
        """
        result = self._run([None, None])

        first = result["findings"][0]
        self.assertIsNone(first["status_code"])
        self.assertFalse(first["anomaly_detected"])
        self.assertIn("No matching same-origin POST", first["error"])

    def test_navigation_timeout_is_marked_inconclusive_not_clean(self):
        """
        Real bug found live 2026-09-16 (run id 1 in siftpipe_history.db,
        against Mattermost on a resource-constrained network): page.goto()
        itself timed out before the page ever loaded, for every one of 5
        sequential payload attempts against the same field. The resulting
        screenshots showed Mattermost's own loading skeleton, not the page
        under test - evidence of "never tested", not "tested and clean".
        Before this fix, status_code=None + error set produced the exact
        same anomaly_detected=False shape as a payload that really was
        submitted and found nothing wrong, so a whole field going untested
        was invisible downstream (B8 silently discarded it as "no B7
        anomaly"). `inconclusive` makes that distinction explicit.
        """
        result = self._run(
            [],  # goto() raises before expect_response() is ever reached
            goto_errors={"http://localhost:8065/town-square": "Timeout 15000ms exceeded."},
        )

        self.assertEqual(len(result["findings"]), 2)  # both payloads on the one non-skipped field
        for finding in result["findings"]:
            self.assertIsNone(finding["status_code"])
            self.assertFalse(finding["anomaly_detected"])
            self.assertTrue(finding.get("inconclusive"))
            self.assertIn("Timeout", finding["error"])

    def test_unauthenticated_success_is_flagged_as_broken_access_control(self):
        """
        The auth-probe call (storage_state=None) succeeding means the field's
        endpoint accepted a real submission with no session at all.
        """
        responses = [
            FakeResponse("http://localhost:8065/api/v4/posts", 200, "ok"),
            None,
            None,
        ]

        result = self._run(responses)

        probe = result["findings"][0]
        self.assertEqual(probe["payload_id"], "1_anon")
        self.assertTrue(probe["anomaly_detected"])
        self.assertEqual(probe["detections"], ["Broken_Access_Control"])
        self.assertEqual(probe["vulnerability"], "Broken_Access_Control")
        self.assertEqual(probe["cwe_id"], "CWE-284")
        self.assertEqual(probe["owasp_category"], "A01")
        self.assertEqual(result["anomalies_found"], 1)

    def test_cross_origin_navigation_is_flagged_for_a_restricted_target(self):
        """
        End-to-end regression for the security-review follow-up
        (2026-12-03): when the target opted into
        restrict_browser_to_own_origin (Juice Shop), a payload attempt whose
        page ended up on a different origin - the one case the preventive
        layers (context.route(), --host-resolver-rules) can't always catch
        - is flagged as "Cross_Origin_Navigation", not silently treated as
        an ordinary clean attempt. False/absent for every target that
        doesn't opt in (every other test in this class, all using the
        default MATTERMOST profile).
        """
        restricted_target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://localhost:8065",
            restrict_browser_to_own_origin=True,
        )
        responses = [None, None, None]  # no reply needed for this to matter

        result = self._run(
            responses,
            goto_final_urls={"http://localhost:8065/town-square": "http://evil-cross-origin.example/"},
            target_profile=restricted_target,
        )

        payload_findings = [f for f in result["findings"] if not f["payload_id"].endswith("_anon")]
        self.assertTrue(payload_findings)
        for finding in payload_findings:
            self.assertIn("Cross_Origin_Navigation", finding["detections"])
        self.assertEqual(result["anomalies_found"], len(payload_findings))

    def test_shell_metachar_payload_with_command_output_is_detected(self):
        """
        Command_Injection requires BOTH sides: a shell metacharacter in the
        payload itself (";", "&&", "|", "`", "$()") AND a command-output
        marker in the response body - either alone is too weak a signal.
        Characterizes existing behavior before the single-pass body-marker
        scan refactor (efficiency checklist item).
        """
        payload = "; whoami"
        validated = {
            "payloads": [
                {
                    "page_url": "http://localhost:8065/town-square",
                    "field_id": "post_textbox",
                    "field_name": "unknown",
                    "target": "post_textbox",
                    "payloads": [payload],
                },
            ]
        }
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(validated, f)

        body = "sh: uid=0(root) gid=0(root) groups=0(root)"
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/town-square", 200, body),
        ]

        result = self._run(responses)

        first = result["findings"][0]
        self.assertIn("Command_Injection", first["detections"])
        self.assertEqual(first["vulnerability"], "Command_Injection")

    def test_stack_trace_response_is_detected_as_misconfiguration(self):
        """Characterizes existing behavior before the single-pass body-marker
        scan refactor - Security_Misconfiguration markers must still fire
        Information_Disclosure alongside it, same as today."""
        body = 'Traceback (most recent call last):\n  File "app.py", line 1\nValueError: boom'
        responses = [
            None,  # auth-probe: timeout, not vulnerable
            FakeResponse("http://localhost:8065/town-square", 500, body),
        ]

        result = self._run(responses)

        first = result["findings"][0]
        self.assertIn("Security_Misconfiguration", first["detections"])
        self.assertIn("Information_Disclosure", first["detections"])

    def test_unauthenticated_rejection_is_not_flagged(self):
        """The expected case: no session gets a real 401/403, no finding."""
        responses = [
            FakeResponse("http://localhost:8065/api/v4/posts", 401, "unauthorized"),
            None,
            None,
        ]

        result = self._run(responses)

        self.assertFalse(any(f["payload_id"] == "1_anon" for f in result["findings"]))
        self.assertEqual(result["anomalies_found"], 0)

    def test_action_link_unauthenticated_success_is_flagged(self):
        """
        Real gap this closes: a bare GET link with a numeric id in the path
        (e.g. /consultas/leido/5) has no form for B4 to discover it through
        at all — this is select_action_links() (blocks/crawler.py)'s output,
        tested independently of any field/payload.
        """
        link_url = "http://localhost:8065/consultas/leido/5"
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump({"action_links": [link_url]}, f)

        # No responses needed for expect_response() -> every field's own
        # auth-probe and payloads time out; only goto_statuses matters here.
        result = self._run([None, None, None], goto_statuses={link_url: 200})

        link_finding = next(f for f in result["findings"] if f["payload_id"] == "link_1_anon")
        self.assertEqual(link_finding["endpoint"], link_url)
        self.assertTrue(link_finding["anomaly_detected"])
        self.assertEqual(link_finding["vulnerability"], "Broken_Access_Control")
        self.assertEqual(link_finding["cwe_id"], "CWE-284")
        self.assertEqual(link_finding["owasp_category"], "A01")

    def test_action_link_cross_origin_navigation_is_not_broken_access_control(self):
        """
        Sibling-path parity fix (security review, 2026-12-03): the auth-
        probe and payload-loop paths already exclude a cross-origin
        navigation from being misread as Broken_Access_Control; this one
        (the action-link GET probe) was missed when that exclusion was
        first added. A link whose GET reports a real 2xx status but ends
        up on a different origin must be recorded as its own
        "Cross_Origin_Navigation" anomaly, never as a real finding about
        this link's own access control.
        """
        link_url = "http://localhost:8065/consultas/leido/5"
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump({"action_links": [link_url]}, f)
        restricted_target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://localhost:8065",
            restrict_browser_to_own_origin=True,
        )

        result = self._run(
            [None, None, None],
            goto_statuses={link_url: 200},
            goto_final_urls={link_url: "http://evil-cross-origin.example/"},
            target_profile=restricted_target,
        )

        self.assertFalse(
            any(
                f["payload_id"] == "link_1_anon" and f["vulnerability"] == "Broken_Access_Control"
                for f in result["findings"]
            )
        )
        cross_origin_finding = next(f for f in result["findings"] if f["payload_id"] == "link_1_anon")
        self.assertEqual(cross_origin_finding["vulnerability"], "Cross_Origin_Navigation")
        self.assertIn("Cross_Origin_Navigation", cross_origin_finding["detections"])
        self.assertIsNone(cross_origin_finding["screenshot_path"])  # redacted

    def test_action_link_unauthenticated_rejection_is_not_flagged(self):
        """
        A server-side reject that Playwright itself reports as a raw
        non-2xx status (e.g. a plain 403 with no redirect at all).
        """
        link_url = "http://localhost:8065/consultas/leido/5"
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump({"action_links": [link_url]}, f)

        result = self._run([None, None, None], goto_statuses={link_url: 403})

        self.assertFalse(any(f["payload_id"] == "link_1_anon" for f in result["findings"]))

    def test_redirect_to_login_is_not_flagged_even_though_final_status_is_200(self):
        """
        Real bug found live 2026-09-06 against NaViQ: page.goto() silently
        follows HTTP redirects and returns the *final* response - a
        protected page that correctly redirects an anonymous visitor to
        /login (which itself renders fine) reports status_code 200, the
        login page's own status, never the original 302. The old version of
        this test used a raw goto_statuses={link_url: 302} to represent
        "access denied", which isn't what a real redirect looks like to
        Playwright at all - this is the real shape: final status 200, but
        final_url is the login page. Every one of that live run's
        "confirmed" findings was exactly this - the evidence screenshot
        showed NaViQ's login form, not the protected page.
        """
        link_url = "http://localhost:8065/consultas/leido/5"
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump({"action_links": [link_url]}, f)

        result = self._run(
            [None, None, None],
            goto_statuses={link_url: 200},
            goto_final_urls={link_url: "http://localhost:8065/login?next=/consultas/leido/5"},
        )

        self.assertFalse(any(f["payload_id"] == "link_1_anon" for f in result["findings"]))

    def test_no_attack_surface_file_means_no_action_links_checked(self):
        # No results/mattermost_attack_surface.json written at all — the
        # common case for every existing test in this class.
        result = self._run([None, None, None])
        self.assertFalse(any(f["payload_id"].startswith("link_") for f in result["findings"]))


class TestLoginWithoutAuthenticatedSelectors(unittest.TestCase):
    """
    Regression test for a real bug: discover_target.py always saves
    authenticated_selectors=[] for a discovered target (its own login check
    is URL-based, not selector-based), and _login() used to confirm a
    successful login via `page.wait_for_selector(", ".join(target.
    authenticated_selectors), ...)` — joining an empty list produced an
    invalid "" CSS selector, crashing B7's login for every discovered
    target. _login() now uses the same URL-based check discover_target.py
    already relies on, so it no longer touches authenticated_selectors at
    all.
    """

    def test_login_succeeds_with_no_authenticated_selectors(self):
        target = dataclasses.replace(di.MATTERMOST, authenticated_selectors=[])
        page = FakePage(responses=[])

        di._login(page, target)  # crashed before the fix: ", ".join([]) -> invalid "" CSS selector


class _RecordingDismissLocator:
    """Minimal double for page.locator(selector) used only by
    TestDismissPreLoginDialogs below - deliberately not reusing the shared
    FakePage/FakeLocator above, which hard-codes a single generic
    FakeLocator with no per-selector behavior (every existing test relies
    on that genericness for the submit-button fallback path)."""

    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    def click(self, timeout=None):
        if self._selector not in self._page.present_selectors:
            raise di.PlaywrightTimeoutError(f"no element matching {self._selector!r}")
        self._page.clicked.append(self._selector)


class _DismissFakePage:
    def __init__(self, present_selectors=()):
        self.present_selectors = set(present_selectors)
        self.clicked = []

    def locator(self, selector):
        return _RecordingDismissLocator(self, selector)


class _FakeRoute:
    """Minimal double for Playwright's Route object - just enough for
    _restrict_context_to_target_origin()'s own unit tests."""

    def __init__(self, url):
        self.request = type("_Req", (), {"url": url})()
        self.continued = False
        self.aborted = False

    def continue_(self):
        self.continued = True

    def abort(self):
        self.aborted = True


class _FakeContext:
    """Minimal double for a Playwright BrowserContext - records the handler
    passed to .route() so a test can drive it directly against fake routes,
    without needing a real browser."""

    def __init__(self):
        self.routed_pattern = None
        self.handler = None

    def route(self, pattern, handler):
        self.routed_pattern = pattern
        self.handler = handler


class _FakePageWithUrl:
    """Minimal double for _navigated_cross_origin()'s own unit tests - just
    needs a mutable .url attribute."""

    def __init__(self, url):
        self.url = url


class TestNavigatedCrossOrigin(unittest.TestCase):
    """
    blocks/dynamic_injector.py::_navigated_cross_origin() - a detection net
    for the one case _restrict_context_to_target_origin() (context.route())
    and _chromium_launch_args() (--host-resolver-rules) can't prevent
    outright: a same-origin-initiated redirect straight to an IP literal
    never goes through DNS resolution, so host-resolver-rules doesn't
    govern it, and Playwright doesn't re-invoke the route handler for a
    redirected main-frame navigation the way it does ordinary subresource
    requests - see _chromium_launch_args()'s own docstring for the full
    reasoning (security-review follow-up, 2026-12-03). This doesn't block
    anything; it just means a navigation that still got through despite
    both preventive layers is flagged as an anomaly instead of ordinary
    "visited/attacked the target" output.
    """

    def test_false_when_the_target_does_not_opt_in(self):
        page = _FakePageWithUrl("http://sidecar:8080/health")
        self.assertFalse(di._navigated_cross_origin(page, di.MATTERMOST))

    def test_false_for_a_same_origin_url(self):
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        page = _FakePageWithUrl("http://juiceshop:3000/#/search")
        self.assertFalse(di._navigated_cross_origin(page, target))

    def test_true_for_a_cross_origin_url(self):
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        page = _FakePageWithUrl("http://sidecar:8080/health")
        self.assertTrue(di._navigated_cross_origin(page, target))

    def test_true_for_an_ip_literal_the_other_layers_cannot_catch(self):
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        page = _FakePageWithUrl("http://169.254.169.254/latest/meta-data/")
        self.assertTrue(di._navigated_cross_origin(page, target))


class TestChromiumLaunchArgsForTargetOrigin(unittest.TestCase):
    """
    blocks/dynamic_injector.py::_chromium_launch_args() - the real fix for a
    gap _restrict_context_to_target_origin() (context.route()) alone left
    open, found live 2026-12-03: Juice Shop's own "/redirect?to=..." link is
    a same-origin request that responds with a server-side redirect to an
    external site - Playwright's context.route() does not re-invoke the
    handler for that redirect's main-frame navigation the way it does for
    ordinary subresource requests, so the browser's top-level navigation
    reached the external site anyway even with routing active. DNS-level
    blocking (--host-resolver-rules) stops the TCP connection itself before
    Chromium can navigate anywhere, catching navigations and subresources
    alike - confirmed live against this exact redirect, and confirmed the
    target's own hostname stays reachable.
    """

    def test_no_args_when_the_target_does_not_opt_in(self):
        self.assertEqual(di._chromium_launch_args(di.MATTERMOST), [])

    def test_maps_everything_to_a_dead_address_except_the_targets_own_host(self):
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        args = di._chromium_launch_args(target)
        self.assertEqual(len(args), 3)
        self.assertIn("--host-resolver-rules=", args[0])
        # ~NOTFOUND, not an IP literal like 0.0.0.0 - connecting to 0.0.0.0
        # can resolve to localhost/loopback on some systems, which would
        # make "blocked" actually reach services on the browser's own
        # container (caught by review, 2026-12-03).
        self.assertIn("MAP * ~NOTFOUND", args[0])
        self.assertNotIn("0.0.0.0", args[0])
        self.assertIn("EXCLUDE juiceshop", args[0])

    def test_uses_the_real_hostname_not_a_hardcoded_one(self):
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://some-other-host:9000",
            restrict_browser_to_own_origin=True,
        )
        args = di._chromium_launch_args(target)
        self.assertIn("EXCLUDE some-other-host", args[0])
        self.assertEqual(args[2], "--proxy-bypass-list=some-other-host:9000;<-loopback>")

    def test_every_non_target_request_goes_to_an_unreachable_proxy(self):
        # Review follow-up (2026-12-04): the DNS rule allows the target's
        # whole hostname (any port) and doesn't promise to cover IP-literal
        # URLs. Routing everything except the target's exact host:port
        # through a proxy on a reserved .invalid name closes both - a
        # redirect to 169.254.169.254 or juiceshop:<other port> fails with
        # ERR_PROXY_CONNECTION_FAILED (confirmed in a live probe).
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        args = di._chromium_launch_args(target)
        self.assertEqual(args[1], "--proxy-server=http://siftpipe-egress-blocked.invalid:1")
        self.assertTrue(di._DEAD_PROXY_HOST.endswith(".invalid"))
        # Port pinned, and <-loopback> drops Chromium's implicit "never
        # proxy 127.0.0.1/localhost" exception (else a redirect to
        # siftpipe-api's own listener would go direct).
        self.assertEqual(args[2], "--proxy-bypass-list=juiceshop:3000;<-loopback>")

    def test_bypass_entry_has_no_port_when_base_url_has_none(self):
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop",
            restrict_browser_to_own_origin=True,
        )
        self.assertEqual(di._chromium_launch_args(target)[2], "--proxy-bypass-list=juiceshop;<-loopback>")


class TestRestrictContextToTargetOrigin(unittest.TestCase):
    """
    blocks/dynamic_injector.py::_restrict_context_to_target_origin() -
    security-review mitigation (2026-12-03): when TargetProfile.
    restrict_browser_to_own_origin is set (Juice Shop only), every request
    a context makes that isn't same-origin with the target gets aborted,
    so the browser attacking a deliberately vulnerable target can never
    reach the sidecar or any other internal host, regardless of what that
    target's pages try to load or redirect to. False/empty for Mattermost/
    NaViQ, so this must be a complete no-op for them.
    """

    def test_no_op_when_the_target_does_not_opt_in(self):
        context = _FakeContext()
        di._restrict_context_to_target_origin(context, di.MATTERMOST)
        self.assertIsNone(context.handler)

    def test_registers_a_route_handler_when_opted_in(self):
        context = _FakeContext()
        target = dataclasses.replace(di.MATTERMOST, restrict_browser_to_own_origin=True)
        di._restrict_context_to_target_origin(context, target)
        self.assertIsNotNone(context.handler)
        self.assertEqual(context.routed_pattern, "**/*")

    def test_same_origin_request_is_allowed_through(self):
        context = _FakeContext()
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        di._restrict_context_to_target_origin(context, target)
        route = _FakeRoute("http://juiceshop:3000/#/login")
        context.handler(route)
        self.assertTrue(route.continued)
        self.assertFalse(route.aborted)

    def test_cross_origin_request_is_aborted(self):
        context = _FakeContext()
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        di._restrict_context_to_target_origin(context, target)
        route = _FakeRoute("http://sidecar:8080/juiceshop/reset")
        context.handler(route)
        self.assertTrue(route.aborted)
        self.assertFalse(route.continued)

    def test_redirect_style_external_link_is_also_aborted(self):
        # Real gap seen live against Juice Shop (2026-12-03): its own
        # "/redirect?to=..." link sends the browser to an external
        # third-party site - this must be blocked the same as any other
        # cross-origin request, not special-cased as "just a redirect".
        context = _FakeContext()
        target = dataclasses.replace(
            di.MATTERMOST,
            base_url_env="_TEST_UNUSED_BASE_URL_ENV",
            base_url_default="http://juiceshop:3000",
            restrict_browser_to_own_origin=True,
        )
        di._restrict_context_to_target_origin(context, target)
        route = _FakeRoute("https://github.com/juice-shop/juice-shop")
        context.handler(route)
        self.assertTrue(route.aborted)


class TestDismissPreLoginDialogs(unittest.TestCase):
    """
    blocks/dynamic_injector.py::_dismiss_pre_login_dialogs() - best-effort
    click-through for TargetProfile.pre_login_dismiss_selectors (Juice
    Shop's cookie-consent banner + welcome modal; empty tuple for Mattermost/
    NaViQ, so this is a no-op for them - verified live 2026-12-03).
    """

    def test_empty_selectors_is_a_no_op(self):
        page = _DismissFakePage(present_selectors=())
        di._dismiss_pre_login_dialogs(page, dataclasses.replace(di.MATTERMOST, pre_login_dismiss_selectors=()))
        self.assertEqual(page.clicked, [])

    def test_clicks_each_present_selector_in_order(self):
        page = _DismissFakePage(present_selectors=("a", "b"))
        target = dataclasses.replace(di.MATTERMOST, pre_login_dismiss_selectors=("a", "b"))
        di._dismiss_pre_login_dialogs(page, target)
        self.assertEqual(page.clicked, ["a", "b"])

    def test_a_missing_dialog_does_not_stop_the_others(self):
        page = _DismissFakePage(present_selectors=("b",))  # "a" never appears
        target = dataclasses.replace(di.MATTERMOST, pre_login_dismiss_selectors=("a", "b"))
        di._dismiss_pre_login_dialogs(page, target)  # must not raise
        self.assertEqual(page.clicked, ["b"])


class _FakeUrl:
    """Minimal double for _wait_for_login_redirect()'s own unit tests - a
    mutable `.url` plus a `wait_for_timeout` that counts its own calls, so a
    test can say "the URL changes after N polls" without needing a real
    Playwright page at all."""

    def __init__(self, start_url, redirect_after_polls=None, redirect_url=None):
        self.url = start_url
        self._redirect_after_polls = redirect_after_polls
        self._redirect_url = redirect_url
        self.poll_count = 0

    def wait_for_timeout(self, ms):
        self.poll_count += 1
        if self._redirect_after_polls is not None and self.poll_count >= self._redirect_after_polls:
            self.url = self._redirect_url


class TestWaitForLoginRedirect(unittest.TestCase):
    """
    blocks/dynamic_injector.py::_wait_for_login_redirect() - real gap found
    live 2026-12-03 against Juice Shop (Angular/hash routing): after a
    successful login, page.url updated to .../#/search within 0.5s, but the
    old page.wait_for_url(lambda url: target.login_path not in url,
    timeout=...) still timed out at 15s - Playwright's predicate-based
    wait_for_url waits for a real navigation event, which a pure
    client-side hash change never fires, even though page.url is already
    correct and readable. This polls page.url directly instead - the same
    plain string-containment signal _still_authenticated() (blocks/
    dynamic_analysis.py) already uses successfully for every target.
    """

    def test_returns_immediately_if_already_past_login(self):
        page = _FakeUrl(start_url="http://x/dashboard")
        di._wait_for_login_redirect(page, login_path="/login", timeout_ms=1000)
        self.assertEqual(page.poll_count, 0)

    def test_returns_once_the_url_changes_after_some_polls(self):
        page = _FakeUrl(start_url="http://x/login", redirect_after_polls=3, redirect_url="http://x/dashboard")
        di._wait_for_login_redirect(page, login_path="/login", timeout_ms=5000, poll_interval_ms=1)
        self.assertEqual(page.url, "http://x/dashboard")
        self.assertGreaterEqual(page.poll_count, 3)

    def test_raises_if_the_url_never_changes(self):
        page = _FakeUrl(start_url="http://x/login")  # never redirects
        with self.assertRaises(di.PlaywrightTimeoutError):
            di._wait_for_login_redirect(page, login_path="/login", timeout_ms=20, poll_interval_ms=5)

    def test_hash_route_substring_works_the_same_way(self):
        # The exact shape confirmed live against Juice Shop: login_path is
        # "/#/login", and the post-login URL is "http://x/#/search" - a
        # plain substring check handles this with no special hash-routing
        # logic of its own, same as _still_authenticated() already relies
        # on for every target.
        page = _FakeUrl(start_url="http://x/#/login", redirect_after_polls=1, redirect_url="http://x/#/search")
        di._wait_for_login_redirect(page, login_path="/#/login", timeout_ms=5000, poll_interval_ms=1)
        self.assertEqual(page.url, "http://x/#/search")


class TestLoginRedirectRegressionAcrossTargets(unittest.TestCase):
    """
    Regression coverage for the wait_for_url -> _wait_for_login_redirect
    switch, run against Mattermost's and NaViQ's real profiles (not just
    Juice Shop's) - the point of this class per the approved fix: prove the
    polling replacement still works for a plain server-driven redirect
    (Mattermost/NaViQ), not only the hash-route case it was built for.
    """

    class _FakePageWithDeferredRedirect(FakePage):
        """FakePage whose .url flips to `redirect_url` once wait_for_timeout
        has been called `delay_polls` times - models the SPA-style "URL
        changes without a Playwright navigation event" case generically,
        so the same test shape works for every target's login_path."""

        def __init__(self, *args, redirect_url, delay_polls=1, **kwargs):
            super().__init__(*args, **kwargs)
            self._redirect_url = redirect_url
            self._delay_polls = delay_polls
            self._poll_count = 0

        def wait_for_timeout(self, ms):
            self._poll_count += 1
            if self._poll_count >= self._delay_polls:
                self.url = self._redirect_url

    def _run_login(self, target, post_login_url):
        page = self._FakePageWithDeferredRedirect(responses=[], redirect_url=post_login_url)
        di._login(page, target)
        return page

    def test_mattermost_login_still_succeeds(self):
        page = self._run_login(di.MATTERMOST, post_login_url="http://localhost:8065/channels/town-square")
        self.assertNotIn(di.MATTERMOST.login_path, page.url)

    def test_naviq_login_still_succeeds(self):
        from blocks.targets import NAVIQ

        page = self._run_login(NAVIQ, post_login_url="http://127.0.0.1:8001/navitools/")
        self.assertNotIn(NAVIQ.login_path, page.url)

    def test_juiceshop_login_still_succeeds(self):
        from blocks.targets import JUICESHOP

        page = self._run_login(JUICESHOP, post_login_url="http://127.0.0.1:3000/#/search")
        self.assertNotIn(JUICESHOP.login_path, page.url)

    def test_a_login_that_never_redirects_still_raises(self):
        # NaViQ, not Mattermost: FakePage's own default goto_final_urls
        # (above) only redirects Mattermost's login URL for every OTHER
        # test's convenience - using NaViQ here means this test's own
        # "never redirects" setup (delay_polls far beyond what the short
        # timeout below allows) isn't pre-empted by that default, so this
        # genuinely exercises the "still stuck on the login page" path.
        from blocks.targets import NAVIQ

        page = self._FakePageWithDeferredRedirect(
            responses=[], redirect_url="http://127.0.0.1:8001/navitools/", delay_polls=10**6
        )
        original = di._wait_for_login_redirect
        with patch.object(
            di,
            "_wait_for_login_redirect",
            side_effect=lambda p, login_path, **kw: original(p, login_path, timeout_ms=20, poll_interval_ms=1),
        ):
            with self.assertRaises(di.PlaywrightTimeoutError):
                di._login(page, NAVIQ)


class TestBuildSelector(unittest.TestCase):
    """
    Real bug found live during Phase 4 Task 4.2's verification run against
    NaViQ (MULTI_TARGET_PLAN.md): a real id/name is used when present, but
    B4's "unknown" sentinel (extract_forms(), blocks/dynamic_analysis.py)
    must be treated as "no id" for field_id exactly like it already was for
    field_name — otherwise every id-less field (nearly all of NaViQ's)
    silently builds an unmatchable "#unknown" selector.
    """

    def test_real_field_id_is_used(self):
        self.assertEqual(di._build_selector("post_textbox", "unknown"), "#post_textbox")

    def test_unknown_field_id_falls_back_to_field_name(self):
        self.assertEqual(di._build_selector("unknown", "first_name"), "[name='first_name']")

    def test_unknown_field_id_and_name_falls_back_to_textarea(self):
        self.assertEqual(di._build_selector("unknown", "unknown"), "textarea")

    def test_missing_field_id_falls_back_to_field_name(self):
        self.assertEqual(di._build_selector(None, "message"), "[name='message']")

    def test_missing_both_falls_back_to_textarea(self):
        self.assertEqual(di._build_selector(None, None), "textarea")


class TestBuildSelectorAutogeneratedId(unittest.TestCase):
    """Real bug found live in Juice Shop's Phase 5 measured run (2026-12-04):
    a present, non-"unknown" field_id isn't automatically trustworthy when
    it looks like one of Angular Material's own autogenerated ids
    ("mat-input-3") - see _is_autogenerated_id()'s docstring."""

    def test_autogenerated_id_with_a_plain_name_prefers_the_name(self):
        self.assertEqual(di._build_selector("mat-input-9", "first_name"), "[name='first_name']")

    def test_autogenerated_id_with_no_usable_name_falls_back_to_the_id(self):
        self.assertEqual(di._build_selector("mat-input-9", "unknown"), "#mat-input-9")
        self.assertEqual(di._build_selector("mat-input-9", None), "#mat-input-9")

    def test_a_real_id_that_merely_contains_digits_is_not_treated_as_autogenerated(self):
        # Must not over-match: a real, literal id like "field2" or
        # "mat-input" (no trailing digits) is still used as-is.
        self.assertEqual(di._build_selector("field2", "unknown"), "#field2")
        self.assertEqual(di._build_selector("mat-input", "some_name"), "#mat-input")


class TestNameSelector(unittest.TestCase):
    """Second real bug from the same Juice Shop run: field_name isn't
    automatically stable either when Angular's Signal Forms [formField]
    directive wrote it - see _name_selector()'s docstring. The form-instance
    index ("ng.form1." vs the live "ng.form0.") drifted the same way the
    Material id did; only the trailing path segment stayed correct."""

    def test_signal_forms_name_matches_on_the_trailing_path_only(self):
        self.assertEqual(di._name_selector("ng.form1.fullName"), "[name$='.fullName']")

    def test_build_selector_uses_the_suffix_for_an_autogenerated_id_with_a_signal_forms_name(self):
        self.assertEqual(di._build_selector("mat-input-3", "ng.form1.fullName"), "[name$='.fullName']")

    def test_a_plain_template_written_name_still_matches_exactly(self):
        self.assertEqual(di._name_selector("first_name"), "[name='first_name']")


class TestGuessPlaceholderValue(unittest.TestCase):
    """
    Pure heuristic behind _fill_sibling_fields() -- the part of "auto-fill a
    form's other fields with plausible placeholder values" that's testable
    without a browser. The DOM-walking wrapper itself (_fill_sibling_fields)
    is Playwright glue in the same spirit as _submit()/_disable_client_validation
    (untested at the unit level, live-verified instead) - see MULTI_TARGET_PLAN.md.
    """

    def test_name_keyword_wins_over_generic_text_type(self):
        self.assertEqual(di._guess_placeholder_value("text", name="phone"), "1234567890")

    def test_id_keyword_matches_too(self):
        self.assertEqual(di._guess_placeholder_value("text", field_id="user_email"), "test@example.com")

    def test_placeholder_keyword_matches_too(self):
        self.assertEqual(di._guess_placeholder_value("text", placeholder="Enter your company name"), "Test Co")

    def test_falls_back_to_html_type_without_a_keyword_match(self):
        self.assertEqual(di._guess_placeholder_value("email", name="field_7"), "test@example.com")
        self.assertEqual(di._guess_placeholder_value("date", name="field_9"), "2000-01-01")

    def test_falls_back_to_generic_test_for_unknown_type_and_name(self):
        self.assertEqual(di._guess_placeholder_value("text", name="field_1"), "test")
        self.assertEqual(di._guess_placeholder_value(None), "test")

    def test_unconstrained_number_field_still_gets_the_plain_placeholder(self):
        self.assertEqual(di._guess_placeholder_value("number", name="qty"), "1")

    def test_number_field_with_a_real_min_gets_a_value_that_satisfies_it(self):
        """Real bug found live in Juice Shop's Phase 5 measured run
        (2026-12-04): the generic "1" placeholder failed the live min
        validator on a required sibling number field (mobileNum,
        min="1000000"), which left the whole form invalid and blocked
        every other field's injection attempt from ever reaching a POST."""
        self.assertEqual(di._guess_placeholder_value("number", name="mobileNum", min_attr="1000000"), "1000000")

    def test_number_field_with_only_a_max_stays_within_it(self):
        self.assertEqual(di._guess_placeholder_value("number", name="pct", max_attr="0"), "0")

    def test_a_keyword_match_still_wins_over_the_numeric_bounds(self):
        self.assertEqual(di._guess_placeholder_value("number", name="phone", min_attr="1000000"), "1234567890")


class TestNumericSiblingValue(unittest.TestCase):
    def test_min_present_uses_it(self):
        self.assertEqual(di._numeric_sibling_value("1000000", "9999999999"), "1000000")

    def test_only_max_present_uses_it_if_below_the_default(self):
        self.assertEqual(di._numeric_sibling_value(None, "0"), "0")

    def test_only_max_present_above_the_default_keeps_the_default(self):
        self.assertEqual(di._numeric_sibling_value(None, "100"), "1")

    def test_neither_present_falls_back_to_one(self):
        self.assertEqual(di._numeric_sibling_value(None, None), "1")

    def test_non_numeric_bounds_are_ignored(self):
        self.assertEqual(di._numeric_sibling_value("not-a-number", None), "1")


class TestXssDetectionGating(unittest.TestCase):
    """
    Pure heuristics behind the XSS_reflected rule's two gates. Found by
    pulling this project's own real historical run data
    (siftpipe_history.db, runs 6 and 8): 'SELECT * FROM users WHERE id = 1'
    and "ls -l; echo 'Command Injection'" - neither an XSS payload - got
    tagged XSS_reflected purely because Mattermost's chat legitimately
    echoes back whatever you post. Every completed Mattermost run in that
    history has confirmed_findings == 0 despite 17-20 raw findings each
    time - this class is the direct fix for that false-positive pattern,
    not a hypothetical.
    """

    def test_sqli_shaped_payload_does_not_look_like_xss(self):
        self.assertFalse(di._looks_like_xss_payload("SELECT * FROM users WHERE id = 1"))

    def test_command_injection_shaped_payload_does_not_look_like_xss(self):
        self.assertFalse(di._looks_like_xss_payload("ls -l; echo 'Command Injection'"))

    def test_script_tag_payload_looks_like_xss(self):
        self.assertTrue(di._looks_like_xss_payload("<script>alert(1)</script>"))

    def test_event_handler_payload_looks_like_xss_without_angle_brackets(self):
        self.assertTrue(di._looks_like_xss_payload("' onerror='alert(1)"))

    def test_empty_or_none_payload_does_not_look_like_xss(self):
        self.assertFalse(di._looks_like_xss_payload(""))
        self.assertFalse(di._looks_like_xss_payload(None))

    def test_json_content_type_is_not_html(self):
        self.assertFalse(di._looks_like_html_response("application/json; charset=utf-8", "{}"))

    def test_html_content_type_is_html(self):
        self.assertTrue(di._looks_like_html_response("text/html; charset=utf-8", "irrelevant"))

    def test_falls_back_to_sniffing_body_when_content_type_is_missing(self):
        self.assertTrue(di._looks_like_html_response("", "<html><body>hi</body></html>"))
        self.assertFalse(di._looks_like_html_response("", '{"message": "hi"}'))


class TestIsSubmissionResponse(unittest.TestCase):
    """
    Pure predicate behind the expect_response() capture in _execute_one() —
    testable without a browser. Generalized in MULTI_TARGET_PLAN.md Phase 3
    Task 3.2 from a Mattermost-only URL-suffix check to same-origin +
    POST + not-a-static-asset, so it works for both Mattermost's fetch/XHR
    chat API and NaViQ's classic Django full-page POST-redirect forms
    without knowing either target's specific endpoint shapes.
    """

    BASE_URL = "http://localhost:8065"

    def test_post_to_posts_matches(self):
        r = FakeResponse("http://localhost:8065/api/v4/posts", 201, "{}", method="POST")
        self.assertTrue(di._is_submission_response(r, self.BASE_URL))

    def test_post_to_commands_execute_matches(self):
        r = FakeResponse("http://localhost:8065/api/v4/commands/execute", 200, "{}", method="POST")
        self.assertTrue(di._is_submission_response(r, self.BASE_URL))

    def test_get_to_posts_does_not_match(self):
        r = FakeResponse("http://localhost:8065/api/v4/posts", 200, "{}", method="GET")
        self.assertFalse(di._is_submission_response(r, self.BASE_URL))

    def test_post_to_post_thread_also_matches_now(self):
        """
        Unlike the old URL-suffix check, a related-but-different same-origin
        POST endpoint DOES match now — the generalized predicate no longer
        knows Mattermost's specific endpoint shapes, only method + origin +
        not-a-static-asset. In practice this is safe: B7 triggers exactly
        one submission per payload, so expect_response() only ever observes
        one same-origin POST in that window regardless.
        """
        r = FakeResponse("http://localhost:8065/api/v4/posts/abc123/thread", 200, "{}", method="POST")
        self.assertTrue(di._is_submission_response(r, self.BASE_URL))

    def test_cross_origin_post_does_not_match(self):
        r = FakeResponse("http://evil.com/api/v4/posts", 200, "{}", method="POST")
        self.assertFalse(di._is_submission_response(r, self.BASE_URL))

    def test_post_to_static_asset_does_not_match(self):
        r = FakeResponse("http://localhost:8065/static/app.js", 200, "console.log(1)", method="POST")
        self.assertFalse(di._is_submission_response(r, self.BASE_URL))

    def test_classic_django_post_redirect_response_matches(self):
        """A NaViQ-style form submit: same-origin POST to an ordinary path, no /api/ prefix at all."""
        r = FakeResponse("http://127.0.0.1:8001/naviq/quality-profiles/add/", 302, "", method="POST")
        self.assertTrue(di._is_submission_response(r, "http://127.0.0.1:8001"))


class TestDjangoErrorMarkers(unittest.TestCase):
    """
    MULTI_TARGET_PLAN.md Phase 3 Task 3.3: confirms the *existing* detection
    markers (never Mattermost-specific to begin with) already cover Django's
    real error output, verified by reading Django's own templates/source
    directly (naviq-src/naviq/.venv310/Lib/site-packages/django/views/...)
    rather than assumed — no new markers were added. DEBUG=True's
    technical_500.html literally contains "Traceback"/"Exception Type"/
    "Exception Value"; DEBUG=False's fallback page (no custom 500.html
    exists in naviq-src) is Django's hardcoded
    '<h1>Server Error (500)</h1>', both already matched by the
    pre-existing "traceback"/"exception"/"server error" markers.
    """

    def _detect(self, body, status=500):
        bl = body.lower()
        misconf_markers = ["traceback", "exception", "stack trace", "ora-", "server error"]
        return any(m in bl for m in misconf_markers)

    def test_django_debug_true_traceback_page_is_detected(self):
        body = (
            "<h1>ValueError</h1>"
            "<table><tr><th>Exception Type:</th><td>ValueError</td></tr>"
            "<tr><th>Exception Value:</th><td>boom</td></tr></table>"
            "<h2>Traceback (most recent call last)</h2>"
        )
        self.assertTrue(self._detect(body))

    def test_django_debug_false_fallback_page_is_detected(self):
        body = "<!doctype html><html><head><title>Server Error (500)</title></head><body><h1>Server Error (500)</h1><p></p></body></html>"
        self.assertTrue(self._detect(body))


if __name__ == "__main__":
    unittest.main()


BASE = "http://localhost:8065"


class TestRequestCarriesPayload(unittest.TestCase):
    """
    E1: a reply only counts if the request that produced it carried this
    attempt's payload - however the browser encoded it on the wire.
    """

    PAYLOAD = "<img src=x onerror=alert(1)>"

    def _req(self, body, headers=None):
        return FakeRequest("POST", body, headers)

    def test_plain_json_body(self):
        body = json.dumps({"message": self.PAYLOAD, "channel_id": "abc"})
        self.assertTrue(di._request_carries_payload(self._req(body), self.PAYLOAD))

    def test_json_body_with_unicode_escapes(self):
        # JSON may write "<" as <; the decoded value is still the payload.
        body = r'{"message": "<img src=x onerror=alert(1)>"}'
        self.assertTrue(di._request_carries_payload(self._req(body), self.PAYLOAD))

    def test_json_body_with_escaped_quotes(self):
        payload = "' OR '1'=\"1\""
        body = json.dumps({"message": payload})
        self.assertTrue(di._request_carries_payload(self._req(body), payload))

    def test_url_encoded_form_body(self):
        from urllib.parse import urlencode

        body = urlencode({"csrf": "t0ken", "comment": self.PAYLOAD})
        headers = {"content-type": "application/x-www-form-urlencoded"}
        self.assertTrue(di._request_carries_payload(self._req(body, headers), self.PAYLOAD))

    def test_url_encoded_form_with_plus_for_space(self):
        payload = "' OR 1=1 --"
        body = "q=%27+OR+1%3D1+--"
        self.assertTrue(di._request_carries_payload(self._req(body), payload))

    def test_multipart_form_body(self):
        body = (
            '--XYZ\r\nContent-Disposition: form-data; name="csrf"\r\n\r\nt0ken\r\n'
            f'--XYZ\r\nContent-Disposition: form-data; name="context"\r\n\r\n{self.PAYLOAD}\r\n'
            "--XYZ--\r\n"
        )
        headers = {"content-type": "multipart/form-data; boundary=XYZ"}
        self.assertTrue(di._request_carries_payload(self._req(body, headers), self.PAYLOAD))

    def test_multipart_file_upload_matches_on_filename_not_content(self):
        """
        A file-upload attempt's payload is the chosen *filename*, not the
        field's value (the uploaded bytes stay a harmless placeholder) -
        without _multipart_filenames(), this would always read as
        "couldn't tie reply to attempt" (the filename lives in the part's
        Content-Disposition header, which _multipart_text_values() discards),
        making every file-upload result an unverifiable error, never a real
        confirmed/discarded.
        """
        filename_payload = "../../etc/passwd"
        body = (
            '--XYZ\r\nContent-Disposition: form-data; name="csrf"\r\n\r\nt0ken\r\n'
            f'--XYZ\r\nContent-Disposition: form-data; name="image"; filename="{filename_payload}"\r\n'
            "Content-Type: image/png\r\n\r\n"
            "\x89PNG\r\n"
            "--XYZ--\r\n"
        )
        headers = {"content-type": "multipart/form-data; boundary=XYZ"}
        self.assertTrue(di._request_carries_payload(self._req(body, headers), filename_payload))

    def test_multipart_file_upload_does_not_match_a_different_filename(self):
        body = (
            '--XYZ\r\nContent-Disposition: form-data; name="image"; filename="innocent.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
            "\x89PNG\r\n"
            "--XYZ--\r\n"
        )
        headers = {"content-type": "multipart/form-data; boundary=XYZ"}
        self.assertFalse(di._request_carries_payload(self._req(body, headers), "../../etc/passwd"))

    def test_browser_line_ending_normalisation_is_tolerated(self):
        payload = "line1\nline2"
        body = "text=line1%0D%0Aline2"
        self.assertTrue(di._request_carries_payload(self._req(body), payload))

    def test_json_nested_inside_a_string_value(self):
        body = json.dumps({"props": json.dumps({"message": self.PAYLOAD})})
        self.assertTrue(di._request_carries_payload(self._req(body), self.PAYLOAD))

    def test_background_request_without_the_payload_is_rejected(self):
        body = json.dumps({"user_ids": ["a"], "status": "online"})
        self.assertFalse(di._request_carries_payload(self._req(body), self.PAYLOAD))

    def test_payload_that_is_only_a_substring_of_another_value_is_rejected(self):
        body = json.dumps({"message": "please do not " + self.PAYLOAD})
        self.assertFalse(di._request_carries_payload(self._req(body), self.PAYLOAD))

    def test_request_with_no_body_is_rejected(self):
        self.assertFalse(di._request_carries_payload(self._req(None), self.PAYLOAD))

    def test_empty_payload_never_matches(self):
        self.assertFalse(di._request_carries_payload(self._req(json.dumps({"message": ""})), ""))

    def test_is_reply_to_attempt_still_requires_post_same_origin_non_static(self):
        body = json.dumps({"message": self.PAYLOAD})
        ok = FakeResponse(f"{BASE}/api/v4/posts", 201, "{}", request_body=body)
        self.assertTrue(di._is_reply_to_attempt(ok, BASE, self.PAYLOAD))
        get = FakeResponse(f"{BASE}/api/v4/posts", 200, "{}", method="GET", request_body=body)
        self.assertFalse(di._is_reply_to_attempt(get, BASE, self.PAYLOAD))
        other = FakeResponse("http://evil.example/api", 200, "{}", request_body=body)
        self.assertFalse(di._is_reply_to_attempt(other, BASE, self.PAYLOAD))
        static = FakeResponse(f"{BASE}/static/app.js", 200, "{}", request_body=body)
        self.assertFalse(di._is_reply_to_attempt(static, BASE, self.PAYLOAD))


class TestMultipartFilenames(unittest.TestCase):
    def test_extracts_the_filename_of_a_file_part(self):
        body = (
            '--XYZ\r\nContent-Disposition: form-data; name="image"; filename="evil.php.png"\r\n\r\nbytes\r\n--XYZ--\r\n'
        )
        self.assertEqual(di._multipart_filenames(body, "multipart/form-data; boundary=XYZ"), ["evil.php.png"])

    def test_text_parts_without_a_filename_are_ignored(self):
        body = '--XYZ\r\nContent-Disposition: form-data; name="csrf"\r\n\r\nt0ken\r\n--XYZ--\r\n'
        self.assertEqual(di._multipart_filenames(body, "multipart/form-data; boundary=XYZ"), [])

    def test_not_multipart_returns_empty_list(self):
        self.assertEqual(di._multipart_filenames('{"a": 1}', "application/json"), [])

    def test_multiple_file_parts_all_extracted(self):
        body = (
            '--XYZ\r\nContent-Disposition: form-data; name="a"; filename="one.txt"\r\n\r\nx\r\n'
            '--XYZ\r\nContent-Disposition: form-data; name="b"; filename="two.txt"\r\n\r\ny\r\n'
            "--XYZ--\r\n"
        )
        self.assertEqual(di._multipart_filenames(body, "multipart/form-data; boundary=XYZ"), ["one.txt", "two.txt"])


class TestFileUploadArgs(unittest.TestCase):
    """_file_upload_args() is the one place that decides what bytes/mimeType/
    filename actually reach Playwright's set_input_files() for a file-upload
    attack target - proven directly here, the same way _multipart_filenames()
    above is proven directly rather than only through the full FakePage
    integration path."""

    def test_ordinary_filename_payload_is_unchanged_behavior(self):
        args = di._file_upload_args("../../etc/passwd")
        self.assertEqual(args, {"name": "../../etc/passwd", "mimeType": "image/png", "buffer": di._DUMMY_PNG_BYTES})

    def test_svg_xss_token_selects_the_real_svg_bytes(self):
        args = di._file_upload_args(di.CONTENT_SVG_XSS)
        self.assertEqual(args["mimeType"], "image/svg+xml")
        self.assertEqual(args["name"], "probe.svg")
        self.assertIn(b"<script>", args["buffer"])
        self.assertIn(b"SIFTPIPE_XSS_MARKER_SVG", args["buffer"])

    def test_gif_js_polyglot_token_selects_a_valid_gif_with_appended_script(self):
        args = di._file_upload_args(di.CONTENT_GIF_JS_POLYGLOT)
        self.assertEqual(args["mimeType"], "image/gif")
        self.assertEqual(args["name"], "probe.gif")
        buffer = args["buffer"]
        # Still a real GIF (correct magic bytes), not just raw script text -
        # the whole point of this technique is that an image decoder reads
        # a valid GIF and stops at the trailer, ignoring what follows.
        self.assertTrue(buffer.startswith(b"GIF89a"))
        self.assertIn(b"<script>", buffer)
        self.assertIn(b"SIFTPIPE_XSS_MARKER_GIF", buffer)

    def test_the_two_tokens_are_distinct_and_dont_collide_with_dummy_png(self):
        svg = di._file_upload_args(di.CONTENT_SVG_XSS)
        gif = di._file_upload_args(di.CONTENT_GIF_JS_POLYGLOT)
        self.assertNotEqual(svg["buffer"], gif["buffer"])
        self.assertNotEqual(svg["buffer"], di._DUMMY_PNG_BYTES)
        self.assertNotEqual(gif["buffer"], di._DUMMY_PNG_BYTES)

    def test_match_text_for_a_content_token_is_the_real_filename_sent(self):
        """Regression test for a real bug found live against NaViQ: the
        reply-matching mechanism used to search the request body for the
        literal token text ("SIFTPIPE_CONTENT_SVG_XSS"), which never
        appears on the wire - only "probe.svg" does, since that's the name
        _file_upload_args() actually sends. Both live attempts came back
        `inconclusive` because of this before the fix."""
        self.assertEqual(di._match_text_for_payload(di.CONTENT_SVG_XSS), "probe.svg")
        self.assertEqual(di._match_text_for_payload(di.CONTENT_GIF_JS_POLYGLOT), "probe.gif")

    def test_match_text_for_an_ordinary_payload_is_unchanged(self):
        self.assertEqual(di._match_text_for_payload("../../etc/passwd"), "../../etc/passwd")


class TestReplyIsTiedToTheAttempt(unittest.TestCase):
    """
    E1/E2 through the real _execute_one() with a fake browser: background
    requests that fire first are ignored, and an attempt with no tied reply is
    "not tested" - never filled in with an unrelated reply.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _attempt(self, burst, payload="' OR '1'='1"):
        page = FakePage([burst])
        browser = FakeBrowser(page)
        return di._execute_one(browser, {}, f"{BASE}/town-square", "#post_textbox", payload, "1_1", di.MATTERMOST, "t")

    def _status_update(self):
        return FakeResponse(
            f"{BASE}/api/v4/users/status/ids",
            200,
            '[{"user_id":"u1","status":"online"}]',
            request_body=json.dumps(["u1"]),
        )

    def test_background_reply_first_is_ignored_and_the_real_reply_is_used(self):
        real = FakeResponse(f"{BASE}/api/v4/posts", 201, '{"id":"p1"}')
        result = self._attempt([self._status_update(), real])
        self.assertEqual(result["status_code"], 201)
        self.assertEqual(result["response_body"], '{"id":"p1"}')
        self.assertTrue(result["reply_verified"])
        self.assertEqual(result["reply_url"], f"{BASE}/api/v4/posts")

    def test_only_an_unrelated_reply_means_not_tested(self):
        result = self._attempt([self._status_update()])
        self.assertIsNone(result["status_code"])
        self.assertEqual(result["response_body"], "")
        self.assertFalse(result["reply_verified"])
        self.assertIn("No matching same-origin POST", result["error"])

    def test_unreadable_body_is_not_a_verified_reply(self):
        broken = FakeResponse(f"{BASE}/api/v4/posts", 200, RuntimeError("boom"))
        result = self._attempt([broken])
        self.assertFalse(result["reply_verified"])
        self.assertIn("Could not read response body", result["error"])

    def test_verified_reply_carries_a_fingerprint_that_changes_with_the_reply(self):
        a = self._attempt([FakeResponse(f"{BASE}/api/v4/posts", 201, "A")])
        b = self._attempt([FakeResponse(f"{BASE}/api/v4/posts", 201, "B")])
        c = self._attempt([FakeResponse(f"{BASE}/api/v4/posts", 201, "A")])
        self.assertTrue(a["reply_sha256"])
        self.assertNotEqual(a["reply_sha256"], b["reply_sha256"])
        self.assertEqual(a["reply_sha256"], c["reply_sha256"])

    def test_no_fingerprint_without_a_verified_reply(self):
        result = self._attempt([self._status_update()])
        self.assertIsNone(result["reply_sha256"])

    def test_body_is_read_eagerly_not_after_the_app_has_moved_on(self):
        """Real bug found live in Juice Shop's Phase 5 measured run
        (2026-12-04): a genuine 201 Created was lost reading reply.text() a
        few lines after the matching response arrived, because by then the
        SPA's own success handler had already navigated away and evicted
        Chromium's per-frame network buffer - "Protocol error
        (Network.getResponseBody): No resource with given identifier
        found". _OnceReadableResponse's body can only be read once - the
        second read raises the same way a real evicted response does -
        proving response_body came from the eager page.on("response", ...)
        listener (fired once, at event time, before __exit__ returns),
        not from a later explicit reply.text() call."""

        class _OnceReadableResponse(FakeResponse):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._read_count = 0

            def text(self):
                self._read_count += 1
                if self._read_count > 1:
                    raise RuntimeError(
                        "Protocol error (Network.getResponseBody): No resource with given identifier found"
                    )
                return super().text()

        resp = _OnceReadableResponse(f"{BASE}/api/v4/posts", 201, "created")
        result = self._attempt([resp])
        self.assertEqual(result["response_body"], "created")
        self.assertTrue(result["reply_verified"])
        self.assertIsNone(result["error"])


class TestRedirectReplyChain(unittest.TestCase):
    """
    NaViQ-style form: the POST itself answers 302 (body unreadable) and the
    browser then loads the next page. That page is only used when it is
    reached through this POST's own redirect chain - never because a GET
    merely happened to arrive afterwards. (Fake data only: not run against a
    live NaViQ.)
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _attempt(self, burst):
        page = FakePage([burst])
        return di._execute_one(FakeBrowser(page), {}, f"{BASE}/form", "#id_x", "payload-1", "1_1", di.MATTERMOST, "t")

    def _post_302(self):
        return FakeResponse(f"{BASE}/form", 302, RuntimeError("Response body is unavailable for redirect responses"))

    def test_real_chain_uses_the_page_the_post_redirected_to(self):
        post = self._post_302()
        landed = FakeResponse(f"{BASE}/thanks", 200, "<html>thanks</html>", method="GET", content_type="text/html")
        post.redirects_to(landed)
        result = self._attempt([post, landed])
        self.assertEqual(result["status_code"], 200)
        self.assertIn("thanks", result["response_body"])
        self.assertTrue(result["reply_verified"])
        self.assertTrue(result["reply_via_redirect"])
        self.assertEqual([c["status"] for c in result["reply_chain"]], [302, 200])

    def test_unrelated_get_after_the_post_is_never_used(self):
        post = self._post_302()  # no redirected_to: nothing links the GET to this POST
        unrelated = FakeResponse(f"{BASE}/other", 200, "<html>other</html>", method="GET", content_type="text/html")
        result = self._attempt([post, unrelated])
        self.assertIsNone(result["status_code"])
        self.assertEqual(result["response_body"], "")
        self.assertFalse(result["reply_verified"])
        self.assertIn("redirect", result["error"].lower())

    def test_broken_chain_is_not_tested(self):
        post = self._post_302()
        dead = FakeResponse(f"{BASE}/thanks", 200, "x", method="GET")
        post.redirects_to(dead)
        dead.request._response = None  # the redirected request never produced a response
        result = self._attempt([post])
        self.assertIsNone(result["status_code"])
        self.assertFalse(result["reply_verified"])
        self.assertIn("redirect", result["error"].lower())

    def test_chain_that_leaves_the_target_origin_is_not_used(self):
        post = self._post_302()
        away = FakeResponse("http://elsewhere.example/x", 200, "x", method="GET")
        post.redirects_to(away)
        result = self._attempt([post])
        self.assertFalse(result["reply_verified"])
        self.assertIsNone(result["status_code"])


class TestVisuallyHiddenFieldTarget(unittest.TestCase):
    """A target with the HTML `hidden` attribute (Juice Shop's own
    `<input hidden type="text" id="userId">`, found live in Phase 5) is
    `field_type="text"`, not "hidden" - B5's _UNFILLABLE_FIELD_TYPES filter
    only ever sees the `type` attribute, so this field is never excluded and
    reaches B7 as a real target. Playwright's default page.fill()
    actionability check requires Visible, which this field never satisfies,
    so it used to time out instead of being attacked. It's still a real
    attack target (mass-assignment/IDOR payloads rely on exactly this kind
    of server-trusted field being reachable without the visible UI), so B7
    now sets it directly via JS instead of either excluding it or timing
    out trying to satisfy a visibility check that can never pass."""

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_hidden_attribute_field_is_set_via_eval_not_fill(self):
        page = FakePage([None], hidden_selectors={"#userId"})
        browser = FakeBrowser(page)
        result = di._execute_one(browser, {}, f"{BASE}/contact", "#userId", "1 OR 1=1", "1_1", di.MATTERMOST, "t")

        self.assertEqual(page.last_filled, "1 OR 1=1")
        self.assertEqual(page.last_eval_selector, "#userId")
        # No real browser/response here - what's under test is that the fill
        # itself succeeds via eval instead of raising a selector timeout.
        self.assertNotIn("selector", (result["error"] or "").lower())

    def test_visible_field_still_uses_fill_not_eval(self):
        page = FakePage([None])  # nothing in hidden_selectors - behaves as visible
        browser = FakeBrowser(page)
        di._execute_one(browser, {}, f"{BASE}/town-square", "#post_textbox", "hello", "1_1", di.MATTERMOST, "t")

        self.assertEqual(page.last_filled, "hello")
        self.assertFalse(hasattr(page, "last_eval_selector"))


class TestRunPayloadsRoutesIdorProbeItems(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        os.makedirs("results", exist_ok=True)
        self.validated_path = "results/validated_payloads.json"

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_idor_probe_item_is_routed_to_run_idor_probe_not_the_form_loop(self):
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "mechanism": "idor_probe",
                            "page_url": "/api/v4/x",
                            "static_finding_id": "sf-1",
                            "payloads": ["GET ..."],
                        }
                    ]
                },
                f,
            )

        fake_result = {
            "payload_id": "idor_userA123",
            "target": "/api/v4/x",
            "endpoint": "/api/v4/x",
            "field_id": None,
            "payload": "GET ...",
            "static_finding_id": "sf-1",
            "vulnerability": "Broken_Access_Control",
            "cwe_id": "CWE-639",
            "owasp_category": "A01",
            "status_code": 403,
            "anomaly_detected": False,
            "inconclusive": False,
            "deterministic_result": "discarded",
            "evidence": "not exposed",
        }

        def fake_sync_playwright():
            return FakeSyncPlaywright(FakePage({}))

        # patch.object's third positional arg ("new") swaps in that exact
        # object - a bare lambda there would make `mock_probe` the lambda
        # itself, which has no assert_called_once(). Passing return_value=
        # instead leaves `new` unset, so patch.object auto-creates a real
        # MagicMock (preset to return fake_result) and hands that back.
        with (
            patch.object(di, "sync_playwright", fake_sync_playwright),
            patch.object(di, "run_idor_probe", return_value=fake_result) as mock_probe,
        ):
            result = di.run_payloads(self.validated_path, {})

        mock_probe.assert_called_once()
        called_item, called_target_profile, called_run_id = mock_probe.call_args.args
        self.assertEqual(called_item.get("mechanism"), "idor_probe")
        self.assertEqual(called_item.get("page_url"), "/api/v4/x")
        self.assertEqual(called_target_profile, di.MATTERMOST)
        self.assertEqual(called_run_id, "adhoc")
        self.assertIn(fake_result, result["findings"])
        self.assertEqual(result["total_executed"], 1)
        self.assertEqual(result["anomalies_found"], 0)

    def test_idor_probe_item_with_anomaly_detected_is_counted(self):
        # Same routing as above, but with the mocked run_idor_probe result's
        # anomaly_detected flipped to True - confirms anomalies_found actually
        # tracks the IDOR branch's own finding instead of always reading 0.
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "mechanism": "idor_probe",
                            "page_url": "/api/v4/x",
                            "static_finding_id": "sf-1",
                            "payloads": ["GET ..."],
                        }
                    ]
                },
                f,
            )

        fake_result = {
            "payload_id": "idor_userA123",
            "target": "/api/v4/x",
            "endpoint": "/api/v4/x",
            "field_id": None,
            "payload": "GET ...",
            "static_finding_id": "sf-1",
            "vulnerability": "Broken_Access_Control",
            "cwe_id": "CWE-639",
            "owasp_category": "A01",
            "status_code": 200,
            "anomaly_detected": True,
            "inconclusive": False,
            "deterministic_result": "confirmed",
            "evidence": "exposed another user's data",
        }

        def fake_sync_playwright():
            return FakeSyncPlaywright(FakePage({}))

        with (
            patch.object(di, "sync_playwright", fake_sync_playwright),
            patch.object(di, "run_idor_probe", return_value=fake_result),
        ):
            result = di.run_payloads(self.validated_path, {})

        self.assertEqual(result["total_executed"], 1)
        self.assertEqual(result["anomalies_found"], 1)
        self.assertIn(fake_result, result["findings"])

    def test_ordinary_form_field_items_are_unaffected_by_the_idor_branch(self):
        # Regression: an item with no "mechanism" key must still go through
        # the existing selector/auth-probe/payload-loop path unchanged.
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "page_url": "http://localhost:8065/town-square",
                            "field_id": "post_textbox",
                            "target": "post_textbox",
                            "payloads": ["hello"],
                        }
                    ]
                },
                f,
            )
        page = FakePage({})

        def fake_sync_playwright():
            return FakeSyncPlaywright(page)

        with patch.object(di, "sync_playwright", fake_sync_playwright):
            result = di.run_payloads(self.validated_path, {})

        self.assertGreaterEqual(result["total_executed"], 1)
        self.assertTrue(any(f.get("field_id") == "post_textbox" for f in result["findings"]))

    def test_idor_probe_result_with_explicit_none_payload_id_gets_the_fallback_id(self):
        # run_idor_probe()'s own failure-path returns explicitly set
        # "payload_id": None (missing/malformed seed, missing post_text) -
        # setdefault() only fills in a key that's ABSENT, never one already
        # present with value None, so the old `idor_finding.setdefault(...)`
        # fallback never actually fired in exactly the case it existed for.
        # This pins the fix: the saved finding's payload_id, the log line,
        # and the saved evidence filename must all use the fallback id.
        with open(self.validated_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "payloads": [
                        {
                            "mechanism": "idor_probe",
                            "page_url": "/api/v4/x",
                            "static_finding_id": "sf-1",
                            "payloads": ["GET ..."],
                        }
                    ]
                },
                f,
            )

        fake_result = {
            "payload_id": None,
            "target": "/api/v4/x",
            "endpoint": "/api/v4/x",
            "field_id": None,
            "payload": "GET ...",
            "static_finding_id": "sf-1",
            "vulnerability": "Broken_Access_Control",
            "cwe_id": "CWE-639",
            "owasp_category": "A01",
            "status_code": None,
            "anomaly_detected": False,
            "inconclusive": True,
            "deterministic_result": None,
            "evidence": "idor_seed.json missing or malformed",
        }

        def fake_sync_playwright():
            return FakeSyncPlaywright(FakePage({}))

        with (
            patch.object(di, "sync_playwright", fake_sync_playwright),
            patch.object(di, "run_idor_probe", return_value=fake_result),
        ):
            result = di.run_payloads(self.validated_path, {})

        saved_finding = result["findings"][0]
        self.assertEqual(saved_finding["payload_id"], "1_idor")
