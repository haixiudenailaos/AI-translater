#!/usr/bin/env python3
"""稳定书籍身份与目录登记（总体方案 §4.1）。

* ``book_id`` 是首次成功导入时生成的 32 位小写十六进制 UUID，不来自路径或
  内容摘要；``DocumentSession.session_id`` 仍每次打开生成，``project_id``
  仍是项目仓库标识，三者不可互换。
* ``registry.json`` 只保存路径别名、最近书籍与 ``book_id → 目录``；它不保存
  模式/规则/待办（那些在本书 ``book_glossary.json``）。
* EPUB 沿用映射目录中的既有术语文件；TXT/剪贴板使用 ``books/<book_id>/``，
  不搬迁现有平铺项目。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import uuid
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from ..domain.book_glossary import BookGlossaryDocument
from ..infrastructure.atomic_file import write_json_atomic
from ..infrastructure.book_runtime_store import (
    RUNTIME_DB_FILENAME,
    BookRuntimeStore,
    UnsupportedRuntimeVersion,
)
from ..infrastructure.term_snapshot_codec import CanonicalRuleEncoder
from .book_glossary_store import (
    GLOSSARY_FILENAME,
    BookGlossaryStore,
)
from .document_state_store import (
    STATE_FILENAME,
    DocumentStateManifest,
    DocumentStateStore,
    UnsupportedDocumentStateVersion,
)

logger = logging.getLogger(__name__)

REGISTRY_FILENAME = "registry.json"
REGISTRY_SCHEMA_VERSION = 1
# Discovery hint only: authoritative records are always re-read under the registry lock.
_REGISTRY_LOCATIONS: dict[Path, Path] = {}
BOOKS_DIR_NAME = "books"
BACKUPS_DIR_NAME = "format_backups"
HISTORY_DIR_NAME = "sync_history"
CLIPBOARD_SOURCE_NAME = "clipboard_source.txt"
CLIPBOARD_TARGET_NAME = "clipboard_target.txt"

KIND_TXT = "txt"
KIND_EPUB = "epub"
KIND_CLIPBOARD = "clipboard"


class BookRegistryError(RuntimeError):
    """登记索引损坏或写入失败。"""


class BookRecoveryRequired(BookRegistryError):
    """A verified registry location can be opened for recovery only."""

    def __init__(self, context: BookContext, reason: str) -> None:
        super().__init__(reason)
        self.context = context


class BookIdentityConflict(RuntimeError):
    """同一 book_id 出现在第二个可写位置，或登记路径冲突。"""

    def __init__(self, book_id: str, registered: str, found: str, kind: str) -> None:
        self.book_id = book_id
        self.registered = registered
        self.found = found
        self.kind = kind
        super().__init__(
            f"书籍 {book_id} 已登记在 {registered}，又在 {found} 发现同一身份；"
            "请选择“作为新书副本导入”或取消。"
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _backup_runtime_db_consistent(source: Path, destination: Path) -> None:
    """Consistently copy a live SQLite database, including committed WAL frames.

    A plain file copy/move of only the main database can lose transactions that
    still live in ``-wal``; the spec forbids such copies (§4.1/§4.4).
    """
    import sqlite3

    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with (
            closing(sqlite3.connect(str(source))) as source_db,
            closing(sqlite3.connect(str(destination))) as target,
        ):
            source_db.backup(target)
    except sqlite3.DatabaseError:
        # Not a readable SQLite file: keep the bytes for manual inspection.
        logger.warning("运行库无法在线备份，按文件复制：%s", source)
        shutil.copyfile(source, destination)


@dataclass(frozen=True, slots=True)
class BookContext:
    """一本书的稳定身份与路径；是文件的只读视图，不是第二份持久化状态。"""

    book_id: str
    kind: str
    directory: Path
    glossary_path: Path
    state_path: Path
    runtime_db_path: Path
    backups_dir: Path
    history_dir: Path
    source_path: Path | None = None
    target_path: Path | None = None
    mapping_dir: Path | None = None
    project_id: str = ""
    created_at: str = ""
    last_opened_at: str = ""
    newly_created: bool = False
    _glossary: BookGlossaryStore = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # Share the validated parse across the controller and the check for
        # this book only. dataclasses.replace creates a fresh store on rebinding.
        store = (
            BookGlossaryStore.for_directory(self.glossary_path.parent)
            if self.glossary_path.name == GLOSSARY_FILENAME
            else BookGlossaryStore(self.glossary_path)
        )
        object.__setattr__(self, "_glossary", store)

    def glossary_store(self) -> BookGlossaryStore:
        return self._glossary

    def state_store(self) -> DocumentStateStore:
        return DocumentStateStore(self.state_path)

    def runtime_store(self) -> BookRuntimeStore:
        return BookRuntimeStore(self.runtime_db_path)

    def write_resources(self, *, write_source: bool = False) -> list[Path]:
        from .book_write_lease import book_write_resources

        return book_write_resources(self, write_source=write_source)

    def with_target(self, target_path: Path | None) -> BookContext:
        return replace(self, target_path=Path(target_path) if target_path else None)

    def with_source(self, source_path: Path | None) -> BookContext:
        return replace(self, source_path=Path(source_path) if source_path else None)


class BookRegistry:
    """``books/registry.json`` 的读写与身份解析。"""

    def __init__(self, books_dir: Path | str, *, projects_dir: Path | None = None) -> None:
        self.books_dir = Path(books_dir)
        self.projects_dir = projects_dir or self.books_dir.parent / "projects"
        self.registry_path = self.books_dir / REGISTRY_FILENAME
        self.corrupt_error = ""

    # ── 加载/保存 ───────────────────────────────

    def _empty_data(self) -> dict[str, object]:
        return {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "books": {},
            "source_aliases": {},
            "target_aliases": {},
            "project_aliases": {},
            "recent": [],
        }

    def _load_data(self) -> dict[str, object]:
        self.corrupt_error = ""
        if not self.registry_path.exists():
            return self._empty_data()
        try:
            raw: object = json.loads(self.registry_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("registry 顶层结构无效")
            data = cast(dict[str, object], raw)
            version = data.get("schema_version", REGISTRY_SCHEMA_VERSION)
            if isinstance(version, bool) or not isinstance(version, int):
                raise ValueError("registry schema_version 无效")
            if version > REGISTRY_SCHEMA_VERSION:
                raise ValueError(f"registry 版本 {version} 高于本程序支持")
            for key in ("books", "source_aliases", "target_aliases", "project_aliases", "recent"):
                data.setdefault(key, [] if key == "recent" else {})
            if not isinstance(data["books"], dict) or not isinstance(data["recent"], list):
                raise ValueError("registry 结构无效")
            return data
        except Exception as exc:  # noqa: BLE001
            self.corrupt_error = str(exc)
            logger.error("书籍登记索引损坏，已保留原文件: %s", exc)
            raise BookRegistryError(
                "书籍登记索引损坏，已阻止自动关联；请从备份恢复 registry.json"
            ) from exc

    def _save_data(self, data: dict[str, object]) -> None:
        from .glossary_activity import book_lock

        with book_lock(self.registry_path):
            write_json_atomic(self.registry_path, data)

    # ── 路径编码 ───────────────────────────────

    def _encode_path(self, path: Path | None) -> str:
        if path is None:
            return ""
        resolved = Path(path).resolve()
        try:
            return resolved.relative_to(self.books_dir.resolve()).as_posix()
        except ValueError:
            return str(resolved)

    def _decode_path(self, value: object) -> Path | None:
        if not isinstance(value, str) or not value:
            return None
        candidate = Path(value)
        if not candidate.is_absolute():
            return (self.books_dir / candidate).resolve()
        return candidate

    @staticmethod
    def _norm_alias(path: Path | str) -> str:
        return os.path.normcase(str(Path(path).expanduser().resolve()))

    # ── 查询 ────────────────────────────────────

    def _context_from_record(self, record: Mapping[str, object]) -> BookContext | None:
        book_id = record.get("book_id")
        if not isinstance(book_id, str) or not book_id:
            return None
        directory = self._decode_path(record.get("directory"))
        glossary = self._decode_path(record.get("glossary_path"))
        state = self._decode_path(record.get("state_path"))
        runtime = self._decode_path(record.get("runtime_db_path"))
        if directory is None and glossary is not None:
            directory = glossary.parent
        if directory is None or glossary is None or state is None or runtime is None:
            return None
        _REGISTRY_LOCATIONS[directory.resolve()] = self.registry_path
        return BookContext(
            book_id=book_id,
            kind=str(record.get("kind", KIND_TXT)),
            directory=directory,
            glossary_path=glossary,
            state_path=state,
            runtime_db_path=runtime,
            backups_dir=self._decode_path(record.get("backups_dir"))
            or directory / BACKUPS_DIR_NAME,
            history_dir=self._decode_path(record.get("history_dir"))
            or directory / HISTORY_DIR_NAME,
            source_path=self._decode_path(record.get("source_path")),
            target_path=self._decode_path(record.get("target_path")),
            mapping_dir=self._decode_path(record.get("mapping_dir")),
            project_id=str(record.get("project_id", "")),
            created_at=str(record.get("created_at", "")),
            last_opened_at=str(record.get("last_opened_at", "")),
        )

    def book(self, book_id: str) -> BookContext | None:
        data = self._load_data()
        books = cast(dict[str, object], data["books"])
        record = books.get(book_id)
        if not isinstance(record, Mapping):
            return None
        return self._context_from_record(cast(Mapping[str, object], record))

    def find_by_source(self, source_path: Path | str) -> BookContext | None:
        data = self._load_data()
        aliases = cast(dict[str, object], data["source_aliases"])
        book_id = aliases.get(self._norm_alias(source_path))
        return self.book(str(book_id)) if isinstance(book_id, str) else None

    def find_by_target(self, target_path: Path | str) -> BookContext | None:
        data = self._load_data()
        aliases = cast(dict[str, object], data["target_aliases"])
        book_id = aliases.get(self._norm_alias(target_path))
        return self.book(str(book_id)) if isinstance(book_id, str) else None

    def find_by_project(self, project_id: str) -> BookContext | None:
        data = self._load_data()
        aliases = cast(dict[str, object], data["project_aliases"])
        book_id = aliases.get(project_id)
        return self.book(str(book_id)) if isinstance(book_id, str) else None

    def recent_books(self, limit: int = 10) -> list[BookContext]:
        data = self._load_data()
        recent = cast(list[object], data["recent"])
        result: list[BookContext] = []
        for item in recent[: max(0, limit)]:
            if isinstance(item, str):
                context = self.book(item)
                if context is not None:
                    result.append(context)
        return result

    # ── 登记 ────────────────────────────────────

    def register(self, context: BookContext, *, touch: bool = True) -> BookContext:
        _REGISTRY_LOCATIONS[context.directory.resolve()] = self.registry_path
        with BookGlossaryStore(self.registry_path).publication_lock():
            data = self._load_data()
            books = cast(dict[str, object], data["books"])
            record = self._record_for(context, touch=touch)
            from .format_receipts import read_publication

            record.update(read_publication(context.directory))
            previous = books.get(context.book_id, {})
            if isinstance(previous, dict):
                record = {**cast(dict[str, object], previous), **record}
            books[context.book_id] = record
            source_aliases = cast(dict[str, object], data["source_aliases"])
            if context.source_path is not None:
                source_aliases[self._norm_alias(context.source_path)] = context.book_id
            target_aliases = cast(dict[str, object], data["target_aliases"])
            if context.target_path is not None:
                alias = self._norm_alias(context.target_path)
                previous_owner = target_aliases.get(alias)
                if isinstance(previous_owner, str) and previous_owner != context.book_id:
                    # 译文别名只用于显式恢复；被另一本书占用时必须可见，不能静默改记。
                    logger.warning(
                        "译文路径别名改记：%s 由书籍 %s 改为 %s",
                        context.target_path,
                        previous_owner,
                        context.book_id,
                    )
                target_aliases[alias] = context.book_id
            if context.project_id:
                cast(dict[str, object], data["project_aliases"])[context.project_id] = (
                    context.book_id
                )
            recent = [
                item for item in cast(list[object], data["recent"]) if item != context.book_id
            ]
            recent.insert(0, context.book_id)
            data["recent"] = recent[:50]
            self._save_data(data)
            return replace(context, last_opened_at=str(record.get("last_opened_at", "")))

    @staticmethod
    def registry_for_directory(directory: Path) -> Path | None:
        return _REGISTRY_LOCATIONS.get(directory.resolve())

    def record_format_publication(self, book_id: str, receipt: Mapping[str, object]) -> None:
        with BookGlossaryStore(self.registry_path).publication_lock():
            data = self._load_data()
            books = cast(dict[str, object], data["books"])
            record = books.get(book_id)
            if not isinstance(record, dict):
                return
            books[book_id] = {**cast(dict[str, object], record), **receipt}
            self._save_data(data)

    def associate_target(self, book_id: str, target_path: Path) -> BookContext:
        """仅新增该 ID 的译名路径别名；失败不更新任何登记。"""
        with BookGlossaryStore(self.registry_path).publication_lock():
            context = self.book(book_id)
            if context is None:
                raise BookRegistryError(f"未登记的书籍：{book_id}")
            updated = context.with_target(target_path)
            self.register(updated, touch=False)
            return updated

    def associate_source(self, book_id: str, source_path: Path) -> BookContext:
        with BookGlossaryStore(self.registry_path).publication_lock():
            context = self.book(book_id)
            if context is None:
                raise BookRegistryError(f"未登记的书籍：{book_id}")
            updated = context.with_source(source_path)
            self.register(updated, touch=False)
            return updated

    def associate_project(self, project_id: str, book_id: str) -> None:
        with BookGlossaryStore(self.registry_path).publication_lock():
            data = self._load_data()
            cast(dict[str, object], data["project_aliases"])[project_id] = book_id
            self._save_data(data)

    def _record_for(self, context: BookContext, *, touch: bool) -> dict[str, object]:
        return {
            "book_id": context.book_id,
            "kind": context.kind,
            "directory": self._encode_path(context.directory),
            "glossary_path": self._encode_path(context.glossary_path),
            "state_path": self._encode_path(context.state_path),
            "runtime_db_path": self._encode_path(context.runtime_db_path),
            "backups_dir": self._encode_path(context.backups_dir),
            "history_dir": self._encode_path(context.history_dir),
            "source_path": self._encode_path(context.source_path),
            "target_path": self._encode_path(context.target_path),
            "mapping_dir": self._encode_path(context.mapping_dir),
            "project_id": context.project_id,
            "created_at": context.created_at or _utc_now(),
            "last_opened_at": _utc_now() if touch else context.last_opened_at,
            "source_fingerprint": self.source_fingerprint(context.source_path),
        }

    # ── 解析/创建 ───────────────────────────────

    def resolve_or_create(
        self,
        kind: str,
        *,
        source_path: Path | None = None,
        target_path: Path | None = None,
        mapping_dir: Path | None = None,
        project_id: str = "",
        conflict_policy: str = "ask",
        clipboard_source: str | None = None,
        clipboard_target: str | None = None,
    ) -> BookContext:
        """按 §4.1 的身份规则返回固定上下文。

        ``conflict_policy``：``ask``（默认，冲突抛错让 UI 询问）、``fork``
        （显式“作为新书副本导入”，分配新 ID）、``associate``（移动/关联已有
        书籍，仅当旧路径已不存在）。
        """
        if kind == KIND_EPUB:
            return self._resolve_epub(
                mapping_dir=mapping_dir,
                source_path=source_path,
                target_path=target_path,
                project_id=project_id,
                conflict_policy=conflict_policy,
            )
        if kind == KIND_CLIPBOARD:
            return self._create_clipboard(
                clipboard_source=clipboard_source or "", clipboard_target=clipboard_target or ""
            )
        existing = self.find_by_source(source_path) if source_path is not None else None
        if existing is not None and conflict_policy != "new":
            return self.register(existing) if conflict_policy == "reuse" else existing
        if project_id and conflict_policy != "new":
            by_project = self.find_by_project(project_id)
            if by_project is not None:
                return by_project
        return self._create_directory_book(
            KIND_TXT, source_path=source_path, target_path=target_path, project_id=project_id
        )

    def _resolve_epub(
        self,
        *,
        mapping_dir: Path | None,
        source_path: Path | None,
        target_path: Path | None,
        project_id: str,
        conflict_policy: str,
    ) -> BookContext:
        if mapping_dir is None:
            raise BookRegistryError("EPUB 书籍必须提供映射目录")
        mapping_dir = Path(mapping_dir).resolve()
        glossary_path = mapping_dir / GLOSSARY_FILENAME
        book_id = ""
        if glossary_path.exists():
            store = BookGlossaryStore.for_directory(mapping_dir)
            document = store.load()
            if document is None:
                if store.unsupported_error:
                    raise BookRegistryError(
                        f"映射目录术语表版本过新，只能只读：{store.unsupported_error}"
                    )
                if store.corrupt_error:
                    reason = f"映射目录术语表损坏：{store.corrupt_error}"
                    self._require_epub_recovery(mapping_dir, reason)
                    raise BookRegistryError(reason)
            else:
                book_id = document.book_id
        if not book_id:
            self._require_epub_recovery(
                mapping_dir, "本书词表缺失或格式回落，请恢复备份或导入外部修改。"
            )
            return self._create_epub(
                mapping_dir=mapping_dir,
                source_path=source_path,
                target_path=target_path,
                project_id=project_id,
            )
        self._require_epub_recovery(mapping_dir, "词表与登记的书籍身份冲突。", unless_id=book_id)
        existing = self.book(book_id)
        if existing is not None and existing.mapping_dir is not None:
            same = existing.mapping_dir.resolve() == mapping_dir
            if not same:
                if conflict_policy == "fork":
                    return self._create_epub(
                        mapping_dir=mapping_dir,
                        source_path=source_path,
                        target_path=target_path,
                        project_id=project_id,
                    )
                if conflict_policy == "associate":
                    if existing.glossary_path.exists():
                        raise BookIdentityConflict(
                            book_id, str(existing.mapping_dir), str(mapping_dir), KIND_EPUB
                        )
                    updated = replace(
                        existing,
                        directory=mapping_dir,
                        glossary_path=glossary_path,
                        state_path=mapping_dir / STATE_FILENAME,
                        runtime_db_path=mapping_dir / RUNTIME_DB_FILENAME,
                        backups_dir=mapping_dir / BACKUPS_DIR_NAME,
                        history_dir=mapping_dir / HISTORY_DIR_NAME,
                        mapping_dir=mapping_dir,
                        source_path=source_path or existing.source_path,
                        target_path=target_path or existing.target_path,
                    )
                    if not updated.runtime_db_path.exists() or not updated.state_path.exists():
                        self._initialize_book_files(updated)
                    return self._validate_and_register(updated)
                raise BookIdentityConflict(
                    book_id, str(existing.mapping_dir), str(mapping_dir), KIND_EPUB
                )
        if existing is None:
            # 目录带 ID 但登记缺失：核验清单/数据库后补登记，不分配第二 ID。
            return self._register_existing_epub(
                book_id=book_id,
                mapping_dir=mapping_dir,
                source_path=source_path,
                target_path=target_path,
                project_id=project_id,
            )
        updated = replace(
            existing,
            source_path=source_path or existing.source_path,
            target_path=target_path or existing.target_path,
        )
        try:
            return self._validate_and_register(updated)
        except UnsupportedRuntimeVersion:
            raise
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            self._require_epub_recovery(mapping_dir, str(exc))
            raise

    def _require_epub_recovery(
        self, mapping_dir: Path, reason: str, *, unless_id: str = ""
    ) -> None:
        records = cast(Mapping[str, object], self._load_data()["books"])
        matches = [
            context
            for record in records.values()
            if isinstance(record, Mapping)
            and (context := self._context_from_record(cast(Mapping[str, object], record)))
            is not None
            and context.kind == KIND_EPUB
            and context.directory == context.mapping_dir == mapping_dir
        ]
        if len(matches) > 1:
            raise BookRegistryError("多个书籍登记指向同一 EPUB 映射目录，请先核对身份。")
        if matches and matches[0].book_id != unless_id:
            raise BookRecoveryRequired(matches[0], reason)

    def _base_paths(self, directory: Path) -> dict[str, Path]:
        return {
            "glossary_path": directory / GLOSSARY_FILENAME,
            "state_path": directory / STATE_FILENAME,
            "runtime_db_path": directory / RUNTIME_DB_FILENAME,
            "backups_dir": directory / BACKUPS_DIR_NAME,
            "history_dir": directory / HISTORY_DIR_NAME,
        }

    def _create_epub(
        self,
        *,
        mapping_dir: Path,
        source_path: Path | None,
        target_path: Path | None,
        project_id: str,
    ) -> BookContext:
        book_id = uuid.uuid4().hex
        directory = Path(mapping_dir)
        paths = self._base_paths(directory)
        context = BookContext(
            book_id=book_id,
            kind=KIND_EPUB,
            directory=directory,
            glossary_path=paths["glossary_path"],
            state_path=paths["state_path"],
            runtime_db_path=paths["runtime_db_path"],
            backups_dir=paths["backups_dir"],
            history_dir=paths["history_dir"],
            source_path=source_path,
            target_path=target_path,
            mapping_dir=directory,
            project_id=project_id,
            created_at=_utc_now(),
            newly_created=True,
        )
        if context.glossary_path.exists():
            store = context.glossary_store()
            document = store.load()
            if document is None:
                raise BookRegistryError(
                    f"映射目录术语表不可读：{store.unsupported_error or store.corrupt_error}"
                )
            if document.book_id:
                self._fork_epub_identity(context, document)
            else:
                self._upgrade_epub_identity(context)
        self._initialize_book_files(context)
        return self._validate_and_register(context)

    def _fork_epub_identity(self, context: BookContext, document: BookGlossaryDocument) -> None:
        """复制目录分叉为新书：保留正式规则，清空模式/待办/费用与旧行身份。"""
        store = context.glossary_store()
        backup_dir = context.backups_dir / f"copy_{uuid.uuid4().hex[:8]}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(context.glossary_path, backup_dir / GLOSSARY_FILENAME)
        # A copied book owns no executable history from the original identity.
        if context.history_dir.exists():
            shutil.move(str(context.history_dir), str(backup_dir / HISTORY_DIR_NAME))
        for name in (STATE_FILENAME, RUNTIME_DB_FILENAME):
            source = context.directory / name
            if source.exists():
                if name == RUNTIME_DB_FILENAME:
                    # §4.1/§4.4：一致性备份包含 WAL 中已提交的数据，绝不丢帧。
                    _backup_runtime_db_consistent(source, backup_dir / name)
                    source.unlink()
                else:
                    shutil.move(str(source), str(backup_dir / name))
            for suffix in ("-wal", "-shm"):
                sidecar = context.directory / f"{name}{suffix}"
                if sidecar.exists():
                    sidecar.unlink()
        from ..domain.book_consistency import ConsistencyState

        store.save(
            BookGlossaryDocument(
                book_id=context.book_id,
                revision=document.revision,
                entities=document.entities,
                consistency=ConsistencyState(),
                migration_warnings=(
                    "已作为新书副本导入：保留正式规则，清空原书模式/待办/费用与行身份。",
                    *document.migration_warnings,
                ),
            )
        )

    def _upgrade_epub_identity(self, context: BookContext) -> None:
        """旧映射目录术语表没有 book_id：先备份，再补 ID，保留全部规则。"""
        legacy = BookGlossaryStore.for_directory(context.directory)
        document = legacy.load()
        if document is None:
            if legacy.unsupported_error:
                raise BookRegistryError(f"旧术语表版本过新，只能只读：{legacy.unsupported_error}")
            raise BookRegistryError(f"旧术语表损坏，不能补 ID：{legacy.corrupt_error}")
        if document.book_id:
            return
        from .format_receipts import prepare_upgrade, record_publication

        upgrade_id = prepare_upgrade(
            context.directory,
            {
                GLOSSARY_FILENAME: context.glossary_path,
                legacy.previous_path.name: legacy.previous_path,
            },
            book_id=context.book_id,
            label="identity",
        )
        legacy.save(
            BookGlossaryDocument(
                book_id=context.book_id,
                revision=document.revision,
                entities=document.entities,
                consistency=document.consistency,
                migration_warnings=(
                    "已为既有 EPUB 映射目录补充 book_id；旧术语表已备份到 format_backups。",
                    *document.migration_warnings,
                ),
            )
        )

        record_publication(context.directory, upgrade_id, context.glossary_path, 2)

    def _build_directory_context(
        self,
        kind: str,
        *,
        source_path: Path | None,
        target_path: Path | None,
        project_id: str = "",
    ) -> BookContext:
        book_id = uuid.uuid4().hex
        directory = self.books_dir / book_id
        paths = self._base_paths(directory)
        return BookContext(
            book_id=book_id,
            kind=kind,
            directory=directory,
            glossary_path=paths["glossary_path"],
            state_path=paths["state_path"],
            runtime_db_path=paths["runtime_db_path"],
            backups_dir=paths["backups_dir"],
            history_dir=paths["history_dir"],
            source_path=source_path,
            target_path=target_path,
            mapping_dir=None,
            project_id=project_id,
            created_at=_utc_now(),
            newly_created=True,
        )

    @staticmethod
    def source_fingerprint(path: Path | None) -> str:
        if path is None or not path.is_file():
            return ""
        from ..infrastructure.project_repository import compute_file_fingerprint

        return compute_file_fingerprint(path)

    def source_changed(self, source_path: Path) -> bool:
        context = self.find_by_source(source_path)
        if context is None:
            return False
        record = cast(dict[str, object], self._load_data()["books"]).get(context.book_id)
        before = (
            str(cast(Mapping[str, object], record).get("source_fingerprint", ""))
            if isinstance(record, dict)
            else ""
        )
        return bool(before and before != self.source_fingerprint(source_path))

    @contextmanager
    def _directory_import(
        self,
        kind: str,
        *,
        source_path: Path | None = None,
        target_path: Path | None = None,
        project_id: str = "",
        key_extra: str = "",
    ) -> Generator[BookContext]:
        # A durable intent exists BEFORE allocating book files. Failed registry
        # publication resumes this exact ID, even after restarting the process.
        key = hashlib.sha256(
            json.dumps(
                [
                    kind,
                    self._norm_alias(source_path) if source_path else "",
                    project_id,
                    key_extra,
                ]
            ).encode()
        ).hexdigest()
        intent = self.books_dir / ".imports" / (key + ".json")
        with BookGlossaryStore(intent).publication_lock():
            if intent.exists():
                context = self._context_from_record(json.loads(intent.read_text(encoding="utf-8")))
                if context is None:
                    raise BookRegistryError("导入准备记录损坏，保留目录等待恢复")
                context = replace(context, newly_created=True)
            else:
                context = self._build_directory_context(
                    kind, source_path=source_path, target_path=target_path, project_id=project_id
                )
                write_json_atomic(intent, self._record_for(context, touch=False))
            yield context
            intent.unlink(missing_ok=True)

    def _create_directory_book(
        self,
        kind: str,
        *,
        source_path: Path | None,
        target_path: Path | None,
        project_id: str = "",
    ) -> BookContext:
        with self._directory_import(
            kind, source_path=source_path, target_path=target_path, project_id=project_id
        ) as context:
            self._initialize_book_files(context)
            return self._validate_and_register(context)

    def _create_clipboard(self, *, clipboard_source: str, clipboard_target: str) -> BookContext:
        from ..infrastructure.atomic_file import write_text_atomic

        with self._directory_import(
            KIND_CLIPBOARD, key_extra=json.dumps([clipboard_source, clipboard_target])
        ) as context:
            self._initialize_book_files(context)
            write_text_atomic(context.directory / CLIPBOARD_SOURCE_NAME, clipboard_source)
            write_text_atomic(context.directory / CLIPBOARD_TARGET_NAME, clipboard_target)
            return self._validate_and_register(context)

    def _register_existing_epub(
        self,
        *,
        book_id: str,
        mapping_dir: Path,
        source_path: Path | None,
        target_path: Path | None,
        project_id: str,
    ) -> BookContext:
        paths = self._base_paths(mapping_dir)
        context = BookContext(
            book_id=book_id,
            kind=KIND_EPUB,
            directory=mapping_dir,
            glossary_path=paths["glossary_path"],
            state_path=paths["state_path"],
            runtime_db_path=paths["runtime_db_path"],
            backups_dir=paths["backups_dir"],
            history_dir=paths["history_dir"],
            source_path=source_path,
            target_path=target_path,
            mapping_dir=mapping_dir,
            project_id=project_id,
            created_at=_utc_now(),
        )
        if not context.runtime_db_path.exists() or not context.state_path.exists():
            self._initialize_book_files(context)
        return self._validate_and_register(context)

    def _initialize_book_files(self, context: BookContext) -> None:
        """按顺序创建术语表 → 运行库 → 清单；失败保留目录供续做。"""
        context.directory.mkdir(parents=True, exist_ok=True)
        if context.state_path.exists() and not context.runtime_db_path.exists():
            # Keep the stable context available to the recovery UI. The save
            # coordinator diagnoses the missing DB without creating a substitute.
            return
        store = context.glossary_store()
        if not store.exists():
            store.save(BookGlossaryDocument(book_id=context.book_id))
        runtime = BookRuntimeStore(context.runtime_db_path)
        try:
            database_uuid = runtime.database_uuid()
            encoder = CanonicalRuleEncoder()
            encoded = encoder.encode(())
            # 新书基线不写入任何 JSON 引用，无需准备凭证固定。
            runtime.import_encoded_snapshot(encoded, pin=False)
        finally:
            runtime.close()
        state_store = context.state_store()
        if not state_store.exists():
            state_store.publish_manifest(
                DocumentStateManifest(
                    book_id=context.book_id,
                    database_uuid=database_uuid,
                    row_count=0,
                    chunk_count=0,
                )
            )
        context.backups_dir.mkdir(parents=True, exist_ok=True)
        context.history_dir.mkdir(parents=True, exist_ok=True)

    def _validate_and_register(self, context: BookContext) -> BookContext:
        from .format_receipts import resume_publication

        resume_publication(context.directory)
        document = context.glossary_store().load()
        if document is None:
            raise BookRegistryError(f"书籍术语表不可读：{context.glossary_path}")
        if document.book_id and document.book_id != context.book_id:
            raise BookRegistryError(
                f"书籍身份不一致：术语表 {document.book_id} / 上下文 {context.book_id}"
            )
        state_store = context.state_store()
        manifest = state_store.load()
        if manifest is None:
            if state_store.unsupported_error:
                raise UnsupportedDocumentStateVersion(state_store.unsupported_error)
            raise BookRegistryError(f"书籍清单不可读：{context.state_path}")
        if manifest.book_id != context.book_id:
            raise BookRegistryError(f"清单身份不一致：{manifest.book_id} / {context.book_id}")
        if not context.runtime_db_path.is_file():
            raise BookRegistryError(f"本书运行库缺失：{context.runtime_db_path}")
        with context.runtime_store() as runtime:
            if runtime.database_uuid() != manifest.database_uuid:
                raise BookRegistryError("清单与运行库 UUID 不一致，拒绝登记书籍")
        return self.register(context)

    # ── 迁移 ────────────────────────────────────

    def migrate_legacy_project(
        self,
        project_id: str,
        legacy_glossary_path: Path,
        legacy_terms_dir: Path | None = None,
        *,
        source_path: Path | None = None,
        target_path: Path | None = None,
    ) -> BookContext:
        """把旧平铺项目规则复制进新书目录；旧文件保留为迁移备份。"""
        from .book_glossary_store import book_glossary_path
        from .book_write_lease import BookWriteLeaseService

        # Validate the ID without resolving a migration alias back to ourselves.
        book_glossary_path(legacy_glossary_path.parent, project_id)
        existing = self.find_by_project(project_id)
        if existing is not None:
            return existing
        resources = [legacy_glossary_path, legacy_glossary_path.parent / f"{project_id}.json"]
        if legacy_terms_dir is not None:
            resources.append(legacy_terms_dir)
        leases = BookWriteLeaseService().acquire_many(resources, "迁移旧项目术语")
        try:
            existing = self.find_by_project(project_id)
            if existing is not None:
                return existing
            legacy_store = BookGlossaryStore(legacy_glossary_path)
            document = legacy_store.load()
            if document is None:
                raise BookRegistryError(f"旧术语文件不可读，不能迁移：{legacy_glossary_path}")
            canonical = self.find_by_source(source_path) if source_path else None
            if canonical is not None:
                extra = BookWriteLeaseService().acquire_many(
                    canonical.write_resources(), "迁移旧项目术语"
                )
                try:
                    store = canonical.glossary_store()
                    with store.publication_lock():
                        current = store.load()
                        if current is None:
                            raise BookRegistryError("已登记书籍词表不可读，保留两份文件")
                        if current.entities and current.entities != document.entities:
                            raise BookRegistryError(
                                "旧项目与现有书籍规则存在差异，请从关联已有书籍入口打开后显式导入旧词表；尚未登记迁移完成"
                            )
                        if document.entities and not current.entities:
                            from .book_format_migration import BookFormatMigration

                            BookFormatMigration(canonical).create_upgrade_backup(
                                label="legacy_project"
                            )
                            updated = current.with_entities(document.entities)
                            store.save(
                                replace(
                                    updated,
                                    consistency=replace(
                                        updated.consistency, requires_full_check=True
                                    ),
                                )
                            )
                    self.associate_project(project_id, canonical.book_id)
                    return canonical
                finally:
                    for lease in reversed(extra):
                        lease.release()
            with self._directory_import(
                KIND_TXT, source_path=source_path, target_path=target_path, project_id=project_id
            ) as context:
                self._initialize_book_files(context)
                store = context.glossary_store()
                from .format_receipts import prepare_upgrade, record_publication

                upgrade_id = prepare_upgrade(
                    context.directory,
                    {
                        GLOSSARY_FILENAME: legacy_glossary_path,
                        legacy_store.previous_path.name: legacy_store.previous_path,
                        f"{project_id}.json": legacy_glossary_path.parent / f"{project_id}.json",
                    },
                    book_id=context.book_id,
                    label="legacy_txt",
                    published_path=context.glossary_path,
                )
                migrated = replace(document, book_id=context.book_id)
                store.save(migrated)
                if legacy_store.previous_path.exists():
                    shutil.copyfile(legacy_store.previous_path, store.previous_path)
                if legacy_terms_dir is not None and legacy_terms_dir.exists():
                    for source in legacy_terms_dir.rglob("*"):
                        if not source.is_file() or source.name.endswith(
                            (".writelock", "-wal", "-shm")
                        ):
                            continue
                        destination = context.directory / source.relative_to(legacy_terms_dir)
                        if destination.name in (
                            GLOSSARY_FILENAME,
                            STATE_FILENAME,
                            RUNTIME_DB_FILENAME,
                        ):
                            continue
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source, destination)
                        if (
                            hashlib.sha256(source.read_bytes()).digest()
                            != hashlib.sha256(destination.read_bytes()).digest()
                        ):
                            raise BookRegistryError("旧活动文件复制校验失败")
                if store.load() != migrated:
                    raise BookRegistryError("迁移词表校验失败，未登记项目关联")
                record_publication(context.directory, upgrade_id, context.glossary_path, 2)
                # Publication is deliberately LAST. No alias ever points at a partial copy.
                return self._validate_and_register(context)
        finally:
            for lease in reversed(leases):
                lease.release()


__all__ = [
    "BACKUPS_DIR_NAME",
    "BOOKS_DIR_NAME",
    "CLIPBOARD_SOURCE_NAME",
    "CLIPBOARD_TARGET_NAME",
    "HISTORY_DIR_NAME",
    "KIND_CLIPBOARD",
    "KIND_EPUB",
    "KIND_TXT",
    "REGISTRY_FILENAME",
    "BookContext",
    "BookIdentityConflict",
    "BookRegistry",
    "BookRegistryError",
]
