"""
scripts/juiceshop_answer_key.py - extracts Juice Shop's own ground truth into
benchmarks/juiceshop/answer-key/answer_key.json (Phase 3), for Phase 4's
evaluation script to compare SiftPipe's findings against. No API calls.

Two sources, both read from the pinned juiceshop-src/juice-shop checkout:
  - data/static/challenges.yml: every challenge (key, name, category,
    difficulty, tags). disabledEnv containing "Docker" marks a challenge
    that cannot be solved in the official Docker image SiftPipe attacks; it
    is flagged so Phase 4 can leave it out of the recall denominator and
    report it as its own count instead of as "missed".
  - "vuln-code-snippet" marker comments in the source: `vuln-line <keys>`
    marks a line that IS the vulnerability for those challenges, and
    `start`/`end <keys>` delimit the surrounding snippet. Only keys that are
    real challenge keys count, which filters out the markers' own regex
    definitions in lib/codingChallenges.ts and in test/docs files.

Each code location says whether its file is in B3's scan scope (the same
in_scope() rule the sanitizer uses). The sanitizer preserves line numbers,
so a location's line is valid in both the original and the sanitized copy.

The output folder is outside everything the pipeline reads or serves: not
under the sanitized source B3 scans, not results/ (wiped by Fresh Reset),
not evidence/ (served at /evidence), gitignored, and excluded from Docker
build contexts (.dockerignore).

Usage: python scripts/juiceshop_answer_key.py <juice-shop src> <output dir>
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from juiceshop_sanitize_source import in_scope  # noqa: E402

_MARKER_RE = re.compile(r"vuln-code-snippet\s+(vuln-line|start|end)\s+([\w ]+)")
_SKIP_DIRS = {"node_modules", ".git"}
_TEXT_EXTENSIONS = {".ts", ".js", ".yml", ".yaml", ".sol", ".html", ".json", ".tf"}


def load_challenges(src_root):
    with open(os.path.join(src_root, "data", "static", "challenges.yml"), encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    return [
        {
            "key": c["key"],
            "name": c["name"],
            "category": c["category"],
            "difficulty": c["difficulty"],
            "tags": c.get("tags") or [],
            "disabled_in_docker": "Docker" in (c.get("disabledEnv") or []),
        }
        for c in raw
    ]


def find_markers(src_root, known_keys):
    """Returns (vuln_lines, snippets): vuln_lines = [{file, line, keys}],
    snippets = {key: [{file, start, end}]}, 1-based line numbers."""
    vuln_lines, open_snippets, snippets = [], {}, {}
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            if os.path.splitext(name)[1] not in _TEXT_EXTENSIONS:
                continue
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, src_root).replace(os.sep, "/")
            if rel.startswith(("data/static/codefixes/", "test/")):
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                for n, line in enumerate(fh, 1):
                    m = _MARKER_RE.search(line)
                    if not m:
                        continue
                    kind, keys = m.group(1), [k for k in m.group(2).split() if k in known_keys]
                    if not keys:
                        continue
                    if kind == "vuln-line":
                        vuln_lines.append({"file": rel, "line": n, "keys": keys})
                    for k in keys:
                        if kind == "start":
                            open_snippets[(rel, k)] = n
                        elif kind == "end" and (rel, k) in open_snippets:
                            snippets.setdefault(k, []).append(
                                {"file": rel, "start": open_snippets.pop((rel, k)), "end": n}
                            )
    return vuln_lines, snippets


def build_answer_key(src_root):
    challenges = load_challenges(src_root)
    known = {c["key"] for c in challenges}
    vuln_lines, snippets = find_markers(src_root, known)
    for v in vuln_lines:
        v["in_scan_scope"] = in_scope(v["file"])
    for c in challenges:
        locs = [v for v in vuln_lines if c["key"] in v["keys"]]
        c["code_locations"] = [
            {"file": v["file"], "line": v["line"], "in_scan_scope": v["in_scan_scope"]} for v in locs
        ]
        c["snippets"] = snippets.get(c["key"], [])
        c["static_ground_truth_in_scope"] = any(v["in_scan_scope"] for v in locs)

    try:
        commit = subprocess.run(
            ["git", "-C", src_root, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        commit = None
    with open(os.path.join(src_root, "package.json"), encoding="utf-8") as fh:
        version = json.load(fh).get("version")

    return {
        "juice_shop_version": version,
        "source_commit": commit,
        "summary": {
            "challenges": len(challenges),
            "disabled_in_docker": sum(c["disabled_in_docker"] for c in challenges),
            "with_code_location": sum(bool(c["code_locations"]) for c in challenges),
            "with_code_location_in_scan_scope": sum(c["static_ground_truth_in_scope"] for c in challenges),
            "vuln_lines": len(vuln_lines),
            "vuln_lines_in_scan_scope": sum(v["in_scan_scope"] for v in vuln_lines),
        },
        "challenges": challenges,
        "vuln_lines": vuln_lines,
    }


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    key = build_answer_key(sys.argv[1])
    os.makedirs(sys.argv[2], exist_ok=True)
    out = os.path.join(sys.argv[2], "answer_key.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(key, fh, indent=1, ensure_ascii=False)
    print(json.dumps(key["summary"]), "->", out)
