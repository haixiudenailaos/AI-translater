#!/usr/bin/env python3
"""行例外、“仅向后生效”策略与“按继承规则补修”用例（总体方案 §4.5、§6；S3-4）。

三类数据都只是**分类输入**，不是第二份规则：

* 行例外：用户对某行某术语选择“保留此处译法”，键为
  ``row_id + 规则键 + 当前译文摘要 + 规则值摘要``，译文或规则变化后自动
  复审（计划器给出 ``stale_exception`` 待核，而不是静默覆盖）；
* 仅向后策略：删除/改待定本书覆盖后，继承规则只影响后续翻译，已有正文记
  为“仅向后生效”策略引用，普通复检不自动改写；
* 按继承规则补修：显式预览继承规则、行范围与来源，确认后先落新的策略块，
  再原子发布解除保护引用 + pending；取消或失败时原保护不变。

本模块不访问 UI/API，不学习术语，不自动扩散正文。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ..domain.book_consistency import PendingSyncChange
from ..domain.book_glossary import BookGlossaryDocument
from ..domain.glossary import GlossaryRule, normalize_target_language, select_glossary_rules
from .glossary_matching import GlossaryMatcher, match_target
from .term_consistency import (
    PlanRow,
    forward_policy_identity,
    forward_policy_key,
    row_rule_key,
    row_rule_prefix,
    rule_execution_digest,
)

if TYPE_CHECKING:
    from ..infrastructure.book_runtime_store import BookRuntimeStore
    from .book_glossary_store import BookGlossaryStore

logger = logging.getLogger(__name__)

POLICY_SET_KIND = "policy"
EXCEPTION_SET_KIND = "exception"
#: 行例外上限：达到上限后拒绝新增，先让用户清理，避免无限增长。
MAX_ROW_EXCEPTIONS = 100_000


def _usable_rules(rules: Iterable[GlossaryRule], language: str) -> list[GlossaryRule]:
    normalized = normalize_target_language(language)
    return [
        rule
        for rule in select_glossary_rules(rules, normalized)
        if rule.source.strip() and rule.target.strip()
    ]


@dataclass(frozen=True, slots=True)
class ExceptionCandidate:
    """一条“保留此处译法”候选：该行该术语当前不符合规则。"""

    index: int
    row_id: str
    rule_key: tuple[str, str]
    source_term: str
    current_target: str
    key: str


def build_exception_candidates(
    rows: Sequence[PlanRow], rules: Sequence[GlossaryRule], *, language: str
) -> tuple[ExceptionCandidate, ...]:
    """列出可被“保留此处译法”保护的行/术语（只为明确违规项生成）。"""
    normalized = normalize_target_language(language)
    usable = _usable_rules(rules, normalized)
    if not usable:
        return ()
    matcher = GlossaryMatcher(rule.source for rule in usable)
    by_source: dict[str, list[GlossaryRule]] = {}
    for rule in usable:
        by_source.setdefault(rule.source, []).append(rule)
    candidates: list[ExceptionCandidate] = []
    for row in rows:
        if not row.source.strip() or not row.target.strip():
            continue
        if not row.language or normalize_target_language(row.language) != normalized:
            continue
        for source_term in matcher.find(row.source):
            for rule in by_source.get(source_term, ()):
                result = match_target(
                    row.target,
                    rule.target,
                    target_language=normalized,
                    mode=rule.target_match_mode,
                    variants=rule.target_variants,
                )
                if result.confirmed:
                    continue
                candidates.append(
                    ExceptionCandidate(
                        index=row.index,
                        row_id=row.row_id,
                        rule_key=rule.key,
                        source_term=rule.source,
                        current_target=row.target,
                        key=row_rule_key(row.row_id, rule, row.target),
                    )
                )
    return tuple(candidates)


@dataclass(frozen=True, slots=True)
class RowExceptionResult:
    committed: bool
    set_ref: str = ""
    added: int = 0
    total: int = 0
    reason: str = ""


def publish_row_exceptions(
    *,
    store: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    keys: Iterable[str],
    require_enabled: bool = False,
) -> RowExceptionResult:
    from contextlib import nullcontext

    with runtime.preparation_scope() if runtime is not None else nullcontext():
        return _publish_row_exceptions(
            store=store, runtime=runtime, keys=keys, require_enabled=require_enabled
        )


def _publish_row_exceptions(
    *,
    store: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    keys: Iterable[str],
    require_enabled: bool = False,
) -> RowExceptionResult:
    """把“保留此处译法”键并入本书例外集合，并原子发布引用。"""
    from .book_state_mutation import BookStateConflict, BookStateMutation

    new_keys = {str(item) for item in keys if str(item)}
    if not new_keys:
        return RowExceptionResult(committed=False, reason="没有可保留的行例外。")
    document = store.load()
    if document is None:
        return RowExceptionResult(committed=False, reason="本书术语表不可读，未发布例外。")
    if require_enabled and not document.consistency.enabled:
        return RowExceptionResult(committed=False, reason="术语一致性模式未启用。")
    if runtime is None:
        return RowExceptionResult(committed=False, reason="缺少运行数据库，未发布例外。")
    ref = document.consistency.row_term_exceptions_ref
    try:
        before_count = runtime.immutable_set_count(ref) if ref else 0
        set_ref = (
            runtime.update_immutable_set(ref, additions=new_keys)
            if ref
            else runtime.publish_immutable_set(EXCEPTION_SET_KIND, new_keys)
        )
        total = runtime.immutable_set_count(set_ref)
    except Exception as exc:  # noqa: BLE001 - unreadable protection must fail closed
        logger.warning("行例外集合不可读，拒绝覆盖: %s", exc)
        return RowExceptionResult(committed=False, reason="已有行例外集合不可读，未发布例外。")
    if total > MAX_ROW_EXCEPTIONS:
        runtime.delete_prepare_token(f"set-{set_ref}")
        return RowExceptionResult(
            committed=False,
            reason=(f"行例外已达到上限（{MAX_ROW_EXCEPTIONS} 项），请先清理不再需要的例外再新增。"),
        )
    try:
        BookStateMutation(store, runtime).commit(
            lambda doc, ref=set_ref: replace(
                doc,
                consistency=replace(doc.consistency, row_term_exceptions_ref=ref),
            ),
            expected_revision=document.revision,
            require_runtime=True,
        )
    except (BookStateConflict, RuntimeError) as exc:
        return RowExceptionResult(committed=False, reason=str(exc))
    finally:
        runtime.delete_prepare_token(f"set-{set_ref}")
    return RowExceptionResult(
        committed=True,
        set_ref=set_ref,
        added=total - before_count,
        total=total,
    )


@dataclass(frozen=True, slots=True)
class InheritedRuleCandidate:
    """一条可显式补修的继承规则及其受影响行。"""

    rule_key: tuple[str, str]
    source_term: str
    inherited_target: str
    row_indices: tuple[int, ...]
    manual_row_indices: tuple[int, ...]
    policy_keys: tuple[str, ...]
    #: Preview samples only; whole translated rows are not term bindings.
    observed_targets: tuple[str, ...] = ()
    execution_digest: str = ""


@dataclass(frozen=True, slots=True)
class InheritedRepairPreview:
    language: str
    candidates: tuple[InheritedRuleCandidate, ...] = ()
    mode_enabled: bool = False
    reason: str = ""

    @property
    def has_work(self) -> bool:
        return bool(self.candidates)

    @property
    def row_count(self) -> int:
        return len({index for item in self.candidates for index in item.row_indices})

    @property
    def policy_keys(self) -> tuple[str, ...]:
        return tuple(sorted({key for item in self.candidates for key in item.policy_keys}))

    def summary_lines(self) -> tuple[str, ...]:
        return tuple(
            f"{item.source_term} → {item.inherited_target}：{len(item.row_indices)} 行"
            f"（人工 {len(item.manual_row_indices)} 行，解除保护 {len(item.policy_keys)} 项）"
            for item in self.candidates
        )


def build_inherited_repair_preview(
    *,
    language: str,
    rows: Sequence[PlanRow],
    book_rules: Sequence[GlossaryRule],
    inherited_rules: Sequence[GlossaryRule],
    policies: Iterable[str] = (),
    mode_enabled: bool = False,
) -> InheritedRepairPreview:
    """预览“按继承规则补修”：只列本书没有覆盖、且已有正文不符合的行。"""
    normalized = normalize_target_language(language)
    from ..domain.book_glossary import merge_effective_rules

    effective = set(merge_effective_rules(inherited_rules, book_rules, normalized))
    overridden = {rule.key for rule in _usable_rules(book_rules, normalized)}
    candidates_rules = [
        rule
        for rule in _usable_rules(inherited_rules, normalized)
        if rule.key not in overridden and rule in effective
    ]
    if not candidates_rules:
        return InheritedRepairPreview(
            language=normalized,
            mode_enabled=mode_enabled,
            reason="本书该语言没有可见的继承规则（已被本书覆盖或全局无此规则）。",
        )
    policy_set = {str(item) for item in policies if str(item)}
    policy_index: dict[str, list[str]] = {}
    for key in policy_set:
        policy_index.setdefault(forward_policy_identity(key), []).append(key)
    matcher = GlossaryMatcher(rule.source for rule in candidates_rules)
    by_source: dict[str, list[GlossaryRule]] = {}
    for rule in candidates_rules:
        by_source.setdefault(rule.source, []).append(rule)
    grouped: dict[tuple[str, str], tuple[list[int], list[int], list[str], list[str]]] = {}
    for row in rows:
        if not row.source.strip() or not row.target.strip():
            continue
        if not row.language or normalize_target_language(row.language) != normalized:
            continue
        for source_term in matcher.find(row.source):
            for rule in by_source.get(source_term, ()):
                result = match_target(
                    row.target,
                    rule.target,
                    target_language=normalized,
                    mode=rule.target_match_mode,
                    variants=rule.target_variants,
                )
                if result.confirmed:
                    continue
                indices, manual, keys, observed = grouped.setdefault(rule.key, ([], [], [], []))
                if row.index not in indices:
                    indices.append(row.index)
                if row.manual and row.index not in manual:
                    manual.append(row.index)
                if row.target not in observed and len(observed) < 4:
                    observed.append(row.target)
                for identity in (
                    forward_policy_key(row.row_id, rule),
                    row_rule_prefix(row.row_id, rule),
                ):
                    for key in policy_index.get(identity, ()):
                        if key not in keys:
                            keys.append(key)
    candidates = tuple(
        InheritedRuleCandidate(
            rule_key=key,
            source_term=key[0],
            inherited_target=next(rule.target for rule in candidates_rules if rule.key == key),
            row_indices=tuple(sorted(indices)),
            manual_row_indices=tuple(sorted(manual)),
            policy_keys=tuple(sorted(keys)),
            observed_targets=tuple(observed),
            execution_digest=rule_execution_digest(
                tuple(rule for rule in candidates_rules if rule.key == key)
            ),
        )
        for key, (indices, manual, keys, observed) in sorted(grouped.items())
    )
    return InheritedRepairPreview(
        language=normalized,
        candidates=candidates,
        mode_enabled=mode_enabled,
        reason="" if candidates else "已有正文全部符合当前继承规则，无需补修。",
    )


@dataclass(frozen=True, slots=True)
class InheritedRepairResult:
    committed: bool
    released_policy_keys: tuple[str, ...] = ()
    pending_keys: tuple[str, ...] = ()
    operation_id: str = ""
    reason: str = ""


def confirm_inherited_rule_repair(
    *,
    store: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    preview: InheritedRepairPreview,
    current_inherited_rules: Callable[[], Sequence[GlossaryRule]],
    selected_rule_keys: Sequence[tuple[str, str]] | None = None,
    action_id: str = "",
) -> InheritedRepairResult:
    from contextlib import nullcontext

    with runtime.preparation_scope() if runtime is not None else nullcontext():
        return _confirm_inherited_rule_repair(
            store=store,
            runtime=runtime,
            preview=preview,
            current_inherited_rules=current_inherited_rules,
            selected_rule_keys=selected_rule_keys,
            action_id=action_id,
        )


def _confirm_inherited_rule_repair(
    *,
    store: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    preview: InheritedRepairPreview,
    current_inherited_rules: Callable[[], Sequence[GlossaryRule]],
    selected_rule_keys: Sequence[tuple[str, str]] | None = None,
    action_id: str = "",
) -> InheritedRepairResult:
    """确认解除所选策略并登记 pending；取消或失败时原保护不变。"""
    from .book_state_mutation import BookStateConflict, BookStateMutation, with_pending_change

    if not preview.candidates:
        return InheritedRepairResult(
            committed=False, reason=preview.reason or "没有可补修的继承规则。"
        )
    if runtime is None:
        return InheritedRepairResult(committed=False, reason="缺少运行数据库，未解除保护。")
    document = store.load()
    if document is None:
        return InheritedRepairResult(committed=False, reason="本书术语表不可读，未解除保护。")
    selected = (
        {tuple(key) for key in selected_rule_keys}
        if selected_rule_keys is not None
        else {item.rule_key for item in preview.candidates}
    )
    chosen = [item for item in preview.candidates if item.rule_key in selected]
    if not chosen:
        return InheritedRepairResult(committed=False, reason="未选择任何继承规则。")

    def validate_inherited(current: BookGlossaryDocument) -> None:
        from ..domain.book_glossary import merge_effective_rules

        inherited = tuple(current_inherited_rules())
        overridden = {
            rule.key for rule in _usable_rules(current.confirmed_rules(), preview.language)
        }
        effective = {
            rule.key: rule
            for rule in merge_effective_rules(
                inherited, current.confirmed_rules(), preview.language
            )
            if rule.key not in overridden
        }
        for item in chosen:
            rule = effective.get(item.rule_key)
            if (
                rule is None
                or not item.execution_digest
                or rule_execution_digest((rule,)) != item.execution_digest
            ):
                raise BookStateConflict("继承规则已变化，请重新预览；未解除保护。")

    try:
        validate_inherited(document)
    except (BookStateConflict, RuntimeError) as exc:
        return InheritedRepairResult(committed=False, reason=str(exc))
    released = tuple(sorted({key for item in chosen for key in item.policy_keys}))
    existing_ref = document.consistency.forward_only_policies_ref
    try:
        new_ref = (
            runtime.update_immutable_set(existing_ref, removals=released) if existing_ref else ""
        )
        if new_ref and not runtime.immutable_set_count(new_ref):
            runtime.delete_prepare_token(f"set-{new_ref}")
            new_ref = ""
    except Exception as exc:  # noqa: BLE001 - unreadable protection must fail closed
        logger.warning("仅向后策略块不可读，拒绝解除保护: %s", exc)
        return InheritedRepairResult(committed=False, reason="已有仅向后策略块不可读，未解除保护。")
    operation_id = action_id or uuid.uuid4().hex
    pending_keys = tuple(sorted({f"{item.rule_key[0]}\x1f{item.rule_key[1]}" for item in chosen}))

    def transform(current: BookGlossaryDocument) -> BookGlossaryDocument:
        validate_inherited(current)
        updated = current
        for item in chosen:
            updated = with_pending_change(
                updated,
                PendingSyncChange(
                    rule_key=f"{item.rule_key[0]}\x1f{item.rule_key[1]}",
                    language=preview.language,
                    # Only verified usage/rule history may supply old term fragments.
                    # The preview's full-row samples must never become replacements.
                    status="pending",
                ),
            )
        consistency = replace(
            updated.consistency,
            forward_only_policies_ref=new_ref,
        )
        return replace(updated, consistency=consistency)

    try:
        result = BookStateMutation(store, runtime).commit(
            transform,
            expected_revision=document.revision,
            operation_id=operation_id,
            require_runtime=True,
        )
    except (BookStateConflict, RuntimeError) as exc:
        return InheritedRepairResult(committed=False, reason=str(exc), operation_id=operation_id)
    finally:
        if new_ref:
            runtime.delete_prepare_token(f"set-{new_ref}")
    return InheritedRepairResult(
        committed=True,
        released_policy_keys=released,
        pending_keys=pending_keys,
        operation_id=result.operation_id,
    )


__all__ = [
    "EXCEPTION_SET_KIND",
    "POLICY_SET_KIND",
    "ExceptionCandidate",
    "InheritedRepairPreview",
    "InheritedRepairResult",
    "InheritedRuleCandidate",
    "RowExceptionResult",
    "build_exception_candidates",
    "build_inherited_repair_preview",
    "confirm_inherited_rule_repair",
    "publish_row_exceptions",
]
