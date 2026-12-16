"""Per-book SQLite store for quality-center dispositions (Q2).

Only user actions are persisted (ignored / acknowledged). Evidence hashes are
stored alongside row identity so changed evidence automatically stops matching
old dispositions. The store lives under ``books_dir/review/<book_id>.sqlite3``
and is included by the existing ``books_dir`` data-directory migration.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from ..application.quality_session import (
    DISPOSITION_OPEN,
    VALID_DISPOSITIONS,
    DispositionConflict,
    DispositionRecord,
    DispositionStoreError,
)

REVIEW_STORE_SCHEMA_VERSION = 1
_BOOK_ID_PATTERN = re.compile(r"[0-9A-Za-z_-]{1,64}")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS review_disposition (
    book_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    evidence_hash TEXT NOT NULL,
    disposition TEXT NOT NULL CHECK (disposition IN ('ignored', 'acknowledged')),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (book_id, row_id, kind, evidence_hash)
)
"""

# V1 readers still see only active dispositions. Keep the last revision of
# removed keys separately so re-creating a key cannot revive an old write token.
_REMOVED_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS review_removed_revision (
    book_id TEXT NOT NULL,
    row_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    evidence_hash TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    PRIMARY KEY (book_id, row_id, kind, evidence_hash)
) WITHOUT ROWID
"""
_KEY_WHERE = "book_id=? AND row_id=? AND kind=? AND evidence_hash=?"

_SELECT_COLUMNS = "book_id, row_id, kind, evidence_hash, disposition, revision, updated_at"


def is_valid_book_id(book_id: object) -> bool:
    return isinstance(book_id, str) and bool(_BOOK_ID_PATTERN.fullmatch(book_id))


def validate_book_id(book_id: str) -> str:
    if not is_valid_book_id(book_id):
        raise ValueError("无效的书籍标识，无法保存质检处理状态")
    return book_id


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class SqliteReviewDispositionStore:
    """Short-transaction per-operation SQLite store safe across threads/windows."""

    def __init__(
        self,
        directory: Path | str,
        *,
        clock: Callable[[], str] | None = None,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self._directory = Path(directory)
        self._clock = clock or _utc_now
        self._busy_timeout_ms = max(0, int(busy_timeout_ms))

    @property
    def directory(self) -> Path:
        return self._directory

    def path_for(self, book_id: str) -> Path:
        return self._directory / f"{validate_book_id(book_id)}.sqlite3"

    def _connect(self, path: Path) -> sqlite3.Connection:
        connection = sqlite3.connect(
            str(path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        connection.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _prepare_schema(self, connection: sqlite3.Connection, *, create: bool) -> bool:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version > REVIEW_STORE_SCHEMA_VERSION:
            raise DispositionStoreError(
                f"质检处理状态库版本过高（{version}），已拒绝使用，未覆盖原文件。"
            )
        if version == REVIEW_STORE_SCHEMA_VERSION:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_disposition'"
            ).fetchone()
            if exists is None:
                raise DispositionStoreError("质检处理状态库缺少必要数据表。")
            return True
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master " "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        if tables and "review_disposition" not in tables:
            raise DispositionStoreError("质检处理状态库格式无法识别。")
        if not create:
            return "review_disposition" in tables
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(_SCHEMA_SQL)
            connection.execute(f"PRAGMA user_version = {REVIEW_STORE_SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return True

    @staticmethod
    def _record(row: tuple[object, ...]) -> DispositionRecord:
        return DispositionRecord(
            book_id=str(row[0]),
            row_id=str(row[1]),
            kind=str(row[2]),
            evidence_hash=str(row[3]),
            disposition=str(row[4]),
            revision=int(row[5]),  # type: ignore[arg-type]
            updated_at=str(row[6]),
        )

    def list_for_book(self, book_id: str) -> list[DispositionRecord]:
        validate_book_id(book_id)
        path = self.path_for(book_id)
        if not path.is_file():
            return []
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(path)
            if not self._prepare_schema(connection, create=False):
                return []
            rows = connection.execute(
                f"SELECT {_SELECT_COLUMNS} FROM review_disposition "
                "WHERE book_id=? ORDER BY row_id, kind, evidence_hash",
                (book_id,),
            ).fetchall()
            return [self._record(tuple(row)) for row in rows]
        except sqlite3.Error as exc:
            raise DispositionStoreError("质检处理状态库损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    def get(
        self, book_id: str, row_id: str, kind: str, evidence_hash: str
    ) -> DispositionRecord | None:
        validate_book_id(book_id)
        path = self.path_for(book_id)
        if not path.is_file():
            return None
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(path)
            if not self._prepare_schema(connection, create=False):
                return None
            row = connection.execute(
                f"SELECT {_SELECT_COLUMNS} FROM review_disposition "
                "WHERE book_id=? AND row_id=? AND kind=? AND evidence_hash=?",
                (book_id, row_id, kind, evidence_hash),
            ).fetchone()
            return self._record(tuple(row)) if row is not None else None
        except sqlite3.Error as exc:
            raise DispositionStoreError("质检处理状态库损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    def set(
        self,
        book_id: str,
        row_id: str,
        kind: str,
        evidence_hash: str,
        disposition: str,
        *,
        expected_revision: int | None = None,
        updated_at: str | None = None,
    ) -> DispositionRecord | None:
        validate_book_id(book_id)
        if disposition not in VALID_DISPOSITIONS:
            raise ValueError(f"未知的处理状态：{disposition}")
        path = self.path_for(book_id)
        self._directory.mkdir(parents=True, exist_ok=True)
        timestamp = updated_at or self._clock()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(path)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM review_disposition "
                    "WHERE book_id=? AND row_id=? AND kind=? AND evidence_hash=?",
                    (book_id, row_id, kind, evidence_hash),
                ).fetchone()
                current = self._record(tuple(row)) if row is not None else None
                current_revision = current.revision if current is not None else 0
                if expected_revision is not None and expected_revision != current_revision:
                    connection.execute("ROLLBACK")
                    raise DispositionConflict(current)
                key = (book_id, row_id, kind, evidence_hash)
                if disposition == DISPOSITION_OPEN:
                    if current is not None:
                        connection.execute(_REMOVED_SCHEMA_SQL)
                        connection.execute(
                            "INSERT OR REPLACE INTO review_removed_revision "
                            "(book_id,row_id,kind,evidence_hash,revision) VALUES (?,?,?,?,?)",
                            (*key, current_revision),
                        )
                        connection.execute(
                            f"DELETE FROM review_disposition WHERE {_KEY_WHERE}", key
                        )
                    connection.execute("COMMIT")
                    return None
                revision = current_revision + 1
                if current is None:
                    connection.execute(_REMOVED_SCHEMA_SQL)
                    removed = connection.execute(
                        f"SELECT revision FROM review_removed_revision WHERE {_KEY_WHERE}", key
                    ).fetchone()
                    if removed:
                        revision = int(removed[0]) + 1
                        connection.execute(
                            f"DELETE FROM review_removed_revision WHERE {_KEY_WHERE}", key
                        )
                    connection.execute(
                        "INSERT INTO review_disposition "
                        "(book_id, row_id, kind, evidence_hash, disposition, "
                        "revision, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            book_id,
                            row_id,
                            kind,
                            evidence_hash,
                            disposition,
                            revision,
                            timestamp,
                        ),
                    )
                else:
                    connection.execute(
                        "UPDATE review_disposition SET disposition=?, revision=?, "
                        "updated_at=? WHERE book_id=? AND row_id=? AND kind=? "
                        "AND evidence_hash=?",
                        (
                            disposition,
                            revision,
                            timestamp,
                            book_id,
                            row_id,
                            kind,
                            evidence_hash,
                        ),
                    )
                connection.execute("COMMIT")
                return DispositionRecord(
                    book_id=book_id,
                    row_id=row_id,
                    kind=kind,
                    evidence_hash=evidence_hash,
                    disposition=disposition,
                    revision=revision,
                    updated_at=timestamp,
                )
            except DispositionConflict:
                raise
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except sqlite3.Error as exc:
            raise DispositionStoreError("写入质检处理状态失败。") from exc
        finally:
            if connection is not None:
                connection.close()
