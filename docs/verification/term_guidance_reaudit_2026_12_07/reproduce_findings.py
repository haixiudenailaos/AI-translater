"""Local audit counterexamples; uses temporary books and never calls an API."""

import json
import statistics
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import BookStateMutation
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_consistency import (
    PlanRow,
    build_term_consistency_plan,
    rule_execution_digest,
)
from src.application.term_group_undo import redo_term_change_group, undo_term_change_group
from src.application.term_rule_changes import prepare_rule_transition
from src.application.term_run_guard import repair_attempt_entry
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.book_glossary import BookAliasRule, BookEntity
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CANDIDATE_STATUS_CONFIRMED, CandidateDocument, TermCandidate
from src.ui.glossary_window import GlossaryWindow


def emit(case, **values):
    print(json.dumps({"case": case, **values}, ensure_ascii=False))


def candidate_runtime_fallback(root):
    context = BookRegistry(root / "books").resolve_or_create("clipboard", clipboard_source="Alice")
    candidates = CandidateStore(context.directory)
    candidates.save(CandidateDocument(candidates=(TermCandidate("c", "Alice"),)))
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.window = object()
    window.book_store = context.glossary_store()
    window._book_document = window.book_store.load()
    window._book_loaded = True
    window._candidate_store = candidates
    window._candidate_document = candidates.load()
    window._selected_candidate_ids = lambda: ["c"]
    window._current_target_language = lambda: "zh"
    window._suggestions_usable_for = lambda language: True
    window.candidate_target_var = SimpleNamespace(get=lambda: "爱丽丝")
    window.book_runtime_provider = Mock(side_effect=RuntimeError("runtime unavailable"))
    window.book_write_guard = Mock(side_effect=RuntimeError("storage recovery required"))
    window._scope = SimpleNamespace(get=lambda: "global")
    window._render_candidates = Mock()
    with (
        patch("src.ui.glossary_window.messagebox.showwarning"),
        patch("src.ui.glossary_window.messagebox.showerror") as errors,
    ):
        window._apply_candidate_status(CANDIDATE_STATUS_CONFIRMED)
    book = window.book_store.load()
    candidate = candidates.load().candidates[0]
    assert book.confirmed_rules()[0].target == "爱丽丝"
    assert not window.book_write_guard.called
    assert not book.consistency.pending_sync_changes
    assert candidate.state_for("zh").adoption_receipt is None
    emit(
        "candidate_runtime_fallback",
        rule_published=True,
        guard_called=window.book_write_guard.called,
        pending=len(book.consistency.pending_sync_changes),
        receipt=candidate.state_for("zh").adoption_receipt,
        errors=errors.call_count,
    )


def inverse_budget(root):
    context = BookRegistry(root / "books").resolve_or_create("clipboard", clipboard_source="Alice")
    doc = TranslationDocument()
    doc.replace(
        ["Alice"],
        ["旧错译"],
        seeds=[RowSeed(row_id="r0", language="zh", language_source="machine")],
    )
    digest = rule_execution_digest((GlossaryRule("Alice", "爱丽丝", "zh"),))
    history = TermSyncHistory(context.history_dir)
    with context.runtime_store() as runtime:
        before = replace(doc.row(0))
        assert runtime.reserve_term_attempts(
            (repair_attempt_entry(before, "zh", digest),), "paid-run"
        )
        doc.update_term_translation(0, "新错译", target_language="zh")
        row = doc.row(0)
        runtime.carry_term_attempts((repair_attempt_entry(row, "zh", digest),), "paid-run")
        used_before = runtime.available_term_attempts((repair_attempt_entry(row, "zh", digest),))[0]
        group = TermChangeGroupEntry(
            group_id="g",
            created_at="2026-12-07T00:00:00+00:00",
            status="committed",
            book_id=context.book_id,
            source_language="zh",
            propagated_rows=(
                MetadataRowChange(
                    row_id="r0",
                    index=0,
                    before_language="zh",
                    after_language="zh",
                    before_source="machine",
                    after_source="machine",
                    before_revision=before.metadata_revision,
                    after_revision=row.metadata_revision,
                    before_edit_revision=before.edit_revision,
                    after_edit_revision=row.edit_revision,
                    before_target=before.target,
                    after_target=row.target,
                    rule_keys=("Alice\x1fzh",),
                ),
            ),
        )
        history.record_group(group)
        undone = undo_term_change_group(
            document=doc,
            entry=group,
            store=context.glossary_store(),
            runtime=runtime,
            history=history,
        )
        redone = redo_term_change_group(
            document=doc,
            entry=group,
            store=context.glossary_store(),
            runtime=runtime,
            history=history,
        )
        free_after = runtime.available_term_attempts(
            (repair_attempt_entry(doc.row(0), "zh", digest),)
        )[0]
        assert undone.applied_rows == redone.applied_rows == 1
        assert not used_before and free_after
        emit(
            "inverse_resets_budget",
            available_before=used_before,
            available_after=free_after,
            target=doc.row(0).target,
            edit_revision=doc.row(0).edit_revision,
            original_receipts=runtime._connection.execute(
                "SELECT COUNT(*) FROM term_attempts"
            ).fetchone()[0],
        )


def readoption_keeps_policy(root):
    context = BookRegistry(root / "books").resolve_or_create("clipboard", clipboard_source="Alice")
    store = context.glossary_store()
    initial = store.load()
    store.save(
        initial.with_entities(
            (BookEntity(id="e", label="Alice", rules=(BookAliasRule("Alice", "旧译", "zh"),)),)
        )
    )
    inherited = (GlossaryRule("Alice", "新译", "zh"),)
    rows = (
        PlanRow(index=0, row_id="r0", source="Alice", target="旧译", language="zh", manual=False),
    )
    with context.runtime_store() as runtime:
        mutation = BookStateMutation(store, runtime)
        mutation.commit(
            lambda current: prepare_rule_transition(
                current,
                current.with_entities(()),
                global_rules=inherited,
                runtime=runtime,
                rows=rows,
            )
        )
        protected_ref = store.load().consistency.forward_only_policies_ref
        assert protected_ref
        entity = BookEntity(id="new", label="Alice", rules=(BookAliasRule("Alice", "新译", "zh"),))
        mutation.commit(
            lambda current: prepare_rule_transition(
                current,
                current.with_entities((entity,)),
                global_rules=inherited,
                runtime=runtime,
                rows=rows,
            )
        )
        current = store.load()
        policies = runtime.load_immutable_set(current.consistency.forward_only_policies_ref)
        plan = build_term_consistency_plan(
            book_id=context.book_id,
            language="zh",
            rows=rows,
            rules=current.confirmed_rules(),
            protected=policies,
            retired_targets={("Alice", "zh"): ("旧译",)},
        )
        assert current.consistency.forward_only_policies_ref == protected_ref
        assert (
            plan.protected_indices == (0,) and not plan.patches and not plan.retranslation_indices
        )
        emit(
            "readoption_keeps_forward_policy",
            local_rule=current.confirmed_rules()[0].target,
            protected=plan.protected_indices,
            patches=len(plan.patches),
            retranslation=plan.retranslation_indices,
        )


def freeze_cost():
    doc = TranslationDocument()
    count = 100_000
    doc.replace(
        [f"Alice chapter {i}" for i in range(count)], [f"爱丽丝，第{i}章。" for i in range(count)]
    )
    samples = []
    sizes = []
    for _ in range(5):
        started = time.perf_counter()
        generation, targets = doc.snapshot_targets()
        metadata = doc.metadata_snapshot()
        samples.append(round((time.perf_counter() - started) * 1000, 3))
        sizes.append(len(metadata))
        del targets, metadata
    emit(
        "unbounded_autosave_freeze",
        rows_per_callback=sizes,
        milliseconds=samples,
        median_ms=statistics.median(samples),
        generation=generation,
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="term-guidance-audit-") as temporary:
        root = Path(temporary)
        candidate_runtime_fallback(root / "candidate")
        inverse_budget(root / "budget")
        readoption_keeps_policy(root / "policy")
    freeze_cost()
