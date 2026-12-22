"""Unicode-aware literal glossary matching, without assuming a source language."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import Enum
from functools import cached_property
from math import ceil

from ..domain.glossary import TargetMatchMode, normalize_target_language
from .term_cancellation import Cancelled, check_cancelled

_HONORIFICS_BY_SCRIPT = {
    "ja": ("さん", "くん", "ちゃん", "様", "先輩", "殿", "君", "先生"),
    "han": ("氏",),
    "ko": ("씨", "님"),
}
_HAN_ADDRESS_PREFIXES = ("老", "小", "阿")
_INFLECTED_LANGUAGES = frozenset(
    {
        "ru",
        "fi",
        "tr",
        "ar",
        "hi",
        "de",
        "ko",
        "uk",
        "pl",
        "cs",
        "sk",
        "hu",
        "et",
        "lt",
        "lv",
        "el",
        "he",
        "is",
    }
)
_CONTINUOUS_LANGUAGES = frozenset({"zh", "ja", "th", "lo", "my", "km"})
_WORD_LANGUAGES = frozenset({"en", "fr", "es", "it", "pt"})


def _continuous_script(character: str) -> bool:
    # These scripts commonly attach words/particles without a separating space.
    # Literal matching is a fallback, not a morphological tokenizer.
    return bool(character) and (
        _han(character)
        or "\u3040" <= character <= "\u30ff"  # kana
        or "\u31f0" <= character <= "\u31ff"
        or "\uff66" <= character <= "\uff9f"
        or "\u1100" <= character <= "\u11ff"  # Hangul jamo
        or "\u3130" <= character <= "\u318f"
        or "\ua960" <= character <= "\ua97f"
        or "\uac00" <= character <= "\ud7ff"  # Hangul syllables/jamo
        or "\u0e00" <= character <= "\u0eff"  # Thai/Lao
        or "\u1000" <= character <= "\u109f"  # Myanmar
        or "\uaa60" <= character <= "\uaa7f"
        or "\ua9e0" <= character <= "\ua9ff"
        or "\u1780" <= character <= "\u17ff"  # Khmer
    )


def _word_character(character: str) -> bool:
    return bool(character) and (
        unicodedata.category(character)[0] in "LMN"
        or unicodedata.category(character) == "Pc"
        or character in "\u200c\u200d"  # joining controls
    )


def requires_segmentation(term: str) -> bool:
    """Scripts for which an unsegmented substring is weak identity evidence."""
    return any(
        "\u0e00" <= c <= "\u0eff"
        or "\u1000" <= c <= "\u109f"
        or "\u1780" <= c <= "\u17ff"
        or "\uaa60" <= c <= "\uaa7f"
        or "\ua9e0" <= c <= "\ua9ff"
        for c in term
    )


def _joined_word(edge: str, neighbor: str) -> bool:
    return (
        _word_character(edge)
        and _word_character(neighbor)
        and not _continuous_script(edge)
        and not _continuous_script(neighbor)
    )


def _han(character: str) -> bool:
    return bool(character) and (
        "\u3400" <= character <= "\u9fff"
        or "\uf900" <= character <= "\ufaff"
        or "\U00020000" <= character <= "\U000323af"
    )


def _valid_occurrence(text: str, term: str, start: int, end: int) -> bool:
    before = text[start - 1] if start else ""
    after = text[end] if end < len(text) else ""
    if _joined_word(term[0], before) or _joined_word(term[-1], after):
        return False
    if len(term) == 1 and _han(term):
        # Address signals help several scripts; bare 李 in 李明 stays ambiguous.
        isolated = not _word_character(before) and not _word_character(after)
        honorific = not _word_character(before) and any(
            text.startswith(suffixes, end) for suffixes in _HONORIFICS_BY_SCRIPT.values()
        )
        address = before in _HAN_ADDRESS_PREFIXES
        return isolated or honorific or address
    if requires_segmentation(term):
        isolated = not _word_character(before) and not _word_character(after)
        letters = sum(unicodedata.category(c).startswith("L") for c in term)
        if not isolated and letters < 3:
            return False
    return True


class GlossaryMatcher:
    """Leftmost, longest literal matches with conservative short-name rules.

    NFC normalization is confined to matching; returned terms retain their
    configured spelling. Continuous-script matches remain heuristic.
    """

    def __init__(self, terms: Iterable[str]) -> None:
        self._terms: dict[str, list[str]] = {}
        for term in sorted({term for term in terms if term}):
            self._terms.setdefault(unicodedata.normalize("NFC", term), []).append(term)
        ordered = sorted(self._terms, key=lambda term: (-len(term), term))
        self._max_term_length = max(map(len, ordered), default=0)
        # At each character only alternatives sharing its first letter can match.
        # Keep longest-first order within each group, including an empty suffix
        # for single-character terms. The lookahead still allows overlaps.
        suffixes: dict[str, list[str]] = {}
        for term in ordered:
            suffixes.setdefault(term[0], []).append(re.escape(term[1:]))
        branches = [
            re.escape(first) + ("(?:" + "|".join(rest) + ")" if len(rest) > 1 else rest[0])
            for first, rest in suffixes.items()
        ]
        self._pattern = re.compile("(?=(" + "|".join(branches) + "))") if branches else None

    def find(self, text: str, *, unique: bool = True, cancelled: Cancelled = None) -> Iterator[str]:
        if self._pattern is None:
            return
        pattern = self._pattern
        text = unicodedata.normalize("NFC", text)
        seen: set[str] = set()
        accepted_end = 0

        def matches():
            for offset in range(0, len(text), 4096):
                check_cancelled(cancelled)
                end = min(len(text), offset + 4096)
                for match in pattern.finditer(text, offset, end + self._max_term_length):
                    if match.start(1) >= end:
                        break
                    yield match

        for match in matches():
            check_cancelled(cancelled)
            term = match.group(1)
            start, end = match.span(1)
            if start < accepted_end or not _valid_occurrence(text, term, start, end):
                continue
            accepted_end = end
            for original in self._terms[term]:
                if not unique or original not in seen:
                    seen.add(original)
                    yield original


class TargetMatchState(str, Enum):
    EXACT = "exact"
    VARIANT = "variant"
    POSSIBLE = "possible"
    MISSING = "missing"


@dataclass(frozen=True)
class TargetMatchResult:
    state: TargetMatchState
    mode: TargetMatchMode
    needs_review: bool = False

    @property
    def confirmed(self) -> bool:
        return self.state in {TargetMatchState.EXACT, TargetMatchState.VARIANT}


def resolve_target_match_mode(
    language: str, mode: TargetMatchMode | str = TargetMatchMode.AUTO
) -> TargetMatchMode:
    selected = TargetMatchMode(mode)
    if selected is not TargetMatchMode.AUTO:
        return selected
    primary = normalize_target_language(language).split("-")[0]
    if primary in _INFLECTED_LANGUAGES:
        return TargetMatchMode.INFLECTED
    if primary in _CONTINUOUS_LANGUAGES:
        return TargetMatchMode.CONTINUOUS
    return TargetMatchMode.WORD


def _literal_target(
    text: str, term: str, *, strict_edges: bool = False, cancelled: Cancelled = None
) -> bool:
    if not term:
        return False
    start = text.find(term)
    while start >= 0:
        check_cancelled(cancelled)
        end = start + len(term)
        before = text[start - 1] if start else ""
        after = text[end] if end < len(text) else ""
        if strict_edges:
            valid = not _word_character(before) and not _word_character(after)
        else:
            valid = not (_joined_word(term[0], before) or _joined_word(term[-1], after))
        if valid:
            return True
        start = text.find(term, start + 1)
    return False


def _fold(text: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())


def _word_spans(text: str, cancelled: Cancelled = None) -> Iterator[str]:
    start: int | None = None
    for index, character in enumerate(text):
        if index % 4096 == 0:
            check_cancelled(cancelled)
        if _word_character(character):
            if start is None:
                start = index
        elif start is not None:
            yield text[start:index]
            start = None
    if start is not None:
        yield text[start:]


class PreparedTargetText:
    """Request-local text shared by all rules for one translated line.

    The morphological index is lazy: literal-only checks do not tokenize.
    Indexing by three characters preserves the minimum common-prefix rule
    while avoiding a scan of every word for every terminology rule.
    """

    def __init__(self, text: str, *, cancelled: Cancelled = None) -> None:
        self.cancelled = cancelled
        check_cancelled(cancelled)
        self.text = _fold(text)
        check_cancelled(cancelled)

    @cached_property
    def words_by_prefix(self) -> dict[str, tuple[str, ...]]:
        buckets: dict[str, set[str]] = {}
        for word in _word_spans(self.text, self.cancelled):
            if len(word) >= 3:
                buckets.setdefault(word[:3], set()).add(word)
        return {prefix: tuple(words) for prefix, words in buckets.items()}


def match_target(
    text: str | PreparedTargetText,
    term: str,
    *,
    target_language: str = "",
    mode: TargetMatchMode | str = TargetMatchMode.AUTO,
    variants: Iterable[str] = (),
    cancelled: Cancelled = None,
) -> TargetMatchResult:
    """Distinguish confirmed spellings from unvalidated morphological evidence."""
    selected = resolve_target_match_mode(target_language, mode)
    check_cancelled(cancelled)
    prepared = (
        text
        if isinstance(text, PreparedTargetText)
        else PreparedTargetText(text, cancelled=cancelled)
    )
    text, term = prepared.text, _fold(term)
    segmented = requires_segmentation(term)
    for index, spelling in enumerate((term, *(_fold(v) for v in variants))):
        strict = (
            requires_segmentation(spelling)
            or selected is TargetMatchMode.INFLECTED
            or TargetMatchMode(mode) is TargetMatchMode.WORD
        )
        check_cancelled(cancelled)
        if _literal_target(text, spelling, strict_edges=strict, cancelled=cancelled):
            return TargetMatchResult(
                TargetMatchState.EXACT if index == 0 else TargetMatchState.VARIANT, selected
            )
    primary = normalize_target_language(target_language).split("-")[0]
    unknown = (
        bool(primary)
        and primary not in (_INFLECTED_LANGUAGES | _CONTINUOUS_LANGUAGES | _WORD_LANGUAGES)
        and TargetMatchMode(mode) is TargetMatchMode.AUTO
    )
    uncertain = selected is TargetMatchMode.INFLECTED or segmented or unknown
    if segmented and term and term in text:
        return TargetMatchResult(TargetMatchState.POSSIBLE, selected, True)
    # A whole token with >= 60% common prefix is a review hint, never a lemma.
    # Short stems and multiword names require explicit variants.
    if (
        selected is TargetMatchMode.INFLECTED
        and len(term) >= 4
        and all(_word_character(c) for c in term)
    ):
        prefix = term[: max(3, ceil(0.6 * len(term)))]
        for word in prepared.words_by_prefix.get(term[:3], ()):
            check_cancelled(cancelled)
            if word.startswith(prefix) and len(word) <= 2 * len(term):
                return TargetMatchResult(TargetMatchState.POSSIBLE, selected, True)
    return TargetMatchResult(TargetMatchState.MISSING, selected, uncertain)


def contains_target(
    text: str | PreparedTargetText,
    term: str,
    *,
    target_language: str = "",
    mode: TargetMatchMode | str = TargetMatchMode.AUTO,
    variants: Iterable[str] = (),
) -> bool:
    """Only confirmed literal/approved variants count; weak stems require review."""
    return match_target(
        text, term, target_language=target_language, mode=mode, variants=variants
    ).confirmed
