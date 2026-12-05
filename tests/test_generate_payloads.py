import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import blocks.generate_payloads as gp
from blocks.targets import idor_seed_path


class TestNormalizeText(unittest.TestCase):
    def test_lowercases_and_collapses_punctuation(self):
        self.assertEqual(gp.normalize_text("Post_Textbox! ID#42"), "post textbox id 42")


class TestBuildDynamicTargets(unittest.TestCase):
    def test_forms_are_expanded_into_one_target_per_field(self):
        attack_surface = {
            "forms": [
                {
                    "page": "home",
                    "action": "http://x/post",
                    "page_url": "http://x/home",
                    "fields": [
                        {"id": "post_textbox", "name": "unknown", "type": "textarea"},
                        {"id": None, "name": "search", "type": "text"},
                    ],
                }
            ],
            "inputs": [],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0]["field_id"], "post_textbox")
        self.assertEqual(targets[1]["field_name"], "search")
        self.assertTrue(all(t["type"] == "form_field" for t in targets))

    def test_hidden_fields_are_excluded(self):
        """
        Real bug found live during Phase 4 Task 4.2's verification against
        NaViQ (MULTI_TARGET_PLAN.md): a hidden csrfmiddlewaretoken/redirect
        field can never be usefully injected into (it never becomes
        "visible" for B7 to fill), and NaViQ's csrf-token-on-every-page
        pattern let these crowd out real fields almost entirely.
        """
        attack_surface = {
            "forms": [
                {
                    "page": "home",
                    "action": "http://x/contact/send/",
                    "page_url": "http://x/home",
                    "fields": [
                        {"id": None, "name": "csrfmiddlewaretoken", "type": "hidden"},
                        {"id": None, "name": "message", "type": "textarea"},
                    ],
                }
            ],
            "inputs": [],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["field_name"], "message")

    def test_radio_and_checkbox_fields_are_excluded_file_is_now_a_real_target(self):
        """
        "radio"/"checkbox" hit the same "not an <input>/<textarea>"
        Playwright error a <select> does, so they stay excluded. "file" used
        to be excluded too (fill() can't handle it - needs
        set_input_files()), but is now a real target: build_prompt()
        generates filename-shaped payloads for it (its own field_type ==
        "file" rule), and dynamic_injector.py's _execute_one() actually
        uploads one instead of calling fill().
        """
        attack_surface = {
            "forms": [
                {
                    "page": "tool",
                    "action": "http://x/navitools/doctor/",
                    "page_url": "http://x/tool",
                    "fields": [
                        {"id": "id_image", "name": "image", "type": "file"},
                        {"id": "opt_a", "name": "audience", "type": "radio"},
                        {"id": "opt_b", "name": "notify", "type": "checkbox"},
                        {"id": "id_context", "name": "context", "type": "textarea"},
                    ],
                }
            ],
            "inputs": [],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 2)
        self.assertEqual({t["field_name"] for t in targets}, {"context", "image"})

    def test_radio_group_does_not_produce_one_target_per_option(self):
        """
        Real gap found live 2026-09-06: NaViQ's audience-rewriter page has
        one radio *group* (shared field name "audience", 5 differently-id'd
        options) - extract_forms() captures all 5 as separate field
        entries, which previously became 5 near-duplicate, all-unfillable
        targets, filling B5's MAX_TARGETS=20 budget on their own and
        leaving 4 of 9 navitools tools with zero targets generated.
        """
        attack_surface = {
            "forms": [
                {
                    "page": "tool",
                    "action": "http://x/navitools/audience-rewriter/",
                    "page_url": "http://x/tool",
                    "fields": [
                        {"id": "nt-aud-executives", "name": "audience", "type": "radio"},
                        {"id": "nt-aud-general", "name": "audience", "type": "radio"},
                        {"id": "nt-aud-technical", "name": "audience", "type": "radio"},
                        {"id": "id_context", "name": "context", "type": "textarea"},
                    ],
                }
            ],
            "inputs": [],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["field_name"], "context")

    def test_form_with_only_hidden_fields_contributes_no_targets(self):
        attack_surface = {
            "forms": [
                {
                    "page": "every_page",
                    "action": "http://x/i18n/setlang/",
                    "page_url": "http://x/home",
                    "fields": [
                        {"id": None, "name": "csrfmiddlewaretoken", "type": "hidden"},
                        {"id": None, "name": "next", "type": "hidden"},
                    ],
                }
            ],
            "inputs": [],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(targets, [])

    def test_inputs_become_targets_when_no_forms(self):
        attack_surface = {
            "forms": [],
            "inputs": [{"id": "q", "name": "query", "type": "text", "page_url": "http://x/search"}],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["type"], "input")
        self.assertEqual(targets[0]["field_id"], "q")

    def test_unfillable_input_types_are_excluded_too_file_is_now_a_real_target(self):
        """
        Real gap found live 2026-09-06: attack_surface["inputs"] (the
        generic input:visible/textarea:visible DOM scan, separate from
        extract_forms()) never had the radio/checkbox exclusion applied at
        all - a field already excluded via "forms" still leaked back in
        through this separate loop for the exact same physical element on
        NaViQ's navitools tool pages. "file" is no longer excluded (see the
        "forms" version of this test above).
        """
        attack_surface = {
            "forms": [],
            "inputs": [
                {"id": "id_image", "name": "image", "type": "file", "page_url": "http://x/tool"},
                {"id": "q", "name": "query", "type": "text", "page_url": "http://x/search"},
            ],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 2)
        self.assertEqual({t["field_id"] for t in targets}, {"q", "id_image"})

    def test_endpoints_are_fallback_only_when_nothing_else_found(self):
        attack_surface = {"forms": [], "inputs": [], "endpoints": ["http://x/api/v4/posts"]}

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["type"], "endpoint")

    def test_endpoints_ignored_when_forms_or_inputs_present(self):
        attack_surface = {
            "forms": [],
            "inputs": [{"id": "q", "name": "query", "type": "text", "page_url": "http://x"}],
            "endpoints": ["http://x/api/v4/posts"],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["type"], "input")

    def test_no_target_profile_leaves_order_unchanged(self):
        """No target_profile (or one with no crawl_priority_paths, e.g.
        Mattermost's default) - existing behavior, unaffected."""
        attack_surface = {
            "forms": [
                {
                    "page": "a",
                    "action": "http://x/contact/send/",
                    "page_url": "http://x/a",
                    "fields": [{"id": None, "name": "email", "type": "text"}],
                },
                {
                    "page": "b",
                    "action": "http://x/navitools/doctor/",
                    "page_url": "http://x/b",
                    "fields": [{"id": None, "name": "file", "type": "text"}],
                },
            ],
            "inputs": [],
            "endpoints": [],
        }

        targets = gp.build_dynamic_targets(attack_surface)

        self.assertEqual(targets[0]["action"], "http://x/contact/send/")
        self.assertEqual(targets[1]["action"], "http://x/navitools/doctor/")

    def test_priority_paths_move_matching_targets_first(self):
        """
        Real gap found live 2026-09-06 against NaViQ: B4's crawl got a
        priority mechanism (TargetProfile.crawl_priority_paths) the same
        day, but this function still built targets in plain forms-list
        order - the 20-target cap (generate_payloads()) was exactly filled
        by earlier, more mundane forms before navitools' were ever reached,
        even though B4 now discovers them just fine.
        """
        attack_surface = {
            "forms": [
                {
                    "page": "a",
                    "action": "http://x/contact/send/",
                    "page_url": "http://x/a",
                    "fields": [{"id": None, "name": "email", "type": "text"}],
                },
                {
                    "page": "b",
                    "action": "http://x/account/settings/",
                    "page_url": "http://x/b",
                    "fields": [{"id": None, "name": "username", "type": "text"}],
                },
                {
                    "page": "c",
                    "action": "http://x/navitools/doctor/",
                    "page_url": "http://x/c",
                    "fields": [{"id": None, "name": "file", "type": "text"}],
                },
            ],
            "inputs": [],
            "endpoints": [],
        }
        target_profile = SimpleNamespace(crawl_priority_paths=("/navitools/",))

        targets = gp.build_dynamic_targets(attack_surface, target_profile)

        self.assertEqual(targets[0]["action"], "http://x/navitools/doctor/")
        # relative order preserved within the non-priority group
        self.assertEqual(targets[1]["action"], "http://x/contact/send/")
        self.assertEqual(targets[2]["action"], "http://x/account/settings/")


class TestFindRelatedStaticFindings(unittest.TestCase):
    def test_matches_by_shared_keyword(self):
        dynamic_target = {
            "field_id": "post_textbox",
            "field_name": None,
            "field_type": None,
            "page_url": "http://localhost:8065/town-square",
            "action": None,
        }
        static_findings = [
            {"file": "handlers/post_textbox.go", "vulnerability": "Injection"},
            {"file": "unrelated/file.go", "vulnerability": "XSS"},
        ]

        matches = gp.find_related_static_findings(dynamic_target, static_findings)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["vulnerability"], "Injection")

    def test_no_static_findings_returns_empty(self):
        self.assertEqual(gp.find_related_static_findings({}, []), [])

    def test_findings_with_resolvable_taxonomy_are_ranked_first(self):
        """
        docs/readme-old.md's own SESSION 4 note flags this gap directly: relevance
        selection stayed pure keyword matching even after B9 got a real
        CWE/OWASP taxonomy engine (blocks/taxonomy.py) - infer_taxonomy() was
        only ever called *after* selection, on whatever keyword matching
        already picked, never used to influence which match comes first.
        Both findings below keyword-match on "login"; only the second has a
        taxonomy infer_taxonomy() can actually resolve (an explicit cwe_id) -
        it should be ranked ahead of the free-text-only match, not stay
        second just because it appears second in static_findings.
        """
        dynamic_target = {
            "field_id": "login",
            "field_name": None,
            "field_type": None,
            "page_url": "http://x/login",
            "action": None,
        }
        static_findings = [
            {"file": "login/handler.go", "vulnerability": "Something Unrecognized"},
            {"file": "login/auth.go", "vulnerability": "Broken Authentication", "cwe_id": "CWE-287"},
        ]

        matches = gp.find_related_static_findings(dynamic_target, static_findings)

        self.assertEqual(len(matches), 2)
        self.assertEqual(matches[0].get("cwe_id"), "CWE-287")

    def test_a_structurally_common_path_segment_does_not_drive_a_match(self):
        """
        Real bug found live reviewing B6 candidates against a Mattermost run:
        nearly every static finding lives under server/channels/... (that's
        just where Mattermost's code is), and nearly every page URL is
        .../channels/<name> - so the single shared word "channels" alone made
        almost every dynamic target "match" the one real CWE-639 finding at
        post.go, regardless of what the field actually was (a chat textbox
        here, but the same applied to chart contexts, account settings
        fields, ...), copying its CWE tag onto completely unrelated
        candidates. A keyword this common across the corpus (appearing in
        more than half of all findings) must not be treated as specific
        enough to drive a match on its own - see
        _keyword_document_frequency().
        """
        dynamic_target = {
            "field_id": "chat_textbox",
            "field_name": None,
            "field_type": None,
            "page_url": "http://localhost:8065/town-square/channels/general",
            "action": None,
        }
        static_findings = [
            {"file": "server/channels/api4/post.go", "vulnerability": "IDOR", "cwe_id": "CWE-639"},
            {"file": "server/channels/app/user.go", "vulnerability": "Unrelated A"},
            {"file": "server/channels/app/team.go", "vulnerability": "Unrelated B"},
            {"file": "server/channels/store/sqlstore/x.go", "vulnerability": "Unrelated C"},
        ]

        matches = gp.find_related_static_findings(dynamic_target, static_findings)

        self.assertEqual(matches, [])

    def test_a_genuinely_specific_keyword_still_matches_in_a_large_corpus(self):
        """Companion to the test above: the document-frequency filter must only
        suppress keywords common across most of the corpus, not matching in
        general - a keyword naming the one finding it actually relates to
        should still work even when the corpus is large."""
        dynamic_target = {
            "field_id": "post_textbox",
            "field_name": None,
            "field_type": None,
            "page_url": "http://localhost:8065/town-square/channels/general",
            "action": None,
        }
        static_findings = [
            {"file": "server/channels/api4/post.go", "vulnerability": "IDOR", "cwe_id": "CWE-639"},
            {"file": "server/channels/app/user.go", "vulnerability": "Unrelated A"},
            {"file": "server/channels/app/team.go", "vulnerability": "Unrelated B"},
            {"file": "server/channels/store/sqlstore/x.go", "vulnerability": "Unrelated C"},
        ]

        matches = gp.find_related_static_findings(dynamic_target, static_findings)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["vulnerability"], "IDOR")

    def test_a_layout_field_recurring_across_pages_does_not_drive_a_match(self):
        """
        Second layer of the same live CWE-639 bug: after the static-side
        frequency filter, every Mattermost channel's compose box was still
        tagged CWE-639. Its field id "post_textbox" yields "post", which is
        rare among the static findings (only post.go has it) - but the box
        itself is page-layout, present on every channel page. A field id that
        recurs across many distinct pages says nothing about the page it's on,
        so its tokens must not drive a match - see _recurring_field_ids().
        """
        dynamic_target = {
            "field_id": "post_textbox",
            "field_name": None,
            "field_type": "textarea",
            "page_url": "http://localhost:8065/team/channels/town-square",
            "action": "http://localhost:8065/team/channels/town-square",
        }
        static_findings = [
            {"file": "server/channels/api4/post.go", "vulnerability": "IDOR", "cwe_id": "CWE-639"},
            {"file": "server/channels/app/user.go", "vulnerability": "Unrelated A"},
            {"file": "server/channels/app/team.go", "vulnerability": "Unrelated B"},
            {"file": "server/channels/store/sqlstore/x.go", "vulnerability": "Unrelated C"},
        ]

        matches = gp.find_related_static_findings(dynamic_target, static_findings, recurring_field_ids={"post_textbox"})

        # ("team" in the URL may still legitimately match team.go - only the
        # field-id-driven post.go link is the bug.)
        self.assertNotIn("CWE-639", [m.get("cwe_id") for m in matches])

    def test_a_recurring_field_can_still_match_through_its_page_url(self):
        """Only the field's own id/name tokens are discounted - the page it sits
        on is still specific, so a URL keyword can still relate it."""
        dynamic_target = {
            "field_id": "post_textbox",
            "field_name": None,
            "field_type": "textarea",
            "page_url": "http://x/billing/invoice",
            "action": None,
        }
        static_findings = [
            {"file": "server/channels/api4/post.go", "vulnerability": "IDOR"},
            {"file": "server/billing/invoice.go", "vulnerability": "Injection"},
        ]

        matches = gp.find_related_static_findings(dynamic_target, static_findings, recurring_field_ids={"post_textbox"})

        self.assertEqual([m["vulnerability"] for m in matches], ["Injection"])

    def test_keywords_match_whole_words_not_substrings(self):
        """Substring matching let "post" match "postgres" - a different word
        that merely starts with the same letters."""
        dynamic_target = {
            "field_id": "post",
            "field_name": None,
            "field_type": None,
            "page_url": "http://x/compose",
            "action": None,
        }
        static_findings = [{"file": "store/postgres_store.go", "vulnerability": "Injection"}]

        self.assertEqual(gp.find_related_static_findings(dynamic_target, static_findings), [])

    def test_url_scheme_and_host_do_not_drive_a_match(self):
        """
        Third layer, found live on NaViQ: "http" is in every page URL, and the
        open-redirect finding's description says "HTTP_REFERER" - so every
        field on every page (account settings' first name included) was tagged
        CWE-601. The scheme, host and port say nothing about which page a
        field is on, so they never become keywords.
        """
        dynamic_target = {
            "field_id": "id_first_name",
            "field_name": "first_name",
            "field_type": "text",
            "page_url": "http://127.0.0.1:8001/account/settings/",
            "action": "http://127.0.0.1:8001/account/settings/",
        }
        static_findings = [
            {"file": "contact/views.py", "vulnerability": "Open Redirect via Unvalidated HTTP_REFERER"},
            {"file": "app/a.py", "vulnerability": "Unrelated A"},
            {"file": "app/b.py", "vulnerability": "Unrelated B"},
            {"file": "app/c.py", "vulnerability": "Unrelated C"},
        ]

        self.assertEqual(gp.find_related_static_findings(dynamic_target, static_findings), [])

    def test_a_relative_form_action_still_matches(self):
        """The path of a URL is kept - a contact form posting to /contact/send/
        is genuinely related to contact/views.py."""
        dynamic_target = {
            "field_id": "unknown",
            "field_name": "email",
            "field_type": None,
            "page_url": "http://127.0.0.1:8001/navitools/history/",
            "action": "/contact/send/",
        }
        static_findings = [
            {"file": "contact/views.py", "vulnerability": "Open Redirect"},
            {"file": "app/a.py", "vulnerability": "Unrelated A"},
            {"file": "app/b.py", "vulnerability": "Unrelated B"},
        ]

        matches = gp.find_related_static_findings(dynamic_target, static_findings)

        self.assertEqual([m["file"] for m in matches], ["contact/views.py"])

    def test_a_keyword_common_across_crawled_pages_does_not_drive_a_match(self):
        """
        Same live NaViQ run: "navitools" is in most crawled URLs (every tool
        page), and in exactly as many static findings as the static-side cutoff
        allows - so every tool page was tagged with navitools/views.py's
        CWE-639. A keyword common across the crawled targets is as uninformative
        as one common across the findings - see _generic_target_keywords().
        """
        dynamic_target = {
            "field_id": "id_context",
            "field_name": "context",
            "field_type": "textarea",
            "page_url": "http://127.0.0.1:8001/navitools/doctor/",
            "action": "http://127.0.0.1:8001/navitools/doctor/",
        }
        static_findings = [
            {"file": "navitools/views.py", "vulnerability": "IDOR", "cwe_id": "CWE-639"},
            {"file": "app/a.py", "vulnerability": "Unrelated A"},
            {"file": "app/b.py", "vulnerability": "Unrelated B"},
        ]

        matches = gp.find_related_static_findings(
            dynamic_target, static_findings, generic_target_keywords={"navitools"}
        )

        self.assertEqual(matches, [])


class TestUrlKeywordText(unittest.TestCase):
    def test_absolute_url_keeps_only_path_and_query(self):
        self.assertEqual(
            gp._url_keyword_text("http://127.0.0.1:8001/account/settings/?tab=1"), "/account/settings/?tab=1"
        )

    def test_relative_url_is_unchanged(self):
        self.assertEqual(gp._url_keyword_text("/contact/send/"), "/contact/send/")

    def test_non_url_value_is_unchanged(self):
        self.assertEqual(gp._url_keyword_text("unknown"), "unknown")


class TestGenericTargetKeywords(unittest.TestCase):
    @staticmethod
    def _target(page_url, field_id="f"):
        return {"field_id": field_id, "field_name": None, "field_type": None, "page_url": page_url, "action": None}

    def test_keyword_in_more_than_half_the_targets_is_generic(self):
        targets = [self._target(f"http://x/navitools/{t}/") for t in ("a", "b", "c")]
        targets.append(self._target("http://x/account/settings/"))
        targets.append(self._target("http://x/blog/"))

        generic = gp._generic_target_keywords(targets)

        self.assertIn("navitools", generic)
        self.assertNotIn("account", generic)

    def test_small_target_sets_use_a_floor_of_two(self):
        """Same floor as the static side: with 2 targets, "more than half" would
        make every shared word generic - that's a coincidence of a tiny sample,
        not a structural pattern."""
        targets = [self._target("http://x/navitools/a/"), self._target("http://x/navitools/b/")]
        self.assertEqual(gp._generic_target_keywords(targets), set())


class TestRecurringFieldIds(unittest.TestCase):
    @staticmethod
    def _target(field_id, page_url):
        return {"field_id": field_id, "page_url": page_url}

    def test_field_on_enough_distinct_pages_is_recurring(self):
        targets = [self._target("post_textbox", f"http://x/channels/{c}") for c in ("a", "b", "c")]
        self.assertEqual(gp._recurring_field_ids(targets), {"post_textbox"})

    def test_field_on_too_few_pages_is_not_recurring(self):
        targets = [self._target("post_textbox", f"http://x/channels/{c}") for c in ("a", "b")]
        self.assertEqual(gp._recurring_field_ids(targets), set())

    def test_same_page_counts_once(self):
        """Repeats on one page (a form field also caught by the generic input
        scan) are one page, not several."""
        targets = [self._target("q", "http://x/search")] * 3
        self.assertEqual(gp._recurring_field_ids(targets), set())

    def test_targets_without_a_field_id_are_ignored(self):
        targets = [self._target(None, f"http://x/{p}") for p in ("a", "b", "c")]
        self.assertEqual(gp._recurring_field_ids(targets), set())


class TestBuildPrompt(unittest.TestCase):
    """
    build_prompt()'s "Rules:" section always asked for the same fixed five
    attack types, whatever the field actually was - noted live but never
    fixed in session #2. Now, when infer_taxonomy() resolves a real weakness
    from the related finding, the prompt gives the model that weakness's own
    definition (taxonomy.py's CWE_CATALOG description, or the OWASP category
    name) and asks it to reason out which attack technique(s) actually test
    it - no hardcoded per-CWE guidance sentence to maintain, and it still
    works for a CWE outside the curated catalog by naming the id and letting
    the model use its own knowledge. An unresolvable match or no match at all
    keeps the original generic checklist, so coverage never narrows on a guess.
    """

    _target = {
        "target": "form field 'x' on page 'p'",
        "page_url": "http://x/p",
        "field_id": "x",
        "field_type": "text",
    }

    def test_no_related_findings_uses_the_generic_line(self):
        prompt = gp.build_prompt(self._target, [], [])
        self.assertIn("- Cover: XSS, SQLi, command injection, path traversal, auth bypass.", prompt)

    def test_an_unresolvable_related_finding_uses_the_generic_line(self):
        """A finding infer_taxonomy() can't place at all (no cwe_id, no
        owasp_category, free text outside LABEL_TO_CWE) must not narrow
        coverage on nothing."""
        findings = [{"file": "x.go", "vulnerability": "Something Unrecognized"}]
        prompt = gp.build_prompt(self._target, findings, findings)
        self.assertIn("- Cover: XSS, SQLi, command injection, path traversal, auth bypass.", prompt)

    def test_a_sqli_finding_includes_its_real_weakness_definition(self):
        findings = [{"file": "x.go", "vulnerability": "Injection", "cwe_id": "CWE-89"}]
        prompt = gp.build_prompt(self._target, findings, findings)
        self.assertNotIn("- Cover: XSS, SQLi, command injection, path traversal, auth bypass.", prompt)
        # The real MITRE description text (taxonomy.py's CWE_CATALOG), not a
        # canned guidance sentence written per-CWE in this file.
        self.assertIn("SQL command", prompt)
        self.assertIn("decide", prompt.lower())

    def test_an_idor_finding_includes_its_real_weakness_definition(self):
        """The case this change was made for: a field tied to one of the
        still-untested Mattermost CWE-639 findings should get the real IDOR
        weakness definition and be asked to reason from it, rather than
        getting four unrelated attack types diluting the 5-slot budget."""
        findings = [{"file": "post.go", "vulnerability": "IDOR", "cwe_id": "CWE-639"}]
        prompt = gp.build_prompt(self._target, findings, findings)
        self.assertNotIn("- Cover: XSS, SQLi, command injection, path traversal, auth bypass.", prompt)
        self.assertIn("modifying the key value", prompt)

    def test_an_owasp_only_match_still_gets_reasoning_context(self):
        """infer_taxonomy() can resolve an owasp_category with no cwe_id at
        all (a finding carrying only a category field) - that's still a
        real, if coarser, signal and should get reasoning context too."""
        findings = [{"file": "x.go", "vulnerability": "Something Unrecognized", "owasp_category": "A01"}]
        prompt = gp.build_prompt(self._target, findings, findings)
        self.assertNotIn("- Cover: XSS, SQLi, command injection, path traversal, auth bypass.", prompt)
        self.assertIn("Broken Access Control", prompt)

    def test_a_cwe_outside_the_curated_catalog_still_gets_reasoning_context(self):
        """infer_taxonomy() resolving a cwe_id doesn't require cwe_info() to
        recognize it (CWE_CATALOG is a curated subset) - the id itself is
        still passed through rather than silently falling back to generic."""
        findings = [{"file": "x.go", "vulnerability": "Something Unrecognized", "cwe_id": "CWE-99999"}]
        prompt = gp.build_prompt(self._target, findings, findings)
        self.assertNotIn("- Cover: XSS, SQLi, command injection, path traversal, auth bypass.", prompt)
        self.assertIn("CWE-99999", prompt)

    def test_prompt_still_asks_for_exactly_five_payloads(self):
        prompt = gp.build_prompt(self._target, [], [])
        self.assertIn("- Exactly 5 short attack strings in the payloads array.", prompt)

    def test_a_file_field_gets_the_filename_shaped_rule(self):
        file_target = dict(self._target, field_type="file")
        prompt = gp.build_prompt(file_target, [], [])
        self.assertIn("FILE UPLOAD", prompt)
        self.assertIn("plausible filename", prompt)

    def test_a_file_field_still_gets_weakness_reasoning_when_a_finding_matches(self):
        # The filename-shaped rule is additive - a file field matched to a
        # real weakness (e.g. CWE-22 path traversal) should get both: the
        # real weakness definition to reason from, AND the filename-shape
        # constraint, not one instead of the other.
        file_target = dict(self._target, field_type="file")
        findings = [{"file": "x.go", "vulnerability": "Path Traversal", "cwe_id": "CWE-22"}]
        prompt = gp.build_prompt(file_target, findings, findings)
        self.assertIn("FILE UPLOAD", prompt)
        self.assertIn("restricted parent directory", prompt)  # CWE-22's real definition

    def test_a_non_file_field_does_not_get_the_filename_rule(self):
        prompt = gp.build_prompt(self._target, [], [])
        self.assertNotIn("FILE UPLOAD", prompt)

    def test_file_field_prompt_offers_the_two_content_attack_tokens(self):
        """The prompt's exact two token strings must be the same ones
        blocks/dynamic_injector.py actually recognizes (CONTENT_SVG_XSS /
        CONTENT_GIF_JS_POLYGLOT) - imported directly here, not re-typed, so
        a future rename of either breaks this test immediately instead of
        silently drifting (the same reasoning as the CWE-639 taxonomy gap
        an earlier completeness test caught)."""
        import blocks.dynamic_injector as di

        file_target = dict(self._target, field_type="file")
        prompt = gp.build_prompt(file_target, [], [])
        self.assertIn(di.CONTENT_SVG_XSS, prompt)
        self.assertIn(di.CONTENT_GIF_JS_POLYGLOT, prompt)

    def test_non_file_field_is_not_offered_the_content_attack_tokens(self):
        import blocks.dynamic_injector as di

        prompt = gp.build_prompt(self._target, [], [])
        self.assertNotIn(di.CONTENT_SVG_XSS, prompt)
        self.assertNotIn(di.CONTENT_GIF_JS_POLYGLOT, prompt)


class TestTryExtractPartialJson(unittest.TestCase):
    def test_recovers_payloads_array_from_truncated_json(self):
        truncated = '{"target": "x", "payloads": ["<script>alert(1)</script>", "\' OR 1=1'
        recovered = gp._try_extract_partial_json(truncated)
        self.assertIn("<script>alert(1)</script>", recovered)

    def test_returns_empty_list_when_nothing_recoverable(self):
        self.assertEqual(gp._try_extract_partial_json("not json at all"), [])


class TestGeneratePayloads(unittest.TestCase):
    """
    Isolated by chdir into a temp directory, same as every other block's
    tests (blocks/generate_payloads.py's B3/attack_surface/B5 paths are all
    target-scoped via result_path(), e.g. "results/mattermost_B3_static.json"
    — a plain "results/" string, not RESULTS_DIR-relative — so patching
    gp.RESULTS_DIR alone no longer isolates these reads/writes).
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        os.makedirs("results", exist_ok=True)

        attack_surface = {
            "forms": [],
            "inputs": [{"id": "q", "name": "query", "type": "text", "page_url": "http://x/search"}],
            "endpoints": [],
        }
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump(attack_surface, f)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_raises_without_attack_surface_file(self):
        Path("results/mattermost_attack_surface.json").unlink()
        with self.assertRaises(FileNotFoundError):
            gp.generate_payloads(client=object())

    @patch.object(gp, "ask_llm")
    def test_successful_llm_response_is_enriched_and_saved(self, mock_ask_llm):
        mock_ask_llm.return_value = {"payloads": ["<script>alert(1)</script>"], "rationale": "test"}

        output = gp.generate_payloads(client=object())

        self.assertEqual(output["generated_targets"], 1)
        item = output["payloads"][0]
        self.assertEqual(item["field_id"], "q")
        self.assertEqual(item["page_url"], "http://x/search")
        self.assertEqual(item["payloads"], ["<script>alert(1)</script>"])
        # Real bug found live in Juice Shop's Phase 5 measured run
        # (2026-12-04): field_type was never copied into the saved item, so
        # B7's _execute_one() always read field_type=None back from
        # validated_payloads.json and called page.fill() even on real file
        # inputs - "Input of type 'file' cannot be filled" - despite both
        # build_prompt() and _execute_one() already having their own
        # field_type == "file" branch.
        self.assertEqual(item["field_type"], "text")
        # No related static finding for this target (B3_static.json wasn't
        # written in this fixture) -> taxonomy fields default to None.
        self.assertIsNone(item["cwe_id"])

        saved = json.loads(Path("results/mattermost_B5_payloads.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, output)

    @patch.object(gp, "ask_llm")
    def test_a_finding_link_made_up_by_the_model_is_dropped(self, mock_ask_llm):
        mock_ask_llm.return_value = {"payloads": ["x"], "static_finding_id": "sf-made-up-by-the-model"}

        output = gp.generate_payloads(client=object())

        self.assertNotIn("static_finding_id", output["payloads"][0])

    @patch.object(gp, "ask_llm")
    def test_a_keyword_related_static_finding_is_not_turned_into_a_link(self, mock_ask_llm):
        with open("results/mattermost_B3_static.json", "w", encoding="utf-8") as f:
            json.dump(
                {"findings": [{"file": "query.go", "line": 3, "vulnerability": "Injection", "confidence": "high"}]}, f
            )
        mock_ask_llm.return_value = {"payloads": ["' OR 1=1 --"], "rationale": "test"}

        output = gp.generate_payloads(client=object())

        self.assertNotIn("static_finding_id", output["payloads"][0])

    @patch.object(gp, "ask_llm")
    def test_target_is_tagged_with_taxonomy_from_related_static_finding(self, mock_ask_llm):
        with open("results/mattermost_B3_static.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "findings": [
                        {
                            "file": "query.go",
                            "vulnerability": "Injection",
                            "confidence": "high",
                            "evidence": "raw SQL built from request.query",
                        },
                    ]
                },
                f,
            )

        mock_ask_llm.return_value = {"payloads": ["' OR 1=1 --"], "rationale": "test"}

        output = gp.generate_payloads(client=object())

        item = output["payloads"][0]
        self.assertEqual(item["cwe_id"], "CWE-89")
        self.assertEqual(item["owasp_category"], "A05")

    @patch.object(gp, "ask_llm")
    def test_an_idor_finding_tags_the_target_with_its_owasp_category(self, mock_ask_llm):
        """CWE-639 (the IDOR finding type that drives most of this pipeline's
        Mattermost/NaViQ results) was missing from taxonomy.py's catalog, so
        a matched CWE-639 finding resolved cwe_id correctly but silently left
        owasp_category at None. Added alongside this change."""
        with open("results/mattermost_B3_static.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "findings": [
                        {"file": "query.go", "vulnerability": "IDOR", "confidence": "high", "cwe_id": "CWE-639"},
                    ]
                },
                f,
            )

        mock_ask_llm.return_value = {"payloads": ["x"], "rationale": "test"}

        output = gp.generate_payloads(client=object())

        item = output["payloads"][0]
        self.assertEqual(item["cwe_id"], "CWE-639")
        self.assertEqual(item["owasp_category"], "A01")

    @patch.object(gp, "ask_llm")
    def test_a_compose_box_on_every_channel_page_is_not_tagged_from_static_findings(self, mock_ask_llm):
        """End to end: generate_payloads() itself must work out which field ids
        recur across pages and pass that into the matcher."""
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "forms": [],
                    "inputs": [
                        {"id": "post_textbox", "type": "textarea", "page_url": f"http://x/team/channels/{c}"}
                        for c in ("town-square", "off-topic", "analisis")
                    ],
                    "endpoints": [],
                },
                f,
            )
        with open("results/mattermost_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"findings": [{"file": "server/api4/post.go", "vulnerability": "IDOR", "cwe_id": "CWE-639"}]}, f)
        mock_ask_llm.return_value = {"payloads": ["x"], "rationale": "test"}

        output = gp.generate_payloads(client=object())

        self.assertEqual(len(output["payloads"]), 3)
        self.assertTrue(all(item["cwe_id"] is None for item in output["payloads"]))

    @patch.object(gp, "ask_llm")
    def test_a_section_prefix_shared_by_most_pages_is_not_used_to_tag_them(self, mock_ask_llm):
        """End to end: generate_payloads() itself must work out which keywords
        are common across the crawled targets and pass that into the matcher."""
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump(
                {
                    "forms": [],
                    "inputs": [
                        {"id": f"field_{t}", "type": "text", "page_url": f"http://x/navitools/{t}/"}
                        for t in ("doctor", "fixer", "advisor")
                    ],
                    "endpoints": [],
                },
                f,
            )
        with open("results/mattermost_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"findings": [{"file": "navitools/views.py", "vulnerability": "IDOR", "cwe_id": "CWE-639"}]}, f)
        mock_ask_llm.return_value = {"payloads": ["x"], "rationale": "test"}

        output = gp.generate_payloads(client=object())

        self.assertTrue(all(item["cwe_id"] is None for item in output["payloads"]))

    @patch.object(gp, "ask_llm")
    def test_llm_error_produces_empty_payloads_with_debug_info(self, mock_ask_llm):
        mock_ask_llm.return_value = {"error": "LLM request failed", "message": "429"}

        output = gp.generate_payloads(client=object())

        item = output["payloads"][0]
        self.assertEqual(item["payloads"], [])
        self.assertIn("debug", item)

    @patch.object(gp, "ask_llm")
    def test_known_destructive_payloads_never_reach_the_saved_file(self, mock_ask_llm):
        mock_ask_llm.return_value = {
            "payloads": ["<b>x</b>", "'; DROP TABLE users;--", "; rm -rf /"],
            "rationale": "stacked query with DROP TABLE users",
        }

        output = gp.generate_payloads(client=object())

        item = output["payloads"][0]
        self.assertEqual(item["payloads"], ["<b>x</b>"])
        self.assertEqual(item["filtered"], {"count": 2, "categories": {"sql_destructive": 1, "os_destructive": 1}})
        raw = Path("results/mattermost_B5_payloads.json").read_text(encoding="utf-8")
        self.assertNotIn("DROP TABLE", raw)
        self.assertNotIn("rm -rf", raw)

    @patch.object(gp, "ask_llm")
    def test_a_group_whose_payloads_are_all_blocked_is_still_saved_empty(self, mock_ask_llm):
        mock_ask_llm.return_value = {"payloads": ["; shutdown -h now"], "rationale": "r"}

        output = gp.generate_payloads(client=object())

        item = output["payloads"][0]
        self.assertEqual(item["payloads"], [])
        self.assertEqual(item["filtered"]["count"], 1)

    @patch.object(gp, "ask_llm")
    def test_destructive_text_in_a_failed_response_is_redacted(self, mock_ask_llm):
        mock_ask_llm.return_value = {"error": "bad json", "response_text": '{"payloads": ["; rm -rf /"]'}

        gp.generate_payloads(client=object())

        raw = Path("results/mattermost_B5_payloads.json").read_text(encoding="utf-8")
        self.assertNotIn("rm -rf", raw)

    @patch.object(gp, "ask_llm")
    def test_clean_groups_have_no_filtered_field(self, mock_ask_llm):
        mock_ask_llm.return_value = {"payloads": ["<b>x</b>"], "rationale": "ok"}

        output = gp.generate_payloads(client=object())

        self.assertNotIn("filtered", output["payloads"][0])


class TestGeneratePayloadsIncludesIdorProbe(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        os.makedirs("results", exist_ok=True)
        self.finding = {
            "file": "server/channels/api4/post.go",
            "line": 364,
            "vulnerability": "IDOR",
            "cwe_id": "CWE-639",
        }
        with open("results/mattermost_B3_static.json", "w", encoding="utf-8") as f:
            json.dump({"findings": [self.finding]}, f)
        with open("results/mattermost_attack_surface.json", "w", encoding="utf-8") as f:
            json.dump({"forms": [], "inputs": [], "endpoints": ["http://x/home"]}, f)
        self.idor_seed_path = idor_seed_path("mattermost")
        os.makedirs(os.path.dirname(self.idor_seed_path), exist_ok=True)
        with open(self.idor_seed_path, "w", encoding="utf-8") as f:
            f.write('{"user_id": "userA123", "channel_id": "chanA456", "post_text": "marker"}')

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    @patch.object(gp, "ask_llm")
    def test_idor_probe_group_is_appended_without_an_llm_call(self, mock_ask_llm):
        from blocks.finding_ids import static_finding_id

        mock_ask_llm.return_value = {"payloads": ["x"], "rationale": "r"}

        output = gp.generate_payloads(client=object())

        groups = output["payloads"]
        idor_groups = [g for g in groups if g.get("mechanism") == "idor_probe"]
        self.assertEqual(len(idor_groups), 1)
        self.assertEqual(idor_groups[0]["static_finding_id"], static_finding_id(self.finding))

        # This fixture has exactly one ordinary dynamic target (the endpoint
        # http://x/home), so ask_llm must run once: once per ordinary target
        # and never for the IDOR-probe item. A count of 2 would mean the
        # probe went through the LLM.
        self.assertEqual(mock_ask_llm.call_count, 1)
        prompt = mock_ask_llm.call_args[0][0]
        self.assertIn("http://x/home", prompt)
        self.assertNotIn("chanA456", prompt)

    @patch.object(gp, "ask_llm")
    def test_no_idor_probe_group_when_seed_file_is_missing(self, mock_ask_llm):
        # Without the IDOR seed file, build_idor_probe_group returns None,
        # so generate_payloads must behave exactly as it did before the
        # IDOR-probe change: ordinary groups only, no probe group.
        Path(self.idor_seed_path).unlink()
        mock_ask_llm.return_value = {"payloads": ["x"], "rationale": "r"}

        output = gp.generate_payloads(client=object())

        self.assertEqual(output["status"], "complete")
        self.assertEqual(output["generated_targets"], 1)
        self.assertFalse(any(g.get("mechanism") == "idor_probe" for g in output["payloads"]))
        self.assertEqual(mock_ask_llm.call_count, 1)
        saved = json.loads(Path("results/mattermost_B5_payloads.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, output)


if __name__ == "__main__":
    unittest.main()
