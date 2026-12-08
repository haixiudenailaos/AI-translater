"""Regression coverage for consumption identity, inverse guards and bounded sets."""

import hashlib
import json
import zlib
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_consistency import PlanRow
from src.application.term_history_plan import build_history_plan
from src.application.term_policy_sets import MAX_ROW_EXCEPTIONS, publish_row_exceptions
from src.domain.glossary import GlossaryRule
from src.infrastructure.book_runtime_store import (
    BatchRecord,
    BookRuntimeStore,
    RowMetadata,
    RuntimeStoreError,
    UsageRecord,
)
from src.infrastructure.immutable_sets import ImmutableSets
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.main_window import MainWindow
from tests.test_cell_edit_command import _record, _window


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_consumption_evidence_survives_metadata_saves_reopen_and_new_consumption(tmp_path):
    path = tmp_path / "runtime.sqlite3"
    old = GlossaryRule(source="Alice", target="Old", target_language="en")
    node = build_snapshot_node(CanonicalRuleEncoder().encode([old]))
    row = RowMetadata("r", 0, source_sha=_sha("Alice"), target_sha=_sha("Old"), language="en")
    usage = UsageRecord(
        "r",
        "en",
        "batch",
        node.digest,
        hits=("Alice",),
        source_sha=row.source_sha,
        target_sha=row.target_sha,
        metadata_revision=row.metadata_revision,
        edit_revision=row.edit_revision,
    )
    store = BookRuntimeStore(path)
    store.save_commit(
        save_token="initial",
        generation=1,
        output_digest="a",
        rows=[row],
        usage=[usage],
        batches=[BatchRecord("batch", snapshot_digest=node.digest)],
        snapshot_nodes=[node],
    )
    changed = replace(row, source_sha=_sha("Bob"), metadata_revision=2)
    store.save_commit(save_token="edited", generation=2, output_digest="b", rows=[changed])
    store.close()
    store = BookRuntimeStore(path)
    try:
        packed = store._connection.execute(
            "SELECT source_sha,target_sha FROM usage_row_evidence"
        ).fetchone()
        assert isinstance(packed[0], bytes) and len(packed[0]) == len(packed[1]) == 32
        evidence = store.history_usage(node.digest, "en")[0]
        assert evidence["source_sha"] == _sha("Alice")
        assert evidence["metadata_revision"] == 0
        streamed, hits = next(store.iter_history_usage("en"))
        assert streamed["source_sha"] == _sha("Alice") and hits == ("Alice",)
        current = GlossaryRule(source="Bob", target="New", target_language="en")
        result = build_history_plan(
            book_id="book",
            language="en",
            rows=[PlanRow(0, "r", "Bob", "Old", False, "en", 2)],
            rules=[current],
            runtime_path=path,
            runtime_store=store,
        )
        assert not result.plan.patches
        assert result.plan.history_unknown_indices == (0,)
        store.save_commit(save_token="consumed", generation=3, output_digest="c", usage=[usage])
        assert store.history_usage(node.digest, "en")[0]["source_sha"] == _sha("Alice")
        assert store.history_usage(node.digest, "en")[0]["metadata_revision"] == 0
        fresh = replace(usage, source_sha=_sha("Bob"), metadata_revision=2)
        store.save_commit(save_token="fresh", generation=4, output_digest="c", usage=[fresh])
        assert store.history_usage(node.digest, "en")[0]["source_sha"] == _sha("Bob")
        # A usage submission without matching language must not retain old evidence.
        store.save_commit(
            save_token="language",
            generation=4,
            output_digest="d",
            rows=[replace(changed, language="zh")],
            usage=[replace(usage, source_sha="", target_sha="", metadata_revision=-1)],
        )
        assert store.history_usage(node.digest, "en")[0]["source_sha"] == ""
    finally:
        store.close()


def test_failed_consumption_commit_rolls_back_evidence(tmp_path):
    store = BookRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        row = RowMetadata("r", 0, source_sha="old", language="en")
        usage = UsageRecord(
            "r",
            "en",
            "b",
            "digest",
            hits=("Alice",),
            source_sha="old",
            target_sha="target",
            metadata_revision=0,
            edit_revision=0,
        )
        store.save_commit(
            save_token="first",
            generation=1,
            output_digest="a",
            rows=[row],
            usage=[usage],
            batches=[BatchRecord("b", snapshot_digest="digest")],
        )
        store._connection.execute(
            "CREATE TRIGGER reject_commit BEFORE INSERT ON save_commits "
            "WHEN NEW.save_token='fail' BEGIN SELECT RAISE(ABORT,'injected'); END"
        )
        store._connection.commit()
        with pytest.raises(Exception, match="injected"):
            store.save_commit(
                save_token="fail",
                generation=2,
                output_digest="b",
                rows=[replace(row, source_sha="new")],
                usage=[usage],
            )
        assert store.history_usage("digest", "en")[0]["source_sha"] == "old"
        assert next(store.iter_rows()).source_sha == "old"
    finally:
        store.close()


def test_deferred_rule_repair_cannot_reauthorize_after_stop():
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._current_book_context = lambda: object()
    window.translation_controller = SimpleNamespace(is_translating=False)
    callbacks = []
    window._observe_global_glossary = lambda *args, **kwargs: callbacks.append(kwargs["on_done"])
    window._start_term_consistency_repair = Mock()
    window._on_book_rules_changed()
    window._invalidate_term_sync_work()
    callbacks[0]()
    window._start_term_consistency_repair.assert_not_called()


def test_v3_upgrade_does_not_invent_consumption_evidence(tmp_path):
    path = tmp_path / "runtime.sqlite3"
    store = BookRuntimeStore(path)
    store.save_commit(
        save_token="old",
        generation=1,
        output_digest="a",
        rows=[RowMetadata("r", 0, source_sha="s", target_sha="t", language="en")],
        usage=[UsageRecord("r", "en", "b", "digest", hits=("Alice",))],
        batches=[BatchRecord("b", snapshot_digest="digest")],
    )
    store._connection.execute("DROP TABLE usage_row_evidence")
    store._connection.execute("PRAGMA user_version=3")
    store._connection.commit()
    store.close()
    store = BookRuntimeStore(path)
    try:
        evidence = store.history_usage("digest", "en")[0]
        assert evidence["source_sha"] == "" and evidence["metadata_revision"] == -1
        assert list(store.iter_usage("en"))[0].hits == ("Alice",)
    finally:
        store.close()


@pytest.mark.parametrize("undone", [True, False])
def test_grouped_cell_undo_redo_preserves_unrelated_sync_work(undone):
    window = _window(["Alice"], ["Old"])
    command = _record(window, 0, "Old", "New").with_group("g")
    window._term_sync_history = lambda: None
    window._term_plan_cancel = Event()
    window._term_plan_token = object()
    window._term_authorized_retry = object()
    window._term_consistency_coordinator = SimpleNamespace(stop=Mock())
    window.translation_controller = SimpleNamespace(
        _current_mode="term_recheck", is_translating=True, stop_translation=Mock()
    )
    window._note_term_cell_undo(command, undone=undone)
    assert not window._term_plan_cancel.is_set()
    assert window._term_plan_token is not None and window._term_authorized_retry is not None
    assert not getattr(window, "_term_sync_paused", False)
    assert getattr(window, "_term_sync_epoch", 0) == 0
    assert window._term_cell_paused_groups == {"g"}
    window._term_consistency_coordinator.stop.assert_not_called()
    window.translation_controller.stop_translation.assert_not_called()


@pytest.mark.parametrize(
    "method", ["undo_term_sync_group", "redo_term_sync_group", "recover_pending_term_inverse"]
)
@pytest.mark.parametrize("translating", [False, True])
def test_group_inverse_does_not_mutate_before_write_lease_or_task_terminal(
    monkeypatch, method, translating
):
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    entry = SimpleNamespace(
        group_id="g",
        related_group_id="",
        created_at="now",
        edited_rows=(),
        propagated_rows=(),
        rule_changes=(),
    )
    from src.application.translation_document import TranslationDocument

    window._document = TranslationDocument()
    history = Mock()
    history.latest_undoable_group.return_value = entry
    history.latest_redoable_group.return_value = entry
    history.pending_inverse.return_value = (entry, "undo")
    window._term_sync_history = lambda: history
    window._book_glossary_store_for_state = Mock(return_value=Mock())
    window._acquire_book_write_lease = Mock(return_value=False)
    window._term_consistency_coordinator = SimpleNamespace(stop=Mock())
    window.translation_controller = SimpleNamespace(
        _current_mode="term_recheck",
        is_translating=translating,
        is_cancelling=False,
        stop_translation=Mock(),
    )
    window.update_status = Mock()
    window.root = Mock()
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    inverse = Mock(side_effect=AssertionError("inverse executed without permission"))
    for name in ("undo_term_change_group", "redo_term_change_group", "resume_term_inverse"):
        monkeypatch.setattr(f"src.application.term_group_undo.{name}", inverse)
    getattr(window, method)()
    inverse.assert_not_called()
    history.record_group.assert_not_called()
    assert window._term_sync_paused
    if translating:
        window.translation_controller.stop_translation.assert_called_once()
        window._acquire_book_write_lease.assert_not_called()
    else:
        window._acquire_book_write_lease.assert_called_once()


def test_large_sets_share_bounded_leaves_and_read_lazily(tmp_path, monkeypatch):
    store = BookRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        members = {f"row-{i}" for i in range(100_000)}
        original = store.publish_immutable_set("exception", members)
        db = store._connection
        count = db.execute("SELECT COUNT(*) FROM immutable_set_chunks").fetchone()[0]
        assert db.execute("SELECT MAX(item_count) FROM immutable_set_chunks").fetchone()[0] <= 512
        calls = []
        real_leaf = ImmutableSets._leaf

        def leaf(self, *args):
            calls.append(args)
            return real_leaf(self, *args)

        monkeypatch.setattr(ImmutableSets, "_leaf", leaf)
        iterator = store.iter_immutable_set(original, page_size=10)
        assert next(iterator) in members
        iterator.close()
        assert len(calls) == 1
        calls.clear()
        updated = store.update_immutable_set(original, additions=["new"], removals=["row-1"])
        assert len(calls) <= 2
        assert db.execute("SELECT COUNT(*) FROM immutable_set_chunks").fetchone()[0] <= count + 2
        assert store.immutable_set_count(updated) == 100_000
        assert store.load_immutable_set(original) == members
        assert store.load_immutable_set(updated) == (members - {"row-1"}) | {"new"}
        # Current, backup and unpublished roots are independently protected.
        pinned = store.publish_immutable_set("policy", ["pending"])
        abandoned = store.publish_immutable_set("exception", ["abandoned"])
        store.delete_prepare_token(f"set-{original}")
        store.delete_prepare_token(f"set-{updated}")
        store.delete_prepare_token(f"set-{abandoned}")
        for _ in range(30):
            assert store.gc(max_items=10, protected=[original, updated]) <= 10
        assert store.load_immutable_set(original) == members
        assert store.load_immutable_set(pinned) == {"pending"}
        with pytest.raises(RuntimeStoreError):
            store.load_immutable_set(abandoned)
    finally:
        store.close()


def test_legacy_set_update_and_missing_shared_leaf_fail_closed(tmp_path):
    store = BookRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        raw = json.dumps(["one", "two"]).encode()
        store._connection.execute(
            "INSERT INTO exception_sets VALUES(?,?,?,?,?)",
            ("exception:legacy", 2, _sha(raw.decode()), zlib.compress(raw), "now"),
        )
        store._connection.commit()
        assert store.load_immutable_set("exception:legacy") == {"one", "two"}
        ref = store.update_immutable_set("exception:legacy", additions=["three"], removals=["one"])
        assert store.load_immutable_set(ref) == {"two", "three"}
        store._connection.execute("DELETE FROM immutable_set_links WHERE set_id=?", (ref,))
        store._connection.commit()
        with pytest.raises(RuntimeStoreError):
            store.update_immutable_set(ref, additions=["four"])
    finally:
        store.close()


def test_repeated_set_updates_collect_old_versions_while_backup_stays_readable(tmp_path):
    store = BookRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        members = {f"policy-{i}" for i in range(5000)}
        backup = current = store.publish_immutable_set("policy", members)
        store.delete_prepare_token(f"set-{backup}")
        for i in range(40):
            current = store.update_immutable_set(current, additions=[f"added-{i}"])
            store.delete_prepare_token(f"set-{current}")
            store.gc(max_items=10, protected=[backup, current])
        for _ in range(40):
            store.gc(max_items=10, protected=[backup, current])
        assert store._connection.execute("SELECT COUNT(*) FROM policy_sets").fetchone()[0] == 2
        assert store.load_immutable_set(backup) == members
        assert store.load_immutable_set(current) == members | {f"added-{i}" for i in range(40)}
        assert not store._connection.execute(
            "SELECT 1 FROM immutable_set_chunks c WHERE NOT EXISTS "
            "(SELECT 1 FROM immutable_set_links l WHERE l.chunk_digest=c.digest)"
        ).fetchall()
        digest = store._connection.execute(
            "SELECT chunk_digest FROM immutable_set_links WHERE set_id=? LIMIT 1", (current,)
        ).fetchone()[0]
        store._connection.execute(
            "UPDATE immutable_set_chunks SET payload=? WHERE digest=?",
            (zlib.compress(b"[]"), digest),
        )
        store._connection.commit()
        with pytest.raises(RuntimeStoreError, match="摘要"):
            store.load_immutable_set(current)
    finally:
        store.close()


def test_exception_limit_accepts_100000_and_refuses_100001_without_changing_authority(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    store = context.glossary_store()
    runtime = context.runtime_store()
    try:
        assert MAX_ROW_EXCEPTIONS == 100_000
        first = publish_row_exceptions(
            store=store, runtime=runtime, keys=(f"key-{i}" for i in range(2001))
        )
        assert first.committed and first.total == 2001
        full = publish_row_exceptions(
            store=store, runtime=runtime, keys=(f"key-{i}" for i in range(100_000))
        )
        assert full.committed and full.total == 100_000
        before = store.load().to_dict()
        overflow = publish_row_exceptions(store=store, runtime=runtime, keys=["overflow"])
        assert not overflow.committed
        assert store.load().to_dict() == before
        assert runtime.immutable_set_count(full.set_ref) == 100_000
    finally:
        runtime.close()
