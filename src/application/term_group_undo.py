"""Conditional, journalled term-group inverse operations."""

from __future__ import annotations

import difflib
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from .term_sync_history import (
    KIND_GROUP_REDO,
    KIND_GROUP_UNDO,
    MetadataRowChange,
    TermChangeGroupEntry,
)

if TYPE_CHECKING:
    from ..infrastructure.book_runtime_store import BookRuntimeStore
    from .book_glossary_store import BookGlossaryStore
    from .term_sync_history import TermSyncHistory
    from .translation_document import TranslationDocument

DIRECTION_UNDO = "undo"
DIRECTION_REDO = "redo"


def _rebase_inverse(change: MetadataRowChange, current: str) -> str | None:
    """将本组差异逆向映射到仍未变化的区间，保留其他已核验组的修改。"""
    mapping = difflib.SequenceMatcher(
        None, change.after_target, current, autojunk=False
    ).get_matching_blocks()
    edits: list[tuple[int, int, str]] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        None, change.before_target, change.after_target, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            continue
        locations = {
            (block.b + j1 - block.a, block.b + j2 - block.a)
            for block in mapping
            if block.a <= j1 and j2 <= block.a + block.size
        }
        if len(locations) != 1:
            return None
        start, end = locations.pop()
        edits.append((start, end, change.before_target[i1:i2]))
    for start, end, value in sorted(edits, reverse=True):
        current = current[:start] + value + current[end:]
    return current


@dataclass(frozen=True, slots=True)
class GroupUndoResult:
    applied_rows: int = 0
    conflict_rows: int = 0
    restored_rules: int = 0
    failed_rules: int = 0
    reason: str = ""
    restored_row_ids: tuple[str, ...] = ()
    receipt: TermChangeGroupEntry | None = None

    @property
    def succeeded(self) -> bool:
        return bool(self.applied_rows or self.restored_rules)

    @property
    def fully_applied(self) -> bool:
        return not self.conflict_rows and not self.failed_rules and self.succeeded

    def status_text(self, direction: str) -> str:
        action = "撤销" if direction == DIRECTION_UNDO else "重做"
        return (
            f"术语组{action}：恢复 {self.applied_rows} 行、{self.restored_rules} 条规则；"
            f"冲突 {self.conflict_rows} 行、失败 {self.failed_rules} 条规则。 {self.reason}"
        )


def preview_term_inverse(
    *,
    document: TranslationDocument,
    entry: TermChangeGroupEntry,
    store: BookGlossaryStore | None = None,
    history: TermSyncHistory | None = None,
) -> str:
    """Read-only estimate; execution still checks current receipts under the lease."""
    from .book_state_mutation import find_alias_rule

    book = store.load() if store is not None else None
    blocked: set[str] = set()
    for pos, (source, language, _before, after) in enumerate(entry.rule_changes):
        found = find_alias_rule(book.entities, source, language) if book is not None else None
        current = found[1].to_dict() if found else {}
        expected = entry.rule_after[pos] if pos < len(entry.rule_after) else None
        if book is None or (
            current != expected
            if expected is not None
            else found is None or found[1].target != after
        ):
            blocked.add(f"{source}\x1f{language}")
    rows = {document.row(i).row_id: document.row(i) for i in range(document.row_count)}
    conflicts = 0
    for change in (*entry.edited_rows, *entry.propagated_rows):
        row = rows.get(change.row_id)
        if row is None or (
            blocked and (not change.rule_keys or blocked.intersection(change.rule_keys))
        ):
            conflicts += 1
            continue
        if (
            change.cell_undone
            and change.cell_revision == row.edit_revision
            and row.target == change.before_target
            and row.metadata_revision == change.cell_metadata_revision
        ):
            continue
        exact = row.target == change.after_target and (
            change.after_edit_revision < 0 or row.edit_revision == change.after_edit_revision
        )
        rebased = (
            not exact
            and history is not None
            and history.can_rebase_row(change, row.target, row.edit_revision)
            and _rebase_inverse(change, row.target) is not None
        )
        if (
            not (exact or rebased)
            or row.metadata_revision != change.after_revision
            or (change.after_language and row.target_language != change.after_language)
            or change.before_target == change.after_target
        ):
            conflicts += 1
    return (
        f"原始编辑 {len(entry.edited_rows)} 行、扩散 {len(entry.propagated_rows)} 行、"
        f"规则 {len(entry.rule_changes)} 条；预计行冲突 {conflicts}、规则冲突 {len(blocked)}。\n"
        "执行时会再次核对当前值和版本，冲突成员保留。"
    )


def _execute(
    *,
    document: TranslationDocument,
    entry: TermChangeGroupEntry,
    store: BookGlossaryStore | None,
    runtime: BookRuntimeStore | None,
    history: TermSyncHistory | None,
    direction: str,
    defer_commit: bool = False,
) -> GroupUndoResult:
    from ..domain.book_consistency import PendingSyncChange
    from ..domain.book_glossary import BookAliasRule, BookGlossaryDocument
    from .book_state_mutation import (
        ORIGIN_USER_EDIT,
        BookStateConflict,
        BookStateMutation,
        find_alias_rule,
        merge_term_change,
        remove_alias_rule,
    )

    root_id = entry.related_group_id or entry.group_id
    if entry.book_id and store is not None:
        book = store.load()
        if book is None or book.book_id != entry.book_id:
            return GroupUndoResult(reason="术语组不属于当前书籍，未修改规则或正文")
    if history is not None:
        last = history.last_group_action(root_id)
        if last is not None:
            entry = last
    # Every receipt describes an actual before -> after write. Invert only those
    # successful members, including on redo; never replay the original whole group.
    receipt = TermChangeGroupEntry(
        group_id=uuid.uuid4().hex,
        related_group_id=root_id,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        status="prepared",
        journal_phase="intent",
        source_language=entry.source_language,
    )
    kind = KIND_GROUP_UNDO if direction == DIRECTION_UNDO else KIND_GROUP_REDO
    if history is not None:
        history.record_group(
            replace(
                receipt,
                edited_rows=entry.edited_rows,
                propagated_rows=entry.propagated_rows,
                rule_changes=entry.rule_changes,
            ),
            kind=kind,
        )
    successful_rules: list[tuple[str, str, str, str]] = []
    before_values: list[dict[str, object]] = []
    after_values: list[dict[str, object]] = []
    restored_from: list[dict[str, object]] = []
    blocked: set[str] = set()
    for pos, (source, language, before, after) in enumerate(entry.rule_changes):
        key = f"{source}\x1f{language}"
        if store is None:
            blocked.add(key)
            continue
        desired_record = entry.rule_before[pos] if pos < len(entry.rule_before) else None
        expected_record = entry.rule_after[pos] if pos < len(entry.rule_after) else None

        def transform(
            doc: BookGlossaryDocument,
            source: str = source,
            language: str = language,
            before: str = before,
            after: str = after,
            expected_record: dict[str, object] | None = expected_record,
            desired_record: dict[str, object] | None = desired_record,
        ) -> BookGlossaryDocument:
            found = find_alias_rule(doc.entities, source, language)
            current = found[1].to_dict() if found else {}
            if expected_record is not None:
                if current != expected_record:
                    raise BookStateConflict("规则已被后来操作修改")
            elif found is None or found[1].target != after:
                raise BookStateConflict("旧日志无法核验当前规则，保留待核")
            if desired_record == {}:
                return doc.with_entities(
                    remove_alias_rule(doc.entities, source=source, language=language)
                )
            updated = merge_term_change(
                doc,
                source=source,
                target=before,
                language=language,
                origin=ORIGIN_USER_EDIT,
                variants=None,
                pending=PendingSyncChange(
                    rule_key=f"{source}\x1f{language}",
                    language=language,
                    retired_targets=(after,),
                    status="pending",
                ),
            )
            if desired_record:
                desired = BookAliasRule.from_mapping(desired_record)
                # Preserve provenance. BookStateMutation stamps an independent
                # fresh write_id and the receipt below records that actual write.
                updated = replace(
                    updated,
                    entities=tuple(
                        replace(
                            e, rules=tuple(desired if r.key == desired.key else r for r in e.rules)
                        )
                        for e in updated.entities
                    ),
                )
            return updated

        try:
            prior = store.load()
            if prior is None:
                raise BookStateConflict("词表不可读")
            found_before = find_alias_rule(prior.entities, source, language)
            result = BookStateMutation(store, runtime).commit(
                transform, expected_revision=prior.revision
            )
            found_after = find_alias_rule(result.document.entities, source, language)
            successful_rules.append((source, language, after, before))
            before_values.append(found_before[1].to_dict() if found_before else {})
            after_values.append(found_after[1].to_dict() if found_after else {})
            restored_from.append(desired_record or {})
        except Exception:
            blocked.add(key)
    indices = {document.row(i).row_id: i for i in range(document.row_count)}
    edited: list[MetadataRowChange] = []
    propagated: list[MetadataRowChange] = []
    conflicts = 0
    absorbed: list[str] = []
    for changes, output in ((entry.edited_rows, edited), (entry.propagated_rows, propagated)):
        for change in reversed(changes):
            index = indices.get(change.row_id)
            if index is None or (
                blocked and (not change.rule_keys or blocked.intersection(change.rule_keys))
            ):
                conflicts += 1
                continue
            row = document.row(index)
            if (
                change.cell_undone
                and change.cell_revision == row.edit_revision
                and row.target == change.before_target
                and row.metadata_revision == change.cell_metadata_revision
            ):
                if change.edit_id:
                    absorbed.append(change.edit_id)
                continue
            inverse_target: str | None = change.before_target
            exact = row.target == change.after_target and (
                change.after_edit_revision < 0 or row.edit_revision == change.after_edit_revision
            )
            if (
                not exact
                and history is not None
                and history.can_rebase_row(
                    change, row.target, row.edit_revision, extra=(*edited, *propagated)
                )
            ):
                inverse_target = _rebase_inverse(change, row.target)
            elif not exact:
                inverse_target = None
            if (
                inverse_target is None
                or row.metadata_revision != change.after_revision
                or (change.after_language and row.target_language != change.after_language)
            ):
                conflicts += 1
                continue
            if change.before_target == change.after_target:
                conflicts += 1
                continue
            before_revision, before_edit = row.metadata_revision, row.edit_revision
            before_language = row.target_language
            before_target = row.target
            # Restore an authorised fragment even on a human row, retaining its protection.
            document.apply_term_target(index, inverse_target)
            output.append(
                replace(
                    change,
                    before_target=before_target,
                    after_target=inverse_target,
                    before_revision=before_revision,
                    after_revision=row.metadata_revision,
                    restored_edit_revision=change.before_edit_revision,
                    cell_undone=False,
                    cell_revision=-1,
                    before_edit_revision=before_edit,
                    after_edit_revision=row.edit_revision,
                    before_language=before_language,
                    after_language=row.target_language,
                )
            )
    receipt = replace(
        receipt,
        journal_phase="effects",
        rule_changes=tuple(successful_rules),
        absorbed_edit_ids=tuple(absorbed),
        rule_before=tuple(before_values),
        rule_after=tuple(after_values),
        rule_restored_from=tuple(restored_from),
        edited_rows=tuple(edited),
        propagated_rows=tuple(propagated),
        status=("prepared" if defer_commit else "committed")
        if edited or propagated or successful_rules
        else "failed",
    )
    if history is not None:
        history.record_group(receipt, kind=kind)
        if receipt.status == "committed":
            history.rebase_after_inverse(receipt)
    count = len(edited) + len(propagated)
    return GroupUndoResult(
        applied_rows=count,
        conflict_rows=conflicts,
        restored_rules=len(successful_rules),
        failed_rules=len(blocked),
        restored_row_ids=tuple(x.row_id for x in (*edited, *propagated)),
        receipt=receipt,
        reason="" if count or successful_rules else "没有仍属于本组的写入值。",
    )


def undo_term_change_group(
    *,
    document: TranslationDocument,
    entry: TermChangeGroupEntry,
    store: BookGlossaryStore | None = None,
    runtime: BookRuntimeStore | None = None,
    history: TermSyncHistory | None = None,
    defer_commit: bool = False,
) -> GroupUndoResult:
    return _execute(
        document=document,
        entry=entry,
        store=store,
        runtime=runtime,
        history=history,
        direction=DIRECTION_UNDO,
        defer_commit=defer_commit,
    )


def redo_term_change_group(
    *,
    document: TranslationDocument,
    entry: TermChangeGroupEntry,
    store: BookGlossaryStore | None = None,
    runtime: BookRuntimeStore | None = None,
    history: TermSyncHistory | None = None,
    defer_commit: bool = False,
) -> GroupUndoResult:
    return _execute(
        document=document,
        entry=entry,
        store=store,
        runtime=runtime,
        history=history,
        direction=DIRECTION_REDO,
        defer_commit=defer_commit,
    )


def resume_term_inverse(
    *,
    document: TranslationDocument,
    entry: TermChangeGroupEntry,
    store: BookGlossaryStore,
    history: TermSyncHistory,
    kind: str,
) -> GroupUndoResult:
    """Resume only effects with an existing durable receipt, after explicit user action."""
    from .book_state_mutation import find_alias_rule

    if entry.journal_phase != "effects":
        raise ValueError("准备阶段中断，缺少已提交效果凭证；请保留日志并人工核对规则")
    book = store.load()
    if book is None:
        raise ValueError("词表不可读")
    blocked: set[str] = set()
    for i, (source, language, _before, _after) in enumerate(entry.rule_changes):
        found = find_alias_rule(book.entities, source, language)
        current = found[1].to_dict() if found else {}
        if i >= len(entry.rule_after) or current != entry.rule_after[i]:
            blocked.add(f"{source}\x1f{language}")
    indices = {document.row(i).row_id: i for i in range(document.row_count)}
    written: list[MetadataRowChange] = []
    skipped = 0
    for change in (*entry.edited_rows, *entry.propagated_rows):
        index = indices.get(change.row_id)
        if index is None or (
            blocked and (not change.rule_keys or blocked.intersection(change.rule_keys))
        ):
            skipped += 1
            continue
        row = document.row(index)
        if (
            row.target == change.after_target
            and row.edit_revision == change.after_edit_revision
            and row.metadata_revision == change.after_revision
        ):
            written.append(change)
        elif (
            row.target == change.before_target
            and row.edit_revision == change.before_edit_revision
            and row.metadata_revision == change.before_revision
        ):
            document.apply_term_target(index, change.after_target)
            written.append(
                replace(
                    change,
                    after_edit_revision=row.edit_revision,
                    after_revision=row.metadata_revision,
                )
            )
        else:
            skipped += 1
    successful_ids = {x.row_id for x in written}
    receipt = replace(
        entry,
        edited_rows=tuple(x for x in written if x.row_id in {r.row_id for r in entry.edited_rows}),
        propagated_rows=tuple(
            x for x in written if x.row_id in {r.row_id for r in entry.propagated_rows}
        ),
    )
    history.record_group(receipt, kind=kind)
    return GroupUndoResult(
        applied_rows=len(written),
        conflict_rows=skipped,
        failed_rules=len(blocked),
        restored_row_ids=tuple(successful_ids),
        receipt=receipt,
    )
