"""Regression coverage for the three independent review findings."""

import hashlib
from dataclasses import replace
from unittest.mock import Mock

import pytest

from src.application.book_output_revision import read_output_revision
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation
from src.application.book_write_lease import BookWriteLeaseService, WriteLeaseConflict
from src.application.glossary_edit_learning import propose_term_changes
from src.application.glossary_usage_store import UsageSnapshotBuilder
from src.application.term_consistency import (
    PlanRow,
    build_term_consistency_plan,
    forward_policy_key,
    row_rule_key,
)
from src.application.term_history_plan import build_history_plan
from src.application.term_policy_sets import build_inherited_repair_preview
from src.domain.glossary import GlossaryRule
from tests import test_term_audit_regressions as audit_regressions
from tests.test_cell_edit_command import _record, _window


@pytest.fixture
def saved_window(tmp_path):
    yield from audit_regressions.saved_window.__wrapped__(tmp_path)


def plan(row, rules, **kwargs):
    return build_term_consistency_plan(
        book_id="book", language="en-gb", rows=[row], rules=rules, **kwargs
    )


def test_parent_rule_is_checked_and_sibling_is_excluded():
    row = PlanRow(0, "r", "Alice", "Old", False, "en-gb", 0)
    parent = GlossaryRule("Alice", "New", "en")
    result = plan(
        row,
        [parent, GlossaryRule("Alice", "Sibling", "en-us")],
        retired_targets={parent.key: ("Old",)},
    )
    assert len(result.patches) == 1
    assert result.patches[0].new_fragment == "New"
    assert not plan(row, [GlossaryRule("Alice", "Sibling", "en-us")]).patches
    specific = GlossaryRule("Alice", "Specific", "en-gb")
    result = plan(row, [parent, specific], retired_targets={specific.key: ("Old",)})
    assert result.patches[0].new_fragment == "Specific"


def test_learning_inherited_rule_creates_current_language_proposal():
    result = propose_term_changes(
        source_line="Alice",
        old_target="Old",
        new_target="New",
        language="en-gb",
        rules=[GlossaryRule("Alice", "Old", "en")],
    )
    assert len(result.proposals) == 1
    assert result.proposals[0].language == "en-gb"
    assert result.proposals[0].rule_key == ("Alice", "en")


@pytest.mark.parametrize("legacy", [False, True])
def test_unrelated_fragment_patch_preserves_forward_protection_and_explicit_release(legacy):
    rule = GlossaryRule("Alice", "Parent", "en")
    row = PlanRow(0, "r", "Alice Bob", "OldAlice OldBob", False, "en-gb", 0)
    key = (
        row_rule_key(row.row_id, rule, row.target)
        if legacy
        else forward_policy_key(row.row_id, rule)
    )
    changed = replace(row, target="OldAlice NewBob")
    result = plan(changed, [rule], protected=[key], retired_targets={rule.key: ("OldAlice",)})
    assert not result.patches and result.protected_indices == (0,)
    preview = build_inherited_repair_preview(
        language="en-gb", rows=[changed], book_rules=[], inherited_rules=[rule], policies=[key]
    )
    assert preview.policy_keys == (key,)
    overridden = build_inherited_repair_preview(
        language="en-gb",
        rows=[changed],
        book_rules=[GlossaryRule("Alice", "Specific", "en-gb")],
        inherited_rules=[rule],
        policies=[key],
    )
    assert not overridden.candidates
    assert plan(
        changed,
        [replace(rule, target="Updated")],
        protected=[key],
        retired_targets={rule.key: ("OldAlice",)},
    ).patches


def test_history_parent_binding_produces_local_patch(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    old = GlossaryRule("Alice", "Old", "en")
    digest, node = UsageSnapshotBuilder().node_for_rules((old,))
    row = PlanRow(0, "r", "Alice arrived.", "Old arrived.", False, "en-gb", 0)
    with_saver = BookSaveCoordinator(context)
    try:
        with_saver.commit(
            save_token="history",
            generation=1,
            target_lines=(row.target,),
            row_payload=(("r", 0, row.source, row.target, "en-gb", "machine", False, 0, 0),),
            usage_payload=(
                (
                    "r",
                    "en-gb",
                    "batch",
                    digest,
                    0,
                    ("Alice",),
                    hashlib.sha256(row.source.encode()).hexdigest(),
                    hashlib.sha256(row.target.encode()).hexdigest(),
                    row.metadata_revision,
                    0,
                ),
            ),
            batch_payload=(("batch", "run", 0, 0, digest, "en-gb", "chat", digest),),
            snapshot_nodes=(node,),
        )
        result = build_history_plan(
            book_id=context.book_id,
            language="en-gb",
            rows=[row],
            rules=[replace(old, target="New")],
            runtime_path=None,
            runtime_store=with_saver.runtime,
        )
        assert result.plan.history_complete
        assert len(result.plan.patches) == 1
        assert result.plan.patches[0].apply(row.target) == "New arrived."
    finally:
        with_saver.close()


def test_autosave_disabled_keeps_dirty_book_occupied(saved_window):
    window = saved_window
    window._schedule_save_to_target()
    context = window._current_book_context()
    with pytest.raises(WriteLeaseConflict):
        BookWriteLeaseService().acquire_many(context.write_resources(), "queue")


def test_denied_edit_does_not_change_model_view_or_undo():
    window = _window(["Alice"], ["old"])
    window._acquire_book_write_lease = Mock(return_value=False)
    assert not window._apply_cell_value("row-0", 2, "new", source="user_edit")
    assert window._document.row(0).target == "old"
    assert not window._undo_stack
    assert all(not call.kwargs for call in window.translation_table.item.call_args_list)
    command = _record(window, 0, "old", "new")
    window.undo()
    assert window._undo_stack == [command] and not window._redo_stack
    assert window._document.row(0).target == "new"


def test_stale_dirty_save_preserves_queue_output_and_save_as_works(saved_window, tmp_path):
    window = saved_window
    output = tmp_path / "out.txt"
    output.write_text("old", encoding="utf-8")
    window.file_importer.current_target_path = output
    window._book_output_revision = read_output_revision(output)
    output.write_text("queue-completed-result", encoding="utf-8")
    assert not window._save_book_document(output, True)
    assert output.read_text(encoding="utf-8") == "queue-completed-result"
    assert window._document.row(0).target == "new"
    assert window._save_book_document(tmp_path / "separate.txt", True)
    assert (tmp_path / "separate.txt").read_text(encoding="utf-8") == "new"


def test_stale_clean_view_requests_reload_before_write(saved_window, tmp_path):
    window = saved_window
    output = tmp_path / "out.txt"
    output.write_text("old", encoding="utf-8")
    window.file_importer.current_target_path = output
    window.file_importer.reload_current_output = Mock()
    window._book_output_revision = read_output_revision(output)
    window._document.clear_dirty()
    window._unsaved_edits = False
    output.write_text("new queue output", encoding="utf-8")
    assert not window._acquire_book_write_lease("edit")
    window.file_importer.reload_current_output.assert_called_once_with(
        window._current_book_context()
    )
    assert not getattr(window, "_book_write_lease", None)


@pytest.mark.parametrize("interrupt", [False, True])
def test_full_translation_releases_only_saved_row_and_recovers_interrupt(
    tmp_path, monkeypatch, interrupt
):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    saver = BookSaveCoordinator(context)
    rule = GlossaryRule("Alice", "New", "en")
    keys = {forward_policy_key("r", rule), forward_policy_key("other", rule)}
    ref = saver.runtime.publish_immutable_set("policy", keys)
    BookStateMutation(context.glossary_store(), saver.runtime).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                forward_only_policies_ref=ref,
                forward_only_policy_revision=doc.revision + 1,
            ),
        )
    )
    digest, node = UsageSnapshotBuilder().node_for_rules((rule,))
    saver.prepare("full")
    if interrupt:
        monkeypatch.setattr(
            saver, "_complete_forward_release", Mock(side_effect=OSError("interrupted"))
        )
    args = dict(
        save_token="full",
        generation=1,
        target_lines=("New",),
        row_payload=(("r", 0, "Alice", "New", "en", "machine", False, 0, 0),),
        usage_payload=(
            (
                "r",
                "en",
                "batch",
                digest,
                0,
                ("Alice",),
                hashlib.sha256(b"Alice").hexdigest(),
                hashlib.sha256(b"New").hexdigest(),
                0,
                0,
            ),
        ),
        batch_payload=(
            (
                "batch",
                "run",
                0,
                0,
                digest,
                "en",
                "chat",
                digest,
                context.glossary_store().load().revision,
                True,
            ),
        ),
        snapshot_nodes=(node,),
    )
    try:
        if interrupt:
            outcome = saver.commit(**args)
            assert outcome.manifest_published
            assert "interrupted" in outcome.forward_release_error
            assert context.glossary_store().load().consistency.forward_only_policies_ref == ref
            saver.close()
            saver = BookSaveCoordinator(context)
            assert saver.reconcile_reopen(("New",))
        else:
            saver.commit(**args)
        current = context.glossary_store().load().consistency.forward_only_policies_ref
        assert saver.runtime.load_immutable_set(current) == frozenset(
            {forward_policy_key("other", rule)}
        )
        assert saver.runtime.get_prepare_token("forward-release-full") is None
    finally:
        saver.close()


def test_failed_consumption_commit_does_not_release_forward_policy(tmp_path, monkeypatch):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    saver = BookSaveCoordinator(context)
    rule = GlossaryRule("Alice", "New", "en")
    ref = saver.runtime.publish_immutable_set("policy", [forward_policy_key("r", rule)])
    BookStateMutation(context.glossary_store(), saver.runtime).commit(
        lambda doc: replace(
            doc, consistency=replace(doc.consistency, forward_only_policies_ref=ref)
        )
    )
    monkeypatch.setattr(saver.runtime, "save_commit", Mock(side_effect=OSError("database failure")))
    try:
        with pytest.raises(OSError, match="database failure"):
            saver.commit(
                save_token="failed",
                generation=1,
                target_lines=("New",),
                usage_payload=(("r", "en", "batch", "", 0, ("Alice",)),),
            )
        assert context.glossary_store().load().consistency.forward_only_policies_ref == ref
        saver._complete_forward_release("failed")
        assert context.glossary_store().load().consistency.forward_only_policies_ref == ref
    finally:
        saver.close()


def test_fragment_only_save_does_not_release_policy(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    saver = BookSaveCoordinator(context)
    ref = saver.runtime.publish_immutable_set(
        "policy", [forward_policy_key("r", GlossaryRule("Alice", "New", "en"))]
    )
    BookStateMutation(context.glossary_store(), saver.runtime).commit(
        lambda doc: replace(
            doc, consistency=replace(doc.consistency, forward_only_policies_ref=ref)
        )
    )
    try:
        saver.commit(save_token="patch", generation=1, target_lines=("OldAlice NewBob",))
        assert context.glossary_store().load().consistency.forward_only_policies_ref == ref
    finally:
        saver.close()


def test_external_write_after_main_acquires_lease_is_detected(saved_window, tmp_path):
    window = saved_window
    output = tmp_path / "out.txt"
    output.write_text("old", encoding="utf-8")
    window.file_importer.current_target_path = output
    window._book_output_revision = read_output_revision(output)
    assert window._acquire_book_write_lease("edit")
    output.write_text("external writer", encoding="utf-8")
    assert not window._save_book_document(output, True)
    assert output.read_text(encoding="utf-8") == "external writer"
    assert window._document.row(0).target == "new"


def test_save_worker_refuses_changed_output_after_debounce(saved_window, tmp_path):
    from src.application.autosave import SAVE_FAILED

    window = saved_window
    output = tmp_path / "out.txt"
    output.write_text("old", encoding="utf-8")
    window.file_importer.current_target_path = output
    window._book_output_revision = read_output_revision(output)
    window._autosave.output_guard = window._expected_save_output
    assert window._acquire_book_write_lease("edit")
    window._autosave.set_save_paths(output, None)
    window._autosave.mark_dirty(source="edit")
    output.write_text("edited elsewhere", encoding="utf-8")
    assert not window._autosave.flush(timeout=5)
    assert window._autosave.state == SAVE_FAILED
    assert output.read_text(encoding="utf-8") == "edited elsewhere"
