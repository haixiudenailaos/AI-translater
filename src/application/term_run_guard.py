"""Shared execution identities for injection, result guards and repair budgets."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from functools import lru_cache

from ..domain.glossary import GlossaryRule, normalize_target_language
from .glossary_matching import GlossaryMatcher
from .term_consistency import rule_execution_digest
from .translation_document import TranslationRow


@lru_cache(maxsize=8)
def _source_matcher(sources: frozenset[str]) -> GlossaryMatcher:
    return GlossaryMatcher(sources)


class RelevantRules:
    def __init__(self, rules: Sequence[GlossaryRule]) -> None:
        self._by_source: dict[str, list[tuple[int, GlossaryRule]]] = {}
        for index, rule in enumerate(rules):
            self._by_source.setdefault(rule.source, []).append((index, rule))
        self._matcher = _source_matcher(frozenset(self._by_source))

    def for_source(self, source: str) -> tuple[GlossaryRule, ...]:
        result = tuple(
            rule
            for _, rule in sorted(
                member for hit in self._matcher.find(source) for member in self._by_source[hit]
            )
        )
        from ..domain.book_consistency import MAX_ROW_ALIAS_REFERENCES

        if len(result) > MAX_ROW_ALIAS_REFERENCES:
            raise ValueError(f"单行相关别名超过{MAX_ROW_ALIAS_REFERENCES}项，拒绝增强派发")
        return result


def relevant_rules(source: str, rules: Sequence[GlossaryRule]) -> tuple[GlossaryRule, ...]:
    return RelevantRules(rules).for_source(source)


def relevant_rules_digest(source: str, rules: Sequence[GlossaryRule]) -> str:
    return rule_execution_digest(relevant_rules(source, rules))


class BatchRuleGuard:
    """Index each snapshot once, while checking only rules relevant to each row."""

    def __init__(self, consumed: Sequence[GlossaryRule], current: Sequence[GlossaryRule]):
        self._consumed = RelevantRules(consumed)
        self._current = self._consumed if consumed == current else RelevantRules(current)

    @staticmethod
    def _indexed(rules: Sequence[GlossaryRule]) -> dict[tuple[str, str], str]:
        return {
            (rule.source, normalize_target_language(rule.target_language)): rule_execution_digest(
                (rule,)
            )
            for rule in rules
        }

    def changed_rule_keys(self, source: str) -> frozenset[tuple[str, str]]:
        consumed = self._consumed.for_source(source)
        if self._current is self._consumed:
            return frozenset()
        current = self._current.for_source(source)
        if consumed == current:
            return frozenset()
        old, new = self._indexed(consumed), self._indexed(current)
        return frozenset(key for key in old.keys() | new.keys() if old.get(key) != new.get(key))


def changed_rule_keys(
    source: str,
    consumed: Sequence[GlossaryRule],
    current: Sequence[GlossaryRule],
) -> frozenset[tuple[str, str]]:
    return BatchRuleGuard(consumed, current).changed_rule_keys(source)


def repair_attempt_entry(
    row: TranslationRow,
    language: str,
    relevant_digest: str,
) -> tuple[str, str, str]:
    """A machine response changes no user authorization; bind post-write aliases too."""
    raw = json.dumps(
        (
            row.row_id,
            language,
            relevant_digest,
            row.source,
            *row.term_authorization_revisions,
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    slot = hashlib.sha256(raw.encode()).hexdigest()
    attempt = hashlib.sha256(f"{slot}|{row.target}".encode()).hexdigest()
    return slot, row.row_id, attempt


def repair_attempt_entries(
    rows: Sequence[TranslationRow], language: str, rules: Sequence[GlossaryRule]
) -> tuple[tuple[str, str, str], ...]:
    """Use one matcher for the batch, retaining the original order of the slots."""
    index = RelevantRules(rules)
    related: dict[str, str] = {}
    entries: list[tuple[str, str, str]] = []
    for row in rows:
        if row.source not in related:
            related[row.source] = rule_execution_digest(index.for_source(row.source))
        entries.append(repair_attempt_entry(row, language, related[row.source]))
    return tuple(entries)
