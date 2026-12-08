"""A book-only menu check cannot complete effective-rule synchronization."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_consistency import PlanRow
from src.application.term_history_plan import build_history_plan
from src.application.term_pending_overflow import all_pending
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.book_consistency import OpenRun, PendingSyncChange
from src.domain.book_glossary import BookAliasRule, BookEntity
from src.domain.glossary import GlossaryRule
from src.ui.main_window import MainWindow
from tests.test_term_guidance_repairs_2026_12_06 import PumpRoot


@pytest.fixture
def legacy_book(tmp_path, monkeypatch):
    monkeypatch.setattr("src.domain.book_consistency.MAX_PENDING_SYNC_CHANGES", 1)
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice Bob"
    )
    store = context.glossary_store()
    saver = BookSaveCoordinator(context)
    BookStateMutation(store, saver.runtime).commit(
        lambda book: replace(
            book,
            entities=(BookEntity("alice", rules=(BookAliasRule("Alice", "New", "en"),)),),
            consistency=replace(
                book.consistency,
                enabled=True,
                requires_full_check=True,
                last_checked_signature="last-effective-check",
                last_check_summary={"rows_checked": 77},
                review_index_ref="check:old-effective-check",
                pause_reason="interrupted",
                pending_sync_changes={
                    key: PendingSyncChange(key, language=language)
                    for key, language in (("Bob\x1fen", "en"), ("Carol\x1fen", "en"))
                },
                open_runs={"interrupted": OpenRun("interrupted", language="en")},
            ),
        )
    )
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.STORAGE_PREVIEW)
    window._document = TranslationDocument()
    window._document.replace(["Alice Bob"], ["New OldBob"], seeds=(RowSeed("r", language="en"),))
    window._book_context = context
    window._book_save_coordinator = saver
    window._book_glossary_store_for_state = lambda: store
    window._effective_glossary_rules = lambda language=None: (
        *store.load().confirmed_rules(),
        GlossaryRule("Bob", "NewBob", "en"),
    )
    window.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    window._autosave = SimpleNamespace(state="CLEAN")
    window.translation_controller = SimpleNamespace(is_translating=False)
    window._term_sync_paused = True
    window._term_consistency_coordinator = Mock()
    window._set_term_ui_state = Mock()
    window.update_status = Mock()
    window.root = PumpRoot(window._document)
    rows = window._document.metadata_snapshot(None)
    targets = tuple(window._document.target_lines())
    saver.prepare_snapshot("saved", target_lines=targets, row_payload=rows)
    saver.commit(
        save_token="saved",
        generation=window._document.version,
        target_lines=targets,
        row_payload=rows,
    )
    window._document.clear_dirty()
    window._last_term_save = (context.book_id, window._document, window._document.version)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    yield context, store, saver, window
    worker = getattr(window, "_term_cache_worker", None)
    if worker is not None:
        worker.join(timeout=5)
    saver.close()


def plan_for(legacy_book, *, legacy):
    context, store, saver, window = legacy_book
    row = window._document.row(0)
    return build_history_plan(
        book_id=context.book_id,
        language="en",
        rows=(PlanRow(0, row.row_id, row.source, row.target, language="en"),),
        rules=window._effective_glossary_rules(),
        check_rules=store.load().confirmed_rules() if legacy else None,
        runtime_path=context.runtime_db_path,
        runtime_store=saver.runtime,
    ).plan


@pytest.mark.parametrize("check_only", [False, True])
@pytest.mark.parametrize("cached", [False, True])
def test_legacy_entry_keeps_durable_work_and_effective_signature(legacy_book, check_only, cached):
    context, store, saver, window = legacy_book
    legacy_plan = plan_for(legacy_book, legacy=True)
    effective_plan = plan_for(legacy_book, legacy=False)
    assert legacy_plan.is_fully_synced
    assert not effective_plan.is_fully_synced and effective_plan.retranslation_indices == (0,)
    before = store.load()
    assert before.consistency.pending_overflow_ref
    pending = all_pending(before.consistency, context.history_dir)
    if cached:
        key, durable = window._term_completed_check_key(before, "en", legacy=True)
        assert durable
        window._term_completed_plan_cache = (
            window._document,
            window._document.version,
            key,
            legacy_plan,
        )
    if check_only:
        window._start_term_consistency_repair(legacy=True, check_only=True)
    else:
        window.run_book_term_recheck()
    window.root.pump_until(lambda: not window._term_plan_busy)
    assert window._last_term_plan.is_fully_synced
    assert store.load() == before
    assert all_pending(store.load().consistency, context.history_dir) == pending
    assert not getattr(window, "_term_cache_worker", None)
    assert window._term_sync_paused
    window._term_consistency_coordinator.resume.assert_not_called()
    status = window.update_status.call_args.args[0]
    assert "本书规则" in status and "保留" in status
    assert "已完成全文术语同步" not in status
    saver.close()
    assert context.glossary_store().load() == before
    assert all_pending(context.glossary_store().load().consistency, context.history_dir) == pending


def test_legacy_record_guard_precedes_all_storage_and_cache_access():
    window = MainWindow.__new__(MainWindow)
    window._book_glossary_store_for_state = Mock(side_effect=AssertionError("no legacy write"))
    assert not window._record_term_check(None, None, applied=0, legacy=True)
    window._book_glossary_store_for_state.assert_not_called()


def test_effective_check_still_clears_work_only_after_violations_are_resolved(legacy_book):
    context, store, saver, window = legacy_book
    incomplete = plan_for(legacy_book, legacy=False)
    assert not window._record_term_check(store.load(), incomplete, applied=0)
    assert all_pending(store.load().consistency, context.history_dir)
    window._document.update_target(0, "New NewBob")
    targets = tuple(window._document.target_lines())
    rows = window._document.metadata_snapshot(None)
    saver.prepare_snapshot("repaired", target_lines=targets, row_payload=rows)
    saver.commit(
        save_token="repaired",
        generation=window._document.version,
        target_lines=targets,
        row_payload=rows,
    )
    window._document.clear_dirty()
    window._last_term_save = (context.book_id, window._document, window._document.version)
    complete = plan_for(legacy_book, legacy=False)
    assert complete.is_fully_synced
    assert window._record_term_check(store.load(), complete, applied=0)
    state = store.load().consistency
    assert not all_pending(state, context.history_dir)
    assert not state.open_runs and not state.requires_full_check
    assert state.last_checked_signature == complete.signature
