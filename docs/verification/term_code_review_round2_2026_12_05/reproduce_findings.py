"""Reproduce four review findings using temporary books, without GUI or API."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.book_format_migration import BookFormatMigration
from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import BookStateMutation, upsert_alias_rule
from src.application.candidate_store import CandidateStore
from src.application.term_consistency import PlanRow
from src.application.term_history_plan import build_history_plan
from src.application.term_policy_sets import (
    build_inherited_repair_preview,
    confirm_inherited_rule_repair,
)
from src.application.term_scoped_check import build_scoped_check
from src.domain.book_glossary import BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument, TermCandidate


def reproduce(root: Path) -> list[dict[str, object]]:
    registry = BookRegistry(root / "books")
    results: list[dict[str, object]] = []

    context = registry.resolve_or_create("txt", source_path=root / "inherited.txt")
    store, runtime = context.glossary_store(), context.runtime_store()
    try:
        BookStateMutation(store, runtime).commit(
            lambda d: replace(d, consistency=replace(d.consistency, enabled=True))
        )
        rule = GlossaryRule("Alice", "New", "en")
        row = PlanRow(0, "row-1", "Alice smiled.", "Old smiled.", language="en")
        preview = build_inherited_repair_preview(
            language="en", rows=(row,), book_rules=(), inherited_rules=(rule,), mode_enabled=True
        )
        receipt = confirm_inherited_rule_repair(store=store, runtime=runtime, preview=preview)
        assert receipt.committed
        pending = next(iter(store.load().consistency.pending_sync_changes.values()))
        retired = {rule.key: pending.retired_targets}
        full = build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=(row,),
            rules=(rule,),
            runtime_path=None,
            runtime_store=runtime,
            retired_targets=retired,
        ).plan
        scoped = build_scoped_check(
            book_id=context.book_id,
            rows=(row,),
            rules_for_language=lambda _: (rule,),
            runtime=runtime,
            retired_targets=retired,
        ).plan
        outputs = [p.apply(row.target) for p in scoped.patches]
        results.append(
            {
                "issue": 1,
                "input": row.target,
                "retired_targets": list(pending.retired_targets),
                "full_history_complete": full.history_complete,
                "full_outputs": [p.apply(row.target) for p in full.patches],
                "ui_scoped_outputs": outputs,
                "contract_violation": bool(outputs and "smiled" not in outputs[0]),
            }
        )
    finally:
        runtime.close()

    context = registry.resolve_or_create("txt", source_path=root / "external.txt")
    store, runtime = context.glossary_store(), context.runtime_store()
    try:
        external = BookGlossaryDocument(
            entities=upsert_alias_rule(
                (),
                source="Alice",
                target="New",
                language="en",
                origin="user_edit",
                variants=("Ally",),
            )
        )
        path = root / "external.json"
        path.write_text(json.dumps(external.to_dict()), encoding="utf-8")
        migration = BookFormatMigration(context)
        imported = migration.import_external_changes(path, runtime=runtime, accept=True)
        state = store.load().consistency
        results.append(
            {
                "issue": 2,
                "applied": imported.applied,
                "pending_count": len(state.pending_sync_changes),
                "requires_full_check": state.requires_full_check,
                "observed_ref": state.last_observed_effective_rules_ref,
                "contract_violation": imported.applied
                and not state.pending_sync_changes
                and not state.requires_full_check,
            }
        )
        changes = []
        current = store.load()
        variants = current.with_entities(
            (
                replace(
                    current.entities[0],
                    rules=(replace(current.entities[0].rules[0], target_variants=("Alicia",)),),
                ),
            )
        )
        for name, document in (("deletion", BookGlossaryDocument()), ("variants", variants)):
            path.write_text(json.dumps(document.to_dict()), encoding="utf-8")
            preview = migration.preview_external_changes(path)
            receipt = migration.import_external_changes(path, runtime=runtime, accept=True)
            changes.append(
                {
                    "change": name,
                    "differences": list(preview.rule_differences),
                    "applied": receipt.applied,
                    "changed_rules": receipt.changed_rules,
                }
            )
        results.append(
            {
                "issue": 3,
                "changes": changes,
                "retained_variants": list(store.load().entities[0].rules[0].target_variants),
                "contract_violation": all(not c["differences"] for c in changes),
            }
        )

        candidates = CandidateStore(context.directory)
        candidate = TermCandidate("candidate-1", "Alice").with_draft(
            "en", "Human draft", origin="user_edit"
        )
        candidates.save(CandidateDocument(candidates=(candidate,), suggestion_language="en"))
        before = candidates.candidates_path.read_bytes()
        exported = migration.export_legacy_copy(
            root / "legacy",
            project_id="0123456789abcdef",
            source_text="Alice smiled.",
            target_text="Old smiled.",
            candidate_language="en",
        )
        candidate_files = list(exported.destination.rglob("term_candidates.json"))
        results.append(
            {
                "issue": 4,
                "exported_files": list(exported.exported_files),
                "candidate_files": len(candidate_files),
                "source_candidates_unchanged": candidates.candidates_path.read_bytes() == before,
                "contract_violation": not candidate_files,
            }
        )
    finally:
        runtime.close()
    return results


if __name__ == "__main__":
    with TemporaryDirectory(prefix="term-review-round2-") as temporary:
        for finding in reproduce(Path(temporary)):
            print(json.dumps(finding, sort_keys=True))
