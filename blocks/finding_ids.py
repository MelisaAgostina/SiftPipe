"""
blocks/finding_ids.py

A stable identity for each static (B3) finding, so a dynamic result can say
exactly which code finding it tested. Before this, B3 findings had no id at
all and B9 guessed the link from a shared CWE/OWASP category or similar text,
which could assign a result to the wrong finding when several shared a type.

The id is derived from where the finding is (file + line) and what it is
(vulnerability label), nothing else, so re-deriving it later gives the same
value. New B3 runs also save it as `finding_id`; saved runs from before this
existed have none, so it is derived on the fly and they stay unchanged on disk.
"""

import hashlib


def static_finding_id(finding):
    saved = finding.get("finding_id")
    if saved:
        return saved
    file = str(finding.get("file") or "").replace("\\", "/").strip().lower()
    line = str(finding.get("line") if finding.get("line") is not None else "").strip()
    vulnerability = " ".join(str(finding.get("vulnerability") or "").lower().split())
    digest = hashlib.sha1(f"{file}|{line}|{vulnerability}".encode()).hexdigest()
    return f"sf-{digest[:12]}"
