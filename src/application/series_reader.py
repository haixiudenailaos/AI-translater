"""Read verified saved rows for a non-active series volume without opening a writer."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from typing import Any

from ..infrastructure.book_runtime_store import RUNTIME_SCHEMA_VERSION
from .book_format_migration import BookFormatMigration
from .book_registry import BookRegistry


def saved_series_rows(registry: BookRegistry, book_id: str) -> list[dict[str, Any]]:
    context = registry.book(book_id)
    if not context or context.book_id != book_id:
        raise ValueError("未登记的书籍")
    state = context.state_store().load()
    if not state or state.book_id != book_id or state.pending_save_token:
        raise ValueError("书籍正在保存或身份不匹配")
    reader = BookFormatMigration(context)
    sources = reader.read_source_lines()
    targets = reader.read_body_lines()
    if sources is None or targets is None:
        raise ValueError("无法读取原文或译文")
    result: list[dict[str, Any]] = []
    uri = context.runtime_db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        identity = db.execute("SELECT value FROM runtime_meta WHERE key='database_uuid'").fetchone()
        if (
            not identity
            or identity[0] != state.database_uuid
            or db.execute("PRAGMA user_version").fetchone()[0] > RUNTIME_SCHEMA_VERSION
        ):
            raise ValueError("正文数据库身份或版本不符")
        for row in db.execute("SELECT * FROM document_rows ORDER BY row_index"):
            index = len(result)
            if index != row["row_index"]:
                raise ValueError("行索引不连续")
            source = sources[index] if index < len(sources) else ""
            target = targets[index] if index < len(targets) else ""
            if any(
                hashlib.sha256(text.encode()).hexdigest() != row[key]
                for key, text in (("source_sha", source), ("target_sha", target))
            ):
                raise ValueError("原文或译文已发生变化")
            result.append(
                dict(
                    index=index,
                    row_id=row["row_id"],
                    source=source,
                    target=target,
                    language=row["language"],
                    manually_edited=bool(row["manual"]),
                )
            )
    if (
        len(result) != state.row_count
        or max(len(sources), len(targets)) > len(result)
        or context.state_store().load() != state
    ):
        raise ValueError("正文快照已过期")
    return result
