"""Regression tests for the six findings confirmed on 2026-12-07."""

from dataclasses import replace
from queue import SimpleQueue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_format_migration import BookFormatMigration
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation
from src.application.cell_edit_stack import CellEditCommand
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_activity import BookActivity
from src.application.glossary_matching import match_target
from src.application.glossary_runtime import GlossaryRuntime
from src.application.glossary_usage_store import PendingUsageBuffer, UsageSnapshotBuilder
from src.application.translation_document import RowSeed, TranslationDocument
from src.application.translation_events import (
    BatchConsumptionIdentity,
)
from src.domain.glossary import GlossaryRule, TargetMatchMode
from src.infrastructure.book_runtime_store import (
    BatchRecord,
    BookRuntimeStore,
    RowMetadata,
    RuntimeStoreError,
    SnapshotConflictError,
    UsageRecord,
)
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.main_window import MainWindow, _BookUsageSink
from src.ui.translation_controller import TranslationController
from tests.test_cell_edit_command import _window
from tests.test_dynamic_glossary_translation import make_engine


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    saver = BookSaveCoordinator(context)
    yield context, saver
    saver.close()


def test_restore_preserves_original_and_retry_receipts_and_is_idempotent(book):
    context, saver = book
    saver.close()
    migration = BookFormatMigration(context)
    entries = (("slot", "row", "key"),)
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        assert runtime.reserve_term_attempts(entries, "original")
    backup = migration.create_upgrade_backup()
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        assert runtime.reserve_term_attempts(entries, "paid-retry", retry=True)
        assert runtime.reserve_term_attempts((("new-slot", "other", "other-key"),), "new-run")
    for _ in range(2):
        result = migration.restore_backup(backup)
        assert result.restored, result.reason
        with BookRuntimeStore(context.runtime_db_path) as runtime:
            assert runtime.available_term_attempts(entries) == (False,)
            assert not runtime.reserve_term_attempts(entries, "automatic-again")
            receipts = runtime._connection.execute(
                "SELECT run_id FROM term_attempts ORDER BY run_id"
            ).fetchall()
            assert [row[0] for row in receipts] == ["new-run", "original", "paid-retry"]


def test_restore_keeps_slot_used_after_old_backup(book):
    context, saver = book
    saver.close()
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    entries = (("slot", "row", "key"),)
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        runtime.reserve_term_attempts(entries, "sent")
    result = migration.restore_backup(backup)
    assert result.restored, result.reason
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        assert runtime.available_term_attempts(entries) == (False,)


def test_restore_merge_failure_rolls_back_and_retains_attempts(book, monkeypatch):
    context, saver = book
    saver.close()
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    entries = (("slot", "row", "key"),)
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        runtime.reserve_term_attempts(entries, "sent")
    monkeypatch.setattr(
        migration, "_retain_term_attempts", Mock(side_effect=OSError("merge failed"))
    )
    result = migration.restore_backup(backup)
    assert not result.restored and "merge failed" in result.reason
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        assert runtime.available_term_attempts(entries) == (False,)


@pytest.mark.parametrize("damage", ["missing", "corrupt", "missing_receipts"])
def test_restore_unknown_fees_preserves_body_and_persistent_payment_barrier(book, damage):
    context, saver = book
    saver.close()
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    if damage == "missing":
        context.runtime_db_path.unlink()
    elif damage == "corrupt":
        context.runtime_db_path.write_bytes(b"damaged database")
    else:
        with BookRuntimeStore(context.runtime_db_path) as runtime:
            runtime._connection.execute("DROP TABLE term_attempts")
    for _ in range(2):
        result = migration.restore_backup(backup)
        assert result.restored, result.reason
        assert (context.directory / "clipboard_source.txt").read_text(encoding="utf-8") == "Alice"
        restored = BookSaveCoordinator(context)
        try:
            restored.reconcile_reopen(())
            runtime = restored.runtime
            assert "费用凭证无法核验" in runtime.enhancement_error
            window = MainWindow.__new__(MainWindow)
            window._document = TranslationDocument()
            window._book_save_coordinator = None
            window._book_usage_mailbox = SimpleQueue()
            window._release_book_write_lease = Mock()
            window.translation_controller = SimpleNamespace()
            window.file_importer = SimpleNamespace(prepared_book_coordinator=restored)
            window.root = Mock()
            window.update_status = Mock()
            window._set_term_ui_state = Mock()
            window._refresh_term_consistency_control = Mock()
            window._schedule_book_maintenance = Mock()
            window._observe_global_glossary = Mock()
            window._reconcile_candidate_adoptions = Mock()
            window._on_book_context_ready(SimpleNamespace(target_path="unused"), context)
            assert window._term_sync_paused
            assert window._term_storage_error == runtime.term_attempts_recovery_error
            window._set_term_ui_state.assert_called_with("partial", window._term_storage_error)
            window._observe_global_glossary.assert_not_called()
            entries = (("unknown-slot", "row", "key"),)
            assert runtime.available_term_attempts(entries) == (False,)
            assert not runtime.reserve_term_attempts(entries, "new-paid-run")
            assert not runtime.reserve_term_attempts(entries, "retry-paid-run", retry=True)
            # Reconciliation or an in-memory reset cannot erase the on-disk barrier.
            runtime.enhancement_error = ""
            with pytest.raises(RuntimeStoreError, match="费用凭证无法核验"):
                runtime.ensure_enhancement_writable()
            runtime.save_commit(save_token="ordinary-body", generation=1, output_digest="")
        finally:
            restored.close()


@pytest.mark.parametrize("wire_format", ["rules", "json"])
def test_snapshot_builder_rebuilds_collected_cached_ancestry(book, wire_format):
    _, saver = book
    runtime = saver.runtime
    builder = UsageSnapshotBuilder(runtime)
    rules = tuple(GlossaryRule(f"source{i}", f"target{i}", "en") for i in range(100))

    def encode(items):
        if wire_format == "rules":
            return builder.node_for_rules(items)
        return builder.node_for(CanonicalRuleEncoder().encode(items).payload.decode())

    _, node = encode(rules)
    runtime.register_snapshot_node(node)
    changed = (replace(rules[0], target="changed"), *rules[1:])
    _, delta = encode(changed)
    assert not delta.is_full
    runtime.register_snapshot_node(delta)
    for _ in range(5):
        runtime.gc()
    assert runtime.stats()["nodes"] == 0
    # Reuse exactly the cached delta and then change one rule; both must be saveable.
    _, rebuilt = encode(changed)
    assert rebuilt.is_full
    runtime.register_snapshot_node(rebuilt)
    _, next_node = encode((replace(changed[0], target="changed-again"), *changed[1:]))
    runtime.register_snapshot_node(next_node)
    assert runtime.resolve_snapshot(next_node.digest)[0].target == "changed-again"


def test_autosave_scope_keeps_base_between_encoding_and_commit(book):
    from src.application.autosave import AutosaveCoordinator

    _, saver = book
    runtime = saver.runtime
    builder = UsageSnapshotBuilder(runtime)
    rules = tuple(GlossaryRule(f"source{i}", f"target{i}", "en") for i in range(100))
    _, base = builder.node_for_rules(rules)
    runtime.register_snapshot_node(base)
    autosave = AutosaveCoordinator.__new__(AutosaveCoordinator)
    autosave._metadata_hook = saver

    def save(_snapshot):
        _, delta = builder.node_for_rules((replace(rules[0], target="new"), *rules[1:]))
        assert not delta.is_full
        for _ in range(3):
            runtime.gc()
        assert runtime.resolve_node(base.digest) is not None
        runtime.register_snapshot_node(delta)
        saver.prepare("scoped-save")
        saver.commit(save_token="scoped-save", generation=1, target_lines=())
        assert runtime._snapshot_builders == 0
        # Post-commit maintenance runs inside the worker, before its outer finally.
        # An encoding guard must not postpone all snapshot GC until the worker exits.
        for _ in range(5):
            runtime.gc()
        assert runtime.stats()["nodes"] == 0

    autosave._save_worker_with_snapshots = save
    autosave._save_worker(None)
    assert runtime._snapshot_builders == 0
    for _ in range(5):
        runtime.gc()
    assert runtime.stats()["nodes"] == 0


def _two_batches(runtime):
    nodes = []
    for i in range(2):
        node = build_snapshot_node(
            CanonicalRuleEncoder().encode((GlossaryRule("Alice", str(i), "en"),))
        )
        nodes.append(node)
        runtime.save_commit(
            save_token=f"save{i}",
            generation=i,
            output_digest="",
            rows=(RowMetadata("row", 0),),
            usage=(UsageRecord("row", "en", f"b{i}", node.digest),),
            batches=(BatchRecord(f"b{i}", f"run{i}", i, i, node.digest, "en"),),
            snapshot_nodes=(node,),
        )
    return nodes


def test_gc_collects_superseded_batches_and_preserves_usage_and_paid_receipts(book):
    _, saver = book
    runtime = saver.runtime
    nodes = _two_batches(runtime)
    entries = (("slot", "row", "key"),)
    runtime.reserve_term_attempts(entries, "run0")
    for _ in range(5):
        runtime.gc(max_items=1)
    assert runtime.get_batch("b0") is None
    assert runtime.resolve_node(nodes[0].digest) is None
    assert runtime.get_batch("b1") is not None
    assert runtime.resolve_snapshot(nodes[1].digest)[0].target == "1"
    assert runtime.available_term_attempts(entries) == (False,)


@pytest.mark.parametrize("protection", ["history", "run", "prepare"])
def test_gc_keeps_protected_dispatch_until_reference_released(book, protection):
    _, saver = book
    runtime = saver.runtime
    nodes = _two_batches(runtime)
    kwargs = {}
    if protection == "history":
        kwargs["protected"] = (nodes[0].digest,)
    elif protection == "run":
        kwargs["protected_runs"] = ("run0",)
    else:
        runtime.put_prepare_token("active", "rule_snapshot", {"digest": nodes[0].digest})
    for _ in range(3):
        runtime.gc(**kwargs)
    assert runtime.get_batch("b0") is not None
    assert runtime.resolve_node(nodes[0].digest) is not None
    if protection == "prepare":
        runtime.delete_prepare_token("active")
    for _ in range(5):
        runtime.gc()
    assert runtime.get_batch("b0") is None
    assert runtime.resolve_node(nodes[0].digest) is None


@pytest.mark.parametrize("language,inherited_language", [("zh", "zh"), ("zh-hans", "zh")])
def test_manual_learning_copies_global_or_parent_match_configuration(
    book, language, inherited_language
):
    context, saver = book
    store = context.glossary_store()
    doc = store.load()
    store.save(replace(doc, consistency=replace(doc.consistency, enabled=True)))
    rule = GlossaryRule(
        "Alice",
        "旧",
        inherited_language,
        target_match_mode=TargetMatchMode.WORD,
        target_variants=("别称",),
    )
    window = MainWindow.__new__(MainWindow)
    window._book_context = context
    window._book_save_coordinator = saver
    window._document = TranslationDocument()
    window._document.replace(
        ["Alice"],
        ["新"],
        seeds=(RowSeed("row", language=language, manually_edited=True, edit_revision=1),),
    )
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._effective_glossary_rules = lambda _language=None: (rule,)
    window.config_manager = SimpleNamespace(
        get_glossary=lambda: {
            "terms": [
                {
                    "source": rule.source,
                    "target": rule.target,
                    "target_language": rule.target_language,
                    "target_match_mode": rule.target_match_mode.value,
                    "target_variants": list(rule.target_variants),
                }
            ]
        }
    )
    window._undo_stack = [CellEditCommand("row", 2, "旧", "新")]
    window._queue_term_group_completion = Mock()
    window._on_book_rules_changed = Mock()
    window.update_status = Mock()
    window.root = Mock()
    window._on_manual_target_edit(0, "旧", "新")
    learned = store.load().confirmed_rules()[0]
    assert learned.target_language == language
    assert learned.target_match_mode is TargetMatchMode.WORD
    assert learned.target_variants == ("别称",)
    assert (
        match_target(
            "小新", "新", target_language=language, mode=learned.target_match_mode
        ).state.value
        == "missing"
    )


def test_unchanged_manual_submit_preserves_versions_dirty_state_and_undo_chain():
    window = _window(["Alice"], ["old"])
    window.translation_table.item.side_effect = lambda item, key=None, **kwargs: (
        ["1", "Alice", window._document.row(0).target] if key == "values" else None
    )
    assert window._apply_cell_value("row-0", 2, "new", source="user_edit")
    document = window._document
    document.clear_dirty()
    before = document.metadata_snapshot(), document.version, tuple(window._undo_stack)
    window._unsaved_edits = False
    assert not window._apply_cell_value("row-0", 2, "new", source="user_edit")
    assert (document.metadata_snapshot(), document.version, tuple(window._undo_stack)) == before
    assert not document.has_dirty_rows and not window._unsaved_edits
    window.undo()
    assert document.row(0).target == "old"
    window.redo()
    assert document.row(0).target == "new"


@pytest.mark.parametrize("change", ["manual_flag", "language", "text"])
def test_real_manual_changes_increment_edit_and_document_versions_together(change):
    document = TranslationDocument()
    document.replace(["Alice"], ["old"])
    kwargs = {"manually_edited": True}
    if change == "language":
        kwargs["target_language"] = "zh"
    before = document.version
    assert document.update_target(0, "new" if change == "text" else "old", **kwargs)
    assert document.row(0).edit_revision == 1
    assert document.version == before + 1 and document.dirty_indices == {0}


@pytest.mark.parametrize("damage", ["empty_ref", "missing_node", "bad_payload"])
def test_unchanged_global_digest_still_checks_observation_reference(book, damage):
    context, saver = book
    window = MainWindow.__new__(MainWindow)
    window._book_context = context
    window._book_save_coordinator = saver
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["old"])
    window.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": []})
    window.update_status = Mock()
    window._observe_global_glossary(context)
    store = context.glossary_store()
    before = store.load().consistency
    ref = before.last_observed_effective_rules_ref
    # Populate the LRU first: verification must also detect missing cached nodes.
    saver.runtime.resolve_snapshot(ref)
    if damage == "empty_ref":
        BookStateMutation(store).commit(
            lambda doc: replace(
                doc, consistency=replace(doc.consistency, last_observed_effective_rules_ref="")
            )
        )
    elif damage == "missing_node":
        saver.runtime._connection.execute("DELETE FROM rule_snapshots WHERE digest=?", (ref,))
    else:
        saver.runtime._connection.execute(
            "UPDATE rule_snapshots SET payload=? WHERE digest=?", (b"broken", ref)
        )
    window._observe_global_glossary(context)
    after = store.load().consistency
    assert after.last_observed_global_digest == before.last_observed_global_digest
    assert after.requires_full_check and "恢复错误" in after.pause_reason
    assert window._term_sync_paused
    with pytest.raises(RuntimeError, match="恢复错误"):
        window._ensure_term_storage_writable()


@pytest.mark.parametrize(
    "field,value",
    [
        ("protocol_id", "other-protocol"),
        ("execution_digest", "other-execution"),
        ("run_id", "other-run"),
        ("dispatch_seq", 9),
        ("dispatch_revision", 9),
    ],
)
def test_same_batch_id_rejects_conflicting_dispatch_identity(book, field, value):
    _, saver = book
    batch = BatchRecord("batch", "run", 1, 2, protocol_id="chat", execution_digest="digest")
    saver.runtime.save_commit(save_token="first", generation=1, output_digest="", batches=(batch,))
    with pytest.raises(SnapshotConflictError):
        saver.runtime.save_commit(
            save_token="second",
            generation=2,
            output_digest="",
            batches=(replace(batch, **{field: value}),),
        )
    assert saver.runtime.get_batch("batch") == batch


def test_dispatch_identity_survives_engine_event_activity_mailbox_and_sqlite(book):
    context, saver = book
    rule = GlossaryRule("Alice", "艾丽斯", "zh")
    engine, _ = make_engine((rule,))
    BookStateMutation(context.glossary_store(), saver.runtime).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, enabled=True))
    )
    book_revision = context.glossary_store().load().revision
    engine.normal_translation = True
    engine.glossary_runtime = GlossaryRuntime(engine.config_manager, context.glossary_store())
    engine.config_manager._app_config.update(batch_lines=1, translation_concurrency=1)
    revision = [17]
    engine.consumption_run_id = "frozen-run"
    engine.dispatch_revision_provider = lambda: revision[0]
    events = []
    engine.translate_fast_mode("Alice\nAlice", lambda _, data: events.append(data), lambda _: None)
    completed = [
        data for data in events if data.get("translated_lines") and not data.get("streaming")
    ]
    unique = {data["batch_start"]: data for data in completed}
    assert len(unique) == 2
    assert [unique[start]["batch_identity"].dispatch_seq for start in sorted(unique)] == [0, 1]
    assert all(data["batch_identity"].dispatch_revision == 17 for data in completed)

    import queue

    window = MainWindow.__new__(MainWindow)
    window._book_context = context
    window._document = TranslationDocument()
    window._document.replace(["Alice", "Alice"], ["", ""])
    window._usage_buffer = PendingUsageBuffer()
    window._usage_snapshot_builder = UsageSnapshotBuilder(saver.runtime)
    window._book_usage_mailbox = queue.SimpleQueue()
    window._schedule_save_to_target = Mock()
    sink = _BookUsageSink(window)
    activity = BookActivity(context.glossary_path, ["Alice", "Alice"], usage_sink=sink)
    controller = TranslationController.__new__(TranslationController)
    controller._document = window._document
    controller._current_run_id = "frozen-run"
    controller._current_mode = "full"
    controller._results_lock = __import__("threading").Lock()
    controller._on_retranslated = Mock()
    controller._active_glossary_runtime = SimpleNamespace(record_committed=activity.submit)
    controller._result_target_language = "zh"
    controller._route_progress_render = lambda _, data: controller._apply_to_document(
        {data["batch_start"]: data["translated_lines"][0]}
    )
    controller._mailbox = SimpleNamespace(
        publish=lambda event: controller._dispatch_batch_completed_event(event)
    )
    for data in completed:
        controller._publish_progress_event(100, data, "frozen-run")
    activity.flush()
    # Delayed sink draining must not replace frozen dispatch revision with this version.
    window._document.update_source(1, "Alice edited")
    while not window._book_usage_mailbox.empty():
        _, _, rows = window._book_usage_mailbox.get_nowait()
        window._on_usage_rows(rows)
    records = window._usage_buffer.peek()[1]
    assert len(records) == 1  # Stale source row was rejected; the valid row keeps its identity.
    record = records[0]
    identity = completed[0]["batch_identity"]
    assert isinstance(identity, BatchConsumptionIdentity)
    assert record.run_id == "frozen-run" and record.dispatch_revision == 17
    assert record.protocol_id and record.execution_digest
    assert record.book_revision == book_revision and record.normal_translation
    usage, batches, nodes = window._build_usage_delta()()
    saver.prepare("identity-save")
    saver.commit(
        save_token="identity-save",
        generation=window._document.version,
        target_lines=tuple(window._document.target_lines()),
        row_payload=window._document.metadata_snapshot(),
        usage_payload=usage,
        batch_payload=batches,
        snapshot_nodes=nodes,
    )
    batch = saver.runtime.get_batch(record.batch_id)
    assert batch.book_revision == book_revision and batch.normal_translation
    assert (
        batch.run_id,
        batch.dispatch_seq,
        batch.dispatch_revision,
        batch.protocol_id,
        batch.execution_digest,
    ) == (
        identity.run_id,
        identity.dispatch_seq,
        identity.dispatch_revision,
        identity.protocol_id,
        identity.execution_digest,
    )
