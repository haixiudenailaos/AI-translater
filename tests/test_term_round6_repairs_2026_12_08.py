"""Round-six save interruptions, scoped safety, edit provenance and candidate recovery."""

import hashlib
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.application.book_format_migration import BookFormatMigration
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import (
    BookRecoveryError,
    BookSaveCoordinator,
    load_row_seeds,
)
from src.application.book_state_mutation import BookStateConflict, BookStateMutation
from src.application.candidate_confirmation import adopt_candidate, reconcile_adoption_receipts
from src.application.candidate_store import CandidateStore
from src.application.document_state_store import DocumentStateStore
from src.application.term_consistency import PlanRow, forward_policy_key, row_rule_key
from src.application.term_pending_overflow import PendingRecoveryError, read_pending
from src.application.term_scoped_check import build_scoped_check
from src.application.term_sync_history import MetadataRowChange, TermSyncHistory
from src.application.translation_document import TranslationDocument
from src.domain.book_consistency import OpenRun
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import (
    CandidateDocument,
    CandidateLanguageState,
    SuggestionState,
    TermCandidate,
    TermOccurrence,
)
from src.infrastructure.book_runtime_store import BatchRecord
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from tests.test_cell_edit_command import _record, _window
from tests.test_term_guidance_and_round3_repairs_2026_12_07 import candidate_window
from tests.test_term_guidance_repairs_2026_12_06 import patch_window


@pytest.fixture
def saved(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    document = TranslationDocument()
    document.replace(["Alice", "Bob"], ["Old", "Bob"])
    saver = BookSaveCoordinator(context)
    _save(saver, document, "initial", 41)
    saver.close()
    return context, document


def _save(saver, document, token, generation):
    targets = tuple(document.target_lines())
    rows = document.metadata_snapshot(range(document.row_count))
    saver.prepare_snapshot(token, target_lines=targets, row_payload=rows)
    (saver.context.directory / "clipboard_target.txt").write_text(
        "\n".join(targets), encoding="utf-8"
    )
    return saver.commit(
        save_token=token, generation=generation, target_lines=targets, row_payload=rows
    )


def test_save_generation_survives_three_sessions(saved):
    context, document = saved
    with_saver = BookSaveCoordinator(context)
    try:
        assert with_saver.reconcile_reopen(tuple(document.target_lines()))
        outcome = _save(with_saver, document, "next-session", 2)
        assert outcome.generation == 42
        manifest = DocumentStateStore(context.state_path).load()
        assert (
            manifest.generation == with_saver.runtime.save_commit_row("next-session")["generation"]
        )
    finally:
        with_saver.close()
    reopened = BookSaveCoordinator(context)
    try:
        assert reopened.reconcile_reopen(tuple(document.target_lines()))
        assert reopened.verified_reopen
    finally:
        reopened.close()


def test_legacy_max_generation_manifest_is_repaired_only_after_body_verification(saved):
    context, document = saved
    state = DocumentStateStore(context.state_path)
    manifest = state.load()
    state.publish_manifest(replace(manifest, generation=99))
    saver = BookSaveCoordinator(context)
    try:
        assert saver.reconcile_reopen(tuple(document.target_lines()))
        assert state.load().generation == 41
    finally:
        saver.close()


@pytest.mark.parametrize("metadata_only", [True, False])
def test_interrupted_save_stages_metadata_and_can_resave_without_losing_body(saved, metadata_only):
    context, document = saved
    saver = BookSaveCoordinator(context)
    if not metadata_only:
        document.update_target(0, "Newest body", manually_edited=True)
    document.annotate_target_language(0, "en")
    targets = tuple(document.target_lines())
    rows = document.metadata_snapshot([0])
    saver.prepare_snapshot("interrupted", target_lines=targets, row_payload=rows)
    (context.directory / "clipboard_target.txt").write_text("\n".join(targets), encoding="utf-8")
    with patch.object(saver.runtime, "save_commit", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            saver.commit(
                save_token="interrupted", generation=2, target_lines=targets, row_payload=rows
            )
    saver.close()
    reopened = BookSaveCoordinator(context)
    try:
        assert reopened.reconcile_reopen(targets)
        assert not reopened.verified_reopen
        assert reopened.pending_manifest_token() == "interrupted"
        assert reopened.recovery_warning and not reopened.recovery_error
        dirty = []
        seeds = load_row_seeds(context, ["Alice", "Bob"], list(targets), dirty_indices=dirty)
        assert seeds[0].language == "en" and seeds[0].row_id == document.row(0).row_id
        assert dirty == [0]
        restored = TranslationDocument()
        restored.replace(["Alice", "Bob"], list(targets), seeds=seeds)
        _save(reopened, restored, "resaved", restored.version)
        assert not reopened.recovery_warning
        assert not reopened.runtime.enhancement_error
        assert context.state_path.stat().st_size < 64 * 1024
    finally:
        reopened.close()
    final = BookSaveCoordinator(context)
    try:
        assert final.reconcile_reopen(targets) and final.verified_reopen
        assert load_row_seeds(context, ["Alice", "Bob"], list(targets))[0].language == "en"
    finally:
        final.close()


def test_interrupted_intent_rejects_unexplained_body_and_broken_database(saved):
    context, document = saved
    saver = BookSaveCoordinator(context)
    saver.prepare_snapshot(
        "incomplete", target_lines=("Intended", "Bob"), row_payload=document.metadata_snapshot([0])
    )
    saver.close()
    reopened = BookSaveCoordinator(context)
    try:
        assert not reopened.reconcile_reopen(("Unexplained", "Bob"))
        with pytest.raises(BookRecoveryError):
            reopened.prepare("blocked")
    finally:
        reopened.close()


def test_pending_does_not_bypass_broken_completed_database(saved):
    context, document = saved
    saver = BookSaveCoordinator(context)
    saver.prepare_snapshot(
        "pending",
        target_lines=tuple(document.target_lines()),
        row_payload=document.metadata_snapshot([0]),
    )
    saver.runtime._connection.execute("DELETE FROM chunk_digests")
    saver.close()
    reopened = BookSaveCoordinator(context)
    try:
        assert not reopened.reconcile_reopen(tuple(document.target_lines()))
        with pytest.raises(BookRecoveryError):
            reopened.prepare("forbidden")
    finally:
        reopened.close()


def test_old_pending_without_staged_metadata_is_unknown_and_visible(saved):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    saver.prepare("legacy-pending")
    saver.close()
    reopened = BookSaveCoordinator(context)
    try:
        assert reopened.reconcile_reopen(("Latest", "Bob"))
        dirty = []
        seeds = load_row_seeds(context, ["Alice", "Bob"], ["Latest", "Bob"], dirty_indices=dirty)
        assert all(not seed.language and seed.manually_edited for seed in seeds)
        assert set(dirty) == {0, 1}
        assert reopened.recovery_warning and not reopened.verified_reopen
    finally:
        reopened.close()


def test_scoped_selected_rule_keeps_ownership_safety_context():
    alice = GlossaryRule("Alice", "NewAlice", "en")
    bob = GlossaryRule("Bob", "Old", "en")
    plan = build_scoped_check(
        book_id="book",
        rows=(PlanRow(0, "r", "Alice met Bob.", "Old", language="en"),),
        rules_for_language=lambda _: (alice, bob),
        action_rule_keys=frozenset({alice.key}),
        runtime=None,
        retired_targets={alice.key: ("Old",)},
    ).plan
    assert not plan.patches and not plan.retranslation_indices
    assert plan.review_items[0].state == "ambiguous_owner"


@pytest.mark.parametrize("guard", ["protection", "exception", "ambiguous"])
def test_scoped_other_rule_blocks_whole_line_retranslation(guard):
    alice = GlossaryRule("Alice", "NewAlice", "en")
    bob = GlossaryRule("Bob", "NewBob", "en")
    row = PlanRow(
        0,
        "r",
        "Alice met Bob.",
        "OldBob OldBob" if guard == "ambiguous" else "OldBob",
        language="en",
    )
    kwargs = (
        {
            "protected": (forward_policy_key("r", bob),),
        }
        if guard == "protection"
        else {
            "exceptions": (row_rule_key("r", bob, row.target),),
        }
        if guard == "exception"
        else {"retired_targets": {bob.key: ("OldBob",)}}
    )
    plan = build_scoped_check(
        book_id="book",
        rows=(row,),
        rules_for_language=lambda _: (alice, bob),
        action_rule_keys=frozenset({alice.key}),
        runtime=None,
        **kwargs,
    ).plan
    assert not plan.retranslation_indices and not plan.patches


def test_scoped_actions_do_not_fix_unselected_missing_rule():
    alice, bob = GlossaryRule("Alice", "NewAlice", "en"), GlossaryRule("Bob", "NewBob", "en")
    plan = build_scoped_check(
        book_id="book",
        rows=(PlanRow(0, "r", "Alice Bob", "NewAlice", language="en"),),
        rules_for_language=lambda _: (alice, bob),
        action_rule_keys=frozenset({alice.key}),
        runtime=None,
    ).plan
    assert not plan.has_actionable_work


def test_real_scoped_ui_keeps_other_rule_ownership_context(saved):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    store = context.glossary_store()
    window, _ = patch_window((context, store, saver), 1)
    window._document.update_source(0, "Alice met Bob.")
    window._document.annotate_target_language(0, "en")
    window.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    book = store.load()
    store.save(
        replace(
            book,
            entities=(
                replace(
                    book.entities[0],
                    rules=(replace(book.entities[0].rules[0], retired_targets=("Old",)),),
                ),
            ),
        )
    )
    rules = (GlossaryRule("Alice", "New", "en"), GlossaryRule("Bob", "Old", "en"))
    window._effective_glossary_rules = lambda language=None: rules
    try:
        window._start_term_consistency_repair(
            auto=True,
            selected_row_ids=frozenset({window._document.row(0).row_id}),
            selected_rule_keys=frozenset({("Alice", "en")}),
        )
        window.root.pump_until(
            lambda: not window._term_plan_busy and not getattr(window, "_term_patch_active", False)
        )
        assert window._document.row(0).target == "Old"
        assert window._last_term_plan.review_items[0].state == "ambiguous_owner"
    finally:
        saver.close()


def test_invalid_undo_disables_same_row_chain_but_undoes_other_row():
    window = _window(["Alice", "Bob"], ["old", "old"])
    window.translation_table.item.side_effect = lambda item_id, key=None, **kw: (
        [
            "1",
            window._document.row(int(item_id[4:])).source,
            window._document.row(int(item_id[4:])).target,
        ]
        if key == "values"
        else None
    )
    _record(window, 0, "old", "first")
    _record(window, 1, "old", "b1")
    invalid = _record(window, 0, "first", "second").with_group("g")
    window._undo_stack[-1] = invalid
    window._document.annotate_target_language(0, "en", overwrite=True)
    window.undo()
    assert window._document.row(0).target == "second"
    assert window._document.row(1).target == "old"
    assert not window._undo_stack and len(window._redo_stack) == 1
    assert len(window._disabled_cell_commands) == 2
    assert any(item.group_id == "g" for item, _ in window._disabled_cell_commands)
    window.redo()
    assert window._document.row(1).target == "b1"


@pytest.mark.parametrize(
    "source", ["cell_undo", "cell_redo", "group_undo", "group_redo", "auto_patch"]
)
def test_programmatic_source_never_learns_even_when_recording_history(source):
    window = _window(["Alice"], ["old"])
    assert window._apply_cell_value("row-0", 2, "new", source=source, record=True)
    window._on_manual_target_edit.assert_not_called()
    assert window._undo_stack[0].source == source
    assert not window._document.row(0).manually_edited


def test_user_edit_learns_independently_of_history_record_boolean():
    window = _window(["Alice"], ["old"])
    assert window._apply_cell_value("row-0", 2, "new", source="user_edit", record=False)
    window._on_manual_target_edit.assert_called_once_with(0, "old", "new")
    assert window._document.row(0).manually_edited


def test_ignored_orphan_intent_cannot_publish_rule(saved):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    candidates = CandidateStore(context.directory)
    candidate = TermCandidate("c", "Alice").with_draft("en", "New", origin="user")
    candidate = candidate.with_adoption_intent("en", {"operation_id": "orphan"})
    ignored = CandidateDocument(candidates=(candidate,)).with_candidate_statuses({"c": "ignored"})
    assert ignored.candidates[0].state_for("en").adoption_intent is None
    # Also refuse stale writers that persisted an ignored candidate with an intent.
    candidates.save(replace(ignored, candidates=(replace(candidate, status="ignored"),)))
    try:
        result = adopt_candidate(
            candidates=candidates,
            expected=candidates.load(),
            books=context.glossary_store(),
            runtime=saver.runtime,
            candidate_id="c",
            language="en",
            source="Alice",
            target="New",
            operation_id="orphan",
        )
        assert not result.rule_committed
        assert not context.glossary_store().load().entities
        assert candidates.load().candidates[0].status == "ignored"
    finally:
        saver.close()


def test_ignore_after_rule_commit_recovers_receipt_without_resurrecting_candidate(saved):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    candidates = CandidateStore(context.directory)
    candidates.save(
        CandidateDocument(
            candidates=(TermCandidate("c", "Alice").with_draft("en", "New", origin="user"),)
        )
    )
    original = candidates.publish_locked
    calls = 0

    def fail_receipt(document):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("candidate receipt offline")
        return original(document)

    try:
        with patch.object(candidates, "publish_locked", side_effect=fail_receipt):
            result = adopt_candidate(
                candidates=candidates,
                expected=candidates.load(),
                books=context.glossary_store(),
                runtime=saver.runtime,
                candidate_id="c",
                language="en",
                source="Alice",
                target="New",
            )
        assert result.rule_committed and not result.candidate_updated
        candidates.save(candidates.load().with_candidate_statuses({"c": "ignored"}))
        reconcile_adoption_receipts(
            candidates=candidates, books=context.glossary_store(), runtime=saver.runtime
        )
        restored = candidates.load().candidates[0]
        assert (
            restored.status == "ignored" and restored.state_for("en").adoption_receipt is not None
        )
        assert not context.glossary_store().load().consistency.unacknowledged_candidate_adoptions
    finally:
        saver.close()


@pytest.mark.parametrize("root", ["previous", "backup"])
def test_gc_preserves_unconsumed_batches_from_all_open_run_roots(saved, root):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    store = context.glossary_store()
    node = build_snapshot_node(CanonicalRuleEncoder().encode((GlossaryRule("Alice", "New", "en"),)))
    saver.runtime.register_snapshot_node(node)
    saver.runtime.save_commit(
        save_token="batch-only",
        generation=41,
        output_digest="unused",
        batches=(BatchRecord("kept-batch", "kept-run", 1, 1, node.digest, "en", "api", "exec"),),
    )
    book = store.load()
    store.save(
        book.with_consistency(
            replace(book.consistency, open_runs={"kept-run": OpenRun("kept-run")})
        )
    )
    if root == "backup":
        BookFormatMigration(context).create_upgrade_backup(label="test")
    store.save(book)
    if root == "backup":
        store.save(book)
    saver._batches_since_gc = 100
    try:
        saver.run_maintenance()
        assert not saver.maintenance_error
        assert saver.runtime.get_batch("kept-batch") is not None
        assert saver.runtime.resolve_snapshot(node.digest)
    finally:
        saver.close()


@pytest.mark.parametrize("corrupt", [False, True])
def test_pending_overflow_failure_is_recovery_error_and_preserves_state(saved, corrupt):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    ref = hashlib.sha256(b"expected").hexdigest()
    store = context.glossary_store()
    book = store.load()
    store.save(book.with_consistency(replace(book.consistency, pending_overflow_ref=ref)))
    before = store.path.read_bytes()
    if corrupt:
        path = context.history_dir / "pending_overflow" / (ref + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("tampered", encoding="utf-8")
    try:
        with pytest.raises(PendingRecoveryError, match="恢复"):
            read_pending(context.history_dir, ref)
        with pytest.raises(BookStateConflict, match="恢复"):
            BookStateMutation(store, saver.runtime).commit(
                lambda doc: doc.with_consistency(replace(doc.consistency, enabled=True))
            )
        assert saver.runtime.enhancement_error
        assert store.path.read_bytes() == before
    finally:
        saver.close()


def test_scoped_ui_missing_pending_block_displays_recovery_feedback(saved):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    store = context.glossary_store()
    window, _ = patch_window((context, store, saver), 1)
    book = store.load()
    store.save(book.with_consistency(replace(book.consistency, pending_overflow_ref="a" * 64)))
    window.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    try:
        window._start_term_consistency_repair()
        assert window._term_storage_error and saver.runtime.enhancement_error
        assert "恢复" in window.update_status.call_args.args[0]
        assert window._document.row(0).target == "Old"
    finally:
        saver.close()


def test_scan_occurrences_remap_human_ids_and_keep_translated_evidence(tmp_path):
    store = CandidateStore(tmp_path)
    previous = CandidateDocument(
        source_fingerprint="fp", candidates=(TermCandidate("human", "Alice"),)
    )
    scanned = CandidateDocument(
        source_fingerprint="fp", candidates=(TermCandidate("scan", "Alice"),)
    )
    store.write_occurrences([TermOccurrence("human", 3, "", 0, 5, "translated")])
    store.write_scan_occurrences(
        scanned, previous, [TermOccurrence("scan", 0, "", 0, 5, "scan")], previous=previous
    )
    assert {(row.candidate_id, row.origin) for row in store.read_occurrences()} == {
        ("human", "scan"),
        ("human", "translated"),
    }


def test_adopting_unedited_ai_suggestion_keeps_machine_channel(saved, monkeypatch):
    context, _ = saved
    saver = BookSaveCoordinator(context)
    window = candidate_window(context, saver.runtime, monkeypatch)
    candidate = TermCandidate("c", "Alice").with_language_state(
        "zh",
        CandidateLanguageState(ai_original=SuggestionState("Alice New", revision=3, source="ai")),
    )
    document = CandidateDocument(suggestion_language="zh", candidates=(candidate,))
    window._candidate_store.save(document)
    window._candidate_document = window._candidate_store.load()
    try:
        window.confirm_selected_candidates()
        state = window._candidate_store.load().candidates[0].state_for("zh")
        assert state.draft_target is None
        assert state.adoption_receipt.input_channel == "ai"
    finally:
        saver.close()


def test_bulk_annotation_capacity_failure_shows_feedback_before_writes():
    window = _window(["Alice"], ["old"])
    identity = object()
    window._metadata_action_context = lambda: identity
    window._ensure_term_storage_writable = Mock(side_effect=RuntimeError("capacity paused"))
    window._start_metadata_annotation_job(identity, list(range(300)), "en", False)
    assert not getattr(window, "_metadata_annotation_active", False)
    assert "capacity paused" in window.update_status.call_args.args[0]


def test_annotation_history_retention_has_durable_expiration_notice(tmp_path, monkeypatch):
    monkeypatch.setattr("src.application.term_sync_history.MAX_HISTORY_ENTRIES", 1)
    history = TermSyncHistory(tmp_path / "history")
    history.record_annotation(
        language="en", source="user", rows=(MetadataRowChange("r", 0),), operation_id="first"
    )
    history.record_annotation(
        language="zh", source="user", rows=(MetadataRowChange("r", 0),), operation_id="second"
    )
    assert "过期" in TermSyncHistory(history.directory).annotation_expiration_notice()
    assert "不可撤销" in TermSyncHistory(history.directory).annotation_expiration_notice()
