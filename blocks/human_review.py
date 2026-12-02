import json
import os

from blocks.payload_filter import filter_payloads
from blocks.targets import MATTERMOST, result_path


def build_b6_result(payloads, comment=""):
    """The pipeline_results["B6"] shape both the console review path and
    POST /api/validate produce - shared instead of each building the same
    dict inline."""
    return {
        "status": "complete",
        "total_validated": len(payloads),
        "payloads": payloads,
        "comment": comment,
    }


def drop_destructive(groups):
    """Second line of defence behind B5's filter: removes payloads matching
    KNOWN destructive patterns from already-approved groups, and omits a group
    the removal leaves empty. Returns (clean_groups, removed_count). Guards
    against hand-edited or older files; it is pattern-based and does not catch
    all harmful payloads. Items that aren't dicts pass through untouched (B7
    reports those itself)."""
    clean = []
    removed = 0
    for group in groups:
        if not isinstance(group, dict):
            clean.append(group)
            continue
        kept, summary = filter_payloads(group.get("payloads") or [])
        if summary is None:
            clean.append(group)
            continue
        removed += summary["count"]
        if kept:
            clean.append({**group, "payloads": kept})
    return clean, removed


def save_validated_payloads(target_profile, payloads, comment=""):
    """Writes validated_payloads.json in the shape B7 (execute_attacks ->
    dynamic_injector.run_payloads) expects, and returns the pipeline_results
    ["B6"] entry - the one contract previously reimplemented independently
    by api.py's /api/validate endpoint."""
    payloads, removed = drop_destructive(payloads)
    if removed:
        print(f"[B6] {removed} payload(s) matched known destructive patterns and were removed.")
    os.makedirs("results", exist_ok=True)
    path = result_path(target_profile.name, "validated_payloads.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"status": "complete", "payloads": payloads, "comment": comment}, f, indent=4)
    return build_b6_result(payloads, comment)


def run_human_review(pipeline_results, target_profile=None):
    target_profile = target_profile or MATTERMOST
    print("\n[B6] PAYLOAD REVIEW - intentional pause.")

    # Where B5 left the payloads and where B6 expects the validated ones
    b5_output = result_path(target_profile.name, "B5_payloads.json")
    b6_input = result_path(target_profile.name, "validated_payloads.json")

    # Console stand-in for the frontend's review step
    input(
        f"-> Please review {b5_output}, filter out any attacks you do not want, save the rest as {b6_input} and press Enter to continue..."
    )

    if not os.path.exists(b6_input):
        print(f"[-] Error: {b6_input} not found. Create it to continue.")
        return

    with open(b6_input, encoding="utf-8") as f:
        validated_payloads = json.load(f)

    # The reviewer hand-wrote this file, and B7 reads it from disk, so the
    # filter has to clean the file itself, not only the in-memory copy. Only
    # rewritten when something was actually removed. Known patterns only.
    wrapped = isinstance(validated_payloads, dict)
    groups = validated_payloads.get("payloads", []) if wrapped else validated_payloads
    groups, removed = drop_destructive(groups)
    if removed:
        if wrapped:
            validated_payloads = {**validated_payloads, "payloads": groups}
        else:
            validated_payloads = groups
        with open(b6_input, "w", encoding="utf-8") as f:
            json.dump(validated_payloads, f, indent=4)
        print(f"[B6] {removed} payload(s) matched known destructive patterns and were removed from {b6_input}.")

    # Store in the central results dict
    pipeline_results["B6"] = build_b6_result(validated_payloads)

    print(f"[+] B6 complete. Payloads ready to attack: {len(validated_payloads)}\n")
