"""Prepare durable term-patch intents off Tk; only frozen rows are read here."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from ..domain.book_glossary import BookGlossaryDocument
from ..infrastructure.book_runtime_store import BookRuntimeStore
from .book_glossary_store import BookGlossaryStore
from .term_cancellation import Cancelled, check_cancelled, checked_items
from .term_consistency import FragmentPatch
from .term_sync_history import MetadataRowChange, TermChangeGroupEntry, TermSyncHistory
from .translation_document import TranslationRow


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class FrozenPatchRows:
    rows: Mapping[int, TranslationRow]

    def row(self, index: int) -> TranslationRow:
        return self.rows[index]


@dataclass(frozen=True)
class PatchOperation:
    index: int
    change: MetadataRowChange
    group_id: str


@dataclass(frozen=True)
class PreparedPatches:
    operations: tuple[PatchOperation, ...]
    receipts: tuple[TermChangeGroupEntry, ...]
    new_changes: frozenset[tuple[str, str, int]]
    skipped: int = 0
    conflicts: int = 0

    def actual_receipts(
        self, applied: set[tuple[str, str, int]]
    ) -> tuple[TermChangeGroupEntry, ...]:
        receipts: list[TermChangeGroupEntry] = []
        for receipt in self.receipts:
            rows = (
                *receipt.propagated_rows,
                *(
                    change
                    for change in receipt.planned_propagated_rows
                    if (receipt.group_id, change.row_id, change.before_edit_revision) in applied
                ),
            )
            receipts.append(
                replace(
                    receipt,
                    propagated_rows=rows,
                    planned_propagated_rows=(),
                    status=(
                        "prepared"
                        if rows or receipt.edited_rows or receipt.rule_changes
                        else "abandoned"
                    ),
                )
            )
        return tuple(receipts)


def prepare_term_patches(
    document: FrozenPatchRows,
    patches: Sequence[FragmentPatch],
    *,
    history: TermSyncHistory,
    store: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    manual_confirmed: bool = False,
    cancelled: Cancelled = None,
) -> PreparedPatches:
    check_cancelled(cancelled)
    book = store.load()
    if book is None:
        raise RuntimeError("同步历史不可用，正文未改写")
    if not book.consistency.enabled:
        raise RuntimeError("术语一致性已关闭，正文未改写")
    if any(p.manual for p in patches) and not (
        book.consistency.allow_manual_term_patches or manual_confirmed
    ):
        raise RuntimeError("人工行修补权限已撤销，请重新检查")
    import uuid

    from ..domain.book_consistency import PendingSyncChange
    from .book_state_mutation import BookStateMutation
    from .term_sync_history import TermChangeGroupEntry

    group_ids: dict[str, str] = {}
    missing: dict[str, str] = {}
    pending_changes = book.consistency.pending_sync_changes
    if book.consistency.pending_overflow_ref:
        from .term_pending_overflow import PendingRecoveryError, read_pending

        try:
            pending_changes = {
                **read_pending(history.directory, book.consistency.pending_overflow_ref),
                **pending_changes,
            }
        except PendingRecoveryError as exc:
            if runtime is not None:
                runtime.enhancement_error = str(exc)
            raise
    for patch in checked_items(patches, cancelled):
        key = f"{patch.rule_key[0]}\x1f{patch.rule_key[1]}"
        if key in group_ids:
            continue
        pending = pending_changes.get(key)
        group_id = pending.change_group if pending else ""
        if not group_id:
            group_id = missing[key] = uuid.uuid4().hex
        group_ids[key] = group_id
    groups = {
        group_id: TermChangeGroupEntry(
            group_id=group_id,
            created_at=_utc_now(),
            status="prepared",
            rule_keys=(key,),
            source_language=key.partition("\x1f")[2],
        )
        for key, group_id in missing.items()
    }
    existing_ids = set(group_ids.values()).difference(groups)
    existing_groups = history.find_groups(existing_ids)
    if existing_ids.difference(existing_groups):
        raise RuntimeError("术语组日志缺失，正文未改写")
    groups.update(existing_groups)
    if any(group.planned_propagated_rows for group in existing_groups.values()):
        raise RuntimeError("上次术语片段准备记录尚待核验，请重新打开本书恢复后再检查")
    changes: dict[str, list[MetadataRowChange]] = {}
    operations: list[PatchOperation] = []
    by_row: dict[int, list[FragmentPatch]] = {}
    for patch in checked_items(patches, cancelled):
        by_row.setdefault(patch.index, []).append(patch)
    applied = skipped = conflicts = 0
    for index, members in checked_items(sorted(by_row.items()), cancelled):
        row = document.row(index)
        if any(
            row.row_id != p.row_id
            or row.target != p.expected_target
            or row.metadata_revision != p.metadata_revision
            for p in members
        ):
            conflicts += len(members)
            continue
        ordered = sorted(members, key=lambda p: p.span[0], reverse=True)
        if any(
            left.span[1] > right.span[0] for right, left in zip(ordered, ordered[1:], strict=False)
        ):
            conflicts += len(members)
            continue
        original = row.target
        try:
            for patch in ordered:
                patch.apply(original)
        except ValueError:
            conflicts += len(members)
            continue
        candidate = original
        revision = row.edit_revision
        for patch in ordered:
            target = patch.apply(candidate)
            if target == candidate:
                skipped += 1
                continue
            key = f"{patch.rule_key[0]}\x1f{patch.rule_key[1]}"
            group_id = group_ids[key]
            change = MetadataRowChange(
                row.row_id,
                index,
                before_language=row.target_language,
                after_language=row.target_language,
                before_revision=row.metadata_revision,
                after_revision=row.metadata_revision,
                before_edit_revision=revision,
                after_edit_revision=revision + 1,
                before_target=candidate,
                after_target=target,
                rule_keys=(key,),
                source_sha=hashlib.sha256(row.source.encode("utf-8")).hexdigest(),
            )
            changes.setdefault(group_id, []).append(change)
            operations.append(PatchOperation(index, change, group_id))
            candidate = target
            revision += 1
        applied += int(candidate != original)
    if not operations:
        return PreparedPatches((), (), frozenset(), skipped, conflicts)
    receipts = tuple(
        replace(
            groups[group_id],
            status="prepared",
            journal_phase="effects",
            planned_propagated_rows=tuple(members),
        )
        for group_id, members in changes.items()
    )
    check_cancelled(cancelled)
    history.record_groups(receipts, cancelled=cancelled)
    check_cancelled(cancelled)
    new_groups = {key: group_id for key, group_id in missing.items() if group_id in changes}
    if new_groups:

        def attach_groups(latest: BookGlossaryDocument) -> BookGlossaryDocument:
            pending = dict(latest.consistency.pending_sync_changes)
            for key, group_id in new_groups.items():
                previous = pending_changes.get(key) or PendingSyncChange(
                    rule_key=key, language=key.partition("\x1f")[2]
                )
                if previous.change_group:
                    raise RuntimeError("术语待办已变化，请重新检查")
                pending[key] = replace(previous, change_group=group_id)
            return replace(
                latest, consistency=replace(latest.consistency, pending_sync_changes=pending)
            )

        BookStateMutation(store, runtime).commit(attach_groups, expected_revision=book.revision)
    return PreparedPatches(
        tuple(operations),
        receipts,
        frozenset(
            (op.group_id, op.change.row_id, op.change.before_edit_revision) for op in operations
        ),
        skipped,
        conflicts,
    )
