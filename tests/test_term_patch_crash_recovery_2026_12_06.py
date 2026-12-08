"""Durable prefix recovery for interrupted, sliced term patch jobs."""

from __future__ import annotations

from dataclasses import replace

import pytest

from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.application.term_group_undo import undo_term_change_group
from src.application.term_patch_application import FrozenPatchRows, prepare_term_patches
from src.application.term_sync_history import TermSyncHistory
from src.application.translation_document import RowSeed
from src.domain.book_glossary import BookAliasRule, BookEntity
from tests.test_term_complete_repairs import save
from tests.test_term_guidance_repairs_2026_12_06 import book as book_fixture
from tests.test_term_guidance_repairs_2026_12_06 import patch_window

book = book_fixture


def prepare(window, book, plan):
    context, store, saver = book
    return prepare_term_patches(
        FrozenPatchRows(
            {patch.index: replace(window._document.row(patch.index)) for patch in plan.patches}
        ),
        plan.patches,
        history=TermSyncHistory(context.history_dir),
        store=store,
        runtime=saver.runtime,
    )


def test_saved_partial_ui_slice_recovers_only_written_rows(book):
    window, plan = patch_window(book)
    context, store, saver = book
    window._start_term_patch_job(store.load(), plan)
    window.root.pump_until(lambda: window._document.row(0).target == "New")
    applied = sum(target == "New" for target in window._document.target_lines())
    assert 0 < applied <= 100
    # Simulate exit after autosave, before the next UI slice/final receipt.
    save(saver, window._document)
    history = TermSyncHistory(context.history_dir)
    assert len(history.groups()[0].planned_propagated_rows) == 350
    assert history.recover_prepared_groups(window._document, saver.runtime, store) == 1
    recovered = TermSyncHistory(context.history_dir).groups()[0]
    assert recovered.status == "committed"
    assert len(recovered.propagated_rows) == applied
    assert not recovered.planned_propagated_rows
    result = undo_term_change_group(
        document=window._document,
        entry=recovered,
        store=store,
        runtime=saver.runtime,
        history=history,
    )
    assert result.applied_rows == applied and result.conflict_rows == 0
    assert all(target == "Old" for target in window._document.target_lines())


@pytest.mark.parametrize("count", [0, 1, 2])
@pytest.mark.parametrize("legacy", [False, True])
def test_one_row_multi_group_prefix_recovery(book, count, legacy):
    window, _ = patch_window(book, count=1)
    context, store, saver = book
    window._document.replace(["Alice Bob"], ["OldA OldB"], seeds=(RowSeed("r", language="en"),))
    store.save(
        replace(
            store.load(),
            entities=(
                BookEntity(
                    "e",
                    "Names",
                    rules=(
                        BookAliasRule("Alice", "NewA", "en"),
                        BookAliasRule("Bob", "NewB", "en"),
                    ),
                ),
            ),
        )
    )
    plan = build_term_consistency_plan(
        book_id=context.book_id,
        language="en",
        rows=(PlanRow(0, "r", "Alice Bob", "OldA OldB", False, "en"),),
        rules=store.load().confirmed_rules(),
        retired_targets={("Alice", "en"): ("OldA",), ("Bob", "en"): ("OldB",)},
    )
    prepared = prepare(window, book, plan)
    assert len(prepared.operations) == 2
    if legacy:
        TermSyncHistory(context.history_dir).record_groups(
            tuple(
                replace(
                    receipt,
                    propagated_rows=receipt.planned_propagated_rows,
                    planned_propagated_rows=(),
                )
                for receipt in prepared.receipts
            )
        )
    for operation in prepared.operations[:count]:
        window._document.apply_term_target(operation.index, operation.change.after_target)
    save(saver, window._document)
    history = TermSyncHistory(context.history_dir)
    assert history.recover_prepared_groups(window._document, saver.runtime, store) == 2
    groups = history.groups()
    assert sum(len(group.propagated_rows) for group in groups) == count
    assert all(not group.planned_propagated_rows for group in groups)
    assert sum(group.status == "committed" for group in groups) == count
    assert history.recover_prepared_groups(window._document, saver.runtime, store) == 0


def test_later_ordinary_edit_cannot_prove_patch_intents(book):
    window, plan = patch_window(book, count=2)
    context, store, saver = book
    prepared = prepare(window, book, plan)
    window._document.apply_term_target(0, prepared.operations[0].change.after_target)
    window._document.update_target(0, "Human replacement", manually_edited=True)
    save(saver, window._document)
    history = TermSyncHistory(context.history_dir)
    assert history.recover_prepared_groups(window._document, saver.runtime, store) == 0
    entry = history.groups()[0]
    assert entry.status == "prepared" and len(entry.planned_propagated_rows) == 2
    assert not entry.propagated_rows


def test_unsaved_memory_does_not_authorize_recovery(book):
    window, plan = patch_window(book, count=2)
    context, store, saver = book
    save(saver, window._document, token="before")
    prepared = prepare(window, book, plan)
    window._document.apply_term_target(0, prepared.operations[0].change.after_target)
    history = TermSyncHistory(context.history_dir)
    assert history.recover_prepared_groups(window._document, saver.runtime, store) == 0
    assert history.groups()[0].status == "prepared"
