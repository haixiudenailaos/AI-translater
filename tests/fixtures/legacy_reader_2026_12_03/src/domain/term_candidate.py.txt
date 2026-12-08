#!/usr/bin/env python3
"""Term candidate and occurrence models (entity glossary plan §4/§6, iteration 2).

Candidates are book-scoped, rebuildable recall output; human decisions
(confirm / ignore) live in the candidate document and are never discarded by
a rebuild.  Positions always refer to the ORIGINAL text: NFC normalization is
confined to matching, so raw offsets stay valid for context display.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import TypeGuard, cast
from unicodedata import normalize

CANDIDATE_SCHEMA_VERSION = 1
#: Extraction policy version; bump when recall behaviour changes meaningfully.
CANDIDATE_EXTRACTOR_VERSION = 1

#: Candidate lifecycle.  ``pending`` awaits a human decision; ``confirmed``
#: candidates have become book rules; ``ignored`` are excluded from listings.
CANDIDATE_STATUS_PENDING = "pending"
CANDIDATE_STATUS_CONFIRMED = "confirmed"
CANDIDATE_STATUS_IGNORED = "ignored"
_VALID_CANDIDATE_STATUSES = frozenset(
    {CANDIDATE_STATUS_PENDING, CANDIDATE_STATUS_CONFIRMED, CANDIDATE_STATUS_IGNORED}
)

#: Kept snippets per candidate (§6: 最多 2–3 个去重短片段).
MAX_SNIPPETS = 3

#: 文档级建议语言戳记上限（目标语言代码很短，超长视为损坏数据）。
MAX_SUGGESTION_LANGUAGE_LENGTH = 24
#: AI 实体归属/读音建议的持久化上限（与 §7 协议上限一致或更宽松）。
MAX_SUGGESTED_ENTITY_ID_LENGTH = 120
MAX_SUGGESTED_READING_LENGTH = 60


def _nfc(value: object) -> str:
    return normalize("NFC", value) if isinstance(value, str) else ""


def _str_mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    """Narrow untrusted JSON objects so attribute reads stay typed."""
    if not isinstance(value, dict):
        return False
    entries = cast("dict[object, object]", value)
    return all(isinstance(key, str) for key in entries)


def _str_list(value: object) -> TypeGuard[list[str]]:
    if not isinstance(value, list):
        return False
    items = cast("list[object]", value)
    return all(isinstance(item, str) for item in items)


def _str_int_mapping(value: object) -> TypeGuard[dict[str, int]]:
    if not isinstance(value, dict):
        return False
    entries = cast("dict[object, object]", value)
    return all(
        isinstance(key, str) and isinstance(count, int) and not isinstance(count, bool)
        for key, count in entries.items()
    )


@dataclass(frozen=True, slots=True)
class TermCandidate:
    """One recalled source term with book-local statistics (§6)."""

    id: str
    source: str
    frequency: int = 0
    first_position: int = -1
    last_position: int = -1
    #: chapter_id -> count within that chapter.
    chapter_counts: Mapping[str, int] = field(default_factory=lambda: dict[str, int]())
    snippets: tuple[str, ...] = ()
    #: Signal names that produced this candidate (e.g. ``mixed_script_run``).
    signals: tuple[str, ...] = ()
    status: str = CANDIDATE_STATUS_PENDING
    #: Statistical/translated-evidence suggestion; never auto-confirmed.
    suggested_target: str = ""
    suggestion_evidence_count: int = 0
    #: AI 分析（迭代 3）只作为建议数据保留，不改变状态（§7.3）。
    category_hint: str = ""
    ai_confidence: str = ""
    #: AI 实体归属建议（§7）：已确认实体 ID、``NEW``（新建）或空。
    suggested_entity_id: str = ""
    #: AI 读音建议（§7）：仅作证据展示，不自动写入确认读音。
    suggested_reading: str = ""
    #: 该候选已确认为目标语言的规则（候选确认状态按语言保存）；
    #: 空元组 = 旧数据/未记录，按"对所有语言已确认"处理以保持兼容。
    confirmed_languages: tuple[str, ...] = ()
    suggested_evidence_ids: tuple[str, ...] = ()

    @property
    def evidence_ids(self) -> tuple[str, ...]:
        return tuple(
            "ev_" + hashlib.sha256(f"{self.id}\0{snippet}".encode()).hexdigest()[:20]
            for snippet in self.snippets[:2]
        )

    @property
    def nfc_key(self) -> str:
        return _nfc(self.source)

    @property
    def top_chapter_ratio(self) -> float:
        """Share of occurrences inside the candidate's most frequent chapter."""
        total = sum(self.chapter_counts.values()) or max(self.frequency, 1)
        if not self.chapter_counts:
            return 0.0
        return max(self.chapter_counts.values()) / total

    def effective_status(self, target_language: str = "") -> str:
        """Status as seen for one target language.

        A candidate confirmed for another target language presents as
        ``pending`` here so the same word can be confirmed for the new
        language; legacy rows without a recorded language stay confirmed for
        every language.  ``ignored`` is language-independent.
        """
        if self.status != CANDIDATE_STATUS_CONFIRMED:
            return self.status
        if not self.confirmed_languages or not target_language:
            return CANDIDATE_STATUS_CONFIRMED
        normalized = _nfc(target_language)
        return (
            CANDIDATE_STATUS_CONFIRMED
            if normalized in {_nfc(item) for item in self.confirmed_languages}
            else CANDIDATE_STATUS_PENDING
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "source": self.source,
            "frequency": self.frequency,
            "first_position": self.first_position,
            "last_position": self.last_position,
            "chapter_counts": dict(self.chapter_counts),
            "snippets": list(self.snippets),
            "signals": list(self.signals),
            "status": self.status,
            "suggested_target": self.suggested_target,
            "suggestion_evidence_count": self.suggestion_evidence_count,
            "category_hint": self.category_hint,
            "ai_confidence": self.ai_confidence,
            "suggested_entity_id": self.suggested_entity_id,
            "suggested_reading": self.suggested_reading,
            "confirmed_languages": list(self.confirmed_languages),
            "suggested_evidence_ids": list(self.suggested_evidence_ids),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> TermCandidate:
        candidate_id = data.get("id")
        source = data.get("source")
        if not isinstance(candidate_id, str) or not candidate_id.strip():
            raise ValueError("候选缺少有效 id")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("候选原文写法无效")
        status = data.get("status", CANDIDATE_STATUS_PENDING)
        if status not in _VALID_CANDIDATE_STATUSES:
            raise ValueError(f"候选状态无效：{status!r}")
        chapter_counts = data.get("chapter_counts", {})
        if not _str_int_mapping(chapter_counts):
            raise ValueError("章节分布无效")
        snippets = data.get("snippets", [])
        signals = data.get("signals", [])
        if not _str_list(snippets):
            raise ValueError("片段列表无效")
        if not _str_list(signals):
            raise ValueError("信号列表无效")
        suggested = data.get("suggested_target", "")
        evidence_ids = data.get("suggested_evidence_ids", [])
        if (
            not _str_list(evidence_ids)
            or len(evidence_ids) > 2
            or any(len(item) > 64 for item in evidence_ids)
        ):
            raise ValueError("建议证据 ID 无效")
        if not isinstance(suggested, str):
            raise ValueError("建议译法无效")
        evidence = data.get("suggestion_evidence_count", 0)
        if isinstance(evidence, bool) or not isinstance(evidence, int) or evidence < 0:
            raise ValueError("建议证据数无效")
        category_hint = data.get("category_hint", "")
        ai_confidence = data.get("ai_confidence", "")
        if not isinstance(category_hint, str) or not isinstance(ai_confidence, str):
            raise ValueError("AI 建议字段无效")
        entity_suggestion = data.get("suggested_entity_id", "")
        reading_suggestion = data.get("suggested_reading", "")
        if not isinstance(entity_suggestion, str) or not isinstance(reading_suggestion, str):
            raise ValueError("AI 实体/读音建议无效")
        confirmed_languages = data.get("confirmed_languages", [])
        if not _str_list(confirmed_languages):
            raise ValueError("确认语言列表无效")
        return cls(
            id=candidate_id.strip(),
            suggested_evidence_ids=tuple(evidence_ids),
            source=source,
            frequency=_positive_int(data.get("frequency", 0)),
            first_position=_optional_int(data.get("first_position", -1)),
            last_position=_optional_int(data.get("last_position", -1)),
            chapter_counts=dict(cast(Mapping[str, int], chapter_counts)),
            snippets=tuple(snippets[:MAX_SNIPPETS]),
            signals=tuple(str(item) for item in signals),
            status=str(status),
            suggested_target=suggested,
            suggestion_evidence_count=evidence,
            category_hint=category_hint,
            ai_confidence=ai_confidence,
            suggested_entity_id=entity_suggestion[:MAX_SUGGESTED_ENTITY_ID_LENGTH],
            suggested_reading=reading_suggestion[:MAX_SUGGESTED_READING_LENGTH],
            confirmed_languages=tuple(confirmed_languages),
        )

    def with_status(self, status: str) -> TermCandidate:
        if status not in _VALID_CANDIDATE_STATUSES:
            raise ValueError(f"候选状态无效：{status!r}")
        return replace(self, status=status)


def _positive_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return max(0, int(value))


def _optional_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return -1
    return int(value)


@dataclass(frozen=True, slots=True)
class TermOccurrence:
    """One occurrence row of the JSONL position index (§4, rebuildable)."""

    candidate_id: str
    line_index: int
    chapter_id: str = ""
    start: int = -1
    end: int = -1
    #: "scan" = recall pass; "translated" = successful-translation evidence.
    origin: str = "scan"

    def to_line(self) -> str:
        import json

        return json.dumps(
            {
                "candidate_id": self.candidate_id,
                "line_index": self.line_index,
                "chapter_id": self.chapter_id,
                "start": self.start,
                "end": self.end,
                "origin": self.origin,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    @classmethod
    def from_line(cls, line: str) -> TermOccurrence | None:
        import json

        try:
            data: object = json.loads(line)
        except ValueError:
            return None
        if not _str_mapping(data):
            return None
        raw_candidate_id = data.get("candidate_id")
        if not isinstance(raw_candidate_id, str):
            return None
        candidate_id: str = raw_candidate_id
        line_index = data.get("line_index")
        if isinstance(line_index, bool) or not isinstance(line_index, int):
            return None
        chapter_id = data.get("chapter_id", "")
        start = data.get("start", -1)
        end = data.get("end", -1)
        origin = data.get("origin", "scan")
        return cls(
            candidate_id=candidate_id,
            line_index=line_index,
            chapter_id=chapter_id if isinstance(chapter_id, str) else "",
            start=start if isinstance(start, int) and not isinstance(start, bool) else -1,
            end=end if isinstance(end, int) and not isinstance(end, bool) else -1,
            origin=origin if origin in ("scan", "translated") else "scan",
        )


@dataclass(frozen=True, slots=True)
class CandidateDocument:
    """Persisted candidates plus staleness metadata (§4)."""

    schema_version: int = CANDIDATE_SCHEMA_VERSION
    #: Source fingerprint at scan time; mismatch marks the document stale.
    source_fingerprint: str = ""
    extractor_version: int = CANDIDATE_EXTRACTOR_VERSION
    candidates: tuple[TermCandidate, ...] = ()
    #: Number of candidates dropped by the recall cap (§6: 展示截断数量).
    truncated_count: int = 0
    languages: tuple[str, ...] = ()
    #: Target language all suggestions in this document belong to (建议按
    #: 目标语言保存)；空 = 旧数据未记录，仅在展示/确认时保持向后兼容。
    suggestion_language: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "source_fingerprint": self.source_fingerprint,
            "extractor_version": self.extractor_version,
            "truncated_count": self.truncated_count,
            "languages": list(self.languages),
            "suggestion_language": self.suggestion_language,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> CandidateDocument:
        version = data.get("schema_version", CANDIDATE_SCHEMA_VERSION)
        if version != CANDIDATE_SCHEMA_VERSION:
            raise ValueError(f"候选文件 schema_version 不受支持：{version!r}")
        raw_candidates = data.get("candidates", [])
        if not isinstance(raw_candidates, list):
            raise ValueError("候选列表无效")
        parsed: list[TermCandidate] = []
        for item in cast("list[object]", raw_candidates):
            if not _str_mapping(item):
                raise ValueError("候选条目格式无效")
            parsed.append(TermCandidate.from_mapping(item))
        candidates = tuple(parsed)
        fingerprint = data.get("source_fingerprint", "")
        truncated = data.get("truncated_count", 0)
        if isinstance(truncated, bool) or not isinstance(truncated, int) or truncated < 0:
            raise ValueError("截断数量无效")
        languages = data.get("languages", [])
        if not _str_list(languages):
            raise ValueError("语言列表无效")
        suggestion_language = data.get("suggestion_language", "")
        if not isinstance(suggestion_language, str):
            suggestion_language = ""
        return cls(
            source_fingerprint=fingerprint if isinstance(fingerprint, str) else "",
            extractor_version=_positive_int(data.get("extractor_version", 1)) or 1,
            candidates=candidates,
            truncated_count=truncated,
            languages=tuple(languages),
            suggestion_language=suggestion_language[:MAX_SUGGESTION_LANGUAGE_LENGTH],
        )

    def suggestions_match_language(self, language: str) -> bool:
        """Whether stored suggestions may be used for ``language``.

        Legacy documents without a stamp stay usable (旧文件保持原行为);
        stamped documents must match exactly so a zh suggestion is never
        confirmed as a rule of another language.
        """
        stamped = self.suggestion_language
        return not stamped or stamped == _nfc(language)

    def without_suggestions(self) -> CandidateDocument:
        """Copy with every suggestion field cleared (状态与人工决定不动)."""
        return replace(
            self,
            suggestion_language="",
            candidates=tuple(
                replace(
                    candidate,
                    suggested_target="",
                    suggestion_evidence_count=0,
                    category_hint="",
                    ai_confidence="",
                    suggested_entity_id="",
                    suggested_reading="",
                    suggested_evidence_ids=(),
                )
                for candidate in self.candidates
            ),
        )

    def find_by_nfc(self, source: str) -> TermCandidate | None:
        key = _nfc(source)
        for candidate in self.candidates:
            if candidate.nfc_key == key:
                return candidate
        return None

    def with_candidate_statuses(
        self,
        updates: Mapping[str, str],
        *,
        confirmed_language: str | None = None,
    ) -> CandidateDocument:
        """Apply status updates keyed by candidate id; unknown ids are skipped.

        ``confirmed_language`` records which target language a confirmation
        was made for (候选确认状态按目标语言保存).
        """
        updated: list[TermCandidate] = []
        for candidate in self.candidates:
            new_status = updates.get(candidate.id)
            if not new_status:
                updated.append(candidate)
                continue
            candidate = candidate.with_status(new_status)
            if (
                new_status == CANDIDATE_STATUS_CONFIRMED
                and confirmed_language
                and confirmed_language not in candidate.confirmed_languages
            ):
                candidate = replace(
                    candidate,
                    confirmed_languages=(*candidate.confirmed_languages, confirmed_language),
                )
            updated.append(candidate)
        return replace(self, candidates=tuple(updated))

    def merge_rebuild(self, fresh: CandidateDocument) -> CandidateDocument:
        """Rebuild candidates while preserving human decisions (§4).

        Matching is by NFC source spelling: candidate ids may change between
        extractor versions, but a confirmed/ignored *word* keeps its status
        and the languages it was confirmed for.  Fresh scan data (frequency,
        positions, snippets, signals) replaces the stored statistics.

        Pending candidates keep their completed suggestions only when the
        rebuild is a same-fingerprint, same-extractor, same-target-language
        rerun (§7.4：同指纹同版本重建保留已完成建议); a language switch or a
        changed source invalidates stored suggestions instead of carrying
        stale cross-language data over.
        """
        same_source = (
            self.source_fingerprint == fresh.source_fingerprint
            and self.extractor_version == fresh.extractor_version
        )
        carry_suggestions = (
            same_source
            and bool(self.suggestion_language)
            and self.suggestion_language == fresh.suggestion_language
        )
        same_language = self.suggestions_match_language(fresh.suggestion_language)
        preserved: dict[str, TermCandidate] = {}
        stored_pending: dict[str, TermCandidate] = {}
        for candidate in self.candidates:
            if candidate.status == CANDIDATE_STATUS_PENDING:
                stored_pending[candidate.nfc_key] = candidate
            else:
                preserved[candidate.nfc_key] = candidate
        merged: list[TermCandidate] = []
        for candidate in fresh.candidates:
            kept = preserved.pop(candidate.nfc_key, None)
            if kept is not None:
                merged.append(
                    replace(
                        candidate,
                        id=kept.id,
                        status=kept.status,
                        # 人工确认/忽略时可能编辑过建议译法：保留人工值。
                        suggested_target=(
                            kept.suggested_target or candidate.suggested_target
                            if same_language
                            else candidate.suggested_target
                        ),
                        suggestion_evidence_count=(
                            kept.suggestion_evidence_count
                            if carry_suggestions
                            else candidate.suggestion_evidence_count
                        ),
                        category_hint=kept.category_hint
                        if carry_suggestions
                        else candidate.category_hint,
                        ai_confidence=kept.ai_confidence
                        if carry_suggestions
                        else candidate.ai_confidence,
                        suggested_entity_id=(
                            kept.suggested_entity_id
                            if carry_suggestions
                            else candidate.suggested_entity_id
                        ),
                        suggested_reading=(
                            kept.suggested_reading
                            if carry_suggestions
                            else candidate.suggested_reading
                        ),
                        confirmed_languages=kept.confirmed_languages,
                        suggested_evidence_ids=kept.suggested_evidence_ids
                        if carry_suggestions
                        else (),
                    )
                )
                continue
            stored = stored_pending.pop(candidate.nfc_key, None) if carry_suggestions else None
            if stored is not None and (
                stored.suggested_target
                or stored.category_hint
                or stored.ai_confidence
                or stored.suggested_entity_id
                or stored.suggested_reading
            ):
                merged.append(
                    replace(
                        candidate,
                        # 建议数据跟随新候选 id，保持与新建出现位置索引一致。
                        suggested_target=stored.suggested_target or candidate.suggested_target,
                        suggestion_evidence_count=(
                            stored.suggestion_evidence_count or candidate.suggestion_evidence_count
                        ),
                        category_hint=stored.category_hint,
                        ai_confidence=stored.ai_confidence,
                        suggested_entity_id=stored.suggested_entity_id,
                        suggested_reading=stored.suggested_reading,
                        suggested_evidence_ids=stored.suggested_evidence_ids,
                    )
                )
                continue
            merged.append(candidate)
        # 人工候选（手动添加，扫描已不再召回）也必须保留（§6）。
        for kept in preserved.values():
            if not same_language:
                kept = replace(
                    kept,
                    suggested_target="",
                    suggestion_evidence_count=0,
                    category_hint="",
                    ai_confidence="",
                    suggested_entity_id="",
                    suggested_reading="",
                    suggested_evidence_ids=(),
                )
            merged.append(kept)
        return replace(
            fresh,
            candidates=tuple(merged),
            truncated_count=fresh.truncated_count,
        )


__all__ = [
    "CANDIDATE_EXTRACTOR_VERSION",
    "CANDIDATE_SCHEMA_VERSION",
    "CANDIDATE_STATUS_CONFIRMED",
    "CANDIDATE_STATUS_IGNORED",
    "CANDIDATE_STATUS_PENDING",
    "MAX_SNIPPETS",
    "CandidateDocument",
    "TermCandidate",
    "TermOccurrence",
]
