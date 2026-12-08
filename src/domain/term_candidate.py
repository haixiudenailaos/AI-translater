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

CANDIDATE_SCHEMA_VERSION = 2
#: 读 1/2，写 2（总体方案 §7.3）。
_SUPPORTED_CANDIDATE_SCHEMA_VERSIONS = frozenset({1, 2})
#: Extraction policy version; bump when recall behaviour changes meaningfully.
CANDIDATE_EXTRACTOR_VERSION = 1

DRAFT_ORIGIN_AI = "ai"
DRAFT_ORIGIN_USER = "user"
DRAFT_ORIGIN_LEGACY_UNKNOWN = "legacy_unknown"


class UnsupportedCandidateVersion(ValueError):
    """候选文件版本比本程序新：只读，不套用损坏重扫覆盖。"""

    def __init__(self, version: object) -> None:
        self.version = version
        super().__init__(f"候选文件 schema_version 高于本程序支持范围：{version!r}")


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
class SuggestionState:
    """一个语言通道的机器建议（AI 原始或本地证据），可独立刷新。"""

    target: str = ""
    evidence_count: int = 0
    evidence_ids: tuple[str, ...] = ()
    revision: int = 0
    source: str = ""
    category: str = ""
    confidence: str = ""
    entity_id: str = ""
    reading: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "target": self.target,
            "evidence_count": self.evidence_count,
            "evidence_ids": list(self.evidence_ids),
            "revision": self.revision,
            "source": self.source,
            "category": self.category,
            "confidence": self.confidence,
            "entity_id": self.entity_id,
            "reading": self.reading,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | None) -> SuggestionState | None:
        if not isinstance(data, Mapping):
            return None
        evidence_ids = data.get("evidence_ids", [])
        if not _str_list(evidence_ids):
            raise ValueError("建议证据 ID 无效")
        return cls(
            target=str(data.get("target", "")),
            evidence_count=_positive_int(data.get("evidence_count", 0)),
            evidence_ids=tuple(evidence_ids[:2]),
            revision=_positive_int(data.get("revision", 0)),
            source=str(data.get("source", "")),
            category=str(data.get("category", "")),
            confidence=str(data.get("confidence", "")),
            entity_id=str(data.get("entity_id", "")),
            reading=str(data.get("reading", "")),
        )


@dataclass(frozen=True, slots=True)
class AdoptionReceipt:
    """本语言最近一次已提交采用的凭证（候选侧）。"""

    operation_id: str
    candidate_id: str = ""
    language: str = ""
    input_revision: int = 0
    value_digest: str = ""
    rule_keys: tuple[str, ...] = ()
    rule_execution_revision: int = 0
    status: str = ""
    input_channel: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "candidate_id": self.candidate_id,
            "language": self.language,
            "input_revision": self.input_revision,
            "value_digest": self.value_digest,
            "rule_keys": list(self.rule_keys),
            "rule_execution_revision": self.rule_execution_revision,
            "status": self.status,
            "input_channel": self.input_channel,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | None) -> AdoptionReceipt | None:
        if not isinstance(data, Mapping):
            return None
        operation_id = data.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id:
            return None
        raw_keys = data.get("rule_keys", [])
        keys: tuple[str, ...] = ()
        if isinstance(raw_keys, list):
            keys = tuple(item for item in cast(list[object], raw_keys) if isinstance(item, str))
        return cls(
            operation_id=operation_id,
            candidate_id=str(data.get("candidate_id", "")),
            language=str(data.get("language", "")),
            input_revision=_positive_int(data.get("input_revision", 0)),
            value_digest=str(data.get("value_digest", "")),
            rule_keys=keys,
            rule_execution_revision=_positive_int(data.get("rule_execution_revision", 0)),
            status=str(data.get("status", "")),
            input_channel=str(data.get("input_channel", "")),
        )


@dataclass(frozen=True, slots=True)
class CandidateLanguageState:
    """每语言独立建议/草稿/采用凭证（schema 2 权威）。"""

    ai_original: SuggestionState | None = None
    local_suggestion: SuggestionState | None = None
    #: ``None`` = 没有人工草稿；空字符串 = 用户主动清空（不能用 truthy 回退）。
    draft_target: str | None = None
    draft_revision: int = 0
    draft_origin: str = ""
    adoption_receipt: AdoptionReceipt | None = None
    adoption_intent: Mapping[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "ai_original": self.ai_original.to_dict() if self.ai_original else None,
            "local_suggestion": self.local_suggestion.to_dict() if self.local_suggestion else None,
            "draft_target": self.draft_target,
            "draft_revision": self.draft_revision,
            "draft_origin": self.draft_origin,
            "adoption_receipt": (
                self.adoption_receipt.to_dict() if self.adoption_receipt else None
            ),
            "adoption_intent": dict(self.adoption_intent) if self.adoption_intent else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | None) -> CandidateLanguageState:
        if not isinstance(data, Mapping):
            return cls()
        raw_draft = data.get("draft_target")
        draft = raw_draft if isinstance(raw_draft, str) else None
        intent = data.get("adoption_intent")
        return cls(
            ai_original=SuggestionState.from_dict(data.get("ai_original")),  # type: ignore[arg-type]
            local_suggestion=SuggestionState.from_dict(
                data.get("local_suggestion")  # type: ignore[arg-type]
            ),
            draft_target=draft,
            draft_revision=_positive_int(data.get("draft_revision", 0)),
            draft_origin=str(data.get("draft_origin", "")),
            adoption_receipt=AdoptionReceipt.from_dict(
                data.get("adoption_receipt")  # type: ignore[arg-type]
            ),
            adoption_intent=(
                cast(Mapping[str, object], intent) if isinstance(intent, Mapping) else None
            ),
        )

    @property
    def effective_input(self) -> tuple[str, int, str] | None:
        """Return the channel, revision and value that the candidate currently shows."""
        if self.draft_target is not None:
            return "draft", self.draft_revision, self.draft_target
        for channel, suggestion in (("ai", self.ai_original), ("local", self.local_suggestion)):
            if suggestion is not None and suggestion.target:
                return channel, suggestion.revision, suggestion.target
        return None

    @property
    def effective_target(self) -> str:
        selected = self.effective_input
        return selected[2] if selected is not None else ""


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
    #: schema 2：每语言独立的 AI/本地建议、人工草稿与采用凭证。
    language_states: Mapping[str, CandidateLanguageState] = field(
        default_factory=lambda: dict[str, CandidateLanguageState]()
    )
    legacy_unscoped_suggestion: str | None = None
    needs_reassociation: bool = False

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
            "legacy_unscoped_suggestion": self.legacy_unscoped_suggestion,
            "needs_reassociation": self.needs_reassociation,
            "suggestion_evidence_count": self.suggestion_evidence_count,
            "category_hint": self.category_hint,
            "ai_confidence": self.ai_confidence,
            "suggested_entity_id": self.suggested_entity_id,
            "suggested_reading": self.suggested_reading,
            "confirmed_languages": list(self.confirmed_languages),
            "suggested_evidence_ids": list(self.suggested_evidence_ids),
            "language_states": {
                language: state.to_dict() for language, state in self.language_states.items()
            },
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
        raw_states = data.get("language_states", {})
        if not _str_mapping(raw_states):
            raise ValueError("语言状态映射无效")
        language_states: dict[str, CandidateLanguageState] = {}
        for language, raw_state in raw_states.items():
            if raw_state is not None and not isinstance(raw_state, Mapping):
                raise ValueError("语言状态条目无效")
            language_states[str(language)] = CandidateLanguageState.from_dict(
                cast(Mapping[str, object] | None, raw_state)
            )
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
            language_states=language_states,
            needs_reassociation=bool(data.get("needs_reassociation", False)),
            legacy_unscoped_suggestion=(
                str(data["legacy_unscoped_suggestion"])
                if isinstance(data.get("legacy_unscoped_suggestion"), str)
                else None
            ),
        )

    # ── 语言状态（schema 2） ────────────────────

    def state_for(self, language: str) -> CandidateLanguageState:
        return self.language_states.get(_nfc(language), CandidateLanguageState())

    def project_for(self, language: str) -> TermCandidate:
        """Legacy display fields are a projection of the selected schema-2 channel."""
        if not self.language_states:
            return self
        state = self.state_for(language)
        ai = state.ai_original
        local = state.local_suggestion
        return replace(
            self,
            suggested_target=state.effective_target,
            suggestion_evidence_count=local.evidence_count if local else 0,
            category_hint=ai.category if ai else "",
            ai_confidence=ai.confidence if ai else "",
            suggested_entity_id=ai.entity_id if ai else "",
            suggested_reading=ai.reading if ai else "",
            suggested_evidence_ids=ai.evidence_ids if ai else (),
        )

    def with_language_state(self, language: str, state: CandidateLanguageState) -> TermCandidate:
        updated = dict(self.language_states)
        updated[_nfc(language)] = state
        return replace(self, language_states=updated)

    def draft_for(self, language: str) -> str | None:
        """人工草稿：``None`` 与主动清空的空字符串严格区分。"""
        return self.state_for(language).draft_target

    def effective_target_for(self, language: str) -> str:
        state = self.state_for(language)
        if state.draft_target is not None or state.ai_original or state.local_suggestion:
            return state.effective_target
        return (
            ""
            if self.language_states or self.legacy_unscoped_suggestion is not None
            else self.suggested_target
        )

    def assign_legacy_suggestion(self, language: str) -> TermCandidate:
        from .glossary import normalize_target_language

        language = normalize_target_language(language)
        if not language:
            raise ValueError("请明确选择旧建议的目标语言")
        if self.legacy_unscoped_suggestion is None:
            return self
        state = self.state_for(language)
        if state.draft_target is not None or state.ai_original or state.local_suggestion:
            raise ValueError("该语言已有草稿或建议，请先核对，不能覆盖")
        assigned = self.with_draft(
            language, self.legacy_unscoped_suggestion, origin=DRAFT_ORIGIN_LEGACY_UNKNOWN
        )
        return replace(
            assigned,
            legacy_unscoped_suggestion=None,
            language_states={k: v for k, v in assigned.language_states.items() if k},
        )

    def with_draft(
        self,
        language: str,
        value: str | None,
        *,
        origin: str,
        revision: int | None = None,
    ) -> TermCandidate:
        state = self.state_for(language)
        if revision is None and state.draft_target == value and state.draft_origin == origin:
            return self
        next_revision = state.draft_revision + 1 if revision is None else revision
        return self.with_language_state(
            language,
            replace(
                state,
                draft_target=value,
                draft_revision=next_revision,
                draft_origin=origin,
            ),
        )

    def with_ai_suggestion(
        self, language: str, suggestion: SuggestionState | None
    ) -> TermCandidate:
        state = self.state_for(language)
        return self.with_language_state(language, replace(state, ai_original=suggestion))

    def with_local_suggestion(
        self, language: str, suggestion: SuggestionState | None
    ) -> TermCandidate:
        state = self.state_for(language)
        return self.with_language_state(language, replace(state, local_suggestion=suggestion))

    def with_adoption_receipt(
        self, language: str, receipt: AdoptionReceipt | None
    ) -> TermCandidate:
        state = self.state_for(language)
        return self.with_language_state(
            language, replace(state, adoption_receipt=receipt, adoption_intent=None)
        )

    def with_adoption_intent(
        self, language: str, intent: Mapping[str, object] | None
    ) -> TermCandidate:
        state = self.state_for(language)
        return self.with_language_state(language, replace(state, adoption_intent=intent))

    def with_status(self, status: str) -> TermCandidate:
        if status not in _VALID_CANDIDATE_STATUSES:
            raise ValueError(f"候选状态无效：{status!r}")
        return replace(
            self,
            status=status,
            language_states={
                language: replace(state, adoption_intent=None)
                for language, state in self.language_states.items()
            }
            if status == CANDIDATE_STATUS_IGNORED
            else self.language_states,
        )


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


def _migrate_v1_candidates(
    candidates: tuple[TermCandidate, ...], suggestion_language: str
) -> tuple[TermCandidate, ...]:
    """schema 1 → 2：旧建议值保守迁为受保护草稿，不伪造 AI 来源。"""
    language = _nfc(suggestion_language)
    migrated: list[TermCandidate] = []
    for candidate in candidates:
        if candidate.language_states or not candidate.suggested_target:
            migrated.append(candidate)
            continue
        state = CandidateLanguageState(
            draft_target=candidate.suggested_target or None,
            draft_origin=DRAFT_ORIGIN_LEGACY_UNKNOWN,
            draft_revision=0,
        )
        migrated.append(
            replace(
                candidate,
                language_states={language: state},
                suggested_target=candidate.suggested_target if language else "",
                legacy_unscoped_suggestion=candidate.suggested_target if not language else None,
            )
        )
    return tuple(migrated)


@dataclass(frozen=True, slots=True)
class CandidateDocument:
    """Persisted candidates plus staleness metadata (§4)."""

    schema_version: int = CANDIDATE_SCHEMA_VERSION
    #: 持久状态修订；候选草稿/采用/忽略等人工变更单调递增（旧文档从 0 开始）。
    document_revision: int = 0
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
            "schema_version": CANDIDATE_SCHEMA_VERSION,
            "document_revision": self.document_revision,
            "source_fingerprint": self.source_fingerprint,
            "extractor_version": self.extractor_version,
            "truncated_count": self.truncated_count,
            "languages": list(self.languages),
            "suggestion_language": self.suggestion_language,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> CandidateDocument:
        raw_version = data.get("schema_version", CANDIDATE_SCHEMA_VERSION)
        if isinstance(raw_version, bool) or not isinstance(raw_version, int | float):
            raise ValueError(f"候选文件 schema_version 无效：{raw_version!r}")
        version = int(raw_version)
        if version not in _SUPPORTED_CANDIDATE_SCHEMA_VERSIONS:
            if version > CANDIDATE_SCHEMA_VERSION:
                raise UnsupportedCandidateVersion(version)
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
        suggestion_language = suggestion_language[:MAX_SUGGESTION_LANGUAGE_LENGTH]
        # Both published schema 1 and early schema 2 projection fields have
        # unknown provenance. Existing language channels always take precedence.
        candidates = _migrate_v1_candidates(candidates, suggestion_language)
        if not suggestion_language:
            # Repair early schema 2 files carrying the same unscoped legacy state.
            candidates = tuple(
                replace(
                    c,
                    suggested_target="",
                    legacy_unscoped_suggestion=c.legacy_unscoped_suggestion
                    if c.legacy_unscoped_suggestion is not None
                    else c.state_for("").draft_target,
                )
                if "" in c.language_states
                else c
                for c in candidates
            )
        return cls(
            document_revision=_positive_int(data.get("document_revision", 0)),
            source_fingerprint=fingerprint if isinstance(fingerprint, str) else "",
            extractor_version=_positive_int(data.get("extractor_version", 1)) or 1,
            candidates=candidates,
            truncated_count=truncated,
            languages=tuple(languages),
            suggestion_language=suggestion_language,
        )

    def to_legacy_dict(self, language: str) -> dict[str, object]:
        """Project one explicitly selected language into the schema 1 format."""
        from .glossary import normalize_target_language

        selected = normalize_target_language(language)
        if not selected:
            raise ValueError("导出候选需要明确选择目标语言")
        candidates: list[dict[str, object]] = []
        for candidate in self.candidates:
            state = next(
                (
                    value
                    for key, value in candidate.language_states.items()
                    if normalize_target_language(key) == selected
                ),
                CandidateLanguageState(),
            )
            payload = candidate.to_dict()
            payload.pop("language_states", None)
            payload.pop("legacy_unscoped_suggestion", None)
            # Schema 2 channels are authoritative. Never borrow another language
            # or an unscoped legacy draft via effective_target_for's UI fallback.
            payload["suggested_target"] = state.effective_target
            suggestion = state.ai_original or state.local_suggestion
            payload["suggestion_evidence_count"] = suggestion.evidence_count if suggestion else 0
            payload["suggested_evidence_ids"] = list(suggestion.evidence_ids) if suggestion else []
            confirmed = candidate.status == CANDIDATE_STATUS_CONFIRMED and (
                not candidate.confirmed_languages
                or selected
                in {normalize_target_language(value) for value in candidate.confirmed_languages}
            )
            payload["status"] = (
                CANDIDATE_STATUS_IGNORED
                if candidate.status == CANDIDATE_STATUS_IGNORED
                else CANDIDATE_STATUS_CONFIRMED
                if confirmed
                else CANDIDATE_STATUS_PENDING
            )
            payload["confirmed_languages"] = [selected] if confirmed else []
            if normalize_target_language(self.suggestion_language) != selected:
                for name in (
                    "category_hint",
                    "ai_confidence",
                    "suggested_entity_id",
                    "suggested_reading",
                ):
                    payload[name] = ""
            candidates.append(payload)
        return {
            "schema_version": 1,
            "source_fingerprint": self.source_fingerprint,
            "extractor_version": self.extractor_version,
            "truncated_count": self.truncated_count,
            "languages": list(self.languages),
            "suggestion_language": selected,
            "candidates": candidates,
        }

    def suggestions_match_language(self, language: str) -> bool:
        """Whether stored suggestions may be used for ``language``.

        A language channel or document stamp is required for old suggestions;
        unscoped legacy values must first be explicitly assigned.
        """
        stamped = self.suggestion_language
        if any(_nfc(language) in candidate.language_states for candidate in self.candidates):
            return True
        return (
            stamped == _nfc(language)
            if stamped
            else any(_nfc(language) in candidate.language_states for candidate in self.candidates)
            or not any(c.legacy_unscoped_suggestion is not None for c in self.candidates)
        )

    def project_suggestions_for(self, language: str) -> CandidateDocument:
        """Switch display projection without deleting any other language channel."""
        candidates: list[TermCandidate] = []
        for candidate in self.candidates:
            if candidate.language_states:
                candidate = candidate.project_for(language)
            elif self.suggestion_language and self.suggestion_language != _nfc(language):
                candidate = replace(
                    candidate,
                    suggested_target="",
                    suggestion_evidence_count=0,
                    category_hint="",
                    ai_confidence="",
                    suggested_entity_id="",
                    suggested_reading="",
                    suggested_evidence_ids=(),
                )
            candidates.append(candidate)
        return replace(self, candidates=tuple(candidates), suggestion_language=_nfc(language))

    def without_suggestions(self) -> CandidateDocument:
        """Copy with machine suggestion channels cleared.

        人工草稿（含主动清空）、采用回执/意图与状态保持不变。
        """
        cleared: list[TermCandidate] = []
        for candidate in self.candidates:
            states = {
                language: replace(state, ai_original=None, local_suggestion=None)
                for language, state in candidate.language_states.items()
            }
            cleared.append(
                replace(
                    candidate,
                    suggested_target="",
                    suggestion_evidence_count=0,
                    category_hint="",
                    ai_confidence="",
                    suggested_entity_id="",
                    suggested_reading="",
                    suggested_evidence_ids=(),
                    language_states=states,
                )
            )
        return replace(
            self,
            suggestion_language="",
            candidates=tuple(cleared),
            document_revision=self.document_revision + 1,
        )

    def refresh_machine_channels(self, language: str) -> CandidateDocument:
        """Refresh local evidence only; paid AI, all drafts and receipts survive."""
        key = _nfc(language)
        refreshed: list[TermCandidate] = []
        for candidate in self.candidates:
            state = candidate.language_states.get(key)
            states = dict(candidate.language_states)
            if state is not None:
                states[key] = replace(state, local_suggestion=None)
            refreshed.append(
                replace(
                    candidate,
                    suggested_target=(
                        state.ai_original.target if state and state.ai_original else ""
                    ),
                    suggestion_evidence_count=0,
                    language_states=states,
                )
            )
        return replace(
            self, candidates=tuple(refreshed), document_revision=self.document_revision + 1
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
        return replace(
            self, candidates=tuple(updated), document_revision=self.document_revision + 1
        )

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

        def merged_states(
            stored: TermCandidate, new: TermCandidate
        ) -> Mapping[str, CandidateLanguageState]:
            states = dict(stored.language_states)
            for language, state in new.language_states.items():
                old = states.get(language, CandidateLanguageState())
                states[language] = replace(
                    old,
                    ai_original=state.ai_original or old.ai_original,
                    local_suggestion=state.local_suggestion or old.local_suggestion,
                )
            return states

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
                        language_states=merged_states(kept, candidate),
                        legacy_unscoped_suggestion=kept.legacy_unscoped_suggestion,
                    )
                )
                continue
            stored = stored_pending.pop(candidate.nfc_key, None)
            if stored is not None and (
                stored.suggested_target
                or stored.category_hint
                or stored.ai_confidence
                or stored.suggested_entity_id
                or stored.suggested_reading
                or stored.language_states
            ):
                merged.append(
                    replace(
                        candidate,
                        # 候选 id 稳定：同 NFC 原文重建时沿用旧 id 与人工状态。
                        id=stored.id,
                        suggested_target=(
                            stored.suggested_target or candidate.suggested_target
                            if carry_suggestions
                            else candidate.suggested_target
                        ),
                        suggestion_evidence_count=(
                            stored.suggestion_evidence_count or candidate.suggestion_evidence_count
                            if carry_suggestions
                            else candidate.suggestion_evidence_count
                        ),
                        category_hint=stored.category_hint if carry_suggestions else "",
                        ai_confidence=stored.ai_confidence if carry_suggestions else "",
                        suggested_entity_id=(
                            stored.suggested_entity_id if carry_suggestions else ""
                        ),
                        suggested_reading=(stored.suggested_reading if carry_suggestions else ""),
                        suggested_evidence_ids=(
                            stored.suggested_evidence_ids if carry_suggestions else ()
                        ),
                        language_states=merged_states(stored, candidate),
                        legacy_unscoped_suggestion=stored.legacy_unscoped_suggestion,
                    )
                )
                continue
            merged.append(candidate)
        # 人工候选（手动添加，扫描已不再召回）也必须保留（§6）。
        for kept in (*preserved.values(), *stored_pending.values()):
            if kept.status == CANDIDATE_STATUS_PENDING and not (
                kept.language_states or kept.legacy_unscoped_suggestion is not None
            ):
                continue
            kept = replace(kept, needs_reassociation=True)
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
            document_revision=max(self.document_revision, fresh.document_revision) + 1,
        )


__all__ = [
    "CANDIDATE_EXTRACTOR_VERSION",
    "CANDIDATE_SCHEMA_VERSION",
    "CANDIDATE_STATUS_CONFIRMED",
    "CANDIDATE_STATUS_IGNORED",
    "CANDIDATE_STATUS_PENDING",
    "DRAFT_ORIGIN_AI",
    "DRAFT_ORIGIN_LEGACY_UNKNOWN",
    "DRAFT_ORIGIN_USER",
    "MAX_SNIPPETS",
    "AdoptionReceipt",
    "CandidateDocument",
    "CandidateLanguageState",
    "SuggestionState",
    "TermCandidate",
    "TermOccurrence",
    "UnsupportedCandidateVersion",
]
