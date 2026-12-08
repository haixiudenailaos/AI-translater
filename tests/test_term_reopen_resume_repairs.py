"""Regressions for lazy history reads, durable resume and bounded recovery roots."""

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation, with_open_run
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_usage_store import PendingUsage, usage_payload
from src.application.term_consistency import PlanRow
from src.application.term_history_plan import build_history_plan
from src.application.term_sync_history import (
    KIND_GROUP_UNDO,
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import TranslationDocument
from src.application.translation_language_annotation import recover_language_annotations
from src.domain.book_consistency import MAX_OPEN_RUNS, ConsistencyState, OpenRun, PendingSyncChange
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import (
    CandidateDocument,
    CandidateLanguageState,
    SuggestionState,
    TermCandidate,
)
from src.infrastructure.book_runtime_store import (
    BatchRecord,
    BookRuntimeStore,
    RowMetadata,
    UsageRecord,
)
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow
from src.ui.term_history_window import TermHistoryWindow


@pytest.fixture
def context(tmp_path):
    return BookRegistry(tmp_path / "books").resolve_or_create("clipboard", clipboard_source="Alice")


@pytest.fixture
def large_history(tmp_path):
    history = TermSyncHistory(tmp_path / "history")
    history.record_annotation(
        language="en",
        source="user_annotation",
        operation_id="large",
        rows=[MetadataRowChange(str(i), i) for i in range(100000)],
    )
    return TermSyncHistory(history.directory)


def test_reopen_and_history_window_do_not_expand_100k_committed_annotation(
    large_history, monkeypatch
):
    expand = Mock(side_effect=AssertionError("committed annotation expanded"))
    monkeypatch.setattr(TermSyncHistory, "_expand_entry", expand)
    assert recover_language_annotations(TranslationDocument(), large_history, Mock()) == 0
    window = TermHistoryWindow.__new__(TermHistoryWindow)
    window.history = large_history
    window.retention_status = Mock()
    window.tree = Mock()
    window.tree.selection.return_value = ()
    window.tree.get_children.return_value = ()
    window._selection_changed = Mock()
    window.refresh()
    assert window.tree.insert.call_args.kwargs["values"][2] == 100000
    assert large_history._annotation_heads()[0]["rows_count"] == 100000
    expand.assert_not_called()


def test_undo_only_expands_selected_annotation(large_history, monkeypatch):
    large_history.record_annotation(
        language="en",
        source="user_annotation",
        operation_id="small",
        rows=[MetadataRowChange("last", 100000)],
    )
    original = TermSyncHistory._expand_entry
    expanded = []

    def expand(self, entry):
        expanded.append(entry["operation_id"])
        return original(self, entry)

    monkeypatch.setattr(TermSyncHistory, "_expand_entry", expand)
    assert large_history.latest_undoable_annotation().operation_id == "small"
    assert expanded == ["small"]


def test_pending_filter_applies_before_limit_and_after_latest_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr("src.application.term_sync_history.MAX_HISTORY_ENTRIES", 300)
    history = TermSyncHistory(tmp_path)
    entries = [
        dict(
            operation_id="pending",
            kind="metadata_annotation",
            created_at="",
            status="prepared",
            rows=[],
        ),
        dict(
            operation_id="done",
            kind="metadata_annotation",
            created_at="",
            status="prepared",
            rows=[],
        ),
        dict(
            operation_id="done",
            kind="metadata_annotation",
            created_at="",
            status="committed",
            rows=[],
        ),
    ]
    entries.extend(
        dict(
            operation_id=f"committed-{i}",
            kind="metadata_annotation",
            created_at="",
            status="committed",
            rows=[],
        )
        for i in range(220)
    )
    history.append_many(entries)
    assert [
        entry.operation_id
        for entry in history.metadata_entries(limit=1, statuses=("prepared", "effects"))
    ] == ["pending"]
    assert not history.metadata_entries(limit=0)
    assert not history.metadata_headers(limit=-1)


def test_changed_without_old_spelling_survives_mid_node_resume(tmp_path, monkeypatch):
    def sha(value):
        return hashlib.sha256(value.encode()).hexdigest()

    old = GlossaryRule("Alice", "Old", "en")
    node = build_snapshot_node(CanonicalRuleEncoder().encode([old]))
    rows = [PlanRow(i, str(i), "Alice", "unrelated", language="en") for i in range(1024)]
    clock = [0.0]
    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        runtime.save_commit(
            save_token="seed",
            generation=0,
            output_digest="",
            rows=[
                RowMetadata(r.row_id, r.index, sha(r.source), sha(r.target), language="en")
                for r in rows
            ],
            usage=[
                UsageRecord(
                    r.row_id,
                    "en",
                    "batch",
                    node.digest,
                    hits=("Alice",),
                    source_sha=sha(r.source),
                    target_sha=sha(r.target),
                    metadata_revision=0,
                    edit_revision=0,
                )
                for r in rows
            ],
            batches=[BatchRecord("batch", snapshot_digest=node.digest, language="en")],
            snapshot_nodes=[node],
        )
        stream = runtime.iter_history_usage

        def counted(*args, **kwargs):
            for item in stream(*args, **kwargs):
                clock[0] += 0.01
                yield item

        monkeypatch.setattr(runtime, "iter_history_usage", counted)
        monkeypatch.setattr("src.application.term_history_plan.time.perf_counter", lambda: clock[0])
        args = dict(
            book_id="book",
            language="en",
            rows=rows,
            rules=[replace(old, target="New")],
            runtime_store=runtime,
            runtime_path=None,
        )
        partial = build_history_plan(**args, budget_seconds=2).plan
        assert not partial.history_complete
        assert len(partial.historical_indices) == 256
        assert len(partial.history_unknown_indices) == 768
        resumed = build_history_plan(**args, budget_seconds=30).plan
        assert resumed.history_complete
        assert not resumed.history_unknown_indices
        assert len(resumed.historical_indices) == 1024
        assert len(resumed.retranslation_indices) == 1024
        cached = build_history_plan(**args)
        assert cached.nodes_checked == 0 and cached.plan.history_complete
        assert cached.plan.retranslation_indices == resumed.retranslation_indices


def check_window(context):
    window = MainWindow.__new__(MainWindow)
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["New"])
    window._book_context = context
    window._book_save_coordinator = None
    window._autosave = SimpleNamespace(state="CLEAN")
    window._last_term_save = (context.book_id, window._document, window._document.version)
    window.translation_controller = SimpleNamespace(is_translating=False)
    window._term_run_bindings = {}
    window._term_finished_runs = {}
    window._set_term_ui_state = Mock()
    return window


def completed_plan(**kwargs):
    return SimpleNamespace(
        history_complete=True,
        summary={"rows_checked": 1},
        signature="verified-current-input",
        language="en",
        is_fully_synced=True,
        **kwargs,
    )


def test_reopen_shows_capacity_pause_and_checks_saved_language_without_paid_work(context):
    store = context.glossary_store()
    store.save(
        replace(
            store.load(),
            consistency=ConsistencyState(
                enabled=True,
                capacity_paused=True,
                pause_reason="存储容量：400 MiB",
                open_runs={"old": OpenRun("old", language="fr")},
            ),
        )
    )
    window = check_window(context)
    del window._set_term_ui_state
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.config_manager = SimpleNamespace(get_app_config=lambda: {"target_language": "en"})
    window._update_term_control_states = Mock()
    window._start_term_consistency_repair = Mock()
    window.root = SimpleNamespace(after=Mock())
    window._restore_term_sync_after_open(context)
    assert window._term_ui_state.phase == "partial"
    assert "只作免费检查，自动修复已暂停" in window._term_ui_state.text
    assert "存储容量：400 MiB" in window._term_ui_state.text
    window.root.after.call_args.args[1]()
    options = window._start_term_consistency_repair.call_args.kwargs
    assert options["auto"] and options["check_only"]
    assert options["check_language"] == "fr"
    assert not options.get("allow_auto_paid")


def test_completed_free_check_preserves_capacity_and_other_diagnostics(context):
    store = context.glossary_store()
    reason = "存储容量：400 MiB\n上次费用待核"
    store.save(
        replace(
            store.load(),
            consistency=ConsistencyState(
                enabled=True, capacity_paused=True, pause_reason=reason, requires_full_check=True
            ),
        )
    )
    window = check_window(context)
    del window._set_term_ui_state
    assert not window._record_term_check(store.load(), completed_plan(), applied=0)
    state = store.load().consistency
    assert not state.requires_full_check
    assert state.capacity_paused and state.pause_reason == reason
    assert window._term_ui_state.phase == "partial"


@pytest.mark.parametrize(
    "blocked",
    [
        None,
        "partial",
        "unsaved",
        "applied",
        "translating",
        "save_failure",
        "stale_book",
        "wrong_book",
        "missing_signature",
    ],
)
def test_reopened_runs_clear_only_after_complete_saved_check(context, blocked, monkeypatch):
    store = context.glossary_store()
    current = store.load()
    store.save(
        replace(
            current,
            consistency=ConsistencyState(
                enabled=True,
                requires_full_check=True,
                pause_reason="interrupted",
                open_runs={"old": OpenRun("old", language="en", session_id="previous-session")},
            ),
        )
    )
    window = check_window(context)
    plan = completed_plan()
    if blocked == "partial":
        plan.history_complete = False
    elif blocked == "unsaved":
        window._last_term_save = None
    elif blocked == "translating":
        window.translation_controller.is_translating = True
    elif blocked == "wrong_book":
        plan.book_id = "other-book"
    elif blocked == "missing_signature":
        plan.signature = ""
    before = store.load()
    if blocked == "save_failure":
        monkeypatch.setattr(type(store), "save", Mock(side_effect=OSError("disk")))
    elif blocked == "stale_book":
        BookStateMutation(store).commit(
            lambda doc: replace(doc, consistency=replace(doc.consistency, pause_reason="changed"))
        )
    result = window._record_term_check(before, plan, applied=int(blocked == "applied"))
    state = store.load().consistency
    assert ("old" in state.open_runs) == bool(blocked)
    assert result == (blocked is None)
    if not blocked:
        assert state.pause_reason == "" and not state.requires_full_check


def test_full_check_preserves_other_language_and_active_run(context):
    store = context.glossary_store()
    BookStateMutation(store).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                requires_full_check=True,
                open_runs={
                    key: OpenRun(key, language=language)
                    for key, language in (("old", "en"), ("other", "fr"), ("active", "en"))
                },
            ),
        )
    )
    window = check_window(context)
    window._term_run_bindings = {"active": (context, window._document, 0)}
    window._record_term_check(store.load(), completed_plan(), applied=0)
    state = store.load().consistency
    assert set(state.open_runs) == {"other", "active"}
    assert state.requires_full_check


@pytest.mark.parametrize("large_fields", [False, True])
def test_run_accumulation_folds_into_full_check(context, large_fields):
    store = context.glossary_store()
    runs = {
        str(i): OpenRun(
            str(i), language="en", document_signature="s" * (20000 if large_fields else 1)
        )
        for i in range(MAX_OPEN_RUNS + 1)
    }
    BookStateMutation(store).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, open_runs=runs))
    )
    state = store.load().consistency
    assert len(state.open_runs) < MAX_OPEN_RUNS
    assert state.requires_full_check
    assert len(json.dumps(state.to_dict()).encode()) < 128 * 1024
    BookStateMutation(store).commit(lambda doc: with_open_run(doc, OpenRun("new", language="en")))
    assert "new" in store.load().consistency.open_runs


def test_language_switch_preserves_all_machine_channels(context):
    states = {
        language: CandidateLanguageState(
            ai_original=SuggestionState(target=target),
            local_suggestion=SuggestionState(target="local-" + target),
        )
        for language, target in (("en", "Alice"), ("fr", "Alicia"))
    }
    candidates = CandidateStore(context.directory)
    candidates.save(
        CandidateDocument(
            suggestion_language="en",
            candidates=(TermCandidate(id="c", source="Alice", language_states=states),),
        )
    )
    window = GlossaryWindow.__new__(GlossaryWindow)
    window._candidate_store = candidates
    window._current_target_language = lambda: "fr"
    window.book_context_provider = None
    window._render_candidates = Mock()
    window.candidate_status_label = Mock()
    window.resume_adoptions_button = Mock()
    window.load_candidates()
    projected = window._candidate_document
    assert projected.candidates[0].suggested_target == "Alicia"
    assert projected.candidates[0].language_states == states
    assert projected.project_suggestions_for("en").candidates[0].suggested_target == "Alice"


@pytest.mark.parametrize("available", ["missing", "new", "stored", "empty"])
def test_batch_payload_availability_matches_durable_nodes(context, available):
    node = build_snapshot_node(CanonicalRuleEncoder().encode([GlossaryRule("Alice", "New", "en")]))
    digest = "" if available == "empty" else node.digest
    item = PendingUsage(1, 0, "row", "en", "batch", "", digest, ())
    usage, batches = usage_payload([item])
    saver = BookSaveCoordinator(context)
    try:
        if available == "stored":
            saver.runtime.register_snapshot_node(node)
        saver.commit(
            save_token="save",
            generation=1,
            target_lines=("New",),
            row_payload=(("row", 0, "Alice", "New", "en", "machine", False, 0, 0),),
            usage_payload=usage,
            batch_payload=batches,
            snapshot_nodes=(node,) if available == "new" else (),
        )
        assert saver.runtime.get_batch("batch").payload_available == (
            available in ("new", "stored")
        )
    finally:
        saver.close()


def test_pending_overflow_never_resurrects_completed_tasks(context, monkeypatch):
    monkeypatch.setattr("src.domain.book_consistency.MAX_PENDING_SYNC_CHANGES", 2)
    store = context.glossary_store()
    old = {key: PendingSyncChange(key, language="en") for key in ("done", "kept")}
    BookStateMutation(store).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, pending_sync_changes=old))
    )
    pending = {key: PendingSyncChange(key, language="en") for key in ("kept", "new-1", "new-2")}
    BookStateMutation(store).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, pending_sync_changes=pending))
    )
    state = store.load().consistency
    assert "done" not in state.pending_sync_changes
    assert set(state.pending_sync_changes) == {"kept", "new-1"}
    assert state.requires_full_check


def test_group_row_blocks_roundtrip_inverse_and_gc(context, monkeypatch):
    rows = tuple(
        MetadataRowChange(str(i), i, before_target="Old", after_target="New") for i in range(1024)
    )
    group = TermChangeGroupEntry(
        "group", "", "committed", edited_rows=rows[:512], propagated_rows=rows[512:]
    )
    history = TermSyncHistory(context.history_dir)
    history.record_group(group)
    head = json.loads(history.path.read_text().splitlines()[0])
    assert "edited_rows" not in head and "propagated_rows" not in head
    assert head["edited_rows_count"] == head["propagated_rows_count"] == 512
    assert len(history.path.read_bytes()) < 4096
    reopened = TermSyncHistory(context.history_dir)
    expected = replace(group, book_id=context.book_id)
    assert reopened.find_group("group") == expected
    assert reopened.groups() == [expected]
    assert reopened.can_rebase_row(rows[0], "New", -1)
    inverse = replace(expected, group_id="inverse", related_group_id="group")
    reopened.record_group(inverse, kind=KIND_GROUP_UNDO)
    assert reopened.last_group_action("group") == inverse
    assert reopened.latest_redoable_group() == inverse
    assert reopened.gc_metadata_blocks() == 0
    block = context.history_dir / "metadata_blocks" / (head["propagated_rows_ref"][0] + ".zlib")
    assert block.exists()
    monkeypatch.setattr("src.application.term_sync_history.MAX_HISTORY_ENTRIES", 0)
    reopened.append({"kind": "other", "operation_id": "trim"})
    assert not block.exists()


def test_corrupt_group_block_preserves_manifest(context):
    history = TermSyncHistory(context.history_dir)
    history.record_group(
        TermChangeGroupEntry(
            "group",
            "",
            "committed",
            propagated_rows=tuple(MetadataRowChange(str(i), i) for i in range(300)),
        )
    )
    before = history.path.read_bytes()
    block = next((context.history_dir / "metadata_blocks").glob("*.zlib"))
    block.write_bytes(b"corrupt")
    with pytest.raises(OSError, match="历史分块不可读"):
        TermSyncHistory(context.history_dir).find_group("group")
    assert history.path.read_bytes() == before and block.read_bytes() == b"corrupt"


def test_group_blocks_split_long_translations_to_reader_byte_limit(context):
    rows = tuple(MetadataRowChange(str(i), i, after_target="x" * 16000) for i in range(300))
    group = TermChangeGroupEntry("long", "", "prepared", propagated_rows=rows)
    history = TermSyncHistory(context.history_dir)
    history.record_group(group)
    head = json.loads(history.path.read_text().splitlines()[0])
    assert len(head["propagated_rows_ref"]) > 1
    assert TermSyncHistory(context.history_dir).find_group("long").propagated_rows == rows


def test_run_compaction_keeps_just_started_run_with_equal_timestamp(context):
    store = context.glossary_store()
    stamp = "2026-12-05T00:00:00+00:00"
    runs = {f"z{i}": OpenRun(f"z{i}", started_at=stamp) for i in range(MAX_OPEN_RUNS)}
    BookStateMutation(store).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, open_runs=runs))
    )
    BookStateMutation(store).commit(
        lambda doc: with_open_run(doc, OpenRun("000-new", started_at=stamp))
    )
    state = store.load().consistency
    assert "000-new" in state.open_runs
    assert state.requires_full_check and len(state.open_runs) <= MAX_OPEN_RUNS // 2
