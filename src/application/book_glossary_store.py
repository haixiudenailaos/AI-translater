#!/usr/bin/env python3
"""Persistence for book-scoped glossaries (entity glossary plan §4).

The repository stores projects as flat ``<project_id>.json`` files, so the
book glossary follows the same layout: ``<project_id>.book_glossary.json``
next to the project file.  Guarantees:

* Human-confirmed data is saved through the existing atomic writer.
* The previous valid file is kept as ``*.book_glossary.previous.json`` so a
  failed write never destroys the last good table.
* A corrupted file is reported and preserved; callers continue without the
  table and auto-save must not overwrite it with an empty document.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import local
from typing import TypeGuard

from ..domain.book_glossary import (
    BOOK_GLOSSARY_SCHEMA_VERSION,
    BookGlossaryDocument,
    UnsupportedBookGlossaryVersion,
)
from ..infrastructure.atomic_file import write_bytes_atomic

logger = logging.getLogger(__name__)

GLOSSARY_SUFFIX = ".book_glossary.json"
PREVIOUS_SUFFIX = ".book_glossary.previous.json"
GLOSSARY_FILENAME = "book_glossary.json"
PREVIOUS_FILENAME = "book_glossary.previous.json"
#: 格式升级/恢复备份目录（与 BookRegistry 的布局一致，避免循环导入）。
BACKUPS_DIR_NAME = "format_backups"

# Same ID contract as ProjectRepository: 16 lowercase hex characters.
_PROJECT_ID_PATTERN = re.compile(r"^[0-9a-f]{16}$")

CORRUPT_SUFFIX = ".book_glossary.corrupt.json"
CORRUPT_FILENAME = "book_glossary.corrupt.json"


class BookGlossaryCorruptError(ValueError):
    """The stored file is corrupted; normal saves are blocked until recovery.

    损坏状态与"文件不存在"严格区分：普通保存（新增/修改规则、候选确认）
    在损坏时被拒绝，上一有效备份不被损坏内容覆盖；恢复必须走显式的
    :meth:`BookGlossaryStore.recover_from_backup` 入口。
    """


class BookGlossaryVersionError(BookGlossaryCorruptError):
    """文件版本高于本程序：只读，不允许以旧结构覆盖。

    与损坏严格区分：不得隔离/重建/以空对象覆盖，只提示用户升级程序或
    使用兼容副本。
    """


class BookGlossaryPublicationPending(OSError):
    """The authoritative JSON committed; only its receipt needs recovery."""

    def __init__(self, document: BookGlossaryDocument, cause: Exception) -> None:
        self.document = document
        super().__init__(f"规则已发布，发布凭证待补发：{cause}")


def _str_key_mapping(value: object) -> TypeGuard[dict[str, object]]:
    """Narrow untrusted JSON objects so attribute reads stay typed."""
    return isinstance(value, dict)


def book_glossary_path(projects_dir: Path, project_id: str) -> Path:
    """Resolve the book glossary file for one project, validating the ID."""
    if _PROJECT_ID_PATTERN.fullmatch(project_id) is None:
        raise ValueError(f"非法项目 ID: {project_id!r}")
    return Path(projects_dir) / f"{project_id}{GLOSSARY_SUFFIX}"


def book_glossary_dir_path(directory: Path | str) -> Path:
    """Book glossary file inside a per-book directory (EPUB mapping dir)."""
    return Path(directory) / GLOSSARY_FILENAME


_publication = local()


class BookGlossaryStore:
    """Load/save one book glossary document with previous-version protection."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.previous_path = self.path.with_name(
            self.path.name.replace(GLOSSARY_SUFFIX, PREVIOUS_SUFFIX)
            if GLOSSARY_SUFFIX in self.path.name
            else self.path.name + ".previous"
        )
        #: 损坏文件隔离位置；None 时按 ``<stem>.corrupt.json`` 推导。
        self.quarantine_path: Path | None = None
        self.corrupt_error: str = ""
        #: 未来版本（只读）原因；与 ``corrupt_error`` 互斥。
        self.unsupported_error: str = ""
        #: 最近一次成功读取到的磁盘 schema 版本；用于升级前备份（§4.5）。
        self.loaded_schema_version = BOOK_GLOSSARY_SCHEMA_VERSION
        # Translation batches commonly arrive faster than the glossary file
        # can change. Reuse the last validated document while its file
        # signature is unchanged, while still observing external edits.
        self._cached_document: BookGlossaryDocument | None = None
        self._cached_signature: tuple[int, int, int, int] | None = None
        self._cached_manifest_signature: tuple[int, int, int, int] | None = None

    def _file_signature(self) -> tuple[int, int, int, int] | None:
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns
        except FileNotFoundError:
            return None

    def _manifest_signature(self) -> tuple[int, int, int, int] | None:
        if self.path.name != GLOSSARY_FILENAME:
            return None
        manifest = self.path.parent / "document_state.json"
        try:
            stat = manifest.stat()
            return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns
        except FileNotFoundError:
            return None

    @classmethod
    def for_project(
        cls, projects_dir: Path, project_id: str, *, books_dir: Path | None = None
    ) -> BookGlossaryStore:
        """Follow a published project alias; retain the flat path before migration."""
        from .book_registry import BookRegistry

        context = BookRegistry(books_dir or Path(projects_dir).parent / "books").find_by_project(
            project_id
        )
        if context is not None:
            return context.glossary_store()
        return cls(book_glossary_path(projects_dir, project_id))

    @classmethod
    def for_directory(cls, directory: Path | str) -> BookGlossaryStore:
        """Per-book directory layout (EPUB mapping dir): ``book_glossary.json``."""
        directory = Path(directory)
        store = cls(book_glossary_dir_path(directory))
        store.previous_path = directory / PREVIOUS_FILENAME
        store.quarantine_path = directory / CORRUPT_FILENAME
        return store

    def exists(self) -> bool:
        return self.path.exists()

    def _quarantine_path(self) -> Path:
        if self.quarantine_path is not None:
            return self.quarantine_path
        return self.path.with_name(self.path.stem + ".corrupt.json")

    def load(self) -> BookGlossaryDocument | None:
        """Load the document; absent files yield ``None`` with no error.

        A corrupted file keeps ``corrupt_error`` set, is preserved untouched,
        and callers continue without the table (§4).  损坏与不存在由此区分：
        后续普通保存依赖这一状态阻止覆盖。
        """
        from .glossary_activity import book_lock

        with book_lock(self.path):
            return self._load()

    def _load(self) -> BookGlossaryDocument | None:
        self.corrupt_error = ""
        self.unsupported_error = ""
        try:
            from .format_receipts import read_publication, resume_publication, validate_publication

            resume_publication(self.path.parent, path=self.path)
            signature = self._file_signature()
            manifest_signature = self._manifest_signature()
            if (
                self._cached_document is not None
                and signature is not None
                and signature == self._cached_signature
                and manifest_signature == self._cached_manifest_signature
            ):
                # The publication receipt can change independently of both files.
                validate_publication(
                    self.path.parent, self.path, {"schema_version": self.loaded_schema_version}
                )
                return self._cached_document
            if not self.path.exists():
                if read_publication(self.path.parent, artifact=self.path.name):
                    raise ValueError("已发布的本书术语表缺失，请恢复新版备份。")
                self._cached_document = None
                self._cached_signature = None
                self._cached_manifest_signature = None
                return None
            data: object = json.loads(self.path.read_text(encoding="utf-8"))
            if not _str_key_mapping(data):
                raise ValueError("本书术语表顶层结构无效")
            raw_version = data.get("schema_version", BOOK_GLOSSARY_SCHEMA_VERSION)
            if isinstance(raw_version, int) and not isinstance(raw_version, bool):
                self.loaded_schema_version = int(raw_version)
            document = BookGlossaryDocument.from_dict(data)
            validate_publication(self.path.parent, self.path, data)
            if self.path.name == GLOSSARY_FILENAME:
                from .document_state_store import DocumentStateStore

                manifest = DocumentStateStore(self.path.parent / "document_state.json").load()
                if manifest is not None and document.book_id != manifest.book_id:
                    raise ValueError("词表与登记书籍身份不符，请恢复新版备份或显式导入。")
            self._cached_document = document
            self._cached_signature = signature
            self._cached_manifest_signature = manifest_signature
            return document
        except UnsupportedBookGlossaryVersion as exc:
            # 未来版本只读：不隔离、不重建、不当成损坏。
            self.unsupported_error = str(exc)
            self._cached_document = None
            self._cached_signature = None
            self._cached_manifest_signature = None
            logger.error("本书术语表版本过新，已进入只读状态: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - any parse/shape error is corruption
            self.corrupt_error = str(exc)
            self._cached_document = None
            self._cached_signature = None
            self._cached_manifest_signature = None
            logger.error("本书术语表 %s 损坏，已保留原文件: %s", self.path.name, exc)
            return None

    @contextmanager
    def publication_lock(self) -> Generator[None, None, None]:
        """Serialize the final compare and publication across application instances."""
        from .book_write_lease import BookWriteLeaseService, normalize_resource
        from .glossary_activity import book_lock

        resource = normalize_resource(self.path)
        held: set[str] = getattr(_publication, "paths", set())
        with book_lock(self.path):
            if resource in held:
                yield
                return
            with BookWriteLeaseService().acquire(self.path, "本书术语表提交"):
                _publication.paths = held
                held.add(resource)
                try:
                    yield
                finally:
                    held.remove(resource)

    def save(self, document: BookGlossaryDocument) -> None:
        """Atomically publish a new revision, keeping the previous valid file.

        Validation happens before any disk mutation, so a rejected document
        cannot clobber the stored table.  The on-disk file is re-parsed
        before it becomes the backup: when the current file is corrupted the
        save is REFUSED with :class:`BookGlossaryCorruptError`, so an edit
        started on an empty work copy can neither be published on top of the
        corrupted file nor push the corrupted content over the last valid
        backup.  Recovery goes through :meth:`recover_from_backup`.
        """
        with self.publication_lock():
            self._save(document)

    def _save(self, document: BookGlossaryDocument) -> None:
        from .format_receipts import prepare_publication, record_publication, resume_publication

        document.validate_unique_bindings()
        from ..domain.book_consistency import MAX_CONSISTENCY_BYTES

        compact = document.consistency.to_dict()
        compact.pop("pending_sync_changes", None)
        compact.pop("unacknowledged_candidate_adoptions", None)
        if len(json.dumps(compact, ensure_ascii=False).encode("utf-8")) > MAX_CONSISTENCY_BYTES:
            raise ValueError("一致性清单超过512KiB，保留原书籍状态")
        resume_publication(self.path.parent, path=self.path)
        upgrade_id = ""
        if self.path.exists() or (self._load() is None and self.corrupt_error):
            if self.load() is None:
                if self.unsupported_error:
                    raise BookGlossaryVersionError(
                        "本书术语表由更新版本创建，本程序只能只读；"
                        "请升级程序或使用“导出旧版兼容副本”。"
                    )
                raise BookGlossaryCorruptError(
                    "本书术语表文件损坏，普通保存已被阻止以保留上一有效备份；"
                    "请先执行“从备份恢复”，或修复文件后重试。"
                )
            # A failed backup must preserve both the current primary and the
            # existing recovery copy. Never truncate .previous in place.
            if self.loaded_schema_version < BOOK_GLOSSARY_SCHEMA_VERSION:
                # §4.5：旧 schema 升级前先把规则与有效备份复制到独立目录；
                # 备份失败则不发布新格式，旧文件保持可用。
                upgrade_id = self._backup_before_schema_upgrade(
                    self.loaded_schema_version, document.book_id
                )
                self.loaded_schema_version = BOOK_GLOSSARY_SCHEMA_VERSION
            write_bytes_atomic(self.previous_path, self.path.read_bytes())
        # A repair may attach new groups on every batch. Encode the book once
        # and publish exactly the bytes covered by the recovery receipt.
        payload = document.to_dict()
        encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        prepare_publication(
            self.path.parent, self.path, payload, upgrade_id=upgrade_id, encoded=encoded
        )
        write_bytes_atomic(self.path, encoded)
        # Drop any cached parse so the next load reflects the persisted schema
        # migration and warning normalization applied by ``from_dict``.
        self._cached_document = None
        self._cached_signature = None
        self._cached_manifest_signature = None
        try:
            record_publication(self.path.parent, upgrade_id, self.path, document.schema_version)
        except Exception as exc:
            raise BookGlossaryPublicationPending(document, exc) from exc

    def _backup_before_schema_upgrade(self, from_version: int, book_id: str) -> str:
        """Copy the legacy glossary (and its valid backup) before writing schema 2."""
        from .format_receipts import prepare_upgrade

        return prepare_upgrade(
            self.path.parent,
            {
                self.path.name: self.path,
                self.previous_path.name: self.previous_path,
            },
            book_id=book_id,
            label=f"glossary_schema{from_version}",
        )

    def recover_from_backup(self) -> BookGlossaryDocument | None:
        """Explicit recovery entry: quarantine the corrupt file, restore backup.

        The unreadable primary file is moved aside (kept for manual
        inspection, never silently deleted), the previous valid copy — if any
        — becomes the current file, and the restored document is returned.
        Returns ``None`` when no usable backup exists; the caller may then
        start from an empty table with the user's explicit consent.  Any
        OSError is raised so the UI can report the failure without mutating
        anything.
        """
        with self.publication_lock():
            return self._recover_from_backup()

    def _recover_from_backup(self) -> BookGlossaryDocument | None:
        from .format_receipts import restore_publication

        self.load()
        if self.unsupported_error:
            raise BookGlossaryVersionError(self.unsupported_error)
        backup = self.previous_path.read_bytes() if self.previous_path.exists() else None
        if backup is not None:
            data: object = json.loads(backup)
            if not _str_key_mapping(data):
                raise BookGlossaryCorruptError("上一版本书术语表顶层结构无效")
            restored = BookGlossaryDocument.from_dict(data)
            if self.path.name == GLOSSARY_FILENAME:
                from .document_state_store import DocumentStateStore

                manifest = DocumentStateStore(self.path.parent / "document_state.json").load()
                if manifest is not None and restored.book_id != manifest.book_id:
                    raise BookGlossaryCorruptError("上一版本词表与登记书籍身份不符")
        if self.path.exists():
            quarantine = self._quarantine_path()
            try:
                suffix = 1
                while quarantine.exists():
                    quarantine = self._quarantine_path().with_name(
                        f"{self._quarantine_path().stem}.{suffix}.json"
                    )
                    suffix += 1
                write_bytes_atomic(quarantine, self.path.read_bytes())
            except OSError as exc:
                logger.error("隔离损坏的本书术语表失败: %s", exc)
                raise
        try:
            restore_publication(self.path.parent, self.path, backup)
        except OSError as exc:
            logger.error("从备份恢复本书术语表失败: %s", exc)
            raise
        document = self.load()
        if document is not None:
            logger.warning("本书术语表已从上一有效备份恢复: %s", self.path.name)
        return document

    def load_or_previous(self) -> BookGlossaryDocument | None:
        """Load the current file; fall back to the previous version if corrupt.

        Never fabricates data: when both copies are unusable the caller sees
        ``None`` and ``corrupt_error`` describes the primary failure.
        """
        current = self.load()
        if current is not None or not self.previous_path.exists():
            return current
        logger.warning("本书术语表损坏，尝试读取上一有效版本 %s", self.previous_path.name)
        try:
            data: object = json.loads(self.previous_path.read_text(encoding="utf-8"))
            if not _str_key_mapping(data):
                return None
            document = BookGlossaryDocument.from_dict(data)
            logger.warning("已回退到上一有效版本；请修复 %s 后重新导入", self.path.name)
            return document
        except Exception as exc:  # noqa: BLE001
            logger.error("上一版本书术语表也不可读: %s", exc)
            return None


__all__ = [
    "GLOSSARY_SUFFIX",
    "PREVIOUS_SUFFIX",
    "BookGlossaryCorruptError",
    "BookGlossaryStore",
    "BookGlossaryVersionError",
    "book_glossary_path",
]
