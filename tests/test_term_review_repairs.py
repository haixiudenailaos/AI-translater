"""End-to-end regressions for the eight term-consistency review findings."""

from __future__ import annotations

from collections import deque
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_write_lease import BookWriteLeaseService, WriteLeaseConflict
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_activity import encode_rules
from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.application.term_consistency_coordinator import TermConsistencyCoordinator
from src.application.term_history_plan import HistoryPlanResult
from src.application.translation_document import TranslationDocument
from src.core.queue_scheduler import QueuePolicy, QueueTaskState, QueueTranslationCoordinator
from src.domain.book_consistency import ConsistencyState, PendingSyncChange
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.ui.main_window import MainWindow
from src.ui.translation_controller import TranslationController


@pytest.fixture
def win(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice arrived."
    )
    store = context.glossary_store()
    store.save(
        BookGlossaryDocument(
            book_id=context.book_id,
            entities=(
                BookEntity(
                    id="alice",
                    label="Alice",
                    rules=(BookAliasRule("Alice", "New", "en", retired_targets=("Old",)),),
                ),
            ),
            consistency=ConsistencyState(enabled=True, allow_manual_term_patches=True),
        )
    )
    runtime = context.runtime_store()
    result = MainWindow.__new__(MainWindow)
    result.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    result._document = TranslationDocument()
    result._document.replace(["Alice arrived."], ["Old arrived."])
    result._document.annotate_target_language(0, "en")
    result._book_context = context
    result._book_save_coordinator = SimpleNamespace(runtime=runtime)
    result._book_glossary_store_for_state = lambda: store
    result._effective_glossary_rules = lambda language=None: store.load().confirmed_rules()
    result._acquire_book_write_lease = Mock(return_value=True)
    result._release_book_write_lease = Mock()
    result._schedule_save_to_target = Mock()
    result._refresh_rows_after_group_restore = Mock()
    result.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    result.config_manager = SimpleNamespace(
        get_app_config=lambda: {"target_language": "en"},
    )
    result.translation_controller = SimpleNamespace(
        is_translating=False,
        _current_mode=None,
        _current_run_id=None,
        _result_target_language="en",
        _committing_rules_json="[]",
        retranslate_indices=Mock(return_value=True),
        stop_translation=Mock(),
    )
    result._autosave = SimpleNamespace(state="CLEAN")
    result._term_consistency_coordinator = TermConsistencyCoordinator(document=result._document)
    result.update_status = Mock()
    result.root = SimpleNamespace(after=Mock())
    result._last_term_save = None
    result._term_run_bindings = {}
    result._term_controller_runs = {}
    result._term_finished_runs = {}
    result._term_committed_rows = {}
    result._term_requested_rows = {}
    yield result
    runtime.close()


def plan(win, *, manual=False, rules=None):
    row = win._document.row(0)
    return build_term_consistency_plan(
        book_id=win._book_context.book_id,
        language="en",
        rows=[
            PlanRow(
                0,
                row.row_id,
                row.source,
                row.target,
                manual,
                row.target_language,
                row.metadata_revision,
            )
        ],
        rules=rules or win._effective_glossary_rules(),
        retired_targets={("Alice", "en"): ("Old",)},
        allow_manual_patches=True,
    )


def immediate_history(monkeypatch):
    class Thread:
        def __init__(self, *, target, **kwargs):
            self.target = target

        def start(self):
            self.target()

    def build(**kwargs):
        return HistoryPlanResult(
            build_term_consistency_plan(
                book_id=kwargs["book_id"],
                language=kwargs["language"],
                rows=kwargs["rows"],
                rules=kwargs["rules"],
                retired_targets=kwargs["retired_targets"],
                allow_manual_patches=kwargs["allow_manual_patches"],
            ),
            {},
        )

    monkeypatch.setattr("src.ui.main_window.threading.Thread", Thread)
    monkeypatch.setattr("src.application.term_history_plan.build_history_plan", build)


def test_revoke_manual_permission_during_background_scan(win, monkeypatch):
    win._document.update_target(0, "Old arrived.", manually_edited=True)
    callbacks = deque()
    win.root.after = lambda ms, callback: callbacks.append(callback)
    immediate_history(monkeypatch)
    win._start_term_consistency_repair(auto=True)
    store = win._book_glossary_store_for_state()
    old = store.load()
    store.save(
        replace(
            old,
            consistency=replace(
                old.consistency,
                allow_manual_term_patches=False,
            ),
        )
    )
    callbacks.popleft()()
    assert win._document.row(0).target == "Old arrived."
    assert not win._term_plan_busy
    assert (
        "权限" in win.update_status.call_args.args[0]
        or "保护" in win.update_status.call_args.args[0]
    )


def test_manual_patch_rechecks_permission_at_actual_write(win):
    win._document.update_target(0, "Old arrived.", manually_edited=True)
    old_plan = plan(win, manual=True)
    store = win._book_glossary_store_for_state()
    old = store.load()
    store.save(replace(old, consistency=replace(old.consistency, allow_manual_term_patches=False)))
    with pytest.raises(RuntimeError, match="权限"):
        win._apply_term_patches_with_history(win._document, old_plan.patches)
    assert win._document.row(0).target == "Old arrived."


def test_stop_sync_cancels_paid_controller_and_rejects_late_commit(win):
    controller = win.translation_controller
    controller.is_translating = True
    controller._current_mode = "term_recheck"
    win.stop_term_sync()
    controller.stop_translation.assert_called_once()
    assert win._term_sync_paused
    assert win._term_consistency_coordinator._closed


def test_explicit_repair_after_stop_resumes_same_book(win, monkeypatch):
    win.stop_term_sync()
    win._finish_term_consistency_plan = Mock()
    callbacks = deque()
    win.root.after = lambda ms, callback: callbacks.append(callback)
    immediate_history(monkeypatch)
    win._start_term_consistency_repair(auto=False)
    callbacks.popleft()()
    assert not win._term_consistency_coordinator._closed
    assert not win._term_sync_paused
    win._finish_term_consistency_plan.assert_called_once()


def test_stop_keeps_lock_until_terminal_and_save(win):
    win._document.update_target(0, "changed")
    win.translation_controller.is_translating = True
    win._stop_translation_with_lease()
    win._release_book_write_lease.assert_not_called()
    win.translation_controller.is_translating = False
    win._autosave.state = "SAVING"
    assert not win._release_book_write_if_idle()
    win._autosave.state = "CLEAN"
    assert not win._release_book_write_if_idle()
    win._document.clear_dirty()
    assert win._release_book_write_if_idle()


def test_failed_flush_does_not_yield_or_claim_saved(win):
    win.flush_pending_save = Mock(return_value=False)
    assert not win.save_and_yield_book_write()
    win._release_book_write_lease.assert_not_called()
    assert "未让出" in win.update_status.call_args.args[0]


def test_clean_autosave_does_not_hide_dirty_document(win):
    win._document.update_target(0, "changed")
    assert not win.flush_pending_save()
    win._document.clear_dirty()
    assert win.flush_pending_save()


def controller_for(win, *, enabled=True, protocol="openai_chat", injection=True):
    controller = TranslationController.__new__(TranslationController)
    controller.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    controller._document = win._document
    controller._current_run_id = None
    controller._current_mode = None
    controller._get_session_id = lambda: "session"
    controller.get_book_context = lambda: win._book_context
    controller.config_manager = SimpleNamespace(
        get_app_config=lambda: {"target_language": "en", "glossary_injection_enabled": injection},
        get_api_config=lambda: {"translation_protocol": protocol},
        get_glossary_rules=lambda language: (),
    )
    controller.translator = SimpleNamespace(
        get=lambda: SimpleNamespace(api=None),
        stop=Mock(),
    )
    controller.status_updater = Mock()
    controller._set_control_states = Mock()
    controller.is_translating = False
    controller._term_consistency_enabled = lambda: enabled
    controller._term_commit_callback = None
    controller._on_retranslated = Mock()
    return controller


@pytest.mark.parametrize("protocol", ["hunyuan_mt", "unknown", "future_protocol"])
@pytest.mark.parametrize("mode", ["full", "selected", "missing", "retranslate", "term_recheck"])
def test_unsupported_protocol_cannot_begin_enhanced_request(win, protocol, mode):
    controller = controller_for(win, protocol=protocol)
    controller._term_run_start_callback = Mock()
    assert controller._begin_run(mode) is None
    controller._term_run_start_callback.assert_not_called()
    assert not controller.is_translating


def test_unsupported_protocol_still_allows_explicit_mode_off(win):
    controller = controller_for(win, enabled=False, protocol="hunyuan_mt")
    assert controller._begin_run("full")


@pytest.mark.parametrize("mode", ["full", "selected", "missing", "retranslate", "term_recheck"])
def test_every_text_mode_registers_before_worker_dispatch(win, mode):
    controller = controller_for(win)
    controller._term_run_start_callback = win._on_text_run_start
    win.translation_controller = controller
    run = controller._begin_run(mode)
    assert run
    durable = win._book_glossary_store_for_state().load().consistency.open_runs
    assert win._term_controller_runs[run] in durable


def test_open_run_write_failure_prevents_start(win, monkeypatch):
    controller = controller_for(win)
    controller._term_run_start_callback = win._on_text_run_start
    win.translation_controller = controller
    monkeypatch.setattr(
        "src.application.book_state_mutation.BookStateMutation.commit",
        Mock(side_effect=OSError("disk full")),
    )
    assert controller._begin_run("full") is None
    assert not controller.is_translating


def test_forced_injection_guard_uses_book_rules_even_global_setting_off(win):
    controller = controller_for(win, injection=False)
    controller._new_run_id("term_recheck")
    controller._committing_rules_json = encode_rules((GlossaryRule("Alice", "New", "en"),))
    store = win._book_glossary_store_for_state()
    old = store.load()
    entity = old.entities[0]
    store.save(
        old.with_entities((replace(entity, rules=(replace(entity.rules[0], target="Latest"),)),))
    )
    assert controller._apply_to_document({0: "New arrived."}) == {}
    assert win._document.row(0).target == "Old arrived."


def test_book_only_rule_is_not_rejected_by_global_only_guard(win):
    controller = controller_for(win, injection=True)
    controller._new_run_id("term_recheck")
    controller._committing_rules_json = encode_rules((GlossaryRule("Alice", "New", "en"),))
    assert controller._apply_to_document({0: "New arrived."}) == {0: "New arrived."}


def test_new_relevant_rule_after_empty_injection_rejects_old_repair(win):
    controller = controller_for(win)
    controller._new_run_id("term_recheck")
    controller._committing_rules_json = "[]"
    assert controller._apply_to_document({0: "Old arrived."}) == {}


def test_unrelated_rule_change_does_not_reject_valid_repair(win):
    controller = controller_for(win)
    controller._new_run_id("term_recheck")
    controller._committing_rules_json = encode_rules(
        (
            GlossaryRule("Alice", "New", "en"),
            GlossaryRule("Bob", "OldBob", "en"),
        )
    )
    assert controller._apply_to_document({0: "New arrived."}) == {0: "New arrived."}


def test_late_payload_is_not_accepted_after_stop(win):
    controller = controller_for(win)
    controller._new_run_id("full")
    controller.is_translating = True
    controller._revert_streaming_preview = Mock()
    controller._stop_liveness_ticker = Mock()
    controller.progress_var = SimpleNamespace(set=Mock())
    controller.schedule_save = Mock()
    controller.stop_translation()
    assert controller._apply_to_document({0: "Late arrived."}) == {}
    assert win._document.row(0).target == "Old arrived."


@pytest.mark.parametrize("payload", ["", "[]", "old"])
def test_ordinary_commit_keeps_translation_and_persists_pending(win, payload):
    controller = controller_for(win)
    controller._term_run_start_callback = win._on_text_run_start
    controller._term_commit_callback = win._on_term_rows_committed
    win.translation_controller = controller
    controller._begin_run("full")
    controller._committing_rules_json = (
        encode_rules((GlossaryRule("Alice", "Old", "en"),)) if payload == "old" else payload
    )
    assert controller._apply_to_document({0: "Wrong arrived."}) == {0: "Wrong arrived."}
    state = win._book_glossary_store_for_state().load().consistency
    assert state.requires_full_check
    assert "Alice\x1fen" in state.pending_sync_changes
    assert state.open_runs


def test_commit_validation_preserves_existing_group_receipt(win):
    store = win._book_glossary_store_for_state()
    old = store.load()
    change = PendingSyncChange(
        "Alice\x1fen",
        language="en",
        change_group="original",
        retired_targets=("Older",),
        attempts=1,
    )
    store.save(replace(old, consistency=old.consistency.merge_pending(change)))
    controller = controller_for(win)
    controller._term_run_start_callback = win._on_text_run_start
    controller._term_commit_callback = win._on_term_rows_committed
    win.translation_controller = controller
    controller._begin_run("full")
    controller._committing_rules_json = "[]"
    controller._apply_to_document({0: "Wrong arrived."})
    assert store.load().consistency.pending_sync_changes["Alice\x1fen"] == change


def test_unrelated_rule_cannot_reset_paid_row_budget(win):
    win._document.update_target(0, "Wrong arrived.")
    first = plan(win)
    assert first.retranslation_indices == (0,)
    assert win._begin_term_open_run("en", first.signature, plan=first)
    assert not win._begin_term_open_run("en", first.signature, plan=first)
    store = win._book_glossary_store_for_state()
    old = store.load()
    store.save(
        old.with_entities(
            (
                *old.entities,
                BookEntity(
                    id="bob",
                    label="Bob",
                    rules=(BookAliasRule("Bob", "Bob", "en"),),
                ),
            )
        )
    )
    second = plan(win)
    assert first.rules_digest != second.rules_digest
    assert not win._begin_term_open_run("en", second.signature, plan=second)
    # Even a changed machine output is in the same user/rule revision budget.
    win._document.update_target(0, "Still wrong arrived.")
    assert not win._begin_term_open_run("en", plan(win).signature, plan=plan(win))


def test_finished_run_requires_saved_final_recheck(win):
    controller = controller_for(win)
    controller._term_run_start_callback = win._on_text_run_start
    controller._term_commit_callback = win._on_term_rows_committed
    win.translation_controller = controller
    run = controller._begin_run("full")
    controller._committing_rules_json = encode_rules(win._effective_glossary_rules())
    controller._apply_to_document({0: "New arrived."})
    durable_run = win._term_controller_runs[run]
    win._on_text_run_finished(run, SimpleNamespace(is_cancelled=False, is_failed=False), "full")
    assert durable_run in win._book_glossary_store_for_state().load().consistency.open_runs
    win._document.clear_dirty()
    win._last_term_save = (win._book_context.book_id, win._document, win._document.version)
    win._record_term_check(win._book_glossary_store_for_state().load(), plan(win), applied=0)
    assert durable_run not in win._book_glossary_store_for_state().load().consistency.open_runs


def test_queue_conflict_waits_without_attempt_and_resumes_after_release(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("Alice", encoding="utf-8")
    output = tmp_path / "source_译文.txt"
    holder = BookWriteLeaseService().acquire(output, "main editor")
    coordinator = QueueTranslationCoordinator(
        Mock(),
        policy=QueuePolicy(max_active_tasks=1),
        file_handler=Mock(),
        epub_processor=Mock(),
    )
    prepared = []

    def prepare(slot):
        prepared.append(slot.task_id)
        slot.start_requested = False
        slot.state = QueueTaskState.READY

    coordinator._prepare_attempt_locked = prepare
    try:
        assert coordinator.add_task(
            "blocked", str(source), source.name, "txt", None, ["Alice"], [""]
        )
        coordinator._cmd_start_task("blocked")
        slot = coordinator._tasks["blocked"]
        assert slot.state == QueueTaskState.PENDING
        assert "main editor" in slot.wait_reason
        assert not slot.attempt_id and slot.engine is None and slot.limiter is None
        assert not coordinator.save_task_now("blocked")
        assert not coordinator.update_task_line("blocked", 0, "Do not write")
        # A waiting book does not consume the only model task slot.
        other = tmp_path / "other.txt"
        assert coordinator.add_task("other", str(other), other.name, "txt", None, ["Bob"], [""])
        coordinator._cmd_start_task("other")
        assert prepared == ["other"]
        coordinator._activate_pending_tasks_locked()
        assert not coordinator.update_task_line("blocked", 0, "Must still stay read-only")
        assert not coordinator.save_task_now("blocked")
        coordinator._tasks["other"].state = QueueTaskState.COMPLETED
        output.write_text("Saved by main editor", encoding="utf-8")
        coordinator._file_handler.read_file.return_value = "Saved by main editor"
        holder.release()
        slot.lease_retry_at = 0
        coordinator._activate_pending_tasks_locked()
        assert slot.target_lines == ["Saved by main editor"]
        assert slot.completed_indices == {0}
        assert prepared == ["other", "blocked"]
        assert slot.wait_reason == ""
    finally:
        holder.release()
        coordinator.close()


def test_queue_output_permission_error_requires_explicit_retry(tmp_path, monkeypatch):
    source = tmp_path / "source.txt"
    coordinator = QueueTranslationCoordinator(
        Mock(), policy=QueuePolicy(max_active_tasks=1), file_handler=Mock(), epub_processor=Mock()
    )
    original_acquire = BookWriteLeaseService.acquire
    prepared = Mock()
    denied = Mock(side_effect=PermissionError("access denied"))
    monkeypatch.setattr(BookWriteLeaseService, "acquire", denied)
    monkeypatch.setattr(coordinator, "_prepare_attempt_locked", prepared)
    try:
        assert coordinator.add_task("blocked", str(source), source.name, "txt", None, ["A"], [""])
        denied.reset_mock()
        coordinator._cmd_start_task("blocked")
        slot = coordinator._tasks["blocked"]
        assert slot.state == QueueTaskState.ERROR
        assert "access denied" in slot.error_message
        assert not slot.start_requested and not slot.wait_reason
        coordinator._activate_pending_tasks_locked()
        denied.assert_called_once()
        prepared.assert_not_called()

        monkeypatch.setattr(BookWriteLeaseService, "acquire", original_acquire)
        coordinator._cmd_start_task("blocked")
        prepared.assert_called_once_with(slot)
    finally:
        coordinator.close()


def test_cancel_waiting_queue_never_starts_request(tmp_path):
    source = tmp_path / "source.txt"
    output = tmp_path / "source_译文.txt"
    holder = BookWriteLeaseService().acquire(output, "main editor")
    coordinator = QueueTranslationCoordinator(
        Mock(),
        policy=QueuePolicy(),
        file_handler=Mock(),
        epub_processor=Mock(),
    )
    prepare = Mock()
    coordinator._prepare_attempt_locked = prepare
    try:
        assert coordinator.add_task(
            "blocked", str(source), source.name, "txt", None, ["Alice"], [""]
        )
        coordinator._cmd_start_task("blocked")
        coordinator._cmd_cancel_task("blocked")
        holder.release()
        coordinator._activate_pending_tasks_locked()
        prepare.assert_not_called()
        assert coordinator._tasks["blocked"].state == QueueTaskState.CANCELLED
    finally:
        holder.release()
        coordinator.close()


def test_failed_nested_write_acquire_does_not_remove_owner(tmp_path):
    service = BookWriteLeaseService()
    path = tmp_path / "output.txt"
    lease = service.acquire(path, "editor")
    try:
        with pytest.raises(WriteLeaseConflict):
            service.acquire(path, "another editor")
        assert service.holder(path) == "editor"
    finally:
        lease.release()


def test_own_machine_metadata_updates_do_not_block_same_run_commits(win):
    controller = controller_for(win)
    controller._new_run_id("full")
    assert controller._apply_to_document({0: "First arrived."})
    assert controller._apply_to_document({0: "Second arrived."})
    controller._document.annotate_target_language(0, "fr", overwrite=True)
    assert controller._apply_to_document({0: "Late arrived."}) == {}


def test_paid_machine_language_source_change_keeps_same_budget(win):
    win._document.update_target(0, "Wrong arrived.")
    first = plan(win)
    prepared = win._begin_term_open_run("en", first.signature, plan=first)
    assert prepared
    controller = controller_for(win)
    controller._term_run_start_callback = win._on_text_run_start
    controller._term_commit_callback = win._on_term_rows_committed
    win.translation_controller = controller
    win._prepared_term_open_run = prepared
    controller._begin_run("term_recheck")
    controller._committing_rules_json = encode_rules(win._effective_glossary_rules())
    before_revision = win._document.row(0).metadata_revision
    controller._apply_to_document({0: "Still wrong arrived."})
    assert win._document.row(0).metadata_revision > before_revision
    again = plan(win)
    assert not win._begin_term_open_run("en", again.signature, plan=again)


def test_known_empty_payload_is_distinct_from_missing_payload(win):
    controller = controller_for(win)
    controller._term_run_start_callback = win._on_text_run_start
    controller._term_commit_callback = win._on_term_rows_committed
    win.translation_controller = controller
    win._effective_glossary_rules = lambda language=None: ()
    controller._begin_run("full")
    controller._committing_rules_json = "[]"
    controller._apply_to_document({0: "Current arrived."})
    state = win._book_glossary_store_for_state().load().consistency
    assert not state.pending_sync_changes and not state.requires_full_check
    controller._committing_rules_json = ""
    controller._apply_to_document({0: "Current arrived."})
    assert win._book_glossary_store_for_state().load().consistency.requires_full_check


@pytest.mark.parametrize("mode", ["full", "selected", "missing", "retranslate", "term_recheck"])
def test_supported_protocol_registers_without_weakening_book_guard(win, mode):
    controller = controller_for(win, injection=False)
    controller._term_run_start_callback = win._on_text_run_start
    assert controller._begin_run(mode)
    assert win._book_glossary_store_for_state().load().consistency.open_runs
    if mode in ("retranslate", "term_recheck"):
        assert controller._write_glossary_runtime is controller._run_glossary_runtime


def test_final_check_does_not_clear_a_different_language_run(win):
    run = win._begin_term_open_run("fr", "french-run")
    win._term_finished_runs = {run: True}
    win._last_term_save = (win._book_context.book_id, win._document, win._document.version)
    win._document.clear_dirty()
    win._record_term_check(win._book_glossary_store_for_state().load(), plan(win), applied=0)
    assert run in win._book_glossary_store_for_state().load().consistency.open_runs


@pytest.mark.parametrize("allow_paid", [False, True])
def test_authorized_auto_repair_dispatches_sparse_rows_without_repeated_dialog(
    win, monkeypatch, allow_paid
):
    row = win._document.row(0)
    row.target = "An unrelated translation."
    planned = build_term_consistency_plan(
        book_id=win._book_context.book_id,
        language="en",
        rows=[PlanRow(0, row.row_id, row.source, row.target, False, "en", row.metadata_revision)],
        rules=win._effective_glossary_rules(),
    )
    assert planned.retranslation_indices == (0,)
    ask = Mock(side_effect=AssertionError("自动续行不应再次弹付费确认"))
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", ask)
    win._allow_paid_term_work = Mock(return_value=True)
    win._begin_term_open_run = Mock(return_value="run")
    win._record_term_check = Mock()
    win._watch_term_open_run = Mock()
    win._finish_term_consistency_plan(
        win._book_context.glossary_store().load(), planned, auto=True, allow_auto_paid=allow_paid
    )
    assert win.translation_controller.retranslate_indices.called is allow_paid
    ask.assert_not_called()


@pytest.mark.parametrize("switch_document", [False, True])
def test_authorized_auto_repair_survives_busy_free_plan_only_in_same_document(win, switch_document):
    scheduled = []
    win.root = SimpleNamespace(after=lambda delay, callback: scheduled.append(callback))
    win._term_plan_busy = True
    win._start_term_consistency_repair(auto=True, allow_auto_paid=True)
    assert len(scheduled) == 1
    win._start_term_consistency_repair(auto=True, allow_auto_paid=True)
    assert len(scheduled) == 1
    scheduled.pop()()
    assert len(scheduled) == 1
    if switch_document:
        win._document = TranslationDocument()
    win._term_plan_busy = False
    win._start_term_consistency_repair = Mock()
    scheduled.pop()()
    assert win._start_term_consistency_repair.called is not switch_document
    if not switch_document:
        win._start_term_consistency_repair.assert_called_once_with(auto=True, allow_auto_paid=True)
