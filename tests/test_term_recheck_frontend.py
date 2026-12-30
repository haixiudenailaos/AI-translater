"""Event-pump regressions for automatic term repairs, without network requests."""

import threading
from dataclasses import replace
from unittest.mock import Mock

import pytest

from src.application.autosave import AutosaveCoordinator
from src.application.term_sync_history import TermChangeGroupEntry, TermSyncHistory
from src.application.translation_events import TranslationEventKind, TranslationProgressEvent
from src.ui.tk_event_pump import TkTranslationEventPump
from src.ui.translation_event_mailbox import TranslationEventMailbox
from tests.test_term_guidance_repairs_2026_12_06 import book as book_fixture
from tests.test_term_guidance_repairs_2026_12_06 import patch_window
from tests.test_term_review_repairs import controller_for

book = book_fixture


def repair_events(win):
    c = controller_for(win)
    win.translation_controller = c
    c._mailbox = TranslationEventMailbox()
    c._event_pump = TkTranslationEventPump(win.root, c._mailbox, c._render_event)
    c._term_prepare_write_callback = win._prepare_term_translation_writes
    c._table_adapter = Mock()
    c._streaming_preview_rows = set()
    c.progress_var = Mock()
    c.schedule_save = Mock()
    c._continue_missing_indices = [2, 0, 1]
    c._dispatch_terminal_event = Mock()
    c._stop_liveness_ticker = Mock()
    c.is_translating = True
    run = c._new_run_id("term_recheck", write_indices=[2, 0, 1])
    rules = win._effective_glossary_rules()
    for start, values in ((0, ("New 2", "New 0")), (2, ("New 1",))):
        c._mailbox.publish(
            TranslationProgressEvent(
                run,
                TranslationEventKind.BATCH_COMPLETED,
                start,
                len(values),
                0,
                50,
                translated_lines=values,
                glossary_rule_objects=rules,
            )
        )
    c._mailbox.publish(
        TranslationProgressEvent(run, TranslationEventKind.RUN_COMPLETED, 0, 0, 3, 100)
    )
    c._event_pump.start()
    return c


@pytest.mark.parametrize("action", ["accept", "edit", "stop", "switch", "rule", "failure"])
def test_slow_journal_yields_to_input_and_revalidates_before_writing(book, monkeypatch, action):
    win, _ = patch_window(book, 3)
    ui = threading.get_ident()
    started, release = threading.Event(), threading.Event()
    real_stage = TermSyncHistory.stage_groups

    def slow_stage(history, groups):
        assert threading.get_ident() != ui
        started.set()
        assert release.wait(5)
        if action == "failure":
            raise OSError("disk full")
        return real_stage(history, groups)

    monkeypatch.setattr(TermSyncHistory, "stage_groups", slow_stage)
    controller = repair_events(win)
    doc = win._document
    try:
        win.root.pump_until(started.is_set)
        click = Mock()
        win.root.after(0, click)
        win.root.pump_until(lambda: click.called)
        assert doc.target_lines() == ["Old"] * 3
        assert controller._mailbox.pending_terminal_count() == 2
        controller._dispatch_terminal_event.assert_not_called()
        controller._table_adapter.apply_target_updates.assert_not_called()
        if action == "edit":
            doc.update_target(0, "Human", manually_edited=True)
        elif action == "stop":
            controller.stop_translation()
        elif action == "switch":
            controller.invalidate_session()
        elif action == "rule":
            store = book[1]
            original = store.load()
            entity = original.entities[0]
            edited = replace(entity, rules=(replace(entity.rules[0], target="Latest"),))
            store.save(original.with_entities((edited,)))
    finally:
        release.set()
    if action == "switch":
        book[2].term_commit_worker.close()
        assert not controller._mailbox.has_pending()
        controller._dispatch_terminal_event.assert_not_called()
    else:
        win.root.pump_until(lambda: controller._dispatch_terminal_event.called)
        controller._dispatch_terminal_event.assert_called_once()
    controller._event_pump.close()
    if action in ("accept", "edit"):
        assert doc.target_lines() == ["Human" if action == "edit" else "New 0", "New 1", "New 2"]
        assert controller._table_adapter.apply_target_updates.call_count == 2
        receipt = next(iter(win._pending_term_groups.values()))[-1]
        assert [row.index for row in receipt.propagated_rows] == (
            [2, 1] if action == "edit" else [2, 0, 1]
        )
    else:
        assert doc.target_lines() == ["Old"] * 3
        assert not getattr(win, "_pending_term_groups", {})
        assert not any(g.propagated_rows for g in TermSyncHistory(book[0].history_dir).groups())
        if action == "failure":
            assert win._term_sync_paused


def test_staged_journal_cannot_overwrite_a_later_edit(book):
    history = TermSyncHistory(book[0].history_dir)
    group = TermChangeGroupEntry("a", "", "prepared")
    history.record_group(group)
    publish = history.stage_groups((replace(group, status="committed"),))
    TermSyncHistory(history.directory).record_group(replace(group, failure_reason="changed"))
    assert not publish()
    assert history.find_group("a").failure_reason == "changed"
    assert not list(history.directory.glob("*.tmp"))


@pytest.mark.parametrize("conflict", ["none", "journal", "busy"])
def test_autosave_stages_receipts_off_tk_and_publishes_only_current_generation(
    book, monkeypatch, conflict
):
    from src.infrastructure import atomic_file

    win, _ = patch_window(book, 3)
    win.translation_controller._result_target_language = "en"
    doc = win._document
    attach = win._prepare_term_translation_writes("repair", {0: "New"})
    doc.update_term_translation(0, "New", target_language="en")
    attach()
    history = TermSyncHistory(book[0].history_dir)
    ui = threading.get_ident()
    stages = []
    real_stage = TermSyncHistory.stage_groups

    def stage(instance, groups):
        stages.append(threading.get_ident())
        return real_stage(instance, groups)

    monkeypatch.setattr(TermSyncHistory, "stage_groups", stage)
    results = []
    autosave = AutosaveCoordinator(
        doc, Mock(), Mock(), win.root.after, results.append, metadata_hook=book[2]
    )
    autosave.set_save_paths(book[0].directory / "clipboard_target.txt", None)
    autosave.receipt_provider = win._freeze_term_receipts
    win._autosave = autosave
    autosave.mark_dirty(source="flush")
    win.root.pump_until(lambda: bool(results))
    result = results[0]
    assert result.metadata_succeeded and result.succeeded
    assert len(stages) == 1 and stages[0] != ui
    assert history.latest_undoable_group() is None
    if conflict != "none":
        with monkeypatch.context() as patch:
            if conflict == "journal":
                history.record_group(TermChangeGroupEntry("other", "", "prepared"))
            else:
                busy = Mock(side_effect=PermissionError("busy"))
                patch.setattr(atomic_file.os, "replace", busy)
            patch.setattr(TermSyncHistory, "record_groups", Mock(side_effect=AssertionError))
            assert not win._commit_saved_term_groups(result.generation, result.publish_receipts)
            if conflict == "busy":
                busy.assert_called_once()
        assert win._pending_term_groups
        assert history.latest_undoable_group() is None
        win.root.pump_until(lambda: len(results) == 2)
        result = results[1]
        assert len(stages) == 2 and stages[1] != ui
        assert result.metadata_succeeded and result.succeeded
    assert win._commit_saved_term_groups(result.generation, result.publish_receipts)
    assert history.latest_undoable_group().status == "committed"
    if conflict == "journal":
        assert history.find_group("other") is not None
    assert not win._pending_term_groups
    autosave.close()
