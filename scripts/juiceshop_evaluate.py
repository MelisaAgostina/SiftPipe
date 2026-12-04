"""
scripts/juiceshop_evaluate.py - scores one SiftPipe run against Juice Shop's
answer key (Phase 4). Pure comparison of files already on disk: no API calls,
no pipeline changes.

STATIC (B3) - which ground-truth vulnerabilities did B3 report?
  A B3 finding matches a challenge when it is in the same file and its line
  falls inside the code region Juice Shop itself marks for that challenge
  (its vuln-code-snippet start/end), or on a marked vuln-line when no region
  exists (user decision, 2026-12-04). Exact-line and same-file matches are
  reported alongside, for comparison.
  Eligible challenges: a marked location inside B3's scan scope, and not
  disabled in Docker. Recall is reported two ways: against all eligible
  challenges, and against those located in the files B3 actually read
  (B3 reads only its top MAX_FILES files, chosen deterministically by
  blocks/static_scanner.rank_by_content - recomputed here, no LLM involved).
  A finding that matches no marked location is "unmatched", not a false
  positive: only ~a third of Juice Shop's challenges have marked code.

DYNAMIC (B7) - which challenges did SiftPipe's attacks actually solve?
  Juice Shop records solved challenges itself (GET /api/Challenges). Two
  snapshots per run (user decision, 2026-12-04): BEFORE at the B6 human-review
  pause (after B4's crawl, before any attack) and AFTER once B7 has finished.
  Solved in AFTER but not BEFORE = solved by the attacks; solved in BEFORE =
  solved by logging in/crawling alone, reported separately.
  Challenges disabled in Docker are excluded from the denominator and
  reported as their own count.

Taking a snapshot (Juice Shop is only reachable from siftpipe-api, on the
internal juiceshop-net), e.g. for the BEFORE one:
  docker compose exec -T siftpipe-api python -c "import urllib.request,sys; \
sys.stdout.write(urllib.request.urlopen('http://juiceshop:3000/api/Challenges').read().decode())" \
> benchmarks/juiceshop/runs/<run>/before.json

Usage:
  python scripts/juiceshop_evaluate.py --b3 results/juiceshop_B3_static.json \
      --before <before.json> --after <after.json> [--b8 results/juiceshop_B8_dynamic.json] \
      [--answer-key benchmarks/juiceshop/answer-key/answer_key.json] [--out report.json]
"""

import argparse
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ANSWER_KEY = ROOT / "benchmarks" / "juiceshop" / "answer-key" / "answer_key.json"
SANITIZED_MARKER = "sanitized-src/"


def normalize_finding_path(path):
    """B3 writes paths as <source_dir> joined with the OS separator
    ("benchmarks/juiceshop/sanitized-src\\routes\\login.ts" on Windows) -
    returns the repo-relative path ("routes/login.ts") the answer key uses."""
    p = str(path).replace("\\", "/")
    return p.split(SANITIZED_MARKER, 1)[1] if SANITIZED_MARKER in p else p


def b3_files_read():
    """The files B3 reads, recomputed with B3's own deterministic selection
    (file listing + rank_by_content, top MAX_FILES). No LLM call."""
    sys.path.insert(0, str(ROOT))
    cwd = os.getcwd()
    os.chdir(ROOT)
    try:
        import blocks.static_scanner as ss
        from blocks.targets import JUICESHOP as t

        # B3 itself reuses this cached listing when present, so reading the
        # same file reproduces exactly what the run saw.
        files = ss.load_files_list(f"results/{t.name}_files_list.txt")
        if not files:
            with tempfile.TemporaryDirectory() as tmp:
                files = ss.scan_and_save_files(
                    t.source_dir,
                    output_file=os.path.join(tmp, "files_list.txt"),
                    extensions=t.source_extensions,
                    exclude_dirs=t.source_exclude_dirs,
                    relevant_dirs=t.source_relevant_dirs,
                    exclude_file_suffixes=t.source_exclude_file_suffixes,
                )
        ranked = ss.rank_by_content(files, root=t.source_dir)[: ss.MAX_FILES]
        return [normalize_finding_path(p) for p, _, _ in ranked]
    finally:
        os.chdir(cwd)


def _locations(challenge):
    """In-scope (file, start, end, exact_line) regions for a challenge: its
    snippets, plus each vuln-line as a one-line region when its file has no
    snippet for this challenge."""
    snippet_files = {s["file"] for s in challenge["snippets"]}
    regions = [(s["file"], s["start"], s["end"]) for s in challenge["snippets"]]
    exact = {(c["file"], c["line"]) for c in challenge["code_locations"] if c["in_scan_scope"]}
    regions += [(f, n, n) for f, n in exact if f not in snippet_files]
    in_scope_files = {f for f, _ in exact}
    return [r for r in regions if r[0] in in_scope_files], exact, in_scope_files


def evaluate_static(answer_key, b3, files_read):
    eligible = [
        c for c in answer_key["challenges"] if c["static_ground_truth_in_scope"] and not c["disabled_in_docker"]
    ]
    findings = [dict(f, _file=normalize_finding_path(f.get("file", ""))) for f in b3.get("findings", [])]
    rows, matched_finding_ids = [], set()
    for c in eligible:
        regions, exact, files = _locations(c)
        hits = {"snippet": [], "exact": [], "file": []}
        for f in findings:
            line = f.get("line")
            if not isinstance(line, int) or f["_file"] not in files:
                continue
            fid = f.get("finding_id")
            hits["file"].append(fid)
            if any(f["_file"] == rf and s <= line <= e for rf, s, e in regions):
                hits["snippet"].append(fid)
                matched_finding_ids.add(fid)
            if (f["_file"], line) in exact:
                hits["exact"].append(fid)
        rows.append(
            {
                "key": c["key"],
                "name": c["name"],
                "category": c["category"],
                "files": sorted(files),
                "in_files_read": bool(files & set(files_read)),
                "found": bool(hits["snippet"]),
                "found_exact_line": bool(hits["exact"]),
                "found_same_file": bool(hits["file"]),
                "matching_findings": hits["snippet"],
            }
        )
    read = [r for r in rows if r["in_files_read"]]

    # Distinct code regions: Juice Shop often attaches several challenges to
    # one flaw (routes/login.ts:34 is "Login Admin", "Login Bender" and
    # "Login Jim"), so counting challenges counts one finding several times.
    # Regions shared by challenges are merged here; one region = one flaw.
    regions = {}
    for c in eligible:
        for region in _locations(c)[0]:
            regions.setdefault(region, set()).add(c["key"])

    def region_found(region):
        f_path, start, end = region
        return any(
            f["_file"] == f_path and isinstance(f.get("line"), int) and start <= f["line"] <= end for f in findings
        )

    region_rows = [
        {"file": r[0], "start": r[1], "end": r[2], "challenges": sorted(keys), "found": region_found(r)}
        for r, keys in sorted(regions.items())
    ]
    regions_read = [r for r in region_rows if r["file"] in set(files_read)]
    unmatched = [
        {
            "finding_id": f.get("finding_id"),
            "file": f["_file"],
            "line": f.get("line"),
            "vulnerability": f.get("vulnerability"),
        }
        for f in findings
        if f.get("finding_id") not in matched_finding_ids
    ]

    def ratio(sub, total):
        return {"found": sub, "of": total}

    return {
        "files_read": files_read,
        "b3_status": b3.get("status"),
        "b3_findings": len(findings),
        "regions_all": ratio(sum(r["found"] for r in region_rows), len(region_rows)),
        "regions_in_files_read": ratio(sum(r["found"] for r in regions_read), len(regions_read)),
        "recall_all_eligible": ratio(sum(r["found"] for r in rows), len(rows)),
        "recall_in_files_read": ratio(sum(r["found"] for r in read), len(read)),
        "alt_exact_line": ratio(sum(r["found_exact_line"] for r in rows), len(rows)),
        "alt_same_file": ratio(sum(r["found_same_file"] for r in rows), len(rows)),
        "findings_matched": len(findings) - len(unmatched),
        "findings_unmatched": len(unmatched),
        "challenges": rows,
        "regions": region_rows,
        "unmatched_findings": unmatched,
    }


def solved_keys(snapshot):
    """Keys marked solved in a GET /api/Challenges response."""
    data = snapshot.get("data", snapshot) if isinstance(snapshot, dict) else snapshot
    return {c["key"] for c in data if c.get("solved")}


def evaluate_dynamic(answer_key, before, after, b8=None):
    by_key = {c["key"]: c for c in answer_key["challenges"]}
    enabled = [c for c in answer_key["challenges"] if not c["disabled_in_docker"]]
    pre, post = solved_keys(before), solved_keys(after)
    by_attacks = sorted(k for k in post - pre if k in by_key and not by_key[k]["disabled_in_docker"])
    by_crawl = sorted(k for k in pre if k in by_key)
    result = {
        "eligible_challenges": len(enabled),
        "disabled_in_docker": sum(c["disabled_in_docker"] for c in answer_key["challenges"]),
        "solved_by_attacks": ratio_list(by_attacks, by_key),
        "solved_before_attacks": ratio_list(by_crawl, by_key),
        "solved_by_attacks_per_category": dict(Counter(by_key[k]["category"] for k in by_attacks)),
        "eligible_per_category": dict(Counter(c["category"] for c in enabled)),
        "unexpectedly_unsolved": sorted(pre - post),
    }
    if b8 is not None:
        result["siftpipe_b8_verdicts"] = dict(Counter(f.get("result", "unknown") for f in b8.get("findings", [])))
    return result


def ratio_list(keys, by_key):
    return {
        "count": len(keys),
        "challenges": [{"key": k, "name": by_key[k]["name"], "category": by_key[k]["category"]} for k in keys],
    }


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _print_report(report):
    s = report.get("static")
    if s:
        a, r = s["recall_all_eligible"], s["recall_in_files_read"]
        g, gr = s["regions_all"], s["regions_in_files_read"]
        print(f"STATIC (B3: {s['b3_findings']} findings, status {s['b3_status']})")
        print(f"  distinct vulnerable code regions found: {g['found']}/{g['of']}")
        print(f"    of those in the {len(s['files_read'])} files B3 read: {gr['found']}/{gr['of']}")
        print(f"  challenges found: {a['found']}/{a['of']} (several challenges can share one region)")
        print(f"    of those in the files B3 read: {r['found']}/{r['of']}")
        print(
            f"  for comparison - exact line: {s['alt_exact_line']['found']}/{s['alt_exact_line']['of']}, "
            f"same file: {s['alt_same_file']['found']}/{s['alt_same_file']['of']}"
        )
        print(f"  findings matching a marked location: {s['findings_matched']}, unmatched: {s['findings_unmatched']}")
    d = report.get("dynamic")
    if d:
        print("DYNAMIC (Juice Shop's own solved list)")
        print(f"  solved by SiftPipe's attacks: {d['solved_by_attacks']['count']}/{d['eligible_challenges']}")
        for c in d["solved_by_attacks"]["challenges"]:
            print(f"    - {c['name']} ({c['category']})")
        print(f"  already solved before the attacks (login/crawl): {d['solved_before_attacks']['count']}")
        print(f"  disabled in Docker, excluded: {d['disabled_in_docker']}")
        if "siftpipe_b8_verdicts" in d:
            print(f"  SiftPipe's own B8 verdicts: {d['siftpipe_b8_verdicts']}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--answer-key", default=str(DEFAULT_ANSWER_KEY))
    p.add_argument("--b3")
    p.add_argument("--before")
    p.add_argument("--after")
    p.add_argument("--b8")
    p.add_argument("--out")
    args = p.parse_args(argv)
    if bool(args.before) != bool(args.after):
        p.error("--before and --after go together")
    if not args.b3 and not args.before:
        p.error("nothing to evaluate: pass --b3 and/or --before/--after")

    answer_key = _load(args.answer_key)
    report = {"juice_shop_version": answer_key["juice_shop_version"], "source_commit": answer_key["source_commit"]}
    if args.b3:
        report["static"] = evaluate_static(answer_key, _load(args.b3), b3_files_read())
    if args.before:
        report["dynamic"] = evaluate_dynamic(
            answer_key, _load(args.before), _load(args.after), _load(args.b8) if args.b8 else None
        )
    _print_report(report)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=1, ensure_ascii=False)
    return report


if __name__ == "__main__":
    main()
