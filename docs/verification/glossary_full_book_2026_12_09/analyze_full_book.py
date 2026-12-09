"""Exhaustive term/row audit and exported EPUB text verification; no network."""

# ruff: noqa: E402

from __future__ import annotations

import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path
from zipfile import ZipFile

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from bs4 import BeautifulSoup

from src.application.glossary_matching import GlossaryMatcher, match_target
from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.domain.book_glossary import BookGlossaryDocument

out = Path(sys.argv[1]).resolve()
prior = json.loads((out / "report.json").read_text(encoding="utf-8"))
rows = json.loads((out / "final_rows.json").read_text(encoding="utf-8"))
book = BookGlossaryDocument.from_dict(
    json.loads((out / "generated_glossary.json").read_text(encoding="utf-8"))
)
rules = book.confirmed_rules()
matcher = GlossaryMatcher(rule.source for rule in rules)
by_source = {rule.source: rule for rule in rules}
counts = defaultdict(Counter)
hits = []
for i, row in enumerate(rows):
    for source in matcher.find(row["source"]):
        rule = by_source[source]
        result = match_target(
            row["target"],
            rule.target,
            target_language="zh",
            mode=rule.target_match_mode,
            variants=rule.target_variants,
        )
        counts[source][result.state.value] += 1
        hits.append(
            {
                "index": i,
                "source_term": source,
                "expected_target": rule.target,
                "state": result.state.value,
                "confirmed": result.confirmed,
                "source": row["source"],
                "target": row["target"],
            }
        )
plan = build_term_consistency_plan(
    book_id=book.book_id,
    language="zh",
    rows=[
        PlanRow(
            i,
            row["row_id"],
            row["source"],
            row["target"],
            row["manually_edited"],
            row["target_language"],
            row["metadata_revision"],
            row["edit_revision"],
        )
        for i, row in enumerate(rows)
    ],
    rules=rules,
    max_details=100000,
)
(out / "exhaustive_audit.json").write_text(
    json.dumps(asdict(plan), ensure_ascii=False, indent=2), encoding="utf-8"
)
(out / "term_occurrences.json").write_text(
    json.dumps(hits, ensure_ascii=False, indent=2), encoding="utf-8"
)
(out / "term_coverage.json").write_text(
    json.dumps(
        {r.source: {"target": r.target, "counts": counts[r.source]} for r in rules},
        ensure_ascii=False,
        indent=2,
    ),
    encoding="utf-8",
)


def canonical(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", text))


with ZipFile(prior["exported_epub"]) as archive:
    documents = []
    for name in archive.namelist():
        if not name.lower().endswith((".html", ".xhtml", ".htm")):
            continue
        soup = BeautifulSoup(archive.read(name), "xml")
        # Ruby readings are not part of the visible base text being translated.
        for reading in soup.find_all(["rt", "rp"]):
            reading.decompose()
        documents.append(soup.get_text())
    all_text = "\n".join(canonical(text) for text in documents)
missing = [
    i
    for i, row in enumerate(rows)
    if row["target"].strip() and canonical(row["target"]) not in all_text
]
summary = {
    "rows_checked": len(rows),
    "rules_checked": len(rules),
    "terms_with_source_hits": len(counts),
    "matched_term_row_pairs": len(hits),
    "confirmed_pairs": sum(h["confirmed"] for h in hits),
    "states": dict(Counter(h["state"] for h in hits)),
    "production_plan": dict(plan.summary),
    "fully_synced": plan.is_fully_synced,
    "export_targets_not_found": missing,
    "terms_with_unconfirmed_hits": {
        source: dict(counts[source])
        for source in counts
        if any(h["source_term"] == source and not h["confirmed"] for h in hits)
    },
}
(out / "analysis_summary.json").write_text(
    json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
)
print(json.dumps(summary, ensure_ascii=False, indent=2))
