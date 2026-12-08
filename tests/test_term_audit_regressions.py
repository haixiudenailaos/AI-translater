"""2026-12-04 审核发现的生产保存、规则变更和恢复回归。"""

from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.autosave import CLEAN, SAVE_FAILED, AutosaveCoordinator
from src.application.book_format_migration import BookFormatMigration
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator, load_row_seeds
from src.application.book_state_mutation import (
    BookStateMutation,
    with_pending_change,
)
from src.application.book_write_lease import BookWriteLeaseService
from src.application.candidate_confirmation import adopt_candidate, reconcile_adoption_receipts
from src.application.candidate_store import CandidateStore
from src.application.document_state_store import DocumentStateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_consistency import PlanRow, forward_policy_key
from src.application.term_history_plan import build_history_plan
from src.application.term_rule_changes import prepare_rule_transition
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.book_consistency import OpenRun, PendingSyncChange
from src.domain.book_glossary import BookAliasRule, BookEntity
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import (
    CANDIDATE_STATUS_CONFIRMED,
    CandidateDocument,
    SuggestionState,
    TermCandidate,
)
from src.infrastructure.book_runtime_store import BatchRecord, RowMetadata, UsageRecord
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow, _LazyEpubTranslationWriter, _LazyTextFileWriter
from src.ui.translation_controller import TranslationController
from src.utils.file_handler import FileHandler
from tests.test_autosave_coordinator import FakeEpubProcessor, FakeRoot
from tests.test_cell_edit_command import _window


@pytest.fixture
def saved_window(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._book_registry = registry
    window._book_context = context
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["old"], seeds=[RowSeed("row", language="zh")])
    window._document.update_target(0, "new", manually_edited=True)
    window._book_save_coordinator = BookSaveCoordinator(context)
    window._table_loading = False
    window._disable_auto_save = False
    window.config_manager = SimpleNamespace(get_app_config=lambda: {"auto_save": False})
    window.root = FakeRoot()
    window.update_status = Mock()
    window._set_save_status = Mock()
    window._commit_term_inverse = Mock()
    window._commit_language_annotations = Mock()
    window._unsaved_edits = True
    session = SimpleNamespace(mark_dirty=Mock(), mark_clean=Mock(), dirty=True)
    window.file_importer = SimpleNamespace(
        current_target_path=None, current_mapping_dir=None, session=session
    )

    def update_path(path):
        window.file_importer.current_target_path = path

    window.file_importer.update_session_target_path = update_path
    window.translation_controller = SimpleNamespace(
        is_translating=False, _backup_existing_output=Mock()
    )
    service = SimpleNamespace(get=lambda: FileHandler())
    window._autosave = AutosaveCoordinator(
        window._document,
        _LazyTextFileWriter(service, lambda: tuple(window._book_write_lease or ())),
        FakeEpubProcessor(),
        window.root.after,
        window._on_save_result,
        window.root.after_cancel,
        window._book_save_coordinator,
    )
    window._autosave.mark_full_metadata_pending()
    yield window
    window._autosave.close()
    window._book_save_coordinator.close()
    window._release_book_write_lease()


@pytest.mark.parametrize("epub", [False, True])
def test_lazy_writer_borrows_actual_main_window_lease(tmp_path, epub):
    path = tmp_path / "out.txt"
    writer = Mock()
    service = SimpleNamespace(get=lambda: writer)
    lease = BookWriteLeaseService().acquire(path, "主窗口（保存）")
    try:
        wrapper = (_LazyEpubTranslationWriter if epub else _LazyTextFileWriter)(
            service, lambda: (lease,)
        )
        if epub:
            wrapper.save_translations(str(path), ["text"])
            writer.save_translations.assert_called_once()
        else:
            wrapper.write_file(str(path), "text")
            writer.write_file.assert_called_once()
        assert BookWriteLeaseService().holder(path) == lease.owner
    finally:
        lease.release()


def test_explicit_save_commits_language_even_when_auto_save_disabled(saved_window, tmp_path):
    window = saved_window
    output = tmp_path / "translation.txt"
    assert window._save_book_document(output, True)
    assert output.read_text(encoding="utf-8") == "new"
    assert window._autosave.state == CLEAN
    assert not window._document.has_dirty_rows
    assert window.file_importer.current_target_path == output
    context = window._current_book_context()
    assert context.book_id == window._book_save_coordinator.context.book_id
    assert window._book_registry.find_by_target(output).book_id == context.book_id
    seeds = load_row_seeds(context, ["Alice"], ["new"])
    assert seeds[0].language == "zh" and seeds[0].manually_edited
    assert DocumentStateStore(context.state_path).load().save_token


def test_save_and_yield_saves_dirty_book_with_autosave_disabled(saved_window, tmp_path):
    window = saved_window
    output = tmp_path / "translation.txt"
    window.file_importer.current_target_path = output
    leases = BookWriteLeaseService()
    window._schedule_save_to_target(0)
    assert leases.holder(output) and not output.exists()

    assert window.save_and_yield_book_write()

    assert output.read_text(encoding="utf-8") == "new"
    assert not window._document.has_dirty_rows
    seeds = load_row_seeds(window._book_context, ["Alice"], ["new"])
    assert seeds[0].language == "zh" and seeds[0].manually_edited
    with leases.acquire(output, "队列"):
        assert leases.holder(output) == "队列"


def test_empty_effective_rules_cannot_certify_sync_or_clear_pending(saved_window, monkeypatch):
    window = saved_window
    assert window.save_and_yield_book_write()
    context = window._book_context
    books = context.glossary_store()
    runtime = window._book_save_coordinator.runtime
    change = PendingSyncChange(rule_key="Alice\x1fzh", language="zh")
    book = (
        BookStateMutation(books, runtime)
        .commit(
            lambda doc: with_pending_change(
                replace(doc, consistency=replace(doc.consistency, enabled=True)), change
            )
        )
        .document
    )
    row = window._document.row(0)
    plan = build_history_plan(
        book_id=context.book_id,
        language="zh",
        rows=(PlanRow(0, row.row_id, row.source, row.target, language="zh"),),
        rules=(GlossaryRule("Alice", "Alice", "en"),),
        runtime_store=runtime,
        runtime_path=None,
    ).plan
    window._ensure_global_glossary_readable = Mock()
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())

    window._finish_term_consistency_plan(book, plan)

    assert not plan.is_fully_synced
    assert window._term_ui_state.phase == "partial"
    assert "已启用，暂无可用规则" in window._term_ui_state.text
    assert "已启用，暂无可用规则" in window.update_status.call_args.args[0]
    assert change.rule_key in books.load().consistency.pending_sync_changes


@pytest.mark.parametrize("synchronous", [True, False])
def test_ctrl_s_does_not_overwrite_queue_output(saved_window, tmp_path, synchronous):
    output = tmp_path / "queue.txt"
    output.write_text("queue output", encoding="utf-8")
    controller = TranslationController.__new__(TranslationController)
    controller.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    controller.get_table_data = lambda: (["Alice"], ["new"])
    controller._get_target_path = lambda: output
    controller._save_document = saved_window._save_book_document
    controller._export_job = None
    with BookWriteLeaseService().acquire(output, "queue"):
        assert not controller.save_translation(synchronous=synchronous)
        assert output.read_text(encoding="utf-8") == "queue output"
        assert saved_window._document.has_dirty_rows
        assert saved_window.file_importer.current_target_path is None


def test_usage_capture_failure_keeps_metadata_pending_and_can_retry(saved_window, tmp_path):
    window = saved_window
    output = tmp_path / "out.txt"
    window._autosave.set_usage_provider(Mock(side_effect=ValueError("capture failed")))
    assert not window._save_book_document(output, True)
    assert window._autosave.state == SAVE_FAILED
    assert window._document.has_dirty_rows
    assert output.read_text(encoding="utf-8") == "new"
    assert not window._book_save_coordinator.runtime.row_count()
    assert DocumentStateStore(window._book_context.state_path).load().pending_save_token
    assert window._book_context.glossary_store().load().consistency.requires_full_check
    window._autosave.set_usage_provider(lambda: ((), (), ()))
    assert window._save_book_document(output, True)
    assert window._autosave.state == CLEAN


def _glossary_window(context, *, global_rules=()):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.window = object()
    window.book_store = context.glossary_store()
    window._book_document = window.book_store.load()
    window._book_loaded = True
    window._dirty = True
    window.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": list(global_rules)})
    return window


def test_glossary_ui_merges_latest_consistency_and_records_pending(saved_window, monkeypatch):
    context = saved_window._book_context
    window = _glossary_window(context)
    window.book_runtime_provider = lambda: saved_window._book_save_coordinator.runtime
    window.book_rules_changed = Mock()
    BookStateMutation(window.book_store).commit(
        lambda doc: replace(
            doc,
            consistency=replace(doc.consistency, enabled=True, open_runs={"run": OpenRun("run")}),
        )
    )
    assert window._apply_book_change(
        lambda doc: window._upsert_book_rule(
            BookAliasRule("Alice", "new", "zh"), "person", document=doc
        )
    )
    saved = window.book_store.load()
    assert saved.consistency.enabled and "run" in saved.consistency.open_runs
    assert "Alice\x1fzh" in saved.consistency.pending_sync_changes
    assert saved.consistency.last_observed_effective_rules_ref
    window.book_rules_changed.assert_called_once()


def test_glossary_ui_refuses_stale_rule_edit(saved_window, monkeypatch):
    window = _glossary_window(saved_window._book_context)
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showwarning", Mock())
    current = window.book_store.load()
    changed = current.with_entities(
        (BookEntity("entity", rules=(BookAliasRule("Bob", "B", "zh"),)),)
    )
    window.book_store.save(changed)
    assert not window._apply_book_change(lambda doc: doc.with_entities(()))
    assert window.book_store.load().entities == changed.entities


def test_global_removal_persists_fallback_protection_and_last_rule_pending(saved_window):
    window = saved_window
    context = window._book_context
    rules = [
        {"source": "Alice", "target": "parent", "target_language": "zh"},
        {"source": "Alice", "target": "specific", "target_language": "zh-hans"},
    ]
    window._document.annotate_target_language(0, "zh-hans", overwrite=True)
    window.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": list(rules)})
    window._observe_global_glossary(context)
    rules.pop()
    window._observe_global_glossary(context)
    state = context.glossary_store().load().consistency
    row = window._document.row(0)
    expected = forward_policy_key(row.row_id, GlossaryRule("Alice", "parent", "zh"))
    assert expected in window._book_save_coordinator.runtime.load_immutable_set(
        state.forward_only_policies_ref
    )
    assert state.requires_full_check
    assert "specific" in state.pending_sync_changes["Alice\x1fzh"].retired_targets
    rules.clear()
    window._observe_global_glossary(context)
    state = context.glossary_store().load().consistency
    assert state.requires_full_check and state.pending_sync_changes


def test_missing_old_rule_snapshot_does_not_advance_observation(saved_window):
    window = saved_window
    window.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": []})
    store = window._book_context.glossary_store()
    BookStateMutation(store).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                last_observed_global_digest="old",
                last_observed_effective_rules_ref="missing",
            ),
        )
    )
    window._observe_global_glossary(window._book_context)
    assert store.load().consistency.last_observed_global_digest == "old"
    assert window._term_sync_paused


@pytest.mark.parametrize("column", [1, 2])
def test_cell_undo_restores_known_language_and_manual_status(column):
    window = _window(["Alice"], ["old"])
    window.translation_table.item.side_effect = lambda item_id, key=None, **kwargs: (
        ["1", window._document.row(0).source, window._document.row(0).target]
        if key == "values"
        else None
    )
    window._document.annotate_target_language(0, "zh")
    window._apply_cell_value("row-0", column, "" if column == 2 else "changed", source="user_edit")
    window.undo()
    row = window._document.row(0)
    assert (row.source, row.target, row.target_language) == ("Alice", "old", "zh")
    assert not row.manually_edited
    window.redo()
    assert window._document.row(0).target_language == ""
    window.undo()
    assert window._document.row(0).target_language == "zh"


def test_cell_undo_rejects_same_text_after_external_edit():
    window = _window(["Alice"], ["old"])
    window._apply_cell_value("row-0", 2, "new", source="user_edit")
    window._document.update_target(0, "other", manually_edited=True)
    window._document.update_target(0, "new", manually_edited=True)
    window.undo()
    assert window._document.row(0).target == "new" and not window._undo_stack
    assert len(window._disabled_cell_commands) == 1


def test_multiple_cell_undos_rebase_only_the_matching_local_command():
    window = _window(["Alice"], ["old"])
    window.translation_table.item.side_effect = lambda item_id, key=None, **kwargs: (
        ["1", window._document.row(0).source, window._document.row(0).target]
        if key == "values"
        else None
    )
    window._apply_cell_value("row-0", 2, "first", source="user_edit")
    window._apply_cell_value("row-0", 2, "second", source="user_edit")
    window.undo()
    window.undo()
    assert window._document.row(0).target == "old"
    window.redo()
    window.redo()
    assert window._document.row(0).target == "second"


def test_removing_same_key_book_override_protects_existing_rows(saved_window):
    context = saved_window._book_context
    store = context.glossary_store()
    current = store.load().with_entities(
        (BookEntity("e", rules=(BookAliasRule("Alice", "specific", "zh"),)),)
    )
    row = PlanRow(0, "row", "Alice", "specific", False, "zh", 0)
    inherited = GlossaryRule("Alice", "parent", "zh")
    result = prepare_rule_transition(
        current,
        current.with_entities(()),
        global_rules=(inherited,),
        runtime=saved_window._book_save_coordinator.runtime,
        rows=(row,),
    )
    policies = saved_window._book_save_coordinator.runtime.load_immutable_set(
        result.consistency.forward_only_policies_ref
    )
    assert forward_policy_key("row", inherited) in policies


def test_pending_overflow_keeps_existing_groups_and_logs(saved_window):
    store = saved_window._book_context.glossary_store()
    pending = {
        str(i): PendingSyncChange(str(i), change_group=f"g{i}", log_ref=f"log{i}", attempts=1)
        for i in range(1000)
    }
    BookStateMutation(store).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, pending_sync_changes=pending))
    )
    result = BookStateMutation(store).commit(
        lambda doc: with_pending_change(doc, PendingSyncChange("new"))
    )
    assert result.document.consistency.pending_sync_changes == pending
    assert result.document.consistency.requires_full_check
    BookStateMutation(store).commit(
        lambda doc: with_pending_change(doc, PendingSyncChange("extra", log_ref="new-log"))
    )
    from src.application.term_pending_overflow import all_pending

    merged = all_pending(store.load().consistency, saved_window._book_context.history_dir)
    assert merged["extra"].log_ref == "new-log"
    assert "new" in merged
    assert store.load().consistency.pending_sync_changes == pending


def test_candidate_default_operation_id_is_idempotent(saved_window, tmp_path):
    candidates = CandidateStore(tmp_path / "candidates")
    candidates.save(CandidateDocument(candidates=(TermCandidate("c", "Alice"),)))
    kwargs = dict(
        candidates=candidates,
        books=saved_window._book_context.glossary_store(),
        runtime=saved_window._book_save_coordinator.runtime,
        candidate_id="c",
        language="zh",
        source="Alice",
        target="new",
    )
    first = adopt_candidate(expected=candidates.load(), **kwargs)
    revision = kwargs["books"].load().revision
    second = adopt_candidate(expected=candidates.load(), **kwargs)
    assert second.status == "already_adopted" and second.operation_id == first.operation_id
    assert kwargs["books"].load().revision == revision


@pytest.mark.parametrize(("new_revision", "new_target"), [(2, "艾丽斯"), (1, "爱丽丝")])
def test_batch_adoption_rejects_changed_displayed_suggestion(
    saved_window, new_revision, new_target
):
    context = saved_window._book_context
    candidates = CandidateStore(context.directory)
    old = TermCandidate("c", "Alice").with_ai_suggestion(
        "zh", SuggestionState(target="艾丽斯", revision=1)
    )
    current = old.with_ai_suggestion(
        "zh", SuggestionState(target=new_target, revision=new_revision)
    )
    candidates.save(CandidateDocument(candidates=(current,), source_fingerprint="fp"))
    ui = GlossaryWindow.__new__(GlossaryWindow)
    ui.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    ui._candidate_store, ui.book_store = candidates, context.glossary_store()

    with pytest.raises(ValueError, match="建议已更新"):
        ui._adopt_candidates_with_receipts(
            [old], {"c": "艾丽斯"}, "zh", False, saved_window._book_save_coordinator.runtime
        )

    assert not ui.book_store.load().confirmed_rules()
    assert candidates.load().candidates[0].state_for("zh").adoption_intent is None


def test_recover_suggestion_receipt_does_not_confirm_new_suggestion(saved_window, monkeypatch):
    context = saved_window._book_context
    candidates = CandidateStore(context.directory)
    books = context.glossary_store()
    runtime = saved_window._book_save_coordinator.runtime
    old = TermCandidate("c", "Alice").with_local_suggestion(
        "zh", SuggestionState(target="艾丽斯", revision=1)
    )
    candidates.save(CandidateDocument(candidates=(old,), source_fingerprint="fp"))
    original_publish = candidates.publish_locked

    def fail_candidate_receipt(document):
        if document.candidates[0].state_for("zh").adoption_receipt is not None:
            raise OSError("candidate receipt write failed")
        return original_publish(document)

    with monkeypatch.context() as patch:
        patch.setattr(candidates, "publish_locked", fail_candidate_receipt)
        result = adopt_candidate(
            candidates=candidates,
            expected=candidates.load(),
            books=books,
            runtime=runtime,
            candidate_id="c",
            language="zh",
            source="Alice",
            target="艾丽斯",
        )
    assert result.rule_committed and not result.candidate_updated
    current = candidates.load()
    updated = current.candidates[0].with_ai_suggestion(
        "zh", SuggestionState(target="艾丽斯", revision=1)
    )
    candidates.save(replace(current, candidates=(updated,)))
    ref = books.load().consistency.unacknowledged_candidate_adoptions[result.operation_id]
    assert ref.input_channel == "local" and ref.candidate_revision == 1

    assert reconcile_adoption_receipts(candidates, books, runtime) == 1

    recovered = candidates.load().candidates[0]
    state = recovered.state_for("zh")
    assert state.adoption_receipt.input_channel == "local"
    assert state.adoption_intent is None
    assert recovered.effective_status("zh") == "pending"
    assert books.load().confirmed_rules()[0].target == "艾丽斯"


def test_candidate_retry_after_receipt_failure_only_repairs_candidate(
    saved_window, tmp_path, monkeypatch
):
    candidates = CandidateStore(tmp_path / "candidates")
    candidates.save(CandidateDocument(candidates=(TermCandidate("c", "Alice"),)))
    original = candidates.publish_locked
    count = 0

    def fail_receipt(document):
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("receipt failed")
        return original(document)

    monkeypatch.setattr(candidates, "publish_locked", fail_receipt)
    books = saved_window._book_context.glossary_store()
    kwargs = dict(
        candidates=candidates,
        books=books,
        runtime=saved_window._book_save_coordinator.runtime,
        candidate_id="c",
        language="zh",
        source="Alice",
        target="new",
    )
    first = adopt_candidate(expected=candidates.load(), **kwargs)
    execution_revision = books.load().consistency.execution_revision
    second = adopt_candidate(expected=candidates.load(), **kwargs)
    assert first.status == "candidate_pending" and second.candidate_updated
    assert first.operation_id == second.operation_id
    assert books.load().consistency.execution_revision == execution_revision


def test_restore_rejects_missing_protection_and_preserves_current(saved_window):
    context = saved_window._book_context
    store = context.glossary_store()
    BookStateMutation(store).commit(
        lambda doc: replace(
            doc, consistency=replace(doc.consistency, row_term_exceptions_ref="exception:missing")
        )
    )
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    BookStateMutation(store).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, row_term_exceptions_ref=""))
    )
    before = store.path.read_bytes()
    result = migration.restore_backup(backup)
    assert not result.restored and store.path.read_bytes() == before
    assert not next(p for p in migration.inspect_recovery() if p.backup_id == backup).restorable


def test_restore_checks_lease_and_restores_database_reference(saved_window):
    context = saved_window._book_context
    store = context.glossary_store()
    runtime = saved_window._book_save_coordinator.runtime
    ref = runtime.publish_immutable_set("exception", {"protected"})
    BookStateMutation(store).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, row_term_exceptions_ref=ref))
    )
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    before = store.path.read_bytes()
    with BookWriteLeaseService().acquire(context.runtime_db_path, "queue"):
        assert not migration.restore_backup(backup).restored
        assert store.path.read_bytes() == before
    saved_window._book_save_coordinator.close()
    result = migration.restore_backup(backup)
    assert result.restored
    restored = context.runtime_store()
    try:
        assert restored.load_immutable_set(store.load().consistency.row_term_exceptions_ref) == {
            "protected"
        }
    finally:
        restored.close()


def test_book_edit_consumes_unobserved_global_removal_before_advancing_baseline(saved_window):
    main = saved_window
    rules = [
        {"source": "Alice", "target": "parent", "target_language": "zh"},
        {"source": "Alice", "target": "specific", "target_language": "zh-hans"},
    ]
    main._document.annotate_target_language(0, "zh-hans", overwrite=True)
    main.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": list(rules)})
    main._observe_global_glossary(main._book_context)
    rules.pop()
    window = _glossary_window(main._book_context, global_rules=rules)
    runtime = main._book_save_coordinator.runtime
    window.book_runtime_provider = lambda: runtime
    window.book_rule_rows_provider = main._term_rule_rows
    assert window._apply_book_change(
        lambda doc: window._upsert_book_rule(BookAliasRule("Bob", "B", "zh"), "term", document=doc)
    )
    main._observe_global_glossary(main._book_context, force_refresh=True)
    state = window.book_store.load().consistency
    row = main._document.row(0)
    assert "specific" in state.pending_sync_changes["Alice\x1fzh"].retired_targets
    assert forward_policy_key(row.row_id, GlossaryRule("Alice", "parent", "zh")) in (
        runtime.load_immutable_set(state.forward_only_policies_ref)
    )


def test_interleaved_cell_undo_redo_preserves_trusted_receipts():
    window = _window(["Alice", "Bob"], ["a0", "b0"])

    def values(item_id, key=None, **kwargs):
        row = window._document.row(int(item_id.split("-")[1]))
        return ["1", row.source, row.target] if key == "values" else None

    window.translation_table.item.side_effect = values
    for item, value in (("row-0", "a1"), ("row-1", "b1"), ("row-0", "a2")):
        window._apply_cell_value(item, 2, value, source="user_edit")
    for _ in range(3):
        window.undo()
    assert window._document.target_lines() == ["a0", "b0"]
    for _ in range(3):
        window.redo()
    assert window._document.target_lines() == ["a2", "b1"]


def test_local_undo_does_not_rebase_across_external_same_state_aba():
    window = _window(["Alice"], ["a0"])
    window.translation_table.item.side_effect = lambda item_id, key=None, **kwargs: (
        ["1", window._document.row(0).source, window._document.row(0).target]
        if key == "values"
        else None
    )
    window._apply_cell_value("row-0", 2, "a1", source="user_edit")
    window._document.update_target(0, "external", manually_edited=True)
    window._document.update_target(0, "a1", manually_edited=True)
    window._apply_cell_value("row-0", 2, "a2", source="user_edit")
    window.undo()
    window.undo()
    assert window._document.row(0).target == "a1"
    assert not window._undo_stack
    assert window._disabled_cell_commands


def test_history_retains_pending_group_and_releases_completed_root(saved_window):
    context = saved_window._book_context
    history = TermSyncHistory(context.history_dir)
    history.record_group(TermChangeGroupEntry("group", "now", "committed"))
    BookStateMutation(context.glossary_store()).commit(
        lambda doc: with_pending_change(doc, PendingSyncChange("Alice\x1fzh", change_group="group"))
    )
    for index in range(205):
        history.record_annotation(
            language="zh", source="user", rows=(MetadataRowChange(str(index), index),)
        )
    assert TermSyncHistory(context.history_dir).find_group("group") is not None
    assert len(history._entries) == 21
    BookStateMutation(context.glossary_store()).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, pending_sync_changes={}))
    )
    history.record_annotation(language="zh", source="user", rows=())
    assert TermSyncHistory(context.history_dir).find_group("group") is None
    assert len(history._entries) == 20


def test_candidate_actual_ui_retry_keeps_adoption_operation(saved_window, monkeypatch):
    window = _glossary_window(saved_window._book_context)
    candidates = CandidateStore(saved_window._book_context.directory)
    candidates.save(CandidateDocument(candidates=(TermCandidate("c", "Alice"),)))
    window._candidate_store = candidates
    window._candidate_document = candidates.load()
    window._selected_candidate_ids = lambda: ["c"]
    window._current_target_language = lambda: "zh"
    window._suggestions_usable_for = lambda language: True
    window.candidate_target_var = SimpleNamespace(get=lambda: "new")
    window.book_runtime_provider = lambda: saved_window._book_save_coordinator.runtime
    window._scope = SimpleNamespace(get=lambda: "global")
    window._render_candidates = Mock()
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showwarning", Mock())
    showerror = Mock()
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showerror", showerror)
    original = candidates.publish_locked
    failed = False

    def fail_receipt(document):
        nonlocal failed
        if document.candidates[0].state_for("zh").adoption_receipt is not None and not failed:
            failed = True
            raise OSError("candidate receipt failed")
        original(document)

    monkeypatch.setattr(candidates, "publish_locked", fail_receipt)
    window._apply_candidate_status(CANDIDATE_STATUS_CONFIRMED)
    state = candidates.load().candidates[0].state_for("zh")
    operation = state.adoption_intent["operation_id"]
    revision = state.draft_revision
    execution = window.book_store.load().consistency.execution_revision
    window._apply_candidate_status(CANDIDATE_STATUS_CONFIRMED)
    state = candidates.load().candidates[0].state_for("zh")
    assert state.adoption_receipt.operation_id == operation
    assert state.draft_revision == revision
    assert window.book_store.load().consistency.execution_revision == execution
    showerror.assert_not_called()


def test_restore_removes_candidates_absent_from_selected_backup(saved_window):
    context = saved_window._book_context
    candidates = CandidateStore(context.directory)
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    candidates.save(CandidateDocument(candidates=(TermCandidate("c", "Alice"),)))
    assert adopt_candidate(
        candidates=candidates,
        expected=candidates.load(),
        books=context.glossary_store(),
        runtime=saved_window._book_save_coordinator.runtime,
        candidate_id="c",
        language="zh",
        source="Alice",
        target="new",
    ).candidate_updated
    saved_window._book_save_coordinator.close()
    assert migration.restore_backup(backup).restored
    assert not candidates.candidates_path.exists()
    assert not context.glossary_store().load().entities


def test_restore_validation_failure_rolls_back_current_state(saved_window, monkeypatch):
    context = saved_window._book_context
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    store = context.glossary_store()
    BookStateMutation(store).commit(
        lambda doc: doc.with_entities((BookEntity("e", rules=(BookAliasRule("Bob", "B", "zh"),)),))
    )
    before = store.path.read_bytes()
    validate = migration._validate_backup

    def fail_canonical(directory, manifest, *, canonical=False):
        if canonical:
            raise ValueError("canonical verification failed")
        return validate(directory, manifest, canonical=canonical)

    monkeypatch.setattr(migration, "_validate_backup", fail_canonical)
    saved_window._book_save_coordinator.close()
    assert not migration.restore_backup(backup).restored
    assert store.path.read_bytes() == before


def test_save_path_registration_failure_remains_dirty_and_retries(
    saved_window, tmp_path, monkeypatch
):
    window = saved_window
    associate = window._book_registry.associate_target
    monkeypatch.setattr(
        window._book_registry, "associate_target", Mock(side_effect=OSError("registry failed"))
    )
    output = tmp_path / "out.txt"
    assert not window._save_book_document(output, True)
    assert window._autosave.state == SAVE_FAILED
    assert window._document.has_dirty_rows and window._unsaved_edits
    assert window.file_importer.current_target_path is None
    monkeypatch.setattr(window._book_registry, "associate_target", associate)
    assert window._save_book_document(output, True)
    assert window._autosave.state == CLEAN and not window._document.has_dirty_rows


@pytest.mark.parametrize("reference", ["batch", "usage"])
def test_restore_refuses_dangling_consumption_snapshot(saved_window, reference):
    context = saved_window._book_context
    runtime = saved_window._book_save_coordinator.runtime
    runtime.save_commit(
        save_token="dangling-reference",
        generation=0,
        output_digest="",
        rows=(RowMetadata("r", 0, language="zh"),),
        batches=(BatchRecord("b", snapshot_digest="missing"),) if reference == "batch" else (),
        usage=(UsageRecord("r", "zh", "b", "missing"),) if reference == "usage" else (),
    )
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    before = context.glossary_path.read_bytes()
    assert not next(
        item for item in migration.inspect_recovery() if item.backup_id == backup
    ).restorable
    result = migration.restore_backup(backup)
    assert not result.restored and "快照" in result.reason
    assert context.glossary_path.read_bytes() == before


def test_restore_ui_uses_current_save_as_path_and_releases_cancelled_plan(
    saved_window, tmp_path, monkeypatch
):
    window = saved_window
    output = tmp_path / "saved-as.txt"
    window.file_importer.current_target_path = output
    window.file_importer.session.dirty = False
    window._document.clear_dirty()
    window._unsaved_edits = False
    window._term_plan_busy = True
    window._term_plan_cancel = Event()
    window._term_authorized_retry = object()
    window._on_book_context_ready = Mock()
    migration = Mock()
    migration.verify_recovery.return_value = "已核验备份"
    monkeypatch.setattr(
        "src.ui.book_choice_dialog.run_book_worker",
        lambda _root, _status, work, **_kw: work(lambda: False),
    )
    migration.inspect_recovery.return_value = [
        SimpleNamespace(
            restorable=True,
            backup_id="backup",
            book_id=window._book_context.book_id,
            created_at="now",
            schema_version=2,
            glossary_digest="digest",
            files=(),
        )
    ]
    migration.restore_backup.return_value = SimpleNamespace(
        restored=False, reason="injected failure"
    )
    factory = Mock(return_value=migration)
    monkeypatch.setattr("src.application.book_format_migration.BookFormatMigration", factory)
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", Mock(return_value=True))
    monkeypatch.setattr("src.ui.main_window.messagebox.showerror", Mock())
    monkeypatch.setattr("src.ui.book_choice_dialog.choose_book_item", Mock(return_value=0))
    window.restore_book_backup()
    assert factory.call_args.args[0].target_path == output
    assert window._term_plan_cancel.is_set() and not window._term_plan_busy
    assert window._term_authorized_retry is None and window._term_sync_paused
