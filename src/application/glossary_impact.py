#!/usr/bin/env python3
"""Rule-impact analysis and selective retranslation planning (plan §10, iteration 4).

Impact analysis finds, for a set of book rules: the original lines whose
source contains any alias, the lines whose current translation does not use
the rule target (local recheck), and which of those were manually edited.
Retranslation selection excludes manually edited lines by default — an
automatic task never overwrites human edits (§10).

This is deliberately NOT whole-book string replacement: the caller retranslates
the selected sparse lines through the existing line-number protocol.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import chain

from ..domain.glossary import GlossaryRule, normalize_target_language, select_glossary_rules
from ..domain.project import TranslationProject
from ..infrastructure.book_runtime_store import UsageRecord
from .glossary_activity import decode_rules, encode_rules
from .glossary_matching import GlossaryMatcher, PreparedTargetText, match_target

#: Bounded per-line detail rows (the full set is the index tuples).
MAX_DETAIL_ROWS = 50


@dataclass(frozen=True, slots=True)
class GlossaryImpactReport:
    """Result of one local recheck against current book rules."""

    checked_rules: int
    target_language: str
    #: Source lines containing any rule alias.
    affected_indices: tuple[int, ...]
    #: Translations not confirmed to use the rule target (miss + review).
    nonconforming_indices: tuple[int, ...]
    #: Subset of ``nonconforming_indices`` protected as manually edited.
    manually_edited_indices: tuple[int, ...]
    #: (line index, source term, message) — bounded sample rows.
    details: tuple[tuple[int, str, str], ...]
    historical_indices: tuple[int, ...] = ()
    historical_batch_ids: tuple[str, ...] = ()

    @property
    def retranslatable_indices(self) -> tuple[int, ...]:
        """Nonconforming lines a retranslation run may rewrite."""
        blocked = set(self.manually_edited_indices)
        return tuple(index for index in self.nonconforming_indices if index not in blocked)


def analyze_book_rule_impact(
    project: TranslationProject,
    rules: Sequence[GlossaryRule],
    *,
    target_language: str | None = None,
    max_details: int = MAX_DETAIL_ROWS,
    usage_rows: Iterable[Mapping[str, object]] = (),
    usage_refs: Iterable[UsageRecord] = (),
    resolve_snapshot: Callable[[str], tuple[GlossaryRule, ...]] | None = None,
    current_execution_rules: Sequence[GlossaryRule] | None = None,
) -> GlossaryImpactReport:
    """Local recheck: which lines violate the given rules right now (§10)."""
    language = normalize_target_language(
        project.model_snapshot.target_language if target_language is None else target_language
    )
    usable = [
        rule
        for rule in select_glossary_rules(rules, language)
        if rule.source.strip() and rule.target.strip()
    ]
    matcher = GlossaryMatcher(rule.source for rule in usable)
    by_source: dict[str, list[GlossaryRule]] = {}
    for rule in usable:
        by_source.setdefault(rule.source, []).append(rule)

    current = {
        rule.source: rule
        for rule in select_glossary_rules(
            current_execution_rules if current_execution_rules is not None else usable, language
        )
    }
    old_changed: dict[str, GlossaryRule] = {}
    historical: set[int] = set()
    batch_ids: set[str] = set()

    def reference_rows():
        cache: OrderedDict[str, tuple[tuple[GlossaryRule, ...], int]] = OrderedDict()
        cache_bytes = 0
        for record in usage_refs:
            if resolve_snapshot is None:
                raise ValueError("消费引用需要快照解析器")
            cached = cache.get(record.rules_digest)
            if cached is None:
                resolved = resolve_snapshot(record.rules_digest)
                size = sum(len(encode_rules((rule,)).encode("utf-8")) for rule in resolved)
                cache[record.rules_digest] = (resolved, size)
                cache_bytes += size
                while len(cache) > 8 or cache_bytes > 8 * 1024 * 1024:
                    _, (_, evicted_size) = cache.popitem(last=False)
                    cache_bytes -= evicted_size
            else:
                resolved = cached[0]
                cache.move_to_end(record.rules_digest)
            hit_keys = set(record.hits)
            yield {
                "index": record.row_index,
                "language": record.language,
                "batch_id": record.batch_id,
                "rules": encode_rules(tuple(rule for rule in resolved if rule.source in hit_keys)),
            }

    for row in chain(usage_rows, reference_rows()):
        if normalize_target_language(str(row.get("language", ""))) != language:
            continue
        try:
            old_rules = decode_rules(str(row.get("rules", "[]")))
        except (ValueError, TypeError, AttributeError):
            logging.getLogger(__name__).warning("忽略损坏的规则消费记录")
            continue
        changed = False
        for old in old_rules:
            new = current.get(old.source)
            if new is None or encode_rules((old,)) != encode_rules((new,)):
                old_changed[old.source] = old
                changed = True
        index = row.get("index")
        if (
            changed
            and isinstance(index, int)
            and not isinstance(index, bool)
            and 0 <= index < len(project.original_lines)
        ):
            historical.add(index)
            batch_id = str(row.get("batch_id", ""))
            if batch_id:
                batch_ids.add(batch_id)
    old_matcher = GlossaryMatcher(old_changed)

    affected: list[int] = []
    nonconforming: list[int] = []
    manually_edited: list[int] = []
    details: list[tuple[int, str, str]] = []
    for index, source in enumerate(project.original_lines):
        if not source or not source.strip():
            continue
        hits = list(matcher.find(source))
        old_hits = list(old_matcher.find(source))
        if not hits and not old_hits:
            continue
        affected.append(index)
        target = project.translated_lines[index] if index < len(project.translated_lines) else ""
        prepared_target = PreparedTargetText(target)
        violations: list[GlossaryRule] = []
        for source_term in hits:
            for rule in by_source.get(source_term, ()):
                result = match_target(
                    prepared_target,
                    rule.target,
                    target_language=language,
                    mode=rule.target_match_mode,
                    variants=rule.target_variants,
                )
                if not result.confirmed:
                    violations.append(rule)
        # A removed/renamed alias has no current target to check; its previous
        # consumers still require explicit review/retranslation under new rules.
        historical_only = any(alias not in current for alias in old_hits)
        if violations or historical_only:
            nonconforming.append(index)
            if project.is_line_manually_edited(index):
                manually_edited.append(index)
            for rule in violations:
                if len(details) >= max_details:
                    break
                details.append((index, rule.source, rule.target))
            if not violations and historical_only and len(details) < max_details:
                details.append(
                    (index, old_hits[0] if old_hits else "历史规则", "按更新后的规则重译")
                )
    return GlossaryImpactReport(
        checked_rules=len(usable),
        target_language=language,
        affected_indices=tuple(affected),
        nonconforming_indices=tuple(nonconforming),
        manually_edited_indices=tuple(manually_edited),
        details=tuple(details),
        historical_indices=tuple(sorted(historical)),
        historical_batch_ids=tuple(sorted(batch_ids)),
    )


def select_retranslation_indices(
    report: GlossaryImpactReport,
    *,
    include_manually_edited: bool = False,
) -> tuple[int, ...]:
    """Lines to retranslate; manual edits are protected unless explicitly forced."""
    if include_manually_edited:
        return report.nonconforming_indices
    return report.retranslatable_indices


__all__ = [
    "MAX_DETAIL_ROWS",
    "GlossaryImpactReport",
    "analyze_book_rule_impact",
    "select_retranslation_indices",
]
