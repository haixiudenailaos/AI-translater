"""Reproduce the two guidance-audit findings using temporary books only.

Run from the repository root:
    .venv/Scripts/python.exe docs/verification/term_guidance_audit_2026_12_07/reproduce_findings.py

This script prints observed results; it does not call an online translation API.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation, find_alias_rule
from src.application.glossary_usage_store import UsageSnapshotBuilder
from src.application.term_consistency import PlanRow
from src.application.term_group_undo import undo_term_change_group
from src.application.term_history_plan import build_history_plan
from src.application.term_rule_changes import prepare_rule_transition
from src.application.term_sync_history import TermChangeGroupEntry, TermSyncHistory
from src.application.translation_document import TranslationDocument
from src.domain.book_glossary import BookAliasRule
from src.domain.glossary import GlossaryRule
from src.ui.glossary_window import GlossaryWindow


def probe_old_batch_releases_new_policy(root: Path) -> dict:
    context = BookRegistry(root / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice", clipboard_target="Old"
    )
    store = context.glossary_store()
    window = GlossaryWindow.__new__(GlossaryWindow)
    rows = [PlanRow(0, "r", "Alice", "Old", language="en")]
    inherited = GlossaryRule("Alice", "Inherited", "en")
    with_saver = BookSaveCoordinator(context)
    try:
        runtime = with_saver.runtime
        # The batch is frozen while the book override is still active.
        old_rule = BookAliasRule("Alice", "Old", "en", origin="user_edit")
        BookStateMutation(store, runtime).commit(
            lambda doc: prepare_rule_transition(
                doc,
                replace(
                    window._upsert_book_rule(old_rule, "term", document=doc),
                    consistency=replace(doc.consistency, enabled=True),
                ),
                global_rules=(inherited,),
                runtime=runtime,
                rows=rows,
            )
        )
        digest, node = UsageSnapshotBuilder(runtime).node_for_rules((old_rule.to_glossary_rule(),))
        # The user removes the override before the old batch is committed/saved.
        BookStateMutation(store, runtime).commit(
            lambda doc: prepare_rule_transition(
                doc,
                window._delete_book_rule("Alice", "en", document=doc),
                global_rules=(inherited,),
                runtime=runtime,
                rows=rows,
            )
        )
        ref = store.load().consistency.forward_only_policies_ref
        protected_before = runtime.load_immutable_set(ref)
        with_saver.prepare("old-batch-save")
        outcome = with_saver.commit(
            save_token="old-batch-save",
            generation=1,
            target_lines=("Old",),
            row_payload=(("r", 0, "Alice", "Old", "en", "machine", False, 0, 0),),
            usage_payload=(
                (
                    "r",
                    "en",
                    "old-batch",
                    digest,
                    1,
                    ("Alice",),
                    hashlib.sha256(b"Alice").hexdigest(),
                    hashlib.sha256(b"Old").hexdigest(),
                    0,
                    0,
                ),
            ),
            batch_payload=(("old-batch", "normal-run", 1, 1, digest, "en", "chat", ""),),
            snapshot_nodes=(node,) if node else (),
        )
        new_ref = store.load().consistency.forward_only_policies_ref
        protected_after = runtime.load_immutable_set(new_ref) if new_ref else frozenset()
        plan = build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=rows,
            rules=(inherited,),
            retired_targets={("Alice", "en"): ("Old",)},
            protected=protected_after,
            runtime_store=runtime,
            runtime_path=context.runtime_db_path,
        ).plan
        return dict(
            case="old_batch_releases_new_policy",
            policy_before=len(protected_before),
            policy_after=len(protected_after),
            saved=outcome.manifest_published,
            next_patches=len(plan.patches),
            next_retranslate=plan.retranslation_indices,
            history_complete=plan.history_complete,
            history_unknown=plan.history_unknown_indices,
        )
    finally:
        with_saver.close()


def probe_rule_aba_undo(root: Path) -> dict:
    context = BookRegistry(root / "books").resolve_or_create("clipboard", clipboard_source="Alice")
    store = context.glossary_store()
    window = GlossaryWindow.__new__(GlossaryWindow)
    saver = BookSaveCoordinator(context)
    try:

        def change(target: str, operation: str = ""):
            rule = BookAliasRule("Alice", target, "en", origin="user_edit", operation_id=operation)
            return (
                BookStateMutation(store, saver.runtime)
                .commit(lambda doc: window._upsert_book_rule(rule, "term", document=doc))
                .document
            )

        initial = change("A")
        first = change("B", "original-group")
        before_rule = find_alias_rule(initial.entities, "Alice", "en")[1]
        expected_rule = find_alias_rule(first.entities, "Alice", "en")[1]
        history = TermSyncHistory(context.history_dir)
        group = TermChangeGroupEntry(
            group_id="original-group",
            created_at=datetime.now(timezone.utc).isoformat(),
            status="committed",
            book_id=context.book_id,
            rule_changes=(("Alice", "en", "A", "B"),),
            rule_before=(before_rule.to_dict(),),
            rule_after=(expected_rule.to_dict(),),
        )
        history.record_group(group)
        change("A")
        current = change("B")
        later = find_alias_rule(current.entities, "Alice", "en")[1]
        result = undo_term_change_group(
            document=TranslationDocument(),
            entry=group,
            store=store,
            runtime=saver.runtime,
            history=history,
        )
        actual = find_alias_rule(store.load().entities, "Alice", "en")[1]
        return dict(
            case="rule_aba_undo",
            rule_equal_after_later_edits=later == expected_rule,
            original_entity_revision=first.entities[0].execution_revision,
            later_entity_revision=current.entities[0].execution_revision,
            restored_rules=result.restored_rules,
            failed_rules=result.failed_rules,
            final_target=actual.target,
        )
    finally:
        saver.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="term-guidance-review-") as temporary:
        root = Path(temporary)
        print(json.dumps(probe_old_batch_releases_new_policy(root / "policy"), ensure_ascii=False))
        print(json.dumps(probe_rule_aba_undo(root / "aba"), ensure_ascii=False))
