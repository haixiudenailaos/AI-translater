"""Round-four authorization, local learning, provenance and group-pause regressions."""

from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_state_mutation import BookStateMutation
from src.application.cell_edit_stack import CellEditCommand
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_edit_learning import propose_term_changes
from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.application.term_group_pause import CELL_UNDO_PAUSE_REASON, filter_paused_actions
from src.application.term_history_plan import build_history_plan
from src.application.term_pending_overflow import all_pending
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import RowSeed
from src.domain.book_consistency import PendingSyncChange
from src.domain.book_glossary import BookAliasRule, BookEntity
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument, SuggestionState, TermCandidate
from tests.test_term_complete_repairs import book as book_fixture
from tests.test_term_guidance_repairs_2026_12_06 import patch_window

book = book_fixture


@pytest.mark.parametrize("version", [1, 2])
def test_empty_legacy_candidate_does_not_invent_an_unscoped_suggestion(version):
    document = CandidateDocument.from_dict(
        {"schema_version": version, "candidates": [{"id": "c", "source": "Alice"}]}
    )
    assert document.candidates[0].legacy_unscoped_suggestion is None
    assert not document.candidates[0].language_states


@pytest.mark.parametrize(
    "new",
    [
        "爱丽丝见到了鲍勃。她走了。",
        "那天，爱丽丝见到了鲍勃。",
        "爱丽丝见到了鲍勃，然后离开了。",
    ],
)
def test_unrelated_edits_do_not_cancel_unique_local_learning(new):
    result = propose_term_changes(
        source_line="Alice met Bob.",
        old_target="艾丽斯见到了鲍勃。",
        new_target=new,
        language="zh",
        rules=[GlossaryRule("Alice", "艾丽斯", "zh"), GlossaryRule("Bob", "鲍勃", "zh")],
    )
    assert [(item.source, item.old_target, item.new_target) for item in result.proposals] == [
        ("Alice", "艾丽斯", "爱丽丝")
    ]
    assert result.ambiguous
    assert all(item.source != "Alice" for item in result.ambiguous)
    assert all("爱丽丝" not in item.new_target for item in result.ambiguous)


@pytest.mark.parametrize(
    "old,new",
    [
        ("艾丽斯见到了鲍勃。", "艾丽斯新名见到了鲍勃。"),
        ("艾丽斯见到了艾丽斯。", "爱丽丝见到了艾丽斯。"),
        ("艾丽斯见到了鲍勃。", "他们随后走了。"),
    ],
)
def test_boundary_repeated_and_cross_term_edits_stay_ambiguous(old, new):
    result = propose_term_changes(
        source_line="Alice met Bob.",
        old_target=old,
        new_target=new,
        language="zh",
        rules=[GlossaryRule("Alice", "艾丽斯", "zh"), GlossaryRule("Bob", "鲍勃", "zh")],
    )
    assert not result.proposals and result.ambiguous


def test_unique_local_edit_with_unrelated_tail_publishes_rule_and_schedules_sync(book):
    context, store, saver = book
    window, _ = patch_window(book, 1)
    old, new = "艾丽斯见到了鲍勃。", "爱丽丝见到了鲍勃。她走了。"
    store.save(
        replace(
            store.load(),
            entities=(
                BookEntity(
                    "e",
                    rules=(
                        BookAliasRule("Alice", "艾丽斯", "zh"),
                        BookAliasRule("Bob", "鲍勃", "zh"),
                    ),
                ),
            ),
        )
    )
    window._document.replace(["Alice met Bob."], [old], seeds=(RowSeed("r", language="zh"),))
    window._document.update_target(0, new, manually_edited=True)
    window._undo_stack = []
    window.config_manager = SimpleNamespace(
        get_glossary=lambda: {"terms": []}, glossary_load_error=""
    )
    window._on_manual_target_edit(0, old, new)
    rules = {rule.source: rule.target for rule in store.load().confirmed_rules()}
    assert rules == {"Alice": "爱丽丝", "Bob": "鲍勃"}
    pending = all_pending(store.load().consistency, context.history_dir)
    assert pending["Alice\x1fzh"].change_group
    assert any(callback == window._on_book_rules_changed for callback in window.root.pending)
    assert "其余差异保留待确认" in window.update_status.call_args.args[0]
    assert not saver.runtime.term_attempts_recovery_error


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("language", ["zh", ""])
@pytest.mark.parametrize(
    "evidence", [{"ai_confidence": "high"}, {"suggestion_evidence_count": 4}, {}]
)
def test_legacy_projection_is_protected_unknown_draft(version, language, evidence):
    document = CandidateDocument.from_dict(
        {
            "schema_version": version,
            "suggestion_language": language,
            "candidates": [
                {"id": "c", "source": "Alice", "suggested_target": "人工改名", **evidence}
            ],
        }
    )
    state = document.candidates[0].state_for(language)
    assert state.draft_target == "人工改名" and state.draft_origin == "legacy_unknown"
    assert state.ai_original is None and state.local_suggestion is None
    if not language:
        assert document.candidates[0].legacy_unscoped_suggestion == "人工改名"
    assert CandidateDocument.from_dict(document.to_dict()) == document


def test_existing_language_channels_take_precedence_over_legacy_projections():
    candidate = TermCandidate("c", "Alice").with_ai_suggestion(
        "zh", SuggestionState("真AI", source="ai")
    )
    candidate = candidate.with_draft("zh", "", origin="user")
    raw = CandidateDocument(suggestion_language="zh", candidates=(candidate,)).to_dict()
    raw["candidates"][0]["suggested_target"] = "过期投影"
    raw["candidates"][0]["ai_confidence"] = "high"
    restored = CandidateDocument.from_dict(raw).candidates[0]
    assert restored.state_for("zh") == candidate.state_for("zh")


@pytest.mark.parametrize("level", [FeatureLevel.TRANSLATION_REPAIR, FeatureLevel.FULL])
def test_legacy_paid_run_only_follows_with_free_check_even_on_duplicate_callbacks(
    book, monkeypatch, level
):
    context, store, saver = book
    window, _ = patch_window(book, 2)
    window.feature_availability = FeatureAvailability(level)
    window._document.replace(
        ["Alice", "Bob"],
        ["Wrong", "OldBob"],
        seeds=(
            RowSeed("a", language="en"),
            RowSeed("b", language="en"),
        ),
    )
    rules = (*store.load().confirmed_rules(), GlossaryRule("Bob", "NewBob", "en"))
    window._effective_glossary_rules = lambda language=None: rules
    window.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    window._paid_term_input_guard = lambda plan: "current"
    window._allow_paid_term_work = Mock(return_value=True)
    window._resume_term_capacity_pause = Mock(return_value=True)
    window.translation_controller.retranslate_indices = Mock(return_value=True)
    window.translation_controller._current_run_id = "controller"
    asked = Mock(return_value=True)
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", asked)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    window.run_book_term_recheck()
    window.root.pump_until(lambda: not window._term_plan_busy)
    asked.assert_called_once()
    window.translation_controller.retranslate_indices.assert_called_once_with(
        (0,), run_label="term_recheck"
    )
    run_id = window._term_controller_runs["controller"]
    assert run_id in window._term_legacy_runs
    window._document.update_target(0, "New")
    window._term_committed_rows = {run_id: (window._document.version, {0})}
    window._term_finished_runs = {run_id: True}
    window._autosave = SimpleNamespace(state="CLEAN")
    window._last_term_save = (context.book_id, window._document, window._document.version)
    window._start_term_consistency_repair = Mock()
    window._watch_term_open_run(run_id)
    window._watch_term_open_run(run_id)
    window._start_term_consistency_repair.assert_called_once_with(auto=True, check_only=True)
    full = build_history_plan(
        book_id=context.book_id,
        language="en",
        rows=tuple(
            PlanRow(i, window._document.row(i).row_id, source, target, language="en")
            for i, (source, target) in enumerate(
                zip(window._document.source_lines(), window._document.target_lines(), strict=False)
            )
        ),
        rules=rules,
        runtime_path=context.runtime_db_path,
        runtime_store=saver.runtime,
    ).plan
    assert full.retranslation_indices == (1,)


@pytest.fixture
def grouped_window(book):
    context, store, saver = book
    window, _ = patch_window(book, 3)
    window._document.replace(
        ["Alice", "Alice", "Bob"],
        ["New", "Old", "OldBob"],
        seeds=tuple(RowSeed(f"r{i}", language="en") for i in range(3)),
    )
    store.save(
        replace(
            store.load(),
            entities=(
                BookEntity(
                    "e",
                    rules=(
                        BookAliasRule(
                            "Alice", "New", "en", operation_id="ga", retired_targets=("Old",)
                        ),
                        BookAliasRule(
                            "Bob", "NewBob", "en", operation_id="gb", retired_targets=("OldBob",)
                        ),
                    ),
                ),
            ),
        )
    )
    BookStateMutation(store, saver.runtime).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                pending_sync_changes={
                    key: PendingSyncChange(key, language="en", change_group=group)
                    for key, group in (("Alice\x1fen", "ga"), ("Bob\x1fen", "gb"))
                },
            ),
        )
    )
    history = TermSyncHistory(context.history_dir)
    history.record_groups(
        tuple(
            TermChangeGroupEntry(
                group,
                "",
                "committed",
                rule_keys=(f"{name}\x1fen",),
                edited_rows=(
                    MetadataRowChange(
                        "r0", 0, before_target="Old", after_target="New", edit_id="edit"
                    ),
                )
                if group == "ga"
                else (),
            )
            for group, name in (("ga", "Alice"), ("gb", "Bob"))
        )
    )
    window._term_sync_history = lambda: history
    window._term_sync_paused = False
    window._term_plan_cancel = Event()
    window._term_consistency_coordinator = SimpleNamespace(stop=Mock(), resume=Mock())
    window.translation_controller = SimpleNamespace(
        is_translating=False, stop_translation=Mock(), _result_target_language="en"
    )
    window._record_term_check = Mock(return_value=False)
    yield window, history


@pytest.mark.parametrize("undone", [True, False])
def test_cell_takeover_persists_only_its_group_pause_and_other_group_can_patch(
    book, grouped_window, undone
):
    context, store, _ = book
    window, history = grouped_window
    command = CellEditCommand("r0", 2, "Old", "New", edit_id="edit", group_id="ga")
    window._note_term_cell_undo(command, undone=undone)
    assert not window._term_sync_paused and not window._term_plan_cancel.is_set()
    window._term_consistency_coordinator.stop.assert_not_called()
    window.translation_controller.stop_translation.assert_not_called()
    pending = all_pending(store.load().consistency, context.history_dir)
    assert pending["Alice\x1fen"].status == "paused"
    assert pending["Alice\x1fen"].pause_reason == CELL_UNDO_PAUSE_REASON
    assert pending["Bob\x1fen"].status == "pending"
    assert history.find_group("ga").edited_rows[0].cell_undone == undone
    # Reopen the state and discard in-memory flags: the group pause still applies.
    window._term_cell_paused_groups = set()
    plan = build_term_consistency_plan(
        book_id=context.book_id,
        language="en",
        rules=store.load().confirmed_rules(),
        rows=tuple(
            PlanRow(
                i,
                f"r{i}",
                window._document.row(i).source,
                window._document.row(i).target,
                language="en",
            )
            for i in range(3)
        ),
        retired_targets={("Alice", "en"): ("Old",), ("Bob", "en"): ("OldBob",)},
    )
    window._finish_term_consistency_plan(store.load(), plan, auto=True)
    window.root.pump_until(lambda: not getattr(window, "_term_patch_active", False))
    assert window._document.row(1).target == "Old"
    assert window._document.row(2).target == "NewBob"
    assert 1 in window._last_term_plan.review_pending_indices
    assert not window._last_term_plan.is_fully_synced


def test_paused_group_blocks_whole_row_retranslation_and_late_results_only_for_its_rows(
    book, grouped_window
):
    _, store, _ = book
    window, _ = grouped_window
    window._pause_term_cell_group("ga")
    window._document.replace(
        ["Alice Bob", "Bob"],
        ["Missing", "OldBob"],
        seeds=(
            RowSeed("ab", language="en"),
            RowSeed("b", language="en"),
        ),
    )
    plan = build_term_consistency_plan(
        book_id="book",
        language="en",
        rules=store.load().confirmed_rules(),
        rows=(
            PlanRow(0, "ab", "Alice Bob", "Missing", language="en"),
            PlanRow(1, "b", "Bob", "OldBob", language="en"),
        ),
    )
    filtered = filter_paused_actions(
        plan,
        window._cell_paused_term_keys(store.load()),
        store.load().confirmed_rules(),
        lambda i: window._document.row(i).source,
    )
    assert filtered.retranslation_indices == (1,)
    updates = {0: "New NewBob", 1: "NewBob"}
    window._prepare_term_translation_writes("controller", updates)
    assert updates == {1: "NewBob"}


@pytest.mark.parametrize("affected", [False, True])
def test_cell_group_pause_does_not_cancel_unrelated_paid_run(book, grouped_window, affected):
    _, store, _ = book
    window, _ = grouped_window
    window.translation_controller.is_translating = True
    window.translation_controller._current_mode = "term_recheck"
    window.translation_controller._current_run_id = "controller"
    window._term_controller_runs = {"controller": "run"}
    window._term_requested_rows = {"run": {1 if affected else 2}}
    window._pause_term_cell_group("ga")
    assert window.translation_controller.stop_translation.called == affected
    assert not window._term_sync_paused
    assert (
        all_pending(store.load().consistency, book[0].history_dir)["Bob\x1fen"].status == "pending"
    )


def test_only_explicit_repair_resumes_a_cell_paused_group(book, grouped_window):
    _, store, _ = book
    window, _ = grouped_window
    window._pause_term_cell_group("ga")
    assert window._cell_paused_term_keys(store.load()) == {("Alice", "en")}
    window._resume_term_cell_groups(store, store.load(), frozenset({("Bob", "en")}))
    assert window._cell_paused_term_keys(store.load()) == {("Alice", "en")}
    window._resume_term_cell_groups(store, store.load())
    assert not window._cell_paused_term_keys(store.load())


def test_group_pause_and_resume_preserve_overflow_pending(book, grouped_window, monkeypatch):
    context, store, saver = book
    window, _ = grouped_window
    monkeypatch.setattr("src.domain.book_consistency.MAX_PENDING_SYNC_CHANGES", 1)
    # Force both groups through the production spill/publish path.
    BookStateMutation(store, saver.runtime).commit(
        lambda doc: replace(doc, revision=doc.revision + 1)
    )
    assert store.load().consistency.pending_overflow_ref
    window._pause_term_cell_group("gb")
    pending = all_pending(store.load().consistency, context.history_dir)
    assert pending["Alice\x1fen"].status == "pending"
    assert pending["Bob\x1fen"].status == "paused"
    window._term_cell_paused_groups = set()
    window._resume_term_cell_groups(store, store.load(), frozenset({("Bob", "en")}))
    pending = all_pending(store.load().consistency, context.history_dir)
    assert len(pending) == 2
    assert all(change.status == "pending" for change in pending.values())


@pytest.mark.parametrize("scope", ["legacy", "scoped", "enhanced"])
@pytest.mark.parametrize("stopped", [False, True])
def test_interrupted_group_followup_keeps_original_authorization(grouped_window, scope, stopped):
    window, _ = grouped_window
    window._term_cell_interrupted_runs = {"run"}
    window._term_legacy_runs = {"run"} if scope == "legacy" else set()
    window._term_scoped_runs = {"run": "en"} if scope == "scoped" else {}
    window._term_sync_paused = stopped
    window._start_term_consistency_repair = Mock()
    window._resume_other_term_groups_after_cell_undo("run")
    if stopped:
        window._start_term_consistency_repair.assert_not_called()
    elif scope == "enhanced":
        window._start_term_consistency_repair.assert_called_once_with(
            auto=True, allow_auto_paid=True
        )
    else:
        window._start_term_consistency_repair.assert_called_once_with(auto=True, check_only=True)
    # Repeated completion callbacks cannot re-grant the interrupted run.
    window._resume_other_term_groups_after_cell_undo("run")
    assert window._start_term_consistency_repair.call_count == (0 if stopped else 1)
