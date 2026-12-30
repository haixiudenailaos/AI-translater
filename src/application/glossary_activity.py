"""Book-local committed evidence and rule-consumption index.

Only commit reducers call this service. Work is serialized off the UI thread;
pending batches are coalesced. No model requests are made here.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ..domain.glossary import GlossaryRule, normalize_target_language
from ..domain.term_candidate import CandidateDocument, TermOccurrence
from ..infrastructure.atomic_file import write_json_atomic, write_text_atomic
from ..infrastructure.project_repository import compute_text_fingerprint
from .glossary_matching import GlossaryMatcher
from .translation_evidence import EvidenceSourceIndex, TranslationEvidenceAligner

if TYPE_CHECKING:
    from .candidate_store import CandidateStore

logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="book-evidence")
_locks_guard = threading.Lock()
_locks: dict[str, threading.RLock] = {}
EVIDENCE_COMPACT_BATCHES = 128
EVIDENCE_COMPACT_BYTES = 1_048_576
_EVIDENCE_CACHE_LIMIT = 8
_EVIDENCE_CACHE_MAX_ROWS = 100_000
_EVIDENCE_CACHE_MAX_BYTES = 64 * 1024 * 1024
_evidence_cache_guard = threading.Lock()


@dataclass(frozen=True)
class _EvidenceCacheEntry:
    fingerprint: str
    snapshot_stat: tuple[int, int, int, int] | None
    journal_stat: tuple[int, int, int, int] | None
    targets: dict[str, dict[int, str]]
    batches: int
    size_bytes: int


_evidence_cache: OrderedDict[str, _EvidenceCacheEntry] = OrderedDict()


def _cache_evidence(key: str, entry: _EvidenceCacheEntry) -> None:
    with _evidence_cache_guard:
        _evidence_cache.pop(key, None)
        if (
            sum(len(lines) for lines in entry.targets.values()) > _EVIDENCE_CACHE_MAX_ROWS
            or entry.size_bytes > _EVIDENCE_CACHE_MAX_BYTES
        ):
            return
        _evidence_cache[key] = entry
        while (
            len(_evidence_cache) > _EVIDENCE_CACHE_LIMIT
            or sum(len(lines) for row in _evidence_cache.values() for lines in row.targets.values())
            > _EVIDENCE_CACHE_MAX_ROWS
            or sum(row.size_bytes for row in _evidence_cache.values()) > _EVIDENCE_CACHE_MAX_BYTES
        ):
            _evidence_cache.popitem(last=False)


def book_lock(path: Path) -> threading.RLock:
    key = str(path.resolve()).casefold()
    with _locks_guard:
        return _locks.setdefault(key, threading.RLock())


@lru_cache(maxsize=2048)
def _execution_fragment(
    source: str, target: str, language: str, mode: str, variants: tuple[str, ...]
) -> str:
    return json.dumps(
        {
            "source": source,
            "target": target,
            "target_language": language,
            "target_match_mode": mode,
            "target_variants": list(variants),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def encode_rules(rules: Sequence[GlossaryRule]) -> str:
    """Preserve the existing wire JSON, serialising unchanged rule values only once."""
    return (
        "["
        + ",".join(
            _execution_fragment(
                r.source, r.target, r.target_language, r.target_match_mode.value, r.target_variants
            )
            for r in rules
        )
        + "]"
    )


def decode_rules(payload: str) -> tuple[GlossaryRule, ...]:
    raw: object = json.loads(payload)
    if not isinstance(raw, list):
        raise ValueError("规则消费记录无效")
    items = cast(list[object], raw)
    if not all(isinstance(item, dict) for item in items):
        raise ValueError("规则消费条目无效")
    return tuple(GlossaryRule.from_mapping(cast(dict[str, object], item)) for item in items)


class BookActivity:
    def __init__(
        self,
        glossary_path: Path,
        source_lines: Sequence[str],
        chapter_ids: Sequence[str] = (),
        usage_sink: object | None = None,
    ) -> None:
        # Flat TXT project files must never share an index with another project.
        self.directory = (
            glossary_path.parent
            if glossary_path.name == "book_glossary.json"
            else glossary_path.parent
            / (glossary_path.name.removesuffix(".book_glossary.json") + ".terms")
        )
        self.source_lines = tuple(source_lines)
        self.chapter_ids = tuple(chapter_ids) if len(chapter_ids) == len(source_lines) else ()
        self.fingerprint = compute_text_fingerprint("\n".join(self.source_lines))
        self.source_lines = tuple(source_lines)
        # 生产保存链注入 SQLite 消费 sink；未注入时不写任何旧 JSON 旁路（S1-5）。
        self._usage_sink = usage_sink
        self._lock = threading.Lock()
        self._pending: dict[
            tuple[int, str], tuple[str, str, str, tuple[GlossaryRule, ...], Mapping[str, object]]
        ] = {}
        self._future: Future[None] | None = None
        self._running = False
        self._defer_candidates = False
        self._candidate_rows: set[tuple[int, str]] = set()
        self._targets: dict[str, dict[int, str]] = {}
        self._recall: tuple[CandidateDocument, list[TermOccurrence]] | None = None
        self._occurrences_by_line: dict[int, list[TermOccurrence]] = {}
        self._source_index = EvidenceSourceIndex(self.source_lines)
        self._candidate_store: CandidateStore | None = None
        self._aligners: dict[str, TranslationEvidenceAligner] = {}
        self._evidence_stat: tuple[int, int, int, int] | None = None
        self._evidence_loaded = False
        self._journal_stat: tuple[int, int, int, int] | None = None
        self._journal_batches = 0
        self._target_payload_bytes = 0

    def can_reuse(
        self, sources: tuple[str, ...], chapters: Sequence[str], usage_sink: object | None
    ) -> bool:
        """Keep per-row submissions from different runs out of the same pending batch."""
        if (
            self.source_lines != sources
            or self.chapter_ids != (tuple(chapters) if len(chapters) == len(sources) else ())
            or self._usage_sink is not usage_sink
        ):
            return False
        with self._lock:
            return not self._running and not self._defer_candidates

    def defer_candidate_refresh(self, defer: bool) -> None:
        """Coalesce derived suggestions during repairs, never evidence or usage."""
        with self._lock:
            self._defer_candidates = defer
            if not defer and self._candidate_rows and not self._running:
                self._running = True
                self._future = _executor.submit(self._drain)

    def submit(
        self,
        updates: Mapping[int, str],
        language: str,
        rules_json: str = "",
        batch_id: str = "",
        *,
        rule_objects: tuple[GlossaryRule, ...] = (),
        bindings: Mapping[int, Mapping[str, object]] | None = None,
    ) -> None:
        language = normalize_target_language(language)
        if not language:
            return
        with self._lock:
            for index, target in updates.items():
                if 0 <= index < len(self.source_lines) and target.strip():
                    self._pending[(index, language)] = (
                        target,
                        rules_json,
                        batch_id,
                        rule_objects,
                        dict((bindings or {}).get(index, {})),
                    )
            if self._pending and not self._running:
                self._running = True
                self._future = _executor.submit(self._drain)

    def flush(self) -> None:
        """For shutdown/tests; never called from the Tk commit path."""
        future = self._future
        if future is not None:
            future.result()

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending and (self._defer_candidates or not self._candidate_rows):
                    self._running = False
                    return
                pending, self._pending = self._pending, {}
            try:
                if pending:
                    self._commit(pending)
                with self._lock:
                    self._candidate_rows.update(pending)
                    if self._defer_candidates:
                        continue
                    rows, self._candidate_rows = self._candidate_rows, set()
                self._refresh_candidates(rows)
            except Exception:
                # Evidence is rebuildable; failure cannot invalidate translated content.
                logger.exception("本书候选/规则消费索引更新失败，译文已保留")

    @staticmethod
    def _stat_key(path: Path) -> tuple[int, int, int, int] | None:
        try:
            stat = path.stat()
            return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns
        except FileNotFoundError:
            return None

    def _decode_targets(self, raw: object) -> dict[str, dict[int, str]]:
        if not isinstance(raw, dict):
            raise ValueError("译文证据损坏")
        targets: dict[str, dict[int, str]] = {}
        for language, lines in cast(dict[str, object], raw).items():
            if not isinstance(lines, dict):
                raise ValueError("译文证据行无效")
            targets[language] = {}
            for index, target in cast(dict[str, object], lines).items():
                if (
                    not index.isdecimal()
                    or not isinstance(target, str)
                    or not 0 <= int(index) < len(self.source_lines)
                ):
                    raise ValueError("译文证据行无效")
                targets[language][int(index)] = target
        return targets

    @staticmethod
    def _backup_evidence(path: Path) -> None:
        shutil.copyfile(
            path, path.with_name(path.stem + f".corrupt.{uuid.uuid4().hex}" + path.suffix)
        )

    def _commit_evidence(
        self,
        pending: Mapping[
            tuple[int, str],
            tuple[str, str, str]
            | tuple[str, str, str, tuple[GlossaryRule, ...], Mapping[str, object]],
        ],
    ) -> None:
        """Append durable row deltas; periodically compact into the legacy snapshot."""
        path = self.directory / "term_translation_evidence.json"
        journal = self.directory / "term_translation_evidence.jsonl"
        with book_lock(path):
            snapshot_stat = self._stat_key(path)
            journal_stat = self._stat_key(journal)
            snapshot_changed = not self._evidence_loaded or snapshot_stat != self._evidence_stat
            journal_changed = not self._evidence_loaded or journal_stat != self._journal_stat
            external_change = snapshot_changed or journal_changed
            cache_key = str(path.resolve()).casefold()
            with _evidence_cache_guard:
                previous_cache = _evidence_cache.pop(cache_key, None)
                cached = previous_cache if external_change else None
                if cached is not None and (
                    cached.fingerprint != self.fingerprint
                    or cached.snapshot_stat != snapshot_stat
                    or cached.journal_stat != journal_stat
                ):
                    cached = None
            restored = (
                {
                    language: dict(lines)
                    for language, lines in (
                        cached.targets if cached is not None else self._targets
                    ).items()
                }
                if external_change
                else self._targets
            )
            compact = snapshot_stat is None
            if cached is not None:
                self._journal_batches = cached.batches
            if external_change and cached is None:
                restored = {}
                if snapshot_stat is not None:
                    try:
                        raw: object = json.loads(path.read_text(encoding="utf-8"))
                        if not isinstance(raw, dict):
                            raise ValueError("译文证据顶层无效")
                        data = cast(dict[str, object], raw)
                        if data.get("source_fingerprint") == self.fingerprint:
                            restored = self._decode_targets(data.get("targets", {}))
                        else:
                            compact = True
                    except (ValueError, TypeError):
                        self._backup_evidence(path)
                        compact = True
            if (snapshot_changed or journal_changed) and cached is None:
                self._journal_batches = 0
                if journal_stat is not None:
                    payload = journal.read_bytes()
                    for row in payload.splitlines(keepends=True):
                        try:
                            # An interrupted append is not a committed record.
                            if not row.endswith(b"\n"):
                                raise ValueError("译文证据日志尾部截断")
                            entry: object = json.loads(row)
                            if not isinstance(entry, dict):
                                raise ValueError("译文证据日志无效")
                            record = cast(dict[str, object], entry)
                            updates = self._decode_targets(record.get("updates"))
                            if record.get("source_fingerprint") == self.fingerprint:
                                for language, lines in updates.items():
                                    restored.setdefault(language, {}).update(lines)
                            self._journal_batches += 1
                        except (ValueError, TypeError):
                            # Preserve every original byte before replacing a damaged
                            # journal. Valid records before its broken tail are retained.
                            self._backup_evidence(journal)
                            compact = True
                            break
            changed: dict[str, dict[int, str]] = {}
            compact = (
                compact
                or self._journal_batches >= EVIDENCE_COMPACT_BATCHES
                or ((journal_stat or (0, 0))[1] >= EVIDENCE_COMPACT_BYTES)
            )
            for (index, language), update in pending.items():
                target = update[0]
                if restored.get(language, {}).get(index) != target:
                    changed.setdefault(language, {})[index] = target
            payload_bytes = self._target_payload_bytes
            if external_change:
                payload_bytes = sum(
                    sys.getsizeof(index) + sys.getsizeof(target)
                    for lines in restored.values()
                    for index, target in lines.items()
                )
            for language, lines in changed.items():
                before = restored.get(language, {})
                for index, target in lines.items():
                    payload_bytes += sys.getsizeof(target)
                    if index in before:
                        payload_bytes -= sys.getsizeof(before[index])
                    else:
                        payload_bytes += sys.getsizeof(index)
            if changed:
                self.directory.mkdir(parents=True, exist_ok=True)
                encoded = (
                    json.dumps(
                        {"source_fingerprint": self.fingerprint, "updates": changed},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    + "\n"
                ).encode("utf-8")
                # One complete UTF-8 JSONL batch is flushed before it contributes
                # to derived statistics. Failed/partial writes are recovered above.
                if not compact:
                    with journal.open("ab") as stream:
                        stream.write(encoded)
                        stream.flush()
                        os.fsync(stream.fileno())
                    self._journal_batches += 1
                compact = (
                    compact
                    or self._journal_batches >= EVIDENCE_COMPACT_BATCHES
                    or ((self._stat_key(journal) or (0, 0))[1] >= EVIDENCE_COMPACT_BYTES)
                )
            if compact:
                restored = {language: dict(lines) for language, lines in restored.items()}
                for language, lines in changed.items():
                    restored.setdefault(language, {}).update(lines)
                # Publish a complete recovery record BEFORE the checkpoint.
                # Otherwise an older uncleared journal could overwrite a newer
                # checkpoint when compaction includes this batch's pending rows.
                recovery_record = json.dumps(
                    {"source_fingerprint": self.fingerprint, "updates": restored},
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                write_text_atomic(journal, recovery_record + "\n")
                write_json_atomic(
                    path, {"source_fingerprint": self.fingerprint, "targets": restored}
                )
                write_text_atomic(journal, "")
                self._journal_batches = 0
            if external_change:
                for language, aligner in self._aligners.items():
                    before = self._targets.get(language, {})
                    after = restored.get(language, {})
                    aligner.update_translations(
                        {
                            index: after.get(index, "")
                            for index in before.keys() | after.keys()
                            if before.get(index, "") != after.get(index, "")
                        }
                    )
            for language, lines in changed.items():
                aligner = self._aligners.get(language)
                if aligner is not None:
                    aligner.update_translations(lines)
                restored.setdefault(language, {}).update(lines)
            self._targets = restored
            self._target_payload_bytes = payload_bytes
            self._evidence_stat = self._stat_key(path)
            self._journal_stat = self._stat_key(journal)
            self._evidence_loaded = True
            # Entries are inspected only while holding this book's lock. New
            # runtimes take a private copy so their aligners cannot miss deltas.
            _cache_evidence(
                cache_key,
                _EvidenceCacheEntry(
                    self.fingerprint,
                    self._evidence_stat,
                    self._journal_stat,
                    self._targets,
                    self._journal_batches,
                    payload_bytes
                    + sys.getsizeof(self._targets)
                    + sum(
                        sys.getsizeof(language) + sys.getsizeof(lines)
                        for language, lines in self._targets.items()
                    ),
                ),
            )

    def _commit(
        self,
        pending: Mapping[
            tuple[int, str],
            tuple[str, str, str]
            | tuple[str, str, str, tuple[GlossaryRule, ...], Mapping[str, object]],
        ],
    ) -> None:
        self._commit_evidence(pending)
        usage_rows: list[dict[str, object]] = []
        matcher_cache: dict[object, GlossaryMatcher | None] = {}
        for (index, language), update in pending.items():
            _target, payload, batch_id = update[:3]
            rule_objects = update[3] if len(update) >= 4 else ()
            hits: tuple[str, ...] = ()
            source_line = self.source_lines[index] if 0 <= index < len(self.source_lines) else ""
            if (payload or rule_objects) and source_line:
                cache_key = rule_objects or payload
                matcher = matcher_cache.get(cache_key)
                if matcher is None:
                    try:
                        rules = rule_objects or decode_rules(payload)
                    except (ValueError, TypeError):
                        rules = ()
                    matcher = GlossaryMatcher(rule.source for rule in rules) if rules else None
                    matcher_cache[cache_key] = matcher
                if matcher is not None:
                    hits = tuple(sorted(set(matcher.find(source_line))))
            usage_rows.append(
                {
                    "index": index,
                    "language": language,
                    "batch_id": batch_id,
                    "rule_objects": rule_objects,
                    "committed_target": _target,
                    "committed_source": source_line,
                    "rules": payload,
                    "hits": hits,
                    **(update[4] if len(update) == 5 else {}),
                }
            )
        if self._usage_sink is not None:
            submit = getattr(self._usage_sink, "submit_usage", None)
            if callable(submit):
                submit(self.fingerprint, usage_rows)

    def _refresh_candidates(self, rows: set[tuple[int, str]]) -> None:
        from .candidate_recall import recall_candidates
        from .candidate_store import CandidateStore
        from .translation_evidence import apply_evidence_suggestions

        if self._recall is None:
            document, occurrences = recall_candidates(
                self.source_lines, chapter_ids=self.chapter_ids or None
            )
            self._recall = (replace(document, source_fingerprint=self.fingerprint), occurrences)
            self._source_index.seed_from_scan(document.candidates, occurrences)
            for row in occurrences:
                self._occurrences_by_line.setdefault(row.line_index, []).append(row)
        fresh, occurrences = self._recall
        if self._candidate_store is None:
            self._candidate_store = CandidateStore(self.directory)
        store = self._candidate_store
        for language in sorted({language for _, language in rows}):
            targets = self._targets[language]
            aligner = self._aligners.get(language)
            if aligner is None:
                aligner = TranslationEvidenceAligner(
                    self.source_lines,
                    tuple(targets.get(index, "") for index in range(len(self.source_lines))),
                    source_index=self._source_index,
                )
                self._aligners[language] = aligner
            summary = aligner.summarize(fresh.candidates)
            rebuilt = apply_evidence_suggestions(fresh, summary, target_language=language)
            # Both UI and background writes share the same per-file lock.
            with book_lock(store.candidates_path):
                document, stale = store.rebuild_with_staleness(rebuilt, refresh_local=True)
                # Recalled IDs are deterministic; preserved human IDs may differ.
                ids = {candidate.nfc_key: candidate.id for candidate in document.candidates}
                remap = {
                    candidate.id: ids.get(candidate.nfc_key, candidate.id)
                    for candidate in fresh.candidates
                }
                if stale or not store.has_occurrences():
                    store.write_occurrences(
                        [
                            replace(row, candidate_id=remap.get(row.candidate_id, row.candidate_id))
                            for row in occurrences
                        ]
                    )
                committed = {index for index, lang in rows if lang == language}
                store.append_occurrences(
                    [
                        TermOccurrence(
                            remap.get(row.candidate_id, row.candidate_id),
                            row.line_index,
                            row.chapter_id,
                            row.start,
                            row.end,
                            "translated",
                        )
                        for index in sorted(committed)
                        for row in self._occurrences_by_line.get(index, ())
                    ]
                )
