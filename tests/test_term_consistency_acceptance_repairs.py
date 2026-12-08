"""Regression coverage for the eight delivery blockers found in acceptance review."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import merge_term_change
from src.application.cell_edit_stack import CellEditCommand
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_activity import encode_rules
from src.application.glossary_usage_store import UsageSnapshotBuilder
from src.application.term_consistency import (
    PlanRow,
    build_term_consistency_plan,
    rule_execution_digest,
)
from src.application.term_group_undo import redo_term_change_group, undo_term_change_group
from src.application.term_history_plan import build_history_plan
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import TranslationDocument
from src.domain.book_consistency import ConsistencyState
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.infrastructure.book_runtime_store import BookRuntimeStore
from src.ui.main_window import MainWindow


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    store = context.glossary_store()
    store.save(
        BookGlossaryDocument(
            book_id=context.book_id,
            entities=(
                BookEntity(id="alice", label="Alice", rules=(BookAliasRule("Alice", "Old", "en"),)),
            ),
            consistency=ConsistencyState(enabled=True),
        )
    )
    runtime = context.runtime_store()
    yield context, store, runtime
    runtime.close()


def window(book):
    context, store, runtime = book
    win = MainWindow.__new__(MainWindow)
    win.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    win._document = TranslationDocument()
    win._document.replace(["Alice arrived."], ["Old arrived."])
    win._undo_stack = []
    win._redo_stack = []
    win.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    win.config_manager = SimpleNamespace(
        get_app_config=lambda: {"target_language": "zh"},
        get_glossary=lambda: {"terms": []},
    )
    win._book_glossary_store_for_state = lambda: store
    win._current_book_context = lambda: context
    win._book_save_coordinator = SimpleNamespace(runtime=runtime)
    win.update_status = Mock()
    win._effective_glossary_rules = lambda language=None: store.load().confirmed_rules()
    win.root = SimpleNamespace(after=Mock())
    win.translation_controller = SimpleNamespace(
        is_translating=False, retranslate_indices=Mock(return_value=True)
    )
    win._schedule_save_to_target = Mock()
    return win


def group(doc):
    r = doc.row(0)
    return TermChangeGroupEntry(
        group_id="original",
        created_at="now",
        status="committed",
        edited_rows=(
            MetadataRowChange(
                r.row_id,
                0,
                before_language=r.target_language,
                after_language=r.target_language,
                before_revision=r.metadata_revision,
                after_revision=r.metadata_revision,
                before_edit_revision=r.edit_revision - 1,
                after_edit_revision=r.edit_revision,
                before_target="Before",
                after_target=r.target,
                rule_keys=("Alice\x1fen",),
                edit_id="original-edit",
            ),
        ),
    )


def test_unknown_language_edit_cannot_learn(book):
    win = window(book)
    win._on_manual_target_edit(0, "Old arrived.", "New arrived.")
    assert book[1].load().confirmed_rules()[0].target == "Old"
    assert "语言未知" in win.update_status.call_args.args[0]


def test_known_row_language_wins_over_current_dropdown(book):
    win = window(book)
    win._document.annotate_target_language(0, "en")
    win._document.update_target(0, "New arrived.", manually_edited=True)
    win._on_manual_target_edit(0, "Old arrived.", "New arrived.")
    rules = book[1].load().confirmed_rules()
    assert rules[0].target_language == "en" and rules[0].target == "New"
    entry = win._term_sync_history().groups()[0]
    assert entry.edited_rows[0].after_edit_revision == win._document.row(0).edit_revision
    assert entry.rule_before[0]["target"] == "Old"
    assert entry.rule_after[0]["target"] == "New"


@pytest.mark.parametrize("field", ["row_term_exceptions_ref", "forward_only_policies_ref"])
@pytest.mark.parametrize("missing_runtime", [False, True])
def test_unreadable_protection_stops_all_work(book, field, missing_runtime):
    win = window(book)
    doc = book[1].load()
    book[1].save(replace(doc, consistency=replace(doc.consistency, **{field: "missing"})))
    if missing_runtime:
        win._book_save_coordinator = None
    win._start_term_consistency_repair()
    assert win._document.row(0).target == "Old arrived."
    assert not getattr(win, "_term_plan_busy", False)
    win.translation_controller.retranslate_indices.assert_not_called()
    assert "保护记录无法核验" in win.update_status.call_args.args[0]


def test_undo_keeps_later_rule_and_related_rows(book):
    context, store, runtime = book
    doc = TranslationDocument()
    doc.replace(["Alice"], ["After"])
    entry = replace(group(doc), rule_changes=(("Alice", "en", "Before", "After"),))
    result = undo_term_change_group(
        document=doc,
        entry=entry,
        store=store,
        runtime=runtime,
        history=TermSyncHistory(context.history_dir),
    )
    assert result.failed_rules == 1 and result.applied_rows == 0
    assert store.load().confirmed_rules()[0].target == "Old"
    assert doc.row(0).target == "After"


@pytest.mark.parametrize("change", ["language", "aba"])
def test_undo_refuses_same_text_with_later_metadata_or_edit_revision(tmp_path, change):
    doc = TranslationDocument()
    doc.replace(["Alice"], ["After"])
    doc.annotate_target_language(0, "en")
    entry = group(doc)
    if change == "language":
        doc.annotate_target_language(0, "zh", overwrite=True)
    else:
        doc.update_target(0, "Intervening", manually_edited=True)
        doc.update_target(0, "After", manually_edited=True)
    result = undo_term_change_group(document=doc, entry=entry, history=TermSyncHistory(tmp_path))
    assert result.applied_rows == 0 and doc.row(0).target == "After"


def test_partial_undo_redo_uses_only_successful_inverse_members(tmp_path):
    doc = TranslationDocument()
    doc.replace(["Alice", "Bob"], ["After", "Later"])
    entry = group(doc)
    entry = replace(
        entry,
        propagated_rows=(
            MetadataRowChange(
                doc.row(1).row_id,
                1,
                before_target="Before",
                after_target="After",
                after_edit_revision=0,
            ),
        ),
    )
    history = TermSyncHistory(tmp_path)
    history.record_group(entry)
    result = undo_term_change_group(document=doc, entry=entry, history=history)
    assert result.applied_rows == 1 and result.conflict_rows == 1
    doc.update_target(1, "Before", manually_edited=True)
    redo = redo_term_change_group(document=doc, entry=entry, history=history)
    assert redo.applied_rows == 1
    assert doc.row(0).target == "After" and doc.row(1).target == "Before"


def test_inverse_does_not_absorb_until_commit_and_never_crosses_rows(book):
    win = window(book)
    first = CellEditCommand(
        win._document.row(0).row_id, 2, "Before", "After", group_id="original", edit_id="e"
    )
    other = CellEditCommand("other-row", 2, "Before", "After", group_id="other")
    win._undo_stack = [first, other]
    win._document.update_target(0, "After")
    entry = replace(
        group(win._document),
        edited_rows=(replace(group(win._document).edited_rows[0], edit_id="e"),),
    )
    history = win._term_sync_history()
    result = undo_term_change_group(
        document=win._document, entry=entry, history=history, defer_commit=True
    )
    win._pending_term_inverse = (history, result.receipt, "term_group_undo", book[0].book_id)
    assert win._undo_stack == [first, other]
    assert history.latest_redoable_group() is None
    win._commit_term_inverse()
    assert win._undo_stack == [other]


def test_group_journal_failure_prevents_rule_or_row_writes(book, monkeypatch):
    doc = TranslationDocument()
    doc.replace(["Alice"], ["After"])
    history = TermSyncHistory(book[0].history_dir)
    monkeypatch.setattr(type(history), "record_group", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):
        undo_term_change_group(document=doc, entry=group(doc), history=history)
    assert doc.row(0).target == "After"


def test_open_run_prepare_failure_prevents_paid_dispatch(book, monkeypatch):
    win = window(book)
    win._record_term_check = Mock()
    win._allow_paid_term_work = lambda _: True
    rows = [PlanRow(0, win._document.row(0).row_id, "Alice", "Unrelated", False, "en")]
    plan = build_term_consistency_plan(
        book_id=book[0].book_id, language="en", rows=rows, rules=book[1].load().confirmed_rules()
    )
    monkeypatch.setattr(
        "src.application.book_state_mutation.BookStateMutation.commit",
        Mock(side_effect=OSError("full")),
    )
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **kw: True)
    win._finish_term_consistency_plan(book[1].load(), plan)
    win.translation_controller.retranslate_indices.assert_not_called()


@pytest.mark.parametrize("state", ["DIRTY", "SAVE_SCHEDULED", "SAVE_FAILED", "SAVING", "CLEAN"])
def test_open_run_needs_same_book_document_and_real_save_receipt(book, state):
    win = window(book)
    win._term_run_bindings = {"run": (book[0], win._document, win._document.version)}
    win._autosave = SimpleNamespace(state=state)
    win._finish_term_open_run = Mock()
    win._watch_term_open_run("run")
    win._finish_term_open_run.assert_not_called()
    win._document.update_target(0, "changed")
    win._last_term_save = (book[0].book_id, win._document, win._document.version)
    win._autosave.state = "CLEAN"
    win._term_committed_rows = {"run": (win._document.version, {0})}
    win._watch_term_open_run("run")
    # A successful save is necessary but not sufficient: final rule validation must run.
    win._finish_term_open_run.assert_not_called()
    win._term_finished_runs = {"run": True}
    win._start_term_consistency_repair = Mock()
    win._watch_term_open_run("run")
    win._start_term_consistency_repair.assert_called_once_with(auto=True, allow_auto_paid=True)


def test_inherited_repair_confirms_paid_rows_in_scope_language(book, monkeypatch):
    win = window(book)
    win._document.annotate_target_language(0, "fr")
    win._record_term_check = Mock()
    win._allow_paid_term_work = Mock(return_value=True)
    win._begin_term_open_run = Mock(return_value="run")
    win._watch_term_open_run = Mock()
    win._effective_glossary_rules = lambda language=None: (GlossaryRule("Alice", "New", "fr"),)
    plan = build_term_consistency_plan(
        book_id=book[0].book_id,
        language="fr",
        rows=[PlanRow(0, win._document.row(0).row_id, "Alice", "Unrelated", False, "fr")],
        rules=win._effective_glossary_rules("fr"),
    )
    plan = replace(plan, execution_rule_digests={"fr": plan.rules_digest})
    confirm = Mock(side_effect=[False, True])
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", confirm)
    win._finish_term_consistency_plan(book[1].load(), plan)
    win.translation_controller.retranslate_indices.assert_not_called()
    win._finish_term_consistency_plan(book[1].load(), plan)
    win.translation_controller.retranslate_indices.assert_called_once_with(
        (0,), run_label="term_recheck", target_language="fr"
    )
    assert win._term_scoped_runs == {"run": "fr"}


def test_builder_cache_bounded_and_json_encoding_matches_full_oracle():
    from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder

    builder = UsageSnapshotBuilder()
    rules = [GlossaryRule(f"Name{i}", f"target{i}", "en") for i in range(1000)]
    for i in range(100):
        rules[i] = replace(rules[i], target=f"edited{i}")
        digest, node = builder.node_for(encode_rules(rules))
        assert len(builder._cached) <= 8 and builder._cache_bytes <= 8 * 1024 * 1024
    assert digest == CanonicalRuleEncoder().encode(rules).digest
    assert node.depth <= 31
    assert all(len(key) == 64 for key in builder._cached)


def historical_book(context, count=40):
    saver = BookSaveCoordinator(context)
    builder = UsageSnapshotBuilder()
    rows = []
    rules = [
        GlossaryRule("Alice", "Old", "en"),
        GlossaryRule("Bob", "Bob", "en"),
        *(GlossaryRule(f"Other{i}", f"Other{i}", "en") for i in range(100)),
    ]
    for i in range(count):
        rules[1] = replace(rules[1], target=f"Bob-{i}")
        digest, node = builder.node_for(encode_rules(rules))
        row = PlanRow(i, f"r{i}", "Alice arrived.", "Old arrived.", False, "en", 0)
        rows.append(row)
        saver.commit(
            save_token=f"s{i}",
            generation=i + 1,
            target_lines=tuple(x.target for x in rows),
            row_payload=((row.row_id, i, row.source, row.target, "en", "machine", False, 0, 0),),
            usage_payload=(
                (
                    row.row_id,
                    "en",
                    f"b{i}",
                    digest,
                    0,
                    ("Alice",),
                    hashlib.sha256(row.source.encode()).hexdigest(),
                    hashlib.sha256(row.target.encode()).hexdigest(),
                    row.metadata_revision,
                    0,
                ),
            ),
            batch_payload=((f"b{i}", "run", i, 0, digest, "en", "chat", digest),),
            snapshot_nodes=(node,),
        )
    saver.close()
    return rows, [replace(rules[0], target="New"), rules[1]]


def test_rolling_history_checks_all_nodes_and_resume_is_persisted(book):
    context = book[0]
    rows, rules = historical_book(context)
    args = dict(
        book_id=context.book_id,
        language="en",
        rows=rows,
        rules=rules,
        runtime_path=context.runtime_db_path,
    )
    partial = build_history_plan(**args, budget_seconds=0)
    assert not partial.plan.history_complete and not partial.plan.patches
    complete = build_history_plan(**args)
    assert complete.plan.history_complete
    assert complete.nodes_checked >= 40 and complete.delta_nodes > 0
    assert len(complete.plan.patches) == 40
    assert len(complete.plan.historical_indices) == 40
    repeat = build_history_plan(**args)
    assert repeat.nodes_checked == 0 and repeat.plan.patches == complete.plan.patches


def test_broken_history_is_review_not_all_conforming(book):
    rows, rules = historical_book(book[0], count=4)
    runtime = book[2]
    with runtime._connection:
        runtime._connection.execute("DELETE FROM rule_snapshots WHERE depth=0 AND snapshot_seq>1")
    result = build_history_plan(
        book_id=book[0].book_id,
        language="en",
        rows=rows,
        rules=rules,
        runtime_path=book[0].runtime_db_path,
    )
    assert not result.plan.history_complete
    assert result.plan.history_unknown_indices
    assert not result.plan.is_fully_synced


def test_cancelled_history_resumes_durable_evidence_without_replaying_whole_book(book, monkeypatch):
    context = book[0]
    rows, rules = historical_book(context, count=300)
    args = dict(
        book_id=context.book_id,
        language="en",
        rows=rows,
        rules=rules,
        runtime_path=context.runtime_db_path,
    )
    checkpoint_saved = False
    save_progress = BookRuntimeStore.save_history_progress

    def remember_checkpoint(self, signature, cursor, complete, evidence):
        nonlocal checkpoint_saved
        result = save_progress(self, signature, cursor, complete, evidence)
        checkpoint_saved = cursor >= 256
        return result

    monkeypatch.setattr(BookRuntimeStore, "save_history_progress", remember_checkpoint)

    with pytest.raises(RuntimeError, match="已停止"):
        build_history_plan(**args, cancelled=lambda: checkpoint_saved)
    resumed = build_history_plan(**args)
    assert resumed.plan.history_complete
    assert 0 < resumed.nodes_checked < 64
    assert len(resumed.plan.patches) == 300


def test_production_benchmark_uses_requested_rows_and_delta_nodes():
    import importlib.util
    from pathlib import Path

    file = (
        Path(__file__).parents[1]
        / "docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py"
    )
    spec = importlib.util.spec_from_file_location("runtime_bench", file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.run_case(storage_batch=10, rows_count=40, rule_count=10)
    assert result["max_initial_transaction_rows"] == 10
    assert result["initial_transactions"] == 4
    assert result["full"] == 1 and result["delta"] == 3
    assert result["history_complete"]


@pytest.mark.parametrize(
    "mutation", ["target", "add", "delete", "reorder", "unicode", "variants", "invalid_tail"]
)
def test_wire_range_optimisation_keeps_full_canonical_identity(mutation):
    import json

    from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder

    rules = [GlossaryRule(f"Name{i}", f"Target{i}", "en") for i in range(100)]
    encoder = CanonicalRuleEncoder()
    encoder.encode_json(encode_rules(rules))
    if mutation == "target":
        rules[50] = replace(rules[50], target="Longer new value")
    elif mutation == "add":
        rules.append(GlossaryRule("NewName", "New target", "en"))
    elif mutation == "delete":
        del rules[40]
    elif mutation == "reorder":
        rules.reverse()
    elif mutation == "unicode":
        rules[0] = replace(rules[0], target='引号"和emoji😀')
    elif mutation == "variants":
        rules[-1] = replace(rules[-1], target_variants=("one", "two"))
    else:
        with pytest.raises(ValueError):
            encoder.encode_json(encode_rules(rules)[:-1] + "}")
        return
    actual = encoder.encode_json(encode_rules(rules))
    oracle = CanonicalRuleEncoder().encode(rules)
    assert actual.payload == oracle.payload and actual.digest == oracle.digest
    # Whitespace and field reordering must also remain equivalent.
    assert (
        encoder.encode_json(json.dumps(json.loads(encode_rules(rules)), indent=2)).digest
        == oracle.digest
    )


def test_local_propagation_is_part_of_original_undo_group(book):
    from src.application.term_consistency import FragmentPatch

    win = window(book)
    win.config_manager = SimpleNamespace(
        get_app_config=lambda: {"target_language": "en"},
        get_glossary=lambda: {"terms": []},
    )
    win._document.replace(["Alice", "Alice"], ["New", "Old"])
    for i in range(2):
        win._document.annotate_target_language(i, "en")
    # The first edit teaches the rule; only the second row is propagated.
    win._on_manual_target_edit(0, "Old", "New")
    pending = book[1].load().consistency.pending_sync_changes["Alice\x1fen"]
    row = win._document.row(1)
    patch = FragmentPatch(
        1, row.row_id, ("Alice", "en"), "Alice", "Old", "New", (0, 3), "Old", row.metadata_revision
    )
    counts = win._apply_term_patches_with_history(win._document, [patch])
    assert counts["applied"] == 1
    history = win._term_sync_history()
    entry = history.find_group(pending.change_group)
    assert len(entry.propagated_rows) == 1
    result = undo_term_change_group(
        document=win._document, entry=entry, store=book[1], runtime=book[2], history=history
    )
    assert result.applied_rows == 2
    assert win._document.target_lines() == ["Old", "Old"]


def test_paid_attempt_revision_budget_survives_reopen_and_new_output(book):
    context, store, runtime = book
    assert runtime.reserve_term_attempts([("slot", "row", "first-output")], "run1")
    with context.runtime_store() as reopened:
        assert not reopened.reserve_term_attempts([("slot", "row", "second-output")], "run2")
        assert reopened.reserve_term_attempts(
            [("slot", "row", "second-output")], "run3", retry=True
        )
        assert not reopened.reserve_term_attempts([("slot", "row", "second-output")], "run4")
        reopened.release_unstarted_term_attempts("run3")
        assert reopened.available_term_attempts([("slot", "row", "second-output")]) == (False,)


def test_background_plan_freezes_in_chunks_and_discards_late_result(book, monkeypatch):
    import threading
    import time
    from collections import deque

    from src.application.term_history_plan import HistoryPlanResult

    win = window(book)
    callbacks = deque()
    win.root = SimpleNamespace(after=lambda delay, callback: callbacks.append(callback))
    win._finish_term_consistency_plan = Mock()
    win._document.replace(["Alice"] * 1200, ["Old"] * 1200)
    main_thread = threading.get_ident()
    observed = []

    def build(**kwargs):
        observed.append((threading.get_ident(), len(kwargs["rows"])))
        return HistoryPlanResult(
            build_term_consistency_plan(
                book_id=book[0].book_id, language="en", rows=kwargs["rows"], rules=[]
            ),
            {},
        )

    monkeypatch.setattr("src.application.term_history_plan.build_history_plan", build)
    win._start_term_consistency_repair()
    assert win._term_plan_busy and not observed  # Only the first 512-row slice ran.
    deadline = time.monotonic() + 5
    while win._term_plan_busy and time.monotonic() < deadline:
        if callbacks:
            callbacks.popleft()()
        time.sleep(0.001)
    assert observed and observed[0][0] != main_thread and observed[0][1] == 1200
    win._finish_term_consistency_plan.assert_called_once()
    win._finish_term_consistency_plan.reset_mock()
    win._start_term_consistency_repair()
    win._document.update_target(0, "Later", manually_edited=True)
    while callbacks:
        callbacks.popleft()()
    win._finish_term_consistency_plan.assert_not_called()


def test_structured_snapshot_cache_is_bounded_and_content_identical():
    from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder

    builder = UsageSnapshotBuilder()
    rules = [GlossaryRule(f"Name{i}", f"Target{i}", "en") for i in range(1000)]
    for i in range(100):
        rules[i] = replace(rules[i], target=f"Edited{i}")
        digest, node = builder.node_for_rules(rules)
        assert len(builder._structured_cache) <= 8
        assert builder._structured_bytes <= 8 * 1024 * 1024
        if i % 13 == 0:
            assert digest == CanonicalRuleEncoder().encode(rules).digest
    hashes = builder._encoder.stats.content_hashes
    assert builder.node_for_rules(rules)[0] == digest
    assert builder._encoder.stats.content_hashes == hashes
    assert builder._encoder.stats.value_encodings == 1099


def test_reopened_snapshot_builder_reuses_stored_node(book):
    from src.infrastructure.book_runtime_store import BatchRecord, RowMetadata, UsageRecord

    context, store, runtime = book
    rules = store.load().confirmed_rules()
    first = UsageSnapshotBuilder(runtime)
    digest, node = first.node_for_rules(rules)
    runtime.save_commit(
        save_token="first",
        generation=1,
        output_digest="x",
        rows=[RowMetadata("r", 0)],
        batches=[BatchRecord("b", snapshot_digest=digest)],
        usage=[UsageRecord("r", "en", "b", digest)],
        snapshot_nodes=[node],
    )
    reopened = UsageSnapshotBuilder(runtime)
    again, stored = reopened.node_for_rules(rules)
    assert again == digest and stored == node
    runtime.save_commit(
        save_token="second", generation=2, output_digest="x", snapshot_nodes=[stored]
    )


def test_same_output_metadata_save_reuses_verified_root(book, monkeypatch):
    saver = BookSaveCoordinator(book[0])
    targets = ("translation",)
    saver.commit(
        save_token="a",
        generation=1,
        target_lines=targets,
        row_payload=(("r", 0, "Alice", targets[0], "en", "machine", False, 0, 0),),
    )
    monkeypatch.setattr(saver, "_chunk_digests", Mock(side_effect=AssertionError("must reuse")))
    result = saver.commit(
        save_token="b",
        generation=2,
        target_lines=targets,
        row_payload=(("r", 0, "Alice", targets[0], "en", "user_annotation", False, 1, 0),),
    )
    assert result.manifest_published and saver.verify_reopen(targets)
    assert saver.state_store.load().chunk_count == 1
    saver.close()


def test_history_instances_cannot_overwrite_newer_groups(tmp_path):
    first = TermSyncHistory(tmp_path)
    second = TermSyncHistory(tmp_path)
    first.groups()
    second.groups()
    first.record_group(TermChangeGroupEntry("a", "now", "committed"))
    second.record_group(TermChangeGroupEntry("b", "now", "committed"))
    first.record_group(TermChangeGroupEntry("c", "now", "committed"))
    assert {g.group_id for g in TermSyncHistory(tmp_path).groups()} == {"a", "b", "c"}


def test_corrupt_undo_journal_is_not_silently_replaced(tmp_path):
    path = tmp_path / "term_sync_history.jsonl"
    path.write_text("not valid json", encoding="utf-8")
    history = TermSyncHistory(tmp_path)
    with pytest.raises(OSError):
        history.record_group(TermChangeGroupEntry("a", "now", "committed"))
    assert path.read_text(encoding="utf-8") == "not valid json"


def test_prepared_inverse_can_resume_after_restart(book):
    from src.application.term_group_undo import resume_term_inverse

    win = window(book)
    win._document.update_target(0, "After", manually_edited=True)
    entry = group(win._document)
    history = win._term_sync_history()
    result = undo_term_change_group(
        document=win._document, entry=entry, history=history, defer_commit=True
    )
    pending = TermSyncHistory(book[0].history_dir).pending_inverse()
    assert pending and pending[0].journal_phase == "effects"
    # Simulate reopening the body before the failed inverse save.
    win._document.row(0).target = "After"
    win._document.row(0).edit_revision = entry.edited_rows[0].after_edit_revision
    resumed = resume_term_inverse(
        document=win._document, entry=pending[0], store=book[1], history=history, kind=pending[1]
    )
    assert resumed.applied_rows == 1 and win._document.row(0).target == "Before"


def test_consumption_sink_does_not_touch_tk_from_worker(book):
    import queue

    from src.ui.main_window import _BookUsageSink

    win = window(book)
    win._book_usage_mailbox = queue.SimpleQueue()
    win._on_usage_rows = Mock()
    sink = _BookUsageSink(win)
    rows = [{"index": 0, "language": "en"}]
    sink.submit_usage("fingerprint", rows)
    win._on_usage_rows.assert_not_called()
    context, document, queued = win._book_usage_mailbox.get_nowait()
    assert context is book[0] and document is win._document and queued is rows


def test_old_runtime_schema_migrates_consumption_without_loss(tmp_path):
    import sqlite3

    from src.infrastructure.book_runtime_store import (
        RUNTIME_SCHEMA_VERSION,
        BookRuntimeStore,
        _schema_script,
    )

    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    legacy = (
        _schema_script()
        .replace("WITHOUT ROWID", "")
        .replace(f"PRAGMA user_version = {RUNTIME_SCHEMA_VERSION}", "PRAGMA user_version = 1")
    )
    connection.executescript(legacy)
    connection.execute("INSERT INTO document_rows(row_id,row_index,language) VALUES('r',0,'en')")
    connection.execute(
        "INSERT INTO row_rule_usage(row_id,language,batch_id,rules_digest) VALUES('r','en','b','d')"
    )
    connection.execute("INSERT INTO row_rule_hits VALUES('r','en','Alice')")
    connection.commit()
    connection.close()
    with BookRuntimeStore(path) as upgraded:
        records = list(upgraded.iter_usage("en"))
        assert (
            len(records) == 1 and records[0].hits == ("Alice",) and records[0].rules_digest == "d"
        )
        assert (
            upgraded._connection.execute("PRAGMA user_version").fetchone()[0]
            == RUNTIME_SCHEMA_VERSION
        )


def test_normal_cell_undo_then_group_undo_does_not_restore_edit_twice(book):
    win = window(book)
    win._document.replace(["Alice"], ["Old"])
    win._document.annotate_target_language(0, "en")
    win._document.update_target(0, "New", manually_edited=True)
    command = CellEditCommand(
        win._document.row(0).row_id,
        2,
        "Old",
        "New",
        win._document.row(0).metadata_revision,
        edit_id="edit",
    )
    win._undo_stack = [command]
    win._on_manual_target_edit(0, "Old", "New")
    linked = win._undo_stack[-1]
    assert win._commit_saved_term_groups(win._document.version)
    win._document.update_target(0, "Old", manually_edited=True)
    win._note_term_cell_undo(linked, undone=True)
    history = win._term_sync_history()
    entry = history.latest_undoable_group()
    result = undo_term_change_group(
        document=win._document, entry=entry, store=book[1], runtime=book[2], history=history
    )
    assert result.restored_rules == 1 and result.conflict_rows == 0 and result.applied_rows == 0
    assert win._document.row(0).target == "Old"
    assert result.receipt.absorbed_edit_ids == ("edit",)
    win._absorb_cell_edits(result.receipt)
    assert win._undo_stack == []


def test_sequential_term_groups_rebase_only_verified_inverse_chain(book):
    win = window(book)
    win._document.replace(["Alice"], ["Old"])
    win._document.annotate_target_language(0, "en")
    win._document.update_target(0, "New", manually_edited=True)
    win._on_manual_target_edit(0, "Old", "New")
    assert win._commit_saved_term_groups(win._document.version)
    first = win._term_sync_history().latest_undoable_group()
    win._document.update_target(0, "Latest", manually_edited=True)
    win._on_manual_target_edit(0, "New", "Latest")
    assert win._commit_saved_term_groups(win._document.version)
    history = win._term_sync_history()
    latest = history.latest_undoable_group()
    assert latest.group_id != first.group_id
    undo_second = undo_term_change_group(
        document=win._document, entry=latest, store=book[1], runtime=book[2], history=history
    )
    assert undo_second.applied_rows == 1 and win._document.row(0).target == "New"
    assert undo_second.receipt.rule_restored_from == latest.rule_before
    # The proven prior write token and its replacement must survive reopening.
    history = TermSyncHistory(history.directory)
    first = history.latest_undoable_group()
    assert first.rule_after == undo_second.receipt.rule_after
    undo_first = undo_term_change_group(
        document=win._document, entry=first, store=book[1], runtime=book[2], history=history
    )
    assert undo_first.applied_rows == 1 and win._document.row(0).target == "Old"
    assert book[1].load().confirmed_rules()[0].target == "Old"


def test_different_book_commit_cannot_clear_paid_open_run(book):
    win = window(book)
    win._term_run_bindings = {"run": (book[0], win._document, win._document.version)}
    win._term_committed_rows = {"run": (win._document.version, {0})}
    win._last_term_save = ("other-book", win._document, win._document.version)
    win._autosave = SimpleNamespace(state="CLEAN")
    win._finish_term_open_run = Mock()
    win._watch_term_open_run("run")
    win._finish_term_open_run.assert_not_called()


def test_paid_confirmation_rechecks_live_row_and_policy_inputs(book, monkeypatch):
    win = window(book)
    win._document.annotate_target_language(0, "en")
    win._record_term_check = Mock()
    win._allow_paid_term_work = lambda _: True
    win._begin_term_open_run = Mock(return_value="run")
    row = win._document.row(0)
    plan = build_term_consistency_plan(
        book_id=book[0].book_id,
        language="en",
        rows=[PlanRow(0, row.row_id, "Alice", "Unrelated", False, "en", row.metadata_revision)],
        rules=book[1].load().confirmed_rules(),
    )

    def confirm(*args, **kwargs):
        win._document.update_target(0, "Later", manually_edited=True)
        return True

    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", confirm)
    win._finish_term_consistency_plan(book[1].load(), plan)
    win._begin_term_open_run.assert_not_called()
    win.translation_controller.retranslate_indices.assert_not_called()


def test_shared_runtime_history_stream_does_not_lose_large_shared_batch(book):
    context = book[0]
    saver = BookSaveCoordinator(context)
    builder = UsageSnapshotBuilder(saver.runtime)
    rules = [GlossaryRule("Alice", "Old", "en")]
    digest, node = builder.node_for_rules(rules)
    rows = [PlanRow(i, f"r{i}", "Alice", "Old", False, "en", 0) for i in range(1100)]
    saver.commit(
        save_token="shared",
        generation=1,
        target_lines=tuple(r.target for r in rows),
        row_payload=tuple(
            (r.row_id, r.index, r.source, r.target, "en", "machine", False, 0, 0) for r in rows
        ),
        usage_payload=tuple(
            (
                r.row_id,
                "en",
                "batch",
                digest,
                0,
                ("Alice",),
                hashlib.sha256(r.source.encode()).hexdigest(),
                hashlib.sha256(r.target.encode()).hexdigest(),
                r.metadata_revision,
                0,
            )
            for r in rows
        ),
        batch_payload=(("batch", "run", 0, 0, digest, "en", "chat", digest),),
        snapshot_nodes=(node,),
    )
    result = build_history_plan(
        book_id=context.book_id,
        language="en",
        rows=rows,
        rules=[replace(rules[0], target="New")],
        runtime_path=context.runtime_db_path,
        runtime_store=saver.runtime,
    )
    assert result.plan.history_complete and len(result.plan.patches) == 1100
    again = build_history_plan(
        book_id=context.book_id,
        language="en",
        rows=rows,
        rules=[replace(rules[0], target="New")],
        runtime_path=context.runtime_db_path,
        runtime_store=saver.runtime,
    )
    assert again.nodes_checked == 0 and again.plan.patches == result.plan.patches
    saver.close()


def _manual_plan(win, book, *, target="New", old="Old"):
    from src.application.term_consistency import FragmentPatch, TermConsistencyPlan

    row = win._document.row(0)
    patch = FragmentPatch(
        0,
        row.row_id,
        ("Alice", "en"),
        "Alice",
        old,
        target,
        (0, len(old)),
        row.target,
        row.metadata_revision,
        manual=True,
    )
    return TermConsistencyPlan(
        book_id=book[0].book_id,
        language="en",
        signature="manual-plan",
        rules_digest=rule_execution_digest(win._effective_glossary_rules("en")),
        manual_patch_proposals=(patch,),
        manual_pending_indices=(0,),
        summary={"manual_patch_proposals": 1},
    )


def test_manual_proposals_apply_only_after_confirmation(book, monkeypatch):
    """§5.4：人工行默认待应用；确认后只改确定术语片段。"""
    win = window(book)
    from tests.test_term_guidance_repairs_2026_12_06 import PumpRoot

    win.root = PumpRoot(win._document)
    win._refresh_rows_after_group_restore = Mock()
    win._record_term_check = Mock()
    win._document.annotate_target_language(0, "en")
    book[1].save(
        merge_term_change(
            book[1].load(), source="Alice", target="New", language="en", origin="user_edit"
        )
    )
    document = book[1].load()
    plan = _manual_plan(win, book)

    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: False)
    win._finish_term_consistency_plan(document, plan, apply_manual=True)
    assert win._document.row(0).target == "Old arrived."

    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    win._finish_term_consistency_plan(book[1].load(), plan, apply_manual=True)
    win.root.pump_until(lambda: not getattr(win, "_term_patch_active", False))
    assert win._document.row(0).target == "New arrived."
    assert win._document.row(0).manually_edited is False


def test_book_write_lease_blocks_same_output_and_reports_holder(book):
    """§4.1.1：主窗口实际写入占用与队列同资源互斥，并给出占用方。"""
    from src.application.book_write_lease import (
        BookWriteLeaseService,
        WriteIntent,
        WriteLeaseConflict,
    )

    context, _store, _runtime = book
    win = window(book)
    win.root = SimpleNamespace(after=Mock(), after_cancel=Mock())
    win._book_write_lease = None
    win._book_lease_context_id = None
    win._book_lease_retry_after_id = None
    resource = context.write_resources()[0]

    assert win._acquire_book_write_lease("测试") is True
    with pytest.raises(WriteLeaseConflict):
        BookWriteLeaseService().acquire(resource, "队列任务 t1", intent=WriteIntent.WRITE)

    win._release_book_write_lease()
    lease = BookWriteLeaseService().acquire(resource, "队列任务 t1", intent=WriteIntent.WRITE)
    try:
        assert win._acquire_book_write_lease("保存", notify=False) is False
        assert "队列任务 t1" in win.update_status.call_args.args[0]
    finally:
        lease.release()
    assert win._acquire_book_write_lease("保存", notify=False) is True
    win._release_book_write_lease()


def test_unchanged_history_needs_no_per_row_evidence(book):
    context = book[0]
    rows, _ = historical_book(context, count=3)
    rules = [GlossaryRule("Alice", "Old", "en")]
    args = dict(
        book_id=context.book_id,
        language="en",
        rows=rows,
        rules=rules,
        runtime_path=context.runtime_db_path,
    )
    first = build_history_plan(**args)
    assert first.plan.history_complete and first.nodes_checked >= 3
    with context.runtime_store() as runtime:
        assert (
            runtime._connection.execute("SELECT COUNT(*) FROM history_evidence").fetchone()[0] == 0
        )
    cached = build_history_plan(**args)
    assert cached.plan.history_complete and cached.nodes_checked == 0
