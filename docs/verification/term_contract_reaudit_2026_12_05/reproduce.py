"""Contract audit probes; operates exclusively on temporary synthetic books."""

# ruff: noqa: E402

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import find_alias_rule, merge_term_change
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_group_undo import undo_term_change_group
from src.application.term_sync_history import TermChangeGroupEntry, TermSyncHistory
from src.application.translation_document import TranslationDocument
from src.application.translation_language_annotation import (
    annotate_language,
    finish_language_annotation,
    invert_language_annotation,
)
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.ui.glossary_window import GlossaryWindow


def annotation_redo(root):
    document = TranslationDocument()
    document.replace(["Alice", "Bob"], ["Alice translated", "Bob translated"])
    history = TermSyncHistory(root / "redo" / "sync_history")
    result = annotate_language(document, history, [0], "en")
    finish_language_annotation(history, result.operation_id)
    inverse = invert_language_annotation(
        document, history, history.latest_undoable_annotation(), kind="metadata_undo"
    )
    finish_language_annotation(history, inverse.operation_id)
    fresh = annotate_language(document, history, [1], "fr")
    finish_language_annotation(history, fresh.operation_id)
    redo = history.latest_redoable_annotation()
    applied = (
        invert_language_annotation(document, history, redo, kind="metadata_redo")
        if redo is not None
        else None
    )
    return {
        "old_redo_survived_new_annotation": redo is not None,
        "old_redo_applied_rows": len(applied.rows) if applied else 0,
    }


def annotation_large(root):
    document = TranslationDocument()
    document.replace([f"Source {i}" for i in range(100000)], ["Translated"] * 100000)
    history = TermSyncHistory(root / "large" / "sync_history")
    started = time.perf_counter()
    try:
        result = annotate_language(document, history, range(100000), "en")
        return {"rows": len(result.rows), "seconds": time.perf_counter() - started}
    except OSError as exc:
        return {
            "error": str(exc),
            "seconds": time.perf_counter() - started,
            "annotated_rows": sum(bool(document.row(i).target_language) for i in range(100000)),
        }


def epub_fork_history(root):
    registry = BookRegistry(root / "books")
    original = registry.resolve_or_create("epub", mapping_dir=root / "original")
    original_store = original.glossary_store()
    base = original_store.load()
    before = merge_term_change(
        base, source="Alice", target="Old", language="en", origin="user_edit"
    )
    after = merge_term_change(
        before, source="Alice", target="New", language="en", origin="user_edit"
    )
    original_store.save(after)
    prior = find_alias_rule(before.entities, "Alice", "en")[1]
    current = find_alias_rule(after.entities, "Alice", "en")[1]
    TermSyncHistory(original.history_dir).record_group(
        TermChangeGroupEntry(
            group_id="original-book-group",
            created_at=datetime.now(timezone.utc).isoformat(),
            status="committed",
            source_language="en",
            rule_changes=(("Alice", "en", "Old", "New"),),
            rule_before=(prior.to_dict(),),
            rule_after=(current.to_dict(),),
        )
    )
    copied = root / "copy"
    shutil.copytree(original.directory, copied)
    normal_error = ""
    try:
        registry.resolve_or_create("epub", mapping_dir=copied, conflict_policy="fork")
    except PermissionError as exc:
        normal_error = str(exc)

    # Isolate history ownership from the separate Windows connection-lifetime
    # defect. This patch affects this temporary synthetic probe only.
    import gc
    import sqlite3

    gc.collect()

    def close_after_backup(source, destination):
        with closing(sqlite3.connect(source)) as reader:
            with closing(sqlite3.connect(destination)) as writer:
                reader.backup(writer)

    with patch("src.application.book_registry._backup_runtime_db_consistent", close_after_backup):
        forked = registry.resolve_or_create("epub", mapping_dir=copied, conflict_policy="fork")
    history = TermSyncHistory(forked.history_dir)
    inherited = history.latest_undoable_group()
    document = TranslationDocument()
    document.replace([], [])
    with forked.runtime_store() as runtime:
        undone = (
            undo_term_change_group(
                document=document,
                entry=inherited,
                store=forked.glossary_store(),
                runtime=runtime,
                history=history,
            )
            if inherited is not None
            else None
        )
    value = find_alias_rule(forked.glossary_store().load().entities, "Alice", "en")[1].target
    return {
        "normal_fork_error": normal_error,
        "history_probe_isolated_connection_defect": True,
        "new_book_identity": forked.book_id != original.book_id,
        "old_group_selectable": inherited is not None,
        "old_group_restored_rules_in_new_book": undone.restored_rules if undone else 0,
        "new_book_target_after_old_undo": value,
    }


def ui_candidate_adoption(root):
    registry = BookRegistry(root / "candidate_books")
    context = registry.resolve_or_create("txt", source_path=root / "candidate.txt")
    books = context.glossary_store()
    books.save(
        merge_term_change(
            books.load(), source="Alice", target="Old", language="en", origin="user_edit"
        )
    )
    candidate = TermCandidate(id="candidate-one", source="Alice").with_draft(
        "en", "New", origin="user"
    )
    candidates = CandidateStore(context.directory)
    candidates.save(CandidateDocument(candidates=(candidate,)))
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._candidate_store = candidates
    window.book_store = books
    with context.runtime_store() as runtime:
        window._adopt_candidates_with_receipts(
            [candidate], {candidate.id: "New"}, "en", False, runtime
        )
    book = books.load()
    rule = find_alias_rule(book.entities, "Alice", "en")[1]
    return {
        "mode_enabled": book.consistency.enabled,
        "adopted_target": rule.target,
        "pending_count": len(book.consistency.pending_sync_changes),
        "retired_targets": rule.retired_targets,
        "binding_candidate_id": rule.candidate_id,
        "binding_operation_id": rule.operation_id,
        "binding_origin": rule.origin,
        "candidate_receipt_present": candidates.load()
        .candidates[0]
        .state_for("en")
        .adoption_receipt
        is not None,
    }


def main():
    with tempfile.TemporaryDirectory(prefix="term-contract-review-") as directory:
        root = Path(directory)
        probes = {
            "annotation_redo": annotation_redo,
            "epub_fork_history": epub_fork_history,
            "ui_candidate_adoption": ui_candidate_adoption,
            "annotation_large": annotation_large,
        }
        for name, probe in probes.items():
            try:
                result = probe(root)
            except Exception as exc:
                result = {"probe_error": repr(exc)}
            print(json.dumps({"probe": name, "result": result}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
