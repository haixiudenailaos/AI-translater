#!/usr/bin/env python3
"""术语一致性计划器（总体方案 §5.3、§5.4）。

纯数据、无 UI/API：主线程冻结书籍/会话/文档/规则输入，后台生成
``patches``（可安全最小片段修补）、``manual_patch_proposals``（其他人工行
待应用）、``retranslation_indices``（明确违规机器行稀疏重译）、
``review_items``（歧义/待核）、``untranslated_indices`` 与语言跳过集合。

不把“含待核/空译文的非符合行”直接当成自动派发集合；只有能唯一定位术语
片段且边界有效的修补才可自动执行。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache

from ..domain.glossary import GlossaryRule, normalize_target_language, select_glossary_rules
from .glossary_matching import (
    GlossaryMatcher,
    PreparedTargetText,
    TargetMatchState,
    match_target,
)
from .term_cancellation import Cancelled, check_cancelled, checked_items, text_digest
from .translation_document import TranslationDocument

#: 计划详情上限（完整待办按行号分页读取，不写入状态）。
MAX_PLAN_DETAILS = 100


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PlanRow:
    """冻结的逐行输入；``language`` 为空表示未知。"""

    index: int
    row_id: str
    source: str
    target: str
    manual: bool = False
    language: str = ""
    metadata_revision: int = 0
    edit_revision: int = 0


@dataclass(frozen=True, slots=True)
class FragmentPatch:
    """一条可最小替换的术语片段修补。"""

    index: int
    row_id: str
    rule_key: tuple[str, str]
    source_term: str
    old_fragment: str
    new_fragment: str
    span: tuple[int, int]
    expected_target: str
    metadata_revision: int
    manual: bool = False

    def apply(self, target: str) -> str:
        start, end = self.span
        if start < 0 or end < start:
            raise ValueError("该提议没有可安全定位的片段，需人工确认")
        if target[start:end] != self.old_fragment:
            raise ValueError("目标片段已变化，拒绝写回旧计划")
        return target[:start] + self.new_fragment + target[end:]


@dataclass(frozen=True, slots=True)
class ReviewItem:
    index: int
    row_id: str
    source_term: str
    reason: str
    state: str = "possible"
    metadata_revision: int = 0
    manual: bool = False


@dataclass(frozen=True, slots=True)
class TermConsistencyPlan:
    book_id: str
    language: str
    signature: str
    rules_digest: str
    patches: tuple[FragmentPatch, ...] = ()
    manual_patch_proposals: tuple[FragmentPatch, ...] = ()
    retranslation_indices: tuple[int, ...] = ()
    review_items: tuple[ReviewItem, ...] = ()
    untranslated_indices: tuple[int, ...] = ()
    language_skipped_indices: tuple[int, ...] = ()
    language_unknown_indices: tuple[int, ...] = ()
    exception_indices: tuple[int, ...] = ()
    protected_indices: tuple[int, ...] = ()
    summary: Mapping[str, int] = field(default_factory=lambda: dict[str, int]())
    manual_pending_indices: tuple[int, ...] = ()
    history_complete: bool = True
    historical_indices: tuple[int, ...] = ()
    history_unknown_indices: tuple[int, ...] = ()
    review_pending_indices: tuple[int, ...] = ()
    execution_rule_digests: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())
    has_usable_rules: bool = True

    @property
    def has_actionable_work(self) -> bool:
        return bool(
            self.patches
            or self.manual_patch_proposals
            or self.manual_pending_indices
            or self.retranslation_indices
        )

    @property
    def is_fully_synced(self) -> bool:
        return not (
            not self.has_usable_rules
            or not self.history_complete
            or self.patches
            or self.manual_patch_proposals
            or self.manual_pending_indices
            or self.retranslation_indices
            or self.review_items
            or self.review_pending_indices
            or self.language_unknown_indices
        )


def _rule_targets(rule: GlossaryRule) -> tuple[str, ...]:
    return (rule.target, *rule.target_variants)


def locate_unique_fragment(
    target: str, fragment: str, *, language: str, mode: object, cancelled: Cancelled = None
) -> tuple[int, int] | None:
    """在原文坐标中定位唯一合法片段；多重出现或边界不明返回 ``None``。"""
    if not fragment:
        return None
    # Uniqueness uses the matcher's NFC/casefold semantics. A raw lowercase
    # occurrence is not unique when an uppercase equivalent is also present.
    folded = PreparedTargetText(target, cancelled=cancelled).text
    folded_fragment = PreparedTargetText(fragment).text
    folded_spans = _fragment_spans(
        folded, folded_fragment, language=language, mode=mode, cancelled=cancelled
    )
    if len(folded_spans) != 1:
        return None
    starts = _find_all(target, fragment, cancelled)
    valid: list[int] = []
    for start in checked_items(starts, cancelled):
        end = start + len(fragment)
        probe = FragmentProbe(target, start, end, language=language, mode=mode)
        if probe.valid():
            valid.append(start)
    if len(valid) != 1:
        return None
    start = valid[0]
    folded_start = len(PreparedTargetText(target[:start]).text)
    folded_end = len(PreparedTargetText(target[: start + len(fragment)]).text)
    if folded_spans[0] != (folded_start, folded_end):
        return None
    return start, start + len(fragment)


def _fragment_spans(
    text: str, fragment: str, *, language: str, mode: object, cancelled: Cancelled = None
) -> list[tuple[int, int]]:
    if not fragment:
        return []
    return [
        (start, start + len(fragment))
        for start in _find_all(text, fragment, cancelled)
        if FragmentProbe(text, start, start + len(fragment), language=language, mode=mode).valid()
    ]


class FragmentProbe:
    """复用匹配器的边界判定，但不把整句当成术语。"""

    def __init__(self, text: str, start: int, end: int, *, language: str, mode: object) -> None:
        self.text = text
        self.start = start
        self.end = end
        self.language = language
        self.mode = mode

    def valid(self) -> bool:
        # 通过 match_target 的严格边界路径：把片段视为“允许译法”检查。
        fragment = self.text[self.start : self.end]
        if not fragment:
            return False
        # Keep both neighbours while excluding other occurrences. A legal
        # case-folded match elsewhere must never authorise this exact span.
        probe_start = max(0, self.start - 1)
        probe_end = min(len(self.text), self.end + 1)
        result = match_target(
            self.text[probe_start:probe_end],
            fragment,
            target_language=self.language,
            mode=self.mode,  # type: ignore[arg-type]
        )
        return result.confirmed


def _find_all(text: str, fragment: str, cancelled: Cancelled = None) -> list[int]:
    starts: list[int] = []
    start = text.find(fragment)
    while start >= 0:
        if len(starts) % 256 == 0:
            check_cancelled(cancelled)
        starts.append(start)
        start = text.find(fragment, start + 1)
    return starts


def build_term_consistency_plan(
    *,
    book_id: str,
    language: str,
    rows: Sequence[PlanRow],
    rules: Sequence[GlossaryRule],
    retired_targets: Mapping[tuple[str, str], Sequence[str]] | None = None,
    exceptions: Iterable[str] = (),
    protected: Iterable[str] = (),
    allow_manual_patches: bool = False,
    max_details: int = MAX_PLAN_DETAILS,
    row_retired_targets: Mapping[str, Mapping[tuple[str, str], Sequence[str]]] | None = None,
    history_unknown: Iterable[str] = (),
    input_signature: str = "",
    action_rule_keys: frozenset[tuple[str, str]] | None = None,
    cancelled: Cancelled = None,
) -> TermConsistencyPlan:
    """按冻结输入生成分类结果；同一行可落在多个分类中。

    ``exceptions`` 是用户显式“保留此处译法”的行例外，``protected`` 是
    “仅向后生效”的继承策略（删除本书覆盖后已有正文不自动切换）。两者都
    阻断自动修补；例外在译文/规则变化后重新核验并交给用户确认。
    """
    check_cancelled(cancelled)
    normalized = normalize_target_language(language)
    usable = [
        rule
        for rule in select_glossary_rules(rules, normalized)
        if rule.source.strip() and rule.target.strip()
    ]
    matcher = GlossaryMatcher(rule.source for rule in usable)
    by_source: dict[str, list[GlossaryRule]] = {}
    for rule in usable:
        by_source.setdefault(rule.source, []).append(rule)

    @lru_cache(maxsize=2048)
    def source_hits(source: str) -> tuple[str, ...]:
        return tuple(matcher.find(source, cancelled=cancelled))

    @lru_cache(maxsize=4096)
    def target_result(target: str, rule: GlossaryRule):
        return match_target(
            target,
            rule.target,
            target_language=normalized,
            mode=rule.target_match_mode,
            variants=rule.target_variants,
            cancelled=cancelled,
        )

    retired_map = {
        key: tuple(item for item in value if item) for key, value in (retired_targets or {}).items()
    }
    exception_set = set(exceptions)
    protected_set = set(protected)
    protected_identities = {forward_policy_identity(key) for key in protected_set}
    exception_prefixes = _policy_prefixes(exception_set)
    patches: list[FragmentPatch] = []
    proposals: list[FragmentPatch] = []
    manual_pending: set[int] = set()
    retranslation: list[int] = []
    reviews: list[ReviewItem] = []
    untranslated: list[int] = []
    skipped: list[int] = []
    unknown: list[int] = []
    excepted: list[int] = []
    protected_rows: list[int] = []
    detail_budget = max(0, max_details)
    proposal_budget = max(0, max_details)
    review_pending: set[int] = set()
    review_count = 0

    def add_review(row: PlanRow, source: str, reason: str, state: str) -> None:
        nonlocal detail_budget, review_count
        review_pending.add(row.index)
        if (
            source
            and action_rule_keys is not None
            and not any(rule.key in action_rule_keys for rule in by_source.get(source, ()))
        ):
            return
        review_count += 1
        if detail_budget:
            reviews.append(
                ReviewItem(
                    row.index,
                    row.row_id,
                    source,
                    reason,
                    state,
                    row.metadata_revision,
                    row.manual,
                )
            )
            detail_budget -= 1

    history_unknown_set = set(history_unknown)
    for row in checked_items(rows, cancelled):
        if not row.source.strip():
            continue
        if not row.target.strip():
            untranslated.append(row.index)
            continue
        if row.language:
            if normalize_target_language(row.language) != normalized:
                skipped.append(row.index)
                continue
        else:
            unknown.append(row.index)
            add_review(row, "", "译文语言未知，请先显式标注语言", "unknown_language")
            continue
        if row.row_id in history_unknown_set:
            add_review(row, "", "历史证据尚未核验，请免费续查", "history_unknown")
            continue
        hits = source_hits(row.source)
        if not hits:
            continue
        for source_term in hits:
            for rule in by_source.get(source_term, ()):
                check_cancelled(cancelled)
                actionable = action_rule_keys is None or rule.key in action_rule_keys
                result = target_result(row.target, rule)
                if result.confirmed:
                    continue
                prefix = row_rule_prefix(row.row_id, rule)
                policy_key = row_rule_key(row.row_id, rule, row.target)
                if policy_key in exception_set or prefix in exception_set:
                    if row.index not in excepted:
                        excepted.append(row.index)
                    continue
                if (
                    forward_policy_key(row.row_id, rule) in protected_identities
                    or prefix in protected_set
                ):
                    if row.index not in protected_rows:
                        protected_rows.append(row.index)
                    continue
                if prefix in exception_prefixes:
                    # 例外建立后译文或规则已变化：重新核验，不静默改写旧结果。
                    add_review(
                        row,
                        rule.source,
                        "此前保留的例外已随译文或规则变化失效，请重新确认",
                        "stale_exception",
                    )
                    continue
                if result.state is TargetMatchState.POSSIBLE or result.needs_review:
                    add_review(row, rule.source, "词形/分词不确定，需人工确认", result.state.value)
                    continue
                patch = _build_patch(
                    row,
                    rule,
                    tuple(
                        dict.fromkeys(
                            (
                                *retired_map.get(rule.key, ()),
                                *(
                                    (row_retired_targets or {})
                                    .get(row.row_id, {})
                                    .get(rule.key, ())
                                ),
                            )
                        )
                    ),
                    result.state,
                    cancelled=cancelled,
                )
                if patch is not None:
                    if _ambiguous_patch_owner(
                        row,
                        rule,
                        patch,
                        hits,
                        by_source,
                        retired_map,
                        (row_retired_targets or {}).get(row.row_id, {}),
                        cancelled,
                    ):
                        add_review(
                            row,
                            rule.source,
                            "旧译片段也可能属于其他术语，请人工确认",
                            "ambiguous_owner",
                        )
                        continue
                    if row.manual and not allow_manual_patches:
                        if actionable:
                            manual_pending.add(row.index)
                        if actionable and proposal_budget:
                            proposals.append(patch)
                            proposal_budget -= 1
                    elif actionable:
                        patches.append(patch)
                    continue
                if result.state is TargetMatchState.MISSING and not result.needs_review:
                    historical_targets = (
                        *retired_map.get(rule.key, ()),
                        *(row_retired_targets or {}).get(row.row_id, {}).get(rule.key, ()),
                    )
                    folded_target = PreparedTargetText(row.target, cancelled=cancelled).text
                    if any(
                        len(
                            _fragment_spans(
                                folded_target,
                                PreparedTargetText(old).text,
                                language=normalized,
                                mode=rule.target_match_mode,
                                cancelled=cancelled,
                            )
                        )
                        > 1
                        for old in historical_targets
                        if old
                    ):
                        add_review(
                            row,
                            rule.source,
                            "旧译法有多个可能位置，需人工确认",
                            "ambiguous_fragment",
                        )
                        continue
                    if row.manual:
                        if actionable:
                            manual_pending.add(row.index)
                        if actionable and proposal_budget:
                            proposals.append(
                                FragmentPatch(
                                    index=row.index,
                                    row_id=row.row_id,
                                    rule_key=rule.key,
                                    source_term=rule.source,
                                    old_fragment="",
                                    new_fragment=rule.target,
                                    span=(-1, -1),
                                    expected_target=row.target,
                                    metadata_revision=row.metadata_revision,
                                    manual=True,
                                )
                            )
                            proposal_budget -= 1
                        continue
                    if actionable:
                        retranslation.append(row.index)
                    continue
                add_review(row, rule.source, "词形/分词不确定，需人工确认", result.state.value)

    # A whole-line rewrite would also rewrite the other, protected or ambiguous
    # terms. Safe independent fragments can still be applied locally.
    retranslation = sorted(
        set(retranslation) - review_pending - set(excepted) - set(protected_rows)
    )

    signature = input_signature or _plan_signature(
        book_id=book_id,
        language=normalized,
        rows=rows,
        rules=usable,
        allow_manual_patches=allow_manual_patches,
        exceptions=exception_set,
        protected=protected_set,
        cancelled=cancelled,
    )
    if action_rule_keys is not None:
        signature = _sha(signature + json.dumps(sorted(action_rule_keys), ensure_ascii=False))[:32]
    summary: dict[str, int] = {
        "rows_checked": len(rows),
        "patches": len(patches),
        "manual_patch_proposals": len(manual_pending),
        "retranslation_indices": len(retranslation),
        "review_items": review_count,
        "untranslated_indices": len(untranslated),
        "language_skipped_indices": len(skipped),
        "language_unknown_indices": len(unknown),
        "exception_indices": len(excepted),
        "protected_indices": len(protected_rows),
    }
    return TermConsistencyPlan(
        book_id=book_id,
        language=normalized,
        signature=signature,
        rules_digest=_rules_digest(usable),
        patches=tuple(patches),
        manual_patch_proposals=tuple(proposals),
        manual_pending_indices=tuple(sorted(manual_pending)),
        retranslation_indices=tuple(sorted(set(retranslation))),
        review_items=tuple(reviews),
        review_pending_indices=tuple(sorted(review_pending)),
        untranslated_indices=tuple(sorted(untranslated)),
        language_skipped_indices=tuple(sorted(skipped)),
        language_unknown_indices=tuple(sorted(unknown)),
        exception_indices=tuple(sorted(set(excepted))),
        protected_indices=tuple(sorted(set(protected_rows))),
        summary=summary,
        has_usable_rules=bool(usable),
    )


def _policy_prefixes(keys: Iterable[str]) -> frozenset[str]:
    """取“行 + 规则”前缀，用于识别同一条目的旧版本（需重新核验）。"""
    return frozenset(key.rsplit("\x1f", 2)[0] for key in keys if key.count("\x1f") == 4)


def row_rule_prefix(row_id: str, rule: GlossaryRule) -> str:
    """行例外/仅向后策略的稳定前缀（行身份 + 规则键）。"""
    return f"{row_id}\x1f{rule.key[0]}\x1f{normalize_target_language(rule.key[1])}"


def row_rule_key(row_id: str, rule: GlossaryRule, target: str) -> str:
    """完整例外键：绑定当前译文摘要与规则值摘要，变化后自动复审。"""
    value_digest = _sha(
        "\x1f".join((rule.target, rule.target_match_mode.value, *sorted(rule.target_variants)))
    )[:16]
    return f"{row_rule_prefix(row_id, rule)}\x1f{_sha(target)[:16]}\x1f{value_digest}"


def forward_policy_identity(key: str) -> str:
    """旧策略保留的整行摘要只是证据，其他术语修补不解除此规则的保护。"""
    parts = key.split("\x1f")
    if len(parts) == 5:
        return "\x1f".join((*parts[:3], parts[4]))
    return key


def forward_policy_key(row_id: str, rule: GlossaryRule) -> str:
    """前向策略绑定稳定行、原规则语言及执行值，不绑定整行译文。"""
    return forward_policy_identity(row_rule_key(row_id, rule, ""))


def _ambiguous_patch_owner(
    row: PlanRow,
    rule: GlossaryRule,
    patch: FragmentPatch,
    hits: Sequence[str],
    by_source: Mapping[str, Sequence[GlossaryRule]],
    retired: Mapping[tuple[str, str], Sequence[str]],
    row_retired: Mapping[tuple[str, str], Sequence[str]],
    cancelled: Cancelled,
) -> bool:
    """Uniqueness of a span does not establish ownership by a source term."""
    folded = PreparedTargetText(row.target, cancelled=cancelled).text
    start = len(PreparedTargetText(row.target[: patch.span[0]]).text)
    end = len(PreparedTargetText(row.target[: patch.span[1]]).text)
    for source in checked_items(hits, cancelled):
        for other in by_source.get(source, ()):
            if other.key == rule.key:
                continue
            for spelling in (
                *_rule_targets(other),
                *retired.get(other.key, ()),
                *row_retired.get(other.key, ()),
            ):
                for left, right in _fragment_spans(
                    folded,
                    PreparedTargetText(spelling).text,
                    language=row.language,
                    mode=other.target_match_mode,
                    cancelled=cancelled,
                ):
                    if left < end and start < right:
                        return True
    return False


def _build_patch(
    row: PlanRow,
    rule: GlossaryRule,
    retired: Sequence[str],
    state: TargetMatchState,
    *,
    cancelled: Cancelled = None,
) -> FragmentPatch | None:
    """只在唯一、边界有效且幂等时生成片段修补。"""
    if not retired:
        return None
    present = any(
        match_target(
            row.target,
            spelling,
            target_language=row.language,
            mode=rule.target_match_mode,
            cancelled=cancelled,
        ).confirmed
        for spelling in _rule_targets(rule)
    )
    if present:
        return None
    if state not in (TargetMatchState.MISSING, TargetMatchState.POSSIBLE):
        return None
    if not retired:
        return None
    candidates: list[tuple[str, tuple[int, int]]] = []
    for old in checked_items(retired, cancelled):
        if old == rule.target or old in rule.target_variants:
            continue
        span = locate_unique_fragment(
            row.target, old, language=row.language, mode=rule.target_match_mode, cancelled=cancelled
        )
        if span is not None:
            candidates.append((old, span))
    if len(candidates) != 1:
        return None
    old_fragment, span = candidates[0]
    return FragmentPatch(
        index=row.index,
        row_id=row.row_id,
        rule_key=rule.key,
        source_term=rule.source,
        old_fragment=old_fragment,
        new_fragment=rule.target,
        span=span,
        expected_target=row.target,
        metadata_revision=row.metadata_revision,
        manual=row.manual,
    )


def _rules_digest(rules: Sequence[GlossaryRule]) -> str:
    payload = sorted(
        (
            rule.source,
            rule.target,
            normalize_target_language(rule.target_language),
            rule.target_match_mode.value,
            tuple(sorted(rule.target_variants)),
        )
        for rule in rules
    )
    return _sha(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))[:16]


rule_execution_digest = _rules_digest


def _plan_signature(
    *,
    book_id: str,
    language: str,
    rows: Sequence[PlanRow],
    rules: Sequence[GlossaryRule],
    allow_manual_patches: bool,
    exceptions: set[str],
    protected: set[str],
    cancelled: Cancelled = None,
) -> str:
    hasher = hashlib.sha256()
    for row in checked_items(rows, cancelled):
        hasher.update(
            json.dumps(
                [
                    row.row_id,
                    text_digest(row.source, cancelled),
                    text_digest(row.target, cancelled),
                    row.manual,
                    row.language,
                    row.metadata_revision,
                    row.edit_revision,
                ],
                ensure_ascii=False,
            ).encode()
        )
    row_digest = hasher.hexdigest()
    return _sha(
        json.dumps(
            [
                book_id,
                language,
                _rules_digest(rules),
                row_digest,
                bool(allow_manual_patches),
                _sha(",".join(sorted(exceptions))),
                _sha(",".join(sorted(protected))),
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )[:32]


def apply_plan_patches(
    document: TranslationDocument, patches: Sequence[FragmentPatch]
) -> dict[str, int]:
    """把片段修补写回文档；每行写前再次核对摘要/版本。

    同一行可包含多个互不重叠的独立术语片段：按区间从右到左应用，避免先写
    左侧片段改变右侧偏移；重叠区间一律视为冲突，不猜执行顺序。
    返回 applied 为修改行数，skipped/conflicts 为片段数。
    """
    applied = 0
    skipped = 0
    conflicts = 0
    by_row: dict[int, list[FragmentPatch]] = {}
    for patch in patches:
        by_row.setdefault(patch.index, []).append(patch)
    for index, row_patches in sorted(by_row.items()):
        try:
            row = document.row(index)
        except IndexError:
            skipped += len(row_patches)
            continue
        applicable: list[FragmentPatch] = []
        for patch in row_patches:
            if patch.span[0] < 0:
                skipped += 1
                continue
            if (
                row.row_id != patch.row_id
                or row.target != patch.expected_target
                or row.metadata_revision != patch.metadata_revision
            ):
                conflicts += 1
                continue
            applicable.append(patch)
        if not applicable:
            continue
        ordered = sorted(applicable, key=lambda item: item.span[0], reverse=True)
        overlapped = False
        for previous, current in zip(ordered, ordered[1:], strict=False):
            if current.span[1] > previous.span[0]:
                overlapped = True
                break
        if overlapped:
            conflicts += len(ordered)
            continue
        target = row.target
        try:
            for patch in ordered:
                target = patch.apply(target)
        except ValueError:
            conflicts += len(ordered)
            continue
        if target == row.target:
            skipped += len(ordered)
            continue
        if document.apply_term_target(index, target):
            applied += 1
        else:
            skipped += len(ordered)
    return {"applied": applied, "skipped": skipped, "conflicts": conflicts}


__all__ = [
    "MAX_PLAN_DETAILS",
    "FragmentPatch",
    "PlanRow",
    "ReviewItem",
    "TermConsistencyPlan",
    "apply_plan_patches",
    "build_term_consistency_plan",
    "row_rule_key",
    "row_rule_prefix",
]
