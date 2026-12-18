#!/usr/bin/env python3
"""Persistence for candidates and occurrences (entity glossary plan §4).

* ``term_candidates.json`` — candidates and human analysis state; atomic
  writes; a rebuild never overwrites human decisions.
* ``term_occurrences.jsonl`` — positions and evidence; fully rebuildable and
  judged stale by source fingerprint + extractor version.

Reading a corrupted candidates file reports the error and preserves the file;
translation continues without it (§4).
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from ..domain.term_candidate import (
    CANDIDATE_EXTRACTOR_VERSION,
    CandidateDocument,
    TermCandidate,
    TermOccurrence,
    UnsupportedCandidateVersion,
)
from ..infrastructure.atomic_file import write_json_atomic

logger = logging.getLogger(__name__)

CANDIDATES_FILENAME = "term_candidates.json"
OCCURRENCES_FILENAME = "term_occurrences.jsonl"
BACKUPS_DIRNAME = "format_backups"
_OCCURRENCE_CACHE_LIMIT = 8
_OCCURRENCE_CACHE_MAX_KEYS = 200_000
_OCCURRENCE_CACHE_MAX_BYTES = 32 * 1024 * 1024
_occurrence_cache_guard = threading.Lock()


@dataclass(frozen=True)
class _OccurrenceCacheEntry:
    signature: tuple[int, int, int, int] | None
    keys: set[tuple[str, int, str]]
    payload_bytes: int

    @property
    def size_bytes(self) -> int:
        return self.payload_bytes + sys.getsizeof(self.keys) + sys.getsizeof(self)


_occurrence_cache: OrderedDict[str, _OccurrenceCacheEntry] = OrderedDict()


def _occurrence_key_bytes(key: tuple[str, int, str]) -> int:
    # Conservatively count shared strings once per key. No object-id index is
    # retained, and normal appends measure only newly added keys.
    return sys.getsizeof(key) + sum(sys.getsizeof(value) for value in key)


def _occurrence_signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns
    except FileNotFoundError:
        return None


def _cache_occurrences(
    path: Path, keys: set[tuple[str, int, str]], payload_bytes: int | None = None
) -> None:
    key = str(path.resolve()).casefold()
    entry = _OccurrenceCacheEntry(
        _occurrence_signature(path),
        keys,
        sum(_occurrence_key_bytes(row) for row in keys) if payload_bytes is None else payload_bytes,
    )
    with _occurrence_cache_guard:
        _occurrence_cache.pop(key, None)
        if len(keys) > _OCCURRENCE_CACHE_MAX_KEYS or entry.size_bytes > _OCCURRENCE_CACHE_MAX_BYTES:
            return
        _occurrence_cache[key] = entry
        _occurrence_cache.move_to_end(key)
        while (
            len(_occurrence_cache) > _OCCURRENCE_CACHE_LIMIT
            or sum(len(row.keys) for row in _occurrence_cache.values()) > _OCCURRENCE_CACHE_MAX_KEYS
            or sum(row.size_bytes for row in _occurrence_cache.values())
            > _OCCURRENCE_CACHE_MAX_BYTES
        ):
            _occurrence_cache.popitem(last=False)


class CandidateStore:
    """Load/save the candidate document and occurrence index for one book."""

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)
        self.candidates_path = self.directory / CANDIDATES_FILENAME
        self.occurrences_path = self.directory / OCCURRENCES_FILENAME
        self.corrupt_error: str = ""
        #: 未来版本只读原因；与 ``corrupt_error`` 互斥。
        self.unsupported_error: str = ""
        # BookActivity reuses one store for many small commits. Cache the
        # last validated document and guard it with the on-disk signature so
        # edits from the UI or another process are still observed.
        self._cached_document: CandidateDocument | None = None
        self._cached_signature: tuple[int, int, int, int] | None = None

    def _file_signature(self) -> tuple[int, int, int, int] | None:
        try:
            stat = self.candidates_path.stat()
            return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns
        except FileNotFoundError:
            return None

    def _cache_published_document(self, document: CandidateDocument) -> None:
        """Cache only documents that a disk reload would return unchanged.

        ``from_dict`` migrates legacy schema-1 suggestions in place. Caching
        such a document directly would hide that migration from later loads.
        """
        legacy_migration = any(
            candidate.suggested_target and not candidate.language_states
            for candidate in document.candidates
        )
        unscoped_repair = not document.suggestion_language and any(
            "" in candidate.language_states for candidate in document.candidates
        )
        if legacy_migration or unscoped_repair:
            self._cached_document = None
            self._cached_signature = None
            return
        self._cached_document = document
        self._cached_signature = self._file_signature()

    # ── 候选文档 ──────────────────────────────────

    def load(self) -> CandidateDocument | None:
        from .glossary_activity import book_lock

        with book_lock(self.candidates_path):
            return self._load()

    def _load(self) -> CandidateDocument | None:
        self.corrupt_error = ""
        self.unsupported_error = ""
        try:
            from .format_receipts import read_publication, resume_publication, validate_publication

            resume_publication(self.directory, path=self.candidates_path)
            signature = self._file_signature()
            if (
                self._cached_document is not None
                and signature is not None
                and signature == self._cached_signature
            ):
                return self._cached_document
            if not self.candidates_path.exists():
                if read_publication(self.directory, artifact=self.candidates_path.name):
                    raise ValueError("已发布的候选文件缺失，请恢复新版备份。")
                self._cached_document = None
                self._cached_signature = None
                return None
            data: object = json.loads(self.candidates_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("候选文件顶层结构无效")
            document = CandidateDocument.from_dict(cast("dict[str, object]", data))
            validate_publication(
                self.directory, self.candidates_path, cast("dict[str, object]", data)
            )
            self._cached_document = document
            self._cached_signature = signature
            return document
        except UnsupportedCandidateVersion as exc:
            # 未来版本只读：禁止沿“损坏→重扫覆盖”路径清空未知字段。
            self.unsupported_error = str(exc)
            self._cached_document = None
            self._cached_signature = None
            logger.error("候选文件版本过新，保持只读: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - 解析/结构错误都按损坏处理
            self.corrupt_error = str(exc)
            self._cached_document = None
            self._cached_signature = None
            logger.error("候选文件 %s 损坏，已保留原文件: %s", self.candidates_path.name, exc)
            return None

    def save(self, document: CandidateDocument) -> None:
        from .glossary_activity import book_lock

        with book_lock(self.candidates_path):
            self._save(document)

    def _save(self, document: CandidateDocument) -> None:
        # Protect recoverable human state on every publish path, including AI batches.
        self.load()
        self._publish_loaded(document)

    def publish_locked(self, document: CandidateDocument) -> None:
        """在调用方已持有本书锁时发布候选文档（不重新加锁）。"""
        self._publish_loaded(document)

    def _publish_loaded(self, document: CandidateDocument) -> None:
        """Publish after a load under the same book lock, without reparsing."""
        if self.unsupported_error:
            raise ValueError("候选文件由更新版本创建，本程序只能只读，不能重扫覆盖。")
        if self.corrupt_error:
            raise ValueError("候选文件损坏，已保留原文件；请先显式恢复备份或确认重建。")
        from .format_receipts import prepare_publication, record_publication, resume_publication

        resume_publication(self.directory, path=self.candidates_path)
        upgrade_id = self._backup_before_schema_upgrade(document)
        prepare_publication(
            self.directory, self.candidates_path, document.to_dict(), upgrade_id=upgrade_id or ""
        )
        write_json_atomic(self.candidates_path, document.to_dict())
        self._cache_published_document(document)
        record_publication(
            self.directory, upgrade_id or "", self.candidates_path, document.schema_version
        )

    def _backup_before_schema_upgrade(self, document: CandidateDocument) -> str | None:
        """首次写 schema 2 前备份旧候选文件与摘要（§7.3）。"""
        if document.schema_version < 2 or not self.candidates_path.exists():
            return
        try:
            current: object = json.loads(self.candidates_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(current, dict):
            return
        version = cast(dict[str, object], current).get("schema_version", 1)
        if isinstance(version, int) and version >= 2:
            return
        backup_dir = self.directory / BACKUPS_DIRNAME
        try:
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / "term_candidates.schema1.json"
            if not backup.exists():
                shutil.copyfile(self.candidates_path, backup)
                logger.warning("候选文件升级前已备份到 %s", backup)
            manifest = backup_dir / "term_candidates.schema1.manifest.json"
            digest = hashlib.sha256(backup.read_bytes()).hexdigest()
            if manifest.exists():
                recorded = json.loads(manifest.read_text(encoding="utf-8"))
                if (
                    not isinstance(recorded, dict)
                    or cast(dict[str, object], recorded).get("sha256") != digest
                ):
                    raise ValueError("候选升级备份摘要不符，已阻止覆盖")
            else:
                write_json_atomic(
                    manifest,
                    {
                        "schema_version": 1,
                        "source_path": str(self.candidates_path),
                        "backup_path": str(backup),
                        "sha256": digest,
                        "size_bytes": backup.stat().st_size,
                    },
                )
            from .book_glossary_store import BookGlossaryStore
            from .format_receipts import prepare_upgrade

            glossary = BookGlossaryStore.for_directory(self.directory).load()
            return prepare_upgrade(
                self.directory,
                {self.candidates_path.name: self.candidates_path},
                book_id=glossary.book_id if glossary else "",
                label="candidate_schema1",
            )
        except OSError as exc:
            raise ValueError(f"候选文件升级备份失败，已阻止覆盖：{exc}") from exc

    def rebuild_corrupt(self, document: CandidateDocument, *, expected_digest: str) -> None:
        """Explicit recovery after confirmation; reject a changed or future primary."""
        from .glossary_activity import book_lock

        with book_lock(self.candidates_path):
            self.load()
            if self.unsupported_error or not self.corrupt_error:
                raise ValueError("候选文件状态已变化，请重新加载")
            if hashlib.sha256(self.candidates_path.read_bytes()).hexdigest() != expected_digest:
                raise ValueError("候选文件在确认后已变化，请重新确认")
            self._preserve_corrupt_file()
            from .format_receipts import restore_publication

            payload = json.dumps(document.to_dict(), ensure_ascii=False, indent=2).encode("utf-8")
            restore_publication(self.directory, self.candidates_path, payload)
            if self.load() is None:
                raise ValueError(self.unsupported_error or self.corrupt_error or "候选重建校验失败")

    def _preserve_corrupt_file(self) -> None:
        backup = self.candidates_path.with_name("term_candidates.corrupt.json")
        suffix = 1
        while backup.exists():
            backup = self.candidates_path.with_name(f"term_candidates.corrupt.{suffix}.json")
            suffix += 1
        # Keep the primary intact if copying fails; never publish over unpreserved data.
        shutil.copyfile(self.candidates_path, backup)
        logger.warning("损坏候选文件已备份为 %s", backup.name)

    def load_preserving_human_state(
        self,
        fresh: CandidateDocument,
        *,
        refresh_local: bool = False,
    ) -> CandidateDocument:
        """Merge a fresh rebuild with stored human decisions, then persist.

        A corrupt stored file blocks ordinary publication. Explicit confirmed
        recovery uses rebuild_corrupt with a digest captured before confirmation.
        """
        return self.rebuild_with_staleness(fresh, refresh_local=refresh_local)[0]

    def rebuild_with_staleness(
        self, fresh: CandidateDocument, *, refresh_local: bool = False
    ) -> tuple[CandidateDocument, str]:
        """Load once, report old generation, merge and publish under one lock."""
        from .glossary_activity import book_lock

        with book_lock(self.candidates_path):
            stored = self.load()
            stale = self.staleness(stored, fresh.source_fingerprint)
            previous = stored
            if refresh_local and stored is not None:
                stored = stored.refresh_machine_channels(fresh.suggestion_language)
            merged = stored.merge_rebuild(fresh) if stored is not None else fresh
            if refresh_local and previous is not None and not stale:
                # An identical local suggestion is the same input for adoption.
                # Keep its revision, and avoid serializing/publishing the whole
                # candidate document when a batch added no new machine evidence.
                old_candidates = {candidate.id: candidate for candidate in previous.candidates}
                candidates: list[TermCandidate] = []
                language = fresh.suggestion_language
                for candidate in merged.candidates:
                    old = old_candidates.get(candidate.id)
                    if old is not None:
                        local = candidate.state_for(language).local_suggestion
                        old_local = old.state_for(language).local_suggestion
                        if local is not None and old_local is not None:
                            stable = replace(local, revision=old_local.revision)
                            if stable == old_local:
                                states = dict(candidate.language_states)
                                states[language] = replace(
                                    candidate.state_for(language), local_suggestion=old_local
                                )
                                candidate = replace(candidate, language_states=states)
                    candidates.append(candidate)
                merged = replace(merged, candidates=tuple(candidates))
                if replace(merged, document_revision=previous.document_revision) == previous:
                    return previous, stale
            self._publish_loaded(merged)
            return merged, stale

    def update_latest(
        self,
        expected: CandidateDocument,
        transform: Callable[[CandidateDocument], CandidateDocument],
    ) -> CandidateDocument:
        """Apply a UI delta to the latest persisted generation under one lock."""
        from .glossary_activity import book_lock

        with book_lock(self.candidates_path):
            latest = self.checked_latest(expected)
            updated = transform(latest)
            self._publish_loaded(updated)
            return updated

    def checked_latest(self, expected: CandidateDocument) -> CandidateDocument:
        """Read and validate under the caller's candidates-file lock."""
        latest = self.load()
        if latest is None:
            if self.unsupported_error:
                raise ValueError("候选文件版本过新，当前程序只能只读")
            if self.corrupt_error:
                raise ValueError("候选文件损坏，请重新扫描后重试")
            latest = expected
        if (latest.source_fingerprint, latest.extractor_version) != (
            expected.source_fingerprint,
            expected.extractor_version,
        ):
            raise ValueError("原文或候选版本已更新，请重新加载后重试")
        return latest

    # ── 过期判断（§4：按原文指纹与提取策略版本） ─────────

    def staleness(self, document: CandidateDocument | None, fingerprint: str) -> str:
        """Return '' (fresh), 'missing', 'stale', or 'corrupt'."""
        if document is None:
            return "corrupt" if self.corrupt_error else "missing"
        if document.source_fingerprint != fingerprint:
            return "stale"
        if document.extractor_version != CANDIDATE_EXTRACTOR_VERSION:
            return "stale"
        return ""

    # ── 出现位置索引（可重建） ────────────────────────

    def write_occurrences(self, occurrences: list[TermOccurrence]) -> None:
        """Atomically replace the JSONL index; failure raises to the caller."""
        from ..infrastructure.atomic_file import write_text_atomic
        from .glossary_activity import book_lock

        with book_lock(self.occurrences_path):
            self.directory.mkdir(parents=True, exist_ok=True)
            payload = "".join(occurrence.to_line() + "\n" for occurrence in occurrences)
            write_text_atomic(self.occurrences_path, payload)
            _cache_occurrences(
                self.occurrences_path,
                {(row.candidate_id, row.line_index, row.origin) for row in occurrences},
            )

    def has_occurrences(self) -> bool:
        signature = _occurrence_signature(self.occurrences_path)
        return signature is not None and signature[1] > 0

    def write_scan_occurrences(
        self,
        scanned: CandidateDocument,
        preserved: CandidateDocument,
        occurrences: list[TermOccurrence],
        *,
        previous: CandidateDocument | None = None,
    ) -> None:
        """Use preserved human IDs and retain translated evidence for this source."""
        from dataclasses import replace

        from .glossary_activity import book_lock

        ids = {candidate.nfc_key: candidate.id for candidate in preserved.candidates}
        remap = {
            candidate.id: ids[candidate.nfc_key]
            for candidate in scanned.candidates
            if candidate.nfc_key in ids
        }
        valid = set(ids.values())
        if previous is not None:
            remap.update(
                {
                    candidate.id: ids[candidate.nfc_key]
                    for candidate in previous.candidates
                    if candidate.nfc_key in ids
                }
            )
        with book_lock(self.occurrences_path):
            translated = (
                [
                    replace(row, candidate_id=remap.get(row.candidate_id, row.candidate_id))
                    for row in self.read_occurrences()
                    if row.origin == "translated"
                    and remap.get(row.candidate_id, row.candidate_id) in valid
                ]
                if previous is not None
                and previous.source_fingerprint == preserved.source_fingerprint
                else []
            )
            self.write_occurrences(
                [
                    *(
                        replace(row, candidate_id=remap.get(row.candidate_id, row.candidate_id))
                        for row in occurrences
                    ),
                    *translated,
                ]
            )

    def read_occurrences(self) -> list[TermOccurrence]:
        if not self.occurrences_path.exists():
            return []
        rows: list[TermOccurrence] = []
        for line in self.occurrences_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            occurrence = TermOccurrence.from_line(line)
            if occurrence is not None:
                rows.append(occurrence)
        return rows

    def append_occurrences(self, occurrences: list[TermOccurrence]) -> None:
        """Append translated-line evidence rows (§7); duplicates skipped.

        The scan index is rewritten wholesale by ``write_occurrences``; this
        append path only adds per-line evidence produced as translations
        succeed, so a crash at most loses unsaved evidence rows.
        """
        if not occurrences:
            return
        from .glossary_activity import book_lock

        path = self.occurrences_path
        cache_key = str(path.resolve()).casefold()
        with book_lock(path):
            signature = _occurrence_signature(path)
            with _occurrence_cache_guard:
                # Take ownership before mutating so a failed append cannot
                # leave a growing entry with stale capacity accounting.
                cached = _occurrence_cache.pop(cache_key, None)
            cache_hit = cached is not None and cached.signature == signature
            existing = (
                cached.keys
                if cached is not None and cache_hit
                else {
                    (row.candidate_id, row.line_index, row.origin)
                    for row in self.read_occurrences()
                }
            )
            payload_bytes = (
                cached.payload_bytes
                if cached is not None and cache_hit
                else sum(_occurrence_key_bytes(row) for row in existing)
            )
            added: set[tuple[str, int, str]] = set()
            lines: list[str] = []
            for occurrence in occurrences:
                key = (occurrence.candidate_id, occurrence.line_index, occurrence.origin)
                if key not in existing and key not in added:
                    added.add(key)
                    lines.append(occurrence.to_line())
            if lines:
                self.directory.mkdir(parents=True, exist_ok=True)
                try:
                    with path.open("a", encoding="utf-8", newline="\n") as stream:
                        stream.write("\n".join(lines) + "\n")
                except BaseException:
                    with _occurrence_cache_guard:
                        _occurrence_cache.pop(cache_key, None)
                    raise
                existing.update(added)
                payload_bytes += sum(_occurrence_key_bytes(row) for row in added)
            _cache_occurrences(path, existing, payload_bytes)


__all__ = [
    "CANDIDATES_FILENAME",
    "OCCURRENCES_FILENAME",
    "CandidateStore",
]
