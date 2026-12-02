import json
import os

from blocks.finding_ids import static_finding_id
from blocks.scoring import compute_score, confidence_for_match
from blocks.targets import MATTERMOST, result_path
from blocks.taxonomy import infer_taxonomy

# Most "related" static findings listed per dynamic result (informational only).
MAX_RELATED = 5


def _normalize_dynamic_findings(raw_b8):
    if isinstance(raw_b8, dict):
        if "findings" in raw_b8:
            return raw_b8.get("findings", [])
        if "results" in raw_b8:
            return raw_b8.get("results", [])
        return [raw_b8]
    if isinstance(raw_b8, list):
        return raw_b8
    return []


def _normalize_result_label(value):
    """Maps a B8 result to confirmed / possible / discarded, or "error".
    "error" means the attempt could not be judged (failed or unreadable
    reply, AI failure, anything unrecognised) and is shown as NOT TESTED.
    It must never fall back to "discarded": that would mark a finding as a
    false positive on the strength of a test that never really happened."""
    if not isinstance(value, str):
        return "error"
    normalized = value.strip().lower()
    mapping = {
        "confirmed": "confirmed",
        "confirmado": "confirmed",
        "possible": "possible",
        "posible": "possible",
        "discarded": "discarded",
        "descartado": "discarded",
        "false positive": "discarded",
    }
    return mapping.get(normalized, "error")


def _normalize_vuln_label(value):
    if not isinstance(value, str):
        return ""
    # "Broken_Access_Control" / "Broken Access Control" -> "broken access control"
    return " ".join(value.strip().lower().replace("_", " ").split())


def correlate_results(pipeline_results=None, ask_llm=None, target_profile=None):
    """
    Correlates B3 (static) and B8 (dynamic) findings.

    A dynamic result changes a static finding only when it carries that
    finding's exact id (`static_finding_id`, see blocks/finding_ids.py) - proof
    of which code finding the attempt tested. A shared CWE, a shared OWASP
    category, similar wording or an AI judgement never links anything: with
    several findings of the same type those signals can't say which one was
    tested. They are still listed on the result as `related_static_findings`,
    for reading only; they change neither status, confidence nor score.
    Linked results get match_tier "exact"; everything else "none".
    `ask_llm` is accepted for compatibility with existing callers and is no
    longer used (the paid AI-judge matching step was removed).
    Every correlated entry also gets a weighted composite "score" (see
    blocks/scoring.py) and a derived "severity", in addition to the existing
    CONFIRMED/POSSIBLE/DESCARTED classification.
    """
    target_profile = target_profile or MATTERMOST
    print("\n[B9] Executing static + dynamic correlation...")

    b3_findings = []
    b8_findings = []

    if pipeline_results:
        b3_findings = pipeline_results.get("B3", {}).get("findings", []) or []
        b8_data = pipeline_results.get("B8") or pipeline_results.get("B8_dynamic")
        if b8_data is not None:
            b8_findings = _normalize_dynamic_findings(b8_data)

    if not b3_findings:
        try:
            with open(result_path(target_profile.name, "B3_static.json"), encoding="utf-8") as f:
                b3_findings = json.load(f).get("findings", [])
        except FileNotFoundError:
            b3_findings = []

    if not b8_findings:
        try:
            with open(result_path(target_profile.name, "B8_dynamic.json"), encoding="utf-8") as f:
                b8_findings = _normalize_dynamic_findings(json.load(f))
        except FileNotFoundError:
            try:
                with open(result_path(target_profile.name, "B8_dynamic_analysis.json"), encoding="utf-8") as f:
                    b8_findings = _normalize_dynamic_findings(json.load(f))
            except FileNotFoundError:
                b8_findings = []

    # Computed once per static finding, not once per dynamic finding checked.
    static_findings_with_taxonomy = [(b3, infer_taxonomy(b3)) for b3 in b3_findings]
    static_ids = [static_finding_id(b3) for b3 in b3_findings]

    def linked_indices(b8):
        """Indices of the static finding(s) this attempt names by exact id."""
        link_id = b8.get("static_finding_id")
        if not link_id:
            return []
        return [i for i, fid in enumerate(static_ids) if fid == link_id]

    def related_static(dyn_taxonomy):
        """Static findings of the same type as this dynamic result - shown for
        reference only, never used to link or to change a status."""
        related = []
        for basis, key in (("cwe", "cwe_id"), ("owasp", "owasp_category")):
            if not dyn_taxonomy[key]:
                continue
            for i, (b3, stat_taxonomy) in enumerate(static_findings_with_taxonomy):
                if stat_taxonomy[key] == dyn_taxonomy[key]:
                    related.append(
                        {
                            "finding_id": static_ids[i],
                            "file": b3.get("file"),
                            "line": b3.get("line"),
                            "vulnerability": b3.get("vulnerability"),
                            "basis": basis,
                        }
                    )
            if related:  # the stronger basis (same CWE) wins; OWASP only as a fallback
                break
        return related[:MAX_RELATED]

    def _explain_not_tested(linked_b3, related):
        text = "This attempt could not be tested (it failed, or its reply could not be read or judged), so it says nothing about the code."
        if linked_b3 is not None:
            where = f"{linked_b3.get('file', 'unknown file')}:{linked_b3.get('line', '?')}"
            text += f" It was run against the static finding at {where}, which stays POSSIBLE."
        if related:
            text += f" {len(related)} static finding(s) share its type; shown for reference only, not a link."
        return text

    def _explain_match(match_tier, b3, related):
        """Plain-language sentence for the UI's click-to-expand popover: which
        static finding this was linked to (the "where") and why."""
        if match_tier == "exact" and b3 is not None:
            where = f"{b3.get('file', 'unknown file')}:{b3.get('line', '?')}"
            return f"Linked to the static finding at {where} by its exact finding id: this attempt was run against that finding."
        text = "No static finding is linked to this dynamic attempt - evaluated on dynamic evidence alone."
        if related:
            basis = "CWE" if related[0]["basis"] == "cwe" else "OWASP category"
            text += (
                f" {len(related)} static finding(s) share its {basis}; shown for reference only, not a link "
                "- a shared type does not show which finding was tested."
            )
        return text

    correlated = []
    b3_matched_indices = set()

    for b8 in b8_findings:
        vuln_type = str(b8.get("vulnerability", "")).strip()
        dyn_result = _normalize_result_label(b8.get("result", b8.get("status")))
        target = b8.get("target") or b8.get("endpoint") or "unknown"
        evidence = b8.get("evidence", "No dynamic evidence provided")
        payload_id = b8.get("payload_id")
        screenshot_path = b8.get("screenshot_path")
        video_path = b8.get("video_path")

        dyn_taxonomy = infer_taxonomy(b8)
        linked = linked_indices(b8)
        match_found = bool(linked)
        match_tier = "exact" if match_found else "none"
        matched_b3 = b3_findings[linked[0]] if match_found else None
        related = [] if match_found else related_static(dyn_taxonomy)

        if dyn_result == "error":
            # Not tested: always listed, never changes a code finding. It does
            # not mark the linked finding as matched, so that finding is still
            # reported as POSSIBLE (static only) further down.
            score, severity = compute_score(
                static_confidence=None, dynamic_result="untested", dynamic_confidence=None, match_tier="none"
            )
            correlated.append(
                {
                    "vulnerability": vuln_type,
                    "cwe_id": dyn_taxonomy["cwe_id"],
                    "owasp_category": dyn_taxonomy["owasp_category"],
                    "target": target,
                    "payload_id": payload_id,
                    "screenshot_path": screenshot_path,
                    "video_path": video_path,
                    "classification": "NOT_TESTED",
                    "confidence": "N/A",
                    "source": "Not tested",
                    "match_tier": match_tier,
                    "score": score,
                    "severity": severity,
                    "evidence": evidence,
                    "match_rationale": _explain_not_tested(matched_b3, related),
                    "related_static_findings": related,
                    "static_finding_id": static_ids[linked[0]] if match_found else None,
                    "explanation": None,
                    "matched_static_finding": None,
                }
            )
            continue

        if match_found:
            b3_matched_indices.update(linked)

        if dyn_result == "confirmed":
            if match_found:
                status = "CONFIRMED"
                conf = "REALLY HIGH"
                source = "Hybrid (Static + Dynamic)"
            else:
                status = "POSSIBLE"
                conf = confidence_for_match(match_tier)
                source = "Dynamic"
        elif dyn_result == "possible":
            status = "POSSIBLE"
            conf = confidence_for_match(match_tier)
            source = "Dynamic"
        else:
            if match_found:
                status = "DESCARTED"
                conf = "LOW"
                source = "Static (False Positive)"
            else:
                continue

        score, severity = compute_score(
            static_confidence=matched_b3.get("confidence") if matched_b3 else None,
            dynamic_result=dyn_result,
            dynamic_confidence=b8.get("confidence"),
            match_tier=match_tier,
        )

        correlated.append(
            {
                "vulnerability": vuln_type,
                "cwe_id": dyn_taxonomy["cwe_id"],
                "owasp_category": dyn_taxonomy["owasp_category"],
                "target": target,
                "payload_id": payload_id,
                "screenshot_path": screenshot_path,
                "video_path": video_path,
                "classification": status,
                "confidence": conf,
                "source": source,
                "match_tier": match_tier,
                "score": score,
                "severity": severity,
                "evidence": evidence,
                "match_rationale": _explain_match(match_tier, matched_b3, related),
                "related_static_findings": related,
                "static_finding_id": static_ids[linked[0]] if match_found else None,
                # Why the *code itself* is a vulnerability (B3's own reasoning,
                # not this correlation step's) - distinct from match_rationale
                # above, which explains why this dynamic attempt was matched to
                # that static finding, not whether the static finding is real.
                # None when there's no matched static finding, or it predates
                # this field (see B3Finding.explanation in ui/src/lib/types.ts).
                "explanation": (matched_b3 or {}).get("explanation"),
                "matched_static_finding": (
                    {
                        "file": matched_b3.get("file"),
                        "line": matched_b3.get("line"),
                        "vulnerability": matched_b3.get("vulnerability"),
                        "finding_id": static_ids[linked[0]],
                    }
                    if matched_b3
                    else None
                ),
            }
        )

    for i, (b3, stat_taxonomy) in enumerate(static_findings_with_taxonomy):
        if i in b3_matched_indices:
            continue
        score, severity = compute_score(
            static_confidence=b3.get("confidence"),
            dynamic_result="untested",
            dynamic_confidence=None,
            match_tier="none",
        )
        correlated.append(
            {
                "vulnerability": b3.get("vulnerability", "Unknown"),
                "cwe_id": stat_taxonomy["cwe_id"],
                "owasp_category": stat_taxonomy["owasp_category"],
                "target": b3.get("file", "unknown"),
                "video_path": None,
                "classification": "POSSIBLE",
                # B3's own real confidence for this specific finding, not a flat
                # stand-in - two static-only findings with different underlying
                # confidence shouldn't both display the same label.
                "confidence": str(b3.get("confidence") or "medium").upper(),
                "source": "Static",
                "match_tier": "none",
                "score": score,
                "severity": severity,
                "evidence": b3.get("evidence", "Static detection only"),
                "match_rationale": f"No dynamic attempt has been linked to this static finding yet ({b3.get('file', 'unknown file')}:{b3.get('line', '?')}).",
                "related_static_findings": [],
                "static_finding_id": static_ids[i],
                "explanation": b3.get("explanation"),
                "matched_static_finding": None,
            }
        )

    output = {
        "status": "complete",
        "total_correlated": len(correlated),
        "results": correlated,
        # Kept (empty) so saved/live readers that expect the key still work;
        # the AI judge that filled it was removed.
        "judgments": {},
    }

    os.makedirs("results", exist_ok=True)
    with open(result_path(target_profile.name, "B9_correlation.json"), "w", encoding="utf-8") as f:
        json.dump(output, f, indent=4)

    if pipeline_results is not None:
        pipeline_results["B9"] = output

    print(f"[+] B9 finalized. Correlated findings: {len(correlated)}")
    return output


if __name__ == "__main__":
    correlate_results()
