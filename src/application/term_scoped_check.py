"""Inspect only explicitly affected rows; never scan the book's complete history."""

import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace

from ..domain.glossary import GlossaryRule
from ..infrastructure.book_runtime_store import BookRuntimeStore, RuntimeStoreError
from .term_cancellation import check_cancelled, checked_items, text_digest
from .term_consistency import PlanRow, TermConsistencyPlan, build_term_consistency_plan
from .term_edit_evidence import LocalEditEvidence
from .term_history_plan import HistoryPlanResult


def build_scoped_check(
    *,
    book_id: str,
    rows: Sequence[PlanRow],
    rules_for_language: Callable[[str], Sequence[GlossaryRule]],
    runtime: BookRuntimeStore | None,
    exceptions: Iterable[str] = (),
    protected: Iterable[str] = (),
    retired_targets: Mapping[tuple[str, str], Sequence[str]] | None = None,
    allow_manual_patches: bool = False,
    action_rule_keys: frozenset[tuple[str, str]] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> HistoryPlanResult:
    started = time.perf_counter()
    check_cancelled(cancelled)
    plans: list[TermConsistencyPlan] = []
    checked = 0
    local_edits = LocalEditEvidence(runtime, book_id) if runtime is not None else None
    for language in sorted({row.language for row in checked_items(rows, cancelled)}):
        subset = [row for row in checked_items(rows, cancelled) if row.language == language]
        current = rules_for_language(language)
        by_id = {row.row_id: row for row in subset}
        grouped: dict[str, list[str]] = defaultdict(list)
        if runtime is not None:
            for usage in checked_items(runtime.usage_for_rows(list(by_id), language), cancelled):
                grouped[str(usage["rules_digest"])].append(str(usage["row_id"]))
        unknown: set[str] = set()
        retired: dict[str, dict[tuple[str, str], tuple[str, ...]]] = {}
        for digest, ids in grouped.items():
            assert runtime is not None
            if cancelled():
                raise RuntimeError("术语检查已停止")
            try:
                old_rules = runtime.resolve_snapshot(digest)
                checked += 1
                verified_ids: set[str] = set()
                for offset in range(0, len(ids), 512):
                    for usage in checked_items(
                        runtime.history_usage(digest, language, row_ids=ids[offset : offset + 512]),
                        cancelled,
                    ):
                        row = by_id[usage["row_id"]]
                        verified_ids.add(row.row_id)
                        if (
                            row.metadata_revision != usage["metadata_revision"]
                            or row.edit_revision != usage["edit_revision"]
                            or text_digest(row.source, cancelled) != usage["source_sha"]
                            or text_digest(row.target, cancelled) != usage["target_sha"]
                        ) and (local_edits is None or not local_edits.matches(usage, row)):
                            unknown.add(row.row_id)
                        else:
                            hits = set(json.loads(usage["hits"]))
                            retired[row.row_id] = {
                                rule.key: (rule.target, *rule.target_variants)
                                for rule in old_rules
                                if rule.source in hits
                            }
                unknown.update(set(ids) - verified_ids)
            except (RuntimeStoreError, ValueError):
                unknown.update(ids)
        plan = build_term_consistency_plan(
            book_id=book_id,
            language=language,
            rows=subset,
            rules=current,
            row_retired_targets=retired,
            retired_targets=retired_targets,
            allow_manual_patches=allow_manual_patches,
            history_unknown=unknown,
            exceptions=exceptions,
            protected=protected,
            cancelled=cancelled,
            action_rule_keys=action_rule_keys,
        )
        plans.append(
            replace(
                plan,
                history_unknown_indices=tuple(row.index for row in subset if row.row_id in unknown),
            )
        )
    if local_edits is not None:
        local_edits.flush()
    if not plans:
        plans.append(build_term_consistency_plan(book_id=book_id, language="", rows=(), rules=()))
    merged = plans[0]
    fields = (
        "patches",
        "manual_patch_proposals",
        "retranslation_indices",
        "manual_pending_indices",
        "review_items",
        "untranslated_indices",
        "language_skipped_indices",
        "language_unknown_indices",
        "exception_indices",
        "protected_indices",
        "review_pending_indices",
        "history_unknown_indices",
        "historical_indices",
    )
    summary: dict[str, int] = {}
    for plan in plans:
        for key, value in plan.summary.items():
            summary[key] = summary.get(key, 0) + value
    merged = replace(
        merged,
        **{name: tuple(item for plan in plans for item in getattr(plan, name)) for name in fields},
        summary=summary,
        has_usable_rules=any(plan.has_usable_rules for plan in plans),
        history_complete=False,
        signature=hashlib.sha256("".join(plan.signature for plan in plans).encode()).hexdigest(),
    )
    # Scoped metadata checks never certify full-book completion or dispatch work.
    return HistoryPlanResult(merged, {"total_s": time.perf_counter() - started}, checked)
