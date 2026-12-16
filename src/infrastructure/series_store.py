"""S1 series catalog SQLite store (``books_dir/series/catalog.sqlite3``)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from ..domain.glossary import GlossaryRule
from ..domain.series import (
    SeriesBinding,
    SeriesChangeRecord,
    SeriesMember,
    SeriesRecord,
    SeriesSnapshotRecord,
)

SERIES_STORE_SCHEMA_VERSION = 1
SERIES_DB_FILENAME = "catalog.sqlite3"


class SeriesStoreError(RuntimeError):
    pass


class SeriesStoreVersionError(SeriesStoreError):
    pass


class SeriesConflict(SeriesStoreError):
    pass


class SeriesNotFound(SeriesStoreError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _encode_rules(rules: Sequence[GlossaryRule]) -> str:
    return json.dumps(
        [
            {
                "source": rule.source,
                "target": rule.target,
                "target_language": rule.target_language,
                "target_match_mode": rule.target_match_mode.value,
                "target_variants": list(rule.target_variants),
            }
            for rule in rules
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decode_rules(raw: str) -> tuple[GlossaryRule, ...]:
    data = json.loads(raw) if raw else []
    return tuple(GlossaryRule.from_mapping(item) for item in data if isinstance(item, dict))


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS series (
        series_id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        active_snapshot_id TEXT NOT NULL DEFAULT '',
        created_utc TEXT NOT NULL,
        archived_utc TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS series_member (
        book_id TEXT PRIMARY KEY,
        series_id TEXT NOT NULL,
        sort_key TEXT NOT NULL DEFAULT '',
        volume_label TEXT NOT NULL DEFAULT '',
        membership_revision INTEGER NOT NULL CHECK (membership_revision >= 1),
        joined_utc TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS series_member_by_series
    ON series_member(series_id, sort_key, book_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS series_entity (
        series_id TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT 'other',
        notes TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (series_id, entity_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS series_binding (
        binding_id TEXT PRIMARY KEY,
        series_id TEXT NOT NULL,
        entity_id TEXT NOT NULL DEFAULT '',
        source_raw TEXT NOT NULL,
        source_key TEXT NOT NULL,
        language TEXT NOT NULL,
        target TEXT NOT NULL,
        variants_json TEXT NOT NULL DEFAULT '[]',
        match_mode TEXT NOT NULL DEFAULT 'auto',
        state TEXT NOT NULL DEFAULT 'published',
        origin_book_id TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL CHECK (revision >= 1)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS series_binding_by_series
    ON series_binding(series_id, source_key, language)
    """,
    """
    CREATE TABLE IF NOT EXISTS series_snapshot (
        snapshot_id TEXT PRIMARY KEY,
        series_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK (revision >= 1),
        execution_digest TEXT NOT NULL,
        canonical_rules TEXT NOT NULL,
        created_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS series_change (
        change_id TEXT PRIMARY KEY,
        series_id TEXT NOT NULL,
        base_revision INTEGER NOT NULL,
        new_revision INTEGER NOT NULL,
        operation_id TEXT NOT NULL UNIQUE,
        actor TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        created_utc TEXT NOT NULL,
        snapshot_id TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS series_evidence (
        series_id TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        book_id TEXT NOT NULL,
        row_id TEXT NOT NULL,
        source_digest TEXT NOT NULL,
        chapter_id TEXT NOT NULL DEFAULT '',
        scan_generation INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (series_id, entity_id, book_id, row_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_impact (
        change_id TEXT NOT NULL,
        book_id TEXT NOT NULL,
        language TEXT NOT NULL,
        old_digest TEXT NOT NULL DEFAULT '',
        new_digest TEXT NOT NULL DEFAULT '',
        state TEXT NOT NULL DEFAULT 'pending',
        checkpoint TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (change_id, book_id, language)
    )
    """,
)

_REQUIRED_TABLES = frozenset(
    {
        "series",
        "series_member",
        "series_entity",
        "series_binding",
        "series_snapshot",
        "series_change",
        "series_evidence",
        "pending_impact",
    }
)


class SeriesStore:
    def __init__(
        self,
        books_dir: Path | str,
        *,
        clock: Callable[[], str] | None = None,
        busy_timeout_ms: int = 5000,
    ) -> None:
        base = Path(books_dir)
        if (
            base.name == "series"
            and base.parent.exists()
            and not (base / SERIES_DB_FILENAME).exists()
        ):
            directory = base
        else:
            directory = base / "series"
        self._directory = directory
        self._path = directory / SERIES_DB_FILENAME
        self._clock = clock or _utc_now
        self._busy_timeout_ms = max(0, int(busy_timeout_ms))

    @classmethod
    def at_catalog_path(
        cls, path: Path | str, *, clock: Callable[[], str] | None = None
    ) -> SeriesStore:
        instance = cls.__new__(cls)
        instance._path = Path(path)
        instance._directory = instance._path.parent
        instance._clock = clock or _utc_now
        instance._busy_timeout_ms = 5000
        return instance

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self, *, create_parent: bool) -> sqlite3.Connection:
        if create_parent:
            self._directory.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            str(self._path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _prepare_schema(self, connection: sqlite3.Connection, *, create: bool) -> bool:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version > SERIES_STORE_SCHEMA_VERSION:
            raise SeriesStoreVersionError(
                f"系列规则库版本过高（{version}），已拒绝使用，未覆盖原文件。"
            )
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if version == SERIES_STORE_SCHEMA_VERSION:
            if not _REQUIRED_TABLES.issubset(tables):
                raise SeriesStoreError("系列规则库缺少必要数据表。")
            return True
        if version == 0 and not tables:
            if not create:
                return False
        elif not tables.issubset(_REQUIRED_TABLES):
            raise SeriesStoreError("系列规则库格式无法识别。")
        if not create:
            return _REQUIRED_TABLES.issubset(tables)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {SERIES_STORE_SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return True

    def _write(self, operation):
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = operation(connection)
                connection.execute("COMMIT")
                return result
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except SeriesStoreError:
            raise
        except sqlite3.Error as exc:
            raise SeriesStoreError("写入系列规则库失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def _read(self, operation, default=None):
        if not self._path.is_file():
            return default
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=False)
            if not self._prepare_schema(connection, create=False):
                return default
            return operation(connection)
        except SeriesStoreError:
            raise
        except sqlite3.Error as exc:
            raise SeriesStoreError("系列规则库损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _series(row: sqlite3.Row) -> SeriesRecord:
        return SeriesRecord(
            series_id=str(row["series_id"]),
            display_name=str(row["display_name"]),
            revision=int(row["revision"]),
            active_snapshot_id=str(row["active_snapshot_id"]),
            created_utc=str(row["created_utc"]),
            archived_utc=str(row["archived_utc"] or ""),
        )

    @staticmethod
    def _member(row: sqlite3.Row) -> SeriesMember:
        return SeriesMember(
            book_id=str(row["book_id"]),
            series_id=str(row["series_id"]),
            sort_key=str(row["sort_key"]),
            volume_label=str(row["volume_label"]),
            membership_revision=int(row["membership_revision"]),
            joined_utc=str(row["joined_utc"]),
        )

    @staticmethod
    def _binding(row: sqlite3.Row) -> SeriesBinding:
        try:
            variants = tuple(str(item) for item in json.loads(row["variants_json"] or "[]"))
        except (ValueError, TypeError):
            variants = ()
        return SeriesBinding(
            binding_id=str(row["binding_id"]),
            series_id=str(row["series_id"]),
            entity_id=str(row["entity_id"]),
            source_raw=str(row["source_raw"]),
            source_key=str(row["source_key"]),
            language=str(row["language"]),
            target=str(row["target"]),
            target_variants=variants,
            match_mode=str(row["match_mode"]),
            state=str(row["state"]),
            origin_book_id=str(row["origin_book_id"]),
            revision=int(row["revision"]),
        )

    @staticmethod
    def _snapshot(row: sqlite3.Row) -> SeriesSnapshotRecord:
        return SeriesSnapshotRecord(
            snapshot_id=str(row["snapshot_id"]),
            series_id=str(row["series_id"]),
            revision=int(row["revision"]),
            execution_digest=str(row["execution_digest"]),
            canonical_rules=_decode_rules(str(row["canonical_rules"])),
            created_utc=str(row["created_utc"]),
        )

    @staticmethod
    def _change(row: sqlite3.Row) -> SeriesChangeRecord:
        return SeriesChangeRecord(
            change_id=str(row["change_id"]),
            series_id=str(row["series_id"]),
            base_revision=int(row["base_revision"]),
            new_revision=int(row["new_revision"]),
            operation_id=str(row["operation_id"]),
            actor=str(row["actor"]),
            reason=str(row["reason"]),
            created_utc=str(row["created_utc"]),
        )

    # ── Series lifecycle ────────────────────────────────────────
    def create_series(self, display_name: str, *, created_utc: str | None = None) -> SeriesRecord:
        name = str(display_name).strip()
        if not name:
            raise ValueError("系列名称不能为空")
        timestamp = created_utc or self._clock()
        series_id = f"series-{uuid.uuid4().hex[:20]}"
        snapshot_id = f"snap-{uuid.uuid4().hex[:20]}"

        def op(connection):
            execution = hashlib.sha256(b"series-execution-v1:[]").hexdigest()[:16]
            connection.execute(
                "INSERT INTO series(series_id, display_name, revision, active_snapshot_id, "
                "created_utc, archived_utc) VALUES (?,?,?,?,?,NULL)",
                (series_id, name, 1, snapshot_id, timestamp),
            )
            connection.execute(
                "INSERT INTO series_snapshot(snapshot_id, series_id, revision, execution_digest, "
                "canonical_rules, created_utc) VALUES (?,?,?,?,?,?)",
                (snapshot_id, series_id, 1, execution, "[]", timestamp),
            )
            return SeriesRecord(series_id, name, 1, snapshot_id, timestamp)

        return self._write(op)

    def get_series(self, series_id: str) -> SeriesRecord | None:
        def op(connection):
            row = connection.execute(
                "SELECT * FROM series WHERE series_id=?", (series_id,)
            ).fetchone()
            return self._series(row) if row is not None else None

        return self._read(op)

    def list_series(self, *, include_archived: bool = True) -> list[SeriesRecord]:
        def op(connection):
            query = "SELECT * FROM series"
            if not include_archived:
                query += " WHERE archived_utc IS NULL"
            query += " ORDER BY display_name, series_id"
            return [self._series(row) for row in connection.execute(query).fetchall()]

        return cast(list[SeriesRecord], self._read(op, default=[]) or [])

    def rename_series(
        self, series_id: str, display_name: str, *, expected_revision: int | None = None
    ) -> SeriesRecord:
        name = str(display_name).strip()
        if not name:
            raise ValueError("系列名称不能为空")

        def op(connection):
            row = connection.execute(
                "SELECT revision FROM series WHERE series_id=?", (series_id,)
            ).fetchone()
            if row is None:
                raise SeriesNotFound("系列不存在。")
            revision = int(row["revision"])
            if expected_revision is not None and expected_revision != revision:
                raise SeriesConflict("系列版本冲突，请刷新后重试。")
            cursor = connection.execute(
                "UPDATE series SET display_name=?, revision=revision+1 "
                "WHERE series_id=? AND revision=?",
                (name, series_id, revision),
            )
            if cursor.rowcount != 1:
                raise SeriesConflict("系列版本冲突，请刷新后重试。")
            updated = connection.execute(
                "SELECT * FROM series WHERE series_id=?", (series_id,)
            ).fetchone()
            return self._series(updated)

        return self._write(op)

    def set_archived(
        self, series_id: str, archived: bool, *, expected_revision: int | None = None
    ) -> SeriesRecord:
        timestamp = self._clock() if archived else None

        def op(connection):
            row = connection.execute(
                "SELECT * FROM series WHERE series_id=?", (series_id,)
            ).fetchone()
            if row is None:
                raise SeriesNotFound("系列不存在。")
            revision = int(row["revision"])
            if expected_revision is not None and expected_revision != revision:
                raise SeriesConflict("系列版本冲突，请刷新后重试。")
            cursor = connection.execute(
                "UPDATE series SET archived_utc=?, revision=revision+1 "
                "WHERE series_id=? AND revision=?",
                (timestamp, series_id, revision),
            )
            if cursor.rowcount != 1:
                raise SeriesConflict("系列版本冲突，请刷新后重试。")
            updated = connection.execute(
                "SELECT * FROM series WHERE series_id=?", (series_id,)
            ).fetchone()
            return self._series(updated)

        return self._write(op)

    # ── Membership ──────────────────────────────────────────────
    def get_member(self, book_id: str) -> SeriesMember | None:
        def op(connection):
            row = connection.execute(
                "SELECT * FROM series_member WHERE book_id=?", (book_id,)
            ).fetchone()
            return self._member(row) if row is not None else None

        return self._read(op)

    def list_members(self, series_id: str) -> list[SeriesMember]:
        def op(connection):
            rows = connection.execute(
                "SELECT * FROM series_member WHERE series_id=? " "ORDER BY sort_key, book_id",
                (series_id,),
            ).fetchall()
            return [self._member(row) for row in rows]

        return cast(list[SeriesMember], self._read(op, default=[]) or [])

    def set_member(
        self,
        series_id: str,
        book_id: str,
        *,
        sort_key: str = "",
        volume_label: str = "",
        expected_membership_revision: int | None = None,
        join_utc: str | None = None,
    ) -> SeriesMember:
        if not book_id.strip():
            raise ValueError("book_id 不能为空")
        timestamp = join_utc or self._clock()

        def op(connection):
            series = connection.execute(
                "SELECT * FROM series WHERE series_id=?", (series_id,)
            ).fetchone()
            if series is None:
                raise SeriesNotFound("系列不存在。")
            if series["archived_utc"] is not None:
                raise SeriesConflict("已归档系列不能加入新成员。")
            current = connection.execute(
                "SELECT * FROM series_member WHERE book_id=?", (book_id,)
            ).fetchone()
            current_revision = int(current["membership_revision"]) if current else 0
            if (
                expected_membership_revision is not None
                and expected_membership_revision != current_revision
            ):
                raise SeriesConflict("成员关系版本冲突，请刷新后重试。")
            # Keep the last revision across leave/rejoin, including in existing v1 catalogs.
            connection.execute(
                "CREATE TABLE IF NOT EXISTS membership_history(book_id TEXT PRIMARY KEY, last_revision INTEGER NOT NULL)"
            )
            previous = connection.execute(
                "SELECT last_revision FROM membership_history WHERE book_id=?", (book_id,)
            ).fetchone()
            next_revision = max(current_revision, int(previous[0]) if previous else 0) + 1
            connection.execute(
                "INSERT OR REPLACE INTO membership_history VALUES(?,?)", (book_id, next_revision)
            )
            if current is None:
                connection.execute(
                    "INSERT INTO series_member(book_id, series_id, sort_key, volume_label, "
                    "membership_revision, joined_utc) VALUES (?,?,?,?,?,?)",
                    (book_id, series_id, sort_key, volume_label, next_revision, timestamp),
                )
            else:
                connection.execute(
                    "UPDATE series_member SET series_id=?, sort_key=?, volume_label=?, "
                    "membership_revision=? WHERE book_id=? AND membership_revision=?",
                    (series_id, sort_key, volume_label, next_revision, book_id, current_revision),
                )
            connection.execute(
                "INSERT OR REPLACE INTO series_entity(series_id, entity_id, display_name, "
                "category, notes, revision) VALUES (?,?,?,?,?,?)",
                (
                    series_id,
                    f"book:{book_id}",
                    str(series["display_name"]),
                    "other",
                    volume_label,
                    1,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM series_member WHERE book_id=?", (book_id,)
            ).fetchone()
            return self._member(updated)

        return self._write(op)

    def remove_member(
        self, book_id: str, *, expected_membership_revision: int | None = None
    ) -> SeriesMember | None:
        def op(connection):
            row = connection.execute(
                "SELECT * FROM series_member WHERE book_id=?", (book_id,)
            ).fetchone()
            if row is None:
                return None
            current = self._member(row)
            if (
                expected_membership_revision is not None
                and expected_membership_revision != current.membership_revision
            ):
                raise SeriesConflict("成员关系版本冲突，请刷新后重试。")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS membership_history(book_id TEXT PRIMARY KEY, last_revision INTEGER NOT NULL)"
            )
            connection.execute(
                "INSERT OR REPLACE INTO membership_history VALUES(?,?)",
                (book_id, current.membership_revision),
            )
            connection.execute("DELETE FROM series_member WHERE book_id=?", (book_id,))
            return current

        return self._write(op)

    # ── Bindings and published snapshot ─────────────────────────
    def list_bindings(self, series_id: str) -> list[SeriesBinding]:
        def op(connection):
            rows = connection.execute(
                "SELECT * FROM series_binding WHERE series_id=? AND state='published' "
                "ORDER BY source_key, language, binding_id",
                (series_id,),
            ).fetchall()
            return [self._binding(row) for row in rows]

        return cast(list[SeriesBinding], self._read(op, default=[]) or [])

    def publish(
        self,
        series_id: str,
        bindings: Sequence[SeriesBinding | dict[str, Any]],
        *,
        expected_revision: int,
        operation_id: str,
        expected_member: tuple[str, int] | None = None,
        canonical_rules: Sequence[GlossaryRule] = (),
        execution_digest: str | None = None,
        actor: str = "",
        reason: str = "",
        created_utc: str | None = None,
    ) -> SeriesChangeRecord:
        if not operation_id:
            raise ValueError("operation_id 不能为空")
        timestamp = created_utc or self._clock()
        normalized: list[dict[str, Any]] = []
        for raw in bindings:
            if not isinstance(raw, dict):
                binding = cast(SeriesBinding, raw)
                item = {
                    "binding_id": binding.binding_id,
                    "entity_id": binding.entity_id,
                    "source_raw": binding.source_raw,
                    "source_key": binding.source_key,
                    "language": binding.language,
                    "target": binding.target,
                    "target_variants": binding.target_variants,
                    "match_mode": binding.match_mode,
                    "state": binding.state or "published",
                    "origin_book_id": binding.origin_book_id,
                }
            else:
                item = dict(raw)
            normalized.append(item)
        rules_json = _encode_rules(canonical_rules)
        if execution_digest is None:
            digest = hashlib.sha256(
                json.dumps(
                    ["series-execution-v1", json.loads(rules_json)],
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()[:16]
        else:
            digest = execution_digest
        snapshot_id = f"snap-{uuid.uuid4().hex[:20]}"
        change_id = f"change-{uuid.uuid4().hex[:20]}"

        def op(connection):
            existing = connection.execute(
                "SELECT * FROM series_change WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if existing is not None:
                if existing["series_id"] != series_id:
                    raise SeriesConflict("该操作已用于其他系列。")
                return self._change(existing)
            if expected_member is not None:
                book_id, membership_revision = expected_member
                if not connection.execute(
                    "SELECT 1 FROM series_member WHERE book_id=? AND series_id=? AND membership_revision=?",
                    (book_id, series_id, membership_revision),
                ).fetchone():
                    raise SeriesConflict("书籍所属系列已变化，请重新预览。")
            series = connection.execute(
                "SELECT * FROM series WHERE series_id=?", (series_id,)
            ).fetchone()
            if series is None:
                raise SeriesNotFound("系列不存在。")
            if series["archived_utc"] is not None:
                raise SeriesConflict("已归档系列不能发布新规则。")
            current_revision = int(series["revision"])
            if expected_revision != current_revision:
                raise SeriesConflict("系列版本冲突，请刷新后重试。")
            cursor = connection.execute(
                "UPDATE series SET revision=revision+1 WHERE series_id=? AND revision=?",
                (series_id, current_revision),
            )
            if cursor.rowcount != 1:
                raise SeriesConflict("系列版本冲突，请刷新后重试。")
            new_revision = current_revision + 1
            connection.execute("DELETE FROM series_binding WHERE series_id=?", (series_id,))
            seen: set[tuple[str, str]] = set()
            for item in normalized:
                key = (str(item.get("source_key", "")), str(item.get("language", "")))
                if key in seen:
                    raise SeriesConflict(f"同一原词/语言存在重复发布绑定：{key[0]}")
                seen.add(key)
                binding_id = str(item.get("binding_id") or f"bind-{uuid.uuid4().hex[:16]}")
                connection.execute(
                    "INSERT INTO series_binding(binding_id, series_id, entity_id, source_raw, "
                    "source_key, language, target, variants_json, match_mode, state, "
                    "origin_book_id, revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        binding_id,
                        series_id,
                        str(item.get("entity_id", "")),
                        str(item.get("source_raw", item.get("source_key", ""))),
                        str(item.get("source_key", "")),
                        str(item.get("language", "")),
                        str(item.get("target", "")),
                        json.dumps(list(item.get("target_variants", ())), ensure_ascii=False),
                        str(item.get("match_mode", "auto")),
                        "published",
                        str(item.get("origin_book_id", "")),
                        new_revision,
                    ),
                )
            connection.execute(
                "INSERT INTO series_snapshot(snapshot_id, series_id, revision, execution_digest, "
                "canonical_rules, created_utc) VALUES (?,?,?,?,?,?)",
                (snapshot_id, series_id, new_revision, digest, rules_json, timestamp),
            )
            connection.execute(
                "UPDATE series SET active_snapshot_id=? WHERE series_id=?",
                (snapshot_id, series_id),
            )
            connection.execute(
                "INSERT INTO series_change(change_id, series_id, base_revision, new_revision, "
                "operation_id, actor, reason, created_utc, snapshot_id) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    change_id,
                    series_id,
                    current_revision,
                    new_revision,
                    operation_id,
                    actor,
                    reason,
                    timestamp,
                    snapshot_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM series_change WHERE change_id=?", (change_id,)
            ).fetchone()
            return self._change(row)

        return self._write(op)

    def get_active_snapshot(self, series_id: str) -> SeriesSnapshotRecord | None:
        def op(connection):
            row = connection.execute(
                "SELECT s.* FROM series_snapshot s JOIN series ON series.active_snapshot_id="
                "s.snapshot_id WHERE series.series_id=?",
                (series_id,),
            ).fetchone()
            return self._snapshot(row) if row is not None else None

        return self._read(op)

    def get_snapshot(self, snapshot_id: str) -> SeriesSnapshotRecord | None:
        def op(connection):
            row = connection.execute(
                "SELECT * FROM series_snapshot WHERE snapshot_id=?", (snapshot_id,)
            ).fetchone()
            return self._snapshot(row) if row is not None else None

        return self._read(op)

    def get_snapshot_for_revision(
        self, series_id: str, revision: int
    ) -> SeriesSnapshotRecord | None:
        def op(connection):
            row = connection.execute(
                "SELECT * FROM series_snapshot WHERE series_id=? AND revision=? "
                "ORDER BY created_utc DESC LIMIT 1",
                (series_id, revision),
            ).fetchone()
            return self._snapshot(row) if row is not None else None

        return self._read(op)

    def snapshot_at_or_before(self, series_id: str, revision: int) -> SeriesSnapshotRecord | None:
        """Renames and archive changes increment revision without publishing rules."""

        def op(connection):
            row = connection.execute(
                "SELECT * FROM series_snapshot WHERE series_id=? AND revision<=? ORDER BY revision DESC LIMIT 1",
                (series_id, revision),
            ).fetchone()
            return self._snapshot(row) if row else None

        return self._read(op)

    def change_snapshot_id(self, change_id: str) -> str:
        def op(connection):
            row = connection.execute(
                "SELECT snapshot_id FROM series_change WHERE change_id=?", (change_id,)
            ).fetchone()
            return str(row["snapshot_id"]) if row is not None else ""

        return cast(str, self._read(op, default="") or "")

    def get_change(self, change_id: str) -> SeriesChangeRecord | None:
        def op(connection):
            row = connection.execute(
                "SELECT * FROM series_change WHERE change_id=?", (change_id,)
            ).fetchone()
            return self._change(row) if row is not None else None

        return self._read(op)

    def list_changes(self, series_id: str) -> list[SeriesChangeRecord]:
        def op(connection):
            rows = connection.execute(
                "SELECT * FROM series_change WHERE series_id=? ORDER BY new_revision, created_utc",
                (series_id,),
            ).fetchall()
            return [self._change(row) for row in rows]

        return cast(list[SeriesChangeRecord], self._read(op, default=[]) or [])

    # ── Impact and evidence ─────────────────────────────────────
    def add_pending_impact(
        self,
        change_id: str,
        book_id: str,
        language: str,
        *,
        old_digest: str = "",
        new_digest: str = "",
        checkpoint: str = "",
    ) -> None:
        def op(connection):
            connection.execute(
                "INSERT OR IGNORE INTO pending_impact(change_id, book_id, language, old_digest, "
                "new_digest, state, checkpoint) VALUES (?,?,?,?,?,?,?)",
                (change_id, book_id, language, old_digest, new_digest, "pending", checkpoint),
            )

        self._write(op)

    def list_pending_impacts(self, change_id: str) -> list[dict[str, str]]:
        def op(connection):
            rows = connection.execute(
                "SELECT * FROM pending_impact WHERE change_id=? ORDER BY book_id, language",
                (change_id,),
            ).fetchall()
            return [
                {
                    "change_id": str(row["change_id"]),
                    "book_id": str(row["book_id"]),
                    "language": str(row["language"]),
                    "old_digest": str(row["old_digest"]),
                    "new_digest": str(row["new_digest"]),
                    "state": str(row["state"]),
                    "checkpoint": str(row["checkpoint"]),
                }
                for row in rows
            ]

        return cast(list[dict[str, str]], self._read(op, default=[]) or [])

    def update_pending_impact(
        self,
        change_id: str,
        book_id: str,
        language: str,
        *,
        state: str,
        checkpoint: str = "",
    ) -> None:
        def op(connection):
            connection.execute(
                "UPDATE pending_impact SET state=?, checkpoint=? "
                "WHERE change_id=? AND book_id=? AND language=?",
                (state, checkpoint, change_id, book_id, language),
            )

        self._write(op)

    def put_evidence(
        self,
        series_id: str,
        entity_id: str,
        book_id: str,
        row_id: str,
        source_digest: str,
        *,
        chapter_id: str = "",
        scan_generation: int = 0,
    ) -> None:
        def op(connection):
            connection.execute(
                "INSERT OR REPLACE INTO series_evidence(series_id, entity_id, book_id, row_id, "
                "source_digest, chapter_id, scan_generation) VALUES (?,?,?,?,?,?,?)",
                (series_id, entity_id, book_id, row_id, source_digest, chapter_id, scan_generation),
            )

        self._write(op)


__all__ = [
    "SERIES_DB_FILENAME",
    "SERIES_STORE_SCHEMA_VERSION",
    "SeriesConflict",
    "SeriesNotFound",
    "SeriesStore",
    "SeriesStoreError",
    "SeriesStoreVersionError",
]
