import json
import os
import re
from urllib.parse import urlsplit

from anthropic import Anthropic

from blocks.idor_probe import build_idor_probe_group
from blocks.llm import call_llm_json
from blocks.payload_filter import filter_group
from blocks.targets import MATTERMOST, result_path
from blocks.taxonomy import cwe_info, infer_taxonomy, owasp_name

RESULTS_DIR = "results"


def ensure_results_dir():
    os.makedirs(RESULTS_DIR, exist_ok=True)


def load_json_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_json_file(path, data):
    ensure_results_dir()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)


def normalize_text(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def _is_priority_target(target, priority_paths):
    action = target.get("action") or ""
    page_url = target.get("page_url") or ""
    return any(p in action or p in page_url for p in priority_paths)


# Field types Playwright's page.fill() can't meaningfully act on at all —
# skipped outright, not attempted-then-errored.
# "hidden": a CSRF token or redirect field can never become "visible" for
# B7 to fill - real bug found live during Phase 4 Task 4.2's verification
# against NaViQ (MULTI_TARGET_PLAN.md), where the `{% csrf_token %}` +
# i18n language-switcher form on literally every page let hidden fields
# dominate the target budget (15/20 in the run that caught it), crowding
# out genuinely interesting ones like the contact form's email/message.
# "file" used to be in this set too ("Input of type "file" cannot be
# filled" - Playwright needs set_input_files(), not fill()). That blocked
# both the file field being a *sibling* of the real target (worse than just
# a wasted attempt - real gap found live 2026-09-06 against NaViQ's
# navitools tools: B7 only fills the *one* field it's targeting, so
# attacking a text field on the same form as an unfilled *required* file
# input still submits with that file field empty, and Django's
# validation-error re-render echoes every submitted value back, a real
# false-positive source in its own right) and the file field ever being a
# target itself. The sibling case is fixed on B7's side
# (dynamic_injector.py's _fill_sibling_fields() now calls set_input_files()
# with a harmless dummy file). The target case is fixed by removing "file"
# from here: see build_prompt()'s field_type == "file" branch for how B5
# generates filename-shaped payloads for it, and dynamic_injector.py's own
# field_type-aware branch in _execute_one() for how B7 actually sends one.
# "radio"/"checkbox": single-choice/toggle controls, not free text - same
# "not an <input>/<textarea>" Playwright error as a <select>. Worse, a
# radio *group* (one shared field name, several id'd options) produced one
# near-duplicate target per option: NaViQ's audience-rewriter page alone
# turned 1 real field into 5 identical, all-unfillable targets, filling
# B5's MAX_TARGETS=20 budget and leaving 4 of 9 navitools tools with zero
# payloads generated at all that run.
_UNFILLABLE_FIELD_TYPES = {"hidden", "radio", "checkbox"}


def build_dynamic_targets(attack_surface, target_profile=None):
    targets = []

    for form in attack_surface.get("forms", []):
        page = form.get("page", "unknown")
        action = form.get("action", form.get("page_url", "unknown"))
        method = form.get("method", "get")

        for field in form.get("fields", []):
            if field.get("type") in _UNFILLABLE_FIELD_TYPES:
                continue
            targets.append(
                {
                    "type": "form_field",
                    "target": f"form field '{field.get('name') or field.get('id') or 'unknown'}' on page '{page}'",
                    "page": page,
                    "action": action,
                    "method": method,
                    "field_id": field.get("id"),
                    "field_name": field.get("name"),
                    "field_type": field.get("type"),
                    "page_url": form.get("page_url", "unknown"),
                }
            )

    for input_field in attack_surface.get("inputs", []):
        # Same _UNFILLABLE_FIELD_TYPES exclusion as the forms loop above -
        # real gap found live 2026-09-06: this separate loop (attack_surface
        # ["inputs"], the generic input:visible/textarea:visible DOM scan,
        # not extract_forms()) never had the exclusion applied at all, so a
        # file field already excluded via "forms" still leaked back in
        # through here for the exact same physical element.
        if input_field.get("type") in _UNFILLABLE_FIELD_TYPES:
            continue
        targets.append(
            {
                "type": "input",
                "target": f"input '{input_field.get('name') or input_field.get('id') or 'unknown'}' on page '{input_field.get('page_url', 'unknown')}'",
                "page": input_field.get("page_url", "unknown"),
                "action": input_field.get("page_url", "unknown"),
                "method": "unknown",
                "field_id": input_field.get("id"),
                "field_name": input_field.get("name"),
                "field_type": input_field.get("type"),
                "page_url": input_field.get("page_url", "unknown"),
            }
        )

    if not targets:
        for endpoint in attack_surface.get("endpoints", []):
            targets.append(
                {
                    "type": "endpoint",
                    "target": f"endpoint '{endpoint}'",
                    "page": endpoint,
                    "action": endpoint,
                    "method": "unknown",
                    "field_id": None,
                    "field_name": None,
                    "field_type": None,
                    "page_url": endpoint,
                }
            )

    # Reuses TargetProfile.crawl_priority_paths (added 2026-09-06 for B4's
    # crawl queue, blocks/crawler.py::select_links_to_visit) here too - real
    # gap found live the same day: B4's fix made NaViQ's navitools/ forms
    # discoverable, but this function still built targets in plain
    # forms-list order, and generate_payloads() slices the result to
    # MAX_TARGETS (20) - the 15 earlier, more mundane forms (contact form,
    # account settings, ...) exactly filled that cap before navitools' 3
    # forms were ever reached, so they got zero attack coverage despite
    # being discoverable. Stable partition, not a full re-sort - each
    # group keeps its own original relative order.
    priority_paths = getattr(target_profile, "crawl_priority_paths", ())
    if priority_paths:
        priority, normal = [], []
        for target in targets:
            (priority if _is_priority_target(target, priority_paths) else normal).append(target)
        targets = priority + normal

    return targets


def _taxonomy_rank(finding):
    """0 = infer_taxonomy() resolved a real CWE, 1 = only an OWASP category,
    2 = neither. Lower ranks sort first - a resolvable taxonomy is a
    stronger relevance signal than the free-text keyword match alone."""
    taxonomy = infer_taxonomy(finding)
    if taxonomy["cwe_id"]:
        return 0
    if taxonomy["owasp_category"]:
        return 1
    return 2


def _keyword_document_frequency(static_findings):
    """How many distinct findings each keyword appears in, across each finding's
    file path + vulnerability text. Lets find_related_static_findings() tell a
    genuinely specific keyword (a filename, a rare word in a description) apart
    from a structural one that recurs across most of the corpus (e.g. "channels",
    present in nearly every Mattermost path under server/channels/) - real bug
    found live reviewing B6 candidates: that one common word was spuriously
    "relating" nearly every field on every page to the single real CWE-639
    finding at server/channels/api4/post.go, copying its CWE tag onto unrelated
    candidates (text boxes, chart contexts, account settings fields, ...)."""
    freq = {}
    for finding in static_findings:
        text = normalize_text(finding.get("file", "")) + " " + normalize_text(finding.get("vulnerability", ""))
        for kw in set(text.split()):
            freq[kw] = freq.get(kw, 0) + 1
    return freq


# A field id seen on at least this many distinct pages is treated as part of
# the site's layout rather than something specific to any one page. 3, not 2:
# two pages sharing a field id can easily be a real per-page pair (a create
# form and its edit form), but a third repeat is the pattern of a shared
# template element.
_RECURRING_FIELD_MIN_PAGES = 3


def _recurring_field_ids(dynamic_targets):
    """Field ids that appear on at least _RECURRING_FIELD_MIN_PAGES distinct
    pages. The dynamic-side counterpart to _keyword_document_frequency(): that
    one only sees how common a keyword is among the *static findings*, so it
    can't notice a field that is common among the *crawled pages*. Real bug
    found live (second layer of the CWE-639 mislabeling): Mattermost's compose
    box has field id "post_textbox" on every channel page; "post" is rare in
    the static corpus (only post.go has it), so every channel's message box
    was tagged with post.go's CWE-639 finding. Counting distinct pages (not
    targets) on purpose: the same field caught twice on one page - by the
    forms scan and the generic input scan - is still one page."""
    pages_by_field = {}
    for target in dynamic_targets:
        field_id = target.get("field_id")
        if field_id:
            pages_by_field.setdefault(field_id, set()).add(target.get("page_url"))
    return {fid for fid, pages in pages_by_field.items() if len(pages) >= _RECURRING_FIELD_MIN_PAGES}


def _url_keyword_text(value):
    """The part of a URL worth taking keywords from: its path and query. The
    scheme, host and port are the same for every page of a target, so they
    say nothing about any one page - real bug found live on NaViQ: "http" from
    every page URL matched the open-redirect finding's "HTTP_REFERER", tagging
    every field on every page (account settings included) as CWE-601.
    Relative URLs and non-URL values (e.g. "unknown") come back unchanged."""
    parts = urlsplit(str(value))
    if not parts.scheme or not parts.netloc:
        return str(value)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _target_keywords(dynamic_target, include_own_field=True):
    """Every keyword a dynamic target offers for matching. Shared by the matcher
    and _generic_target_keywords() so both see exactly the same words.
    include_own_field=False leaves out the field's own id/name - used for
    layout fields, see _recurring_field_ids()."""
    values = [dynamic_target.get("field_type")]
    if include_own_field:
        values += [dynamic_target.get("field_id"), dynamic_target.get("field_name")]
    values += [_url_keyword_text(v) for v in (dynamic_target.get("page_url"), dynamic_target.get("action")) if v]

    keywords = set()
    for value in values:
        if value:
            keywords.update(normalize_text(value).split())
    return keywords


def _generic_target_keywords(dynamic_targets):
    """Keywords found in more than max(2, half) of the crawled targets - the
    page-side mirror of the static-side filter in find_related_static_findings()
    (same "more than half, floor of 2" rule). A word on most crawled pages
    describes the site, not a page. Real bug found live on NaViQ: "navitools"
    is in most URLs (every tool page lives under /navitools/), and in exactly
    as many static findings as the static-side cutoff allows, so every tool
    page was tagged with navitools/views.py's CWE-639 finding."""
    counts = {}
    for target in dynamic_targets:
        for kw in _target_keywords(target):
            counts[kw] = counts.get(kw, 0) + 1
    threshold = max(2, len(dynamic_targets) // 2)
    return {kw for kw, n in counts.items() if n > threshold}


def find_related_static_findings(
    dynamic_target, static_findings, recurring_field_ids=frozenset(), generic_target_keywords=frozenset()
):
    if not static_findings:
        return []

    # A layout field (see _recurring_field_ids()) contributes no keywords of
    # its own - only its page_url/action/type, which still say something about
    # where this particular instance lives. Keywords common across the crawled
    # pages (see _generic_target_keywords()) are dropped for the same reason.
    is_recurring = dynamic_target.get("field_id") in recurring_field_ids
    keywords = _target_keywords(dynamic_target, include_own_field=not is_recurring) - set(generic_target_keywords)

    # Drop keywords too common across the corpus to carry any discriminating
    # signal, before matching - see _keyword_document_frequency(). Still an
    # exact-match design (no fuzzy/embedding similarity introduced), just
    # restricted to keywords specific enough to mean something.
    # Floor of 2 keeps small corpora (a handful of findings, as in most tests
    # and small targets) from having every keyword filtered out just because
    # it happens to appear in "more than half" of a tiny set - the signal this
    # is meant to catch is a token that recurs across a genuinely large,
    # structurally-repetitive corpus (e.g. nearly every Mattermost finding
    # living under server/channels/), not a coincidence of a small sample.
    freq = _keyword_document_frequency(static_findings)
    generic_threshold = max(2, len(static_findings) // 2)
    specific_keywords = {kw for kw in keywords if freq.get(kw, 0) <= generic_threshold}

    if not specific_keywords:
        return []

    # Whole-word match against the same tokens _keyword_document_frequency()
    # counted - a plain substring test let "post" match "postgres", and also
    # made the frequency filter inconsistent with matching (it counted words,
    # matching tested substrings).
    matches = []
    for finding in static_findings:
        finding_words = set(normalize_text(finding.get("file", "")).split())
        finding_words.update(normalize_text(finding.get("vulnerability", "")).split())
        if specific_keywords & finding_words:
            matches.append(finding)

    # Route relevance ranking through B9's taxonomy engine (blocks/taxonomy.py)
    # instead of leaving it purely to keyword-match order: among the keyword
    # matches above, prefer whichever finding infer_taxonomy() can actually
    # resolve to a CWE/OWASP category. Doesn't change *which* findings match
    # (still the same keyword filter) - only which one ends up first, which is
    # what feeds the "Likely relevant" taxonomy hint in build_prompt() and the
    # cwe_id/owasp_category tag generate_payloads() attaches to the output.
    # list.sort() is stable, so ties (same resolvability) keep their original
    # keyword-match order.
    matches.sort(key=_taxonomy_rank)

    return matches


# Used only when no related finding resolves to any real weakness signal at
# all (no related findings, or infer_taxonomy() can't place the top match) -
# the original fixed checklist, kept as a safe baseline rather than narrowing
# on a guess.
_GENERIC_ATTACK_RULE = "- Cover: XSS, SQLi, command injection, path traversal, auth bypass."

# Used whenever a weakness was identified, in any of the three ways below -
# asks the model to reason from the real weakness definition (taxonomy.py's
# CWE_CATALOG description, or failing that the OWASP category name, or
# failing that just the bare CWE id) instead of a canned "Focus on X" line
# this file would have to hand-maintain per CWE. See build_prompt()'s context
# lines for what precedes this rule in the prompt.
_REASONING_ATTACK_RULE = (
    "- Base the 5 payloads on the weakness named above: decide for yourself which attack "
    "technique(s) actually test that specific weakness on this field, rather than following "
    "a fixed checklist. Only fall back to generic XSS/SQLi/path-traversal/command-injection/"
    "auth-bypass attempts if none of them genuinely fit."
)

# Appended (not substituted) whenever the field itself is a file upload -
# whichever of _GENERIC_ATTACK_RULE/_REASONING_ATTACK_RULE applies still
# decides *what weakness* to test for, but the output must still be shaped
# like a filename, or Playwright's set_input_files() (dynamic_injector.py's
# _execute_one()) has nothing sensible to upload. Without this, the generic
# rule alone would ask for things like a raw "<script>..." string, which
# makes no sense as a filename, or the reasoning rule alone could still
# forget the result has to be filename-shaped even once it reasons toward
# the right weakness.
_FILE_UPLOAD_ATTACK_RULE = (
    "- This field is a FILE UPLOAD: every payload must be a plausible filename, not raw "
    "script/SQL/shell text - e.g. path traversal (../../etc/passwd), null-byte-style tricks "
    "(shell.php%00.png), double extensions (shell.php.png), or an extension that mismatches "
    "the declared file type. The uploaded bytes stay a harmless placeholder; only the "
    "filename is the attack.\n"
    "  EXCEPTION: if the weakness is specifically about the server/renderer trusting a "
    "file's declared type without validating its actual content (e.g. stored XSS via an "
    "uploaded image, missing content-type sniffing/sanitization - not a filename or path "
    "issue), you may instead output exactly one of these two literal tokens, unchanged, as "
    'the entire payload: "SIFTPIPE_CONTENT_SVG_XSS" or "SIFTPIPE_CONTENT_GIF_JS_POLYGLOT". '
    "Each names a pre-built, hand-reviewed real attack file (an SVG and a GIF/JS polyglot, "
    "respectively, each with a harmless embedded script) that the pipeline sends verbatim - "
    "never invent a different token, and never use one of these two tokens for an ordinary "
    "filename-shaped attack."
)


def build_prompt(dynamic_target, related_findings, static_findings):
    """
    Constrained prompt: asks for exactly 5 payloads in a compact JSON structure.
    Keeping the output small prevents truncation.

    When a related static finding resolves to a known weakness (see
    infer_taxonomy()), the prompt includes that weakness's own definition and
    asks the model to reason out which attack technique(s) actually test it,
    instead of handing every field the same fixed five-type checklist
    regardless of what's suspected there. This is what lets a field matched
    to one of the still-untested Mattermost CWE-639 IDOR findings get
    payloads aimed at identifier/ownership substitution instead of four
    mostly-irrelevant attack types eating into the 5-payload budget - without
    hardcoding a guidance sentence per CWE here, since the model reasons from
    the real MITRE description (or the OWASP category name, or just the CWE
    id, in that order of preference) instead.
    """
    context_lines = [
        f"Target input: {dynamic_target['target']}",
        f"Page URL: {dynamic_target['page_url']}",
        f"Field id: {dynamic_target.get('field_id')}",
        f"Field type: {dynamic_target.get('field_type')}",
        "",
    ]

    weakness_known = False
    if related_findings:
        context_lines.append("Related static findings:")
        for f in related_findings[:2]:  # limit to 2 to keep prompt short
            context_lines.append(f"  - {f.get('vulnerability')} ({f.get('confidence')})")

        target_taxonomy = infer_taxonomy(related_findings[0])
        cwe_id, owasp_category = target_taxonomy["cwe_id"], target_taxonomy["owasp_category"]
        info = cwe_info(cwe_id) if cwe_id else None
        category_name = owasp_name(owasp_category) if owasp_category else None

        if info:
            label = f"{cwe_id} - {info['name']}"
            if category_name:
                label += f" (OWASP {owasp_category} - {category_name})"
            context_lines.append(f"Likely weakness: {label}.")
            context_lines.append(f"Weakness definition: {info['description']}")
            weakness_known = True
        elif category_name:
            # cwe_id either wasn't resolved or isn't in CWE_CATALOG, but the
            # finding's own owasp_category still is - a coarser, still real
            # signal to reason from.
            context_lines.append(f"Likely weakness category: OWASP {owasp_category} - {category_name}.")
            weakness_known = True
        elif cwe_id:
            # A cwe_id infer_taxonomy() resolved but outside this file's
            # curated catalog (CWE_CATALOG is a subset, not the full MITRE
            # list) - still real signal, so pass the id through and let the
            # model reason from its own knowledge of it instead of discarding it.
            context_lines.append(f"Likely weakness: {cwe_id} (not in this pipeline's curated catalog).")
            weakness_known = True
    elif static_findings:
        context_lines.append("General static context:")
        for f in static_findings[:2]:
            context_lines.append(f"  - {f.get('vulnerability')} ({f.get('confidence')})")

    rules = [
        "- Exactly 5 short attack strings in the payloads array.",
        _REASONING_ATTACK_RULE if weakness_known else _GENERIC_ATTACK_RULE,
    ]
    if dynamic_target.get("field_type") == "file":
        rules.append(_FILE_UPLOAD_ATTACK_RULE)
    rules.extend(["- Strings only — no nested objects.", "- No explanation outside the JSON."])

    context_lines.extend(
        [
            "",
            "Return ONLY this JSON, no extra text, no markdown:",
            "{",
            '  "target": "<same as Target input above>",',
            '  "payloads": ["payload1", "payload2", "payload3", "payload4", "payload5"],',
            '  "rationale": "<one sentence>"',
            "}",
            "",
            "Rules:",
            *rules,
        ]
    )

    return "\n".join(context_lines)


def _try_extract_partial_json(text):
    """
    Fallback: if the response is truncated, try to extract the payloads array
    from whatever JSON was returned before the cut-off.
    """
    # Try to find a payloads array even in truncated JSON
    match = re.search(r'"payloads"\s*:\s*(\[.*?\])', text, re.DOTALL)
    if match:
        try:
            payloads = json.loads(match.group(1))
            if isinstance(payloads, list):
                # Filter to strings only
                return [p for p in payloads if isinstance(p, str)]
        except json.JSONDecodeError:
            pass

    # Try to extract individual quoted strings from the payloads section
    after_key = text.split('"payloads"', 1)[-1] if '"payloads"' in text else ""
    strings = re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"', after_key)
    # Filter out metadata keys
    meta = {"target", "payloads", "rationale", "debug"}
    return [s for s in strings if s and s not in meta][:10]


def ask_llm(prompt, client=None):
    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        client = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
    try:
        return call_llm_json(
            prompt,
            client,
            max_tokens=512,  # compact response — prompt asks for exactly 5 payloads
            system=(
                "You are a security testing assistant. "
                "You respond ONLY with valid, complete JSON. "
                "No prose, no markdown, no truncation."
            ),
        )

    except json.JSONDecodeError as e:
        # Try to salvage partial JSON before giving up
        recovered = _try_extract_partial_json(e.raw_text)
        if recovered:
            return {"payloads": recovered, "rationale": "Recovered from partial LLM response."}
        return {"error": "LLM response could not be parsed as JSON", "response_text": e.raw_text[:200]}

    except Exception as e:
        return {"error": "LLM request failed", "message": str(e)}


def _enrich(item, dynamic_target, target_taxonomy):
    """Fills in the navigation metadata and taxonomy every B5 payload set needs
    for B7/B9, without overwriting anything the LLM already returned. Takes its
    inputs as parameters (rather than closing over the generate_payloads loop
    variables) so it can't silently pick up the wrong iteration's target.

    A link to a static finding (`static_finding_id`) is never taken from the
    model's answer, and is never guessed from the keyword match used for the
    prompt hint: a keyword match doesn't prove which finding a payload tests.
    It is only carried over if the dynamic target itself already names one
    (none does yet - a later step adds real links)."""
    item.pop("static_finding_id", None)
    if dynamic_target.get("static_finding_id"):
        item["static_finding_id"] = dynamic_target["static_finding_id"]
    item.setdefault("target", dynamic_target["target"])
    item.setdefault("target_desc", dynamic_target["target"])
    item.setdefault("page_url", dynamic_target.get("page_url"))
    item.setdefault("action", dynamic_target.get("action"))
    item.setdefault("field_id", dynamic_target.get("field_id"))
    item.setdefault("field_name", dynamic_target.get("field_name"))
    # Without this, B7's _execute_one() (blocks/dynamic_injector.py) always
    # reads field_type=None from validated_payloads.json and always calls
    # page.fill() - even for a real file input, where Playwright raises
    # "Input of type 'file' cannot be filled" instead of using
    # set_input_files(). Confirmed live in Juice Shop's Phase 5 measured run
    # (2026-12-04): both file-upload targets (complain, photo-wall) failed
    # this way despite _execute_one() and build_prompt() already having a
    # field_type == "file" branch each - the field never reached either one.
    item.setdefault("field_type", dynamic_target.get("field_type"))
    item.setdefault("cwe_id", target_taxonomy["cwe_id"])
    item.setdefault("owasp_category", target_taxonomy["owasp_category"])
    item.setdefault("payloads", [])
    item.setdefault("rationale", "No rationale returned by LLM.")
    # Last step, so nothing above can put text back: drop payloads matching
    # KNOWN destructive patterns (count + category kept, never the text) and
    # redact such matches in the free-text fields. Pattern-based only - it does
    # not catch all harmful payloads; see blocks/payload_filter.py.
    return filter_group(item)


def generate_payloads(client=None, target_profile=None):
    target_profile = target_profile or MATTERMOST

    if client is None:
        from dotenv import load_dotenv

        load_dotenv()
        client = Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

    static_data = load_json_file(result_path(target_profile.name, "B3_static.json"))
    attack_surface_path = result_path(target_profile.name, "attack_surface.json")
    attack_surface = load_json_file(attack_surface_path)

    static_findings = []
    if static_data and isinstance(static_data, dict):
        static_findings = static_data.get("findings", [])

    if attack_surface is None:
        raise FileNotFoundError(f"{attack_surface_path} not found. Run dynamic discovery first.")

    dynamic_targets = build_dynamic_targets(attack_surface, target_profile)
    if not dynamic_targets:
        raise ValueError("No dynamic inputs detected to generate payloads.")

    # Computed over every crawled target, not just the 20 that get payloads:
    # recurrence is a property of the site, and the full list sees more of it.
    recurring_field_ids = _recurring_field_ids(dynamic_targets)
    generic_target_keywords = _generic_target_keywords(dynamic_targets)

    payload_outputs = []
    for dynamic_target in dynamic_targets[:20]:
        related_findings = find_related_static_findings(
            dynamic_target, static_findings, recurring_field_ids, generic_target_keywords
        )
        prompt = build_prompt(dynamic_target, related_findings, static_findings)
        llm_result = ask_llm(prompt, client)

        # Taxonomy of the best-matching static finding, if any — lets B7/B9
        # trace this payload set back to a specific CWE/OWASP category
        # instead of only the free-text "rationale" the LLM returns.
        target_taxonomy = (
            infer_taxonomy(related_findings[0]) if related_findings else {"cwe_id": None, "owasp_category": None}
        )

        # Inject navigation metadata regardless of response shape
        if isinstance(llm_result, list):
            for item in llm_result:
                payload_outputs.append(_enrich(item, dynamic_target, target_taxonomy))

        elif isinstance(llm_result, dict):
            if llm_result.get("error"):
                payload_outputs.append(
                    _enrich(
                        {
                            "payloads": [],
                            "rationale": "No JSON-valid payloads could be generated for this target.",
                            "debug": llm_result,
                        },
                        dynamic_target,
                        target_taxonomy,
                    )
                )
            else:
                payload_outputs.append(_enrich(llm_result, dynamic_target, target_taxonomy))
        else:
            payload_outputs.append(
                _enrich(
                    {
                        "payloads": [],
                        "rationale": "Unexpected LLM output type.",
                    },
                    dynamic_target,
                    target_taxonomy,
                )
            )

    # build_idor_probe_group() returns a list, not a single dict-or-None: a
    # target can have more than one live-testable IDOR spec now (Mattermost
    # has two), so more than one real finding can each contribute its own
    # candidate in the same run.
    payload_outputs.extend(build_idor_probe_group(static_findings, target_profile))

    output = {
        "status": "complete",
        "generated_targets": len(payload_outputs),
        "payloads": payload_outputs,
    }

    save_json_file(result_path(target_profile.name, "B5_payloads.json"), output)

    removed = sum((g.get("filtered") or {}).get("count", 0) for g in payload_outputs)
    if removed:
        # Count only: the removed text is deliberately never logged.
        print(f"B5: {removed} payload(s) matched known destructive patterns and were removed before review.")
    print(f"B5 finalized, generated payloads: {len(payload_outputs)}")
    return output


if __name__ == "__main__":
    generate_payloads()
