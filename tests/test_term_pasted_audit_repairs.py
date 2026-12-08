"""Behavioral regressions for the twelve findings in the pasted audit."""

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.candidate_confirmation import adopt_candidate
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_consistency import (
    PlanRow,
    TermConsistencyPlan,
    build_term_consistency_plan,
)
from src.application.term_history_plan import build_history_plan
from src.application.term_sync_history import KIND_GROUP_UNDO, TermChangeGroupEntry, TermSyncHistory
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.infrastructure.book_runtime_store import (
    BatchRecord,
    BookRuntimeStore,
    RowMetadata,
    UsageRecord,
)
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow
from src.ui.translation_controller import TranslationController
from tests.test_term_complete_repairs import book as book_fixture
from tests.test_term_complete_repairs import window

book = book_fixture


@pytest.mark.parametrize("level", [FeatureLevel.OFF, FeatureLevel.STORAGE_PREVIEW])
@pytest.mark.parametrize(
    "action",
    [
        "_on_book_rules_changed",
        "retry_selected_term_repairs",
        "_start_term_consistency_repair",
        "undo_term_sync_group",
        "redo_term_sync_group",
        "recover_pending_term_inverse",
        "set_selected_book_term",
    ],
)
def test_hidden_callbacks_cannot_start_or_write(level, action):
    ui = MainWindow.__new__(MainWindow)
    ui.feature_availability = FeatureAvailability(level)
    ui.update_status = Mock()
    ui._release_book_write_if_idle = Mock()
    getattr(ui, action)()
    # Deliberately no controller/store/document: gates must precede all effects.
    assert ui.update_status.called


@pytest.mark.parametrize(
    "action",
    [
        "set_selected_book_term",
        "undo_term_sync_group",
        "redo_term_sync_group",
        "recover_pending_term_inverse",
    ],
)
def test_phase_two_cannot_invoke_phase_three(action):
    test_hidden_callbacks_cannot_start_or_write(FeatureLevel.TRANSLATION_REPAIR, action)


@pytest.mark.parametrize("level", [FeatureLevel.OFF, FeatureLevel.STORAGE_PREVIEW])
def test_preview_plan_completion_and_paid_dispatch_are_blocked(level):
    ui = MainWindow.__new__(MainWindow)
    ui.feature_availability = FeatureAvailability(level)
    ui.update_status = Mock()
    ui._release_book_write_if_idle = Mock()
    ui._finish_term_consistency_plan(None, None, auto=True, allow_auto_paid=True)
    assert not ui._allow_paid_term_work("repair")


@pytest.mark.parametrize("level", list(FeatureLevel))
def test_controller_injection_checks_build_before_book_enabled(level):
    controller = TranslationController.__new__(TranslationController)
    controller.feature_availability = FeatureAvailability(level)
    store = SimpleNamespace(load=lambda: SimpleNamespace(consistency=SimpleNamespace(enabled=True)))
    controller.get_book_context = lambda: SimpleNamespace(glossary_store=lambda: store)
    assert controller._term_consistency_enabled() == (
        level.rank >= FeatureLevel.TRANSLATION_REPAIR.rank
    )


@pytest.mark.parametrize("level", [FeatureLevel.OFF, FeatureLevel.STORAGE_PREVIEW])
def test_legacy_callback_cannot_reauthorize_automatic_repairs(level):
    ui = MainWindow.__new__(MainWindow)
    ui.feature_availability = FeatureAvailability(level)
    ui.update_status = Mock()
    ui._release_book_write_if_idle = Mock()
    ui._start_term_consistency_repair(legacy=True, auto=True, allow_auto_paid=True)
    ui._finish_term_consistency_plan(None, None, legacy=True, auto=True, allow_auto_paid=True)
    assert ui.update_status.call_count == 2


@pytest.mark.parametrize("confirm", [False, True])
def test_visible_legacy_recheck_remains_explicit_without_preview_patching(
    book, monkeypatch, confirm
):
    from src.application.term_consistency import FragmentPatch

    ui = window(book)
    ui.feature_availability = FeatureAvailability(FeatureLevel.STORAGE_PREVIEW)
    ui.root = Mock()
    row = ui._document.row(0)
    patch = FragmentPatch(
        0,
        row.row_id,
        ("Alice", "en"),
        "Alice",
        "OldA",
        "New",
        (0, 4),
        row.target,
        row.edit_revision,
    )
    plan = TermConsistencyPlan(
        book_id=book[0].book_id, language="en", signature="s", rules_digest="", patches=(patch,)
    )
    ui._paid_term_input_guard = lambda _plan: "same"
    ui._record_term_check = lambda *args, **kwargs: False
    ui._term_capacity_state = lambda: ("ok", 0)
    ui._effective_glossary_rules = lambda _language: ()
    ui._ensure_term_storage_writable = Mock()
    ui.translation_controller.retranslate_indices = Mock(return_value=False)
    ui._term_consistency_coordinator = Mock()
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: confirm)
    ui._finish_term_consistency_plan(book[1].load(), plan, legacy=True)
    assert row.target == "OldA OldB"
    ui._term_consistency_coordinator.execute.assert_not_called()
    assert ui.translation_controller.retranslate_indices.called == confirm


def test_phase_two_cannot_apply_persisted_manual_permission(book):
    from src.application.term_consistency import FragmentPatch

    ui = window(book)
    ui.feature_availability = FeatureAvailability(FeatureLevel.TRANSLATION_REPAIR)
    row = ui._document.row(0)
    patch = FragmentPatch(
        0,
        row.row_id,
        ("Alice", "en"),
        "Alice",
        "OldA",
        "New",
        (0, 4),
        row.target,
        row.edit_revision,
        manual=True,
    )
    plan = TermConsistencyPlan(
        book_id=book[0].book_id, language="en", signature="s", rules_digest="", patches=(patch,)
    )
    ui._record_term_check = Mock()
    ui._finish_term_consistency_plan(book[1].load(), plan, auto=True, allow_auto_paid=True)
    assert row.target == "OldA OldB"
    ui._record_term_check.assert_not_called()


@pytest.mark.parametrize(
    "level", [FeatureLevel.OFF, FeatureLevel.STORAGE_PREVIEW, FeatureLevel.TRANSLATION_REPAIR]
)
@pytest.mark.parametrize("method", ["resume_pending_adoptions", "_adopt_candidates_with_receipts"])
def test_candidate_adoption_callbacks_enforce_full(level, method, monkeypatch):
    ui = GlossaryWindow.__new__(GlossaryWindow)
    ui.feature_availability = FeatureAvailability(level)
    ui.window = Mock()
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showinfo", Mock())
    if method == "resume_pending_adoptions":
        ui.resume_pending_adoptions()
    else:
        # Admission is enforced before accessing stores or candidate values.
        ui._adopt_candidates_with_receipts(None, None, None, None, None)


def test_retranslation_replaces_old_language_usage_hits_and_evidence(tmp_path):
    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        for generation, language in enumerate(("en", "fr"), 1):
            runtime.save_commit(
                save_token=language,
                generation=generation,
                output_digest="",
                rows=[RowMetadata("row", 0, language=language)],
                batches=[BatchRecord(language)],
                usage=[
                    UsageRecord(
                        "row",
                        language,
                        language,
                        "",
                        hits=("Alice",),
                        source_sha="a" * 64,
                        target_sha="b" * 64,
                        metadata_revision=0,
                    )
                ],
            )
        for table in ("row_rule_usage", "row_rule_hits", "usage_row_evidence"):
            assert [r[0] for r in runtime._connection.execute(f"SELECT language FROM {table}")] == [
                "fr"
            ]
        assert not list(runtime.iter_usage_row_ids("en"))


def test_language_mismatch_skips_before_unknown_history(tmp_path):
    row = PlanRow(0, "r", "Alice", "Bonjour", language="fr")
    rule = GlossaryRule("Alice", "New", "en")
    plan = build_term_consistency_plan(
        book_id="b", language="en", rows=[row], rules=[rule], history_unknown=["r"]
    )
    assert plan.language_skipped_indices == (0,) and not plan.review_items
    # Include stale data from an older installation: irrelevant evidence must
    # not prevent a complete check of the requested language.
    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        node = build_snapshot_node(CanonicalRuleEncoder().encode([rule]))
        runtime.save_commit(
            save_token="old",
            generation=1,
            output_digest="",
            rows=[RowMetadata("r", 0, language="fr")],
            snapshot_nodes=[node],
            batches=[BatchRecord("b", snapshot_digest=node.digest)],
            usage=[UsageRecord("r", "en", "b", node.digest)],
        )
        result = build_history_plan(
            book_id="b",
            language="en",
            rows=[row],
            rules=[rule],
            runtime_path=None,
            runtime_store=runtime,
        )
        assert result.plan.history_complete
        assert result.plan.language_skipped_indices == (0,)
        assert not result.plan.history_unknown_indices


def test_rebuild_revision_keeps_increasing_through_save(tmp_path):
    store = CandidateStore(tmp_path)
    current = CandidateDocument(document_revision=7, candidates=(TermCandidate("c", "Alice"),))
    store.save(current)
    merged = store.load().merge_rebuild(
        CandidateDocument(candidates=(TermCandidate("fresh", "Alice"),))
    )
    store.save(merged)
    assert store.load().document_revision == 8


@pytest.mark.parametrize("schema", [1, 2])
def test_unknown_legacy_suggestion_requires_assignment_before_adoption(tmp_path, schema):
    payload = {
        "schema_version": schema,
        "candidates": [{"id": "c", "source": "Alice", "suggested_target": "Old"}],
    }
    if schema == 2:
        payload["candidates"][0]["language_states"] = {
            "": {"draft_target": "Old", "draft_origin": "legacy_unknown"}
        }
    candidates = CandidateStore(tmp_path / "candidates")
    candidates.candidates_path.parent.mkdir(parents=True, exist_ok=True)
    candidates.candidates_path.write_text(json.dumps(payload), encoding="utf-8")
    expected = candidates.load()
    candidate = expected.candidates[0]
    assert candidate.legacy_unscoped_suggestion == "Old"
    assert candidate.effective_target_for("fr") == ""
    assert not expected.suggestions_match_language("fr")
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    with context.runtime_store() as runtime:
        result = adopt_candidate(
            candidates=candidates,
            expected=expected,
            books=context.glossary_store(),
            runtime=runtime,
            candidate_id="c",
            language="fr",
            source="Alice",
            target="Old",
        )
        assert not result.rule_committed and not context.glossary_store().load().entities
        assigned = candidate.assign_legacy_suggestion("fr")
        candidates.save(
            replace(
                expected, candidates=(assigned,), document_revision=expected.document_revision + 1
            )
        )
        result = adopt_candidate(
            candidates=candidates,
            expected=candidates.load(),
            books=context.glossary_store(),
            runtime=runtime,
            candidate_id="c",
            language="fr",
            source="Alice",
            target="Old",
        )
        assert result.rule_committed


def test_migration_backup_has_verified_manifest_and_refuses_tampering(tmp_path):
    store = CandidateStore(tmp_path)
    original = json.dumps({"schema_version": 1, "candidates": []}).encode()
    store.candidates_path.write_bytes(original)
    store.save(store.load())
    manifest = json.loads(
        (tmp_path / "format_backups/term_candidates.schema1.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["sha256"] == hashlib.sha256(original).hexdigest()
    assert manifest["size_bytes"] == len(original)
    # Explicitly restore a known legacy artifact; a bare external rollback
    # of the published schema-2 file is now rejected before upgrade.
    from src.application.format_receipts import restore_publication

    restore_publication(tmp_path, store.candidates_path, original)
    (tmp_path / "format_backups/term_candidates.schema1.json").write_text("tampered")
    with pytest.raises(ValueError, match="摘要"):
        store.save(store.load())
    assert store.candidates_path.read_bytes() == original


def test_history_resolves_explicit_non_latest_group(tmp_path):
    history = TermSyncHistory(tmp_path)
    for name in ("older", "latest"):
        history.record_group(TermChangeGroupEntry(name, "now", "committed"))
    assert history.latest_undoable_group().group_id == "latest"
    assert history.group_for_action("older", undo=True).group_id == "older"
    assert history.group_for_action("missing", undo=True) is None
    receipt = TermChangeGroupEntry("undo-old", "now", "committed", related_group_id="older")
    history.record_group(receipt, kind=KIND_GROUP_UNDO)
    assert history.group_for_action("older", undo=True) is None
    assert history.group_for_action("older", undo=False).group_id == "undo-old"
    assert history.group_for_action("latest", undo=True).group_id == "latest"


def test_history_window_executes_selected_older_group(tmp_path):
    import tkinter as tk

    from src.ui.term_history_window import TermHistoryWindow

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk unavailable: {exc}")
    root.withdraw()
    try:
        history = TermSyncHistory(tmp_path)
        for name in ("older", "latest"):
            history.record_group(TermChangeGroupEntry(name, "now", "committed"))
        execute = Mock()
        dialog = TermHistoryWindow(root, history, execute=execute, can_edit=True)
        dialog.window.withdraw()
        assert str(dialog.undo["state"]) == "disabled"
        dialog.tree.selection_set("older")
        dialog._selection_changed()
        assert str(dialog.undo["state"]) == "normal"
        assert str(dialog.redo["state"]) == "disabled"
        dialog._apply(undo=True)
        execute.assert_called_once_with("older", undo=True)
        dialog.window.destroy()
    finally:
        root.destroy()


@pytest.mark.parametrize("undo", [True, False])
def test_history_action_previews_selected_group_before_write(book, monkeypatch, undo):
    ui = window(book)
    history = TermSyncHistory(book[0].history_dir)
    for name in ("older", "latest"):
        history.record_group(TermChangeGroupEntry(name, "now", "committed"))
    if not undo:
        history.record_group(
            TermChangeGroupEntry("inverse", "now", "committed", related_group_id="older"),
            kind=KIND_GROUP_UNDO,
        )
    ui._term_sync_history = lambda: history
    ui.root = Mock()
    ui._prepare_term_inverse = Mock()
    shown = Mock(return_value=False)
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", shown)
    (ui.undo_term_sync_group if undo else ui.redo_term_sync_group)("older")
    assert "older" in shown.call_args.args[1] and "latest" not in shown.call_args.args[1]
    ui._prepare_term_inverse.assert_not_called()


def test_failed_disable_stays_visibly_stopped_until_saved(book, monkeypatch):
    ui = window(book)
    ui.root = Mock()
    ui._term_consistency_state_var = SimpleNamespace(get=lambda: False, set=Mock())
    ui.term_consistency_btn = Mock()
    ui._update_term_control_states = Mock()
    ui._term_consistency_coordinator = SimpleNamespace(stop=Mock())
    monkeypatch.setattr(
        "src.application.book_state_mutation.BookStateMutation.commit",
        Mock(side_effect=OSError("disk full")),
    )
    monkeypatch.setattr("src.ui.main_window.messagebox.showerror", Mock())
    ui._on_term_consistency_toggled()
    assert ui._term_sync_paused and book[1].load().consistency.enabled
    ui._refresh_term_consistency_control()
    assert ui._term_consistency_state_var.set.call_args.args == (False,)
    assert ui._set_term_ui_state.call_args.args == ("stopped", "本次已停止，关闭状态未保存")


@pytest.mark.parametrize("accepted", [False, True, "uncertain"])
def test_only_proven_unstarted_repair_refunds_attempt(book, monkeypatch, accepted):
    ui = window(book)
    ui.root = Mock()
    ui._effective_glossary_rules = lambda _language: ()
    ui._paid_term_input_guard = lambda _plan: "unchanged"
    ui._allow_paid_term_work = lambda _operation: True
    ui._record_term_check = lambda *args, **kwargs: False
    ui._watch_term_open_run = Mock()
    ui._ensure_term_storage_writable = Mock()
    dispatch = Mock(return_value=accepted)
    if accepted == "uncertain":
        dispatch.side_effect = OSError("unknown start state")
    ui.translation_controller.retranslate_indices = dispatch
    ui.translation_controller._current_run_id = "controller"
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    plan = TermConsistencyPlan(
        book_id=book[0].book_id,
        language="en",
        signature="s",
        rules_digest="",
        retranslation_indices=(0,),
    )
    if accepted == "uncertain":
        with pytest.raises(OSError):
            ui._finish_term_consistency_plan(book[1].load(), plan)
    else:
        ui._finish_term_consistency_plan(book[1].load(), plan)
    count = book[2].runtime._connection.execute("SELECT COUNT(*) FROM term_attempts").fetchone()[0]
    assert count == (0 if accepted is False else 1)
    assert ui._prepared_term_open_run == ""


def test_failed_open_run_preparation_refunds_only_its_run(book, monkeypatch):
    ui = window(book)
    ui._effective_glossary_rules = lambda _language: ()
    ui._ensure_term_storage_writable = Mock()
    runtime = book[2].runtime
    runtime.reserve_term_attempts([("other-slot", "other-row", "key")], "other-run")
    monkeypatch.setattr(
        "src.application.book_state_mutation.BookStateMutation.commit",
        Mock(side_effect=OSError("disk full")),
    )
    assert not ui._begin_term_open_run("en", "s", plan=SimpleNamespace(retranslation_indices=(0,)))
    assert [r[0] for r in runtime._connection.execute("SELECT run_id FROM term_attempts")] == [
        "other-run"
    ]


def test_admission_uses_live_pages_and_reports_free_and_wal_separately(tmp_path, monkeypatch):
    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        db = runtime._connection
        db.execute("CREATE TABLE scratch (payload BLOB)")
        db.execute("INSERT INTO scratch VALUES(zeroblob(1048576))")
        before = runtime.capacity_bytes()
        db.execute("DELETE FROM scratch")
        assert runtime.capacity_bytes() < before
        monkeypatch.setattr(runtime, "storage_bytes", lambda: 700 * 1024 * 1024)
        monkeypatch.setattr(runtime, "wal_size", lambda: 100 * 1024 * 1024)
        monkeypatch.setattr(runtime, "active_wal_bytes", lambda: 0)
        runtime.ensure_enhancement_writable()
        metrics = runtime.storage_metrics()
        assert metrics["logical_bytes"] < before
        assert metrics["free_bytes"] > 0 and metrics["physical_bytes"] == 700 * 1024 * 1024
        assert metrics["physical_wal_bytes"] == 100 * 1024 * 1024


def test_busy_save_defers_small_wal_checkpoint_but_idle_runs_it(tmp_path, monkeypatch):
    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        monkeypatch.setattr(runtime, "active_wal_bytes", lambda: 40 * 1024 * 1024)
        assert not runtime.maintenance(idle=False)
        assert runtime.maintenance(idle=True)
        monkeypatch.setattr(runtime, "active_wal_bytes", lambda: 57 * 1024 * 1024)
        assert runtime.maintenance(idle=False)
