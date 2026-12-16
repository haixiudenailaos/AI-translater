"""S2 pure three-layer glossary resolution (global < series < book)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal
from unicodedata import normalize

from .glossary import GlossaryRule, normalize_target_language

Scope = Literal["global", "series", "book"]
_SCOPE_RANK: dict[str, int] = {"book": 0, "series": 1, "global": 2}


class SeriesRuleConflict(ValueError):
    """Two mutually exclusive values exist at the same scope/key/language."""


@dataclass(frozen=True, slots=True)
class SeriesRuleResolution:
    rule: GlossaryRule
    scope: Scope
    inherited_language: str
    binding_id: str = ""

    def to_provenance(self) -> dict[str, object]:
        return {
            "scope": self.scope,
            "source": self.rule.source,
            "target": self.rule.target,
            "target_language": self.rule.target_language,
            "inherited_language": self.inherited_language,
            "binding_id": self.binding_id,
        }


def _language_chain(target_language: str) -> list[str]:
    language = normalize_target_language(target_language)
    parts = language.split("-") if language else []
    chain = ["-".join(parts[:end]) for end in range(len(parts), 0, -1)]
    return [*chain, ""]


def _validate_layer(rules: Sequence[GlossaryRule], scope: str) -> None:
    seen: dict[tuple[str, str], GlossaryRule] = {}
    for rule in rules:
        key = rule.key
        previous = seen.get(key)
        if previous is not None and previous != rule:
            raise SeriesRuleConflict(
                f"{scope} 层同一原词/语言存在冲突译法：{rule.source} ({rule.target_language})"
            )
        seen[key] = rule


def resolve_series_rules(
    global_rules: Iterable[GlossaryRule],
    series_rules: Iterable[GlossaryRule],
    book_rules: Iterable[GlossaryRule],
    target_language: str,
) -> tuple[SeriesRuleResolution, ...]:
    """Resolve language specificity first, then book > series > global.

    The language chain is evaluated before scope, matching the decision table:
    a global zh-Hans rule beats a series zh rule (more specific language),
    while a book rule wins over series/global at the same normalized language.
    Unconfirmed candidates are never passed here as series rules.
    """
    layers: tuple[tuple[Scope, tuple[GlossaryRule, ...]], ...] = (
        ("global", tuple(global_rules)),
        ("series", tuple(series_rules)),
        ("book", tuple(book_rules)),
    )
    for scope, rules in layers:
        _validate_layer(rules, scope)
    chain = _language_chain(target_language)
    ranks = {language: rank for rank, language in enumerate(chain)}
    candidates: list[tuple[Scope, GlossaryRule]] = []
    for scope, rules in layers:
        for rule in rules:
            if rule.key[1] in ranks:
                candidates.append((scope, rule))
    best: dict[str, tuple[int, int, SeriesRuleResolution]] = {}
    for scope, rule in candidates:
        source, language = rule.key
        specificity = ranks[language]
        scope_rank = _SCOPE_RANK[scope]
        resolution = SeriesRuleResolution(
            rule=rule,
            scope=scope,
            inherited_language=""
            if language == normalize_target_language(target_language)
            else language,
        )
        current = best.get(source)
        if current is None or (specificity, scope_rank) < (current[0], current[1]):
            best[source] = (specificity, scope_rank, resolution)
        elif (specificity, scope_rank) == (current[0], current[1]) and current[2].rule != rule:
            raise SeriesRuleConflict(f"同一原词存在多个互斥译法：{normalize('NFC', rule.source)}")
    return tuple(
        best[source][2] for source in sorted(best, key=lambda item: (item.casefold(), item))
    )


def resolve_series_effective_rules(
    global_rules: Iterable[GlossaryRule],
    series_rules: Iterable[GlossaryRule],
    book_rules: Iterable[GlossaryRule],
    target_language: str,
) -> tuple[GlossaryRule, ...]:
    return tuple(
        item.rule
        for item in resolve_series_rules(global_rules, series_rules, book_rules, target_language)
    )


@dataclass(frozen=True, slots=True)
class SeriesRecord:
    series_id: str
    display_name: str
    revision: int
    active_snapshot_id: str
    created_utc: str
    archived_utc: str = ""


@dataclass(frozen=True, slots=True)
class SeriesMember:
    book_id: str
    series_id: str
    sort_key: str
    volume_label: str
    membership_revision: int
    joined_utc: str


@dataclass(frozen=True, slots=True)
class SeriesBinding:
    binding_id: str
    series_id: str
    entity_id: str
    source_raw: str
    source_key: str
    language: str
    target: str
    target_variants: tuple[str, ...]
    match_mode: str
    state: str
    origin_book_id: str
    revision: int
    display_name: str = ""


@dataclass(frozen=True, slots=True)
class SeriesSnapshotRecord:
    snapshot_id: str
    series_id: str
    revision: int
    execution_digest: str
    canonical_rules: tuple[GlossaryRule, ...]
    created_utc: str


@dataclass(frozen=True, slots=True)
class SeriesChangeRecord:
    change_id: str
    series_id: str
    base_revision: int
    new_revision: int
    operation_id: str
    actor: str
    reason: str
    created_utc: str


__all__ = [
    "Scope",
    "SeriesBinding",
    "SeriesChangeRecord",
    "SeriesMember",
    "SeriesRecord",
    "SeriesRuleConflict",
    "SeriesRuleResolution",
    "SeriesSnapshotRecord",
    "resolve_series_effective_rules",
    "resolve_series_rules",
]
