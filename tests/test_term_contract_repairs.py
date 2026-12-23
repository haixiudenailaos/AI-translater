"""Behavioral regressions for the new pasted audit and contract re-audit."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from collections import deque
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookIdentityConflict, BookRegistry, BookRegistryError
from src.application.book_state_mutation import (
    BookStateMutation,
    find_alias_rule,
    merge_term_change,
)
from src.application.candidate_ai_analysis import AnalysisSuggestion, apply_analysis_suggestions
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_usage_store import PendingUsageBuffer, UsageSnapshotBuilder
from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.application.term_group_undo import undo_term_change_group
from src.application.term_history_plan import build_history_plan
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import TranslationDocument
from src.application.translation_evidence import EvidenceSummary, apply_evidence_suggestions
from src.application.translation_language_annotation import (
    annotate_language,
    finish_language_annotation,
    invert_language_annotation,
)
from src.domain.book_consistency import ConsistencyState, OpenRun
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
from tests.test_term_complete_repairs import save, window

book = book_fixture


def test_ai_and_local_channels_survive_refresh_and_language_switch(tmp_path):
    candidate = TermCandidate(id="c", source="Alice").with_draft(
        "en", "Human", origin="legacy_unknown"
    )
    document = CandidateDocument(source_fingerprint="fp", candidates=(candidate,))
    ai = AnalysisSuggestion("c", "person", "AI", "NEW", "Reading", "high", ("ev",))
    analyzed = apply_analysis_suggestions(document, [ai], target_language="en")
    store = CandidateStore(tmp_path)
    store.save(analyzed)
    fresh = apply_evidence_suggestions(
        CandidateDocument(
            source_fingerprint="fp", candidates=(TermCandidate(id="fresh", source="Alice"),)
        ),
        EvidenceSummary({"fresh": ("Local", 5)}, ("fresh",)),
        target_language="en",
    )
    merged = store.load_preserving_human_state(fresh, refresh_local=True)
    current = merged.candidates[0]
    assert current.id == "c"
    state = current.state_for("en")
    assert state.draft_target == "Human"
    assert state.ai_original.target == "AI"
    assert state.ai_original.category == "person"
    assert state.ai_original.reading == "Reading"
    assert state.ai_original.evidence_ids == ("ev",)
    assert state.local_suggestion.target == "Local"
    other = apply_analysis_suggestions(
        merged, [replace(ai, suggested_target="Français")], target_language="fr"
    )
    assert other.candidates[0].state_for("en") == state
    assert other.candidates[0].state_for("fr").ai_original.target == "Français"
    assert other.candidates[0].project_for("en").suggested_target == "Human"
    assert other.candidates[0].project_for("fr").suggested_reading == "Reading"


def test_disappeared_pending_candidate_keeps_human_state():
    candidate = TermCandidate(id="c", source="Alice").with_draft("en", "", origin="user")
    candidate = candidate.with_adoption_intent("en", {"operation_id": "op"})
    rebuilt = CandidateDocument(source_fingerprint="old", candidates=(candidate,)).merge_rebuild(
        CandidateDocument(source_fingerprint="new")
    )
    assert rebuilt.candidates[0].id == "c"
    assert rebuilt.candidates[0].needs_reassociation
    assert rebuilt.candidates[0].state_for("en").draft_target == ""
    assert rebuilt.candidates[0].state_for("en").adoption_intent["operation_id"] == "op"


@pytest.mark.parametrize("channel", ["ai", "local"])
def test_existing_schema2_projection_is_recovered_on_load(channel):
    candidate = TermCandidate(
        id="c",
        source="Alice",
        suggested_target="Old suggestion",
        ai_confidence="high" if channel == "ai" else "",
        category_hint="person" if channel == "ai" else "",
        suggestion_evidence_count=3 if channel == "local" else 0,
    )
    raw = CandidateDocument(candidates=(candidate,), suggestion_language="en").to_dict()
    restored = CandidateDocument.from_dict(raw).refresh_machine_channels("en").candidates[0]
    state = restored.state_for("en")
    assert state.draft_target == "Old suggestion"
    assert state.draft_origin == "legacy_unknown"
    assert state.ai_original is None
    assert state.local_suggestion is None


def test_learning_preserves_other_approved_variants(book):
    win = window(book)
    _, store, _ = book
    initial = merge_term_change(
        store.load(),
        source="Alice",
        target="OldA",
        language="en",
        origin="user_edit",
        variants=("Allowed", "Other"),
    )
    store.save(initial)
    win._document.update_target(0, "New OldB", manually_edited=True)
    win._effective_glossary_rules = lambda language=None: store.load().confirmed_rules()
    win._undo_stack = []
    win.root = SimpleNamespace(after=Mock())
    win._on_manual_target_edit(0, "OldA OldB", "New OldB")
    rule = find_alias_rule(store.load().entities, "Alice", "en")[1]
    assert rule.target == "New"
    assert set(rule.target_variants) == {"Allowed", "Other"}
    assert "OldA" in rule.retired_targets


def test_learning_refuses_concurrent_rule_change(book, monkeypatch):
    win = window(book)
    _, store, _ = book
    store.save(
        merge_term_change(
            store.load(), source="Alice", target="OldA", language="en", origin="user_edit"
        )
    )
    win._document.update_target(0, "New OldB", manually_edited=True)
    win._effective_glossary_rules = lambda language=None: store.load().confirmed_rules()
    win._undo_stack = []
    win.root = SimpleNamespace(after=Mock())
    commit = BookStateMutation.commit

    def race(self, transform, **kwargs):
        store.save(
            merge_term_change(
                store.load(), source="Alice", target="Concurrent", language="en", origin="user_edit"
            )
        )
        return commit(self, transform, **kwargs)

    monkeypatch.setattr(BookStateMutation, "commit", race)
    win._on_manual_target_edit(0, "OldA OldB", "New OldB")
    assert find_alias_rule(store.load().entities, "Alice", "en")[1].target == "Concurrent"


def test_cell_undo_takeover_is_absorbed_by_group_undo(book):
    win = window(book)
    context, store, runtime = book[0], book[1], book[2].runtime
    row = win._document.row(0)
    win._document.restore_language(
        0, "en", "user_annotation", expected_metadata_revision=row.metadata_revision
    )
    group = TermChangeGroupEntry(
        "g",
        "2026-12-05T00:00:00Z",
        "committed",
        edited_rows=(
            MetadataRowChange(
                row.row_id,
                0,
                before_target=row.target,
                after_target="New",
                before_revision=0,
                after_revision=0,
                cell_undone=True,
                cell_revision=row.edit_revision,
                cell_metadata_revision=row.metadata_revision,
                edit_id="edit",
            ),
        ),
    )
    history = TermSyncHistory(context.history_dir)
    history.record_group(group)
    result = undo_term_change_group(
        document=win._document, entry=group, store=store, runtime=runtime, history=history
    )
    assert result.conflict_rows == 0
    assert result.receipt.absorbed_edit_ids == ("edit",)


def test_prepared_group_reopens_only_from_verified_effects(book):
    win = window(book)
    context, store, saver = book
    current = merge_term_change(
        store.load(),
        source="Alice",
        target="New",
        language="en",
        origin="user_edit",
        operation_id="g",
    )
    store.save(current)
    row = win._document.row(0)
    rule = find_alias_rule(current.entities, "Alice", "en")[1]
    group = TermChangeGroupEntry(
        "g",
        "2026-12-05T00:00:00Z",
        "prepared",
        rule_changes=(("Alice", "en", "Old", "New"),),
        rule_after=(rule.to_dict(),),
        edited_rows=(
            MetadataRowChange(
                row.row_id,
                0,
                before_target="Old",
                after_target=row.target,
                after_revision=row.metadata_revision,
                after_edit_revision=row.edit_revision,
            ),
        ),
    )
    history = TermSyncHistory(context.history_dir)
    history.record_group(group)
    assert history.recover_prepared_groups(win._document, saver.runtime, store) == 0
    save(saver, win._document)
    reopened = TermSyncHistory(context.history_dir)
    assert reopened.recover_prepared_groups(win._document, saver.runtime, store) == 1
    assert reopened.latest_undoable_group().group_id == "g"


def test_epub_fork_closes_connections_and_discards_old_history(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    original = registry.resolve_or_create("epub", mapping_dir=tmp_path / "original")
    TermSyncHistory(original.history_dir).record_group(
        TermChangeGroupEntry("old", "2026-12-05T00:00:00Z", "committed")
    )
    copied = tmp_path / "copy"
    shutil.copytree(original.directory, copied)
    with pytest.raises(BookIdentityConflict):
        registry.resolve_or_create("epub", mapping_dir=copied)
    fork = registry.resolve_or_create("epub", mapping_dir=copied, conflict_policy="fork")
    assert fork.book_id != original.book_id
    assert TermSyncHistory(fork.history_dir).groups() == []
    assert TermSyncHistory(original.history_dir).groups()[0].group_id == "old"


def test_group_cannot_execute_against_other_book(book):
    win = window(book)
    group = TermChangeGroupEntry("old", "2026-12-05T00:00:00Z", "committed", book_id="another")
    result = undo_term_change_group(
        document=win._document, entry=group, store=book[1], runtime=book[2].runtime, history=None
    )
    assert not result.succeeded
    assert "不属于" in result.reason


def test_new_annotation_invalidates_old_redo(tmp_path):
    document = TranslationDocument()
    document.replace(["A", "B"], ["a", "b"])
    history = TermSyncHistory(tmp_path)
    result = annotate_language(document, history, [0], "en")
    finish_language_annotation(history, result.operation_id)
    inverse = invert_language_annotation(
        document, history, history.latest_undoable_annotation(), kind="metadata_undo"
    )
    finish_language_annotation(history, inverse.operation_id)
    fresh = annotate_language(document, history, [1], "fr")
    finish_language_annotation(history, fresh.operation_id)
    assert history.latest_redoable_annotation() is None


def test_large_annotation_uses_verified_bounded_blocks(tmp_path):
    document = TranslationDocument()
    document.replace(["Source"] * 100000, ["Target"] * 100000)
    history = TermSyncHistory(tmp_path)
    result = annotate_language(document, history, range(100000), "en")
    assert len(result.rows) == 100000
    payload = json.loads(history.path.read_text(encoding="utf-8").splitlines()[-1])
    assert len(payload["rows_ref"]) == 196
    assert "rows" not in payload
    assert history.path.stat().st_size < 65536
    assert payload["rows_bytes"] < 50 * 1024 * 1024
    loaded = TermSyncHistory(tmp_path).latest_undoable_annotation()
    assert len(loaded.rows) == 100000
    block = tmp_path / "metadata_blocks" / (payload["rows_ref"][0] + ".zlib")
    block.write_bytes(b"damaged")
    with pytest.raises(OSError, match="分块"):
        TermSyncHistory(tmp_path).latest_undoable_annotation()


def test_large_annotation_ui_yields_and_can_stop(book):
    win = window(book)
    win._document.replace(["Source"] * 1024, ["Target"] * 1024)
    identity = ("fixed",)
    win._metadata_action_context = lambda: identity
    win._acquire_book_write_lease = Mock(return_value=True)
    win._release_book_write_if_idle = Mock()
    events = deque()
    win.root = SimpleNamespace(after=lambda delay, fn: events.append(fn))
    win._start_metadata_annotation_job(identity, list(range(1024)), "en", False)
    assert events and not win._document.row(0).target_language
    stopped = False
    deadline = time.monotonic() + 15
    while win._metadata_annotation_active and time.monotonic() < deadline:
        if events:
            events.popleft()()
        else:
            time.sleep(0.001)
        if win._document.row(0).target_language and not stopped:
            win._metadata_annotation_cancel.set()
            stopped = True
    assert not win._metadata_annotation_active
    changed = sum(win._document.row(i).target_language == "en" for i in range(1024))
    assert 0 < changed < 1024
    assert win._schedule_save_to_target.called
    assert len(TermSyncHistory(book[0].history_dir).latest_undoable_annotation().rows) == changed


def test_cancel_during_annotation_journal_preparation_publishes_nothing(tmp_path):
    document = TranslationDocument()
    document.replace(["Source"] * 2000, ["Target"] * 2000)
    history = TermSyncHistory(tmp_path)
    checks = 0

    def cancelled():
        nonlocal checks
        checks += 1
        return checks > 2001

    with pytest.raises(RuntimeError, match="停止"):
        annotate_language(
            document, history, range(2000), "en", prepare_only=True, cancelled=cancelled
        )
    assert not history.path.exists()
    assert not any(document.row(i).target_language for i in range(2000))
    history.gc_metadata_blocks()
    assert not list((tmp_path / "metadata_blocks").glob("*.zlib"))


def test_idle_block_cleanup_keeps_active_annotation_roots(tmp_path):
    document = TranslationDocument()
    document.replace(["Source"] * 1000, ["Target"] * 1000)
    history = TermSyncHistory(tmp_path)
    result = annotate_language(document, history, range(1000), "en")
    orphan = tmp_path / "metadata_blocks" / ("a" * 64 + ".zlib")
    orphan.write_bytes(b"orphan")
    assert history.gc_metadata_blocks() == 1
    assert len(history.find(result.operation_id)["rows"]) == 1000


def test_annotation_writer_blocks_new_translation_or_edits():
    ui = MainWindow.__new__(MainWindow)
    ui._metadata_annotation_active = True
    ui.update_status = Mock()
    assert not ui._acquire_book_write_lease("翻译")
    assert not ui._acquire_book_write_lease("编辑")
    with pytest.raises(RuntimeError, match="语言标注"):
        ui._ensure_term_storage_writable()


def test_ui_candidate_adoption_retains_intent_and_binding_when_disabled(book):
    context, store, saver = book
    initial = merge_term_change(
        store.load(), source="Alice", target="Old", language="en", origin="user_edit"
    )
    store.save(replace(initial, consistency=ConsistencyState(enabled=False)))
    candidate = TermCandidate(id="c", source="Alice").with_draft("en", "New", origin="user")
    candidates = CandidateStore(context.directory)
    candidates.save(CandidateDocument(candidates=(candidate,)))
    ui = GlossaryWindow.__new__(GlossaryWindow)
    ui.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    ui._candidate_store, ui.book_store = candidates, store
    ui._adopt_candidates_with_receipts([candidate], {"c": "New"}, "en", False, saver.runtime)
    result = store.load()
    assert not result.consistency.enabled
    assert result.consistency.pending_sync_changes["Alice\x1fen"].retired_targets == ("Old",)
    rule = find_alias_rule(result.entities, "Alice", "en")[1]
    receipt = candidates.load().candidates[0].state_for("en").adoption_receipt
    assert rule.candidate_id == "c" and rule.operation_id == receipt.operation_id
    assert rule.origin == "candidate_adoption"


def test_snapshot_cache_has_real_byte_budget(tmp_path):
    with BookRuntimeStore(tmp_path / "cache.sqlite3") as runtime:
        for i in range(8):
            rule = GlossaryRule("Alice", (str(i) + "x") * 500000, "en")
            node = build_snapshot_node(CanonicalRuleEncoder().encode([rule]))
            runtime.register_snapshot_node(node)
            assert runtime.resolve_snapshot(node.digest)[0] == rule
            assert runtime._snapshot_cache_bytes <= 8 * 1024 * 1024
        assert len(runtime._snapshot_cache) < 8


def _history_fixture(tmp_path, count=1024):
    runtime = BookRuntimeStore(tmp_path / "history.sqlite3")
    rule = GlossaryRule("Alice", "New", "en")
    node = build_snapshot_node(CanonicalRuleEncoder().encode([rule]))

    def digest(text):
        return hashlib.sha256(text.encode()).hexdigest()

    rows = [PlanRow(i, f"row-{i:06d}", "Alice", "New", False, "en") for i in range(count)]
    runtime.save_commit(
        save_token="seed",
        generation=0,
        output_digest="",
        rows=[
            RowMetadata(r.row_id, r.index, digest(r.source), digest(r.target), language="en")
            for r in rows
        ],
        usage=[
            UsageRecord(
                r.row_id,
                "en",
                "batch",
                node.digest,
                hits=("Alice",),
                source_sha=digest(r.source),
                target_sha=digest(r.target),
                metadata_revision=0,
                edit_revision=0,
            )
            for r in rows
        ],
        batches=[BatchRecord("batch", snapshot_digest=node.digest, language="en")],
        snapshot_nodes=[node],
    )
    return runtime, rule, rows


def test_history_cancels_within_shared_node(tmp_path):
    runtime, rule, rows = _history_fixture(tmp_path)
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        return calls >= 3

    try:
        with pytest.raises(RuntimeError, match="停止"):
            build_history_plan(
                book_id="b",
                language="en",
                rows=rows,
                rules=[rule],
                runtime_store=runtime,
                runtime_path=None,
                cancelled=cancel,
            )
        assert calls == 3
    finally:
        runtime.close()


def test_history_budget_resumes_inside_one_shared_snapshot(tmp_path, monkeypatch):
    runtime, rule, rows = _history_fixture(tmp_path)
    clock = [0.0]
    stream = runtime.iter_history_usage

    def counted(*args, **kwargs):
        for item in stream(*args, **kwargs):
            clock[0] += 0.01
            yield item

    monkeypatch.setattr(runtime, "iter_history_usage", counted)
    monkeypatch.setattr("src.application.term_history_plan.time.perf_counter", lambda: clock[0])
    args = dict(
        book_id="b",
        language="en",
        rows=rows,
        rules=[rule],
        runtime_store=runtime,
        runtime_path=None,
    )
    try:
        partial = build_history_plan(**args, budget_seconds=2)
        assert not partial.plan.history_complete
        assert 0 < len(partial.plan.history_unknown_indices) < len(rows)
        complete = build_history_plan(**args, budget_seconds=30)
        assert complete.plan.history_complete
        assert not complete.plan.history_unknown_indices
        assert build_history_plan(**args).nodes_checked == 0
    finally:
        runtime.close()


def test_manual_proposals_do_not_share_review_budget():
    rows = [PlanRow(i, str(i), "Alice", "Old", True, "en" if i >= 100 else "") for i in range(250)]
    plan = build_term_consistency_plan(
        book_id="b",
        language="en",
        rows=rows,
        rules=[GlossaryRule("Alice", "New", "en")],
        retired_targets={("Alice", "en"): ("Old",)},
    )
    assert len(plan.review_items) == 100
    assert len(plan.manual_patch_proposals) == 100
    assert len(plan.manual_pending_indices) == 150
    assert not plan.is_fully_synced


def test_missing_payload_does_not_become_explicit_empty_snapshot():
    buffer = PendingUsageBuffer()
    buffer.submit([{"index": 0, "language": "en", "batch_id": "b"}], row_ids={0: "row"})
    assert buffer.peek()[1][0].rules_json == ""
    builder = UsageSnapshotBuilder()
    assert builder.node_for("") == ("", None)
    assert builder.node_for("[]")[0]


def test_uuid_mismatch_rejected_before_registration(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    context = registry.resolve_or_create("epub", mapping_dir=tmp_path / "mapping")
    state = context.state_store()
    state.publish_manifest(replace(state.load(), database_uuid="wrong"))
    with pytest.raises(BookRegistryError, match="UUID"):
        registry.resolve_or_create("epub", mapping_dir=context.directory)


def test_no_commits_run_retains_open_recovery_root(book):
    win = window(book)
    run = OpenRun("run", language="en")
    original = book[1].load()
    book[1].save(
        replace(original, consistency=replace(original.consistency, open_runs={"run": run}))
    )
    win._finish_term_open_run("run", incomplete=True)
    assert "run" in book[1].load().consistency.open_runs
    assert book[1].load().consistency.requires_full_check


def test_cancelling_state_is_real_and_off_toggle_cannot_publish():
    controller = TranslationController.__new__(TranslationController)
    controller.is_translating = True
    controller._discard_progress_for_run = "run"
    assert controller.is_cancelling
    controller.is_translating = False
    assert not controller.is_cancelling
    win = MainWindow.__new__(MainWindow)
    win.feature_availability = FeatureAvailability(FeatureLevel.OFF)
    win._term_consistency_state_var = Mock()
    win.update_status = Mock()
    win._on_term_consistency_toggled()
    win._term_consistency_state_var.set.assert_called_with(False)


def test_draft_can_be_saved_without_adopting_even_when_empty(book):
    store = CandidateStore(book[0].directory)
    document = CandidateDocument(candidates=(TermCandidate(id="c", source="Alice"),))
    store.save(document)
    ui = GlossaryWindow.__new__(GlossaryWindow)
    ui._candidate_document, ui._candidate_store = document, store
    ui._selected_candidate_ids = lambda: ["c"]
    ui._current_target_language = lambda: "en"
    ui.candidate_target_var = SimpleNamespace(get=lambda: "")
    assert ui.save_candidate_draft()
    assert store.load().candidates[0].draft_for("en") == ""
    assert not book[1].load().entities


def test_consistency_manifest_capacity_rejects_before_disk_write(book):
    original = book[1].path.read_bytes()
    current = book[1].load()
    with pytest.raises(ValueError, match="512"):
        book[1].save(
            replace(current, consistency=replace(current.consistency, pause_reason="x" * 600000))
        )
    assert book[1].path.read_bytes() == original


def test_alias_capacity_is_enforced_before_enhanced_dispatch():
    from src.application.term_run_guard import RelevantRules
    from src.domain.book_consistency import MAX_ROW_ALIAS_REFERENCES

    rules = [
        GlossaryRule(f"Name{i}", f"Target{i}", "en")
        for i in range(MAX_ROW_ALIAS_REFERENCES + 1)
    ]
    with pytest.raises(ValueError, match=str(MAX_ROW_ALIAS_REFERENCES)):
        RelevantRules(rules).for_source(" ".join(rule.source for rule in rules))


def test_alias_capacity_allows_glossary_with_over_300_hits_per_row():
    from src.application.term_run_guard import RelevantRules

    rules = [GlossaryRule(f"Name{i}", f"Target{i}", "en") for i in range(301)]
    assert len(RelevantRules(rules).for_source(" ".join(rule.source for rule in rules))) == 301


def test_manual_application_keeps_remaining_page_pending(book, monkeypatch):
    from tests.test_term_guidance_repairs_2026_12_06 import PumpRoot

    win = window(book)
    win._document.replace(["Alice"] * 150, ["Old"] * 150)
    for i in range(150):
        win._document.annotate_target_language(i, "en")
        win._document.row(i).manually_edited = True
    book[1].save(
        merge_term_change(
            book[1].load(), source="Alice", target="New", language="en", origin="user_edit"
        )
    )
    win.config_manager = SimpleNamespace(glossary_load_error="")
    win._effective_glossary_rules = lambda language=None: book[1].load().confirmed_rules()
    rows = [
        PlanRow(
            i,
            win._document.row(i).row_id,
            "Alice",
            "Old",
            True,
            "en",
            win._document.row(i).metadata_revision,
        )
        for i in range(150)
    ]
    plan = build_term_consistency_plan(
        book_id=book[0].book_id,
        language="en",
        rows=rows,
        rules=[GlossaryRule("Alice", "New", "en")],
        retired_targets={("Alice", "en"): ("Old",)},
    )
    win._acquire_book_write_lease = Mock(return_value=True)
    win.root = PumpRoot(win._document)
    win._refresh_rows_after_group_restore = Mock()
    win._record_term_check = Mock(return_value=True)
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **kw: True)
    win._finish_term_consistency_plan(book[1].load(), plan, apply_manual=True)
    win.root.pump_until(lambda: not getattr(win, "_term_patch_active", False))
    recorded = win._record_term_check.call_args.args[1]
    assert len(recorded.manual_pending_indices) == 50
    assert recorded.summary["manual_patch_proposals"] == 50
    assert not recorded.is_fully_synced
    assert sum(win._document.row(i).target == "New" for i in range(150)) == 100
