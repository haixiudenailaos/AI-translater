#!/usr/bin/env python3
"""每本书的增量运行数据库（总体方案 §4.4、§8.2）。

``book_runtime.sqlite3`` 是**唯一**的逐行元数据、保存凭证、规则快照与消费
索引后端：

* ``document_rows``：稳定 row_id、真实索引、章节、双摘要、语言/来源、人工
  标记、编辑版本、元数据版本与保存代数；
* ``rule_snapshots``：full/delta 节点（§4.3.2），以内容 SHA-256 为键；
* ``translation_batches``：每次真实派发/缓存重放的批次身份；
* ``row_rule_usage`` / ``row_rule_hits``：每行最新成功提交的批次引用与实际
  命中的源别名键，不重复保存完整规则负载；
* ``save_commits`` / ``chunk_digests``：保存凭证与分块摘要；
* ``exception_sets`` / ``policy_sets``：不可变行例外与撤除保护集合；
* ``prepare_tokens``：规则/集合发布前的准备凭证，防止两步之间被 GC。

一个本书只有一个写连接；跨文件事务不存在，调用方按 §4.4 顺序发布清单。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import uuid
import zlib
from collections import OrderedDict
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from ..domain.glossary import GlossaryRule, normalize_target_language
from .immutable_sets import ImmutableSets
from .term_snapshot_codec import (
    EncodedRuleSet,
    SnapshotDecodeError,
    SnapshotNode,
    fragments_to_rules,
    restore_fragments,
)

logger = logging.getLogger(__name__)

RUNTIME_DB_FILENAME = "book_runtime.sqlite3"
RUNTIME_SCHEMA_VERSION = 6
#: 读侧分页上限。
MAX_PAGE_SIZE = 512
#: WAL 达到该值时尝试 checkpoint（§4.4）。
WAL_CHECKPOINT_BYTES = 32 * 1024 * 1024
#: 超过该值时暂停增强写入（由调用方决策）。
WAL_PAUSE_BYTES = 64 * 1024 * 1024
#: 规约快照缓存（解析后规则）。
_SNAPSHOT_CACHE_ENTRIES = 8


class RuntimeStoreError(RuntimeError):
    """运行时数据库的结构/引用错误。"""


class UnsupportedRuntimeVersion(RuntimeStoreError):
    """A future database version must not be overwritten by recovery."""


class SnapshotConflictError(RuntimeStoreError):
    """同一批次/摘要被写入不同内容；拒绝覆盖。"""


class PreparedTokenMissing(RuntimeStoreError):
    """引用的准备块不存在（被提前清理或恢复旧库）。"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pack_evidence_sha(value: str) -> bytes | str:
    """Store canonical SHA-256 losslessly in 32 bytes; preserve legacy/test text."""
    if len(value) == 64:
        try:
            packed = bytes.fromhex(value)
            if packed.hex() == value:
                return packed
        except ValueError:
            pass
    return value


def _utc_offset(*, hours: int) -> str:
    from datetime import timedelta

    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class RowMetadata:
    """``document_rows`` 的一行（不包含正文本身）。"""

    row_id: str
    row_index: int
    chapter_id: str = ""
    source_sha: str = ""
    target_sha: str = ""
    language: str = ""
    language_source: str = ""
    manual: bool = False
    edit_revision: int = 0
    metadata_revision: int = 0
    generation: int = 0
    term_metadata_revision: int = -1
    term_edit_revision: int = -1


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """``row_rule_usage`` 的一行，``hits`` 为实际命中的源别名键。"""

    row_id: str
    language: str
    batch_id: str
    rules_digest: str
    source_revision: int = 0
    generation: int = 0
    hits: tuple[str, ...] = ()
    row_index: int = 0
    source_sha: str = ""
    target_sha: str = ""
    metadata_revision: int = -1
    edit_revision: int = -1


@dataclass(frozen=True, slots=True)
class BatchRecord:
    """``translation_batches`` 的一行；同 ID 不同内容拒绝覆盖。"""

    batch_id: str
    run_id: str = ""
    dispatch_seq: int = 0
    dispatch_revision: int = 0
    snapshot_digest: str = ""
    language: str = ""
    protocol_id: str = ""
    execution_digest: str = ""
    payload_available: bool = True
    book_revision: int = -1
    normal_translation: bool = False


@dataclass(frozen=True, slots=True)
class ChunkDigest:
    chunk_index: int
    digest: str
    first_row: int
    last_row: int


@dataclass(frozen=True, slots=True)
class SaveCommit:
    save_token: str
    generation: int
    output_digest: str
    rows_written: int
    usage_written: int
    snapshot_nodes_written: int
    chunks_written: int


def _schema_script() -> str:
    return f"""
    CREATE TABLE IF NOT EXISTS document_rows (
        row_id TEXT PRIMARY KEY,
        row_index INTEGER NOT NULL,
        chapter_id TEXT NOT NULL DEFAULT '',
        source_sha TEXT NOT NULL DEFAULT '',
        target_sha TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT '',
        language_source TEXT NOT NULL DEFAULT '',
        manual INTEGER NOT NULL DEFAULT 0,
        edit_revision INTEGER NOT NULL DEFAULT 0,
        metadata_revision INTEGER NOT NULL DEFAULT 0,
        generation INTEGER NOT NULL DEFAULT 0,
        term_metadata_revision INTEGER NOT NULL DEFAULT -1,
        term_edit_revision INTEGER NOT NULL DEFAULT -1
    );
    CREATE UNIQUE INDEX IF NOT EXISTS document_rows_index ON document_rows(row_index);

    CREATE TABLE IF NOT EXISTS save_commits (
        save_token TEXT PRIMARY KEY,
        generation INTEGER NOT NULL,
        output_digest TEXT NOT NULL,
        manifest_published INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS chunk_digests (
        chunk_index INTEGER PRIMARY KEY,
        digest TEXT NOT NULL,
        first_row INTEGER NOT NULL,
        last_row INTEGER NOT NULL,
        generation INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS rule_snapshots (
        snapshot_seq INTEGER PRIMARY KEY AUTOINCREMENT,
        digest TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL,
        base_digest TEXT NOT NULL DEFAULT '',
        depth INTEGER NOT NULL DEFAULT 0,
        codec TEXT NOT NULL,
        encoding_version INTEGER NOT NULL,
        content_length INTEGER NOT NULL,
        check_digest TEXT NOT NULL,
        payload BLOB NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS rule_snapshots_base ON rule_snapshots(base_digest);

    CREATE TABLE IF NOT EXISTS translation_batches (
        batch_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL DEFAULT '',
        dispatch_seq INTEGER NOT NULL DEFAULT 0,
        dispatch_revision INTEGER NOT NULL DEFAULT 0,
        book_revision INTEGER NOT NULL DEFAULT -1,
        normal_translation INTEGER NOT NULL DEFAULT 0,
        snapshot_digest TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT '',
        protocol_id TEXT NOT NULL DEFAULT '',
        execution_digest TEXT NOT NULL DEFAULT '',
        payload_available INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS translation_batches_snapshot
        ON translation_batches(snapshot_digest);

    CREATE TABLE IF NOT EXISTS row_rule_usage (
        row_id TEXT NOT NULL,
        language TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        rules_digest TEXT NOT NULL,
        source_revision INTEGER NOT NULL DEFAULT 0,
        generation INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (row_id, language),
        FOREIGN KEY (row_id) REFERENCES document_rows(row_id) ON DELETE CASCADE
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS row_rule_usage_batch ON row_rule_usage(batch_id);
    CREATE TABLE IF NOT EXISTS term_attempts (
        slot TEXT PRIMARY KEY, row_id TEXT NOT NULL, run_id TEXT NOT NULL,
        attempt_key TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS history_checks (
        signature TEXT PRIMARY KEY, cursor INTEGER NOT NULL, complete INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS history_evidence (
        signature TEXT NOT NULL, row_id TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(signature, row_id)
    );

    CREATE TABLE IF NOT EXISTS row_rule_hits (
        row_id TEXT NOT NULL,
        language TEXT NOT NULL,
        source_key TEXT NOT NULL,
        PRIMARY KEY (row_id, language, source_key)
    ) WITHOUT ROWID;

    CREATE TABLE IF NOT EXISTS usage_row_evidence (
        row_id TEXT NOT NULL,
        language TEXT NOT NULL,
        source_sha BLOB NOT NULL,
        target_sha BLOB NOT NULL,
        metadata_revision INTEGER NOT NULL,
        edit_revision INTEGER NOT NULL,
        PRIMARY KEY (row_id, language),
        FOREIGN KEY (row_id, language) REFERENCES row_rule_usage(row_id, language)
            ON DELETE CASCADE
    ) WITHOUT ROWID;

    CREATE TABLE IF NOT EXISTS immutable_set_chunks (
        digest TEXT PRIMARY KEY,
        item_count INTEGER NOT NULL,
        payload BLOB NOT NULL
    );
    CREATE TABLE IF NOT EXISTS immutable_set_links (
        set_id TEXT NOT NULL,
        chunk_digest TEXT NOT NULL REFERENCES immutable_set_chunks(digest),
        PRIMARY KEY (set_id, chunk_digest)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS immutable_set_links_chunk ON immutable_set_links(chunk_digest);

    CREATE TABLE IF NOT EXISTS exception_sets (
        set_id TEXT PRIMARY KEY,
        item_count INTEGER NOT NULL,
        root_digest TEXT NOT NULL,
        payload BLOB NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS policy_sets (
        set_id TEXT PRIMARY KEY,
        item_count INTEGER NOT NULL,
        root_digest TEXT NOT NULL,
        payload BLOB NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS prepare_tokens (
        token TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS runtime_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    PRAGMA user_version = {RUNTIME_SCHEMA_VERSION};
    """


class BookRuntimeStore:
    """单连接、单写 worker 的运行时数据库门面。"""

    def __init__(self, path: Path, *, busy_timeout_ms: int = 5000, cache_kib: int = 16384) -> None:
        self.path = Path(path)
        if self.path.exists():
            # Check before journal_mode/page_size or schema writes can alter a future DB.
            reader = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
            try:
                version = reader.execute("PRAGMA user_version").fetchone()[0]
                if version > RUNTIME_SCHEMA_VERSION:
                    raise UnsupportedRuntimeVersion(
                        f"运行数据库版本 {version} 高于本程序支持的 {RUNTIME_SCHEMA_VERSION}"
                    )
            finally:
                reader.close()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._preparation_scopes = threading.local()
        self._preparation_owner = ""
        self._preparation_lease = None
        self.enhancement_error = ""
        self._gc_cursor = 0
        self._gc_batch_cursor = 0
        self.snapshot_gc_revision = 0
        self._snapshot_builders = 0
        self._snapshot_build_scopes = threading.local()
        self._gc_prepare_cursor = ""
        self._gc_set_cursors: dict[str, int] = {}
        self._snapshot_cache: OrderedDict[str, tuple[GlossaryRule, ...]] = OrderedDict()
        self._snapshot_cache_sizes: dict[str, int] = {}
        self._snapshot_cache_bytes = 0
        self._connection = sqlite3.connect(
            str(self.path),
            timeout=busy_timeout_ms / 1000.0,
            check_same_thread=False,
            isolation_level=None,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.create_function(
            "pack_evidence_sha", 1, _pack_evidence_sha, deterministic=True
        )
        self._cache_kib = cache_kib
        self._busy_timeout_ms = busy_timeout_ms
        try:
            self._configure()
            self.initialize()
            self.enhancement_error = self.term_attempts_recovery_error
        except BaseException:
            self._connection.close()
            self._closed = True
            if self._preparation_lease is not None:
                self._preparation_lease.release()
                self._preparation_lease = None
            raise

    # ── 生命周期与配置 ──────────────────────────

    def _configure(self) -> None:
        db = self._connection
        db.execute("PRAGMA page_size=2048")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute(f"PRAGMA cache_size=-{max(512, self._cache_kib)}")
        db.execute("PRAGMA mmap_size=0")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute(f"PRAGMA busy_timeout={max(0, self._busy_timeout_ms)}")

    def initialize(self) -> None:
        with self._lock:
            upgrading = (
                self._connection.execute("PRAGMA user_version").fetchone()[0]
                < RUNTIME_SCHEMA_VERSION
            )
            if upgrading:
                self._connection.execute("PRAGMA foreign_keys=OFF")
            try:
                self._initialize_schema()
                if (
                    upgrading
                    and self._connection.execute("PRAGMA foreign_key_check").fetchone() is not None
                ):
                    raise RuntimeStoreError("运行库升级外键核验失败")
                if upgrading:
                    self._connection.execute(f"PRAGMA user_version={RUNTIME_SCHEMA_VERSION}")
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise
            finally:
                self._connection.execute("PRAGMA foreign_keys=ON")

    def _initialize_schema(self) -> None:
        version = self._connection.execute("PRAGMA user_version").fetchone()[0]
        if version > RUNTIME_SCHEMA_VERSION:
            raise RuntimeStoreError(
                f"运行数据库版本 {version} 高于本程序支持的 {RUNTIME_SCHEMA_VERSION}"
            )
        if version < RUNTIME_SCHEMA_VERSION:
            self._connection.executescript(
                "BEGIN IMMEDIATE;\n"
                + _schema_script().replace(f"PRAGMA user_version = {RUNTIME_SCHEMA_VERSION};", "")
            )
        columns = {row[1] for row in self._connection.execute("PRAGMA table_info(document_rows)")}
        for column in ("term_metadata_revision", "term_edit_revision"):
            if column not in columns:
                self._connection.execute(
                    f"ALTER TABLE document_rows ADD COLUMN {column} INTEGER NOT NULL DEFAULT -1"
                )
        batch_columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(translation_batches)")
        }
        for column, default in (("book_revision", -1), ("normal_translation", 0)):
            if column not in batch_columns:
                self._connection.execute(
                    f"ALTER TABLE translation_batches ADD COLUMN {column} INTEGER NOT NULL DEFAULT {default}"
                )
        self._compact_usage_tables()
        self._initialize_usage_roots()
        # Optional derived verification cache; never replaces immutable API consumption.
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS local_edit_evidence ("
            "row_id TEXT NOT NULL, language TEXT NOT NULL, anchor TEXT NOT NULL, binding TEXT NOT NULL,"
            "PRIMARY KEY(row_id,language), FOREIGN KEY(row_id,language) "
            "REFERENCES row_rule_usage(row_id,language) ON DELETE CASCADE) WITHOUT ROWID"
        )
        self._connection.execute("DROP INDEX IF EXISTS row_rule_usage_digest")
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS prepare_tokens_created ON prepare_tokens(created_at)"
        )
        existing_uuid = self._connection.execute(
            "SELECT value FROM runtime_meta WHERE key='database_uuid'"
        ).fetchone()
        if existing_uuid is None:
            self._connection.execute(
                "INSERT INTO runtime_meta(key,value) VALUES('database_uuid',?)",
                (uuid.uuid4().hex,),
            )

    def _initialize_usage_roots(self) -> None:
        """事务维护每摘要引用计数，避免在每行二级索引重复完整摘要和行主键。"""
        db = self._connection
        db.execute("SAVEPOINT upgrade_roots")
        try:
            initialized = db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='usage_snapshot_roots'"
            ).fetchone()
            db.execute(
                "CREATE TABLE IF NOT EXISTS usage_snapshot_roots "
                "(digest TEXT PRIMARY KEY, ref_count INTEGER NOT NULL CHECK(ref_count>=0))"
                " WITHOUT ROWID"
            )
            if initialized is None:
                db.execute(
                    "INSERT INTO usage_snapshot_roots SELECT rules_digest,COUNT(*)"
                    " FROM row_rule_usage WHERE rules_digest<>'' GROUP BY rules_digest"
                )
            statements = (
                "CREATE TRIGGER IF NOT EXISTS usage_roots_insert AFTER INSERT ON row_rule_usage"
                " WHEN NEW.rules_digest<>'' BEGIN"
                " INSERT INTO usage_snapshot_roots VALUES(NEW.rules_digest,1)"
                " ON CONFLICT(digest) DO UPDATE SET ref_count=ref_count+1; END",
                "CREATE TRIGGER IF NOT EXISTS usage_roots_delete AFTER DELETE ON row_rule_usage"
                " WHEN OLD.rules_digest<>'' BEGIN"
                " UPDATE usage_snapshot_roots SET ref_count=ref_count-1 WHERE digest=OLD.rules_digest;"
                " DELETE FROM usage_snapshot_roots WHERE digest=OLD.rules_digest AND ref_count=0; END",
                "CREATE TRIGGER IF NOT EXISTS usage_roots_update"
                " AFTER UPDATE OF rules_digest ON row_rule_usage"
                " WHEN OLD.rules_digest<>NEW.rules_digest BEGIN"
                " UPDATE usage_snapshot_roots SET ref_count=ref_count-1 WHERE digest=OLD.rules_digest;"
                " DELETE FROM usage_snapshot_roots WHERE digest=OLD.rules_digest AND ref_count=0;"
                " INSERT INTO usage_snapshot_roots SELECT NEW.rules_digest,1 WHERE NEW.rules_digest<>''"
                " ON CONFLICT(digest) DO UPDATE SET ref_count=ref_count+1; END",
            )
            for statement in statements:
                db.execute(statement)
            db.execute("RELEASE upgrade_roots")
        except BaseException:
            db.execute("ROLLBACK TO upgrade_roots")
            db.execute("RELEASE upgrade_roots")
            raise

    def _compact_usage_tables(self) -> None:
        """Transactional v1/v2 layout upgrade: preserve all consumption and hit evidence."""
        for table in ("row_rule_usage", "row_rule_hits"):
            row = self._connection.execute(
                "SELECT sql FROM sqlite_master WHERE name=?", (table,)
            ).fetchone()
            if row is None or "WITHOUT ROWID" in str(row[0]).upper():
                continue
            start = _schema_script().index(f"    CREATE TABLE IF NOT EXISTS {table} (")
            stop = _schema_script().index("WITHOUT ROWID;", start) + len("WITHOUT ROWID;")
            ddl = _schema_script()[start:stop].replace(table, table + "_compact", 1)
            self._connection.execute("SAVEPOINT upgrade_compact")
            try:
                self._connection.execute(ddl)
                columns = [
                    str(c[1]) for c in self._connection.execute(f"PRAGMA table_info({table})")
                ]
                target_columns = {
                    str(c[1])
                    for c in self._connection.execute(f"PRAGMA table_info({table}_compact)")
                }
                names = ",".join(
                    '"' + c.replace('"', '""') + '"' for c in columns if c in target_columns
                )
                self._connection.execute(
                    f"INSERT INTO {table}_compact ({names}) SELECT {names} FROM {table}"
                )
                self._connection.execute(f"DROP TABLE {table}")
                self._connection.execute(f"ALTER TABLE {table}_compact RENAME TO {table}")
                if table == "row_rule_usage":
                    self._connection.execute(
                        "CREATE INDEX row_rule_usage_batch ON row_rule_usage(batch_id)"
                    )

                self._connection.execute("RELEASE upgrade_compact")
            except BaseException:
                self._connection.execute("ROLLBACK TO upgrade_compact")
                self._connection.execute("RELEASE upgrade_compact")
                raise

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.DatabaseError:  # pragma: no cover - best effort
                logger.debug("关闭前 checkpoint 失败", exc_info=True)
            self._connection.close()
            self._closed = True
            if self._preparation_lease is not None:
                self._preparation_lease.release()
                self._preparation_lease = None

    def __enter__(self) -> BookRuntimeStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def database_uuid(self) -> str:
        """运行库身份：首次创建时分配并持久化，清单绑定核验使用。"""
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT value FROM runtime_meta WHERE key='database_uuid'"
            ).fetchone()
        if row is None:
            raise RuntimeStoreError("运行数据库缺少 database_uuid")
        return str(row["value"])

    # ── 保存事务 ────────────────────────────────

    def save_commit(
        self,
        *,
        save_token: str,
        generation: int,
        output_digest: str,
        rows: Sequence[RowMetadata] = (),
        usage: Sequence[UsageRecord] = (),
        batches: Sequence[BatchRecord] = (),
        snapshot_nodes: Sequence[SnapshotNode] = (),
        chunk_digests: Sequence[ChunkDigest] = (),
        deleted_row_ids: Sequence[str] = (),
        row_count: int | None = None,
        chunk_count: int | None = None,
        manifest_published: bool = False,
    ) -> SaveCommit:
        """一个 SQLite 事务内写入同代元数据、消费引用、批次与快照节点。"""
        with self._lock:
            self._ensure_open()
            db = self._connection
            try:
                db.execute("BEGIN IMMEDIATE")
                nodes_written = self._insert_snapshot_nodes(snapshot_nodes)
                self._insert_batches(batches)
                stale = set(deleted_row_ids)
                if row_count is not None:
                    stale.update(
                        str(r[0])
                        for r in db.execute(
                            "SELECT row_id FROM document_rows WHERE row_index>=?", (row_count,)
                        )
                    )
                incoming = {row.row_index: row.row_id for row in rows}
                indices = list(incoming)
                for first in range(0, len(indices), 500):
                    batch = indices[first : first + 500]
                    marks = ",".join("?" for _ in batch)
                    stale.update(
                        str(old[0])
                        for old in db.execute(
                            f"SELECT row_id,row_index FROM document_rows WHERE row_index IN ({marks})",
                            batch,
                        )
                        if incoming[int(old[1])] != str(old[0])
                    )
                # 移位仍保留同一 row_id 的消费/命中，先让出唯一索引的位置。
                moving = stale.intersection(incoming.values())
                for row_id in moving:
                    db.execute(
                        "UPDATE document_rows SET row_index=-row_index-1 WHERE row_id=?", (row_id,)
                    )
                stale.difference_update(moving)
                for row_id in stale:
                    db.execute("DELETE FROM row_rule_hits WHERE row_id=?", (row_id,))
                    db.execute("DELETE FROM row_rule_usage WHERE row_id=?", (row_id,))
                    db.execute("DELETE FROM document_rows WHERE row_id=?", (row_id,))
                if chunk_count is not None:
                    db.execute("DELETE FROM chunk_digests WHERE chunk_index>=?", (chunk_count,))
                for row in rows:
                    self._upsert_row(row)
                for record in usage:
                    self._upsert_usage(record)
                for chunk in chunk_digests:
                    db.execute(
                        "INSERT INTO chunk_digests(chunk_index,digest,first_row,last_row,generation)"
                        " VALUES(?,?,?,?,?) ON CONFLICT(chunk_index) DO UPDATE SET"
                        " digest=excluded.digest,first_row=excluded.first_row,"
                        " last_row=excluded.last_row,generation=excluded.generation",
                        (
                            chunk.chunk_index,
                            chunk.digest,
                            chunk.first_row,
                            chunk.last_row,
                            generation,
                        ),
                    )
                db.execute(
                    "INSERT INTO save_commits(save_token,generation,output_digest,"
                    "manifest_published,created_at) VALUES(?,?,?,?,?)"
                    " ON CONFLICT(save_token) DO UPDATE SET generation=excluded.generation,"
                    " output_digest=excluded.output_digest,"
                    " manifest_published=excluded.manifest_published",
                    (save_token, generation, output_digest, int(manifest_published), _utc_now()),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            self._invalidate_snapshot_cache()
            return SaveCommit(
                save_token=save_token,
                generation=generation,
                output_digest=output_digest,
                rows_written=len(rows),
                usage_written=len(usage),
                snapshot_nodes_written=nodes_written,
                chunks_written=len(chunk_digests),
            )

    def mark_manifest_published(self, save_token: str) -> None:
        with self._lock:
            self._ensure_open()
            with self._connection:
                self._connection.execute(
                    "UPDATE save_commits SET manifest_published=1 WHERE save_token=?",
                    (save_token,),
                )

    def save_commit_row(self, save_token: str) -> sqlite3.Row | None:
        with self._lock:
            self._ensure_open()
            return self._connection.execute(
                "SELECT * FROM save_commits WHERE save_token=?", (save_token,)
            ).fetchone()

    def register_snapshot_node(self, node: SnapshotNode) -> bool:
        """独立登记一个不可变快照节点；返回是否新写入。"""
        with self._lock:
            self._ensure_open()
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                written = self._insert_snapshot_nodes((node,))
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            self._invalidate_snapshot_cache()
            return written > 0

    def full_compressed_size_for(self, digest: str) -> int | None:
        """沿 base 链找到最近 full，返回其压缩体积（用于大补丁判定）。"""
        seen: set[str] = set()
        current = digest
        while current and current not in seen:
            seen.add(current)
            node = self.resolve_node(current)
            if node is None:
                return None
            if node.is_full:
                return node.payload_size
            current = node.base_digest
        return None

    def _insert_snapshot_nodes(self, nodes: Sequence[SnapshotNode]) -> int:
        written = 0
        for node in nodes:
            existing = self._connection.execute(
                "SELECT kind,base_digest,check_digest,payload FROM rule_snapshots WHERE digest=?",
                (node.digest,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["kind"] != node.kind
                    or existing["base_digest"] != node.base_digest
                    or existing["check_digest"] != node.check_digest
                    or bytes(existing["payload"]) != node.payload
                ):
                    raise SnapshotConflictError(
                        f"快照摘要 {node.digest[:12]} 已存在但内容不同，拒绝覆盖"
                    )
                continue
            if (
                node.base_digest
                and not self._connection.execute(
                    "SELECT 1 FROM rule_snapshots WHERE digest=?", (node.base_digest,)
                ).fetchone()
            ):
                raise RuntimeStoreError(
                    f"规则快照 {node.digest[:12]} 的 base {node.base_digest[:12]} 尚未提交；请重建消费快照"
                )
            self._connection.execute(
                "INSERT INTO rule_snapshots(digest,kind,base_digest,depth,codec,"
                "encoding_version,content_length,check_digest,payload,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    node.digest,
                    node.kind,
                    node.base_digest,
                    node.depth,
                    node.codec,
                    node.encoding_version,
                    node.content_length,
                    node.check_digest,
                    node.payload,
                    _utc_now(),
                ),
            )
            written += 1
        return written

    def _insert_batches(self, batches: Sequence[BatchRecord]) -> None:
        for batch in batches:
            existing = self._connection.execute(
                "SELECT * FROM translation_batches WHERE batch_id=?", (batch.batch_id,)
            ).fetchone()
            if existing is not None:
                same = (
                    existing["snapshot_digest"] == batch.snapshot_digest
                    and existing["execution_digest"] == batch.execution_digest
                    and existing["language"] == normalize_target_language(batch.language)
                    and existing["run_id"] == batch.run_id
                    and existing["dispatch_seq"] == batch.dispatch_seq
                    and existing["dispatch_revision"] == batch.dispatch_revision
                    and existing["protocol_id"] == batch.protocol_id
                    and bool(existing["payload_available"]) == batch.payload_available
                    and existing["book_revision"] == batch.book_revision
                    and bool(existing["normal_translation"]) == batch.normal_translation
                )
                if not same:
                    raise SnapshotConflictError(f"批次 {batch.batch_id} 已存在但内容不同，拒绝覆盖")
                continue
            self._connection.execute(
                "INSERT INTO translation_batches(batch_id,run_id,dispatch_seq,"
                "dispatch_revision,snapshot_digest,language,protocol_id,execution_digest,"
                "payload_available,created_at,book_revision,normal_translation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch.batch_id,
                    batch.run_id,
                    batch.dispatch_seq,
                    batch.dispatch_revision,
                    batch.snapshot_digest,
                    normalize_target_language(batch.language),
                    batch.protocol_id,
                    batch.execution_digest,
                    int(batch.payload_available),
                    _utc_now(),
                    batch.book_revision,
                    int(batch.normal_translation),
                ),
            )

    def _upsert_row(self, row: RowMetadata) -> None:
        self._connection.execute(
            "INSERT INTO document_rows(row_id,row_index,chapter_id,source_sha,target_sha,"
            "language,language_source,manual,edit_revision,metadata_revision,generation,"
            "term_metadata_revision,term_edit_revision)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(row_id) DO UPDATE SET row_index=excluded.row_index,"
            " chapter_id=excluded.chapter_id,source_sha=excluded.source_sha,"
            " target_sha=excluded.target_sha,language=excluded.language,"
            " language_source=excluded.language_source,manual=excluded.manual,"
            " edit_revision=excluded.edit_revision,"
            " metadata_revision=excluded.metadata_revision,generation=excluded.generation,"
            " term_metadata_revision=excluded.term_metadata_revision,"
            " term_edit_revision=excluded.term_edit_revision",
            (
                row.row_id,
                row.row_index,
                row.chapter_id,
                row.source_sha,
                row.target_sha,
                normalize_target_language(row.language),
                row.language_source,
                int(row.manual),
                row.edit_revision,
                row.metadata_revision,
                row.generation,
                row.term_metadata_revision,
                row.term_edit_revision,
            ),
        )

    def _upsert_usage(self, record: UsageRecord) -> None:
        from ..domain.book_consistency import MAX_ROW_ALIAS_REFERENCES

        if len(record.hits) > MAX_ROW_ALIAS_REFERENCES:
            raise RuntimeStoreError(
                f"单行相关别名超过{MAX_ROW_ALIAS_REFERENCES}项，拒绝保存不完整消费"
            )
        language = normalize_target_language(record.language)
        # One current consumption per row. Hits/evidence have row-level foreign
        # keys (older stores have no hit FK), so clear all languages explicitly.
        self._connection.execute(
            "DELETE FROM row_rule_usage WHERE row_id=? AND language<>?", (record.row_id, language)
        )
        self._connection.execute(
            "INSERT INTO row_rule_usage(row_id,language,batch_id,rules_digest,"
            "source_revision,generation) VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(row_id,language) DO UPDATE SET batch_id=excluded.batch_id,"
            " rules_digest=excluded.rules_digest,source_revision=excluded.source_revision,"
            " generation=excluded.generation",
            (
                record.row_id,
                normalize_target_language(record.language),
                record.batch_id,
                record.rules_digest,
                record.source_revision,
                record.generation,
            ),
        )
        language = normalize_target_language(record.language)
        self._connection.execute(
            "DELETE FROM row_rule_hits WHERE row_id=?",
            (record.row_id,),
        )
        for source_key in sorted(set(record.hits)):
            self._connection.execute(
                "INSERT OR IGNORE INTO row_rule_hits(row_id,language,source_key) VALUES(?,?,?)",
                (record.row_id, language, source_key),
            )
        # Bind only actual successful consumption, never a later metadata-only save.
        self._connection.execute(
            "DELETE FROM usage_row_evidence WHERE row_id=?",
            (record.row_id,),
        )
        if record.source_sha and record.target_sha and record.metadata_revision >= 0:
            self._connection.execute(
                "INSERT INTO usage_row_evidence VALUES(?,?,?,?,?,?)",
                (
                    record.row_id,
                    language,
                    _pack_evidence_sha(record.source_sha),
                    _pack_evidence_sha(record.target_sha),
                    record.metadata_revision,
                    record.edit_revision,
                ),
            )

    # ── 读侧 ────────────────────────────────────

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeStoreError("运行数据库已关闭")

    def row_count(self) -> int:
        with self._lock:
            self._ensure_open()
            return int(self._connection.execute("SELECT COUNT(*) FROM document_rows").fetchone()[0])

    def invalidate_usage_evidence(self, row_ids: Iterable[str]) -> None:
        """Keep consumption roots, but never certify a partially saved edit."""
        with self._lock:
            self._ensure_open()
            with self._connection:
                self._connection.executemany(
                    "DELETE FROM usage_row_evidence WHERE row_id=?",
                    ((row_id,) for row_id in row_ids),
                )

    def iter_rows(self, *, page_size: int = MAX_PAGE_SIZE) -> Iterator[RowMetadata]:
        """按 ``row_index`` 分页返回逐行元数据。"""
        if page_size <= 0 or page_size > MAX_PAGE_SIZE:
            raise ValueError(f"page_size 必须在 1..{MAX_PAGE_SIZE}")
        offset = 0
        while True:
            with self._lock:
                self._ensure_open()
                rows = self._connection.execute(
                    "SELECT * FROM document_rows ORDER BY row_index LIMIT ? OFFSET ?",
                    (page_size, offset),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                yield self._row_from_sql(row)
            offset += len(rows)

    def rows_for_indices(self, indices: Iterable[int]) -> dict[int, RowMetadata]:
        wanted = sorted({int(index) for index in indices})
        if not wanted:
            return {}
        result: dict[int, RowMetadata] = {}
        with self._lock:
            self._ensure_open()
            for start in range(0, len(wanted), MAX_PAGE_SIZE):
                chunk = wanted[start : start + MAX_PAGE_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._connection.execute(
                    f"SELECT * FROM document_rows WHERE row_index IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    meta = self._row_from_sql(row)
                    result[meta.row_index] = meta
        return result

    @staticmethod
    def _row_from_sql(row: sqlite3.Row) -> RowMetadata:
        return RowMetadata(
            row_id=str(row["row_id"]),
            row_index=int(row["row_index"]),
            chapter_id=str(row["chapter_id"]),
            source_sha=str(row["source_sha"]),
            target_sha=str(row["target_sha"]),
            language=str(row["language"]),
            language_source=str(row["language_source"]),
            manual=bool(row["manual"]),
            edit_revision=int(row["edit_revision"]),
            metadata_revision=int(row["metadata_revision"]),
            generation=int(row["generation"]),
            term_metadata_revision=int(row["term_metadata_revision"]),
            term_edit_revision=int(row["term_edit_revision"]),
        )

    def iter_usage(
        self, language: str | None = None, *, page_size: int = MAX_PAGE_SIZE
    ) -> Iterator[UsageRecord]:
        """Keyset pagination and one hit query per page; never OFFSET-sort the whole book."""
        if page_size <= 0 or page_size > MAX_PAGE_SIZE:
            raise ValueError("page_size 必须在 1..512")
        normalized = normalize_target_language(language) if language else ""
        last_index, last_language = -1, ""
        while True:
            with self._lock:
                self._ensure_open()
                condition = " AND u.language=?" if normalized else ""
                params: list[object] = [last_index, last_index, last_index, last_language]
                if normalized:
                    params.append(normalized)
                params.append(page_size)
                rows = self._connection.execute(
                    "SELECT u.*,r.row_index,"
                    "CASE typeof(e.source_sha) WHEN 'blob' THEN lower(hex(e.source_sha)) ELSE COALESCE(e.source_sha,'') END AS frozen_source_sha,"
                    "CASE typeof(e.target_sha) WHEN 'blob' THEN lower(hex(e.target_sha)) ELSE COALESCE(e.target_sha,'') END AS frozen_target_sha,"
                    "COALESCE(e.metadata_revision,-1) AS frozen_metadata_revision,COALESCE(e.edit_revision,-1) AS frozen_edit_revision "
                    "FROM document_rows r INDEXED BY document_rows_index "
                    "CROSS JOIN row_rule_usage u ON u.row_id=r.row_id "
                    "LEFT JOIN usage_row_evidence e ON e.row_id=u.row_id AND e.language=u.language "
                    "WHERE r.row_index>=? AND (r.row_index>? OR (r.row_index=? AND u.language>?))"
                    + condition
                    + " ORDER BY r.row_index,u.language LIMIT ?",
                    params,
                ).fetchall()
                if not rows:
                    return
                ids = tuple(str(r["row_id"]) for r in rows)
                marks = ",".join("?" for _ in ids)
                hits = self._connection.execute(
                    f"SELECT row_id,language,source_key FROM row_rule_hits WHERE row_id IN ({marks}) ORDER BY source_key",
                    ids,
                ).fetchall()
            by_id: dict[tuple[str, str], list[str]] = {}
            for hit in hits:
                by_id.setdefault((str(hit[0]), str(hit[1])), []).append(str(hit[2]))
            for row in rows:
                yield UsageRecord(
                    row_id=str(row["row_id"]),
                    language=str(row["language"]),
                    batch_id=str(row["batch_id"]),
                    rules_digest=str(row["rules_digest"]),
                    source_revision=int(row["source_revision"]),
                    generation=int(row["generation"]),
                    hits=tuple(by_id.get((str(row["row_id"]), str(row["language"])), ())),
                    row_index=int(row["row_index"]),
                    source_sha=str(row["frozen_source_sha"]),
                    target_sha=str(row["frozen_target_sha"]),
                    metadata_revision=int(row["frozen_metadata_revision"]),
                    edit_revision=int(row["frozen_edit_revision"]),
                )
            last_index, last_language = int(rows[-1]["row_index"]), str(rows[-1]["language"])

    def reserve_term_attempts(
        self, entries: Sequence[tuple[str, str, str]], run_id: str, *, retry: bool = False
    ) -> bool:
        """Request-before-disk receipt; the revision slot survives output changes/reopen."""
        with self._lock:
            if self.term_attempts_recovery_error:
                return False
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                for slot, row_id, attempt_key in entries:
                    existing = self._connection.execute(
                        "SELECT row_id FROM term_attempts WHERE slot=?", (slot,)
                    ).fetchone()
                    if retry:
                        if existing is None or existing[0] != row_id:
                            self._connection.rollback()
                            return False
                        # Keep the original revision slot occupied. An explicit retry is a
                        # separate receipt that can be refunded only before worker acceptance.
                        slot = f"retry:{run_id}:{slot}"
                        attempt_key = hashlib.sha256(f"{run_id}:{attempt_key}".encode()).hexdigest()
                    if (not retry and existing is not None) or self._connection.execute(
                        "SELECT 1 FROM term_attempts WHERE slot=?", (slot,)
                    ).fetchone():
                        self._connection.rollback()
                        return False
                    self._connection.execute(
                        "INSERT INTO term_attempts VALUES(?,?,?,?,?)",
                        (slot, row_id, run_id, attempt_key, _utc_now()),
                    )
                self._connection.commit()
                return True
            except BaseException:
                self._connection.rollback()
                raise

    def release_unstarted_term_attempts(self, run_id: str) -> None:
        """Refund only a run the caller can prove was never dispatched.

        A rejected start or failed preflight qualifies; a network failure or
        cancellation after accepting a worker does not.
        """
        if not run_id:
            return
        with self._lock:
            self._ensure_open()
            with self._connection:
                self._connection.execute("DELETE FROM term_attempts WHERE run_id=?", (run_id,))

    def available_term_attempts(self, entries: Sequence[tuple[str, str, str]]) -> tuple[bool, ...]:
        with self._lock:
            self._ensure_open()
            if self.term_attempts_recovery_error:
                return (False,) * len(entries)
            return tuple(
                self._connection.execute(
                    "SELECT 1 FROM term_attempts WHERE slot=?", (slot,)
                ).fetchone()
                is None
                for slot, _, _ in entries
            )

    def carry_term_attempts(self, entries: Sequence[tuple[str, str, str]], run_id: str) -> None:
        """Keep paid response metadata revisions in the already-consumed budget."""
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                if self._connection.execute(
                    "SELECT 1 FROM term_attempts WHERE run_id=? LIMIT 1", (run_id,)
                ).fetchone():
                    self._connection.executemany(
                        "INSERT OR IGNORE INTO term_attempts VALUES(?,?,?,?,?)",
                        (
                            (slot, row_id, run_id, attempt, _utc_now())
                            for slot, row_id, attempt in entries
                        ),
                    )
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise

    def history_stamp(self) -> str:
        with self._lock:
            row = self._connection.execute(
                "SELECT save_token FROM save_commits ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            local = self._connection.execute(
                "SELECT value FROM runtime_meta WHERE key='local_edit_evidence_revision'"
            ).fetchone()
            stamp = str(row[0]) if row else ""
            return stamp + (f":local:{local[0]}" if local else "")

    def local_edit_binding(self, row_id: str, language: str, anchor: str) -> str:
        with self._lock:
            row = self._connection.execute(
                "SELECT binding FROM local_edit_evidence WHERE row_id=? AND language=? AND anchor=?",
                (row_id, language, anchor),
            ).fetchone()
        return str(row[0]) if row else ""

    def save_local_edit_evidence(self, entries: Sequence[tuple[str, str, str, str]]) -> None:
        """Cache only a validated transformation, retaining original usage evidence unchanged."""
        if not entries:
            return
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.executemany(
                    "INSERT OR REPLACE INTO local_edit_evidence VALUES(?,?,?,?)", entries
                )
                self._connection.execute(
                    "INSERT INTO runtime_meta(key,value) VALUES('local_edit_evidence_revision','1') "
                    "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1"
                )
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise

    def chunk_digests(self) -> dict[int, ChunkDigest]:
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT * FROM chunk_digests ORDER BY chunk_index"
            ).fetchall()
        return {
            int(row["chunk_index"]): ChunkDigest(
                chunk_index=int(row["chunk_index"]),
                digest=str(row["digest"]),
                first_row=int(row["first_row"]),
                last_row=int(row["last_row"]),
            )
            for row in rows
        }

    def usage_count(self) -> int:
        with self._lock:
            self._ensure_open()
            return int(
                self._connection.execute("SELECT COUNT(*) FROM row_rule_usage").fetchone()[0]
            )

    def iter_snapshot_nodes(self, after_seq: int = 0):
        """Keyset pagination preserves dependency order without loading all payloads."""
        cursor = after_seq
        while True:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT * FROM rule_snapshots WHERE snapshot_seq>? ORDER BY snapshot_seq LIMIT 64",
                    (cursor,),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                cursor = int(row["snapshot_seq"])
                yield (
                    cursor,
                    SnapshotNode(
                        digest=str(row["digest"]),
                        kind=str(row["kind"]),
                        payload=bytes(row["payload"]),
                        base_digest=str(row["base_digest"]),
                        depth=int(row["depth"]),
                        codec=str(row["codec"]),
                        encoding_version=int(row["encoding_version"]),
                        content_length=int(row["content_length"]),
                        check_digest=str(row["check_digest"]),
                    ),
                )

    def iter_usage_row_ids(self, language: str) -> Iterator[str]:
        with self._lock:
            cursor = self._connection.execute(
                "SELECT row_id FROM row_rule_usage WHERE language=?", (language,)
            )
        while True:
            with self._lock:
                rows = cursor.fetchmany(512)
            if not rows:
                return
            for row in rows:
                yield str(row[0])

    def iter_checked_usage_row_ids(self, language: str, cursor_seq: int) -> Iterator[str]:
        """Recover the normal rows implicit in a durable history cursor."""
        with self._lock:
            cursor = self._connection.execute(
                "SELECT u.row_id FROM rule_snapshots s "
                "JOIN translation_batches b ON b.snapshot_digest=s.digest "
                "JOIN row_rule_usage u ON u.batch_id=b.batch_id AND u.rules_digest=s.digest "
                "JOIN document_rows r ON r.row_id=u.row_id "
                "WHERE s.snapshot_seq<=? AND u.language=?",
                (cursor_seq, language),
            )
        try:
            while True:
                with self._lock:
                    rows = cursor.fetchmany(512)
                if not rows:
                    return
                for row in rows:
                    yield str(row[0])
        finally:
            with self._lock:
                if not self._closed:
                    cursor.close()

    def iter_history_usage(
        self, language: str, after_seq: int = 0, *, include_current_row_index: bool = True
    ) -> Generator[tuple[sqlite3.Row, tuple[str, ...]], None, None]:
        """One ordered SQL cursor; page its result, never re-sort the remaining book."""
        # The planner already owns frozen row identities/indices. Avoid reading and
        # sorting current document rows merely to recover an index it will ignore.
        index_column = "r.row_index," if include_current_row_index else "-1 AS row_index,"
        current_rows = (
            "CROSS JOIN document_rows r ON r.row_id=u.row_id " if include_current_row_index else ""
        )
        ordering = "s.snapshot_seq,r.row_index" if include_current_row_index else "s.snapshot_seq"
        with self._lock:
            cursor = self._connection.execute(
                "SELECT s.snapshot_seq,u.row_id,"
                + index_column
                + "CASE typeof(e.source_sha) WHEN 'blob' THEN lower(hex(e.source_sha)) "
                "ELSE COALESCE(e.source_sha,'') END AS source_sha,"
                "CASE typeof(e.target_sha) WHEN 'blob' THEN lower(hex(e.target_sha)) "
                "ELSE COALESCE(e.target_sha,'') END AS target_sha,u.language,"
                "COALESCE(e.metadata_revision,-1) AS metadata_revision,"
                "COALESCE(e.edit_revision,-1) AS edit_revision "
                "FROM rule_snapshots s CROSS JOIN translation_batches b ON b.snapshot_digest=s.digest "
                "CROSS JOIN row_rule_usage u ON u.batch_id=b.batch_id AND u.rules_digest=s.digest "
                + current_rows
                + "LEFT JOIN usage_row_evidence e ON e.row_id=u.row_id AND e.language=u.language "
                "WHERE s.snapshot_seq>? AND u.language=? ORDER BY " + ordering,
                (after_seq, language),
            )
        try:
            while True:
                with self._lock:
                    rows = cursor.fetchmany(512)
                    if not rows:
                        return
                    ids = tuple(str(row["row_id"]) for row in rows)
                    marks = ",".join("?" for _ in ids)
                    hits = self._connection.execute(
                        f"SELECT row_id,source_key FROM row_rule_hits WHERE language=? AND row_id IN ({marks}) ORDER BY source_key",
                        (language, *ids),
                    ).fetchall()
                keys: dict[str, list[str]] = {}
                for hit in hits:
                    keys.setdefault(str(hit[0]), []).append(str(hit[1]))
                for row in rows:
                    yield row, tuple(keys.get(str(row["row_id"]), ()))
        finally:
            with self._lock:
                if not self._closed:
                    cursor.close()

    def history_usage(self, digest: str, language: str, *, row_ids: Sequence[str] | None = None):
        with self._lock:
            scope = ""
            parameters: tuple[object, ...] = (digest, language)
            if row_ids is not None:
                scope = " AND u.row_id IN (" + ",".join("?" for _ in row_ids) + ")"
                parameters += tuple(row_ids)
            return self._connection.execute(
                "SELECT u.row_id,r.row_index,"
                "CASE typeof(e.source_sha) WHEN 'blob' THEN lower(hex(e.source_sha)) "
                "ELSE COALESCE(e.source_sha,'') END AS source_sha,"
                "CASE typeof(e.target_sha) WHEN 'blob' THEN lower(hex(e.target_sha)) "
                "ELSE COALESCE(e.target_sha,'') END AS target_sha,u.language,"
                "COALESCE(e.metadata_revision,-1) AS metadata_revision,"
                "COALESCE(e.edit_revision,-1) AS edit_revision, "
                "(SELECT json_group_array(source_key) FROM row_rule_hits h "
                " WHERE h.row_id=u.row_id AND h.language=u.language) AS hits "
                "FROM translation_batches b CROSS JOIN row_rule_usage u ON u.batch_id=b.batch_id "
                "JOIN document_rows r ON r.row_id=u.row_id "
                "LEFT JOIN usage_row_evidence e ON e.row_id=u.row_id AND e.language=u.language "
                "WHERE b.snapshot_digest=? AND u.language=? AND u.rules_digest=b.snapshot_digest"
                + scope,
                parameters,
            ).fetchall()

    def usage_for_rows(self, row_ids: Sequence[str], language: str) -> list[sqlite3.Row]:
        result: list[sqlite3.Row] = []
        with self._lock:
            for offset in range(0, len(row_ids), MAX_PAGE_SIZE):
                page = row_ids[offset : offset + MAX_PAGE_SIZE]
                marks = ",".join("?" for _ in page)
                result.extend(
                    self._connection.execute(
                        "SELECT row_id,rules_digest FROM row_rule_usage WHERE language=? "
                        f"AND row_id IN ({marks})",
                        (language, *page),
                    ).fetchall()
                )
        return result

    def history_position(self, signature: str) -> tuple[int, bool]:
        with self._lock:
            row = self._connection.execute(
                "SELECT cursor, complete FROM history_checks WHERE signature=?", (signature,)
            ).fetchone()
            return (int(row[0]), bool(row[1])) if row else (0, False)

    def history_evidence(self, signature: str, cursor: int) -> Iterator[tuple[str, object]]:
        last = ""
        while True:
            with self._lock:
                rows = self._connection.execute(
                    "SELECT row_id,payload FROM history_evidence"
                    " WHERE signature=? AND row_id>? AND row_id<? ORDER BY row_id LIMIT 16",
                    (signature, last, f"@{cursor + 1:020d}:"),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                yield str(row[0]), json.loads(row[1])
            last = str(rows[-1][0])

    def save_history_progress(
        self, signature: str, cursor: int, complete: bool, evidence: Sequence[tuple[str, str]]
    ) -> None:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.executemany(
                    "INSERT OR REPLACE INTO history_evidence VALUES(?,?,?)",
                    ((signature, row_id, payload) for row_id, payload in evidence),
                )
                self._connection.execute(
                    "INSERT OR REPLACE INTO history_checks VALUES(?,?,?)",
                    (signature, cursor, int(complete)),
                )
                # Prune obsolete evidence incrementally; a new signature must not
                # rewrite the history of every row from the previous scan.
                self._connection.execute(
                    "UPDATE history_checks SET cursor=0,complete=0 WHERE signature != ?"
                    " AND rowid < (SELECT MAX(rowid) FROM history_checks WHERE signature != ?)",
                    (signature, signature),
                )
                self._connection.execute(
                    "DELETE FROM history_evidence WHERE (signature,row_id) IN ("
                    " SELECT signature,row_id FROM history_evidence"
                    " WHERE signature IN (SELECT signature FROM history_checks"
                    " WHERE signature != ? ORDER BY rowid DESC LIMIT -1 OFFSET 1)"
                    " ORDER BY signature,row_id LIMIT 256)",
                    (signature,),
                )
                self._connection.execute(
                    "DELETE FROM history_checks WHERE signature != ? AND rowid <"
                    " (SELECT MAX(rowid) FROM history_checks WHERE signature != ?)"
                    " AND NOT EXISTS (SELECT 1 FROM history_evidence e"
                    " WHERE e.signature=history_checks.signature)",
                    (signature, signature),
                )
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise

    def get_batch(self, batch_id: str) -> BatchRecord | None:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM translation_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
        if row is None:
            return None
        return BatchRecord(
            batch_id=str(row["batch_id"]),
            run_id=str(row["run_id"]),
            dispatch_seq=int(row["dispatch_seq"]),
            dispatch_revision=int(row["dispatch_revision"]),
            snapshot_digest=str(row["snapshot_digest"]),
            language=str(row["language"]),
            protocol_id=str(row["protocol_id"]),
            execution_digest=str(row["execution_digest"]),
            payload_available=bool(row["payload_available"]),
            book_revision=int(row["book_revision"]),
            normal_translation=bool(row["normal_translation"]),
        )

    def resolve_node(self, digest: str) -> SnapshotNode | None:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT * FROM rule_snapshots WHERE digest=?", (digest,)
            ).fetchone()
        if row is None:
            return None
        return SnapshotNode(
            digest=str(row["digest"]),
            kind=str(row["kind"]),
            payload=bytes(row["payload"]),
            base_digest=str(row["base_digest"]),
            depth=int(row["depth"]),
            codec=str(row["codec"]),
            encoding_version=int(row["encoding_version"]),
            content_length=int(row["content_length"]),
            check_digest=str(row["check_digest"]),
        )

    def snapshot_exists(self, digest: str) -> bool:
        with self._lock:
            self._ensure_open()
            return (
                self._connection.execute(
                    "SELECT 1 FROM rule_snapshots WHERE digest=?", (digest,)
                ).fetchone()
                is not None
            )

    def resolve_snapshot(self, digest: str, *, verify: bool = False) -> tuple[GlossaryRule, ...]:
        """按需有界重建一份不可变规则快照（校验摘要）。"""
        if not digest:
            return ()
        cached = self._snapshot_cache.get(digest)
        if cached is not None and not verify:
            self._snapshot_cache.move_to_end(digest)
            return cached
        try:
            fragments, _ = restore_fragments(digest, self)
            rules = fragments_to_rules(fragments)
        except SnapshotDecodeError as exc:
            raise RuntimeStoreError(f"规则快照 {digest[:12]} 无法重建: {exc}") from exc
        self._snapshot_cache_bytes -= self._snapshot_cache_sizes.pop(digest, 0)
        self._snapshot_cache[digest] = rules
        import sys

        # Count retained Python objects as well as the canonical byte envelope.
        size = sys.getsizeof(rules) + sum(
            sys.getsizeof(rule)
            + sys.getsizeof(rule.target_variants)
            + sum(
                sys.getsizeof(value)
                for value in (rule.source, rule.target, rule.target_language, *rule.target_variants)
            )
            for rule in rules
        )
        self._snapshot_cache_sizes[digest] = size
        self._snapshot_cache_bytes += size
        self._snapshot_cache.move_to_end(digest)
        while (
            len(self._snapshot_cache) > _SNAPSHOT_CACHE_ENTRIES
            or self._snapshot_cache_bytes > 8 * 1024 * 1024
        ):
            evicted, _ = self._snapshot_cache.popitem(last=False)
            self._snapshot_cache_bytes -= self._snapshot_cache_sizes.pop(evicted)
        return rules

    def snapshot_chain_length(self, digest: str) -> int:
        """统计 head 到 full 的节点数量（含 full）；损坏/循环返回 -1。"""
        seen: set[str] = set()
        count = 0
        current = digest
        while current:
            if current in seen or count > 64:
                return -1
            seen.add(current)
            node = self.resolve_node(current)
            if node is None:
                return -1
            count += 1
            if node.is_full:
                return count
            current = node.base_digest
        return -1

    def latest_committed_digest(self) -> str:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT snapshot_digest FROM translation_batches"
                " ORDER BY dispatch_seq DESC, created_at DESC LIMIT 1"
            ).fetchone()
        return str(row["snapshot_digest"]) if row else ""

    def validate_recovery_references(self) -> None:
        """完整恢复前检查库结构及消费/批次引用，不能只验证仍存在的节点。"""
        with self._lock:
            self._ensure_open()
            if self._connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeStoreError("恢复数据库完整性校验失败")
            if self._connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeStoreError("恢复数据库存在悬空外键")
            missing = self._connection.execute(
                "SELECT refs.digest FROM ("
                "SELECT snapshot_digest AS digest FROM translation_batches WHERE snapshot_digest<>''"
                " UNION SELECT rules_digest FROM row_rule_usage WHERE rules_digest<>''"
                ") AS refs LEFT JOIN rule_snapshots s ON s.digest=refs.digest"
                " WHERE s.digest IS NULL LIMIT 1"
            ).fetchone()
            if missing is not None:
                raise RuntimeStoreError(f"备份缺少消费或批次引用的规则快照：{missing[0]}")

    # ── 不可变集合（例外 / 撤除保护） ───────────

    def _immutable_sets(self) -> ImmutableSets:
        return ImmutableSets(
            self._connection,
            self.ensure_enhancement_writable,
            self._preparation_owner,
            self._preparation_identity(),
        )

    def publish_immutable_set(self, kind: str, items: Iterable[str]) -> str:
        """Publish bounded leaves, sharing unchanged content between roots."""
        with self._lock:
            self._ensure_open()
            self.ensure_enhancement_writable()
            self._ensure_preparation_owner()
            ref = self._immutable_sets().publish(kind, items, _utc_now())
            self._track_preparation(f"set-{ref}@{self._preparation_identity()}")
            return ref

    def update_immutable_set(
        self, set_id: str, *, additions: Iterable[str] = (), removals: Iterable[str] = ()
    ) -> str:
        """Read/write affected leaves only; an unreadable old root is never empty."""
        with self._lock:
            self._ensure_open()
            self.ensure_enhancement_writable()
            self._ensure_preparation_owner()
            try:
                ref = self._immutable_sets().update(set_id, additions, removals, _utc_now())
                self._track_preparation(f"set-{ref}@{self._preparation_identity()}")
                return ref
            except (ValueError, zlib.error, UnicodeError) as exc:
                raise RuntimeStoreError(f"集合更新失败：{exc}") from exc

    def immutable_set_count(self, set_id: str) -> int:
        with self._lock:
            self._ensure_open()
            try:
                return self._immutable_sets().count(set_id)
            except (ValueError, zlib.error, UnicodeError) as exc:
                raise RuntimeStoreError(f"集合无法核验：{exc}") from exc

    def load_immutable_set(self, set_id: str) -> frozenset[str]:
        return frozenset(self.iter_immutable_set(set_id))

    def iter_immutable_set(self, set_id: str, *, page_size: int = MAX_PAGE_SIZE) -> Iterator[str]:
        if page_size <= 0 or page_size > MAX_PAGE_SIZE:
            raise ValueError(f"page_size 必须在 1..{MAX_PAGE_SIZE}")
        pages = self._immutable_sets().iter_pages(set_id, page_size)
        try:
            while True:
                with self._lock:
                    self._ensure_open()
                    page = next(pages, None)
                if page is None:
                    return
                yield from page
        except (ValueError, zlib.error, UnicodeError) as exc:
            raise RuntimeStoreError(f"集合无法核验：{exc}") from exc

    # ── 准备凭证 ────────────────────────────────

    def _ensure_preparation_owner(self) -> None:
        if self._preparation_lease is None:
            from ..application.book_write_lease import BookWriteLeaseService

            owner = uuid.uuid4().hex
            resource = self.path.parent / f".term-preparation-{owner}"
            self._preparation_lease = BookWriteLeaseService().acquire(resource, "术语准备数据")
            self._preparation_owner = owner

    def _reconcile_abandoned_preparations(
        self, *, max_items: int = 100, deadline: float | None = None
    ) -> None:
        """Only a released OS lease proves an interrupted owner cannot publish."""
        from ..application.book_write_lease import BookWriteLeaseService, WriteLeaseConflict

        owners: dict[str, bool] = {}
        rows = self._connection.execute(
            "SELECT token FROM prepare_tokens WHERE token>? ORDER BY token LIMIT ?",
            (self._gc_prepare_cursor, max_items),
        ).fetchall()
        if not rows:
            self._gc_prepare_cursor = ""
        for row in rows:
            if deadline is not None and time.monotonic() >= deadline:
                break
            token = str(row[0])
            self._gc_prepare_cursor = token
            payload = self.get_prepare_token(token)
            if payload is None or payload.get("kind") not in ("immutable_set", "rule_snapshot"):
                continue
            owner = payload.get("preparation_owner")
            if (
                not isinstance(owner, str)
                or len(owner) != 32
                or any(c not in "0123456789abcdef" for c in owner)
            ):
                continue
            if owner not in owners:
                try:
                    lease = BookWriteLeaseService().acquire(
                        self.path.parent / f".term-preparation-{owner}", "核验中断准备数据"
                    )
                except WriteLeaseConflict:
                    owners[owner] = False
                else:
                    lease.release()
                    owners[owner] = True
            if owners[owner]:
                self.delete_prepare_token(token)

    def save_completed_check(
        self,
        key: str,
        signature: str,
        header: str,
        pages: Iterable[tuple[str, int, str]],
        *,
        keep_keys: Iterable[str] = (),
    ) -> None:
        """Publish one completed check; ``keep_keys`` are never pruned (§8.3).

        The book state's ``review_index_ref`` may still point at an older result
        whose pointer was not advanced. Pruning it would turn "查看待处理" into an
        empty list after reopen, so callers pass every referenced key here.
        """
        # Encoding/matching/compression can take seconds; never hold the runtime
        # lock while consuming the producer or transforming its payloads.
        prepared: list[tuple[str, int, bytes]] = []
        manifest: list[tuple[str, int, str]] = []
        for field, page, payload in pages:
            prepared.append((field, page, zlib.compress(payload.encode(), 6)))
            manifest.append((field, page, hashlib.sha256(payload.encode()).hexdigest()))
        value = json.loads(header)
        value["__pages"] = sorted(manifest)
        encoded_header = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._ensure_open()
            self._connection.executescript(
                "CREATE TABLE IF NOT EXISTS term_check_results "
                "(cache_key TEXT PRIMARY KEY, signature TEXT, header TEXT);"
                "CREATE TABLE IF NOT EXISTS term_check_pages "
                "(cache_key TEXT, field TEXT, page INTEGER, payload BLOB, "
                "PRIMARY KEY(cache_key,field,page));"
            )
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute("DELETE FROM term_check_pages WHERE cache_key=?", (key,))
                for field, page, compressed in prepared:
                    self.ensure_enhancement_writable(len(compressed) * 2 + 4096)
                    self._connection.execute(
                        "INSERT INTO term_check_pages VALUES(?,?,?,?)",
                        (key, field, page, compressed),
                    )
                self._connection.execute(
                    "INSERT OR REPLACE INTO term_check_results VALUES(?,?,?)",
                    (key, signature, encoded_header),
                )
                self._connection.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS check_keep_keys "
                    "(cache_key TEXT PRIMARY KEY) WITHOUT ROWID"
                )
                self._connection.execute("DELETE FROM check_keep_keys")
                self._connection.executemany(
                    "INSERT OR IGNORE INTO check_keep_keys(cache_key) VALUES(?)",
                    ((str(item),) for item in keep_keys if item),
                )
                self._connection.execute(
                    "DELETE FROM term_check_results WHERE rowid NOT IN "
                    "(SELECT rowid FROM term_check_results ORDER BY rowid DESC LIMIT 4) "
                    "AND cache_key NOT IN (SELECT cache_key FROM check_keep_keys)"
                )
                self._connection.execute(
                    "DELETE FROM term_check_pages WHERE cache_key NOT IN "
                    "(SELECT cache_key FROM term_check_results)"
                )
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise

    def completed_check(self, key: str) -> tuple[str, tuple[tuple[str, int, str], ...]] | None:
        with self._lock:
            self._ensure_open()
            if not self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='term_check_results'"
            ).fetchone():
                return None
            row = self._connection.execute(
                "SELECT header FROM term_check_results WHERE cache_key=?", (key,)
            ).fetchone()
            if row is None:
                return None
            pages = self._connection.execute(
                "SELECT field,page,payload FROM term_check_pages WHERE cache_key=? ORDER BY field,page",
                (key,),
            ).fetchall()
        return str(row[0]), tuple(
            (str(page[0]), int(page[1]), zlib.decompress(page[2]).decode()) for page in pages
        )

    def completed_review_page(self, ref: str, page: int = 0) -> tuple[int, ...]:
        """Read at most 500 pending row indices without materializing the result."""
        if not ref.startswith("check:"):
            return ()
        with self._lock:
            row = self._connection.execute(
                "SELECT payload FROM term_check_pages WHERE cache_key=? AND field=? AND page=?",
                (ref[6:], "review_pending_indices", max(0, page)),
            ).fetchone()
            return tuple(json.loads(zlib.decompress(row[0]))) if row else ()

    def completed_pending_page(
        self, ref: str, *, offset: int = 0, limit: int = 200
    ) -> tuple[tuple[int, str, str], ...] | None:
        """Read only requested display pages; validate each against the commit header."""
        if not ref.startswith("check:"):
            return None
        with self._lock:
            try:
                header = self._connection.execute(
                    "SELECT header FROM term_check_results WHERE cache_key=?", (ref[6:],)
                ).fetchone()
                if header is None:
                    return None
                manifest = {
                    (name, page): digest for name, page, digest in json.loads(header[0])["__pages"]
                }
                result: list[tuple[int, str, str]] = []
                offset, limit = max(0, offset), min(500, max(0, limit))
                for page in range(offset // 500, (offset + limit + 499) // 500):
                    expected = manifest.get(("_pending_display", page))
                    if expected is None:
                        continue
                    row = self._connection.execute(
                        "SELECT payload FROM term_check_pages WHERE cache_key=? AND field='_pending_display' AND page=?",
                        (ref[6:], page),
                    ).fetchone()
                    if row is None:
                        return None
                    payload = zlib.decompress(row[0]).decode()
                    if hashlib.sha256(payload.encode()).hexdigest() != expected:
                        return None
                    values = json.loads(payload)
                    start, end = max(0, offset - page * 500), min(500, offset + limit - page * 500)
                    result.extend(
                        (int(item[0]), str(item[1]), str(item[2])) for item in values[start:end]
                    )
                return tuple(result)
            except (sqlite3.DatabaseError, ValueError, KeyError, TypeError, zlib.error):
                return None

    @contextmanager
    def preparation_scope(self) -> Generator[None, None, None]:
        """Pin blocks until this operation either publishes or abandons them."""
        previous = getattr(self._preparation_scopes, "tokens", None)
        previous_identity = getattr(self._preparation_scopes, "identity", "")
        tokens: set[str] = set()
        self._preparation_scopes.tokens = tokens
        self._preparation_scopes.identity = uuid.uuid4().hex
        try:
            yield
        finally:
            self._preparation_scopes.tokens = previous
            self._preparation_scopes.identity = previous_identity
            for token in tokens:
                try:
                    self.delete_prepare_token(token)
                except RuntimeStoreError:
                    logger.warning("释放本次操作准备凭证失败: %s", token)

    def _track_preparation(self, token: str) -> None:
        tokens = getattr(self._preparation_scopes, "tokens", None)
        if tokens is not None:
            tokens.add(token)

    def _preparation_identity(self) -> str:
        return getattr(self._preparation_scopes, "identity", "") or self._preparation_owner

    def _owned_prepare_token(self, token: str) -> str:
        if token.startswith("set-") and "@" not in token:
            return f"{token}@{self._preparation_identity()}"
        return token

    def put_prepare_token(self, token: str, kind: str, payload: Mapping[str, object]) -> None:
        with self._lock:
            self._ensure_open()
            if token.startswith("request-") and kind == "rule_snapshot":
                self._ensure_preparation_owner()
                payload = {**payload, "preparation_owner": self._preparation_owner}
            with self._connection:
                self._connection.execute(
                    "INSERT OR REPLACE INTO prepare_tokens(token,kind,payload,created_at)"
                    " VALUES(?,?,?,?)",
                    (token, kind, json.dumps(payload, ensure_ascii=False), _utc_now()),
                )
            if token.startswith("request-") and kind == "rule_snapshot":
                self._track_preparation(token)

    def get_prepare_token(self, token: str) -> dict[str, object] | None:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT kind,payload FROM prepare_tokens WHERE token=?",
                (self._owned_prepare_token(token),),
            ).fetchone()
        if row is None:
            return None
        payload = json.loads(str(row["payload"]))
        if not isinstance(payload, dict):
            raise RuntimeStoreError(f"准备凭证 {token} 负载无效")
        result = cast(dict[str, object], payload)
        result["kind"] = str(row["kind"])
        return result

    def delete_prepare_token(self, token: str) -> None:
        with self._lock:
            self._ensure_open()
            with self._connection:
                self._connection.execute(
                    "DELETE FROM prepare_tokens WHERE token=?", (self._owned_prepare_token(token),)
                )

    def list_prepare_tokens(self, *, kind: str = "", limit: int | None = None) -> list[str]:
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT token FROM prepare_tokens WHERE (?='' OR kind=?) ORDER BY created_at LIMIT ?",
                (kind, kind, -1 if limit is None else max(0, limit)),
            ).fetchall()
        return [str(row["token"]) for row in rows]

    # ── 维护 ────────────────────────────────────

    def wal_size(self) -> int:
        wal = Path(str(self.path) + "-wal")
        try:
            return wal.stat().st_size
        except OSError:
            return 0

    def storage_bytes(self) -> int:
        """Physical disk allocation, reported separately from admission capacity."""
        total = self.wal_size()
        try:
            total += self.path.stat().st_size
        except OSError:
            return total
        return total

    def capacity_bytes(self) -> int:
        """Logical live database pages, including committed pages still in WAL."""
        with self._lock:
            self._ensure_open()
            pages = int(self._connection.execute("PRAGMA page_count").fetchone()[0])
            free = int(self._connection.execute("PRAGMA freelist_count").fetchone()[0])
            size = int(self._connection.execute("PRAGMA page_size").fetchone()[0])
        return max(0, pages - free) * size

    def storage_metrics(self) -> dict[str, int]:
        logical = self.capacity_bytes()
        with self._lock:
            free = int(self._connection.execute("PRAGMA freelist_count").fetchone()[0])
            size = int(self._connection.execute("PRAGMA page_size").fetchone()[0])
        return {
            "logical_bytes": logical,
            "free_bytes": free * size,
            "physical_bytes": self.storage_bytes(),
            "main_db_bytes": max(0, self.storage_bytes() - self.wal_size()),
            "physical_wal_bytes": self.wal_size(),
            "active_wal_bytes": self.active_wal_bytes(),
        }

    def active_wal_bytes(self) -> int:
        """SQLite WAL-index live frames; retained/reused file capacity is not live WAL.

        Validate both documented WAL-index header copies. On any concurrent or
        unsupported header, fall back conservatively to the physical file size.
        """
        import struct
        import sys

        physical = self.wal_size()
        try:
            with Path(str(self.path) + "-shm").open("rb") as stream:
                headers = stream.read(96)
            if len(headers) != 96 or headers[:48] != headers[48:]:
                return physical
            order = "<" if sys.byteorder == "little" else ">"
            version = struct.unpack_from(order + "I", headers, 0)[0]
            if version != 3007000 or headers[12] != 1:
                return physical
            page_size = struct.unpack_from(order + "H", headers, 14)[0]
            page_size = 65536 if page_size == 1 else page_size
            frames = struct.unpack_from(order + "I", headers, 16)[0]
            if page_size < 512 or page_size > 65536 or page_size & (page_size - 1):
                return physical
            logical = 32 + frames * (page_size + 24) if frames else 0
            return logical if logical <= physical else physical
        except (OSError, ValueError, struct.error):
            return physical

    @property
    def term_attempts_recovery_error(self) -> str:
        """Persistent fee uncertainty survives reopen, reconcile and repeated restore."""
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT value FROM runtime_meta WHERE key='term_attempts_recovery_error'"
            ).fetchone()
            return str(row[0]) if row else ""

    def ensure_enhancement_writable(self, estimated_bytes: int = 0) -> None:
        """增强写入准入；普通正文及其基础元数据保存不调用此门禁。"""
        if reason := self.term_attempts_recovery_error:
            raise RuntimeStoreError(reason)
        if self.enhancement_error:
            raise RuntimeStoreError(self.enhancement_error)
        if self.capacity_bytes() + max(0, estimated_bytes) >= 512 * 1024 * 1024:
            raise RuntimeStoreError(
                "术语存储达到512 MiB拒绝级，暂停新增增强写入；可继续保存正文、免费检查或恢复备份"
            )
        if self.active_wal_bytes() >= 64 * 1024 * 1024:
            raise RuntimeStoreError("活动WAL达到64 MiB，存储维护受阻，暂停增强写入")

    def maintenance(self, *, force: bool = False, idle: bool = True) -> bool:
        """Checkpoint live frames while reusing WAL allocation; keep FULL durability."""
        live = self.active_wal_bytes()
        # Idle maintenance starts at 32 MiB. Busy saves amortize checkpoints and
        # retain 8 MiB of headroom below the independent 64 MiB WAL boundary.
        threshold = WAL_CHECKPOINT_BYTES if idle else 56 * 1024 * 1024
        if not force and live < threshold:
            return False
        with self._lock:
            if self._closed:
                return False
            try:
                result = self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            except sqlite3.DatabaseError:
                return False
            if result is not None and int(result[1]) > int(result[2]) and live > 64 * 1024 * 1024:
                raise RuntimeStoreError("长读阻塞checkpoint，活动WAL超过64MiB，暂停增强保存")
        return True

    @contextmanager
    def snapshot_build_scope(self) -> Generator[None, None, None]:
        """Keep existing bases while autosave encodes and commits its frozen usage."""
        active = [True]
        previous = getattr(self._snapshot_build_scopes, "active", None)
        with self._lock:
            self._snapshot_builders += 1
            self._snapshot_build_scopes.active = active
        try:
            yield
        finally:
            with self._lock:
                if active[0]:
                    self._snapshot_builders -= 1
                self._snapshot_build_scopes.active = previous

    def complete_snapshot_build(self) -> None:
        """The committed usage now pins its nodes; allow post-save GC immediately."""
        with self._lock:
            active = getattr(self._snapshot_build_scopes, "active", None)
            if active is not None and active[0]:
                active[0] = False
                self._snapshot_builders -= 1

    def gc(
        self,
        *,
        max_items: int = 1000,
        protected: Iterable[str] = (),
        protected_runs: Iterable[str] = (),
    ) -> int:
        """按持久序号轮转扫描；删除与检查均有上限，50ms 后让出 worker。"""
        removed = 0
        snapshots_removed = 0
        budget = min(1000, max(0, max_items))
        if not budget:
            return 0
        deadline = time.monotonic() + 0.05
        protected_set = {digest for digest in protected if digest}
        with self._lock:
            self._ensure_open()
            self._reconcile_abandoned_preparations(deadline=deadline)
            db = self._connection
            db.execute("BEGIN IMMEDIATE")
            try:
                # Age alone cannot prove an operation was abandoned. Preparations
                # remain roots until their owner explicitly completes or abandons them.
                # 准备块引用的快照在发布/放弃前不可回收。
                prepared_digests: set[str] = set()
                roots_complete = True
                for token_row in db.execute("SELECT payload FROM prepare_tokens"):
                    if time.monotonic() >= deadline:
                        roots_complete = False
                        break
                    try:
                        payload = json.loads(str(token_row["payload"]))
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(payload, dict):
                        for field in ("digest", "base_digest", "old_ref", "new_ref"):
                            digest = cast(dict[str, object], payload).get(field)
                            if isinstance(digest, str) and digest:
                                prepared_digests.add(digest)
                # 根不完整时不删快照；固定 SQL 不积累变长的已编译语句。
                db.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS gc_protected_roots "
                    "(digest TEXT PRIMARY KEY) WITHOUT ROWID"
                )
                db.execute("DELETE FROM gc_protected_roots")
                db.executemany(
                    "INSERT OR IGNORE INTO gc_protected_roots(digest) VALUES(?)",
                    ((digest,) for digest in protected_set | prepared_digests),
                )
                if roots_complete:
                    removed += self._gc_immutable_sets(budget - removed, deadline)
                    removed += self._gc_batches(budget - removed, deadline, set(protected_runs))
                examined = 0
                while (
                    roots_complete
                    and not self._snapshot_builders
                    and removed < budget
                    and examined < 1000
                ):
                    if time.monotonic() >= deadline:
                        break
                    # 先按主键取固定页，再用索引判断引用。过滤后的 LIMIT 会
                    # 扫遍全部存活节点，因此不能放在无引用条件之后。
                    page = db.execute(
                        "SELECT snapshot_seq,digest FROM rule_snapshots WHERE snapshot_seq>?"
                        " ORDER BY snapshot_seq LIMIT ?",
                        (self._gc_cursor, min(64, 1000 - examined)),
                    ).fetchall()
                    if not page:
                        self._gc_cursor = 0
                        break
                    for row in page:
                        if removed >= budget or time.monotonic() >= deadline:
                            break
                        digest = str(row["digest"])
                        referenced = db.execute(
                            "SELECT EXISTS(SELECT 1 FROM translation_batches WHERE snapshot_digest=?)"
                            " OR EXISTS(SELECT 1 FROM usage_snapshot_roots WHERE digest=?)"
                            " OR EXISTS(SELECT 1 FROM rule_snapshots WHERE base_digest=?)"
                            " OR EXISTS(SELECT 1 FROM gc_protected_roots WHERE digest=?)",
                            (digest, digest, digest, digest),
                        ).fetchone()[0]
                        self._gc_cursor = int(row["snapshot_seq"])
                        examined += 1
                        if not referenced:
                            db.execute("DELETE FROM rule_snapshots WHERE digest=?", (digest,))
                            removed += 1
                            snapshots_removed += 1
                db.commit()
                if snapshots_removed:
                    self.snapshot_gc_revision += 1
            except BaseException:
                db.rollback()
                raise
        if removed:
            self._invalidate_snapshot_cache()
        return removed

    def _gc_batches(self, budget: int, deadline: float, protected_runs: set[str]) -> int:
        """A superseded dispatch is not a permanent root; scan bounded keyset pages."""
        db = self._connection
        removed = 0
        examined = 0
        while removed < budget and examined < 1000 and time.monotonic() < deadline:
            page = db.execute(
                "SELECT b.rowid,b.batch_id,b.run_id,"
                "EXISTS(SELECT 1 FROM row_rule_usage WHERE batch_id=b.batch_id) "
                "OR EXISTS(SELECT 1 FROM gc_protected_roots WHERE digest=b.snapshot_digest) "
                "AS referenced FROM translation_batches AS b "
                "WHERE b.rowid>? ORDER BY b.rowid LIMIT ?",
                (self._gc_batch_cursor, min(64, 1000 - examined)),
            ).fetchall()
            if not page:
                self._gc_batch_cursor = 0
                break
            for row in page:
                if removed >= budget or time.monotonic() >= deadline:
                    return removed
                self._gc_batch_cursor = int(row["rowid"])
                examined += 1
                if row["run_id"] in protected_runs:
                    continue
                if not row["referenced"]:
                    db.execute(
                        "DELETE FROM translation_batches WHERE batch_id=?", (row["batch_id"],)
                    )
                    removed += 1
        return removed

    def _gc_immutable_sets(self, budget: int, deadline: float) -> int:
        """Collect roots first; linked shared leaves survive every retained root."""
        db = self._connection
        removed = 0
        for table in ("exception_sets", "policy_sets", "immutable_set_chunks"):
            cursor = self._gc_set_cursors.get(table, 0)
            page = db.execute(
                f"SELECT rowid,* FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 32", (cursor,)
            ).fetchall()
            if not page:
                self._gc_set_cursors[table] = 0
                continue
            for row in page:
                if removed >= budget or time.monotonic() >= deadline:
                    return removed
                self._gc_set_cursors[table] = int(row["rowid"])
                if table == "immutable_set_chunks":
                    referenced = db.execute(
                        "SELECT 1 FROM immutable_set_links WHERE chunk_digest=? LIMIT 1",
                        (row["digest"],),
                    ).fetchone()
                    if referenced is None:
                        db.execute(
                            "DELETE FROM immutable_set_chunks WHERE digest=?", (row["digest"],)
                        )
                        removed += 1
                elif (
                    db.execute(
                        "SELECT 1 FROM gc_protected_roots WHERE digest=?", (row["set_id"],)
                    ).fetchone()
                    is None
                ):
                    db.execute("DELETE FROM immutable_set_links WHERE set_id=?", (row["set_id"],))
                    db.execute(f"DELETE FROM {table} WHERE set_id=?", (row["set_id"],))
                    removed += 1
        return removed

    def _invalidate_snapshot_cache(self) -> None:
        self._snapshot_cache.clear()
        self._snapshot_cache_sizes.clear()
        self._snapshot_cache_bytes = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT (SELECT COUNT(*) FROM document_rows) AS rows,"
                " (SELECT COUNT(*) FROM row_rule_usage) AS usage,"
                " (SELECT COUNT(*) FROM translation_batches) AS batches,"
                " (SELECT COUNT(*) FROM rule_snapshots) AS nodes,"
                " (SELECT COUNT(*) FROM save_commits) AS commits"
            ).fetchone()
        return {key: int(row[key]) for key in ("rows", "usage", "batches", "nodes", "commits")}

    def import_encoded_snapshot(
        self, encoded: EncodedRuleSet, *, pin: bool = True, pins: list[str] | None = None
    ) -> tuple[SnapshotNode, str]:
        """按内容摘要复用节点；首次导入才创建 full 节点。

        ``pin`` 用准备凭证固定节点（§4.3.1）：调用方把摘要发布到权威 JSON 之前，
        或明确放弃之前，GC 不得回收它。返回 ``(节点, 摘要)``；准备凭证追加到
        可选的 ``pins`` 列表。凭证在
        ``preparation_scope`` 内随作用域释放，否则由调用方在发布/放弃后删除。
        """
        from .term_snapshot_codec import build_snapshot_node

        with self._lock:
            existing = self.resolve_node(encoded.digest)
            if existing is not None:
                node = existing
                self.resolve_snapshot(encoded.digest)
            else:
                node = build_snapshot_node(encoded)
                self.ensure_enhancement_writable(len(node.payload) * 2 + 32768)
                self.save_commit(
                    save_token=f"snapshot-{node.digest[:16]}",
                    generation=0,
                    output_digest="",
                    snapshot_nodes=(node,),
                    manifest_published=True,
                )
            token = ""
            if pin:
                # An already existing node is not a root either until the JSON
                # reference is published; pin it for this operation as well.
                token = f"request-import-{uuid.uuid4().hex}"
                self.put_prepare_token(
                    token,
                    "rule_snapshot",
                    {
                        "digest": node.digest,
                        "kind": node.kind,
                        "base_digest": node.base_digest,
                        "depth": node.depth,
                    },
                )
                if pins is not None:
                    pins.append(token)
        return node, node.digest


def _set_table(kind: str) -> str:
    if kind == "exception":
        return "exception_sets"
    if kind == "policy":
        return "policy_sets"
    raise ValueError(f"未知集合类型: {kind!r}")


__all__ = [
    "MAX_PAGE_SIZE",
    "RUNTIME_DB_FILENAME",
    "RUNTIME_SCHEMA_VERSION",
    "WAL_CHECKPOINT_BYTES",
    "WAL_PAUSE_BYTES",
    "BatchRecord",
    "BookRuntimeStore",
    "ChunkDigest",
    "PreparedTokenMissing",
    "RowMetadata",
    "RuntimeStoreError",
    "SaveCommit",
    "SnapshotConflictError",
    "UsageRecord",
]
