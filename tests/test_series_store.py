"""S1 series catalog store tests."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from src.domain.glossary import GlossaryRule
from src.infrastructure.series_store import (
    SERIES_STORE_SCHEMA_VERSION,
    SeriesConflict,
    SeriesNotFound,
    SeriesStore,
    SeriesStoreError,
    SeriesStoreVersionError,
)


def _binding(source="Hero", target="英雄", language="zh", **extra):
    item = {
        "binding_id": "",
        "entity_id": "e1",
        "source_raw": source,
        "source_key": source,
        "language": language,
        "target": target,
        "target_variants": [],
        "match_mode": "auto",
        "state": "published",
        "origin_book_id": "book-1",
    }
    item.update(extra)
    return item


def test_series_create_rename_archive_and_membership_revisions(tmp_path):
    store = SeriesStore(tmp_path / "books", clock=lambda: "2026-12-15T00:00:00Z")
    series = store.create_series("Series A")
    assert series.display_name == "Series A"
    assert series.revision == 1
    assert store.get_series(series.series_id) == series
    assert store.get_active_snapshot(series.series_id).canonical_rules == ()

    renamed = store.rename_series(series.series_id, "Series A2", expected_revision=series.revision)
    assert renamed.series_id == series.series_id
    assert renamed.revision == 2
    with pytest.raises(SeriesConflict):
        store.rename_series(series.series_id, "stale", expected_revision=1)

    member = store.set_member(
        series.series_id,
        "book-1",
        sort_key="01",
        volume_label="第 1 卷",
        expected_membership_revision=0,
    )
    assert member.membership_revision == 1
    assert store.get_member("book-1") == member
    # One book belongs to at most one series; moving updates the same row.
    series_b = store.create_series("Series B")
    moved = store.set_member(
        series_b.series_id,
        "book-1",
        sort_key="02",
        expected_membership_revision=1,
    )
    assert moved.series_id == series_b.series_id
    assert moved.membership_revision == 2
    assert store.list_members(series.series_id) == []
    with pytest.raises(SeriesConflict):
        store.set_member(series_b.series_id, "book-1", expected_membership_revision=1)

    archived = store.set_archived(series_b.series_id, True, expected_revision=series_b.revision)
    assert archived.archived_utc
    with pytest.raises(SeriesConflict):
        store.set_member(series_b.series_id, "book-2")
    restored = store.set_archived(series_b.series_id, False, expected_revision=archived.revision)
    assert restored.archived_utc == ""

    removed = store.remove_member("book-1", expected_membership_revision=2)
    assert removed is not None and removed.membership_revision == 2
    assert store.get_member("book-1") is None
    assert store.remove_member("book-1") is None


def test_publish_is_versioned_idempotent_and_keeps_snapshots(tmp_path):
    store = SeriesStore(tmp_path / "books")
    series = store.create_series("Series A")
    store.set_member(series.series_id, "book-1")
    rules = (GlossaryRule("Hero", "英雄", "zh"),)
    change = store.publish(
        series.series_id,
        [_binding()],
        expected_revision=series.revision,
        operation_id="op-1",
        canonical_rules=rules,
        actor="tester",
        reason="initial",
    )
    assert change.base_revision == 1 and change.new_revision == 2
    assert change.operation_id == "op-1"
    # Replaying the operation returns the original change, no new revision.
    replay = store.publish(
        series.series_id,
        [_binding(target="其他")],
        expected_revision=series.revision,
        operation_id="op-1",
    )
    assert replay == change
    assert store.get_series(series.series_id).revision == 2
    snapshot = store.get_active_snapshot(series.series_id)
    assert snapshot is not None
    assert snapshot.canonical_rules == rules
    assert len(store.list_bindings(series.series_id)) == 1

    second = store.publish(
        series.series_id,
        [_binding(target="勇士")],
        expected_revision=2,
        operation_id="op-2",
        canonical_rules=(GlossaryRule("Hero", "勇士", "zh"),),
    )
    assert second.new_revision == 3
    first_snapshot = store.get_snapshot_for_revision(series.series_id, 2)
    assert first_snapshot is not None and first_snapshot.canonical_rules[0].target == "英雄"
    assert store.get_snapshot(first_snapshot.snapshot_id) == first_snapshot
    with pytest.raises(SeriesConflict):
        store.publish(
            series.series_id,
            [_binding()],
            expected_revision=2,
            operation_id="op-3",
        )
    with pytest.raises(SeriesConflict):
        store.publish(
            series.series_id,
            [_binding(), _binding(target="冲突")],
            expected_revision=3,
            operation_id="op-4",
        )


def test_two_windows_publishing_same_revision_have_one_winner(tmp_path):
    store = SeriesStore(tmp_path / "books")
    series = store.create_series("Series A")
    barrier = threading.Barrier(3)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(op: str) -> None:
        barrier.wait()
        try:
            store.publish(
                series.series_id,
                [_binding(target=f"T-{op}")],
                expected_revision=1,
                operation_id=op,
                canonical_rules=(GlossaryRule("Hero", f"T-{op}", "zh"),),
            )
        except SeriesConflict:
            with lock:
                outcomes.append("conflict")
        else:
            with lock:
                outcomes.append("ok")

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)
    assert sorted(outcomes) == ["conflict", "ok"]
    assert store.get_series(series.series_id).revision == 2
    assert len(store.list_changes(series.series_id)) == 1


def test_store_rejects_future_schema_and_reports_unknown_series(tmp_path):
    store = SeriesStore(tmp_path / "books")
    with pytest.raises(SeriesNotFound):
        store.rename_series("missing", "x")
    connection = sqlite3.connect(store.path)
    connection.execute("CREATE TABLE future_table (id INTEGER PRIMARY KEY)")
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()
    before = store.path.read_bytes()
    with pytest.raises(SeriesStoreVersionError):
        store.list_series()
    with pytest.raises(SeriesStoreVersionError):
        store.create_series("New")
    assert store.path.read_bytes() == before

    corrupt_dir = tmp_path / "corrupt" / "series"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "catalog.sqlite3").write_bytes(b"not a database")
    corrupt = SeriesStore(tmp_path / "corrupt")
    with pytest.raises(SeriesStoreError):
        corrupt.list_series()


def test_pending_impact_and_evidence_store(tmp_path):
    store = SeriesStore(tmp_path / "books")
    series = store.create_series("Series A")
    change = store.publish(
        series.series_id,
        [_binding()],
        expected_revision=1,
        operation_id="op-1",
        canonical_rules=(GlossaryRule("Hero", "英雄", "zh"),),
    )
    store.add_pending_impact(
        change.change_id,
        "book-1",
        "zh",
        old_digest="",
        new_digest=change.operation_id,
    )
    store.add_pending_impact(change.change_id, "book-1", "zh", old_digest="", new_digest="dup")
    impacts = store.list_pending_impacts(change.change_id)
    assert len(impacts) == 1
    assert impacts[0]["state"] == "pending"
    store.update_pending_impact(change.change_id, "book-1", "zh", state="done", checkpoint="1:2:3")
    assert store.list_pending_impacts(change.change_id)[0]["state"] == "done"
    store.put_evidence(
        series.series_id,
        "e1",
        "book-1",
        "row-1",
        "digest",
        chapter_id="ch1",
        scan_generation=2,
    )
    assert SERIES_STORE_SCHEMA_VERSION == 1
