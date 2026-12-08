"""Per-group cell-undo pauses; never revoke another group's authorization."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace

from ..domain.book_consistency import PendingSyncChange
from ..domain.book_glossary import BookGlossaryDocument
from ..domain.glossary import GlossaryRule
from .term_consistency import TermConsistencyPlan
from .term_run_guard import RelevantRules

CELL_UNDO_PAUSE_REASON = "单元格撤销/重做已接管原编辑；该术语组等待显式补修"


def paused_rule_keys(pending: Mapping[str, PendingSyncChange]) -> frozenset[tuple[str, str]]:
    return frozenset(
        (source, language)
        for key, change in pending.items()
        for source, _, language in (key.partition("\x1f"),)
        if change.status == "paused" and change.pause_reason == CELL_UNDO_PAUSE_REASON
    )


def pause_group(
    book: BookGlossaryDocument,
    pending: Mapping[str, PendingSyncChange],
    group_id: str,
) -> BookGlossaryDocument:
    changes = dict(pending)
    # A previously completed group may no longer have a pending entry. Recreate
    # only a still-current rule binding, never replace a newer group's change.
    for entity in book.entities:
        for rule in entity.rules:
            key = f"{rule.source}\x1f{rule.target_language}"
            if rule.operation_id == group_id and key not in changes:
                changes[key] = PendingSyncChange(
                    key, language=rule.target_language, change_group=group_id
                )
    changes = {
        key: replace(change, status="paused", pause_reason=CELL_UNDO_PAUSE_REASON)
        if change.change_group == group_id
        else change
        for key, change in changes.items()
    }
    return replace(
        book,
        consistency=replace(
            book.consistency, pending_sync_changes=changes, requires_full_check=True
        ),
    )


def filter_paused_actions(
    plan: TermConsistencyPlan,
    paused: frozenset[tuple[str, str]],
    rules: Sequence[GlossaryRule],
    source_for_index: Callable[[int], str],
) -> TermConsistencyPlan:
    """Independent fragments continue; a whole-row rewrite must respect all terms."""
    if not paused:
        return plan
    blocked = {
        item.index
        for item in (*plan.patches, *plan.manual_patch_proposals)
        if item.rule_key in paused
    }
    relevant = RelevantRules(tuple(rule for rule in rules if rule.key in paused))
    blocked.update(
        index
        for index in plan.retranslation_indices
        if relevant.for_source(source_for_index(index))
    )
    patches = tuple(item for item in plan.patches if item.rule_key not in paused)
    proposals = tuple(item for item in plan.manual_patch_proposals if item.rule_key not in paused)
    retranslation = tuple(index for index in plan.retranslation_indices if index not in blocked)
    summary = dict(plan.summary)
    summary.update(patches=len(patches), retranslation_indices=len(retranslation))
    return replace(
        plan,
        patches=patches,
        manual_patch_proposals=proposals,
        retranslation_indices=retranslation,
        review_pending_indices=tuple(sorted(set(plan.review_pending_indices) | blocked)),
        summary=summary,
    )
