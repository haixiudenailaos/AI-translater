"""Q2 review disposition SQLite store tests."""

from __future__ import annotations

import sqlite3
import threading

import pytest

from src.application.quality_review import QualityIssueType
from src.application.quality_session import (
    DISPOSITION_ACKNOWLEDGED,
    DISPOSITION_IGNORED,
    DISPOSITION_OPEN,
    DispositionConflict,
    DispositionStoreError,
    QualitySession,
    ReviewRow,
    ReviewSnapshot,
)
from src.infrastructure.review_store import (
    REVIEW_STORE_SCHEMA_VERSION,
    SqliteReviewDispositionStore,
    is_valid_book_id,
    validate_book_id,
)

BOOK_ID = "a" * 32


def test_book_id_validation_rejects_path_like_identifiers(tmp_path):
    assert is_valid_book_id(BOOK_ID)
    assert not is_valid_book_id("../escape")
    assert not is_valid_book_id("")
    assert not is_valid_book_id("a/b")
    with pytest.raises(ValueError):
        validate_book_id("..\\evil")
    store = SqliteReviewDispositionStore(tmp_path / "review")
    with pytest.raises(ValueError):
        store.path_for("../escape")


def test_sqlite_store_path_revisions_and_reopen(tmp_path):
    review_dir = tmp_path / "books" / "review"
    store = SqliteReviewDispositionStore(review_dir, clock=lambda: "2026-12-15T00:00:00Z")
    assert store.path_for(BOOK_ID) == review_dir / f"{BOOK_ID}.sqlite3"
    assert store.list_for_book(BOOK_ID) == []

    created = store.set(
        BOOK_ID,
        "row-1",
        "number_mismatch",
        "hash-1",
        DISPOSITION_IGNORED,
        expected_revision=0,
    )
    assert created is not None
    assert created.revision == 1
    assert created.disposition == DISPOSITION_IGNORED

    updated = store.set(
        BOOK_ID,
        "row-1",
        "number_mismatch",
        "hash-1",
        DISPOSITION_ACKNOWLEDGED,
        expected_revision=1,
        updated_at="2026-12-15T01:00:00Z",
    )
    assert updated is not None
    assert updated.revision == 2
    assert updated.updated_at == "2026-12-15T01:00:00Z"

    reopened = SqliteReviewDispositionStore(review_dir)
    rows = reopened.list_for_book(BOOK_ID)
    assert len(rows) == 1
    assert rows[0].row_id == "row-1"
    assert rows[0].disposition == DISPOSITION_ACKNOWLEDGED
    assert reopened.get(BOOK_ID, "row-1", "number_mismatch", "hash-1") == rows[0]
    assert reopened.list_for_book("b" * 32) == []
    assert (review_dir / f"{BOOK_ID}.sqlite3").is_file()


def test_open_removes_disposition_and_conditional_conflict_is_reported(tmp_path):
    store = SqliteReviewDispositionStore(tmp_path / "review")
    store.set(
        BOOK_ID,
        "row-1",
        "number_mismatch",
        "hash-1",
        DISPOSITION_IGNORED,
        expected_revision=0,
    )
    with pytest.raises(DispositionConflict) as conflict:
        store.set(
            BOOK_ID,
            "row-1",
            "number_mismatch",
            "hash-1",
            DISPOSITION_ACKNOWLEDGED,
            expected_revision=0,
        )
    assert conflict.value.current is not None
    assert conflict.value.current.revision == 1

    assert (
        store.set(
            BOOK_ID,
            "row-1",
            "number_mismatch",
            "hash-1",
            DISPOSITION_OPEN,
            expected_revision=1,
        )
        is None
    )
    assert store.list_for_book(BOOK_ID) == []
    with pytest.raises(DispositionConflict):
        store.set(
            BOOK_ID,
            "row-1",
            "number_mismatch",
            "hash-1",
            DISPOSITION_IGNORED,
            expected_revision=1,
        )


def test_two_windows_share_limit_style_conditional_update(tmp_path):
    review_dir = tmp_path / "review"
    first = SqliteReviewDispositionStore(review_dir)
    second = SqliteReviewDispositionStore(review_dir)
    first.set(
        BOOK_ID,
        "row-1",
        "glossary_miss",
        "hash-1",
        DISPOSITION_IGNORED,
        expected_revision=0,
    )
    with pytest.raises(DispositionConflict):
        second.set(
            BOOK_ID,
            "row-1",
            "glossary_miss",
            "hash-1",
            DISPOSITION_ACKNOWLEDGED,
            expected_revision=0,
        )

    barrier = threading.Barrier(3)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(disposition: str) -> None:
        barrier.wait()
        try:
            first.set(
                BOOK_ID,
                "row-2",
                "number_mismatch",
                "hash-2",
                disposition,
                expected_revision=0,
            )
        except DispositionConflict:
            with lock:
                outcomes.append("conflict")
        else:
            with lock:
                outcomes.append("ok")

    threads = [
        threading.Thread(target=worker, args=(DISPOSITION_IGNORED,)),
        threading.Thread(target=worker, args=(DISPOSITION_ACKNOWLEDGED,)),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)
    assert sorted(outcomes) == ["conflict", "ok"]
    row2 = second.get(BOOK_ID, "row-2", "number_mismatch", "hash-2")
    assert row2 is not None
    assert row2.revision == 1


def test_future_schema_version_is_rejected_and_not_overwritten(tmp_path):
    review_dir = tmp_path / "review"
    store = SqliteReviewDispositionStore(review_dir)
    path = store.path_for(BOOK_ID)
    review_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE future_table (id INTEGER PRIMARY KEY)")
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()
    before = path.read_bytes()

    with pytest.raises(DispositionStoreError):
        store.list_for_book(BOOK_ID)
    with pytest.raises(DispositionStoreError):
        store.set(
            BOOK_ID,
            "row-1",
            "number_mismatch",
            "hash-1",
            DISPOSITION_IGNORED,
        )
    assert path.read_bytes() == before


def test_corrupt_database_reports_safe_error(tmp_path):
    review_dir = tmp_path / "review"
    review_dir.mkdir(parents=True)
    path = review_dir / f"{BOOK_ID}.sqlite3"
    path.write_bytes(b"not a sqlite database")
    store = SqliteReviewDispositionStore(review_dir)
    with pytest.raises(DispositionStoreError):
        store.list_for_book(BOOK_ID)


def test_session_reloads_dispositions_and_evidence_change_invalidates_ignore(tmp_path):
    store = SqliteReviewDispositionStore(tmp_path / "review", clock=lambda: "2026-12-15T00:00:00Z")
    rows = [
        ReviewRow(
            "row-0",
            0,
            "ch1",
            "Alice has 12 apples.",
            "Alice 有 10 个苹果。",
            "zh",
        )
    ]
    snapshot = ReviewSnapshot(
        book_id=BOOK_ID,
        session_id="sess-1",
        document_version=1,
        language="zh",
        rows=tuple(rows),
    )
    session = QualitySession(clock=lambda: "2026-12-15T00:00:00Z", store=store)
    report = session.inspect(snapshot)
    finding = report.findings[0]
    session.set_disposition(finding.key, DISPOSITION_IGNORED, expected_revision=0)
    assert session.report is not None
    assert session.report.findings[0].state == DISPOSITION_IGNORED

    reloaded = QualitySession(store=SqliteReviewDispositionStore(tmp_path / "review"))
    reloaded_report = reloaded.inspect(snapshot)
    assert reloaded_report.findings[0].state == DISPOSITION_IGNORED
    assert reloaded_report.findings[0].disposition_revision == 1

    changed_snapshot = ReviewSnapshot(
        book_id=BOOK_ID,
        session_id="sess-1",
        document_version=2,
        language="zh",
        rows=(
            ReviewRow(
                "row-0",
                0,
                "ch1",
                "Alice has 12 apples.",
                "Alice 有 11 个苹果。",
                "zh",
            ),
        ),
    )
    changed_report = reloaded.inspect(changed_snapshot)
    changed_finding = changed_report.findings[0]
    assert changed_finding.kind is QualityIssueType.NUMBER_MISMATCH
    assert changed_finding.key != finding.key
    assert changed_finding.state == DISPOSITION_OPEN
    assert changed_report.ignored_count == 0


def test_review_directory_migrates_with_books_dir(tmp_app_paths, tmp_path):
    from src.config.storage_config import DEFAULT_STORAGE_CONFIG
    from src.infrastructure.storage_migration import StorageMigrator
    from src.infrastructure.storage_paths import StoragePathResolver

    resolver = StoragePathResolver(tmp_app_paths)
    old_paths = resolver.resolve(dict(DEFAULT_STORAGE_CONFIG))
    store = SqliteReviewDispositionStore(old_paths.books_dir / "review")
    store.set(
        BOOK_ID,
        "row-1",
        "number_mismatch",
        "hash-1",
        DISPOSITION_IGNORED,
        expected_revision=0,
    )
    new_config = dict(DEFAULT_STORAGE_CONFIG)
    new_config["data_root"] = str(tmp_path / "new_root")
    new_paths = resolver.resolve(new_config)

    result = StorageMigrator().migrate(old_paths, new_paths)

    migrated_db = new_paths.books_dir / "review" / f"{BOOK_ID}.sqlite3"
    assert migrated_db.is_file()
    assert any(field == "books_dir" for field, _count in result.migrated)
    migrated = SqliteReviewDispositionStore(new_paths.books_dir / "review")
    records = migrated.list_for_book(BOOK_ID)
    assert len(records) == 1
    assert records[0].disposition == DISPOSITION_IGNORED
    connection = sqlite3.connect(migrated_db)
    try:
        assert (
            connection.execute("PRAGMA user_version").fetchone()[0] == REVIEW_STORE_SCHEMA_VERSION
        )
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        connection.close()


@pytest.mark.parametrize("persistent", [True, False])
def test_restore_and_reprocess_rejects_stale_window(tmp_path, persistent):
    from src.application.quality_session import MemoryDispositionStore

    store = SqliteReviewDispositionStore(tmp_path) if persistent else MemoryDispositionStore()
    key = (BOOK_ID, "row-1", "number_mismatch", "hash-1")
    first = store.set(*key, DISPOSITION_IGNORED, expected_revision=0)
    assert first
    other = SqliteReviewDispositionStore(tmp_path) if persistent else store
    other.set(*key, DISPOSITION_OPEN, expected_revision=first.revision)
    assert other.list_for_book(BOOK_ID) == []
    latest = other.set(*key, DISPOSITION_ACKNOWLEDGED, expected_revision=0)
    with pytest.raises(DispositionConflict):
        store.set(*key, DISPOSITION_OPEN, expected_revision=first.revision)
    assert store.get(*key) == latest
