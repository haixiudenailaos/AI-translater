"""Journal-first language annotations and conditional, repeatable inverses.

These commands change metadata only. Their caller owns the book write lease and
arranges the normal same-generation autosave; no command starts a model request.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, cast

from ..domain.glossary import normalize_target_language
from .term_sync_history import (
    KIND_ANNOTATION,
    MetadataAnnotationEntry,
    MetadataRowChange,
    TermSyncHistory,
)
from .translation_document import (
    LANGUAGE_SOURCE_USER_ANNOTATION,
    RowSeed,
    TranslationDocument,
    TranslationRow,
)

if TYPE_CHECKING:
    from ..infrastructure.book_runtime_store import BookRuntimeStore


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_annotation_range(value: str, row_count: int) -> list[int]:
    """Parse explicit one-based document rows, independent of table filtering."""
    result: set[int] = set()
    for part in value.replace("，", ",").split(","):
        bounds = part.strip().split("-")
        if len(bounds) not in (1, 2) or any(not item.strip().isdigit() for item in bounds):
            raise ValueError("请输入行号或范围，例如 1-20,35,50-60")
        first, last = int(bounds[0]), int(bounds[-1])
        if not 1 <= first <= last <= row_count:
            raise ValueError(f"行号必须在 1 至 {row_count} 之间，且起始行不大于结束行")
        result.update(range(first - 1, last))
    return sorted(result)


@dataclass(frozen=True, slots=True)
class LanguageAnnotationResult:
    rows: tuple[MetadataRowChange, ...] = ()
    conflicts: int = 0
    skipped: int = 0
    journal_error: str = ""
    operation_id: str = ""
    row_indices: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class AnnotationSnapshot:
    """Read-only lazy rows; avoids allocating a second 100,000-row document."""

    sources: Sequence[str]
    targets: Sequence[str]
    seeds: Sequence[RowSeed]
    _positions: Mapping[str, int] | None = field(
        default=None, init=False, compare=False, repr=False
    )

    @property
    def row_count(self) -> int:
        return len(self.sources)

    def row(self, index: int) -> TranslationRow:
        seed = self.seeds[index]
        return TranslationRow(
            self.sources[index],
            self.targets[index],
            manually_edited=seed.manually_edited,
            row_id=seed.row_id,
            target_language=seed.language,
            language_source=seed.language_source,
            metadata_revision=seed.metadata_revision,
            edit_revision=seed.edit_revision,
            term_metadata_revision=seed.term_metadata_revision,
            term_edit_revision=seed.term_edit_revision,
        )

    def find_row_index(self, row_id: str) -> int:
        positions = self._positions
        if positions is None:
            positions = {seed.row_id: index for index, seed in enumerate(self.seeds)}
            object.__setattr__(self, "_positions", positions)
        return positions.get(row_id, -1)

    def restore_language(self, *args: object, **kwargs: object) -> bool:
        raise RuntimeError("冻结语言快照不可写")


@dataclass(frozen=True, slots=True)
class SparseAnnotationSnapshot:
    """Only the rows one inverse operation needs; bounded by its journal entry."""

    rows: Mapping[int, tuple[str, str, RowSeed]]
    row_count: int = 0
    _positions: Mapping[str, int] | None = field(
        default=None, init=False, compare=False, repr=False
    )

    def row(self, index: int) -> TranslationRow:
        source, target, seed = self.rows[index]
        return TranslationRow(
            source,
            target,
            manually_edited=seed.manually_edited,
            row_id=seed.row_id,
            target_language=seed.language,
            language_source=seed.language_source,
            metadata_revision=seed.metadata_revision,
            edit_revision=seed.edit_revision,
            term_metadata_revision=seed.term_metadata_revision,
            term_edit_revision=seed.term_edit_revision,
        )

    def find_row_index(self, row_id: str) -> int:
        positions = self._positions
        if positions is None:
            positions = {seed.row_id: index for index, (_s, _t, seed) in self.rows.items()}
            object.__setattr__(self, "_positions", positions)
        return positions.get(row_id, -1)

    def restore_language(self, *args: object, **kwargs: object) -> bool:
        raise RuntimeError("冻结语言快照不可写")


def _find_row_index(
    document: TranslationDocument | AnnotationSnapshot | SparseAnnotationSnapshot,
) -> Callable[[str], int]:
    """Prefer the document's own index; never scan every row of a large book."""
    finder = getattr(document, "find_row_index", None)
    if callable(finder):
        return cast(Callable[[str], int], finder)
    positions = {document.row(i).row_id: i for i in range(document.row_count)}
    return lambda row_id: positions.get(row_id, -1)


def _write(
    document: TranslationDocument | AnnotationSnapshot | SparseAnnotationSnapshot,
    history: TermSyncHistory,
    changes: list[MetadataRowChange],
    *,
    language: str,
    source: str,
    kind: str,
    related_operation_id: str = "",
    conflicts: int = 0,
    skipped: int = 0,
    prepare_only: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> LanguageAnnotationResult:
    if not changes:
        return LanguageAnnotationResult(conflicts=conflicts, skipped=skipped)
    # A failed intent write must leave the document untouched. The intent itself
    # carries exact post-write receipts so a final journal failure is recoverable.
    intent = history.record_annotation(
        language=language,
        source=source,
        rows=changes,
        kind=kind,
        related_operation_id=related_operation_id,
        status="prepared",
        cancelled=cancelled,
    )
    if prepare_only:
        return LanguageAnnotationResult(
            tuple(changes), conflicts, skipped, operation_id=intent.operation_id
        )
    applied: list[MetadataRowChange] = []
    for change in changes:
        row = document.row(change.index)
        if (
            row.row_id != change.row_id
            or row.metadata_revision != change.before_revision
            or row.target_language != change.before_language
            or row.language_source != change.before_source
            or row.edit_revision != change.before_edit_revision
            or _sha(row.source) != change.source_sha
            or _sha(row.target) != change.target_sha
        ):
            conflicts += 1
            continue
        if document.restore_language(
            change.index,
            change.after_language,
            change.after_source,
            expected_metadata_revision=change.before_revision,
        ):
            applied.append(change)
        else:
            conflicts += 1
    error = ""
    try:
        history.record_annotation(
            language=language,
            source=source,
            rows=applied,
            kind=kind,
            related_operation_id=related_operation_id,
            operation_id=intent.operation_id,
            status="effects",
        )
    except OSError as exc:
        # Keep the durable intent and dirty metadata. The caller still saves
        # actual effects and reports the receipt failure instead of success.
        error = str(exc)
    return LanguageAnnotationResult(tuple(applied), conflicts, skipped, error, intent.operation_id)


def finish_language_annotation(history: TermSyncHistory, operation_id: str) -> None:
    """Call only after the matching document generation and manifest were saved."""
    payload = history.annotation_header(operation_id)
    if payload is not None and payload.get("status") in ("prepared", "effects"):
        history.append({**payload, "status": "committed"})


def recover_language_annotations(
    document: TranslationDocument, history: TermSyncHistory, runtime: BookRuntimeStore
) -> int:
    """Reconcile interrupted commands against verified, persisted row metadata.

    Missing or inconsistent storage is never evidence that an effect was absent.
    Only a matching before/after value and generation permits completion/abort.
    """
    pending = history.metadata_entries(limit=200, statuses=("prepared", "effects"))
    if not pending:
        return 0
    find_index = _find_row_index(document)
    indices: dict[str, int] = {}
    for entry in pending:
        for change in entry.rows:
            if change.row_id not in indices:
                index = find_index(change.row_id)
                if index >= 0:
                    indices[change.row_id] = index
    saved = runtime.rows_for_indices(
        indices[change.row_id]
        for entry in pending
        for change in entry.rows
        if change.row_id in indices
    )
    recovered = 0
    for entry in reversed(pending):
        effects: list[MetadataRowChange] = []
        resolved = True
        for change in entry.rows:
            index = indices.get(change.row_id)
            if index is None:
                resolved = False
                break
            persisted = saved.get(index)
            if persisted is None:
                resolved = False
                break
            row = document.row(index)
            if (
                persisted.row_id != change.row_id
                or persisted.source_sha != change.source_sha
                or persisted.target_sha != change.target_sha
                or _sha(row.source) != change.source_sha
                or _sha(row.target) != change.target_sha
                or row.metadata_revision != persisted.metadata_revision
                or row.target_language != persisted.language
                or row.language_source != persisted.language_source
                or row.edit_revision != persisted.edit_revision
                or row.edit_revision != change.after_edit_revision
            ):
                resolved = False
                break
            value = (row.metadata_revision, row.target_language, row.language_source)
            if value == (change.after_revision, change.after_language, change.after_source):
                effects.append(change)
            elif value != (change.before_revision, change.before_language, change.before_source):
                resolved = False
                break
        if resolved:
            history.append(
                replace(
                    entry, rows=tuple(effects), status="committed" if effects else "aborted"
                ).to_dict()
            )
            recovered += 1
    return recovered


def annotate_language(
    document: TranslationDocument | AnnotationSnapshot,
    history: TermSyncHistory,
    indices: Iterable[int],
    language: str,
    *,
    overwrite: bool = False,
    prepare_only: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> LanguageAnnotationResult:
    normalized = normalize_target_language(language)
    if not normalized:
        raise ValueError("请明确选择译文语言")
    changes: list[MetadataRowChange] = []
    skipped = 0
    for offset, index in enumerate(sorted(set(indices))):
        if prepare_only and offset % 256 == 0:
            time.sleep(0.001)
        if cancelled is not None and cancelled():
            raise RuntimeError("语言标注已停止，未提交新标注")
        row = document.row(index)
        if (
            not row.target.strip()
            or (row.target_language and not overwrite)
            or (
                row.target_language == normalized
                and row.language_source == LANGUAGE_SOURCE_USER_ANNOTATION
            )
        ):
            skipped += 1
            continue
        changes.append(
            MetadataRowChange(
                row_id=row.row_id,
                index=index,
                before_language=row.target_language,
                before_source=row.language_source,
                after_language=normalized,
                after_source=LANGUAGE_SOURCE_USER_ANNOTATION,
                before_revision=row.metadata_revision,
                after_revision=row.metadata_revision + 1,
                before_edit_revision=row.edit_revision,
                after_edit_revision=row.edit_revision,
                source_sha=_sha(row.source),
                target_sha=_sha(row.target),
            )
        )
    return _write(
        document,
        history,
        changes,
        language=normalized,
        source=LANGUAGE_SOURCE_USER_ANNOTATION,
        kind=KIND_ANNOTATION,
        skipped=skipped,
        prepare_only=prepare_only,
        cancelled=cancelled,
    )


def invert_language_annotation(
    document: TranslationDocument | AnnotationSnapshot | SparseAnnotationSnapshot,
    history: TermSyncHistory,
    entry: MetadataAnnotationEntry,
    *,
    kind: str,
    prepare_only: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> LanguageAnnotationResult:
    return _invert_rows(
        document,
        history,
        entry.rows,
        language=entry.language,
        source=entry.source,
        related_operation_id=entry.operation_id,
        kind=kind,
        prepare_only=prepare_only,
        cancelled=cancelled,
    )


def invert_language_annotation_blocks(
    document: TranslationDocument | AnnotationSnapshot | SparseAnnotationSnapshot,
    history: TermSyncHistory,
    header: Mapping[str, object],
    *,
    kind: str,
    prepare_only: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> LanguageAnnotationResult:
    """Inverse of a large annotation, streaming its rows block by block (§5.6)."""
    return _invert_rows(
        document,
        history,
        history.iter_annotation_rows(header, cancelled=cancelled),
        language=str(header.get("language", "")),
        source=str(header.get("source", "")),
        related_operation_id=str(header.get("operation_id", "")),
        kind=kind,
        prepare_only=prepare_only,
        cancelled=cancelled,
    )


def _invert_rows(
    document: TranslationDocument | AnnotationSnapshot | SparseAnnotationSnapshot,
    history: TermSyncHistory,
    rows: Iterable[MetadataRowChange],
    *,
    language: str,
    source: str,
    related_operation_id: str,
    kind: str,
    prepare_only: bool,
    cancelled: Callable[[], bool] | None,
) -> LanguageAnnotationResult:
    find_index = _find_row_index(document)
    changes: list[MetadataRowChange] = []
    conflicts = 0
    for change in rows:
        if cancelled is not None and cancelled():
            raise RuntimeError("语言标注逆操作已停止")
        index = find_index(change.row_id)
        if index < 0:
            conflicts += 1
            continue
        row = document.row(index)
        if (
            not change.source_sha
            or not change.target_sha
            or _sha(row.source) != change.source_sha
            or _sha(row.target) != change.target_sha
            or row.metadata_revision != change.after_revision
            or row.target_language != change.after_language
            or row.language_source != change.after_source
            or row.edit_revision != change.after_edit_revision
        ):
            conflicts += 1
            continue
        changes.append(
            replace(
                change,
                index=index,
                before_language=change.after_language,
                after_language=change.before_language,
                before_source=change.after_source,
                after_source=change.before_source,
                before_revision=row.metadata_revision,
                after_revision=row.metadata_revision + 1,
            )
        )
    return _write(
        document,
        history,
        changes,
        language=language,
        source=source,
        kind=kind,
        related_operation_id=related_operation_id,
        conflicts=conflicts,
        prepare_only=prepare_only,
        cancelled=cancelled,
    )
