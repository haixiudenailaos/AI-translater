#!/usr/bin/env python3
"""Local translation-evidence accumulation (entity glossary plan §7).

Only successfully committed, structurally valid translations contribute
evidence (the caller passes the committed lines).  The aligner is a bounded
co-occurrence statistic: a target token becomes a *suggestion* only when it
appears in most of a candidate's translated lines and far more often than in
background lines.  Suggestions are never auto-confirmed and uncertain
alignment backfills nothing (§7).
"""

from __future__ import annotations

import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

from ..domain.term_candidate import CandidateDocument, TermCandidate, TermOccurrence

#: Minimum translated lines containing the candidate before any suggestion.
MIN_ALIGNMENT_LINES = 2
#: Required share of the candidate's translated lines containing the token.
MIN_SUPPORT = 0.6
#: Token must be at least this much more common in candidate lines than in
#: background lines (odds ratio).
MIN_ODDS_RATIO = 2.0
#: Background dominance above this means the token is a common word, not a
#: candidate-specific rendering.
MAX_BACKGROUND_SHARE = 0.3

_CJK_NGRAM_RANGE = (2, 4)
_TOKENS_PER_LINE_CAP = 200


@lru_cache(maxsize=4096)
def _continuous(character: str) -> bool:
    """Continuous-script letters whose words are n-grammed instead of split."""
    return bool(
        "぀" <= character <= "ヿ"  # kana
        or "㐀" <= character <= "鿿"
        or "豈" <= character <= "﫿"
        or "\U00020000" <= character <= "\U000323af"
        or "가" <= character <= "퟿"
        or "฀" <= character <= "໿"  # Thai/Lao
        or "က" <= character <= "႟"
        or "ក" <= character <= "៿"
    )


def target_tokens(text: str) -> tuple[str, ...]:
    """Bounded token view of one translated line (word spans + CJK n-grams)."""
    tokens: list[str] = []
    word_start: int | None = None
    run: list[str] = []
    for position, character in enumerate(text + " "):
        is_word = character.isalnum() or unicodedata.category(character) == "Pc"
        if is_word and not _continuous(character):
            if word_start is None:
                word_start = position
            if run:
                tokens.extend(_run_ngrams("".join(run)))
                run = []
            continue
        if word_start is not None:
            word = text[word_start:position]
            if len(word) >= 2:
                tokens.append(word)
            word_start = None
        if is_word and _continuous(character):
            run.append(character)
        elif run:
            tokens.extend(_run_ngrams("".join(run)))
            run = []
    return tuple(tokens[:_TOKENS_PER_LINE_CAP])


def _run_ngrams(run: str) -> tuple[str, ...]:
    low, high = _CJK_NGRAM_RANGE
    grams: list[str] = []
    for size in range(low, high + 1):
        for start in range(0, len(run) - size + 1):
            grams.append(run[start : start + size])
    return tuple(grams)


@dataclass(frozen=True, slots=True)
class EvidenceSummary:
    """Suggestion updates produced by one evidence pass (§7)."""

    #: candidate_id -> (suggested target, supporting line count)
    suggestions: dict[str, tuple[str, int]]
    #: candidate ids evaluated (had enough aligned lines to try)
    evaluated: tuple[str, ...]


class EvidenceSourceIndex:
    """Book-local literal source hits, shared across target-language aligners."""

    def __init__(self, source_lines: Sequence[str]) -> None:
        self.source_lines = tuple(source_lines)
        self.hits: dict[str, tuple[int, ...]] = {}
        self.by_line: dict[int, list[str]] = {}
        self._complete: set[str] = set()

    def seed_from_scan(
        self,
        candidates: Sequence[TermCandidate],
        occurrences: Sequence[TermOccurrence],
        *,
        occurrence_cap: int = 200,
    ) -> None:
        """Seed literal hits from the candidate scanner's bounded index.

        Candidate recall already found these source occurrences. Reusing them
        avoids a second candidate-by-line substring scan on the first evidence
        commit. Candidates whose scanner occurrence list hit its cap remain
        incomplete and are verified lazily by :meth:`ensure`.
        """
        source_by_id = {candidate.id: candidate for candidate in candidates}
        lines_by_source: dict[str, set[int]] = {}
        occurrence_counts: Counter[str] = Counter()
        for occurrence in occurrences:
            candidate = source_by_id.get(occurrence.candidate_id)
            if candidate is None:
                continue
            source = candidate.source
            lines_by_source.setdefault(source, set()).add(occurrence.line_index)
            occurrence_counts[source] += 1
        for candidate in candidates:
            source = candidate.source
            if not source.strip() or source in self._complete:
                continue
            hits = tuple(sorted(lines_by_source.get(source, ())))
            if hits:
                self.hits[source] = hits
                for index in hits:
                    self.by_line.setdefault(index, []).append(source)
            # Scanner entries are complete until their bounded occurrence list
            # says otherwise. N-grams and very frequent terms are verified by
            # ensure, preserving the old exact-hit semantics for those cases.
            if (
                occurrence_counts[source] < occurrence_cap
                and occurrence_counts[source] >= candidate.frequency
            ):
                self._complete.add(source)

    def ensure(self, candidates: Sequence[TermCandidate]) -> None:
        background = threading.current_thread() is not threading.main_thread()
        scanned = 0
        for candidate in candidates:
            source = candidate.source
            if not source.strip() or source in self._complete:
                continue
            hits = tuple(i for i, line in enumerate(self.source_lines) if source in line)
            previous_hits = self.hits.get(source, ())
            if previous_hits:
                for index in previous_hits:
                    sources = self.by_line.get(index)
                    if sources is not None:
                        self.by_line[index] = [item for item in sources if item != source]
                        if not self.by_line[index]:
                            self.by_line.pop(index, None)
            self.hits[source] = hits
            for index in hits:
                self.by_line.setdefault(index, []).append(source)
            self._complete.add(source)
            scanned += 1
            if background and scanned % 8 == 0:
                # This derived index can scan millions of source/candidate pairs.
                time.sleep(0.001)


class TranslationEvidenceAligner:
    """Incremental co-occurrence statistics over committed translations (§7)."""

    def __init__(
        self,
        source_lines: Sequence[str],
        translated_lines: Sequence[str],
        *,
        source_index: EvidenceSourceIndex | None = None,
    ) -> None:
        self._source_lines = tuple(source_lines)
        self._translated = list(translated_lines[: len(self._source_lines)])
        self._translated.extend([""] * (len(self._source_lines) - len(self._translated)))
        self._source_index = source_index or EvidenceSourceIndex(self._source_lines)
        self._line_tokens: dict[int, frozenset[str]] = {}
        self._background: Counter[str] = Counter()
        self._translated_line_count = 0
        self._prepared = False
        self._support: dict[str, Counter[str]] = {}
        self._aligned_count: dict[str, int] = {}

    def _tokens_for(self, index: int) -> frozenset[str]:
        cached = self._line_tokens.get(index)
        if cached is None:
            target = self._translated[index]
            cached = frozenset(target_tokens(target)) if target.strip() else frozenset[str]()
            self._line_tokens[index] = cached
        return cached

    def prepare(self) -> None:
        """Tokenize initial evidence once; subsequent commits update only changed rows."""
        if self._prepared:
            return
        for index, source in enumerate(self._source_lines):
            if (
                threading.current_thread() is not threading.main_thread()
                and index
                and index % 64 == 0
            ):
                time.sleep(0.001)
            if not source.strip():
                continue
            tokens = self._tokens_for(index)
            if tokens:
                self._translated_line_count += 1
                self._background.update(tokens)
        self._prepared = True

    @staticmethod
    def _replace_tokens(counts: Counter[str], old: frozenset[str], new: frozenset[str]) -> None:
        for token in old - new:
            counts[token] -= 1
            if not counts[token]:
                del counts[token]
        counts.update(new - old)

    def update_translations(self, updates: Mapping[int, str]) -> None:
        """Replace committed rows without rescanning source text or unchanged targets."""
        for index, target in updates.items():
            if not 0 <= index < len(self._source_lines) or self._translated[index] == target:
                continue
            if not self._prepared or not self._source_lines[index].strip():
                self._translated[index] = target
                self._line_tokens.pop(index, None)
                continue
            old = self._tokens_for(index)
            self._translated[index] = target
            self._line_tokens.pop(index, None)
            new = self._tokens_for(index)
            delta = int(bool(new)) - int(bool(old))
            self._translated_line_count += delta
            self._replace_tokens(self._background, old, new)
            for source in self._source_index.by_line.get(index, ()):
                if source in self._support:
                    self._replace_tokens(self._support[source], old, new)
                    self._aligned_count[source] += delta

    def summarize(self, candidates: Sequence[TermCandidate]) -> EvidenceSummary:
        """Evaluate current counters; source membership is indexed once per spelling."""
        self.prepare()
        self._source_index.ensure(candidates)
        suggestions: dict[str, tuple[str, int]] = {}
        evaluated: list[str] = []
        background = threading.current_thread() is not threading.main_thread()
        for candidate_index, candidate in enumerate(candidates):
            if background and candidate_index and candidate_index % 64 == 0:
                time.sleep(0.001)
            source = candidate.source
            if not source.strip():
                continue
            if source not in self._support:
                support: Counter[str] = Counter()
                count = 0
                for index in self._source_index.hits[source]:
                    tokens = self._tokens_for(index)
                    if tokens:
                        count += 1
                        support.update(tokens)
                self._support[source] = support
                self._aligned_count[source] = count
            aligned_count = self._aligned_count[source]
            if aligned_count < MIN_ALIGNMENT_LINES:
                continue
            evaluated.append(candidate.id)
            best_token, best_score = "", 0.0
            for token, hits in self._support[source].items():
                if hits < MIN_ALIGNMENT_LINES or hits / aligned_count < MIN_SUPPORT:
                    continue
                background = self._background.get(token, 0)
                background_other = max(0, background - hits)
                other_lines = max(1, self._translated_line_count - aligned_count)
                share_other = background_other / other_lines
                if share_other > MAX_BACKGROUND_SHARE:
                    continue
                odds = hits / max(background_other, 0.5)
                if odds < MIN_ODDS_RATIO:
                    continue
                score = (hits / aligned_count) * min(odds, 10.0) * (1 + len(token) / 12)
                if score > best_score or (score == best_score and len(token) > len(best_token)):
                    best_token, best_score = token, score
            if best_token:
                suggestions[candidate.id] = (best_token, aligned_count)
        return EvidenceSummary(suggestions=suggestions, evaluated=tuple(evaluated))


def apply_evidence_suggestions(
    document: CandidateDocument,
    summary: EvidenceSummary,
    *,
    overwrite_existing: bool = False,
    target_language: str = "",
) -> CandidateDocument:
    """Return the document with statistical suggestions filled in (§7).

    Suggestions never overwrite human-confirmed/ignored rows or an existing
    stronger suggestion unless ``overwrite_existing`` is set; status stays
    ``pending`` — alignment statistics are not confirmation.

    ``target_language`` stamps which target language the suggestions belong
    to (对齐证据来自该语言的译文)；留空时保持文档原有戳记。
    """
    from ..domain.glossary import normalize_target_language
    from ..domain.term_candidate import SuggestionState
    from ..domain.term_candidate import replace as _replace

    language = normalize_target_language(target_language) if target_language else ""
    language = language or document.suggestion_language
    document = document.project_suggestions_for(language)
    updated: list[TermCandidate] = []
    for candidate in document.candidates:
        suggestion = summary.suggestions.get(candidate.id)
        if suggestion is None:
            updated.append(candidate)
            continue
        if candidate.effective_status(language) != "pending" and not overwrite_existing:
            updated.append(candidate)
            continue
        if candidate.state_for(language).local_suggestion and not overwrite_existing:
            updated.append(candidate)
            continue
        if not candidate.language_states and candidate.suggested_target and not overwrite_existing:
            updated.append(candidate)
            continue
        target, evidence = suggestion
        ai = candidate.state_for(language).ai_original
        updated.append(
            _replace(
                candidate.with_local_suggestion(
                    language,
                    SuggestionState(
                        target=target,
                        evidence_count=evidence,
                        source="local",
                        revision=document.document_revision + 1,
                    ),
                ),
                suggested_target=(ai.target if ai else target),
                suggestion_evidence_count=evidence,
            )
        )
    from ..domain.term_candidate import replace as _doc_replace

    if language:
        return _doc_replace(
            document,
            candidates=tuple(updated),
            suggestion_language=language,
            document_revision=document.document_revision + 1,
        )
    return _doc_replace(
        document, candidates=tuple(updated), document_revision=document.document_revision + 1
    )


def suggestion_from_rules(
    candidate: TermCandidate,
    rules_by_source: Mapping[str, Sequence[str]],
) -> str:
    """Rule-based suggestion: an existing rule target for the same source."""
    targets = rules_by_source.get(candidate.source) or rules_by_source.get(candidate.nfc_key)
    if not targets:
        return ""
    return str(targets[0])


__all__ = [
    "MIN_ALIGNMENT_LINES",
    "EvidenceSummary",
    "EvidenceSourceIndex",
    "TranslationEvidenceAligner",
    "apply_evidence_suggestions",
    "suggestion_from_rules",
    "target_tokens",
]
