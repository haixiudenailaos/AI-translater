"""S2 three-layer glossary resolution and runtime consistency tests."""

from __future__ import annotations

import pytest

from src.application.glossary_runtime import GlossaryRuntime
from src.domain.book_glossary import merge_effective_rules
from src.domain.glossary import GlossaryRule
from src.domain.series import (
    SeriesRuleConflict,
    resolve_series_effective_rules,
    resolve_series_rules,
)


def _rule(source: str, target: str, language: str) -> GlossaryRule:
    return GlossaryRule(source, target, language)


def _pairs(rules):
    return sorted((rule.source, rule.target, rule.target_language) for rule in rules)


def test_language_specificity_and_scope_decision_table():
    # zh-Hans: global zh / 艾琳, series zh / 爱琳 -> 爱琳 from series
    result = resolve_series_rules(
        [_rule("Hero", "艾琳", "zh")],
        [_rule("Hero", "爱琳", "zh")],
        [],
        "zh-Hans",
    )
    assert len(result) == 1
    assert result[0].rule.target == "爱琳"
    assert result[0].scope == "series"
    assert result[0].inherited_language == "zh"

    # A more specific language always wins before scope: global zh-Hans > series zh.
    result = resolve_series_rules(
        [_rule("Hero", "艾琳", "zh-Hans")],
        [_rule("Hero", "爱琳", "zh")],
        [],
        "zh-Hans",
    )
    assert result[0].rule.target == "艾琳"
    assert result[0].scope == "global"

    # Same specific language: book wins over series and global.
    result = resolve_series_rules(
        [_rule("Hero", "艾琳", "zh"), _rule("Hero", "旧", "zh-Hans")],
        [_rule("Hero", "爱琳", "zh-Hans")],
        [_rule("Hero", "艾凛", "zh-Hans")],
        "zh-Hans",
    )
    assert result[0].rule.target == "艾凛"
    assert result[0].scope == "book"

    # zh-Hant does not inherit zh-Hans.
    assert resolve_series_rules([], [_rule("Hero", "爱琳", "zh-Hans")], [], "zh-Hant") == ()

    # Sibling language isolation: en-GB uses en, not en-US.
    result = resolve_series_rules(
        [_rule("Hero", "Erin", "en")],
        [_rule("Hero", "Eryn", "en-US")],
        [],
        "en-GB",
    )
    assert result[0].rule.target == "Erin"
    assert result[0].scope == "global"

    # Unconfirmed candidates are simply not present in series rules: global wins.
    result = resolve_series_rules([_rule("Hero", "艾琳", "zh")], [], [], "zh")
    assert result[0].rule.target == "艾琳"


def test_resolution_detects_same_scope_conflict_and_returns_provenance():
    with pytest.raises(SeriesRuleConflict):
        resolve_series_rules(
            [],
            [_rule("Hero", "A", "zh"), _rule("Hero", "B", "zh")],
            [],
            "zh",
        )
    resolutions = resolve_series_rules(
        [_rule("Hero", "Global", "zh")],
        [_rule("Hero", "Series", "zh")],
        [_rule("Hero", "Book", "zh")],
        "zh",
    )
    provenance = resolutions[0].to_provenance()
    assert provenance["scope"] == "book"
    assert provenance["source"] == "Hero"
    assert provenance["target"] == "Book"


def test_no_series_resolution_matches_existing_two_layer_merge():
    cases = [
        (
            [_rule("Hero", "艾琳", "zh")],
            [_rule("Hero", "英雄", "zh")],
            "zh",
        ),
        (
            [_rule("Hero", "艾琳", "zh"), _rule("Magic", "魔法", "zh")],
            [_rule("Hero", "英雄", "zh-Hans"), _rule("Magic", "魔术", "en")],
            "zh-Hans",
        ),
        (
            [_rule("Hero", "Erin", "en")],
            [_rule("Hero", "Heroic", "en-US")],
            "en-GB",
        ),
    ]
    for global_rules, book_rules, language in cases:
        expected = merge_effective_rules(global_rules, book_rules, language)
        actual = resolve_series_effective_rules(global_rules, (), book_rules, language)
        assert _pairs(actual) == _pairs(expected)


class _Config:
    def __init__(self, rules):
        self.rules = tuple(rules)
        self.version = 1

    def get_glossary_rules(self, language):
        return self.rules

    def get_glossary_data_version(self):
        return self.version


class _BookStore:
    def __init__(self, document):
        self.document = document
        self.path = None

    def load(self):
        return self.document


class _Document:
    def __init__(self, book_id, rules=()):
        self.book_id = book_id
        self.revision = 1
        self._rules = tuple(rules)

    def confirmed_rules(self):
        return self._rules


def test_runtime_includes_series_and_invalidates_cache_on_series_change():
    class Document(_Document):
        pass

    book_rules = [_rule("Hero", "本书", "zh")]
    document = _Document("book-1", book_rules)
    config = _Config([_rule("Hero", "全局", "zh")])
    state = {"rules": [_rule("Hero", "系列", "zh")], "calls": 0}

    def series_provider(book_id, language):
        state["calls"] += 1
        assert book_id == "book-1"
        return tuple(state["rules"])

    runtime = GlossaryRuntime(config, _BookStore(document), series_rules_provider=series_provider)
    snapshot = runtime.snapshot("zh")
    assert [rule.target for rule in snapshot.rules] == ["本书"]

    # Removing the book override reveals the series value; cache must refresh.
    document._rules = ()
    document.revision = 2
    snapshot = runtime.snapshot("zh")
    assert [rule.target for rule in snapshot.rules] == ["系列"]
    assert state["calls"] >= 2

    # Updating series rules changes the snapshot even though global/book are stable.
    state["rules"] = [_rule("Hero", "系列2", "zh")]
    snapshot = runtime.snapshot("zh")
    assert [rule.target for rule in snapshot.rules] == ["系列2"]


def test_runtime_without_series_provider_keeps_old_merge():
    document = _Document("book-1", [_rule("Hero", "本书", "zh")])
    config = _Config([_rule("Hero", "全局", "zh")])
    runtime = GlossaryRuntime(config, _BookStore(document))
    snapshot = runtime.snapshot("zh")
    assert [rule.target for rule in snapshot.rules] == ["本书"]
