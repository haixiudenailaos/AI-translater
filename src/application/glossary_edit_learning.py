#!/usr/bin/env python3
"""人工译文差异 → 术语映射提议（总体方案 §6.1、S3-1）。

纯函数，不访问 UI/API，也不读文件。只有“唯一、可验证、边界明确”的局部替换
才产生可直接提交的提议；整句改写、重复词归属不明、跨术语区间或词形不确定
的编辑只生成待确认项，不能静默丢失用户的同步意图。
"""

from __future__ import annotations

import difflib
import unicodedata
from dataclasses import dataclass
from typing import Literal

from ..domain.glossary import (
    GlossaryRule,
    TargetMatchMode,
    normalize_target_language,
    select_glossary_rules,
)
from .glossary_matching import GlossaryMatcher, resolve_target_match_mode

ProposalKind = Literal["confident", "ambiguous"]


@dataclass(frozen=True, slots=True)
class TermChangeProposal:
    source: str
    old_target: str
    new_target: str
    language: str
    rule_key: tuple[str, str]
    kind: ProposalKind = "confident"
    reason: str = ""

    @property
    def confident(self) -> bool:
        return self.kind == "confident"


@dataclass(frozen=True, slots=True)
class TermLearningResult:
    proposals: tuple[TermChangeProposal, ...] = ()
    ambiguous: tuple[TermChangeProposal, ...] = ()
    reason: str = ""

    @property
    def has_confident(self) -> bool:
        return any(item.confident for item in self.proposals)

    def all_items(self) -> tuple[TermChangeProposal, ...]:
        return (*self.proposals, *self.ambiguous)


def _fold_equivalent(left: str, right: str) -> bool:
    def _normal(value: str) -> str:
        return unicodedata.normalize("NFC", value).casefold()

    return _normal(left) == _normal(right)


def _is_punctuation_only(left: str, right: str) -> bool:
    def _letters(value: str) -> str:
        return "".join(char for char in value if unicodedata.category(char)[0] in "LMN")

    return left != right and _letters(left) == _letters(right)


def propose_term_changes(
    *,
    source_line: str,
    old_target: str,
    new_target: str,
    language: str,
    rules: list[GlossaryRule] | tuple[GlossaryRule, ...],
) -> TermLearningResult:
    """把一次人工译文编辑映射为术语提议；不确定时只生成待确认项。"""
    if old_target == new_target:
        return TermLearningResult(reason="译文未变化")
    if _fold_equivalent(old_target, new_target):
        return TermLearningResult(reason="仅大小写或等价 Unicode 变化，不需要更新主译法")
    if _is_punctuation_only(old_target, new_target):
        return TermLearningResult(reason="仅标点变化，不需要更新主译法")
    normalized = normalize_target_language(language)
    usable = [
        rule
        for rule in select_glossary_rules(rules, normalized)
        if rule.source.strip() and rule.target.strip()
    ]
    if not usable:
        return TermLearningResult(reason="本书没有可用于映射的确认规则")
    from .term_consistency import locate_unique_fragment

    changes = [
        op
        for op in difflib.SequenceMatcher(
            None, old_target, new_target, autojunk=False
        ).get_opcodes()
        if op[0] != "equal"
    ]
    # SequenceMatcher can combine a sentence prefix with a term's first changed
    # character. Split at punctuation so unrelated prose keeps its own interval.
    separated: list[tuple[str, int, int, int, int]] = []
    for tag, i1, i2, j1, j2 in changes:
        fragment = new_target[j1:j2]
        if tag == "replace" and i1 == 0 and j1 == 0:
            boundary = max(
                (i + 1 for i, char in enumerate(fragment[:-1]) if char in "，,；;：:。！？!?"),
                default=0,
            )
            if boundary and len(fragment) - boundary == i2 - i1:
                separated.append(("insert", i1, i1, j1, j1 + boundary))
                j1 += boundary
        separated.append((tag, i1, i2, j1, j2))
    changes = separated
    source_hits = set(GlossaryMatcher(rule.source for rule in usable).find(source_line))
    spans: list[tuple[int, int, GlossaryRule]] = []
    for rule in usable:
        if rule.source not in source_hits:
            continue
        for spelling in (rule.target, *rule.target_variants):
            span = locate_unique_fragment(
                old_target, spelling, language=normalized, mode=rule.target_match_mode
            )
            if span is not None:
                spans.append((*span, rule))
    assignments: dict[int, list[tuple[str, int, int, int, int]]] = {}
    unresolved: list[tuple[str, int, int, int, int]] = []
    for op in changes:
        _, start, end, _, _ = op
        owners = [
            i
            for i, (left, right, _) in enumerate(spans)
            if left <= start
            and end <= right
            and (start != end or left < start < right or (left == 0 and right == len(old_target)))
        ]
        if len(owners) != 1:
            unresolved.append(op)
        else:
            assignments.setdefault(owners[0], []).append(op)
    proposals: list[TermChangeProposal] = []
    ambiguous: list[TermChangeProposal] = []
    for index, ops in assignments.items():
        left, right, rule = spans[index]
        left_shift = sum(
            (j2 - j1) - (i2 - i1)
            for op in changes
            for _, i1, i2, j1, j2 in (op,)
            if i2 <= left and op not in ops
        )
        right_shift = sum((j2 - j1) - (i2 - i1) for _, i1, i2, j1, j2 in changes if i2 <= right)
        old_fragment = old_target[left:right]
        new_fragment = new_target[left + left_shift : right + right_shift]
        if (
            not new_fragment.strip()
            or _fold_equivalent(old_fragment, new_fragment)
            or _is_punctuation_only(old_fragment, new_fragment)
        ):
            continue
        # 多段片内差异同时向外增长时，不能排除把相邻改写吞进新名字。
        uncertain = (
            any(
                (i1 < right and i2 > left)
                or (
                    i1 == i2
                    and left <= i1 <= right
                    and not (
                        i1 == 0
                        and j1 == 0
                        and j2 > j1
                        and unicodedata.category(new_target[j2 - 1]).startswith("P")
                    )
                )
                for _, i1, i2, j1, j2 in unresolved
            )
            or (
                len(ops) > 1
                and len(new_fragment) != len(old_fragment)
                and normalized in {"zh", "ja", "ko"}
                and (left > 0 or right < len(old_target))
            )
            or resolve_target_match_mode(normalized, rule.target_match_mode)
            is TargetMatchMode.INFLECTED
        )
        proposal = TermChangeProposal(
            source=rule.source,
            old_target=old_fragment,
            new_target=new_fragment,
            language=normalized,
            rule_key=rule.key,
            kind="ambiguous" if uncertain else "confident",
            reason="区间外改写或词形不确定，需人工确认" if uncertain else "",
        )
        (ambiguous if uncertain else proposals).append(proposal)
    if unresolved:
        ambiguous.extend(
            TermChangeProposal(
                source="",
                old_target=old_target[i1:i2],
                new_target=new_target[j1:j2],
                language=normalized,
                rule_key=("", normalized),
                kind="ambiguous",
                reason="无法唯一映射完整术语区间，请显式设为本书术语",
            )
            for _, i1, i2, j1, j2 in unresolved
        )
    return TermLearningResult(
        proposals=tuple(proposals),
        ambiguous=tuple(ambiguous),
        reason="存在待确认差异" if ambiguous else "",
    )


__all__ = [
    "TermChangeProposal",
    "TermLearningResult",
    "propose_term_changes",
]
