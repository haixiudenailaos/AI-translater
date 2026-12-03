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
    TermOccurrence,
)
from ..infrastructure.atomic_file import write_json_atomic

logger = logging.getLogger(__name__)

CANDIDATES_FILENAME = "term_candidates.json"
OCCURRENCES_FILENAME = "term_occurrences.jsonl"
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

    # ── 候选文档 ──────────────────────────────────

    def load(self) -> CandidateDocument | None:
        self.corrupt_error = ""
        if not self.candidates_path.exists():
            return None
        try:
            data: object = json.loads(self.candidates_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("候选文件顶层结构无效")
            return CandidateDocument.from_dict(cast("dict[str, object]", data))
        except Exception as exc:  # noqa: BLE001 - 解析/结构错误都按损坏处理
            self.corrupt_error = str(exc)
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

    def _publish_loaded(self, document: CandidateDocument) -> None:
        """Publish after a load under the same book lock, without reparsing."""
        if self.candidates_path.exists() and self.corrupt_error:
            self._preserve_corrupt_file()
        write_json_atomic(self.candidates_path, document.to_dict())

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

        A corrupt stored file is copied to a unique recovery file before the
        fresh document is published. Backup failure prevents publication.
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
            if refresh_local and stored is not None:
                stored = replace(
                    stored,
                    candidates=tuple(
                        replace(c, suggested_target="", suggestion_evidence_count=0)
                        if c.effective_status(fresh.suggestion_language) == "pending"
                        and not (
                            c.ai_confidence
                            or c.category_hint
                            or c.suggested_entity_id
                            or c.suggested_reading
                            or c.suggested_evidence_ids
                        )
                        else c
                        for c in stored.candidates
                    ),
                )
            merged = stored.merge_rebuild(fresh) if stored is not None else fresh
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
