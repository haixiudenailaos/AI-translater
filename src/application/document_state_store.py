#!/usr/bin/env python3
"""小型文档清单：``document_state.json``（总体方案 §4.4）。

清单是**保存凭证**，不是第二份逐行元数据权威。它固定不超过 64 KiB，只保存：

* ``book_id`` / ``database_uuid``：身份与运行数据库绑定；
* 最低读取能力、备用保存代与分块摘要根；
* 上次完成的 ``save_token`` 与跨文件中断用的 ``pending_save_token``。

逐行语言、双摘要、消费索引全部在 ``book_runtime.sqlite3``。清单位于书籍
目录；EPUB 书籍位于映射目录。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import ContextManager, cast

from ..infrastructure.atomic_file import write_json_atomic

logger = logging.getLogger(__name__)

STATE_FILENAME = "document_state.json"
MANIFEST_SCHEMA_VERSION = 1
MIN_READER_VERSION = 1
#: 清单硬上限；超过时拒绝发布，而不是静默写入巨型数组。
MAX_MANIFEST_BYTES = 64 * 1024


def _read_text_retry(path: Path) -> str:
    """Read text, retrying the transient Windows sharing error of atomic replace."""
    for attempt in range(4):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.02 * (attempt + 1))
    raise AssertionError("unreachable")


class UnsupportedDocumentStateVersion(ValueError):
    """清单版本比本程序新：保持只读，不按损坏处理。"""


class ManifestTooLargeError(ValueError):
    """清单超过 64 KiB；调用方必须分块或缩减，不能写入磁盘。"""


@dataclass(frozen=True, slots=True)
class DocumentStateManifest:
    book_id: str
    database_uuid: str
    schema_version: int = MANIFEST_SCHEMA_VERSION
    min_reader_version: int = MIN_READER_VERSION
    save_token: str = ""
    generation: int = 0
    digest_root: str = ""
    pending_save_token: str = ""
    row_count: int = 0
    chunk_count: int = 0
    updated_at: str = ""
    upgrade_id: str = ""
    published_format: str = ""
    published_schema: int = 0
    published_digest: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "book_id": self.book_id,
            "database_uuid": self.database_uuid,
            "min_reader_version": self.min_reader_version,
            "save_token": self.save_token,
            "generation": self.generation,
            "digest_root": self.digest_root,
            "pending_save_token": self.pending_save_token,
            "row_count": self.row_count,
            "chunk_count": self.chunk_count,
            "updated_at": self.updated_at,
            "upgrade_id": self.upgrade_id,
            "published_format": self.published_format,
            "published_schema": self.published_schema,
            "published_digest": self.published_digest,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> DocumentStateManifest:
        raw_version = data.get("schema_version", MANIFEST_SCHEMA_VERSION)
        if isinstance(raw_version, bool) or not isinstance(raw_version, int | float):
            raise ValueError(f"清单 schema_version 无效：{raw_version!r}")
        version = int(raw_version)
        if version > MANIFEST_SCHEMA_VERSION:
            raise UnsupportedDocumentStateVersion(
                f"清单版本 {version} 高于本程序支持的 {MANIFEST_SCHEMA_VERSION}"
            )
        minimum = _as_int(data.get("min_reader_version"), MIN_READER_VERSION)
        if minimum > MIN_READER_VERSION:
            raise UnsupportedDocumentStateVersion(
                f"清单需要读取能力 {minimum}，当前仅支持 {MIN_READER_VERSION}"
            )
        book_id = data.get("book_id", "")
        database_uuid = data.get("database_uuid", "")
        if not isinstance(book_id, str) or not book_id:
            raise ValueError("清单缺少有效 book_id")
        if not isinstance(database_uuid, str) or not database_uuid:
            raise ValueError("清单缺少有效 database_uuid")
        return cls(
            book_id=book_id,
            database_uuid=database_uuid,
            schema_version=version,
            min_reader_version=_as_int(data.get("min_reader_version"), MIN_READER_VERSION),
            save_token=_as_str(data.get("save_token")),
            generation=_as_int(data.get("generation")),
            digest_root=_as_str(data.get("digest_root")),
            pending_save_token=_as_str(data.get("pending_save_token")),
            row_count=_as_int(data.get("row_count")),
            chunk_count=_as_int(data.get("chunk_count")),
            updated_at=_as_str(data.get("updated_at")),
            upgrade_id=_as_str(data.get("upgrade_id")),
            published_format=_as_str(data.get("published_format")),
            published_schema=_as_int(data.get("published_schema")),
            published_digest=_as_str(data.get("published_digest")),
        )

    @property
    def size_bytes(self) -> int:
        return len(json.dumps(self.to_dict(), ensure_ascii=False).encode("utf-8"))


def _as_str(value: object, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError("清单字段必须是字符串")
    return value


def _as_int(value: object, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("清单字段必须是整数")
    return int(value)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DocumentStateStore:
    """读写一个小型清单，并保留“准备/完成”两阶段凭证。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.corrupt_error = ""
        self.unsupported_error = ""

    @classmethod
    def for_directory(cls, directory: Path | str) -> DocumentStateStore:
        return cls(Path(directory) / STATE_FILENAME)

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> DocumentStateManifest | None:
        self.corrupt_error = ""
        self.unsupported_error = ""
        if not self.path.exists():
            return None
        try:
            # 原子替换期间 Windows 读者可能短暂拿到 PermissionError；
            # 与写入方的重试对称，避免把瞬态占用误判为清单损坏。
            raw: object = json.loads(_read_text_retry(self.path))
            if not isinstance(raw, dict):
                raise ValueError("清单顶层结构无效")
            return DocumentStateManifest.from_dict(cast(dict[str, object], raw))
        except UnsupportedDocumentStateVersion as exc:
            self.unsupported_error = str(exc)
            logger.error("文档清单版本过新，保持只读: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001
            self.corrupt_error = str(exc)
            logger.error("文档清单损坏，已保留原文件: %s", exc)
            return None

    def publish_manifest(self, manifest: DocumentStateManifest) -> DocumentStateManifest:
        """发布完成清单；超过 64 KiB 直接拒绝。

        调用方若需要“读取-比较-写回”的原子性（例如保存准备与格式发布
        同时更新本清单），应在 :meth:`lock` 内完成整个读改写；只写一次的
        调用由本方法自身加锁，避免与同进程其他发布者交错。
        """
        from .format_receipts import read_publication

        with self.lock():
            receipt = read_publication(self.path.parent)
            if receipt:
                manifest = replace(manifest, **receipt)
            manifest = replace(manifest, updated_at=manifest.updated_at or _utc_now())
            if manifest.size_bytes > MAX_MANIFEST_BYTES:
                raise ManifestTooLargeError(
                    f"document_state.json 超过 {MAX_MANIFEST_BYTES} 字节上限，拒绝写入"
                )
            write_json_atomic(self.path, manifest.to_dict())
        self.corrupt_error = ""
        self.unsupported_error = ""
        return manifest

    def lock(self) -> ContextManager[bool]:
        """同一清单的进程内读改写锁；可重入，供跨模块组合事务使用。"""
        from .glossary_activity import book_lock

        return book_lock(self.path)

    def mark_pending(self, manifest: DocumentStateManifest, token: str) -> DocumentStateManifest:
        """正文写入前登记 pending 凭证，作为跨文件中断依据。"""
        return self.publish_manifest(replace(manifest, pending_save_token=token))

    def complete(
        self,
        manifest: DocumentStateManifest,
        *,
        save_token: str,
        generation: int,
        digest_root: str,
        row_count: int = 0,
        chunk_count: int = 0,
    ) -> DocumentStateManifest:
        """数据库事务成功后发布完成凭证并清除 pending。"""
        return self.publish_manifest(
            replace(
                manifest,
                save_token=save_token,
                generation=generation,
                digest_root=digest_root,
                pending_save_token="",
                row_count=row_count,
                chunk_count=chunk_count,
                updated_at=_utc_now(),
            )
        )


__all__ = [
    "MANIFEST_SCHEMA_VERSION",
    "MAX_MANIFEST_BYTES",
    "MIN_READER_VERSION",
    "STATE_FILENAME",
    "DocumentStateManifest",
    "DocumentStateStore",
    "ManifestTooLargeError",
    "UnsupportedDocumentStateVersion",
]
