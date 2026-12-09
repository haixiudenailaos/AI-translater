"""Real-store failure and recovery regressions for both December 4 reviews."""

from __future__ import annotations

import json
import threading
import time
import tkinter as tk
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import (
    BookRecoveryError,
    BookSaveCoordinator,
    load_row_seeds,
)
from src.application.book_state_mutation import (
    BookStateConflict,
    BookStateMutation,
    merge_term_change,
)
from src.application.book_write_lease import BookWriteLeaseService
from src.application.candidate_confirmation import adopt_candidate, reconcile_adoption_receipts
from src.application.candidate_store import CandidateStore
from src.application.document_session import DocumentSession, SessionKind
from src.application.document_state_store import DocumentStateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_activity import book_lock, encode_rules
from src.application.glossary_edit_learning import propose_term_changes
from src.application.glossary_usage_store import UsageSnapshotBuilder
from src.application.term_consistency import FragmentPatch, TermConsistencyPlan
from src.application.term_consistency_ui_state import pending_page
from src.application.term_group_undo import redo_term_change_group, undo_term_change_group
from src.application.term_sync_history import TermSyncHistory
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.book_consistency import ConsistencyState
from src.domain.book_glossary import BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.infrastructure.book_runtime_store import BookRuntimeStore, RuntimeStoreError
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.file_importer import FileImporter
from src.ui.main_window import MainWindow


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice Bob"
    )
    store = context.glossary_store()
    store.save(
        BookGlossaryDocument(book_id=context.book_id, consistency=ConsistencyState(enabled=True))
    )
    saver = BookSaveCoordinator(context)
    yield context, store, saver
    saver.close()


def window(book):
    context, store, saver = book
    win = MainWindow.__new__(MainWindow)
    win.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    win._document = TranslationDocument()
    win._document.replace(["Alice Bob"], ["OldA OldB"])
    win._document.annotate_target_language(0, "en")
    win._current_book_context = lambda: context
    win._book_glossary_store_for_state = lambda: store
    win._book_save_coordinator = saver
    win._schedule_save_to_target = Mock()
    win.update_status = Mock()
    win._set_term_ui_state = Mock()
    win.translation_controller = SimpleNamespace(is_translating=False)
    win._autosave = SimpleNamespace(state="CLEAN")
    win.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": []})
    return win


def save(saver, document, token="save"):
    saver.prepare(token)
    return saver.commit(
        save_token=token,
        generation=document.version,
        target_lines=tuple(document.target_lines()),
        row_payload=document.metadata_snapshot(None),
    )


def test_gc_advances_past_live_pages_and_eventually_revisits_released_roots(tmp_path):
    runtime = BookRuntimeStore(tmp_path / "gc.sqlite3")
    try:
        encoder = CanonicalRuleEncoder()
        nodes = tuple(
            build_snapshot_node(encoder.encode([GlossaryRule(f"Name{i}", "value", "en")]))
            for i in range(1101)
        )
        runtime.save_commit(
            save_token="fixture", generation=1, output_digest="", snapshot_nodes=nodes
        )
        protected = tuple(node.digest for node in nodes[:-1])
        # A live prefix longer than a scan must not starve the orphan at the end.
        assert runtime.gc(protected=protected) == 0
        for _ in range(8):
            runtime.gc(protected=protected)
            if runtime.resolve_node(nodes[-1].digest) is None:
                break
        assert runtime.resolve_node(nodes[-1].digest) is None
        assert all(runtime.resolve_node(digest) is not None for digest in protected)
        # After wraparound, formerly protected nodes become collectible too.
        for _ in range(12):
            assert runtime.gc(max_items=100_000) <= 1000
            if not runtime.stats()["nodes"]:
                break
        assert runtime.stats()["nodes"] == 0
    finally:
        runtime.close()


def test_gc_retains_unfinished_tokens_regardless_of_age(tmp_path):
    runtime = BookRuntimeStore(tmp_path / "gc-tokens.sqlite3")
    try:
        node = build_snapshot_node(
            CanonicalRuleEncoder().encode([GlossaryRule("Alice", "value", "en")])
        )
        runtime.register_snapshot_node(node)
        runtime.put_prepare_token("live", "rule_snapshot", {"digest": node.digest})
        db = runtime._connection
        db.execute("BEGIN IMMEDIATE")
        db.executemany(
            "INSERT INTO prepare_tokens VALUES(?,?,?,?)",
            ((f"old{i}", "rule_snapshot", "{}", "2000-01-01T00:00:00Z") for i in range(1101)),
        )
        db.commit()
        assert runtime.gc(max_items=100_000) <= 1000
        assert runtime.resolve_node(node.digest) is not None
        for _ in range(8):
            runtime.gc()
        assert len(runtime.list_prepare_tokens()) == 1102
        assert "live" in runtime.list_prepare_tokens()
        assert runtime.resolve_node(node.digest) is not None
        runtime.delete_prepare_token("live")
        for _ in range(3):
            runtime.gc()
        assert runtime.resolve_node(node.digest) is None
    finally:
        runtime.close()


def test_usage_gc_roots_follow_upsert_rollback_cascade_and_existing_database(book):
    _, _, saver = book
    document = TranslationDocument()
    document.replace(["Alice", "Bob"], ["A", "B"])
    save(saver, document)
    runtime = saver.runtime
    db = runtime._connection
    nodes = tuple(
        build_snapshot_node(CanonicalRuleEncoder().encode([GlossaryRule(name, name, "en")]))
        for name in ("Alice", "Bob")
    )
    for node in nodes:
        runtime.register_snapshot_node(node)
    first, second = (node.digest for node in nodes)
    row_ids = [document.row_id(index) for index in range(document.row_count)]

    def roots():
        return dict(db.execute("SELECT digest,ref_count FROM usage_snapshot_roots"))

    db.executemany(
        "INSERT INTO row_rule_usage VALUES(?,?,?,?,?,?)",
        ((row_id, "en", "batch", first, 0, 1) for row_id in row_ids),
    )
    assert roots() == {first: 2}
    db.execute("UPDATE row_rule_usage SET rules_digest=? WHERE row_id=?", (second, row_ids[0]))
    assert roots() == {first: 1, second: 1}
    db.execute(
        "INSERT INTO row_rule_usage VALUES(?,?,?,?,?,?) ON CONFLICT(row_id,language)"
        " DO UPDATE SET rules_digest=excluded.rules_digest",
        (row_ids[0], "en", "batch", first, 0, 2),
    )
    assert roots() == {first: 2}
    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM row_rule_usage")
    assert roots() == {}
    db.rollback()
    assert roots() == {first: 2}
    db.execute("DELETE FROM document_rows WHERE row_id=?", (row_ids[1],))
    assert roots() == {first: 1}
    # Simulate an existing v3 database before this additive root-index upgrade.
    for name in ("usage_roots_insert", "usage_roots_delete", "usage_roots_update"):
        db.execute(f"DROP TRIGGER {name}")
    db.execute("DROP TABLE usage_snapshot_roots")
    with BookRuntimeStore(runtime.path) as reopened:
        assert roots() == {first: 1}
        for _ in range(3):
            reopened.gc()
        assert reopened.resolve_node(first) is not None
        assert reopened.resolve_node(second) is None


@pytest.mark.parametrize("undo_order", [("Alice", "Bob"), ("Bob", "Alice")])
def test_same_row_groups_have_independent_reversible_receipts(book, undo_order):
    win = window(book)
    row = win._document.row(0)
    patches = tuple(
        FragmentPatch(
            0, row.row_id, (name, "en"), name, old, new, span, row.target, row.metadata_revision
        )
        for name, old, new, span in [
            ("Alice", "OldA", "NewAlice", (0, 4)),
            ("Bob", "OldB", "NewBob", (5, 9)),
        ]
    )
    assert win._apply_term_patches_with_history(win._document, patches)["applied"] == 1
    assert row.target == "NewAlice NewBob"
    assert win._commit_saved_term_groups(win._document.version)
    history = TermSyncHistory(book[0].history_dir)
    groups = {entry.rule_keys[0].partition("\x1f")[0]: entry for entry in history.groups()}
    assert set(groups) == {"Alice", "Bob"}
    assert all(len(entry.propagated_rows) == 1 for entry in groups.values())
    for name in undo_order:
        result = undo_term_change_group(document=win._document, entry=groups[name], history=history)
        assert result.applied_rows == 1 and not result.conflict_rows
    assert row.target == "OldA OldB"
    for name in reversed(undo_order):
        result = redo_term_change_group(document=win._document, entry=groups[name], history=history)
        assert result.applied_rows == 1 and not result.conflict_rows
    assert row.target == "NewAlice NewBob"
    # An ordinary edit that returns to the same text must not authorize a rebase.
    win._document.update_target(0, "external", manually_edited=True)
    win._document.update_target(0, "NewAlice NewBob", manually_edited=True)
    result = undo_term_change_group(
        document=win._document, entry=groups[undo_order[0]], history=history
    )
    assert result.conflict_rows == 1 and row.target == "NewAlice NewBob"


def test_pending_manifest_is_republished_only_from_matching_body_and_commit(book, monkeypatch):
    win = window(book)
    saver = book[2]
    publish = saver.state_store.complete
    monkeypatch.setattr(
        saver.state_store, "complete", Mock(side_effect=OSError("manifest publish"))
    )
    with pytest.raises(OSError):
        save(saver, win._document, "interrupted")
    assert saver.runtime.save_commit_row("interrupted") is not None
    monkeypatch.setattr(saver.state_store, "complete", publish)
    reopened = BookSaveCoordinator(book[0])
    try:
        assert reopened.reconcile_reopen(tuple(win._document.target_lines()))
        assert not reopened.pending_manifest_token()
        assert reopened.runtime.save_commit_row("interrupted")["manifest_published"]
    finally:
        reopened.close()


@pytest.mark.parametrize("damage", ["body", "rows", "receipt", "chunks"])
def test_completed_manifest_checks_database_and_actual_body(book, damage):
    win = window(book)
    save(book[2], win._document)
    body = tuple(win._document.target_lines())
    if damage == "body":
        body = ("externally changed",)
    else:
        table = {"rows": "document_rows", "receipt": "save_commits", "chunks": "chunk_digests"}[
            damage
        ]
        book[2].runtime._connection.execute(f"DELETE FROM {table}")
    reopened = BookSaveCoordinator(book[0])
    try:
        before = book[0].state_path.read_bytes()
        assert not reopened.reconcile_reopen(body)
        with pytest.raises(BookRecoveryError):
            reopened.prepare("must-not-overwrite")
        assert book[0].state_path.read_bytes() == before
    finally:
        reopened.close()


def test_uuid_mismatch_preserves_language_evidence(book):
    win = window(book)
    save(book[2], win._document)
    path = book[0].state_path
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["database_uuid"] = "different-database"
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(BookRecoveryError):
        BookSaveCoordinator(book[0])
    with pytest.raises(BookRecoveryError):
        load_row_seeds(book[0], ["Alice Bob"], ["OldA OldB"])
    assert path.read_bytes() == before
    assert book[2].runtime.rows_for_indices([0])[0].language == "en"


def test_wal_failure_does_not_change_successful_metadata_result(book, monkeypatch):
    win = window(book)
    monkeypatch.setattr(
        book[2].runtime, "maintenance", Mock(side_effect=RuntimeStoreError("long reader"))
    )
    result = save(book[2], win._document)
    assert result.manifest_published and "long reader" in result.maintenance_error
    assert book[2].verify_reopen(tuple(win._document.target_lines()))


def test_shrink_to_zero_and_middle_move_remove_stale_metadata(book):
    doc = TranslationDocument()
    doc.replace([str(i) for i in range(501)], [f"target{i}" for i in range(501)])
    save(book[2], doc)
    ids = [row[0] for row in doc.metadata_snapshot(None)]
    doc.replace(
        ["new", "0", "2"],
        ["new", "target0", "target2"],
        seeds=[RowSeed(row_id="new"), RowSeed(row_id=ids[0]), RowSeed(row_id=ids[2])],
    )
    save(book[2], doc, "shorter")
    assert book[2].runtime.row_count() == 3
    assert ids[1] not in {row.row_id for row in book[2].runtime.iter_rows()}
    assert book[2].runtime.rows_for_indices([1])[1].row_id == ids[0]
    assert len(book[2].runtime.chunk_digests()) == 1
    assert book[2].verify_reopen(tuple(doc.target_lines()))
    doc.replace([], [])
    doc.mark_structure_pending()
    assert doc.has_dirty_rows
    save(book[2], doc, "empty")
    manifest = DocumentStateStore(book[0].state_path).load()
    assert manifest.row_count == manifest.chunk_count == 0
    assert book[2].runtime.row_count() == 0 and not book[2].runtime.chunk_digests()


@pytest.mark.parametrize("failure", ["missing_store", "unreadable_book", "open_run", "exception"])
def test_failed_start_releases_real_preexisting_lease(book, failure):
    win = window(book)
    win.root = SimpleNamespace()
    assert win._acquire_book_write_lease("翻译", notify=False)
    if failure == "missing_store":
        win._book_glossary_store_for_state = lambda: None
    elif failure == "unreadable_book":
        win._book_glossary_store_for_state = lambda: SimpleNamespace(load=lambda: None)
    else:
        win._begin_term_open_run = Mock(
            return_value="",
            side_effect=RuntimeError("injected") if failure == "exception" else None,
        )
    try:
        if failure == "exception":
            with pytest.raises(RuntimeError):
                win._on_text_run_start("run", "full", "en")
        else:
            assert not win._on_text_run_start("run", "full", "en")
        assert not win._book_write_lease
        assert all(
            BookWriteLeaseService().holder(path) is None for path in book[0].write_resources()
        )
    finally:
        win._release_book_write_lease()


def test_snapshot_preparation_is_outside_lock_and_cas_keeps_newer_state(book, monkeypatch):
    context, store, saver = book
    mutation = BookStateMutation(store, saver.runtime)
    original = mutation._prepare_snapshot

    def prepare(*args):
        acquired = threading.Event()

        def other_writer():
            with book_lock(store.path):
                acquired.set()
                current = store.load()
                store.save(replace(current, revision=current.revision + 1))

        thread = threading.Thread(target=other_writer)
        thread.start()
        assert acquired.wait(2), "snapshot preparation held the book lock"
        thread.join(2)
        return original(*args)

    monkeypatch.setattr(mutation, "_prepare_snapshot", prepare)
    with pytest.raises(BookStateConflict):
        mutation.commit(
            lambda doc: merge_term_change(
                doc, source="Alice", target="New", language="en", origin="user_edit"
            )
        )
    assert not store.load().entities
    assert (
        saver.runtime._connection.execute("SELECT COUNT(*) FROM prepare_tokens").fetchone()[0] == 0
    )


def test_gc_protects_previous_effective_snapshot(book):
    context, store, saver = book
    refs = []
    for target in ("old", "new"):
        _, digest = saver.runtime.import_encoded_snapshot(
            CanonicalRuleEncoder().encode([GlossaryRule("Alice", target, "en")])
        )
        refs.append(digest)
        current = store.load()
        store.save(
            replace(
                current,
                consistency=replace(current.consistency, last_observed_effective_rules_ref=digest),
            )
        )
    saver._batches_since_gc = 100
    saver.run_maintenance()
    assert not saver.maintenance_error
    assert all(saver.runtime.resolve_snapshot(digest) for digest in refs)


@pytest.mark.parametrize("operation", ["policy", "snapshot", "rule"])
def test_predicted_reject_capacity_blocks_new_enhancements(book, monkeypatch, operation):
    runtime = book[2].runtime
    monkeypatch.setattr(runtime, "capacity_bytes", lambda: 512 * 1024 * 1024 - 1)
    monkeypatch.setattr(runtime, "active_wal_bytes", lambda: 0)
    before = runtime.stats()
    with pytest.raises(RuntimeStoreError):
        if operation == "policy":
            runtime.publish_immutable_set("policy", ("row:Alice",))
        elif operation == "snapshot":
            runtime.import_encoded_snapshot(
                CanonicalRuleEncoder().encode([GlossaryRule("Alice", "new", "en")])
            )
        else:
            BookStateMutation(book[1], runtime).commit(
                lambda doc: merge_term_change(
                    doc, source="Alice", target="new", language="en", origin="user_edit"
                )
            )
    assert runtime.stats() == before
    # Basic body metadata is still allowed to finish at the reject threshold.
    save(book[2], window(book)._document)


def test_mixed_usage_caches_reuse_nodes_and_keep_valid_delta_ancestry(book):
    runtime = book[2].runtime
    builder = UsageSnapshotBuilder(runtime)
    rules = [GlossaryRule(f"Term{i}", f"Value{i}", "en") for i in range(50)]
    first, node = builder.node_for_rules(rules)
    runtime.register_snapshot_node(node)
    changed = [
        replace(rule, target="Changed") if index == 3 else rule for index, rule in enumerate(rules)
    ]
    second, node = builder.node_for(encode_rules(changed))
    runtime.register_snapshot_node(node)
    assert builder.node_for_rules(rules)[0] == first
    assert builder.node_for(encode_rules(changed))[0] == second
    third_rules = [
        replace(rule, target="Third") if index == 4 else rule for index, rule in enumerate(changed)
    ]
    third, node = builder.node_for_rules(third_rules)
    runtime.register_snapshot_node(node)
    assert {r.key: r for r in runtime.resolve_snapshot(third)} == {r.key: r for r in third_rules}
    assert builder._cached and builder._structured_cache


def test_pending_page_lists_machine_patches_and_manual_fallback():
    patch = FragmentPatch(0, "r", ("Alice", "en"), "Alice", "Old", "New", (0, 3), "Old", 0)
    plan = TermConsistencyPlan(
        book_id="b",
        language="en",
        signature="s",
        rules_digest="d",
        patches=(patch,),
        manual_pending_indices=(1,),
    )
    assert {item[0] for item in pending_page(plan)} == {0, 1}


@pytest.mark.parametrize("old,new,language", [("New", "Latest", "en"), ("艾丽斯", "爱丽丝", "zh")])
def test_complete_term_learning_keeps_full_spelling(old, new, language):
    result = propose_term_changes(
        source_line="Alice",
        old_target=old,
        new_target=new,
        language=language,
        rules=[GlossaryRule("Alice", old, language)],
    )
    assert [(p.old_target, p.new_target) for p in result.proposals] == [(old, new)]


def test_boundary_insertion_is_not_silently_learned():
    result = propose_term_changes(
        source_line="Alice",
        old_target="艾丽斯见了他",
        new_target="艾丽斯遇见了他",
        language="zh",
        rules=[GlossaryRule("Alice", "艾丽斯", "zh")],
    )
    assert not result.proposals and result.ambiguous


def test_stale_candidate_rejected_and_missing_receipt_recovers_newer_draft(
    book, tmp_path, monkeypatch
):
    candidates = CandidateStore(tmp_path / "candidates")
    original = TermCandidate("c", "Alice").with_draft("en", "First", origin="user")
    candidates.save(CandidateDocument(candidates=(original,)))
    expected = candidates.load()
    changed = original.with_draft("en", "Second", origin="user")
    candidates.save(
        replace(expected, candidates=(changed,), document_revision=expected.document_revision + 1)
    )
    result = adopt_candidate(
        candidates=candidates,
        expected=expected,
        books=book[1],
        runtime=book[2].runtime,
        candidate_id="c",
        language="en",
        source="Alice",
        target="First",
    )
    assert not result.rule_committed
    publish = candidates.publish_locked

    def fail_receipt(document):
        if document.candidates[0].state_for("en").adoption_receipt:
            raise OSError("receipt publish")
        publish(document)

    monkeypatch.setattr(candidates, "publish_locked", fail_receipt)
    result = adopt_candidate(
        candidates=candidates,
        expected=candidates.load(),
        books=book[1],
        runtime=book[2].runtime,
        candidate_id="c",
        language="en",
        source="Alice",
        target="Second",
    )
    assert result.rule_committed and not result.candidate_updated
    monkeypatch.setattr(candidates, "publish_locked", publish)
    current = candidates.load()
    newer = current.candidates[0].with_draft("en", "Third", origin="user")
    candidates.save(
        replace(current, candidates=(newer,), document_revision=current.document_revision + 1)
    )
    assert reconcile_adoption_receipts(candidates, book[1], book[2].runtime) == 1
    state = candidates.load().candidates[0].state_for("en")
    assert (
        state.draft_target == "Third"
        and state.draft_revision == newer.state_for("en").draft_revision
    )
    assert state.adoption_receipt.input_revision == changed.state_for("en").draft_revision
    assert not book[1].load().consistency.unacknowledged_candidate_adoptions


def test_background_open_restores_matching_rows_without_full_rewrite(book, monkeypatch):
    win = window(book)
    save(book[2], win._document)
    session = DocumentSession.create(
        SessionKind.CLIPBOARD, source_lines=["Alice Bob"], target_lines=["OldA OldB"]
    )
    importer = FileImporter(
        SimpleNamespace(after=Mock()),
        Mock(),
        Mock(),
        Mock(),
        Mock(),
        Mock(),
        None,
        document=TranslationDocument(),
        background_book_loading=True,
    )
    worker_ids = []
    original = BookSaveCoordinator.reconcile_reopen

    def verify(coordinator, targets):
        worker_ids.append(threading.get_ident())
        return original(coordinator, targets)

    monkeypatch.setattr(BookSaveCoordinator, "reconcile_reopen", verify)
    published = Mock()
    importer._publish_session = published
    importer._open_book_in_background(session, existing_context=book[0])
    deadline = time.monotonic() + 5
    try:
        while not published.called and time.monotonic() < deadline:
            for callback in importer._ui_mailbox.drain():
                callback()
            time.sleep(0.01)
        assert published.called
        assert worker_ids and all(value != threading.get_ident() for value in worker_ids)
        assert not importer.prepared_book_coordinator.dirty_metadata_indices
        assert published.call_args.args[2][0].language == "en"
    finally:
        importer.close()
        if importer.prepared_book_coordinator is not None:
            importer.prepared_book_coordinator.close()


def test_pending_dialog_is_bounded_free_and_selectively_retries(book):
    """Native Tk integration; no API requests, recordings, or user settings."""
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Tk display unavailable")
    root.withdraw()
    win = window(book)
    win.root = root
    patches = tuple(
        FragmentPatch(i, str(i), ("Alice", "en"), "Alice", "Old", "New", (0, 3), "Old", 0)
        for i in range(401)
    )
    plan = TermConsistencyPlan(
        book_id=book[0].book_id, language="en", signature="s", rules_digest="d", patches=patches
    )

    def start(**kwargs):
        assert kwargs["check_only"] is True
        kwargs["on_plan_ready"](plan)

    win._start_term_consistency_repair = Mock(side_effect=start)
    win.retry_selected_term_repairs = Mock()
    win.restore_book_backup = Mock()
    win.retry_book_metadata_verification = Mock()
    try:
        win.show_pending_term_work()
        root.update_idletasks()
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))

        def descendants(widget):
            return [
                child
                for member in widget.winfo_children()
                for child in [member, *descendants(member)]
            ]

        widgets = descendants(dialog)
        tree = next(widget for widget in widgets if widget.winfo_class() == "Treeview")
        buttons = {
            str(widget.cget("text")): widget
            for widget in widgets
            if widget.winfo_class() == "TButton"
        }
        assert len(tree.get_children()) == 200
        buttons["下一页"].invoke()
        assert len(tree.get_children()) == 200
        tree.selection_set(tree.get_children()[0])
        buttons["重试选中行"].invoke()
        win.retry_selected_term_repairs.assert_called_once_with([200])
        buttons["下一页"].invoke()
        assert len(tree.get_children()) == 1
        buttons["免费刷新"].invoke()
        assert len(tree.get_children()) == 200
    finally:
        root.destroy()


def test_patch_journal_batches_and_commits_only_after_matching_save(book, monkeypatch):
    from src.application.autosave import SAVE_FAILED, SaveResult
    from src.infrastructure import atomic_file

    win = window(book)
    win._document.replace(["Alice"] * 40, ["Old"] * 40)
    for index in range(40):
        win._document.annotate_target_language(index, "en")
    patches = [
        FragmentPatch(
            index,
            row.row_id,
            ("Alice", "en"),
            "Alice",
            "Old",
            "New",
            (0, 3),
            row.target,
            row.metadata_revision,
        )
        for index in range(40)
        for row in (win._document.row(index),)
    ]
    writer = Mock(wraps=atomic_file.write_text_atomic)
    monkeypatch.setattr(atomic_file, "write_text_atomic", writer)
    assert win._apply_term_patches_with_history(win._document, patches)["applied"] == 40
    history = win._term_sync_history()
    assert history.latest_undoable_group() is None
    assert len(history.groups()[0].propagated_rows) == 40
    # One batched intent publication before applying, one actual-effects
    # publication afterwards; neither performs a disk write for every row.
    assert writer.call_count == 2
    generation = win._document.version
    win._autosave.state = SAVE_FAILED
    win._on_save_result(SaveResult(generation, False, 0, 0))
    assert win._term_sync_history().latest_undoable_group() is None
    assert win._commit_saved_term_groups(generation - 1)
    assert writer.call_count == 2
    assert save(book[2], win._document).manifest_published
    assert win._commit_saved_term_groups(generation)
    assert win._term_sync_history().latest_undoable_group().status == "committed"
    assert writer.call_count == 3


def test_glossary_final_publication_uses_a_cross_process_lock(book):
    import subprocess
    import sys

    store = book[1]
    code = """
import sys
from pathlib import Path
from src.application.book_glossary_store import BookGlossaryStore
from src.application.book_write_lease import WriteLeaseConflict
store = BookGlossaryStore(Path(sys.argv[1]))
try:
    store.save(store.load())
except WriteLeaseConflict:
    print("locked")
else:
    print("saved")
"""
    args = [sys.executable, "-c", code, str(store.path)]
    with store.publication_lock():
        result = subprocess.run(args, check=True, text=True, capture_output=True, timeout=10)
    assert result.stdout.strip() == "locked"
    result = subprocess.run(args, check=True, text=True, capture_output=True, timeout=10)
    assert result.stdout.strip() == "saved"
