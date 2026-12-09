"""Regressions for the fourteen follow-up review findings."""

import hashlib
import json
import shutil
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_format_migration import BookFormatMigration
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_write_lease import BookWriteLeaseService
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_usage_store import PendingUsageBuffer, usage_payload
from src.application.term_consistency import PlanRow, forward_policy_key
from src.application.term_policy_sets import (
    build_inherited_repair_preview,
    confirm_inherited_rule_repair,
)
from src.application.term_scoped_check import build_scoped_check
from src.application.term_sync_history import TermChangeGroupEntry, TermSyncHistory
from src.application.translation_document import TranslationDocument
from src.domain.book_consistency import PendingSyncChange
from src.domain.glossary import GlossaryRule
from src.infrastructure.book_runtime_store import BatchRecord, BookRuntimeStore, RowMetadata
from src.infrastructure.storage_migration import MigrationError, StorageMigrator
from src.infrastructure.storage_paths import StoragePathResolver
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.main_window import MainWindow


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def context(tmp_path):
    return BookRegistry(tmp_path / "books").resolve_or_create("clipboard", clipboard_source="Alice")


def test_pending_consumption_stays_bound_to_result_before_user_edit(context):
    buffer = PendingUsageBuffer()
    buffer.submit(
        [
            {
                "index": 0,
                "language": "en",
                "batch_id": "b",
                "rules_digest": "digest",
                "source_sha": sha("Alice"),
                "target_sha": sha("Old"),
                "metadata_revision": 2,
                "edit_revision": 3,
                "hits": ["Alice"],
            }
        ],
        row_ids={0: "row"},
    )
    payload, _ = usage_payload(buffer.peek()[1])
    saver = BookSaveCoordinator(context)
    try:
        saver.commit(
            save_token="save",
            generation=5,
            target_lines=("User edit",),
            row_payload=(("row", 0, "Bob", "User edit", "en", "machine", False, 2, 4),),
            usage_payload=payload,
        )
        usage = next(saver.runtime.iter_usage())
        assert (usage.source_sha, usage.target_sha) == (sha("Alice"), sha("Old"))
        assert (usage.metadata_revision, usage.edit_revision) == (2, 3)
    finally:
        saver.close()


def test_scoped_history_queries_only_requested_rows_and_cannot_finish_book(tmp_path):
    runtime = BookRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        rules = [GlossaryRule("Alice", "New", "en")]
        runtime.usage_for_rows = Mock(return_value=[])
        runtime.iter_history_usage = Mock(side_effect=AssertionError("full history scan"))
        result = build_scoped_check(
            book_id="b",
            rows=[PlanRow(99999, "one", "Alice", "Old", language="en")],
            rules_for_language=lambda _: rules,
            runtime=runtime,
            retired_targets={rules[0].key: ("Old",)},
        )
        runtime.usage_for_rows.assert_called_once_with(["one"], "en")
        assert result.plan.patches[0].index == 99999
        assert not result.plan.history_complete and not result.plan.is_fully_synced
        assert result.plan.summary["rows_checked"] == 1
    finally:
        runtime.close()


def test_scoped_check_uses_each_row_language():
    rules = {
        lang: [GlossaryRule("Alice", value, lang)]
        for lang, value in (("en", "New"), ("fr", "Nouvelle"))
    }
    result = build_scoped_check(
        book_id="b",
        rows=[
            PlanRow(0, "en", "Alice", "Old", language="en"),
            PlanRow(1, "fr", "Alice", "Ancienne", language="fr"),
        ],
        rules_for_language=rules.__getitem__,
        runtime=None,
        retired_targets={rules["en"][0].key: ("Old",), rules["fr"][0].key: ("Ancienne",)},
    )
    assert {(p.row_id, p.new_fragment) for p in result.plan.patches} == {
        ("en", "New"),
        ("fr", "Nouvelle"),
    }


def test_scoped_check_rejects_missing_frozen_binding(tmp_path):
    from src.infrastructure.book_runtime_store import UsageRecord

    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        old = GlossaryRule("Alice", "Old", "en")
        node = build_snapshot_node(CanonicalRuleEncoder().encode([old]))
        runtime.save_commit(
            save_token="s",
            generation=1,
            output_digest="x",
            rows=[
                RowMetadata("row", 0, source_sha=sha("Alice"), target_sha=sha("Old"), language="en")
            ],
            usage=[UsageRecord("row", "en", "b", node.digest, hits=("Alice",))],
            batches=[BatchRecord("b", snapshot_digest=node.digest)],
            snapshot_nodes=[node],
        )
        result = build_scoped_check(
            book_id="b",
            rows=[PlanRow(0, "row", "Alice", "Old", language="en")],
            rules_for_language=lambda _: [replace(old, target="New")],
            runtime=runtime,
        )
        assert result.plan.history_unknown_indices == (0,)
        assert not result.plan.patches


def test_inherited_selection_preserves_other_rules_and_rows(context):
    store = context.glossary_store()
    rules = [GlossaryRule("Alice", "New", "en"), GlossaryRule("Bob", "NewB", "en")]
    rows = [PlanRow(i, str(i), "Alice Bob", "Old OldB", language="en") for i in range(2)]
    policies = frozenset(forward_policy_key(row.row_id, rule) for row in rows for rule in rules)
    with context.runtime_store() as runtime:
        ref = runtime.publish_immutable_set("policy", policies)
        document = store.load()
        store.save(
            document.with_consistency(
                replace(document.consistency, enabled=True, forward_only_policies_ref=ref)
            )
        )
        preview = build_inherited_repair_preview(
            language="en",
            rows=rows[:1],
            book_rules=(),
            inherited_rules=rules,
            policies=policies,
            mode_enabled=True,
        )
        result = confirm_inherited_rule_repair(
            store=store,
            runtime=runtime,
            preview=preview,
            selected_rule_keys=[rules[0].key],
            current_inherited_rules=lambda: rules,
        )
        assert result.committed
        remaining = runtime.load_immutable_set(store.load().consistency.forward_only_policies_ref)
        assert remaining == policies - {forward_policy_key("0", rules[0])}
        assert set(store.load().consistency.pending_sync_changes) == {"Alice\x1fen"}


def test_migration_preserves_registry_uuid_wal_and_old_data(tmp_app_paths, tmp_path):
    from tests.test_storage_migration import _storage

    resolver = StoragePathResolver(tmp_app_paths)
    old = resolver.resolve(_storage())
    new = resolver.resolve(_storage(data_root=str(tmp_path / "new")))
    registry = BookRegistry(old.books_dir)
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    backup_id = BookFormatMigration(context).create_upgrade_backup()
    backup_before = {
        p.relative_to(context.backups_dir): p.read_bytes()
        for p in context.backups_dir.rglob("*")
        if p.is_file()
    }
    with context.runtime_store() as runtime:
        uuid = runtime.database_uuid()
        runtime.save_commit(
            save_token="wal",
            generation=1,
            output_digest="d",
            rows=[RowMetadata("row", 0, language="fr")],
        )
        assert Path(str(runtime.path) + "-wal").exists()
        StorageMigrator().migrate(old, new)
        moved = BookRegistry(new.books_dir).book(context.book_id)
        assert moved and moved.directory != context.directory
        with moved.runtime_store() as copy:
            assert copy.database_uuid() == uuid
            assert next(copy.iter_rows()).language == "fr"
        assert context.glossary_path.exists() and context.runtime_db_path.exists()
        assert all(
            (moved.backups_dir / name).read_bytes() == data for name, data in backup_before.items()
        )
        assert next(
            item
            for item in BookFormatMigration(moved).inspect_recovery()
            if item.backup_id == backup_id
        ).restorable


def test_migration_refuses_active_writer(tmp_app_paths, tmp_path):
    from tests.test_storage_migration import _storage

    resolver = StoragePathResolver(tmp_app_paths)
    old = resolver.resolve(_storage())
    new = resolver.resolve(_storage(data_root=str(tmp_path / "new")))
    context = BookRegistry(old.books_dir).resolve_or_create("clipboard", clipboard_source="A")
    with BookWriteLeaseService().acquire(context.runtime_db_path, "queue"):
        with pytest.raises(MigrationError, match="保存"):
            StorageMigrator().migrate(old, new)
    assert context.glossary_path.exists()


def test_migration_corrupt_json_leaves_old_copy_and_failed_manifest(tmp_path):
    from src.infrastructure.storage_migration import DirectoryMigration

    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    (old / "invalid.json").write_text("{", encoding="utf-8")
    migrator = StorageMigrator()
    migrator.plan = lambda *_: [DirectoryMigration("projects", old, new / "projects")]
    with pytest.raises(MigrationError):
        migrator._migrate_frozen(SimpleNamespace(data_root=old), SimpleNamespace(data_root=new))
    assert (old / "invalid.json").read_text() == "{"
    assert json.loads((new / ".migration/migration.json").read_text())["status"] == "failed"


def test_legacy_txt_is_independent_and_preserves_trailing_empty_row(context, tmp_path):
    result = BookFormatMigration(context).export_legacy_copy(
        tmp_path / "legacy", project_id="p", source_text="Alice\n", target_text="Old\n"
    )
    project = json.loads(result.project_path.read_text(encoding="utf-8"))
    shutil.rmtree(context.directory)
    assert Path(project["source_path"]).read_text(encoding="utf-8") == "Alice\n"
    assert project["original_lines"] == ["Alice", ""]


def test_legacy_epub_keeps_independent_mapping_and_assets(tmp_path):
    mapping = tmp_path / "original-mapping"
    mapping.mkdir()
    source = tmp_path / "book.epub"
    source.write_bytes(b"epub-source")
    (mapping / "content_mapping.json").write_text(
        json.dumps(
            {
                "content_mappings": {
                    "a": {"line_number": 0, "original_text": "Alice", "translated_text": "Old"},
                    "b": {"line_number": 1, "original_text": "", "translated_text": ""},
                }
            }
        ),
        encoding="utf-8",
    )
    (mapping / "images").mkdir()
    (mapping / "images/a.png").write_bytes(b"image")
    (mapping / "assets").mkdir()
    (mapping / "assets/b.png").write_bytes(b"binary-first")
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "epub", mapping_dir=mapping, source_path=source
    )
    result = BookFormatMigration(context).export_legacy_copy(
        tmp_path / "legacy", project_id="p", source_text="Alice\n", target_text="New\n"
    )
    source.unlink()
    shutil.rmtree(mapping)
    project = json.loads(result.project_path.read_text(encoding="utf-8"))
    exported_mapping = Path(project["mapping_dir"])
    assert project["file_type"] == "epub"
    assert Path(project["source_path"]).read_bytes() == b"epub-source"
    assert (exported_mapping / "images/a.png").read_bytes() == b"image"
    assert (exported_mapping / "assets/b.png").read_bytes() == b"binary-first"
    payload = json.loads((exported_mapping / "content_mapping.json").read_text(encoding="utf-8"))
    assert payload["content_mappings"]["a"]["translated_text"] == "New"


def test_new_registration_flag_is_memory_only(context):
    assert context.newly_created
    reopened = BookRegistry(context.directory.parent).book(context.book_id)
    assert not reopened.newly_created


def test_empty_document_mode_preselection_does_not_write_or_schedule():
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    window._term_consistency_state_var = SimpleNamespace(get=lambda: True)
    window._book_glossary_store_for_state = lambda: None
    window.update_status = Mock()
    window.root = SimpleNamespace(after=Mock())
    window._on_term_consistency_toggled()
    assert window._term_mode_preselection
    window.root.after.assert_not_called()


def test_history_retains_twenty_groups_and_inverse_family(context):
    history = TermSyncHistory(context.history_dir)
    now = datetime.now(timezone.utc).isoformat()
    entries = [
        {"kind": "term_change_group", "group_id": str(i), "status": "committed", "created_at": now}
        for i in range(25)
    ]
    entries.append(
        {
            "kind": "term_group_undo",
            "group_id": "undo24",
            "related_group_id": "24",
            "status": "committed",
            "created_at": now,
        }
    )
    kept = history._retain_entries(entries)
    assert {e["group_id"] for e in kept} == {str(i) for i in range(5, 25)} | {"undo24"}


def test_history_expiry_preserves_pending_and_prepared(context):
    store = context.glossary_store()
    document = store.load()
    pending = PendingSyncChange(rule_key="Alice\x1fen", language="en", change_group="pinned")
    store.save(
        document.with_consistency(
            replace(document.consistency, pending_sync_changes={pending.rule_key: pending})
        )
    )
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    entries = [
        {"group_id": name, "created_at": old, "status": status}
        for name, status in (
            ("expired", "committed"),
            ("pinned", "committed"),
            ("inflight", "prepared"),
        )
    ]
    kept = TermSyncHistory(context.history_dir)._retain_entries(entries)
    assert {entry["group_id"] for entry in kept} == {"pinned", "inflight"}


def test_history_byte_budget_stops_at_first_limit(context, monkeypatch):
    monkeypatch.setattr("src.application.term_sync_history.MAX_HISTORY_BYTES", 400)
    entries = [{"group_id": str(i), "status": "committed", "payload": "x" * 100} for i in range(10)]
    kept = TermSyncHistory(context.history_dir)._retain_entries(entries)
    assert [item["group_id"] for item in kept] == ["8", "9"]


@pytest.mark.parametrize("failure", [False, True])
def test_rules_only_group_inverse_releases_real_lease(context, monkeypatch, failure):
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    window._document.clear_dirty()
    entry = TermChangeGroupEntry("g", "now", "committed")
    history = Mock()
    history.latest_undoable_group.return_value = entry
    window._term_sync_history = lambda: history
    window._book_glossary_store_for_state = context.glossary_store
    window._current_book_context = lambda: context
    window.root = Mock()
    window.update_status = Mock()
    window._absorb_cell_edits = Mock()
    leases = []

    def acquire(_):
        leases.append(BookWriteLeaseService().acquire(context.runtime_db_path, "main"))
        return True

    window._acquire_book_write_lease = acquire
    window._release_book_write_lease = lambda: [lease.release() for lease in leases]
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    result = SimpleNamespace(
        restored_row_ids=(), succeeded=True, receipt=entry, status_text=lambda _: "done"
    )
    monkeypatch.setattr(
        "src.application.term_group_undo.undo_term_change_group",
        Mock(side_effect=OSError("failed")) if failure else Mock(return_value=result),
    )
    if failure:
        with pytest.raises(OSError):
            window.undo_term_sync_group()
    else:
        window.undo_term_sync_group()
    with BookWriteLeaseService().acquire(context.runtime_db_path, "queue"):
        pass


def test_dirty_document_keeps_write_lease(context):
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    window._document.replace(["A"], ["B"])
    window._document.update_target(0, "C", manually_edited=True)
    window._release_book_write_lease = Mock()
    assert not window._release_book_write_if_idle()
    window._release_book_write_lease.assert_not_called()


def test_controller_freezes_consumption_after_commit_before_edit():
    from src.ui.translation_controller import TranslationController

    controller = TranslationController.__new__(TranslationController)
    controller.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    controller._document = TranslationDocument()
    controller._document.replace(["Alice"], [""])
    controller._result_target_language = "en"
    controller._active_glossary_runtime = Mock()
    assert controller._apply_to_document({0: "Old"}) == {0: "Old"}
    binding = controller._active_glossary_runtime.record_committed.call_args.kwargs["bindings"][0]
    committed_revision = controller._document.row(0).edit_revision
    controller._document.update_target(0, "User edit", manually_edited=True)
    assert binding["source_sha"] == sha("Alice")
    assert binding["target_sha"] == sha("Old")
    assert binding["edit_revision"] == committed_revision
    assert binding["metadata_revision"] == controller._document.row(0).metadata_revision


def test_annotation_preview_reports_individual_languages(monkeypatch):
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    window._document.replace(["A", "B", "C"], ["a", "b", "c"])
    window._document.annotate_target_language(0, "en")
    window._document.annotate_target_language(1, "fr")
    window._metadata_action_context = lambda: object()
    window.root = Mock()
    confirm = Mock(return_value=False)
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", confirm)
    window.annotate_translation_language(indices=[0, 1, 2])
    preview = confirm.call_args.args[1]
    assert "en：1 行" in preview and "fr：1 行" in preview
    assert "语言未知：1 行" in preview


def test_explicit_book_term_uses_selected_row_language(context, monkeypatch):
    from src.application.book_state_mutation import find_alias_rule

    # 用例只验证选中行语言绑定；关闭默认开启的本书模式，避免触发自动同步。
    store = context.glossary_store()
    document = store.load()
    store.save(replace(document, consistency=replace(document.consistency, enabled=False)))
    window = MainWindow.__new__(MainWindow)
    window.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": []})
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["Nouvelle"])
    window._document.annotate_target_language(0, "fr")
    window._selected_row_indices = lambda: [0]
    window._book_glossary_store_for_state = context.glossary_store
    window._term_sync_history = lambda: TermSyncHistory(context.history_dir)
    window._acquire_book_write_lease = lambda _: True
    window._release_book_write_lease = Mock()
    window.update_status = Mock()
    window.root = Mock()
    monkeypatch.setattr(
        "src.ui.main_window.simpledialog.askstring", Mock(side_effect=["Alice", "Nouvelle"])
    )
    with context.runtime_store() as runtime:
        window._book_save_coordinator = SimpleNamespace(runtime=runtime)
        window.set_selected_book_term()
    book = context.glossary_store().load()
    assert find_alias_rule(book.entities, "Alice", "fr")[1].target == "Nouvelle"
    assert find_alias_rule(book.entities, "Alice", "en") is None
    assert TermSyncHistory(context.history_dir).latest_undoable_group() is not None


def test_candidate_intent_is_visible_and_retry_reuses_operation(context, tmp_path, monkeypatch):
    from src.application.candidate_confirmation import adopt_candidate
    from src.application.candidate_store import CandidateStore
    from src.domain.term_candidate import CandidateDocument, TermCandidate
    from src.ui.glossary_window import GlossaryWindow

    candidate = TermCandidate(id="c", source="Alice").with_draft("en", "New", origin="user")
    candidates = CandidateStore(tmp_path / "candidates")
    candidates.save(CandidateDocument(suggestion_language="en", candidates=(candidate,)))
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._candidate_store = candidates
    window._current_target_language = lambda: "en"
    window._selected_candidate_ids = lambda: []
    window.book_context_provider = None
    window._render_candidates = Mock()
    window.candidate_status_label = Mock()
    window.resume_adoptions_button = Mock()
    window.window = Mock()
    with context.runtime_store() as runtime:
        with monkeypatch.context() as failure:
            failure.setattr(
                "src.application.candidate_confirmation.BookStateMutation.commit",
                Mock(side_effect=OSError("disk")),
            )
            with pytest.raises(OSError):
                adopt_candidate(
                    candidates=candidates,
                    expected=candidates.load(),
                    books=context.glossary_store(),
                    runtime=runtime,
                    candidate_id="c",
                    language="en",
                    source="Alice",
                    target="New",
                )
        op = candidates.load().candidates[0].state_for("en").adoption_intent["operation_id"]
        window.load_candidates()
        assert "采用待继续" in window.candidate_status_label.config.call_args.kwargs["text"]
        window._book_runtime = lambda: runtime

        def adopt(selected, targets, language, *_):
            result = adopt_candidate(
                candidates=candidates,
                expected=candidates.load(),
                books=context.glossary_store(),
                runtime=runtime,
                candidate_id=selected[0].id,
                language=language,
                source=selected[0].source,
                target=targets[selected[0].id],
            )
            assert result.operation_id == op and result.rule_committed

        window._adopt_candidates_with_receipts = adopt
        window.resume_pending_adoptions()
    state = candidates.load().candidates[0].state_for("en")
    assert not state.adoption_intent
    assert state.adoption_receipt.operation_id == op


@pytest.mark.parametrize("rule_count, budget", [(100, 10), (1000, 30)])
def test_production_benchmark_default_tier_budget(rule_count, budget, monkeypatch):
    from docs.benchmarks import term_runtime_production_benchmark_2026_12_03 as benchmark

    class BudgetCaptured(Exception):
        pass

    def history(**kwargs):
        assert kwargs["budget_seconds"] == budget
        raise BudgetCaptured

    monkeypatch.setattr(benchmark, "build_history_plan", history)
    with pytest.raises(BudgetCaptured):
        benchmark.run_case(rows_count=10, rule_count=rule_count)


def test_production_benchmark_performance_overrun_is_advisory(monkeypatch, capsys):
    from docs.benchmarks import term_runtime_production_benchmark_2026_12_03 as benchmark

    monkeypatch.setattr("sys.argv", ["benchmark"])
    monkeypatch.setattr(benchmark, "run_case", lambda **_: {"history_budget_pass": False})
    benchmark.main()
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["performance_budget_pass"] is False
    assert result["performance_budget_enforced"] is False


def test_production_benchmark_correctness_failure_still_propagates(monkeypatch):
    from docs.benchmarks import term_runtime_production_benchmark_2026_12_03 as benchmark

    monkeypatch.setattr("sys.argv", ["benchmark"])
    monkeypatch.setattr(benchmark, "run_case", Mock(side_effect=AssertionError("correctness")))
    with pytest.raises(AssertionError, match="correctness"):
        benchmark.main()


def test_inherited_ui_dispatches_only_chosen_rules_rows_and_actual_languages(context, monkeypatch):
    rules = [GlossaryRule("Alice", "New", "en"), GlossaryRule("Alice", "Nouvelle", "fr")]
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    window._document.replace(["Alice", "Alice", "Alice"], ["Old", "Ancienne", "Old"])
    for index, language in enumerate(("en", "fr", "en")):
        window._document.annotate_target_language(index, language)
    window.config_manager = SimpleNamespace(
        get_app_config=lambda: {"target_language": "zh"},
        get_glossary_rules=lambda language: [r for r in rules if r.target_language == language],
    )
    window._book_glossary_store_for_state = context.glossary_store
    window._selected_row_indices = lambda: [0, 1]
    window._current_book_context = lambda: context
    window._start_term_consistency_repair = Mock()
    window.update_status = Mock()
    window.root = SimpleNamespace(after=Mock())
    monkeypatch.setattr("src.ui.main_window.simpledialog.askstring", Mock(side_effect=["1-2", "2"]))
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    with context.runtime_store() as runtime:
        window._book_save_coordinator = SimpleNamespace(runtime=runtime)
        store = context.glossary_store()
        document = store.load()
        policies = frozenset(
            forward_policy_key(window._document.row(i).row_id, rule)
            for i in range(3)
            for rule in rules
            if window._document.row(i).target_language == rule.target_language
        )
        ref = runtime.publish_immutable_set("policy", policies)
        store.save(
            document.with_consistency(
                replace(document.consistency, enabled=True, forward_only_policies_ref=ref)
            )
        )
        window.preview_inherited_rule_repair()
        released = forward_policy_key(window._document.row(1).row_id, rules[1])
        remaining = runtime.load_immutable_set(store.load().consistency.forward_only_policies_ref)
        assert remaining == policies - {released}
        window.root.after.call_args.args[1]()
        options = window._start_term_consistency_repair.call_args.kwargs
        assert options["selected_rule_keys"] == frozenset({("Alice", "fr")})
        assert options["selected_row_ids"] == frozenset({window._document.row(1).row_id})
        assert options["auto"] is False


def test_edit_away_and_back_does_not_recertify_old_consumption(tmp_path):
    from src.application.term_history_plan import build_history_plan
    from src.infrastructure.book_runtime_store import UsageRecord

    path = tmp_path / "runtime.sqlite3"
    with BookRuntimeStore(path) as runtime:
        old = GlossaryRule("Alice", "Old", "en")
        node = build_snapshot_node(CanonicalRuleEncoder().encode([old]))
        runtime.save_commit(
            save_token="s",
            generation=1,
            output_digest="x",
            rows=[
                RowMetadata(
                    "row",
                    0,
                    source_sha=sha("Alice"),
                    target_sha=sha("Old"),
                    language="en",
                    edit_revision=2,
                )
            ],
            usage=[
                UsageRecord(
                    "row",
                    "en",
                    "b",
                    node.digest,
                    hits=("Alice",),
                    source_sha=sha("Alice"),
                    target_sha=sha("Old"),
                    metadata_revision=0,
                    edit_revision=0,
                )
            ],
            batches=[BatchRecord("b", snapshot_digest=node.digest)],
            snapshot_nodes=[node],
        )
        rows = [PlanRow(0, "row", "Alice", "Old", language="en", edit_revision=2)]
        rules = [replace(old, target="New")]
        full = build_history_plan(
            book_id="b",
            language="en",
            rows=rows,
            rules=rules,
            runtime_path=path,
            runtime_store=runtime,
        )
        scoped = build_scoped_check(
            book_id="b", rows=rows, rules_for_language=lambda _: rules, runtime=runtime
        )
        assert full.plan.history_unknown_indices == scoped.plan.history_unknown_indices == (0,)
        assert not full.plan.patches and not scoped.plan.patches


def test_relocation_changes_paths_and_aliases_without_rewriting_rule_text(tmp_path):
    from src.infrastructure.storage_migration import DirectoryMigration

    old, new = tmp_path / "old", tmp_path / "new"
    staged = tmp_path / "staged"
    staged.mkdir()
    path = staged / "registry.json"
    source = str(old / "source.txt")
    path.write_text(
        json.dumps(
            {
                "source_path": source,
                "source_aliases": {source: "book"},
                "rules": [{"source": source, "target": source}],
            }
        ),
        encoding="utf-8",
    )
    StorageMigrator._relocate_references(staged, [DirectoryMigration("books", old, new)])
    result = json.loads(path.read_text(encoding="utf-8"))
    assert result["source_path"] == str(new / "source.txt")
    assert result["source_aliases"] == {str(new / "source.txt"): "book"}
    assert result["rules"] == [{"source": source, "target": source}]


def test_history_frozen_row_query_avoids_current_row_join_but_keeps_bindings(tmp_path):
    from src.infrastructure.book_runtime_store import UsageRecord

    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        node = build_snapshot_node(
            CanonicalRuleEncoder().encode([GlossaryRule("Alice", "Old", "en")])
        )
        runtime.save_commit(
            save_token="s",
            generation=1,
            output_digest="x",
            rows=[RowMetadata("r", 42, language="en")],
            usage=[
                UsageRecord(
                    "r",
                    "en",
                    "b",
                    node.digest,
                    hits=("Alice",),
                    source_sha=sha("Alice"),
                    target_sha=sha("Old"),
                    metadata_revision=3,
                    edit_revision=4,
                )
            ],
            batches=[BatchRecord("b", snapshot_digest=node.digest)],
            snapshot_nodes=[node],
        )
        queries = []
        runtime._connection.set_trace_callback(queries.append)
        record, hits = next(runtime.iter_history_usage("en", include_current_row_index=False))
        assert record["source_sha"] == sha("Alice") and record["target_sha"] == sha("Old")
        assert (record["metadata_revision"], record["edit_revision"]) == (3, 4)
        assert hits == ("Alice",)
        assert all("document_rows" not in sql for sql in queries)
        assert next(runtime.iter_history_usage("en"))[0]["row_index"] == 42
