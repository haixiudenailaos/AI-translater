#!/usr/bin/env python3
"""格式升级、备份恢复、旧版兼容副本与外部修改导入（总体方案 §4.5）。

职责边界：

* **升级**：把旧规则/有效备份复制到 ``format_backups/<upgrade_id>/``，写校验
  摘要与升级凭证；失败保留旧格式与准备记录，下次续做。
* **恢复**：先列出备份时间/ID/schema/摘要与可恢复范围，用户确认后先为当前
  数据建立恢复快照，再按清单/数据库核验发布；失败保留现有文件。
* **导出旧版兼容副本**：输出到用户指定的独立目录（schema 1 词表 + schema 2
  项目），绝不覆盖 canonical，也不携带增强模式/待办。
* **外部修改导入**：只做免费差异预览；明确接受后才走统一规则提交，未知
  语言/消费保持未知，不自动学习或付费。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from itertools import zip_longest
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO, cast

from ..domain.book_glossary import (
    BookAliasRule,
    BookGlossaryDocument,
    UnsupportedBookGlossaryVersion,
)
from ..domain.glossary import GlossaryRule, normalize_target_language
from ..infrastructure.term_snapshot_codec import SnapshotNode
from .book_glossary_store import GLOSSARY_FILENAME

if TYPE_CHECKING:
    from ..infrastructure.book_runtime_store import BookRuntimeStore
from .book_registry import BookContext
from .book_state_mutation import (
    BookStateConflict,
    BookStateMutation,
    remove_alias_rule,
    upsert_alias_rule,
)
from .book_write_lease import BookWriteLeaseService
from .term_consistency import PlanRow

logger = logging.getLogger(__name__)

UPGRADE_MANIFEST = "upgrade.json"
RECOVERY_PREFIX = "recovery_"
BODY_TARGET = "body_target.txt"
BODY_MAPPING = "body_content_mapping.json"
BODY_SOURCE = "body_source.txt"
BODY_RECOVERY_TARGET = "body_clipboard_target.txt"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_recovery_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise InterruptedError("已取消核验备份")


def _sha256_file(path: Path, cancelled: Callable[[], bool] | None = None) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            _check_recovery_cancelled(cancelled)
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class RecoveryPreview:
    """一次可恢复备份的只读预览；取消时不得写任何数据。"""

    backup_id: str
    created_at: str
    book_id: str
    schema_version: int
    glossary_digest: str
    database_uuid: str = ""
    files: tuple[str, ...] = ()
    restorable: bool = True
    reason: str = ""
    manifest_digest: str = ""


@dataclass(frozen=True, slots=True)
class RestoreResult:
    restored: bool
    backup_id: str
    recovery_snapshot: str = ""
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ExternalRuleChange:
    key: tuple[str, str]
    before: BookAliasRule | None
    after: BookAliasRule | None


@dataclass(frozen=True, slots=True)
class ExternalChangePreview:
    """外部术语/正文差异预览（不写数据）。"""

    rule_differences: tuple[str, ...] = ()
    glossary_readable: bool = True
    unknown_metadata_lines: int = 0
    reason: str = ""
    revision: int = -1
    external_digest: str = ""
    changes: tuple[ExternalRuleChange, ...] = ()

    @property
    def has_differences(self) -> bool:
        return bool(self.rule_differences)


@dataclass(frozen=True, slots=True)
class ExternalImportResult:
    applied: bool
    changed_rules: int = 0
    reason: str = ""


@dataclass(frozen=True, slots=True)
class LegacyExportResult:
    destination: Path
    glossary_path: Path
    project_path: Path
    exported_files: tuple[str, ...] = field(default_factory=tuple)
    notes: tuple[str, ...] = (
        "兼容副本可编辑规则和正文，但增强模式、待办与数据库引用不会带回旧版。",
    )


class BookFormatMigration:
    """一本书的格式备份/恢复/兼容导出。"""

    def __init__(self, context: BookContext) -> None:
        self.context = context
        self.backups_dir = context.backups_dir

    # ── 升级备份 ────────────────────────────────

    def create_upgrade_backup(
        self,
        *,
        label: str = "upgrade",
        files: Mapping[str, Path] | None = None,
    ) -> str:
        """复制旧规则/项目/有效备份到独立目录并写入凭证，返回 upgrade_id。"""
        upgrade_id = f"{label}_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
        target_dir = self.backups_dir / upgrade_id
        target_dir.mkdir(parents=True, exist_ok=True)
        if files is None:
            default_files: dict[str, Path] = {GLOSSARY_FILENAME: self.context.glossary_path}
            default_files[self.context.state_path.name] = self.context.state_path
            receipt = self.context.directory / "format_publication.json"
            if receipt.exists():
                default_files[receipt.name] = receipt
            if label == "recovery":
                # Compensation must restore preparations belonging to the
                # original publication, even when that state was unreadable.
                for pending in (
                    self.context.directory / "format_upgrade_pending.json",
                    *self.context.directory.glob("format_write_*.pending.json"),
                ):
                    if pending.is_file():
                        default_files[f"publication_pending/{pending.name}"] = pending
            default_files[self.context.runtime_db_path.name] = self.context.runtime_db_path
            for directory in (self.context.history_dir,):
                if directory.exists():
                    for path in directory.rglob("*"):
                        if path.is_file():
                            default_files[f"history/{path.relative_to(directory).as_posix()}"] = (
                                path
                            )
            # §4.5：旧规则复制时一并保留有效备份，便于失败后回退。
            store = self.context.glossary_store()
            if store.previous_path.exists():
                default_files[store.previous_path.name] = store.previous_path
            from .candidate_store import CandidateStore

            candidates_path = CandidateStore(self.context.directory).candidates_path
            if candidates_path.exists():
                default_files[candidates_path.name] = candidates_path
            body_path = self._body_path()
            if self.context.mapping_dir is not None:
                from ..infrastructure.mapping_repository import resolve_mapping_file

                mapping = resolve_mapping_file(self.context.mapping_dir, "content_mapping.json")
                if mapping.exists():
                    default_files[BODY_MAPPING] = mapping
            if body_path is not None and body_path.exists():
                default_files[BODY_TARGET] = body_path
            if self.context.kind == "clipboard":
                original = self.context.directory / "clipboard_source.txt"
                if original.exists():
                    default_files[BODY_SOURCE] = original
                recovery_target = self.context.directory / "clipboard_target.txt"
                if recovery_target.exists() and recovery_target != body_path:
                    default_files[BODY_RECOVERY_TARGET] = recovery_target
            sources = default_files
        else:
            sources = dict(files)
        copied: dict[str, str] = {}
        raw_database = False
        for name, source in sources.items():
            if not source.exists():
                continue
            destination = target_dir / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if source == self.context.runtime_db_path:
                try:
                    self._copy_database(source, destination)
                except sqlite3.DatabaseError:
                    if label != "recovery":
                        raise
                    # 即使当前库已损坏，也要保留原始文件以便恢复失败时回退。
                    raw_database = True
                    shutil.copyfile(source, destination)
                    for suffix in ("-wal", "-journal"):
                        sidecar = source.with_name(source.name + suffix)
                        if sidecar.is_file():
                            copy = destination.with_name(destination.name + suffix)
                            shutil.copyfile(sidecar, copy)
                            copied[copy.name] = _sha256_file(copy)
            else:
                shutil.copyfile(source, destination)
            copied[name] = _sha256_file(destination)
        body_target = self._body_path()
        manifest = {
            "upgrade_id": upgrade_id,
            "book_id": self.context.book_id,
            "created_at": _utc_now(),
            "schema_version": self._current_schema_version(),
            "files": copied,
            "original_paths": {name: str(source) for name, source in sources.items()},
            "body_target_present": bool(body_target and body_target.exists()),
            "raw_database": raw_database,
        }
        (target_dir / UPGRADE_MANIFEST).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return upgrade_id

    def _body_path(self) -> Path | None:
        if self.context.target_path is not None:
            return self.context.target_path
        if self.context.kind == "clipboard":
            return self.context.directory / "clipboard_target.txt"
        return None

    def read_body_lines(self, directory: Path | None = None) -> list[str] | None:
        """Read the selected snapshot or the actual published body for verification."""
        from ..infrastructure.mapping_repository import load_content_mapping

        if self.context.mapping_dir is not None:
            if directory is None:
                return load_content_mapping(str(self.context.mapping_dir))[1]
            mapping = directory / BODY_MAPPING
            if not mapping.exists():
                return None
            data = json.loads(mapping.read_text(encoding="utf-8"))
            entries = sorted(
                data["content_mappings"].values(), key=lambda row: int(row["line_number"])
            )
            return [str(row.get("translated_text", "")) for row in entries]
        path = directory / BODY_TARGET if directory is not None else self._body_path()
        if path is None or not path.exists():
            return None
        return path.read_text(encoding="utf-8-sig").splitlines()

    def read_source_lines(self, directory: Path | None = None) -> list[str] | None:
        from ..infrastructure.mapping_repository import load_content_mapping

        if self.context.mapping_dir is not None:
            if directory is None:
                return load_content_mapping(str(self.context.mapping_dir))[0]
            mapping = directory / BODY_MAPPING
            if not mapping.exists():
                return self.read_source_lines()
            data = json.loads(mapping.read_text(encoding="utf-8"))
            entries = sorted(
                data["content_mappings"].values(), key=lambda row: int(row["line_number"])
            )
            return [str(row.get("original_text", "")) for row in entries]
        if self.context.kind == "clipboard":
            path = (
                directory / BODY_SOURCE
                if directory is not None
                else self.context.directory / "clipboard_source.txt"
            )
            if not path.exists():
                return self.read_source_lines() if directory is not None else None
        else:
            path = self.context.source_path
        if path is None or not path.exists():
            return None
        from ..utils.file_handler import FileHandler

        return FileHandler().read_file(str(path)).splitlines()

    def recovery_details(self, preview: RecoveryPreview) -> str:
        directory = self.backups_dir / preview.backup_id
        before = self.context.glossary_store().load()
        after = BookGlossaryDocument.from_dict(
            json.loads((directory / GLOSSARY_FILENAME).read_text(encoding="utf-8"))
        )
        old = (
            {rule.key: rule.target for entity in before.entities for rule in entity.rules}
            if before
            else {}
        )
        new = {rule.key: rule.target for entity in after.entities for rule in entity.rules}
        changed = [
            f"[{key[1]}] {key[0]}：{old.get(key, '（无）')} → {new.get(key, '（无）')}"
            for key in sorted(old.keys() | new.keys())
            if old.get(key) != new.get(key)
        ]
        saved, actual = self.read_body_lines(directory), self.read_body_lines()
        body_changes = sum(a != b for a, b in zip_longest(saved or (), actual or ()))
        return (
            f"备份：{preview.backup_id}\n时间：{preview.created_at}\n书籍：{preview.book_id}\nschema：{preview.schema_version}\n"
            f"术语摘要：{preview.glossary_digest}\n范围：{', '.join(preview.files)}\n"
            f"正文差异：{body_changes} 行\n规则差异：{len(changed)} 条\n" + "\n".join(changed[:50])
        )

    @staticmethod
    def _copy_database(
        source: Path, destination: Path, cancelled: Callable[[], bool] | None = None
    ) -> None:
        with closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as reader:
            with closing(sqlite3.connect(str(destination))) as writer:
                if cancelled is None:
                    reader.backup(writer)
                else:
                    reader.backup(
                        writer,
                        pages=128,
                        progress=lambda _status, _remaining, _total: _check_recovery_cancelled(
                            cancelled
                        ),
                    )

    def _validate_backup(
        self,
        directory: Path,
        manifest: Mapping[str, Any],
        *,
        canonical: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> BookGlossaryDocument:
        from ..infrastructure.book_runtime_store import BookRuntimeStore
        from .document_state_store import DocumentStateStore
        from .term_pending_overflow import all_pending
        from .term_sync_history import TermSyncHistory

        if manifest.get("book_id") != self.context.book_id:
            raise ValueError("备份书籍身份不符")
        for name, digest in manifest.get("files", {}).items():
            path = (
                self.context.history_dir / name[len("history/") :]
                if canonical and name.startswith("history/")
                else directory / name
            )
            if canonical and name in (BODY_TARGET, BODY_MAPPING, BODY_SOURCE, BODY_RECOVERY_TARGET):
                continue
            if canonical and name.startswith("publication_pending/"):
                continue  # Only compensation restores an interrupted publisher.
            if canonical and name == self.context.runtime_db_path.name:
                # 在线库可能有 WAL；不能用主库文件摘要判定提交内容。
                continue
            if not path.resolve().is_relative_to(directory.resolve()):
                raise ValueError("备份文件路径越界")
            if not path.is_file() or _sha256_file(path, cancelled) != digest:
                raise ValueError(f"备份文件缺失或摘要不符：{name}")
        document = BookGlossaryDocument.from_dict(
            json.loads((directory / GLOSSARY_FILENAME).read_text(encoding="utf-8"))
        )
        if document.book_id != self.context.book_id:
            raise ValueError("词表书籍身份不符")
        database = directory / self.context.runtime_db_path.name
        state_path = directory / self.context.state_path.name
        if not database.exists() or not state_path.exists():
            raise ValueError("备份缺少一致数据库或文档清单，不能恢复")
        # 在临时副本验证，不让 SQLite 初始化或 WAL 操作改动备份。
        with tempfile.TemporaryDirectory(prefix="term-restore-check-") as scratch:
            copied = Path(scratch) / database.name
            self._copy_database(database, copied, cancelled)
            runtime = BookRuntimeStore(copied)
            try:
                runtime.validate_recovery_references()
                state = DocumentStateStore(state_path).load()
                if state is None or state.book_id != document.book_id:
                    raise ValueError("备份清单身份不符")
                if state.database_uuid != runtime.database_uuid() or state.pending_save_token:
                    raise ValueError("备份数据库 UUID 不符或存在未完成保存")
                commit = runtime.save_commit_row(state.save_token) if state.save_token else None
                if state.save_token and (
                    commit is None or int(commit["generation"]) != state.generation
                ):
                    raise ValueError("备份保存凭证不完整")
                if state.save_token:
                    assert commit is not None
                    lines = self.read_body_lines(None if canonical else directory)
                    # Old metadata-only backups are usable only with the exact current body.
                    if lines is None and not canonical:
                        lines = self.read_body_lines()
                    if (
                        lines is None
                        or hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
                        != commit["output_digest"]
                    ):
                        raise ValueError(
                            "备份缺少配套正文，或正文与保存凭证不符；拒绝恢复不一致元数据"
                        )
                if state.save_token and self.context.mapping_dir is not None:
                    assert commit is not None
                    target = self._body_path() if canonical else directory / BODY_TARGET
                    if target is not None and target.exists():
                        target_lines = target.read_text(encoding="utf-8-sig").splitlines()
                        if (
                            hashlib.sha256("\n".join(target_lines).encode("utf-8")).hexdigest()
                            != commit["output_digest"]
                        ):
                            raise ValueError("EPUB 译文文件与映射备份不配套")
                if state.save_token and self.context.kind == "clipboard":
                    assert commit is not None
                    internal = (
                        self.context.directory / "clipboard_target.txt"
                        if canonical
                        else directory / BODY_RECOVERY_TARGET
                    )
                    if (
                        internal.exists()
                        and hashlib.sha256(
                            "\n".join(internal.read_text(encoding="utf-8-sig").splitlines()).encode(
                                "utf-8"
                            )
                        ).hexdigest()
                        != commit["output_digest"]
                    ):
                        raise ValueError("剪贴板恢复正文与保存凭证不配套")
                if state.save_token:
                    sources = self.read_source_lines(None if canonical else directory)
                    if sources is not None:
                        for row in runtime.iter_rows():
                            _check_recovery_cancelled(cancelled)
                            if row.source_sha and (
                                row.row_index >= len(sources)
                                or hashlib.sha256(
                                    sources[row.row_index].encode("utf-8")
                                ).hexdigest()
                                != row.source_sha
                            ):
                                raise ValueError("原文与备份行身份不符，不能恢复配套元数据")
                consistency = document.consistency
                if consistency.last_observed_effective_rules_ref:
                    runtime.resolve_snapshot(consistency.last_observed_effective_rules_ref)
                for ref in (
                    consistency.row_term_exceptions_ref,
                    consistency.forward_only_policies_ref,
                ):
                    if ref:
                        runtime.load_immutable_set(ref)
                for _, node in runtime.iter_snapshot_nodes():
                    _check_recovery_cancelled(cancelled)
                    runtime.resolve_snapshot(node.digest)
                history = TermSyncHistory(
                    self.context.history_dir if canonical else directory / "history"
                )
                history_root = self.context.history_dir if canonical else directory / "history"
                for pending in all_pending(consistency, history_root).values():
                    if pending.change_group and history.find_group(pending.change_group) is None:
                        raise ValueError(f"备份缺少变更组：{pending.change_group}")
                    if pending.log_ref:
                        root = self.context.history_dir if canonical else directory / "history"
                        path = root / pending.log_ref
                        if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
                            raise ValueError(f"备份缺少历史块：{pending.log_ref}")
            finally:
                runtime.close()
        return document

    def _current_schema_version(self) -> int:
        document = self.context.glossary_store().load()
        return document.schema_version if document is not None else 0

    # ── 恢复 ────────────────────────────────────

    @staticmethod
    def backup_manifest(directory: Path) -> Mapping[str, Any]:
        """Read the bounded backup file inventory for retention root validation."""
        return BookFormatMigration._backup_manifest(directory)

    @staticmethod
    def _backup_manifest(directory: Path) -> Mapping[str, Any]:
        path = directory / UPGRADE_MANIFEST
        if not path.exists():
            path = directory / "manifest.json"
        raw: object = json.loads(path.read_bytes())
        if not isinstance(raw, dict):
            raise ValueError("备份凭证不是对象")
        manifest = cast(dict[str, Any], raw)
        if (
            not isinstance(manifest.get("files"), dict)
            or type(manifest.get("schema_version", 0)) is not int
        ):
            raise ValueError("备份凭证文件清单或版本格式无效")
        return manifest

    @staticmethod
    def _manifest_digest(manifest: Mapping[str, Any]) -> str:
        return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()

    def inspect_recovery(
        self, *, verify: bool = True, cancelled: Callable[[], bool] | None = None
    ) -> list[RecoveryPreview]:
        """List receipts; use verify=False to defer full checks until a version is selected."""
        if not self.backups_dir.exists():
            return []
        previews: list[RecoveryPreview] = []
        for directory in sorted(self.backups_dir.iterdir()):
            _check_recovery_cancelled(cancelled)
            if not directory.is_dir():
                continue
            manifest_path = directory / UPGRADE_MANIFEST
            if not manifest_path.exists():
                manifest_path = directory / "manifest.json"
            if not manifest_path.exists():
                continue
            try:
                manifest = self._backup_manifest(directory)
            except (OSError, ValueError) as exc:
                previews.append(
                    RecoveryPreview(
                        backup_id=directory.name,
                        created_at="",
                        book_id="",
                        schema_version=0,
                        glossary_digest="",
                        restorable=False,
                        reason=f"备份凭证不可读：{exc}",
                    )
                )
                continue
            files = cast(dict[str, object], manifest.get("files", {}) or {})
            glos_digest = str(files.get(GLOSSARY_FILENAME, ""))
            restorable = True
            reason = ""
            glossary_file = directory / GLOSSARY_FILENAME
            if not glossary_file.exists():
                restorable = False
                reason = "备份缺少术语表"
            elif manifest.get("book_id") != self.context.book_id:
                restorable = False
                reason = "备份书籍身份不符"
            elif not all(
                (directory / path.name).is_file()
                for path in (self.context.runtime_db_path, self.context.state_path)
            ):
                restorable = False
                reason = "备份缺少一致数据库或文档清单，不能恢复"
            if restorable and verify:
                try:
                    self._validate_backup(directory, manifest, cancelled=cancelled)
                except InterruptedError:
                    raise
                except Exception as exc:
                    restorable = False
                    reason = str(exc)
            previews.append(
                RecoveryPreview(
                    backup_id=directory.name,
                    created_at=str(manifest.get("created_at", "")),
                    book_id=str(manifest.get("book_id", "")),
                    schema_version=int(cast(int, manifest.get("schema_version", 0)) or 0),
                    glossary_digest=glos_digest,
                    files=tuple(str(name) for name in files),
                    restorable=restorable,
                    reason=reason,
                    manifest_digest=self._manifest_digest(manifest),
                )
            )
        return previews

    def verify_recovery(self, preview: RecoveryPreview, *, cancelled: Callable[[], bool]) -> str:
        directory = self.backups_dir / preview.backup_id
        if directory.resolve().parent != self.backups_dir.resolve():
            raise ValueError("备份路径越界")
        manifest = self._backup_manifest(directory)
        if preview.manifest_digest and preview.manifest_digest != self._manifest_digest(manifest):
            raise ValueError("备份在选择后发生变化，请重新打开备份列表")
        self._validate_backup(directory, manifest, cancelled=cancelled)
        _check_recovery_cancelled(cancelled)
        details = self.recovery_details(preview)
        _check_recovery_cancelled(cancelled)
        return details

    def _check_current_format(self) -> None:
        from ..infrastructure.book_runtime_store import RUNTIME_SCHEMA_VERSION
        from .candidate_store import CandidateStore

        for store in (
            self.context.glossary_store(),
            self.context.state_store(),
            CandidateStore(self.context.directory),
        ):
            store.load()
            if store.unsupported_error:
                raise ValueError(str(store.unsupported_error))
        database = self.context.runtime_db_path
        if database.is_file():
            try:
                with closing(
                    sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
                ) as reader:
                    version = int(reader.execute("PRAGMA user_version").fetchone()[0])
            except sqlite3.DatabaseError:
                return  # 损坏的数据库可以由配套备份恢复。
            if version > RUNTIME_SCHEMA_VERSION:
                raise ValueError(f"当前运行数据库版本 {version} 过新，只能只读")

    def restore_backup(self, backup_id: str, *, manifest_digest: str = "") -> RestoreResult:
        """独占写权限，先验证完整备份再发布，失败恢复当前版本。"""
        leases = []
        recovery_id = ""
        try:
            backup_dir = self.backups_dir / backup_id
            if backup_dir.resolve().parent != self.backups_dir.resolve():
                raise ValueError("备份路径越界")
            manifest = self._backup_manifest(backup_dir)
            if manifest_digest and manifest_digest != self._manifest_digest(manifest):
                raise ValueError("备份在确认前发生变化，请重新核验")
            self._validate_backup(backup_dir, manifest)
            leases = BookWriteLeaseService().acquire_many(
                self.context.write_resources(write_source=self.context.kind == "clipboard"),
                f"恢复备份:{uuid.uuid4().hex}",
            )
            from .glossary_activity import book_lock

            with (
                self.context.glossary_store().publication_lock(),
                book_lock(self.context.directory / "term_candidates.json"),
            ):
                self._check_current_format()
                self._validate_backup(backup_dir, manifest)
                recovery_id = self.create_upgrade_backup(label="recovery")
                recovery_dir = self.backups_dir / recovery_id
                try:
                    restored_artifacts = self._publish_backup(
                        backup_dir,
                        manifest,
                        retain_attempts_from=recovery_dir / self.context.runtime_db_path.name,
                    )
                    self._validate_backup(self.context.directory, manifest, canonical=True)
                    self._merge_unrestored_publications(recovery_dir, restored_artifacts)
                except Exception:
                    self._publish_backup(
                        recovery_dir, self._backup_manifest(recovery_dir), rollback=True
                    )
                    self._sync_publication_receipt()
                    raise
            return RestoreResult(True, backup_id, recovery_snapshot=recovery_id)
        except Exception as exc:
            logger.error("恢复书籍备份失败: %s", exc)
            return RestoreResult(False, backup_id, recovery_snapshot=recovery_id, reason=str(exc))
        finally:
            for lease in reversed(leases):
                lease.release()

    def _merge_unrestored_publications(
        self, recovery_dir: Path, restored_artifacts: frozenset[str]
    ) -> None:
        """Retain known receipts for artifacts outside the restored snapshot."""
        from ..infrastructure.atomic_file import write_json_atomic
        from .book_glossary_store import BookGlossaryStore
        from .format_receipts import RECEIPT_FILENAME

        receipt_path = self.context.directory / RECEIPT_FILENAME
        previous_path = recovery_dir / RECEIPT_FILENAME
        fields = ("upgrade_id", "published_format", "published_schema", "published_digest")

        def read(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
            raw: dict[str, Any] = (
                json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            )
            artifacts: dict[str, Any] = dict(raw.get("artifacts", {}))
            if raw.get("published_format"):
                artifacts[raw["published_format"]] = {key: raw[key] for key in fields if key in raw}
            return raw, artifacts

        with BookGlossaryStore(receipt_path).publication_lock():
            previous, known_artifacts = read(previous_path)
            current, artifacts = read(receipt_path)
            retained = {
                name: receipt
                for name, receipt in known_artifacts.items()
                if name not in restored_artifacts
            }
            if retained:
                artifacts.update(retained)
                root_name = previous.get("published_format")
                root = (
                    retained[root_name]
                    if root_name in retained
                    else {key: current[key] for key in fields if key in current}
                )
                if not root:
                    root = next(reversed(retained.values()))
                write_json_atomic(receipt_path, {**root, "artifacts": artifacts})
            self._sync_publication_receipt()

    def _sync_publication_receipt(self) -> None:
        from .format_receipts import (
            _publish_manifest_receipt,  # pyright: ignore[reportPrivateUsage]
            read_publication,
        )

        receipt = read_publication(self.context.directory) or {
            "upgrade_id": "",
            "published_format": "",
            "published_schema": 0,
            "published_digest": "",
        }
        _publish_manifest_receipt(self.context.directory, receipt)

    @staticmethod
    def _retain_term_attempts(source: Path, destination: Path) -> None:
        """Merge paid receipts into the staged restore before it can become active.

        Conflicting revision slots stay occupied; retain the other receipt under
        a deterministic audit key as well. Never mutate the backup itself.
        """
        from ..infrastructure.book_runtime_store import BookRuntimeStore

        with BookRuntimeStore(destination):
            pass  # Bring legacy staged schemas forward before merging receipts.
        with closing(sqlite3.connect(str(destination))) as writer, writer:

            def mark_unknown(reason: str) -> None:
                writer.execute(
                    "INSERT OR REPLACE INTO runtime_meta(key,value) "
                    "VALUES('term_attempts_recovery_error',?)",
                    (f"费用凭证无法核验，自动增强及付费已暂停；请核对恢复快照：{reason}",),
                )

            try:
                reader = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)
            except (sqlite3.Error, OSError) as exc:
                mark_unknown(str(exc))
                return
            with closing(reader):
                try:
                    # A second restore must not erase previously unknown fees.
                    prior_error = reader.execute(
                        "SELECT value FROM runtime_meta WHERE key='term_attempts_recovery_error'"
                    ).fetchone()
                    cursor = reader.execute(
                        "SELECT slot,row_id,run_id,attempt_key,created_at FROM term_attempts"
                    )
                except sqlite3.Error as exc:
                    mark_unknown(str(exc))
                    return
                if prior_error:
                    writer.execute(
                        "INSERT OR REPLACE INTO runtime_meta(key,value) "
                        "VALUES('term_attempts_recovery_error',?)",
                        (str(prior_error[0]),),
                    )
                while True:
                    try:
                        rows = cursor.fetchmany(512)
                    except sqlite3.Error as exc:
                        mark_unknown(str(exc))
                        return
                    if not rows:
                        break
                    for row in rows:
                        existing = writer.execute(
                            "SELECT slot,row_id,run_id,attempt_key,created_at FROM term_attempts WHERE slot=?",
                            (row[0],),
                        ).fetchone()
                        if existing == row:
                            continue
                        if existing is not None:
                            audit_key = hashlib.sha256(json.dumps(row).encode()).hexdigest()
                            row = (f"retained:{audit_key}", *row[1:])
                        writer.execute("INSERT OR IGNORE INTO term_attempts VALUES(?,?,?,?,?)", row)

    def _publish_backup(
        self,
        directory: Path,
        manifest: Mapping[str, Any],
        *,
        rollback: bool = False,
        retain_attempts_from: Path | None = None,
    ) -> frozenset[str]:
        from ..infrastructure.atomic_file import write_bytes_atomic

        if BODY_MAPPING in manifest["files"]:
            from ..infrastructure.mapping_repository import (
                publish_mapping_file_update,  # pyright: ignore[reportUnknownVariableType]
            )

            if self.context.mapping_dir is None:
                raise ValueError("备份正文类型与当前书籍不符")
            publish_mapping_file_update(
                self.context.mapping_dir,
                "content_mapping.json",
                json.loads((directory / BODY_MAPPING).read_text(encoding="utf-8")),
            )
        elif rollback and self.context.mapping_dir is not None:
            # A missing legacy body can be repaired, but must stay absent on rollback.
            (self.context.mapping_dir / "content_mapping.json").unlink(missing_ok=True)
        if BODY_TARGET in manifest["files"]:
            body = self._body_path()
            if body is None:
                raise ValueError("当前书籍没有可恢复的译文路径")
            write_bytes_atomic(body, (directory / BODY_TARGET).read_bytes())
        body_target = self._body_path()
        if manifest.get("body_target_present") is False and body_target is not None:
            body_target.unlink(missing_ok=True)
        if self.context.kind == "clipboard":
            internal_name = (
                BODY_RECOVERY_TARGET if BODY_RECOVERY_TARGET in manifest["files"] else BODY_TARGET
            )
            if internal_name in manifest["files"]:
                write_bytes_atomic(
                    self.context.directory / "clipboard_target.txt",
                    (directory / internal_name).read_bytes(),
                )
            elif rollback:
                (self.context.directory / "clipboard_target.txt").unlink(missing_ok=True)
        if BODY_SOURCE in manifest["files"]:
            write_bytes_atomic(
                self.context.directory / "clipboard_source.txt",
                (directory / BODY_SOURCE).read_bytes(),
            )
        elif rollback and self.context.kind == "clipboard":
            (self.context.directory / "clipboard_source.txt").unlink(missing_ok=True)
        database = self.context.runtime_db_path
        database_name = database.name
        if database_name in manifest["files"]:
            with tempfile.TemporaryDirectory(dir=database.parent) as scratch:
                staged = Path(scratch) / database_name
                if manifest.get("raw_database") and rollback:
                    shutil.copyfile(directory / database_name, staged)
                else:
                    self._copy_database(directory / database_name, staged)
                if retain_attempts_from is not None:
                    self._retain_term_attempts(retain_attempts_from, staged)
                for suffix in ("-wal", "-shm", "-journal"):
                    database.with_name(database_name + suffix).unlink(missing_ok=True)
                os.replace(staged, database)
                if manifest.get("raw_database") and rollback:
                    for suffix in ("-wal", "-journal"):
                        name = database_name + suffix
                        if name in manifest["files"]:
                            shutil.copyfile(directory / name, database.with_name(name))
        elif rollback:
            for suffix in ("", "-wal", "-shm", "-journal"):
                database.with_name(database_name + suffix).unlink(missing_ok=True)
        else:
            raise ValueError("备份缺少运行数据库")
        destinations = {
            GLOSSARY_FILENAME: self.context.glossary_path,
            self.context.state_path.name: self.context.state_path,
        }
        receipt = self.context.directory / "format_publication.json"
        if receipt.name in manifest["files"]:
            destinations[receipt.name] = receipt
        else:
            receipt.unlink(missing_ok=True)
        previous_path = self.context.glossary_store().previous_path
        if previous_path.name in manifest["files"]:
            destinations[previous_path.name] = previous_path
        from .candidate_store import CandidateStore

        candidates_path = CandidateStore(self.context.directory).candidates_path
        if candidates_path.name in manifest["files"]:
            destinations[candidates_path.name] = candidates_path
        for optional_path in (previous_path, candidates_path):
            if optional_path.name not in manifest["files"]:
                optional_path.unlink(missing_ok=True)
        for name in manifest["files"]:
            if name.startswith("history/"):
                destinations[name] = self.context.history_dir / name[len("history/") :]
            elif rollback and name.startswith("publication_pending/"):
                destinations[name] = self.context.directory / name[len("publication_pending/") :]
        # 清单先准备，规则最后发布；任何失败由恢复快照回退。
        for name in sorted(destinations, key=lambda item: item == GLOSSARY_FILENAME):
            target = destinations[name]
            if rollback and name not in manifest["files"]:
                target.unlink(missing_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(target, (directory / name).read_bytes())
        retained_preparations = {
            target.resolve()
            for name, target in destinations.items()
            if name.startswith("publication_pending/")
        }
        for pending in (
            self.context.directory / "format_upgrade_pending.json",
            *self.context.directory.glob("format_write_*.pending.json"),
        ):
            if pending.resolve() not in retained_preparations:
                pending.unlink(missing_ok=True)
        expected_history = {
            target.resolve() for name, target in destinations.items() if name.startswith("history/")
        }
        if self.context.history_dir.exists():
            for path in self.context.history_dir.rglob("*"):
                if path.is_file() and path.resolve() not in expected_history:
                    path.unlink()
        return frozenset(
            (
                previous_path.name,
                candidates_path.name,
                *(path.name for path in destinations.values()),
            )
        )

    # ── 兼容副本 ────────────────────────────────

    def export_legacy_copy(
        self,
        destination: Path | str,
        *,
        project_id: str,
        source_path: Path | None = None,
        target_path: Path | None = None,
        source_text: str = "",
        target_text: str = "",
        candidate_language: str = "",
    ) -> LegacyExportResult:
        """导出旧版可用的独立目录；不覆盖 canonical。"""
        destination = Path(destination)
        source_path = source_path or self.context.source_path
        if self.context.mapping_dir is not None and (
            source_path is None or not source_path.is_file()
        ):
            raise ValueError("EPUB兼容副本需要原始EPUB文件，请先恢复或重新关联原文文件")
        if destination.resolve().is_relative_to(self.context.directory.resolve()):
            raise ValueError("兼容副本必须写入独立目录，不能覆盖当前书籍目录")
        destination.mkdir(parents=True, exist_ok=True)
        if any(destination.iterdir()):
            raise ValueError("兼容副本目录必须为空，避免覆盖已有文件")
        document = self.context.glossary_store().load()
        if document is None:
            raise ValueError(
                f"本书术语表不可读，无法导出兼容副本："
                f"{self.context.glossary_store().corrupt_error or '文件不存在'}"
            )
        from .candidate_store import CANDIDATES_FILENAME, CandidateStore

        candidate_store = CandidateStore(self.context.directory)
        candidates = candidate_store.load()
        if candidates is None and (
            candidate_store.corrupt_error or candidate_store.unsupported_error
        ):
            raise ValueError(
                f"候选不可读，未导出：{candidate_store.unsupported_error or candidate_store.corrupt_error}"
            )
        candidate_payload = candidates.to_legacy_dict(candidate_language) if candidates else None
        legacy_payload = {
            "schema_version": 1,
            "book_id": "",
            "revision": document.revision,
            "entities": [entity.to_dict() for entity in document.entities],
        }
        glossary_path = destination / f"{project_id}.book_glossary.json"
        glossary_path.write_text(
            json.dumps(legacy_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        source_name = source_path.name if source_path else f"{project_id}_原文.txt"
        target_name = target_path.name if target_path else f"{project_id}_译文.txt"
        if source_name == target_name:
            raise ValueError("原文和译文文件名不能相同")
        legacy_source = destination / source_name
        if source_path and source_path.is_file() and source_path.suffix.lower() == ".epub":
            shutil.copy2(source_path, legacy_source)
        else:
            legacy_source.write_text(source_text, encoding="utf-8")
        legacy_mapping = None
        if self.context.mapping_dir is not None:
            from ..infrastructure import mapping_repository
            from ..infrastructure.mapping_repository import (
                resolve_mapping_file,
            )

            legacy_mapping = destination / "mapping"
            legacy_mapping.mkdir()
            payload = mapping_repository.read_content_mapping_snapshot(self.context.mapping_dir)
            entries = sorted(
                payload["content_mappings"].values(), key=lambda item: int(item["line_number"])
            )
            sources, targets = source_text.split("\n"), target_text.split("\n")
            if len(sources) != len(entries) or len(targets) != len(entries):
                raise ValueError("正文与EPUB映射行数不一致，未生成兼容项目")
            for index, entry in enumerate(entries):
                entry["original_text"] = sources[index]
                entry["translated_text"] = targets[index]
            payload.setdefault("project_info", {})["original_file"] = str(legacy_source)
            (legacy_mapping / "content_mapping.json").write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8"
            )
            for filename in ("images.json", "format_info.json"):
                source = resolve_mapping_file(self.context.mapping_dir, filename)
                if source.exists():
                    shutil.copy2(source, legacy_mapping / filename)
            # Image assets are independent of the current book's mutable storage.
            for asset_directory in ("assets", "images", "translated_images"):
                source = self.context.mapping_dir / asset_directory
                if source.is_dir():
                    shutil.copytree(source, legacy_mapping / asset_directory)
            (legacy_mapping / "book_glossary.json").write_text(
                json.dumps(legacy_payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        project_payload: dict[str, object] = {
            "schema_version": 2,
            "project_id": project_id,
            "source_path": str(destination / source_name),
            "source_fingerprint": "",
            "file_type": "epub" if legacy_mapping else "txt",
            "mapping_dir": str(legacy_mapping) if legacy_mapping else "",
            "original_lines": source_text.split("\n"),
            "translated_lines": target_text.split("\n"),
            "manually_edited_indices": [],
            "failed_indices": [],
            "completed_indices": [],
            "status": "pending",
            "last_operation_status": "succeeded",
            "last_error": None,
            "retry_counts": {},
            "model_snapshot": {},
            "image_translation_done": False,
            "image_translation_failed": False,
            "export_records": [],
            "save_status": "unsaved",
            "created_at": _utc_now(),
            "last_opened_at": _utc_now(),
            "last_saved_at": "",
        }
        project_path = destination / f"{project_id}.json"
        project_path.write_text(
            json.dumps(project_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        exported = [glossary_path.name, project_path.name, source_name]
        if candidate_payload is not None:
            candidate_dir = legacy_mapping or destination / f"{project_id}.terms"
            candidate_dir.mkdir(parents=True, exist_ok=True)
            (candidate_dir / CANDIDATES_FILENAME).write_text(
                json.dumps(candidate_payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            exported.append(
                (candidate_dir / CANDIDATES_FILENAME).relative_to(destination).as_posix()
            )
        if legacy_mapping:
            exported.append(legacy_mapping.name)
        if target_text:
            legacy_target = destination / target_name
            legacy_target.write_text(target_text, encoding="utf-8")
            exported.append(legacy_target.name)
        return LegacyExportResult(
            destination=destination,
            glossary_path=glossary_path,
            project_path=project_path,
            exported_files=tuple(exported),
            notes=(
                "兼容副本可编辑规则和正文，但增强模式、待办与数据库引用不会带回旧版。",
                "候选仅导出所选语言的建议值和状态；草稿来源、多语言状态、采用意图与回执不进入旧版副本。",
            ),
        )

    # ── 外部修改导入 ────────────────────────────

    def preview_external_changes(self, glossary_path: Path) -> ExternalChangePreview:
        """免费预览外部词表差异；不写任何文件。"""
        if not glossary_path.exists():
            return ExternalChangePreview(glossary_readable=False, reason="外部术语文件不存在")
        try:
            content = glossary_path.read_bytes()
            raw: object = json.loads(content.decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("外部术语文件顶层结构无效")
            external = BookGlossaryDocument.from_dict(cast(dict[str, object], raw))
        except UnsupportedBookGlossaryVersion as exc:
            return ExternalChangePreview(glossary_readable=False, reason=f"外部术语版本过新：{exc}")
        except Exception as exc:  # noqa: BLE001
            return ExternalChangePreview(glossary_readable=False, reason=f"外部术语不可读：{exc}")
        store = self.context.glossary_store()
        current_document = store.load()
        if current_document is None:
            return ExternalChangePreview(
                glossary_readable=False,
                reason=f"本书术语表不可读：{store.unsupported_error or store.corrupt_error or '文件不存在'}",
            )
        current = {rule.key: rule for entity in current_document.entities for rule in entity.rules}
        incoming = {rule.key: rule for entity in external.entities for rule in entity.rules}
        differences: list[str] = []
        changes: list[ExternalRuleChange] = []
        for key in sorted(current.keys() | incoming.keys()):
            old, new = current.get(key), incoming.get(key)
            if (
                old is not None
                and new is not None
                and (old.target, old.target_match_mode, frozenset(old.target_variants), old.status)
                == (new.target, new.target_match_mode, frozenset(new.target_variants), new.status)
            ):
                continue
            changes.append(ExternalRuleChange(key, old, new))
            if new is None:
                differences.append(
                    f"删除 [{key[1]}] {key[0]} → {old.target if old else ''}（仅向后生效）"
                )
            elif old is None:
                differences.append(f"新增 [{key[1]}] {key[0]} → {new.target}（{new.status}）")
            else:
                differences.append(
                    f"修改 [{key[1]}] {key[0]}：{old.target} → {new.target}；"
                    f"变体 {old.target_variants} → {new.target_variants}；"
                    f"匹配 {old.target_match_mode.value} → {new.target_match_mode.value}；"
                    f"状态 {old.status} → {new.status}"
                )
        return ExternalChangePreview(
            rule_differences=tuple(differences),
            revision=current_document.revision,
            external_digest=hashlib.sha256(content).hexdigest(),
            changes=tuple(changes),
        )

    def import_external_changes(
        self,
        glossary_path: Path,
        *,
        runtime: BookRuntimeStore | None = None,
        accept: bool = False,
        preview: ExternalChangePreview | None = None,
        global_rules: Sequence[GlossaryRule] = (),
        rows: Sequence[PlanRow] = (),
        current_global_rules: Callable[[], Sequence[GlossaryRule]] | None = None,
    ) -> ExternalImportResult:
        """按统一规则提交导入外部规则差异；未知语言不猜、不自动学习。"""
        from ..infrastructure.term_snapshot_codec import CanonicalRuleEncoder
        from .term_rule_changes import prepare_rule_transition, rule_catalog

        preview = preview or self.preview_external_changes(glossary_path)
        if not preview.glossary_readable:
            return ExternalImportResult(False, reason=preview.reason)
        if not preview.has_differences:
            return ExternalImportResult(True, changed_rules=0, reason="没有规则差异")
        if not accept:
            return ExternalImportResult(False, reason="需要用户明确确认")
        if runtime is None:
            return ExternalImportResult(
                False, reason="运行库不可用，未导入规则；请先恢复术语元数据。"
            )
        if _sha256_file(glossary_path) != preview.external_digest:
            return ExternalImportResult(False, reason="外部文件在预览后已变化，请重新预览。")
        global_rules = tuple(global_rules)
        global_digest = CanonicalRuleEncoder().encode(global_rules).digest
        pin = f"external-import-{uuid.uuid4().hex}"

        def _transform(document: BookGlossaryDocument) -> BookGlossaryDocument:
            entities = document.entities
            for change in preview.changes:
                rule = change.after
                if rule is None:
                    entities = remove_alias_rule(
                        entities, source=change.key[0], language=change.key[1]
                    )
                else:
                    entities = upsert_alias_rule(
                        entities,
                        source=rule.source,
                        target=rule.target,
                        language=rule.target_language,
                        origin="external_import",
                        match_mode=rule.target_match_mode,
                        variants=rule.target_variants,
                        status=rule.status,
                    )
            changed = document.with_entities(entities)
            encoded = CanonicalRuleEncoder().encode(rule_catalog(global_rules, changed))
            runtime.put_prepare_token(pin, "rule_snapshot", {"digest": encoded.digest})
            updated = prepare_rule_transition(
                document,
                changed,
                global_rules=global_rules,
                runtime=runtime,
                rows=rows,
            )
            if not updated.consistency.last_observed_effective_rules_ref:
                node, _ = runtime.import_encoded_snapshot(encoded)
                updated = replace(
                    updated,
                    consistency=replace(
                        updated.consistency,
                        last_observed_effective_rules_ref=node.digest,
                    ),
                )
            if current_global_rules is not None and (
                CanonicalRuleEncoder().encode(current_global_rules()).digest != global_digest
            ):
                raise BookStateConflict("全局规则在准备期间已变化，请重新预览。")
            return replace(
                updated,
                consistency=replace(
                    updated.consistency,
                    last_observed_global_digest=global_digest,
                    requires_full_check=True,
                ),
            )

        mutation = BookStateMutation(self.context.glossary_store(), runtime)
        try:
            mutation.commit(_transform, expected_revision=preview.revision, require_runtime=True)
        except (OSError, ValueError, RuntimeError) as exc:
            return ExternalImportResult(False, reason=f"外部规则未发布：{exc}")
        try:
            runtime.delete_prepare_token(pin)
        except RuntimeError:
            logger.warning("外部导入已提交，准备凭证待清理：%s", pin)
        return ExternalImportResult(True, changed_rules=len(preview.rule_differences))


# ── 旧消费 JSON 流式迁移 ─────────────────────


class _LegacyJSON:
    """Incremental reader for a JSON array or its legacy object wrapper."""

    def __init__(self, stream: TextIO, chunk_size: int) -> None:
        self.stream = stream
        if chunk_size <= 0:
            raise ValueError("chunk_size 必须大于零")
        self.chunk_size = chunk_size
        self.buffer = ""
        self.position = 0
        self.decoder = json.JSONDecoder()

    def _fill(self) -> bool:
        chunk = self.stream.read(self.chunk_size)
        self.buffer = self.buffer[self.position :] + chunk
        self.position = 0
        return bool(chunk)

    def peek(self) -> str:
        while True:
            while self.position < len(self.buffer):
                char = self.buffer[self.position]
                if char not in " \t\r\n":
                    return char
                self.position += 1
            if not self._fill():
                return ""

    def take(self, expected: str) -> None:
        if self.peek() != expected:
            raise ValueError(f"旧消费文件缺少 {expected}")
        self.position += 1

    def value(self) -> object:
        self.peek()
        while True:
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
            except json.JSONDecodeError:
                if not self._fill():
                    raise
            else:
                if end == len(self.buffer) or self.buffer[end] in ".eE+-0123456789":
                    if self._fill():
                        continue
                    self.position = end
                    return value
                self.position = end
                return value

    def members(self, opening: str, closing: str) -> Iterator[None]:
        self.take(opening)
        if self.peek() != closing:
            while True:
                yield
                if self.peek() == closing:
                    break
                self.take(",")
        self.take(closing)

    def skip(self) -> None:
        char = self.peek()
        if char in ("{", "["):
            for _ in self.members(char, "}" if char == "{" else "]"):
                if char == "{":
                    self.value()
                    self.take(":")
                self.skip()
        else:
            self.value()


def iter_json_array(path: Path, *, chunk_size: int = 1 << 20) -> Iterator[object]:
    """Stream array members with bounded buffering."""
    with path.open(encoding="utf-8-sig") as stream:
        reader = _LegacyJSON(stream, chunk_size)
        for _ in reader.members("[", "]"):
            yield reader.value()
        if reader.peek():
            raise ValueError("旧消费数组后有多余内容")


def iter_legacy_usage_rows(path: Path) -> Iterator[dict[str, object]]:
    """Stream the legacy top-level array or the array in its rows field."""
    if not path.exists():
        return
    with path.open(encoding="utf-8-sig") as stream:
        reader = _LegacyJSON(stream, 1 << 16)
        if reader.peek() == "[":
            for _ in reader.members("[", "]"):
                value = reader.value()
                if isinstance(value, dict):
                    yield cast(dict[str, object], value)
        else:
            for _ in reader.members("{", "}"):
                key = reader.value()
                reader.take(":")
                if key == "rows" and reader.peek() == "[":
                    for _ in reader.members("[", "]"):
                        value = reader.value()
                        if isinstance(value, dict):
                            yield cast(dict[str, object], value)
                else:
                    reader.skip()
        if reader.peek():
            raise ValueError("旧消费文件后有多余内容")


LEGACY_USAGE_FILENAME = "term_rule_usage.json"


def legacy_usage_fingerprint(path: Path) -> str:
    """Read the recorded fingerprint without loading the rows array."""
    try:
        with path.open(encoding="utf-8-sig") as stream:
            reader = _LegacyJSON(stream, 1 << 16)
            if reader.peek() == "{":
                for _ in reader.members("{", "}"):
                    key = reader.value()
                    reader.take(":")
                    if key == "source_fingerprint":
                        value = reader.value()
                        return value if isinstance(value, str) else ""
                    reader.skip()
    except (OSError, ValueError):
        pass
    return ""


@dataclass(frozen=True, slots=True)
class LegacyUsageImportResult:
    """旧消费索引的一次性导入结果（幂等、可重复调用）。"""

    imported: int = 0
    skipped: int = 0
    reason: str = ""

    @property
    def migrated(self) -> bool:
        return self.imported > 0


def import_legacy_usage(
    context: BookContext,
    *,
    row_ids: Sequence[str],
    language: str = "",
    runtime: BookRuntimeStore | None = None,
    source_fingerprint: str = "",
) -> LegacyUsageImportResult:
    """把旧 ``term_rule_usage.json`` 并入 SQLite 消费索引（S1-5）。

    只在本书尚未写入任何消费记录时执行一次：旧文件按数组/对象两种形态流式
    读取，行号映射到当前行身份；越界行与损坏条目跳过并计数，不把旧索引当
    权威规则来源。旧文件记录了原指纹且与当前原文不一致时整份跳过，避免把
    消费归属到错误行。导入不会调用 API、不写正文、不产生新的费用记录。
    传入 ``runtime`` 时复用调用方连接，否则临时打开并在结束后关闭。
    """
    from ..infrastructure.book_runtime_store import UsageRecord
    from ..infrastructure.term_snapshot_codec import (
        CanonicalRuleEncoder,
        build_snapshot_node,
    )
    from .glossary_activity import decode_rules

    legacy_path = context.glossary_path.parent / LEGACY_USAGE_FILENAME
    if not legacy_path.exists():
        return LegacyUsageImportResult(reason="没有旧消费索引。")
    recorded = legacy_usage_fingerprint(legacy_path)
    if not recorded:
        # 数组形态/缺指纹的旧文件无法证明对应当前原文，按行号导入会错配消费归属。
        return LegacyUsageImportResult(reason="旧消费索引缺少原指纹，已跳过以避免错配行。")
    if source_fingerprint and recorded != source_fingerprint:
        return LegacyUsageImportResult(reason="旧消费索引来自不同原文内容，已跳过。")
    store = context.runtime_store() if runtime is None else runtime
    usage: list[UsageRecord] = []
    skipped = 0
    try:
        if store.usage_count() > 0:
            return LegacyUsageImportResult(reason="已有数据库消费索引，无需导入旧文件。")
        encoder = CanonicalRuleEncoder()
        nodes: list[SnapshotNode] = []
        node_by_digest: dict[str, SnapshotNode] = {}
        for row in iter_legacy_usage_rows(legacy_path):
            index = row.get("index")
            payload = row.get("rules")
            batch_id = row.get("batch_id")
            row_language = row.get("language")
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                or index >= len(row_ids)
                or not isinstance(payload, str)
                or not isinstance(batch_id, str)
                or not isinstance(row_language, str)
            ):
                skipped += 1
                continue
            if language and normalize_target_language(row_language) != normalize_target_language(
                language
            ):
                skipped += 1
                continue
            try:
                rules = decode_rules(payload)
            except ValueError:
                skipped += 1
                continue
            encoded = encoder.encode(rules)
            node = build_snapshot_node(encoded)
            if node.digest not in node_by_digest:
                node_by_digest[node.digest] = node
                nodes.append(node)
            raw_hits = row.get("hits")
            hits: tuple[str, ...] = ()
            if isinstance(raw_hits, list):
                hits = tuple(item for item in cast(list[object], raw_hits) if isinstance(item, str))
            usage.append(
                UsageRecord(
                    row_id=row_ids[index],
                    language=row_language,
                    batch_id=batch_id,
                    rules_digest=node.digest,
                    hits=hits,
                    row_index=index,
                )
            )
        if not usage:
            return LegacyUsageImportResult(skipped=skipped, reason="旧消费索引没有可用条目。")
        store.save_commit(
            save_token=f"legacy-import-{uuid.uuid4().hex}",
            generation=0,
            output_digest="legacy-import",
            usage=tuple(usage),
            snapshot_nodes=tuple(nodes),
        )
    finally:
        if runtime is None:
            store.close()
    logger.info("已导入旧消费索引 %d 行（跳过 %d 行）", len(usage), skipped)
    return LegacyUsageImportResult(imported=len(usage), skipped=skipped)


__all__ = [
    "LEGACY_USAGE_FILENAME",
    "RECOVERY_PREFIX",
    "UPGRADE_MANIFEST",
    "BookFormatMigration",
    "ExternalChangePreview",
    "ExternalImportResult",
    "LegacyExportResult",
    "LegacyUsageImportResult",
    "RecoveryPreview",
    "RestoreResult",
    "import_legacy_usage",
    "iter_json_array",
    "iter_legacy_usage_rows",
    "legacy_usage_fingerprint",
]
