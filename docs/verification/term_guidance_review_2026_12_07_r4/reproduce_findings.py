"""Read-only review probes: application writes stay inside TemporaryDirectory."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation
from src.application.candidate_confirmation import adopt_candidate
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_history_plan import build_history_plan
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.term_candidate import CandidateDocument, SuggestionState, TermCandidate
from src.ui.main_window import MainWindow


def candidate_refresh(root: Path) -> dict:
    context = BookRegistry(root / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    saver = BookSaveCoordinator(context)
    try:
        candidates = CandidateStore(context.directory)
        candidate = TermCandidate(id="c1", source="Alice").with_ai_suggestion(
            "zh", SuggestionState(target="艾丽斯", revision=1, source="ai")
        )
        candidates.save(CandidateDocument(source_fingerprint="fp", candidates=(candidate,)))
        observed = candidates.load()
        updated = replace(
            observed,
            candidates=(candidate.with_ai_suggestion(
                "zh", SuggestionState(target="爱丽丝", revision=2, source="ai")
            ),),
            document_revision=observed.document_revision + 1,
        )
        candidates.save(updated)
        result = adopt_candidate(
            candidates=candidates, expected=observed, books=context.glossary_store(),
            runtime=saver.runtime, candidate_id="c1", language="zh", source="Alice",
            target="艾丽斯", expected_input_revision=0,
        )
        saved = candidates.load().candidates[0]
        rules = context.glossary_store().load().confirmed_rules()
        return {
            "case": "batch_adoption_after_ai_refresh",
            "accepted_stale_input": result.rule_committed,
            "current_suggestion": saved.effective_target_for("zh"),
            "published_target": rules[0].target if rules else None,
            "candidate_status": saved.status,
            "confirmed_languages": saved.confirmed_languages,
        }
    finally:
        saver.close()


def empty_rules(root: Path) -> dict:
    context = BookRegistry(root / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice", clipboard_target="艾丽斯"
    )
    saver = BookSaveCoordinator(context)
    try:
        book = BookStateMutation(context.glossary_store(), saver.runtime).commit(
            lambda doc: replace(doc, consistency=replace(doc.consistency, enabled=True))
        ).document
        document = TranslationDocument()
        document.replace(["Alice"], ["艾丽斯"], seeds=(RowSeed(language="zh"),))
        from src.application.term_consistency import PlanRow
        row = document.row(0)
        plan = build_history_plan(
            book_id=context.book_id, language="zh", rules=(),
            rows=(PlanRow(0, row.row_id, row.source, row.target, language="zh"),),
            runtime_store=saver.runtime, runtime_path=None,
        ).plan
        window = MainWindow.__new__(MainWindow)
        window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
        window._document = document
        window._book_context = context
        window._book_save_coordinator = saver
        window._autosave = SimpleNamespace(state="CLEAN")
        window._last_term_save = (context.book_id, document, document.version)
        window.translation_controller = SimpleNamespace(is_translating=False)
        window._ensure_global_glossary_readable = Mock()
        window._term_completed_check_key = Mock(return_value=("", False))
        window._set_term_ui_state = Mock()
        window.root = None
        window.update_status = Mock()
        with patch("src.ui.main_window.messagebox.showinfo"):
            window._finish_term_consistency_plan(book, plan)
        return {
            "case": "empty_effective_rules",
            "is_fully_synced": plan.is_fully_synced,
            "status": window.update_status.call_args.args[0],
            "ui_phase": window._set_term_ui_state.call_args.args[0],
        }
    finally:
        saver.close()


def yield_with_autosave_disabled(root: Path) -> dict:
    document = TranslationDocument()
    document.replace(["Alice"], ["Old"])
    document.update_target(0, "New", manually_edited=True)
    window = MainWindow.__new__(MainWindow)
    window._document = document
    window._table_loading = False
    window._unsaved_edits = True
    window.config_manager = SimpleNamespace(get_app_config=lambda: {"auto_save": False})
    window.file_importer = SimpleNamespace(
        current_target_path=root / "target.txt", session=SimpleNamespace(mark_dirty=Mock())
    )
    window.translation_controller = SimpleNamespace(is_translating=False)
    def mark_dirty(**_kwargs):
        window._autosave.state = "DIRTY"

    def complete_save(**_kwargs):
        document.clear_dirty()
        window._autosave.state = "CLEAN"
        return True

    window._autosave = SimpleNamespace(
        state="CLEAN",
        set_save_paths=Mock(),
        mark_dirty=Mock(side_effect=mark_dirty),
        flush=Mock(side_effect=complete_save),
    )
    window._acquire_book_write_lease = Mock(return_value=True)
    window._release_book_write_if_idle = Mock(return_value=True)
    window._set_save_status = Mock()
    window.update_status = Mock()
    result = window.save_and_yield_book_write()
    return {
        "case": "explicit_save_and_yield_when_autosave_disabled",
        "succeeded": result,
        "save_requested": window._autosave.mark_dirty.called,
        "lease_release_requested": window._release_book_write_if_idle.called,
        "document_dirty": document.has_dirty_rows,
        "status": window.update_status.call_args.args[0],
    }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    with TemporaryDirectory(prefix="term-review-r4-") as directory:
        root = Path(directory)
        for probe in (candidate_refresh, empty_rules, yield_with_autosave_disabled):
            print(json.dumps(probe(root / probe.__name__), ensure_ascii=False))
