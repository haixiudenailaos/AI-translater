"""Isolated review probes; no application data, Tk windows, or model requests.

These assertions capture the defects observed by the review, not fixed behavior.
Run from the repository root: python docs/verification/term_guidance_review_2026_12_06/audit_probe.py
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation
from src.application.candidate_confirmation import adopt_candidate, reconcile_adoption_receipts
from src.application.candidate_store import CandidateStore
from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.application.term_history_plan import build_history_plan
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.book_consistency import PendingSyncChange
from src.domain.book_glossary import BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.ui.main_window import MainWindow


def probe_format_rollback(root: Path) -> dict[str, object]:
    registry = BookRegistry(root / "books")
    context = registry.resolve_or_create(
        "clipboard", clipboard_source="Alice", clipboard_target="old"
    )
    legacy = {"schema_version": 1, "revision": 0, "entities": []}
    context.glossary_path.write_text(json.dumps(legacy), encoding="utf-8")
    store = context.glossary_store()
    book = BookGlossaryDocument(book_id=context.book_id)
    store.save(
        replace(
            book,
            consistency=replace(
                book.consistency,
                enabled=True,
                pending_sync_changes={
                    "Alice\x1fzh": PendingSyncChange(
                        rule_key="Alice\x1fzh", language="zh", retired_targets=("old",)
                    )
                },
            ),
        )
    )
    # A real completed body/metadata generation rules out an empty-book special case.
    document = TranslationDocument()
    document.replace(["Alice"], ["old"], seeds=(RowSeed("format-row", language="zh"),))
    initial_save = BookSaveCoordinator(context)
    try:
        initial_save.prepare("review-seed")
        (context.directory / "clipboard_target.txt").write_text("old", encoding="utf-8")
        initial_save.commit(
            save_token="review-seed",
            generation=document.version,
            target_lines=("old",),
            row_payload=document.metadata_snapshot(),
        )
    finally:
        initial_save.close()
    publication = json.loads((context.directory / "format_publication.json").read_text())
    with context.runtime_store() as runtime:
        BookStateMutation(store, runtime).commit(
            lambda doc: replace(
                doc, consistency=replace(doc.consistency, pause_reason="legitimate change")
            )
        )
    receipt_updated = (
        publication["published_digest"]
        == hashlib.sha256(context.glossary_path.read_bytes()).hexdigest()
    )
    context.glossary_path.write_text(json.dumps(legacy), encoding="utf-8")
    reopened = registry.book(context.book_id)
    assert reopened is not None
    coordinator = BookSaveCoordinator(reopened)
    try:
        accepted = coordinator.reconcile_reopen(("old",))
        assert store.load() is not None
        BookStateMutation(store, coordinator.runtime).commit(
            lambda doc: replace(doc, consistency=replace(doc.consistency, enabled=True))
        )
        rewritten = store.load()
        assert rewritten is not None
        result = {
            "normal_save_receipt_updated": receipt_updated,
            "schema_rollback_reopen_accepted": accepted,
            "completed_generation_verified": coordinator.verified_reopen,
            "book_id_after_toggle": rewritten.book_id,
            "pending_after_toggle": len(rewritten.consistency.pending_sync_changes),
        }
        assert not receipt_updated and accepted and not rewritten.book_id
        assert not rewritten.consistency.pending_sync_changes
        return result
    finally:
        coordinator.close()


def probe_cached_cancellation(root: Path) -> dict[str, object]:
    context = BookRegistry(root / "books").resolve_or_create("clipboard", clipboard_source="Alice")
    calls = []
    with context.runtime_store() as runtime:
        kwargs = dict(
            book_id=context.book_id,
            language="zh",
            rows=tuple(PlanRow(i, f"row-{i}", "Alice", "old", False, "zh") for i in range(100_000)),
            rules=(GlossaryRule("Alice", "new", "zh"),),
            runtime_path=context.runtime_db_path,
            runtime_store=runtime,
        )
        build_history_plan(**kwargs)
        started = time.perf_counter()
        result = build_history_plan(**kwargs, cancelled=lambda: calls.append(True) or True)
        elapsed = time.perf_counter() - started
        assert not calls and result.plan.history_complete
        return {
            "cancel_checks": len(calls),
            "returned_complete_despite_cancel": result.plan.history_complete,
            "retranslation_rows": len(result.plan.retranslation_indices),
            "cancelled_call_seconds": round(elapsed, 6),
        }


def probe_superseded_adoption_receipt(root: Path) -> dict[str, object]:
    context = BookRegistry(root / "books").resolve_or_create("clipboard", clipboard_source="Alice")
    candidates = CandidateStore(context.directory)
    candidates.save(
        CandidateDocument(
            candidates=(TermCandidate("c1", "Alice").with_draft("zh", "first", origin="user"),)
        )
    )
    with context.runtime_store() as runtime:
        kwargs = dict(
            candidates=candidates,
            books=context.glossary_store(),
            runtime=runtime,
            candidate_id="c1",
            language="zh",
            source="Alice",
        )
        # Only the acknowledgment cleanup fails; both candidate and rule saves succeed.
        with patch("src.application.candidate_confirmation._clear_book_receipt"):
            first = adopt_candidate(**kwargs, expected=candidates.load(), target="first")
        previous = candidates.load()
        assert previous is not None
        candidates.save(
            replace(
                previous,
                candidates=(previous.candidates[0].with_draft("zh", "second", origin="user"),),
                document_revision=previous.document_revision + 1,
            )
        )
        second = adopt_candidate(**kwargs, expected=candidates.load(), target="second")
        count = reconcile_adoption_receipts(candidates, context.glossary_store(), runtime)
        book = context.glossary_store().load()
        assert book is not None
        remaining = len(book.consistency.unacknowledged_candidate_adoptions)
        assert first.rule_committed and second.rule_committed and count == 0 and remaining == 1
        return {
            "both_adoptions_committed": True,
            "reconciled": count,
            "remaining_receipts": remaining,
        }


def probe_patch_callback(root: Path) -> dict[str, object]:
    context = BookRegistry(root / "books").resolve_or_create("clipboard", clipboard_source="Alice")
    coordinator = BookSaveCoordinator(context)
    try:
        BookStateMutation(context.glossary_store(), coordinator.runtime).commit(
            lambda doc: replace(doc, consistency=replace(doc.consistency, enabled=True))
        )
        count = 10_000
        document = TranslationDocument()
        document.replace(
            ["Alice"] * count,
            ["旧译"] * count,
            seeds=tuple(RowSeed(f"r{i}", language="zh") for i in range(count)),
        )
        plan = build_term_consistency_plan(
            book_id=context.book_id,
            language="zh",
            rows=tuple(PlanRow(i, f"r{i}", "Alice", "旧译", False, "zh") for i in range(count)),
            rules=(GlossaryRule("Alice", "新译", "zh"),),
            retired_targets={("Alice", "zh"): ("旧译",)},
        )
        window = MainWindow.__new__(MainWindow)
        window._book_context = context
        window._document = document
        window._book_save_coordinator = coordinator
        # Omit unrelated preflight diagnostics; retain real journal, mutation, and writes.
        window._ensure_global_glossary_readable = lambda: None
        window._ensure_term_storage_writable = lambda: None
        started = time.perf_counter()
        result = window._apply_term_patches_with_history(document, plan.patches)
        elapsed = time.perf_counter() - started
        assert result["applied"] == count
        return {"rows": count, "synchronous_seconds": round(elapsed, 6), "result": result}
    finally:
        coordinator.close()


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="term-guidance-review-") as directory:
        root = Path(directory)
        results = {
            "format_rollback": probe_format_rollback(root / "format"),
            "cached_cancellation": probe_cached_cancellation(root / "cancel"),
            "superseded_adoption_receipt": probe_superseded_adoption_receipt(root / "receipt"),
            "patch_callback": probe_patch_callback(root / "patch"),
        }
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
