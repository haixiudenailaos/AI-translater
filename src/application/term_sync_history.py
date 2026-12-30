#!/usr/bin/env python3
"""术语同步历史与撤销日志（总体方案 §4.3、§5.6、§6.3）。

两类记录：

* **元数据标注**（S2）：显式语言标注及其独立 undo/redo，只恢复仍属于该次
  写入值/版本的行；
* **术语变更组**（S3）：一次人工编辑触发的规则/正文扩散组，记录准备与提交
  凭证，供“撤销本次术语同步…”条件恢复。

日志只是撤销依据，不是第二份任务意图或同步队列。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from ..infrastructure.book_runtime_store import BookRuntimeStore
    from .book_glossary_store import BookGlossaryStore
    from .translation_document import TranslationDocument

logger = logging.getLogger(__name__)

HISTORY_FILENAME = "term_sync_history.jsonl"
MAX_HISTORY_ENTRIES = 20
MAX_HISTORY_DAYS = 30
MAX_HISTORY_BYTES = 50 * 1024 * 1024

KIND_ANNOTATION = "metadata_annotation"
KIND_ANNOTATION_UNDO = "metadata_undo"
KIND_ANNOTATION_REDO = "metadata_redo"
KIND_GROUP = "term_group"
KIND_GROUP_UNDO = "term_group_undo"
KIND_GROUP_REDO = "term_group_redo"
ROW_FIELDS = ("rows", "edited_rows", "propagated_rows", "planned_propagated_rows")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class MetadataRowChange:
    """逐行元数据/译文变化；文本字段只在术语组撤销时使用。"""

    row_id: str
    index: int
    before_language: str = ""
    before_source: str = ""
    after_language: str = ""
    after_source: str = ""
    before_revision: int = 0
    after_revision: int = 0
    before_target: str = ""
    after_target: str = ""
    before_edit_revision: int = -1
    after_edit_revision: int = -1
    rule_keys: tuple[str, ...] = ()
    edit_id: str = ""
    restored_edit_revision: int = -1
    cell_undone: bool = False
    cell_revision: int = -1
    cell_metadata_revision: int = -1
    source_sha: str = ""
    target_sha: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "row_id": self.row_id,
            "index": self.index,
            "before_language": self.before_language,
            "before_source": self.before_source,
            "after_language": self.after_language,
            "after_source": self.after_source,
            "before_revision": self.before_revision,
            "after_revision": self.after_revision,
            "before_target": self.before_target,
            "after_target": self.after_target,
            "before_edit_revision": self.before_edit_revision,
            "after_edit_revision": self.after_edit_revision,
            "rule_keys": list(self.rule_keys),
            "edit_id": self.edit_id,
            "restored_edit_revision": self.restored_edit_revision,
            "cell_undone": self.cell_undone,
            "cell_revision": self.cell_revision,
            "cell_metadata_revision": self.cell_metadata_revision,
            "source_sha": self.source_sha,
            "target_sha": self.target_sha,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> MetadataRowChange:
        return cls(
            row_id=str(data.get("row_id", "")),
            index=int(cast(int, data.get("index", 0)) or 0),
            before_language=str(data.get("before_language", "")),
            before_source=str(data.get("before_source", "")),
            after_language=str(data.get("after_language", "")),
            after_source=str(data.get("after_source", "")),
            before_revision=int(cast(int, data.get("before_revision", 0)) or 0),
            after_revision=int(cast(int, data.get("after_revision", 0)) or 0),
            before_target=str(data.get("before_target", "")),
            after_target=str(data.get("after_target", "")),
            before_edit_revision=int(cast(int, data.get("before_edit_revision", -1))),
            after_edit_revision=int(cast(int, data.get("after_edit_revision", -1))),
            rule_keys=tuple(str(x) for x in cast(list[object], data.get("rule_keys", []))),
            edit_id=str(data.get("edit_id", "")),
            restored_edit_revision=int(cast(int, data.get("restored_edit_revision", -1))),
            cell_undone=bool(data.get("cell_undone", False)),
            cell_revision=int(cast(int, data.get("cell_revision", -1))),
            cell_metadata_revision=int(cast(int, data.get("cell_metadata_revision", -1))),
            source_sha=str(data.get("source_sha", "")),
            target_sha=str(data.get("target_sha", "")),
        )


@dataclass(frozen=True, slots=True)
class MetadataAnnotationEntry:
    operation_id: str
    kind: str
    created_at: str
    language: str
    source: str
    rows: tuple[MetadataRowChange, ...] = ()
    related_operation_id: str = ""
    status: str = "committed"

    def to_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "kind": self.kind,
            "created_at": self.created_at,
            "language": self.language,
            "source": self.source,
            "rows": [row.to_dict() for row in self.rows],
            "related_operation_id": self.related_operation_id,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> MetadataAnnotationEntry:
        raw_rows = data.get("rows", [])
        rows: list[MetadataRowChange] = []
        if isinstance(raw_rows, list):
            for item in cast(list[object], raw_rows):
                if isinstance(item, Mapping):
                    rows.append(MetadataRowChange.from_dict(cast(Mapping[str, object], item)))
        return cls(
            operation_id=str(data.get("operation_id", "")),
            kind=str(data.get("kind", KIND_ANNOTATION)),
            created_at=str(data.get("created_at", "")),
            language=str(data.get("language", "")),
            source=str(data.get("source", "")),
            rows=tuple(rows),
            related_operation_id=str(data.get("related_operation_id", "")),
            status=str(data.get("status", "committed")),
        )


@dataclass(frozen=True, slots=True)
class TermChangeGroupEntry:
    """一次人工术语变更组（规则 + 已扩散行）的可撤销记录。"""

    group_id: str
    created_at: str
    status: str
    operation_id: str = ""
    rule_keys: tuple[str, ...] = ()
    rule_changes: tuple[tuple[str, str, str, str], ...] = ()
    edited_rows: tuple[MetadataRowChange, ...] = ()
    propagated_rows: tuple[MetadataRowChange, ...] = ()
    source_language: str = ""
    related_group_id: str = ""
    failure_reason: str = ""
    journal_phase: str = "effects"
    absorbed_edit_ids: tuple[str, ...] = ()
    rule_before: tuple[dict[str, object], ...] = ()
    rule_after: tuple[dict[str, object], ...] = ()
    book_id: str = ""
    # Prepared patch intents are not effects until the saved row proves them.
    planned_propagated_rows: tuple[MetadataRowChange, ...] = ()
    # Exact prior binding restored by an inverse, including its old write token.
    rule_restored_from: tuple[dict[str, object], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "group_id": self.group_id,
            "created_at": self.created_at,
            "status": self.status,
            "operation_id": self.operation_id,
            "rule_keys": list(self.rule_keys),
            "rule_changes": [list(item) for item in self.rule_changes],
            "edited_rows": [row.to_dict() for row in self.edited_rows],
            "propagated_rows": [row.to_dict() for row in self.propagated_rows],
            "planned_propagated_rows": [row.to_dict() for row in self.planned_propagated_rows],
            "source_language": self.source_language,
            "related_group_id": self.related_group_id,
            "failure_reason": self.failure_reason,
            "journal_phase": self.journal_phase,
            "absorbed_edit_ids": list(self.absorbed_edit_ids),
            "rule_before": list(self.rule_before),
            "rule_after": list(self.rule_after),
            "rule_restored_from": list(self.rule_restored_from),
            "book_id": self.book_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> TermChangeGroupEntry:
        def _rows(key: str) -> tuple[MetadataRowChange, ...]:
            raw = data.get(key, [])
            if not isinstance(raw, list):
                return ()
            parsed: list[MetadataRowChange] = []
            for item in cast(list[object], raw):
                if isinstance(item, Mapping):
                    parsed.append(MetadataRowChange.from_dict(cast(Mapping[str, object], item)))
            return tuple(parsed)

        raw_keys = data.get("rule_keys", [])
        keys: tuple[str, ...] = ()
        if isinstance(raw_keys, list):
            keys = tuple(item for item in cast(list[object], raw_keys) if isinstance(item, str))
        raw_changes = data.get("rule_changes", [])
        changes: list[tuple[str, str, str, str]] = []
        if isinstance(raw_changes, list):
            for item in cast(list[object], raw_changes):
                if not isinstance(item, list):
                    continue
                parts = [part for part in cast(list[object], item) if isinstance(part, str)]
                if len(parts) == 4:
                    changes.append((parts[0], parts[1], parts[2], parts[3]))
        return cls(
            group_id=str(data.get("group_id", "")),
            created_at=str(data.get("created_at", "")),
            status=str(data.get("status", "prepared")),
            operation_id=str(data.get("operation_id", "")),
            rule_keys=keys,
            rule_changes=tuple(changes),
            edited_rows=_rows("edited_rows"),
            propagated_rows=_rows("propagated_rows"),
            planned_propagated_rows=_rows("planned_propagated_rows"),
            source_language=str(data.get("source_language", "")),
            related_group_id=str(data.get("related_group_id", "")),
            failure_reason=str(data.get("failure_reason", "")),
            journal_phase=str(data.get("journal_phase", "effects")),
            absorbed_edit_ids=tuple(
                str(x) for x in cast(list[object], data.get("absorbed_edit_ids", []))
            ),
            rule_before=tuple(cast(list[dict[str, object]], data.get("rule_before", []))),
            rule_after=tuple(cast(list[dict[str, object]], data.get("rule_after", []))),
            rule_restored_from=tuple(
                cast(list[dict[str, object]], data.get("rule_restored_from", []))
            ),
            book_id=str(data.get("book_id", "")),
        )


class _JournalEntry(dict[str, object]):
    """Published entries are replaced, never edited. Reuse their exact JSON lines."""

    @cached_property
    def line(self) -> str:
        return json.dumps(self, ensure_ascii=False)

    @cached_property
    def line_bytes(self) -> int:
        return len(self.line.encode("utf-8")) + 1


@dataclass(slots=True)
class TermSyncHistory:
    """保留最近历史及尚被待办引用的恢复根；只用于撤销/诊断。"""

    directory: Path
    glossary_store: BookGlossaryStore | None = field(default=None, repr=False, kw_only=True)
    _entries: list[_JournalEntry] = field(default_factory=list[_JournalEntry], init=False)
    _load_error: str = field(default="", init=False)
    _signature: tuple[int, ...] | None = field(default=None, init=False)

    @property
    def path(self) -> Path:
        return self.directory / HISTORY_FILENAME

    def _file_signature(self) -> tuple[int, ...] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns

    def _load(self) -> None:
        signature = self._file_signature()
        if signature is not None and signature == self._signature:
            return
        self._entries = []
        self._load_error = ""
        self._signature = None
        if not self.path.exists():
            return
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                if isinstance(item, dict):
                    self._entries.append(_JournalEntry(cast(dict[str, object], item)))
            self._signature = signature
        except (OSError, json.JSONDecodeError) as exc:
            self._load_error = str(exc)
            logger.error("术语同步历史不可读，已保留文件: %s", exc)

    def append(self, entry: Mapping[str, object]) -> None:
        self.append_many((entry,))

    def _compact_entry(
        self, entry: Mapping[str, object], cancelled: Callable[[], bool] | None = None
    ) -> dict[str, object]:
        result = dict(entry)
        for field_name in ROW_FIELDS:
            rows = result.get(field_name)
            if not isinstance(rows, list):
                continue
            rows = cast(list[object], rows)
            if len(rows) <= 256:
                continue
            result.pop(field_name)
            result.update(
                {
                    key.replace("rows", field_name, 1): value
                    for key, value in self._store_annotation_blocks(rows, cancelled).items()
                }
            )
        return result

    @staticmethod
    def _block_refs(entry: Mapping[str, object]) -> Iterable[str]:
        for field_name in ROW_FIELDS:
            yield from (str(ref) for ref in cast(list[object], entry.get(field_name + "_ref", [])))

    def _store_annotation_blocks(
        self, rows: Sequence[object], cancelled: Callable[[], bool] | None = None
    ) -> dict[str, object]:
        from ..infrastructure.atomic_file import write_bytes_atomic

        refs: list[str] = []
        size = 0
        offset = 0
        while offset < len(rows):
            if cancelled is not None and cancelled():
                raise RuntimeError("语言历史准备已停止，未发布标注")
            time.sleep(0.001)
            members = [
                row.to_dict() if isinstance(row, MetadataRowChange) else row
                for row in rows[offset : offset + 512]
            ]
            raw = json.dumps(members, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            while len(raw) > 4 * 1024 * 1024:
                if len(members) <= 1:
                    raise OSError("单行同步历史超过4MiB，不能保存完整撤销凭证")
                members = members[: len(members) // 2]
                raw = json.dumps(members, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            digest = hashlib.sha256(raw).hexdigest()
            payload = zlib.compress(raw)
            path = self.directory / "metadata_blocks" / (digest + ".zlib")
            if not path.exists():
                write_bytes_atomic(path, payload)
            refs.append(digest)
            size += len(payload)
            offset += len(members)
        return {"rows_ref": refs, "rows_count": len(rows), "rows_bytes": size}

    def _expand_entry(self, entry: Mapping[str, object]) -> dict[str, object]:
        result = dict(entry)
        for field_name in ROW_FIELDS:
            if field_name + "_ref" in result:
                block = self._expand_rows(
                    {
                        "rows_ref": result.pop(field_name + "_ref"),
                        "rows_count": result.pop(field_name + "_count", 0),
                    }
                )
                result.pop(field_name + "_bytes", None)
                result[field_name] = block["rows"]
        return result

    def _read_metadata_block(self, digest: str) -> list[object]:
        """Verify and decode one stored block; never trust a reference blindly."""
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise OSError("语言历史分块引用无效")
        try:
            compressed = (self.directory / "metadata_blocks" / (digest + ".zlib")).read_bytes()
            decoder = zlib.decompressobj()
            raw = decoder.decompress(compressed, 4 * 1024 * 1024 + 1)
            if (
                len(raw) > 4 * 1024 * 1024
                or not decoder.eof
                or hashlib.sha256(raw).hexdigest() != digest
            ):
                raise ValueError("历史分块摘要或长度不匹配")
            members: object = json.loads(raw)
            if not isinstance(members, list):
                raise ValueError("历史分块条目无效")
            members = cast(list[object], members)
            if len(members) > 512:
                raise ValueError("历史分块条目数无效")
            return members
        except (OSError, ValueError, zlib.error) as exc:
            raise OSError(f"语言历史分块不可读，保留原记录：{exc}") from exc

    def _expand_rows(self, entry: Mapping[str, object]) -> dict[str, object]:
        result = dict(entry)
        refs = result.get("rows_ref")
        if not isinstance(refs, list):
            return result
        rows: list[object] = []
        for value in cast(list[object], refs):
            rows.extend(self._read_metadata_block(str(value)))
        if len(rows) != result.get("rows_count"):
            raise OSError("语言历史分块总数不匹配")
        result.pop("rows_ref", None)
        result.pop("rows_count", None)
        result.pop("rows_bytes", None)
        result["rows"] = rows
        return result

    def iter_annotation_rows(
        self, entry: Mapping[str, object], *, cancelled: Callable[[], bool] | None = None
    ) -> Iterator[MetadataRowChange]:
        """Stream one annotation's rows block by block (S2-8 大范围逆操作)。

        不把整份历史条目展开成列表；每块之间检查取消，块摘要/数量仍逐块核验。
        """
        refs = entry.get("rows_ref")
        total = 0
        if isinstance(refs, list):
            for value in cast(list[object], refs):
                if cancelled is not None and cancelled():
                    raise RuntimeError("语言标注逆操作已停止")
                for member in self._read_metadata_block(str(value)):
                    if not isinstance(member, Mapping):
                        raise OSError("语言历史分块条目无效")
                    total += 1
                    yield MetadataRowChange.from_dict(cast(Mapping[str, object], member))
            if total != entry.get("rows_count"):
                raise OSError("语言历史分块总数不匹配")
            return
        inline = entry.get("rows", [])
        if isinstance(inline, list):
            for item in cast(list[object], inline):
                if isinstance(item, Mapping):
                    yield MetadataRowChange.from_dict(cast(Mapping[str, object], item))

    def append_many(
        self,
        entries: Sequence[Mapping[str, object]],
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        if not entries:
            return
        from .glossary_activity import book_lock

        with book_lock(self.path):
            self._prepare_append(entries, cancelled, stage=False)()

    def stage_groups(self, groups: Sequence[TermChangeGroupEntry]) -> Callable[[], bool]:
        """Prepare the journal on a worker. A stale publication must be retried."""
        from .glossary_activity import book_lock

        entries = tuple({**group.to_dict(), "kind": KIND_GROUP} for group in groups)
        with book_lock(self.path):
            return self._prepare_append(entries, None, stage=True)

    def _prepare_append(
        self,
        entries: Sequence[Mapping[str, object]],
        cancelled: Callable[[], bool] | None,
        *,
        stage: bool,
    ) -> Callable[[], bool]:
        from ..infrastructure.atomic_file import stage_bytes, write_text_atomic
        from .glossary_activity import book_lock

        self._load()
        if self._load_error:
            raise OSError(f"同步历史不可读，保留原文件：{self._load_error}")
        signature = self._signature
        added = [dict(entry) for entry in entries]
        roots = self._retention_roots(added)
        next_entries = self._retain_entries(
            [*self._entries, *(self._compact_entry(entry, cancelled) for entry in added)],
            roots=roots,
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        if cancelled is not None and cancelled():
            raise RuntimeError("同步历史准备已停止")
        retained_ids = {str(item.get("operation_id", "")) for item in next_entries}
        expired = any(
            item.get("kind") in (KIND_ANNOTATION, KIND_ANNOTATION_UNDO, KIND_ANNOTATION_REDO)
            and str(item.get("operation_id", "")) not in retained_ids
            for item in self._entries
        )
        old_refs = {str(ref) for item in self._entries for ref in self._block_refs(item)}
        new_refs = {str(ref) for item in next_entries for ref in self._block_refs(item)}
        detached = sorted(old_refs - new_refs)[:1000]
        content = "\n".join(item.line for item in next_entries) + "\n"
        staged = stage_bytes(self.path, content.encode("utf-8")) if stage else None
        if staged is not None:
            content = ""  # No need to retain a second full copy until Tk resumes.

        def publish() -> bool:
            lock = book_lock(self.path)
            if not lock.acquire(blocking=staged is None):
                return False
            try:
                if staged is None:
                    write_text_atomic(self.path, content)
                else:
                    if self._file_signature() != signature:
                        staged.discard()
                        return False
                    try:
                        # The caller can restage in the background. Never sleep
                        # through Windows sharing-violation backoff on Tk.
                        staged.publish(retry=False)
                    except PermissionError:
                        return False
                self._entries = next_entries
                self._signature = self._file_signature()
                if expired:
                    write_text_atomic(
                        self.directory / "annotation_expiration.json",
                        json.dumps({"expired_at": _utc_now()}, ensure_ascii=False),
                    )
                # Never collect blocks before successful manifest replacement.
                for ref in detached:
                    if len(ref) == 64 and all(c in "0123456789abcdef" for c in ref):
                        (self.directory / "metadata_blocks" / (ref + ".zlib")).unlink(
                            missing_ok=True
                        )
                return True
            finally:
                lock.release()

        return publish

    def has_large_metadata(self) -> bool:
        self._load()
        return any(item.get("rows_ref") for item in self._entries)

    def annotation_expiration_notice(self) -> str:
        if (self.directory / "annotation_expiration.json").exists():
            return "部分语言标注历史已过期，不可撤销或重做。"
        return ""

    def gc_metadata_blocks(self) -> int:
        """Idle single-writer cleanup; never collect a block referenced by the journal."""
        from .glossary_activity import book_lock

        with book_lock(self.path):
            self._signature = None
            self._load()
            if self._load_error:
                raise OSError(self._load_error)
            referenced = {str(ref) for item in self._entries for ref in self._block_refs(item)}
            removed = 0
            started = time.monotonic()
            for index, path in enumerate((self.directory / "metadata_blocks").glob("*.zlib")):
                if index >= 1000 or time.monotonic() - started > 0.05:
                    break
                if path.stem not in referenced:
                    path.unlink(missing_ok=True)
                    removed += 1
            return removed

    def _retention_roots(self, added: Sequence[dict[str, object]] = ()) -> set[str]:
        from .book_glossary_store import BookGlossaryStore, book_glossary_dir_path
        from .term_pending_overflow import all_pending

        store = self.glossary_store
        if store is None or store.path != book_glossary_dir_path(self.directory.parent):
            store = BookGlossaryStore.for_directory(self.directory.parent)
        document = store.load()
        if store.path.exists() and document is None:
            raise OSError("本书状态不可读，不能裁剪同步历史")
        # Bind the whole batch against the same validated book used for retention.
        if document is not None:
            for item in added:
                if item.get("kind") not in (KIND_GROUP, KIND_GROUP_UNDO, KIND_GROUP_REDO):
                    continue
                if item.get("book_id") and item["book_id"] != document.book_id:
                    raise OSError("术语组不属于当前书籍，拒绝写入历史")
                item["book_id"] = document.book_id
        return {
            change.change_group
            for change in (
                all_pending(document.consistency, self.directory).values() if document else ()
            )
            if change.change_group
        }

    def _retain_entries(
        self, entries: Sequence[dict[str, object]], *, roots: set[str] | None = None
    ) -> list[_JournalEntry]:
        if roots is None:
            roots = self._retention_roots()
        entries = [
            item if isinstance(item, _JournalEntry) else _JournalEntry(item) for item in entries
        ]
        # 同一日志的 prepared/effects/committed 是替换回执，保留最新状态。
        latest: dict[tuple[str, str], int] = {}
        for index, item in enumerate(entries):
            identity = str(item.get("group_id") or item.get("operation_id") or index)
            key = (str(item.get("kind", "")), identity)
            latest.pop(key, None)
            latest[key] = index
        indices = list(latest.values())
        by_id: dict[str, set[int]] = {}
        for index in indices:
            identity = str(entries[index].get("group_id") or entries[index].get("operation_id"))
            by_id.setdefault(identity, set()).add(index)
        # A family includes the original command and all inverse receipts.
        families: dict[str, list[int]] = {}

        def family(index: int) -> str:
            seen: set[int] = set()
            while index not in seen:
                seen.add(index)
                item = entries[index]
                related = str(
                    item.get("related_group_id") or item.get("related_operation_id") or ""
                )
                parents = by_id.get(related)
                if not parents:
                    return str(item.get("group_id") or item.get("operation_id") or index)
                index = min(parents)
            return str(min(seen))

        for index in indices:
            families.setdefault(family(index), []).append(index)
        pinned: set[str] = set()
        for identity, members in families.items():
            if any(
                entries[i].get("group_id") in roots
                or entries[i].get("status") in ("prepared", "effects", "running", "pending")
                for i in members
            ):
                pinned.add(identity)
        cutoff = datetime.now(timezone.utc) - timedelta(days=MAX_HISTORY_DAYS)

        def fresh(members: list[int]) -> bool:
            for i in members:
                try:
                    stamp = datetime.fromisoformat(str(entries[i].get("created_at", "")))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    if stamp >= cutoff:
                        return True
                except ValueError:
                    # Unknown dates cannot establish expiration.
                    return True
            return False

        def size(members: list[int]) -> int:
            return sum(
                entries[i].line_bytes
                + sum(int(cast(int, entries[i].get(name + "_bytes", 0))) for name in ROW_FIELDS)
                for i in members
            )

        keep = {i for key in pinned for i in families[key]}
        used = sum(size(families[key]) for key in pinned)
        if used > MAX_HISTORY_BYTES:
            raise OSError(
                "未完成或被待办引用的同步历史已达50MiB，请先完成或恢复任务；不能删除凭证。"
            )
        retained = 0
        for identity, members in sorted(
            families.items(), key=lambda pair: max(pair[1]), reverse=True
        ):
            if identity in pinned or not fresh(members):
                continue
            cost = size(members)
            if retained >= MAX_HISTORY_ENTRIES or used + cost > MAX_HISTORY_BYTES:
                break
            keep.update(members)
            retained += 1
            used += cost
        return [entries[index] for index in sorted(keep)]

    def amend_group(self, entry: TermChangeGroupEntry) -> None:
        """Publish a replacement receipt without dropping earlier propagation members."""
        self.record_group(entry)

    def record_annotation(
        self,
        *,
        language: str,
        source: str,
        rows: Sequence[MetadataRowChange],
        kind: str = KIND_ANNOTATION,
        related_operation_id: str = "",
        operation_id: str = "",
        status: str = "committed",
        cancelled: Callable[[], bool] | None = None,
    ) -> MetadataAnnotationEntry:
        entry = MetadataAnnotationEntry(
            operation_id=operation_id or uuid.uuid4().hex,
            kind=kind,
            created_at=_utc_now(),
            language=language,
            source=source,
            rows=tuple(rows),
            related_operation_id=related_operation_id,
            status=status,
        )
        if len(rows) > 256:
            payload = replace(entry, rows=()).to_dict()
            payload.pop("rows", None)
            payload.update(self._store_annotation_blocks(rows, cancelled))
            if cancelled is not None and cancelled():
                raise RuntimeError("语言历史准备已停止，未发布标注")
            self.append(payload)
        else:
            self.append(entry.to_dict())
        return entry

    def annotation_header(self, operation_id: str) -> dict[str, object] | None:
        self._load()
        return next(
            (
                dict(item)
                for item in reversed(self._entries)
                if item.get("operation_id") == operation_id
            ),
            None,
        )

    def metadata_headers(
        self, *, limit: int = 50, statuses: Sequence[str] | None = None
    ) -> list[dict[str, object]]:
        self._load()
        result: list[dict[str, object]] = []
        if limit <= 0:
            return result
        seen: set[str] = set()
        for item in reversed(self._entries):
            if item.get("kind") in (KIND_ANNOTATION, KIND_ANNOTATION_UNDO, KIND_ANNOTATION_REDO):
                operation_id = str(item.get("operation_id", ""))
                if operation_id in seen:
                    continue
                seen.add(operation_id)
                if statuses is not None and item.get("status", "committed") not in statuses:
                    continue
                result.append(dict(item))
                if len(result) >= limit:
                    break
        return result

    def metadata_entries(
        self, *, limit: int = 50, statuses: Sequence[str] | None = None
    ) -> list[MetadataAnnotationEntry]:
        return [
            MetadataAnnotationEntry.from_dict(self._expand_entry(item))
            for item in self.metadata_headers(limit=limit, statuses=statuses)
        ]

    def find(self, operation_id: str) -> dict[str, object] | None:
        self._load()
        for item in reversed(self._entries):
            if item.get("operation_id") == operation_id:
                return self._expand_entry(item)
        return None

    def latest_undoable_annotation(self) -> MetadataAnnotationEntry | None:
        header = self.latest_undoable_annotation_header()
        return MetadataAnnotationEntry.from_dict(self._expand_entry(header)) if header else None

    def latest_redoable_annotation(self) -> MetadataAnnotationEntry | None:
        header = self.latest_redoable_annotation_header()
        return MetadataAnnotationEntry.from_dict(self._expand_entry(header)) if header else None

    def latest_undoable_annotation_header(self) -> dict[str, object] | None:
        """Header only; rows stay in their blocks for streaming consumers."""
        for entry in reversed(self._annotation_heads()):
            if entry.get("kind") in (KIND_ANNOTATION, KIND_ANNOTATION_REDO):
                return dict(entry)
        return None

    def latest_redoable_annotation_header(self) -> dict[str, object] | None:
        for entry in reversed(self._annotation_heads()):
            if entry.get("kind") == KIND_ANNOTATION_UNDO:
                return dict(entry)
        return None

    def _annotation_heads(self) -> list[dict[str, object]]:
        """Use the latest actual write receipt, including repeated undo/redo cycles."""
        self._load()
        roots: dict[str, str] = {}
        heads: dict[str, dict[str, object]] = {}
        for entry in reversed(self.metadata_headers(limit=len(self._entries))):
            operation_id = str(entry.get("operation_id", ""))
            related = str(entry.get("related_operation_id", ""))
            root = roots.get(related, related) or operation_id
            roots[operation_id] = root
            count = entry.get("rows_count", len(cast(list[object], entry.get("rows", []))))
            if count and entry.get("status", "committed") in ("prepared", "effects", "committed"):
                if entry.get("kind") == KIND_ANNOTATION:
                    heads = {
                        key: value
                        for key, value in heads.items()
                        if value.get("kind") != KIND_ANNOTATION_UNDO
                    }
                heads.pop(root, None)
                heads[root] = entry
        return list(heads.values())

    # ── 组记录（S3） ────────────────────────────

    def record_group(self, entry: TermChangeGroupEntry, *, kind: str = KIND_GROUP) -> None:
        payload = entry.to_dict()
        payload["kind"] = kind
        self.append(payload)

    def record_groups(
        self, groups: Sequence[TermChangeGroupEntry], *, cancelled: Callable[[], bool] | None = None
    ) -> None:
        self.append_many(
            tuple({**group.to_dict(), "kind": KIND_GROUP} for group in groups),
            cancelled=cancelled,
        )

    def recover_prepared_groups(
        self, document: TranslationDocument, runtime: BookRuntimeStore, store: BookGlossaryStore
    ) -> int:
        """Complete effect receipts only when durable text/metadata and rules prove them."""
        from .book_state_mutation import find_alias_rule

        book = store.load()
        if book is None:
            return 0
        pending = [
            group
            for group in reversed(self.groups(limit=1000, statuses=("prepared",)))
            if group.status == "prepared" and (not group.book_id or group.book_id == book.book_id)
        ]
        if not pending:
            return 0
        indices = {document.row(i).row_id: i for i in range(document.row_count)}
        # A patch job can stop between UI slices, and a save can persist any
        # prefix. Only the matching durable endpoint proves which intents ran.
        planned_by_row: dict[str, list[tuple[str, MetadataRowChange]]] = {}
        legacy_plans: set[str] = set()
        for group in pending:
            plans = group.planned_propagated_rows
            if (
                not plans
                and group.propagated_rows
                and all(
                    not change.cell_undone
                    and change.before_edit_revision >= 0
                    and change.after_edit_revision == change.before_edit_revision + 1
                    and change.before_revision == change.after_revision
                    for change in group.propagated_rows
                )
            ):
                # Earlier writers stored patch intents directly as effects.
                # Apply the same proof to those records without guessing at
                # legacy changes that lack a complete revision chain.
                legacy_plans.add(group.group_id)
                plans = group.propagated_rows
            for change in plans:
                planned_by_row.setdefault(change.row_id, []).append((group.group_id, change))
        applied_plans: dict[str, list[MetadataRowChange]] = {}
        unresolved: set[str] = set()
        planned_saved = runtime.rows_for_indices(
            indices[row_id] for row_id in planned_by_row if row_id in indices
        )
        for row_id, members in planned_by_row.items():
            members.sort(key=lambda member: member[1].before_edit_revision)
            index = indices.get(row_id)
            row = document.row(index) if index is not None else None
            saved = planned_saved.get(index) if index is not None else None
            source_sha = hashlib.sha256(row.source.encode()).hexdigest() if row else ""
            valid = bool(
                row is not None
                and saved is not None
                and saved.row_id == row_id
                and saved.source_sha == source_sha
                and saved.target_sha == hashlib.sha256(row.target.encode()).hexdigest()
                and saved.edit_revision == row.edit_revision
                and saved.metadata_revision == row.metadata_revision
                and saved.language == row.target_language
            )
            first = members[0][1]
            endpoint = (first.before_target, first.before_edit_revision, first.before_revision)
            endpoints = [endpoint]
            for _group_id, change in members:
                valid = valid and (
                    not change.cell_undone
                    and (not change.source_sha or change.source_sha == source_sha)
                    and (change.before_target, change.before_edit_revision, change.before_revision)
                    == endpoint
                    and change.after_edit_revision == change.before_edit_revision + 1
                    and change.after_revision == change.before_revision
                    and row is not None
                    and change.before_language == row.target_language
                    and change.after_language == row.target_language
                )
                endpoint = (change.after_target, change.after_edit_revision, change.after_revision)
                endpoints.append(endpoint)
            actual = (row.target, row.edit_revision, row.metadata_revision) if row else None
            if not valid or actual not in endpoints:
                unresolved.update(group_id for group_id, _ in members)
                continue
            prefix = endpoints.index(actual)
            for group_id, change in members[:prefix]:
                applied_plans.setdefault(group_id, []).append(change)
        proven_plans = tuple(change for members in applied_plans.values() for change in members)
        recovered = 0
        for group in pending:
            if group.status != "prepared" or (group.book_id and group.book_id != book.book_id):
                continue
            if group.group_id in unresolved:
                continue
            had_plans = bool(group.planned_propagated_rows) or group.group_id in legacy_plans
            group = replace(
                group,
                propagated_rows=(
                    *(() if group.group_id in legacy_plans else group.propagated_rows),
                    *applied_plans.get(group.group_id, ()),
                ),
                planned_propagated_rows=(),
            )
            changes = (*group.edited_rows, *group.propagated_rows)
            if any(c.row_id not in indices for c in changes):
                continue
            stored = runtime.rows_for_indices(indices[c.row_id] for c in changes)
            valid = True
            for c in changes:
                row = document.row(indices[c.row_id])
                saved = stored.get(indices[c.row_id])
                expected_target = c.before_target if c.cell_undone else c.after_target
                expected_edit = c.cell_revision if c.cell_undone else c.after_edit_revision
                expected_metadata = c.cell_metadata_revision if c.cell_undone else c.after_revision
                if (
                    saved is None
                    or saved.row_id != c.row_id
                    or saved.target_sha != hashlib.sha256(row.target.encode()).hexdigest()
                    or saved.source_sha != hashlib.sha256(row.source.encode()).hexdigest()
                    or (c.source_sha and c.source_sha != saved.source_sha)
                    or saved.metadata_revision != expected_metadata
                    or saved.language != row.target_language
                    or not (
                        (row.target == expected_target and saved.edit_revision == expected_edit)
                        or (
                            not c.cell_undone
                            and self.can_rebase_row(
                                c, row.target, saved.edit_revision, extra=(*changes, *proven_plans)
                            )
                        )
                    )
                ):
                    valid = False
                    break
            after: list[dict[str, object]] = []
            for pos, (source, language, _before, target) in enumerate(group.rule_changes):
                found = find_alias_rule(book.entities, source, language)
                value = found[1].to_dict() if found else {}
                if pos < len(group.rule_after):
                    valid = valid and value == group.rule_after[pos]
                else:
                    valid = valid and bool(
                        found
                        and found[1].target == target
                        and found[1].operation_id == group.group_id
                    )
                after.append(value)
            if valid and (changes or group.rule_changes or had_plans):
                self.record_group(
                    replace(
                        group,
                        status="committed" if changes or group.rule_changes else "abandoned",
                        journal_phase="effects",
                        rule_after=tuple(after),
                    )
                )
                recovered += 1
        return recovered

    def can_rebase_row(
        self,
        change: MetadataRowChange,
        target: str,
        revision: int,
        *,
        extra: Sequence[MetadataRowChange] = (),
    ) -> bool:
        """只跨越已记录的组写入；任何普通编辑/ABA/元数据变化都中断凭证链。"""
        self._load()
        latest: dict[tuple[object, object], dict[str, object]] = {}
        for item in self._entries:
            if item.get("kind") in (KIND_GROUP, KIND_GROUP_UNDO, KIND_GROUP_REDO):
                latest[(item.get("kind"), item.get("group_id"))] = item
        changes = list(extra)
        for item in latest.values():
            entry = TermChangeGroupEntry.from_dict(self._expand_entry(item))
            if entry.status == "prepared" or entry.journal_phase != "effects":
                continue
            changes.extend((*entry.edited_rows, *entry.propagated_rows))
        current_target, current_revision = change.after_target, change.after_edit_revision
        for step in sorted(changes, key=lambda c: c.before_edit_revision):
            if (
                step.row_id == change.row_id
                and step.before_edit_revision == current_revision
                and step.before_target == current_target
                and step.before_revision == change.after_revision
                and step.after_revision == change.after_revision
                and step.after_edit_revision > current_revision
            ):
                current_target, current_revision = step.after_target, step.after_edit_revision
            if current_revision == revision:
                return current_target == target
        return False

    def groups(
        self, *, limit: int = 50, statuses: Sequence[str] | None = None
    ) -> list[TermChangeGroupEntry]:
        self._load()
        result: list[TermChangeGroupEntry] = []
        if limit <= 0:
            return result
        seen: set[str] = set()
        for item in reversed(self._entries):
            if item.get("kind") == KIND_GROUP:
                group_id = str(item.get("group_id", ""))
                if group_id in seen:
                    continue
                seen.add(group_id)
                if statuses is not None and item.get("status", "prepared") not in statuses:
                    continue
                entry = TermChangeGroupEntry.from_dict(self._expand_entry(item))
                result.append(entry)
                if len(result) >= limit:
                    break
        return result

    def find_group(self, group_id: str) -> TermChangeGroupEntry | None:
        return self.find_groups((group_id,)).get(group_id)

    def committed_propagation(self, book_id: str) -> dict[str, list[MetadataRowChange]]:
        """Read verified effect receipts as evidence, without deriving any pending work."""
        self._load()
        if self._load_error:
            raise OSError(self._load_error)
        latest: dict[tuple[object, object], dict[str, object]] = {}
        for item in self._entries:
            if item.get("kind") in (KIND_GROUP, KIND_GROUP_UNDO, KIND_GROUP_REDO):
                latest[(item.get("kind"), item.get("group_id"))] = item
        rows: dict[str, list[MetadataRowChange]] = {}
        for item in latest.values():
            if (
                item.get("book_id") != book_id
                or item.get("status") != "committed"
                or item.get("journal_phase") != "effects"
            ):
                continue
            entry = TermChangeGroupEntry.from_dict(self._expand_entry(item))
            for change in entry.propagated_rows:
                if change.source_sha:
                    rows.setdefault(change.row_id, []).append(change)
        return rows

    def find_groups(self, group_ids: Iterable[str]) -> dict[str, TermChangeGroupEntry]:
        wanted = set(group_ids)
        found: dict[str, TermChangeGroupEntry] = {}
        if not wanted:
            return found
        self._load()
        for item in reversed(self._entries):
            if item.get("kind") != KIND_GROUP:
                continue
            group_id = str(item.get("group_id", ""))
            if group_id in wanted:
                found[group_id] = TermChangeGroupEntry.from_dict(self._expand_entry(item))
                wanted.remove(group_id)
                if not wanted:
                    break
        return found

    def _group_last_events(self) -> dict[str, str]:
        """每个术语组最近一次成功的事件类型（撤销/重做）。"""
        self._load()
        events: dict[str, str] = {}
        for item in self._entries:
            kind = item.get("kind")
            if kind not in (KIND_GROUP_UNDO, KIND_GROUP_REDO):
                continue
            if str(item.get("status", "")) != "committed":
                continue
            events[str(item.get("related_group_id", ""))] = str(kind)
        return events

    def pending_inverse(self) -> tuple[TermChangeGroupEntry, str] | None:
        self._load()
        latest: dict[str, dict[str, object]] = {}
        for item in self._entries:
            if item.get("kind") in (KIND_GROUP_UNDO, KIND_GROUP_REDO):
                latest[str(item.get("group_id", ""))] = item
        for item in reversed(list(latest.values())):
            if item.get("status") == "prepared":
                return TermChangeGroupEntry.from_dict(self._expand_entry(item)), str(item["kind"])
        return None

    def rebase_after_inverse(self, receipt: TermChangeGroupEntry) -> None:
        """Advance only a proven A->B->C inverse chain, never a text-only ABA match."""
        for group in self.groups(limit=MAX_HISTORY_ENTRIES):
            if group.group_id == receipt.related_group_id:
                continue
            changed = False
            rule_after = list(group.rule_after)
            for pos, expected in enumerate(rule_after):
                for source, restored in zip(
                    receipt.rule_restored_from, receipt.rule_after, strict=False
                ):
                    if source.get("write_id") and expected == source:
                        rule_after[pos] = restored
                        changed = True
                        break
            rebased: list[MetadataRowChange] = []
            for row in group.edited_rows:
                for restored in (*receipt.edited_rows, *receipt.propagated_rows):
                    if (
                        restored.row_id == row.row_id
                        and restored.after_target == row.after_target
                        and restored.restored_edit_revision >= 0
                        and restored.restored_edit_revision == row.after_edit_revision
                        and restored.after_revision == row.after_revision
                    ):
                        row = replace(row, after_edit_revision=restored.after_edit_revision)
                        changed = True
                rebased.append(row)
            if changed:
                self.record_group(
                    replace(group, edited_rows=tuple(rebased), rule_after=tuple(rule_after))
                )

    def last_group_action(self, group_id: str) -> TermChangeGroupEntry | None:
        self._load()
        for item in reversed(self._entries):
            if item.get("related_group_id") == group_id and item.get("status") == "committed":
                return TermChangeGroupEntry.from_dict(self._expand_entry(item))
        return None

    def latest_undoable_group(self) -> TermChangeGroupEntry | None:
        for entry in self.groups(limit=MAX_HISTORY_ENTRIES):
            action = self.group_for_action(entry.group_id, undo=True)
            if action is not None:
                return action
        return None

    def group_for_action(self, group_id: str, *, undo: bool) -> TermChangeGroupEntry | None:
        """Resolve an explicit root group against the latest committed receipt."""
        original = self.find_group(group_id)
        if original is None or original.status != "committed" or self.pending_inverse() is not None:
            return None
        action = self.last_group_action(group_id)
        event = self._group_last_events().get(group_id)
        if undo:
            return None if event == KIND_GROUP_UNDO else action or original
        return action if event == KIND_GROUP_UNDO else None

    def latest_redoable_group(self) -> TermChangeGroupEntry | None:
        self._load()
        events = self._group_last_events()
        for item in reversed(self._entries):
            group_id = str(item.get("related_group_id", ""))
            if item.get("kind") == KIND_GROUP_UNDO and events.get(group_id) == KIND_GROUP_UNDO:
                return TermChangeGroupEntry.from_dict(self._expand_entry(item))
        return None


__all__ = [
    "HISTORY_FILENAME",
    "KIND_ANNOTATION",
    "KIND_ANNOTATION_REDO",
    "KIND_ANNOTATION_UNDO",
    "KIND_GROUP",
    "KIND_GROUP_REDO",
    "KIND_GROUP_UNDO",
    "MetadataAnnotationEntry",
    "MetadataRowChange",
    "TermChangeGroupEntry",
    "TermSyncHistory",
]
