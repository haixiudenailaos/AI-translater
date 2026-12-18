#!/usr/bin/env python3
"""Local, deterministic candidate recall (entity glossary plan §6, iteration 2).

Generic signals run for every language; script-specific extensions activate
per script actually present.  No "identify the language first" gate: mixed
text is scanned segment by segment.

Implemented signals (§6 table):
* frequency / positions / chapter concentration (all text)
* minority-script runs inside a mixed segment (``mixed_script_run``)
* multi-word phrases and in-word connectors for spaced scripts
  (``capitalized_phrase``); sentence-initial and ALL-CAPS are de-weighted
* quoted strings (``quoted``)
* katakana runs (``katakana``) — Japanese extension alongside the others
* honorific-attached tokens (``honorific``)
* bounded repeated n-grams for continuous/segmentation scripts
  (``repeated_ngram``) with common-word filtering and short-word risk notes

Boundaries (§6/§13): this is statistics, not NER — recall is not promised at
any percentage; Thai/Burmese/Khmer tokens below the 3-letter floor are not
emitted as standalone candidates.  Suffix arrays, Thai tokenizers and NER
plugins are explicitly out of scope for the MVP.
"""

from __future__ import annotations

import hashlib
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from unicodedata import normalize

from ..domain.term_candidate import (
    CANDIDATE_EXTRACTOR_VERSION,
    MAX_SNIPPETS,
    CandidateDocument,
    TermCandidate,
    TermOccurrence,
)

#: Default cap on kept candidates (§6: 单次候选规模设上限).
DEFAULT_MAX_CANDIDATES = 2000

#: Bounded n-gram window for continuous scripts (§6: 限长统计).
_NGRAM_MIN = 2
_NGRAM_MAX = 6

#: Latin multi-word phrase / single-word bounds.
_LATIN_MAX_LEN = 40
_MINORITY_RUN_MIN = 2
_MINORITY_RUN_MAX = 40

#: Repeat floor for a repeated n-gram to become a candidate (low on purpose:
#: recall is statistics, human review decides).
_NGRAM_MIN_REPEATS = 4
#: Maximum distinct n-grams tracked per script — bounded memory/CPU (§6).
_NGRAM_TRACK_CAP = 60000

#: Cancel check interval (lines) for the background scanner (§13: 可取消).
_CANCEL_CHECK_LINES = 500

_SCRIPTS = (
    "latin",
    "cyrillic",
    "greek",
    "arabic",
    "hebrew",
    "devanagari",
    "han",
    "kana",
    "hangul",
    "thai",
    "myanmar",
    "khmer",
    "lao",
)

# Only scripts with case distinctions can produce capitalized phrase signals.
# Avoid running the relatively expensive spaced-word pass for Han/Thai/etc.
_CASED_SCRIPTS = frozenset({"latin", "cyrillic", "greek"})


@lru_cache(maxsize=4096)
def _script_of(character: str) -> str | None:
    code = ord(character)
    if 0x0041 <= code <= 0x005A or 0x0061 <= code <= 0x007A or 0x00C0 <= code <= 0x024F:
        return "latin"
    if 0x0400 <= code <= 0x04FF:
        return "cyrillic"
    if 0x0370 <= code <= 0x03FF or 0x1F00 <= code <= 0x1FFF:
        return "greek"
    if 0x0600 <= code <= 0x06FF or 0x0750 <= code <= 0x077F or 0xFB50 <= code <= 0xFEFF:
        return "arabic"
    if 0x0590 <= code <= 0x05FF:
        return "hebrew"
    if 0x0900 <= code <= 0x097F:
        return "devanagari"
    if 0x3400 <= code <= 0x9FFF or 0xF900 <= code <= 0xFAFF or 0x20000 <= code <= 0x323AF:
        return "han"
    if 0x3040 <= code <= 0x30FF or 0x31F0 <= code <= 0x31FF or 0xFF66 <= code <= 0xFF9F:
        return "kana"
    if (
        0x1100 <= code <= 0x11FF
        or 0x3130 <= code <= 0x318F
        or 0xA960 <= code <= 0xA97F
        or 0xAC00 <= code <= 0xD7FF
    ):
        return "hangul"
    if 0x0E00 <= code <= 0x0EFF:
        return "thai"
    if 0x1000 <= code <= 0x109F or 0xAA60 <= code <= 0xAA7F or 0xA9E0 <= code <= 0xA9FF:
        return "myanmar"
    if 0x1780 <= code <= 0x17FF:
        return "khmer"
    if 0x0E80 <= code <= 0x0EFF:
        return "lao"
    return None


_SCRIPT_LETTER_CATEGORIES = ("Lu", "Ll", "Lt", "Lm", "Lo")


@lru_cache(maxsize=4096)
def _is_letter(character: str) -> bool:
    return unicodedata.category(character) in _SCRIPT_LETTER_CATEGORIES


_HONORIFICS = (
    "さん",
    "くん",
    "ちゃん",
    "様",
    "先輩",
    "氏",
    "君",
    "씨",
    "님",
    "小",
    "老",
    "阿",
)

_QUOTES = "「」『』“”\"'‘’«»„"

#: Minimal Han stoplist; extended lists stay out of MVP scope (§6: 常用词过滤).
_HAN_STOPWORDS = frozenset(
    {"我们", "你们", "他们", "自己", "什么", "这个", "那个", "已经", "所以", "但是", "如果", "一个"}
)
_THAI_PARTICLES = frozenset({"และ", "หรือ", "แต่ว่า", "ก็คือ", "เพราะว่า"})


@dataclass(frozen=True, slots=True)
class RecallConfig:
    max_candidates: int = DEFAULT_MAX_CANDIDATES
    #: Long strings are noise; candidates above this many letters are dropped.
    max_term_letters: int = 40
    #: Mixed-script minority runs shorter than this are ignored.
    min_run_length: int = _MINORITY_RUN_MIN


@dataclass(slots=True)
class _Entry:
    """One accumulating candidate (mutable aggregation state)."""

    source: str
    frequency: int = 0
    first_position: int = 0
    last_position: int = 0
    chapter_counts: Counter[str] = field(default_factory=lambda: Counter[str]())
    snippets: list[str] = field(default_factory=lambda: list[str]())
    signals: set[str] = field(default_factory=lambda: set[str]())
    #: (line_index, chapter_id, start, end)
    occurrences: list[tuple[int, str, int, int]] = field(
        default_factory=lambda: list[tuple[int, str, int, int]]()
    )
    # 降权出现先记录；只有强信号出现才能让候选完全成立（§6 降权）。
    weak_only: bool = True


@dataclass(slots=True)
class _CandidateAccumulator:
    """NFC-keyed aggregation keeping the first raw spelling (§6)."""

    entries: dict[str, _Entry] = field(default_factory=lambda: dict[str, _Entry]())
    truncated: int = 0
    scripts_seen: set[str] = field(default_factory=lambda: set[str]())

    def add(
        self,
        raw_source: str,
        start: int,
        line_index: int,
        chapter_id: str,
        line_text: str,
        signal: str,
        *,
        weak: bool = False,
    ) -> None:
        key = normalize("NFC", raw_source)
        if not key:
            return
        entry = self.entries.get(key)
        if entry is None:
            entry = _Entry(source=raw_source, first_position=start, last_position=start)
            self.entries[key] = entry
        if not weak:
            entry.weak_only = False
        entry.frequency += 1
        entry.first_position = min(entry.first_position, start)
        entry.last_position = max(entry.last_position, start)
        if chapter_id:
            entry.chapter_counts[chapter_id] += 1
        if len(entry.snippets) < MAX_SNIPPETS:
            snippet = _snippet(line_text, start, len(raw_source))
            if snippet not in entry.snippets:
                entry.snippets.append(snippet)
        entry.signals.add(signal)
        if len(entry.occurrences) < 200:  # position index stays bounded
            entry.occurrences.append((line_index, chapter_id, start, start + len(raw_source)))


def _snippet(line_text: str, start: int, length: int) -> str:
    """A short deduplicated context window around the occurrence (§6)."""
    half = 20
    left = max(0, start - half)
    right = min(len(line_text), start + length + half)
    context = line_text[left:right].strip()
    return context[:80]


class CandidateScanner:
    """Deterministic, cancellable recall pass over original lines (§6)."""

    def __init__(
        self,
        lines: Sequence[str],
        chapter_ids: Sequence[str] | None = None,
        config: RecallConfig | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> None:
        self._lines = lines
        self._chapter_ids = chapter_ids
        self._config = config or RecallConfig()
        self._cancel_event = cancel_event
        self.accumulator = _CandidateAccumulator()
        self.cancelled = False
        # 全书级 n-gram 频次与位置（连续书写文字的重复信号，§6）。
        self._ngram_counts: Counter[str] = Counter()
        self._ngram_occurrences: dict[str, list[tuple[int, int, str, str]]] = defaultdict(list)
        # 全书级文字字母数：判定本书主文字，抑制其“混排串”噪声。
        self._script_totals: Counter[str] = Counter()

    # ── 对外入口 ──────────────────────────────────

    def scan(self) -> tuple[CandidateDocument, list[TermOccurrence]]:
        """Run one recall pass; returns (document, occurrence rows)."""
        background = threading.current_thread() is not threading.main_thread()
        for index, line in enumerate(self._lines):
            if background and index and index % 16 == 0:
                # Leave time for Tk to reacquire the GIL between native calls.
                time.sleep(0.001)
            if (
                self._cancel_event is not None
                and index % _CANCEL_CHECK_LINES == 0
                and self._cancel_event.is_set()
            ):
                self.cancelled = True
                break
            if not line or not line.strip():
                continue
            chapter_id = ""
            if self._chapter_ids is not None and index < len(self._chapter_ids):
                chapter_id = self._chapter_ids[index] or ""
            self._scan_line(index, line, chapter_id)
        self._emit_ngram_candidates()
        document, occurrences = self._document()
        return document, occurrences

    # ── 单行扫描 ──────────────────────────────────

    def _scan_line(self, index: int, line: str, chapter_id: str) -> None:
        segments = _split_quoted(line)
        # Honorifics are line-level signals. Scanning the complete line once
        # per quoted segment multiplied the work for dialogue-heavy text.
        self._scan_honorifics(line, 0, index, chapter_id)
        for text, offset, quoted in segments:
            if not text.strip():
                continue
            scripts = _segment_scripts(text)
            self.accumulator.scripts_seen.update(scripts)
            for script, count in scripts.items():
                self._script_totals[script] += count
            for script in scripts:
                if script in {"han", "thai", "myanmar", "khmer", "lao"}:
                    self._scan_ngrams(text, offset, index, chapter_id, script)
            self._scan_runs(text, offset, index, chapter_id, scripts)
            if any(script in _CASED_SCRIPTS for script in scripts):
                self._scan_spaced(text, offset, index, chapter_id)
            if quoted:
                self._scan_quoted(text, offset, index, chapter_id)

    # 混排：少数文字的连续串（§6）
    def _scan_runs(
        self,
        text: str,
        offset: int,
        index: int,
        chapter_id: str,
        scripts: dict[str, int],
    ) -> None:
        if not scripts:
            return
        total = sum(scripts.values())
        if total < 4:
            return
        dominant = max(scripts.items(), key=lambda item: item[1])[0]
        run: list[str] = []
        run_start = -1
        minority_hint = "unknown"
        for position, character in enumerate(text):
            script = _script_of(character)
            if script is not None and script != dominant and script not in {"kana"}:
                if not run:
                    run_start = position
                minority_hint = script
                run.append(character)
                continue
            if run:
                self._emit_run("".join(run), offset + run_start, index, chapter_id, minority_hint)
                run = []
        if run:
            self._emit_run("".join(run), offset + run_start, index, chapter_id, minority_hint)

    def _emit_run(
        self,
        raw: str,
        start: int,
        index: int,
        chapter_id: str,
        minority_script: str,
    ) -> None:
        letters = sum(1 for character in raw if _is_letter(character))
        if letters < max(2, self._config.min_run_length):
            return
        if letters > self._config.max_term_letters:
            return
        # 信号记录候选自身的文字；混排串的本书主文字噪声在 _document 过滤。
        signal = f"mixed_script_run:{minority_script}"
        self.accumulator.add(raw, start, index, chapter_id, self._line_text(index), signal)

    # 空格分词文字：大写短语与词内连接符（§6）
    def _scan_spaced(self, text: str, offset: int, index: int, chapter_id: str) -> None:
        words: list[tuple[int, str]] = []
        start: int | None = None
        for position, character in enumerate(text):
            category = unicodedata.category(character)
            # 组合标记与数字属于词内（José 的 e+U+0301、Name0000 不能被拆开）。
            is_word = category[0] in "LMN" or category in ("Mn", "Mc", "Pc")
            if is_word:
                if start is None:
                    start = position
            elif start is not None:
                words.append((start, text[start:position]))
                start = None
        if start is not None:
            words.append((start, text[start:]))

        joined = " ".join(word for _, word in words)
        capitalized: list[tuple[int, str]] = []
        run_words: list[tuple[int, str]] = []

        def flush_run() -> None:
            if len(run_words) >= 2:
                self._emit_phrase(
                    " ".join(w for _, w in run_words),
                    offset + run_words[0][0],
                    index,
                    chapter_id,
                    True,
                )

        for position, word in words:
            if not _is_capitalized_phrase(joined, word):
                # 句首词降权（不创建新候选但计入已有候选）；全大写标题词完全
                # 排除。两者都不进入短语连跑，也不截断随后的短语
                # （Then Alice Smith → Alice Smith）。
                flush_run()
                run_words = []
                if word[:1].isupper() and not (word.isupper() and len(word) > 1):
                    self._emit_phrase(word, offset + position, index, chapter_id, False, weak=True)
                continue
            capitalized.append((position, word))
            run_words.append((position, word))
        flush_run()
        for position, word in capitalized:
            self._emit_phrase(word, offset + position, index, chapter_id, False)

    def _emit_phrase(
        self,
        phrase: str,
        start: int,
        index: int,
        chapter_id: str,
        is_multiword: bool,
        *,
        weak: bool = False,
    ) -> None:
        if not phrase or len(phrase) > _LATIN_MAX_LEN:
            return
        letters = sum(1 for character in phrase if character.isalpha())
        if letters < 2:
            return
        signal = "capitalized_phrase" if is_multiword else "capitalized_word"
        self.accumulator.add(
            phrase, start, index, chapter_id, self._line_text(index), signal, weak=weak
        )

    # 引号内容（§6）
    def _scan_quoted(self, text: str, offset: int, index: int, chapter_id: str) -> None:
        inner = text.strip()
        if not inner or len(inner) > self._config.max_term_letters:
            return
        if any(character.isalnum() for character in inner):
            self.accumulator.add(inner, offset, index, chapter_id, self._line_text(index), "quoted")

    # 日语扩展：片假名 + 敬称（§6）
    def _scan_honorifics(self, line: str, offset: int, index: int, chapter_id: str) -> None:
        for honorific in _HONORIFICS:
            search_from = 0
            while True:
                found = line.find(honorific, search_from)
                if found <= 0:
                    break
                # Honorific attaches to the preceding word run.
                start = found
                while start > 0 and _is_letter(line[start - 1]):
                    start -= 1
                if start < found:
                    raw = line[start:found]
                    self.accumulator.add(
                        raw, start + offset, index, chapter_id, self._line_text(index), "honorific"
                    )
                search_from = found + len(honorific)

    # 连续书写文字的限长重复 n-gram（§6，全书聚合而非单行内）
    def _scan_ngrams(
        self,
        text: str,
        offset: int,
        index: int,
        chapter_id: str,
        script: str,
    ) -> None:
        letters = [
            (position, character)
            for position, character in enumerate(text)
            if _is_letter(character) and _script_of(character) == script
        ]
        if len(letters) < _NGRAM_MIN:
            return
        counts = self._ngram_counts
        occurrences = self._ngram_occurrences
        # Build the script-only string once. Slicing preserves the original
        # n-grams and positions without allocating a list/generator for each one.
        script_text = "".join(character for _, character in letters)
        for size in range(_NGRAM_MIN, _NGRAM_MAX + 1):
            for start in range(0, len(letters) - size + 1):
                gram = script_text[start : start + size]
                counts[gram] += 1
                # 每个gram最多记录 5 处位置，索引保持有界。
                if len(occurrences[gram]) < 5:
                    occurrences[gram].append(
                        (index, offset + letters[start][0], chapter_id, script)
                    )
        if len(counts) > _NGRAM_TRACK_CAP * 2:  # bounded memory (§6)
            keep = {gram for gram, _c in counts.most_common(_NGRAM_TRACK_CAP)}
            for gram in list(counts):
                if gram not in keep:
                    del counts[gram]
                    occurrences.pop(gram, None)

    def _emit_ngram_candidates(self) -> None:
        """全书频次达到阈值的 n-gram 才成为候选（§6）。"""
        background = threading.current_thread() is not threading.main_thread()
        for index, (gram, count) in enumerate(self._ngram_counts.items()):
            if background and index and index % 512 == 0:
                time.sleep(0.001)
            if count < _NGRAM_MIN_REPEATS:
                continue
            entries = self._ngram_occurrences.get(gram, ())
            if not entries:
                continue
            script = entries[0][3]
            if script == "han" and _is_han_noise(gram):
                continue
            if script == "thai" and gram in _THAI_PARTICLES:
                continue
            if script == "thai" and sum(1 for ch in gram if "฀" <= ch <= "๿") < 3:
                # 泰/缅/高棉非孤立短串至少 3 个字母（§6）。
                continue
            for line_index, start, chapter_id, _script in entries:
                self.accumulator.add(
                    gram,
                    start,
                    line_index,
                    chapter_id,
                    self._line_text(line_index),
                    f"repeated_ngram:{script}",
                )

    def _drop_home_script_runs(
        self,
        kept: list[tuple[float, str, _Entry]],
    ) -> list[tuple[float, str, _Entry]]:
        """Suppress per-line minority runs of the book's own primary script.

        §6 要求逐段检测，但一行内临时占多数的本书主文字不是异脚本候选：
        仅当某文字占全书字母 60% 以上时，其“混排串”信号视为噪声。仅凭
        该信号存在的候选被丢弃；还有其他信号（引号、敬称等）的候选保留。
        """
        total = sum(self._script_totals.values())
        if total <= 0:
            return kept
        dominant = {script for script, count in self._script_totals.items() if count / total > 0.6}
        if not dominant:
            return kept
        result: list[tuple[float, str, _Entry]] = []
        for item in kept:
            signals = set(item[2].signals)
            if signals and signals <= {f"mixed_script_run:{script}" for script in dominant}:
                continue
            result.append(item)
        return result

    def _line_text(self, index: int) -> str:
        return self._lines[index] if 0 <= index < len(self._lines) else ""

    # ── 输出 ──────────────────────────────────

    def _document(self) -> tuple[CandidateDocument, list[TermOccurrence]]:
        kept: list[tuple[float, str, _Entry]] = []
        for key, entry in self.accumulator.entries.items():
            score = _score(entry)
            if entry.weak_only:
                # §6：句首/全大写出现只降权——仅降权信号的候选评分打折，
                # 不直接排除（句首首次登场的角色名不丢失）。
                score *= 0.3
            kept.append((score, key, entry))
        kept = self._drop_home_script_runs(kept)
        kept.sort(key=lambda item: (-item[0], item[1]))
        cap = self._config.max_candidates
        overflow = max(0, len(kept) - cap)
        candidates: list[TermCandidate] = []
        occurrences: list[TermOccurrence] = []
        for _score_value, key, entry in kept[:cap]:
            candidate_id = _candidate_id(key)
            candidates.append(
                TermCandidate(
                    id=candidate_id,
                    source=entry.source,
                    frequency=entry.frequency,
                    first_position=entry.first_position,
                    last_position=entry.last_position,
                    chapter_counts=dict(entry.chapter_counts),
                    snippets=tuple(entry.snippets),
                    signals=tuple(sorted(entry.signals)),
                )
            )
            for line_index, chapter_id, start, end in entry.occurrences:
                occurrences.append(
                    TermOccurrence(
                        candidate_id=candidate_id,
                        line_index=line_index,
                        chapter_id=chapter_id,
                        start=start,
                        end=end,
                        origin="scan",
                    )
                )
        return (
            CandidateDocument(
                source_fingerprint="",
                extractor_version=CANDIDATE_EXTRACTOR_VERSION,
                candidates=tuple(candidates),
                truncated_count=overflow,
                languages=tuple(sorted(self.accumulator.scripts_seen)),
            ),
            occurrences,
        )


_HAN_STOP_FIRST_CHARS = frozenset(stopword[0] for stopword in _HAN_STOPWORDS)
_HAN_STOP_LAST_CHARS = frozenset(stopword[-1] for stopword in _HAN_STOPWORDS)


def _is_han_noise(gram: str) -> bool:
    """Common-word filtering for repeated Han n-grams (§6).

    besides exact/contained stopwords, grams straddling a stopword boundary
    (e.g. “们已” from “我们已经”) are dropped: fixed-window n-grams that cut
    through function words are artifacts, not names.
    """
    if gram in _HAN_STOPWORDS:
        return True
    if any(stopword in gram for stopword in _HAN_STOPWORDS):
        return True
    return gram[0] in _HAN_STOP_LAST_CHARS or gram[-1] in _HAN_STOP_FIRST_CHARS


def _score(entry: _Entry) -> float:
    frequency = entry.frequency
    chapters = len(entry.chapter_counts)
    letters = sum(1 for character in entry.source if _is_letter(character))
    # 长串、普通词与高歧义短词降权（§6）。
    length_weight = 1.0 if 2 <= letters <= 20 else 0.4
    chapter_bonus = 1.0 + min(chapters - 1, 8) * 0.25
    return frequency * chapter_bonus * length_weight


def _candidate_id(nfc_source: str) -> str:
    """Stable candidate ID derived from the NFC spelling (§6)."""
    return "c_" + hashlib.sha256(nfc_source.encode("utf-8")).hexdigest()[:12]


def _segment_scripts(text: str) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for character in text:
        script = _script_of(character)
        if script is not None:
            counts[script] += 1
    return dict(counts)


def _split_quoted(line: str) -> list[tuple[str, int, bool]]:
    """Split a line into quoted interiors and non-quoted spans (§6).

    Long dialogue paragraphs stay excluded: only short quoted interiors are
    candidates, everything else is scanned as plain text.
    """
    segments: list[tuple[str, int, bool]] = []
    length = len(line)
    position = 0
    while position < length:
        character = line[position]
        if character in _QUOTES:
            closing = _closing_for(character)
            end = line.find(closing, position + 1)
            if end < 0:
                segments.append((line[position:], position, False))
                break
            inner = line[position + 1 : end]
            if len(inner) <= 40:
                segments.append((inner, position + 1, True))
            position = end + 1
            continue
        next_quote = min(
            (found for found in (line.find(q, position) for q in _QUOTES) if found >= 0),
            default=length,
        )
        segments.append((line[position:next_quote], position, False))
        position = next_quote
    return segments


_OPEN_TO_CLOSE = {
    "「": "」",
    "『": "』",
    "“": "”",
    "‘": "’",
    "«": "»",
    "„": "“",
    '"': '"',
    "'": "'",
}


def _closing_for(opening: str) -> str:
    return _OPEN_TO_CLOSE.get(opening, opening)


def _is_capitalized_phrase(joined: str, word: str) -> bool:
    """Capitalized word with at least one mid-sentence occurrence (§6 降权信号)."""
    if not word or not word[0].isupper():
        return False
    if word.isupper() and len(word) > 1:
        return False  # ALL-CAPS 标题降权（§6）
    position = joined.find(word)
    while position >= 0:
        if position > 0 and joined[position - 1] not in ".!?。！？":
            return True
        position = joined.find(word, position + 1)
    return False


def recall_candidates(
    lines: Sequence[str],
    chapter_ids: Sequence[str] | None = None,
    config: RecallConfig | None = None,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[CandidateDocument, list[TermOccurrence]]:
    """One-shot recall entry (§13: 后台数秒级，可取消)."""
    scanner = CandidateScanner(lines, chapter_ids, config, cancel_event=cancel_event)
    return scanner.scan()


def accumulate_occurrences(
    lines: Sequence[str],
    terms: Iterable[str],
    chapter_ids: Sequence[str] | None = None,
) -> list[TermOccurrence]:
    """Occurrence index rows for known terms (rules + confirmed candidates)."""
    from unicodedata import normalize as _normalize

    from .glossary_matching import GlossaryMatcher

    matcher = GlossaryMatcher(terms)
    occurrences: list[TermOccurrence] = []
    id_by_nfc: dict[str, str] = {}
    for term in terms:
        nfc = _normalize("NFC", term)
        id_by_nfc.setdefault(nfc, _candidate_id(nfc))
    for index, line in enumerate(lines):
        if not line:
            continue
        chapter_id = ""
        if chapter_ids is not None and index < len(chapter_ids):
            chapter_id = chapter_ids[index] or ""
        # NFC 只用于匹配；NFC 不改变该行时偏移才可信（§6：位置指向原文）。
        normalized = _normalize("NFC", line)
        offsets_valid = normalized == line
        for term in matcher.find(line):
            candidate_id = id_by_nfc.get(_normalize("NFC", term), "")
            start = normalized.find(_normalize("NFC", term)) if offsets_valid else -1
            occurrences.append(
                TermOccurrence(
                    candidate_id=candidate_id,
                    line_index=index,
                    chapter_id=chapter_id,
                    start=start,
                    end=start + len(term) if start >= 0 else -1,
                    origin="translated",
                )
            )
    return occurrences


__all__ = [
    "DEFAULT_MAX_CANDIDATES",
    "CandidateScanner",
    "RecallConfig",
    "accumulate_occurrences",
    "recall_candidates",
]
