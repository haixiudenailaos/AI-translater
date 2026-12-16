"""Q1/Q2 quality center application layer (read-only report first).

The session is pure local code: it never calls a translation provider, never
writes book content, and keeps structured evidence for every finding. UI
windows only render already computed value objects.
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, Protocol

from ..domain.glossary import GlossaryRule, normalize_target_language
from ..utils.token_estimator import estimate_tokens
from .glossary_matching import GlossaryMatcher
from .quality_review import (
    DETECTOR_VERSION,
    ISSUE_TYPE_ORDER,
    SEVERITY_ORDER,
    QualityCheckCancelled,
    QualityCheckRow,
    QualityIssue,
    QualityIssueType,
    QualitySeverity,
    inspect_quality_rows,
    normalize_line_text,
    text_digest,
)
from .translation_prompt import translation_system_prompt

EVIDENCE_HASH_VERSION = "quality-evidence-v1"
SNAPSHOT_SCHEMA_VERSION = 1
REPORT_VERSION = 1

DISPOSITION_OPEN = "open"
DISPOSITION_IGNORED = "ignored"
DISPOSITION_ACKNOWLEDGED = "acknowledged"
VALID_DISPOSITIONS = frozenset({DISPOSITION_OPEN, DISPOSITION_IGNORED, DISPOSITION_ACKNOWLEDGED})

_RULE_EVIDENCE_KEYS = frozenset(
    {
        "policy_version",
        "source_term",
        "expected_target",
        "expected_variants",
        "match_mode",
        "rule_language",
        "target_language",
        "rule_id",
        "needs_review",
    }
)

_LANGUAGE_DISPLAY = {
    "zh": "中文",
    "zh-hans": "简体中文",
    "zh-hant": "繁体中文",
    "en": "英语",
    "ja": "日语",
    "ko": "韩语",
    "fr": "法语",
    "de": "德语",
    "es": "西班牙语",
    "it": "意大利语",
    "pt": "葡萄牙语",
    "ru": "俄语",
    "fi": "芬兰语",
    "tr": "土耳其语",
    "ar": "阿拉伯语",
    "hi": "印地语",
    "th": "泰语",
    "my": "缅甸语",
    "km": "高棉语",
    "lo": "老挝语",
}


def language_display(language: str, *, known: bool = True) -> str:
    """Human-readable language label; unknown rows stay explicitly unconfirmed."""
    if not known or not language.strip():
        return "语言待确认"
    normalized = normalize_target_language(language)
    return _LANGUAGE_DISPLAY.get(normalized, language.strip())


def _rule_identity_payload(rule: GlossaryRule) -> list[object]:
    return [
        str(rule.source),
        str(rule.target),
        normalize_target_language(rule.target_language),
        rule.target_match_mode.value,
        sorted(str(variant) for variant in rule.target_variants),
    ]


def rules_digest_for(
    rules_by_language: Sequence[tuple[str, Sequence[GlossaryRule]]],
) -> str:
    """Deterministic digest of effective execution rules; order independent."""
    grouped: dict[str, set[str]] = {}
    for language, rules in rules_by_language:
        key = normalize_target_language(language)
        bucket = grouped.setdefault(key, set())
        for rule in rules:
            bucket.add(
                json.dumps(
                    _rule_identity_payload(rule),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
    payload = {
        "schema": "quality-rules-v1",
        "languages": {language: sorted(grouped[language]) for language in sorted(grouped)},
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def compute_evidence_hash(kind: QualityIssueType, evidence: Mapping[str, object]) -> str:
    payload = {
        "schema": EVIDENCE_HASH_VERSION,
        "kind": kind.value,
        "evidence": dict(evidence),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def finding_key(row_id: str, kind: QualityIssueType, evidence_hash: str) -> str:
    payload = [EVIDENCE_HASH_VERSION, row_id, kind.value, evidence_hash]
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:32]


class DispositionStoreError(RuntimeError):
    """Safe, user-visible persistence failure for review dispositions."""


class DispositionConflict(RuntimeError):
    """Conditional disposition update lost to another window/session."""

    def __init__(
        self,
        current: DispositionRecord | None,
        message: str = "处理状态已被其他窗口修改，已刷新对应项，请重试。",
    ) -> None:
        self.current = current
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class DispositionRecord:
    book_id: str
    row_id: str
    kind: str
    evidence_hash: str
    disposition: str
    revision: int
    updated_at: str


class DispositionStore(Protocol):
    def list_for_book(self, book_id: str) -> list[DispositionRecord]: ...

    def get(
        self, book_id: str, row_id: str, kind: str, evidence_hash: str
    ) -> DispositionRecord | None: ...

    def set(
        self,
        book_id: str,
        row_id: str,
        kind: str,
        evidence_hash: str,
        disposition: str,
        *,
        expected_revision: int | None = None,
        updated_at: str | None = None,
    ) -> DispositionRecord | None: ...


class MemoryDispositionStore:
    """Session-only dispositions (used when no persistent book identity exists)."""

    def __init__(self, *, clock: Callable[[], str] | None = None) -> None:
        self._clock = clock or _utc_now
        self._records: dict[tuple[str, str, str, str], DispositionRecord] = {}
        self._removed_revisions: dict[tuple[str, str, str, str], int] = {}
        self._lock = threading.Lock()

    def list_for_book(self, book_id: str) -> list[DispositionRecord]:
        with self._lock:
            return [record for key, record in sorted(self._records.items()) if key[0] == book_id]

    def get(
        self, book_id: str, row_id: str, kind: str, evidence_hash: str
    ) -> DispositionRecord | None:
        with self._lock:
            return self._records.get((book_id, row_id, kind, evidence_hash))

    def set(
        self,
        book_id: str,
        row_id: str,
        kind: str,
        evidence_hash: str,
        disposition: str,
        *,
        expected_revision: int | None = None,
        updated_at: str | None = None,
    ) -> DispositionRecord | None:
        if disposition not in VALID_DISPOSITIONS:
            raise ValueError(f"未知的处理状态：{disposition}")
        key = (book_id, row_id, kind, evidence_hash)
        with self._lock:
            current = self._records.get(key)
            current_revision = current.revision if current is not None else 0
            if expected_revision is not None and expected_revision != current_revision:
                raise DispositionConflict(current)
            if disposition == DISPOSITION_OPEN:
                if current is not None:
                    self._removed_revisions[key] = current.revision
                    del self._records[key]
                return None
            revision = max(current_revision, self._removed_revisions.get(key, 0)) + 1
            record = DispositionRecord(
                book_id=book_id,
                row_id=row_id,
                kind=kind,
                evidence_hash=evidence_hash,
                disposition=disposition,
                revision=revision,
                updated_at=updated_at or self._clock(),
            )
            self._records[key] = record
            self._removed_revisions.pop(key, None)
            return record


class ReviewRow(NamedTuple):
    """Immutable row captured on the Tk main thread before background checks."""

    row_id: str
    line_index: int
    chapter_id: str
    source: str
    target: str
    language: str = ""
    manually_edited: bool = False
    edit_revision: int = 0
    metadata_revision: int = 0

    @property
    def language_known(self) -> bool:
        return bool(self.language.strip())


@dataclass(frozen=True, slots=True)
class ReviewSnapshot:
    book_id: str
    session_id: str
    document_version: int
    language: str
    rows: tuple[ReviewRow, ...]
    rules_by_language: tuple[tuple[str, tuple[GlossaryRule, ...]], ...] = ()
    rules_digest: str = ""
    schema_version: int = SNAPSHOT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        grouped: dict[str, list[GlossaryRule]] = {}
        for language, rules in self.rules_by_language:
            key = normalize_target_language(language)
            grouped.setdefault(key, []).extend(rules)
        normalized = tuple((language, tuple(grouped[language])) for language in sorted(grouped))
        object.__setattr__(self, "rows", tuple(self.rows))
        object.__setattr__(self, "rules_by_language", normalized)
        object.__setattr__(self, "rules_digest", rules_digest_for(normalized))

    @property
    def default_language(self) -> str:
        return normalize_target_language(self.language)

    def rules_for(self, language: str) -> tuple[GlossaryRule, ...]:
        key = normalize_target_language(language) or self.default_language
        for candidate, rules in self.rules_by_language:
            if candidate == key:
                return rules
        return ()

    @property
    def identity(self) -> tuple[str, str, int, str, str]:
        return (
            self.book_id,
            self.session_id,
            self.document_version,
            self.default_language,
            self.rules_digest,
        )


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    key: str
    row_id: str
    line_index: int
    chapter_id: str
    severity: QualitySeverity
    kind: QualityIssueType
    message: str
    evidence: Mapping[str, object] = field(default_factory=dict[str, object])
    evidence_hash: str = ""
    state: str = DISPOSITION_OPEN
    disposition_revision: int = 0
    language: str = ""
    language_known: bool = True
    manually_edited: bool = False

    @property
    def reason_code(self) -> str:
        return self.kind.value

    @property
    def line_number(self) -> int:
        return self.line_index + 1

    @property
    def row_identity(self) -> str:
        return self.row_id or f"line-{self.line_index}"

    @property
    def language_label(self) -> str:
        return language_display(self.language, known=self.language_known)


@dataclass(frozen=True, slots=True)
class ReviewReport:
    generated_at: str
    book_id: str
    session_id: str
    document_version: int
    language: str
    rules_digest: str
    total_lines: int
    checked_lines: int
    findings: tuple[ReviewFinding, ...]
    report_version: int = REPORT_VERSION
    schema_version: int = SNAPSHOT_SCHEMA_VERSION

    # Summarize once when a worker creates or replaces the immutable report.
    # Focus changes, search and button state updates must not rescan the manuscript.
    error_count: int = field(init=False)
    warning_count: int = field(init=False)
    ignored_count: int = field(init=False)
    acknowledged_count: int = field(init=False)
    affected_rows: int = field(init=False)
    review_rows: int = field(init=False)

    def __post_init__(self) -> None:
        errors = warnings = ignored = acknowledged = 0
        affected: set[str] = set()
        reviews: set[str] = set()
        for finding in self.findings:
            if finding.state == DISPOSITION_IGNORED:
                ignored += 1
            elif finding.state == DISPOSITION_ACKNOWLEDGED:
                acknowledged += 1
            elif finding.state == DISPOSITION_OPEN:
                affected.add(finding.row_identity)
                if finding.severity is QualitySeverity.ERROR:
                    errors += 1
                elif finding.severity is QualitySeverity.WARNING:
                    warnings += 1
                else:
                    reviews.add(finding.row_identity)
        object.__setattr__(self, "error_count", errors)
        object.__setattr__(self, "warning_count", warnings)
        object.__setattr__(self, "ignored_count", ignored)
        object.__setattr__(self, "acknowledged_count", acknowledged)
        object.__setattr__(self, "affected_rows", len(affected))
        object.__setattr__(self, "review_rows", len(reviews))

    @property
    def active_findings(self) -> tuple[ReviewFinding, ...]:
        return tuple(finding for finding in self.findings if finding.state == DISPOSITION_OPEN)

    @property
    def issue_findings(self) -> tuple[ReviewFinding, ...]:
        return tuple(
            finding
            for finding in self.active_findings
            if finding.severity is not QualitySeverity.INFO
        )

    @property
    def review_findings(self) -> tuple[ReviewFinding, ...]:
        return tuple(
            finding for finding in self.active_findings if finding.severity is QualitySeverity.INFO
        )

    @property
    def issue_count(self) -> int:
        return self.error_count + self.warning_count

    @property
    def review_count(self) -> int:
        return len(self.findings) - self.ignored_count - self.acknowledged_count - self.issue_count

    @property
    def highlight_row_ids(self) -> frozenset[str]:
        return frozenset(finding.row_identity for finding in self.issue_findings)

    @property
    def identity(self) -> tuple[str, str, int, str, str]:
        return (
            self.book_id,
            self.session_id,
            self.document_version,
            normalize_target_language(self.language),
            self.rules_digest,
        )

    def stats_dict(self) -> dict[str, int]:
        return {
            "total_lines": self.total_lines,
            "checked_lines": self.checked_lines,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "issue_count": self.issue_count,
            "review_count": self.review_count,
            "affected_rows": self.affected_rows,
            "review_rows": self.review_rows,
            "ignored_count": self.ignored_count,
            "acknowledged_count": self.acknowledged_count,
        }

    def to_export_dict(
        self, *, include_content: bool = False, include_rules: bool = False
    ) -> dict[str, object]:
        """Export payload: metadata only unless the caller explicitly opts in."""
        findings: list[dict[str, object]] = []
        for finding in self.findings:
            item: dict[str, object] = {
                "line_number": finding.line_number,
                "severity": finding.severity.value,
                "type": finding.kind.value,
                "reason_code": finding.reason_code,
                "disposition": finding.state,
            }
            if include_content:
                item.update(
                    {
                        "row_id": finding.row_id,
                        "chapter_id": finding.chapter_id,
                        "language": finding.language,
                        "language_known": finding.language_known,
                        "manually_edited": finding.manually_edited,
                        "source": str(finding.evidence.get("source", "")),
                        "target": str(finding.evidence.get("target", "")),
                    }
                )
                # Glossary messages interpolate private rule values, even without evidence.
                if include_rules or "rule_id" not in finding.evidence:
                    item["message"] = finding.message
            if include_rules:
                item["evidence"] = {
                    key: value
                    for key, value in finding.evidence.items()
                    if include_content or key in _RULE_EVIDENCE_KEYS
                }
            findings.append(item)
        return {
            "report_version": self.report_version,
            "schema_version": self.schema_version,
            "generated_at": self.generated_at,
            "language": self.language,
            "stats": self.stats_dict(),
            "findings": findings,
        }


@dataclass(frozen=True, slots=True)
class QualityCheckOutcome:
    """Result delivered from a background check worker."""

    generation: int
    snapshot: ReviewSnapshot | None = None
    report: ReviewReport | None = None
    cancelled: bool = False
    error_message: str = ""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class QualitySession:
    """Pure local inspection service used by the quality center."""

    def __init__(
        self,
        *,
        clock: Callable[[], str] | None = None,
        store: DispositionStore | None = None,
    ) -> None:
        self._clock = clock or _utc_now
        self._store: DispositionStore = (
            store if store is not None else MemoryDispositionStore(clock=self._clock)
        )
        self._last_snapshot: ReviewSnapshot | None = None
        self._last_report: ReviewReport | None = None

    @property
    def report(self) -> ReviewReport | None:
        return self._last_report

    @property
    def last_snapshot(self) -> ReviewSnapshot | None:
        return self._last_snapshot

    @property
    def store(self) -> DispositionStore:
        return self._store

    @staticmethod
    def _check_row(row: ReviewRow) -> QualityCheckRow:
        return QualityCheckRow(
            line_index=row.line_index,
            source=row.source,
            target=row.target,
            row_id=row.row_id,
            chapter_id=row.chapter_id,
            language=row.language,
            language_known=row.language_known,
        )

    @staticmethod
    def _finding_from_issue(row: ReviewRow, issue: QualityIssue) -> ReviewFinding:
        evidence = dict(issue.evidence)
        evidence_hash = compute_evidence_hash(issue.issue_type, evidence)
        key = finding_key(row.row_id, issue.issue_type, evidence_hash)
        return ReviewFinding(
            key=key,
            row_id=row.row_id,
            line_index=row.line_index,
            chapter_id=row.chapter_id,
            severity=issue.severity,
            kind=issue.issue_type,
            message=issue.message,
            evidence=evidence,
            evidence_hash=evidence_hash,
            state=DISPOSITION_OPEN,
            language=str(evidence.get("language", "")),
            language_known=bool(evidence.get("language_known", True)),
            manually_edited=row.manually_edited,
        )

    def _findings_from_issues(
        self,
        rows_by_index: Mapping[int, ReviewRow],
        issues: Iterable[QualityIssue],
        cancelled: Callable[[], bool] | None = None,
    ) -> list[ReviewFinding]:
        findings: list[ReviewFinding] = []
        seen_keys: set[str] = set()
        for issue in issues:
            _check_cancelled(cancelled)
            row = rows_by_index.get(issue.line_index)
            if row is None:
                continue
            finding = self._finding_from_issue(row, issue)
            if finding.key in seen_keys:
                continue
            seen_keys.add(finding.key)
            findings.append(finding)
        return findings

    @staticmethod
    def _sort_findings(findings: Iterable[ReviewFinding]) -> list[ReviewFinding]:
        return sorted(
            findings,
            key=lambda finding: (
                SEVERITY_ORDER[finding.severity],
                finding.line_index,
                ISSUE_TYPE_ORDER[finding.kind],
                finding.key,
            ),
        )

    def _make_report(
        self, snapshot: ReviewSnapshot, findings: Iterable[ReviewFinding]
    ) -> ReviewReport:
        sorted_findings = self._sort_findings(findings)
        return ReviewReport(
            generated_at=self._clock(),
            book_id=snapshot.book_id,
            session_id=snapshot.session_id,
            document_version=snapshot.document_version,
            language=snapshot.language,
            rules_digest=snapshot.rules_digest,
            total_lines=len(snapshot.rows),
            checked_lines=sum(1 for row in snapshot.rows if row.source and row.source.strip()),
            findings=tuple(sorted_findings),
        )

    def _apply_dispositions_to_report(
        self, snapshot: ReviewSnapshot, report: ReviewReport
    ) -> ReviewReport:
        records = self._store.list_for_book(snapshot.book_id)
        if not records and not report.ignored_count and not report.acknowledged_count:
            return report
        by_key = {(record.row_id, record.kind, record.evidence_hash): record for record in records}
        updated: list[ReviewFinding] = []
        for finding in report.findings:
            record = by_key.get((finding.row_id, finding.kind.value, finding.evidence_hash))
            state = record.disposition if record is not None else DISPOSITION_OPEN
            revision = record.revision if record is not None else 0
            if finding.state != state or finding.disposition_revision != revision:
                finding = replace(finding, state=state, disposition_revision=revision)
            updated.append(finding)
        return replace(report, findings=tuple(updated))

    def inspect(
        self,
        snapshot: ReviewSnapshot,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ReviewReport:
        check_rows = (self._check_row(row) for row in snapshot.rows)
        rules_map = dict(snapshot.rules_by_language)
        issues = inspect_quality_rows(
            check_rows,
            default_language=snapshot.language,
            rules_by_language=rules_map,
            cancelled=cancelled,
        )
        rows_by_index = {row.line_index: row for row in snapshot.rows}
        findings = self._findings_from_issues(rows_by_index, issues, cancelled)
        report = self._apply_dispositions_to_report(snapshot, self._make_report(snapshot, findings))
        self._last_snapshot = snapshot
        self._last_report = report
        return report

    def _can_incremental(
        self,
        previous: ReviewReport,
        before: ReviewSnapshot | None,
        snapshot: ReviewSnapshot,
    ) -> bool:
        if before is None or previous.identity != before.identity:
            return False
        if previous.book_id != snapshot.book_id or previous.session_id != snapshot.session_id:
            return False
        if normalize_target_language(previous.language) != normalize_target_language(
            snapshot.language
        ):
            return False
        if snapshot.document_version < previous.document_version:
            return False
        if len(before.rows) != len(snapshot.rows):
            return False
        before_by_id = {row.row_id: row for row in before.rows}
        for row in snapshot.rows:
            old = before_by_id.get(row.row_id)
            if old is None or old.line_index != row.line_index:
                return False
        return True

    @staticmethod
    def _collect_changed_row_ids(
        before: ReviewSnapshot,
        snapshot: ReviewSnapshot,
        changed_row_ids: Iterable[str],
    ) -> set[str]:
        before_by_id = {row.row_id: row for row in before.rows}
        new_ids = {row.row_id for row in snapshot.rows}
        changed = {row_id for row_id in changed_row_ids if row_id in new_ids}
        for row in snapshot.rows:
            old = before_by_id.get(row.row_id)
            if old is None:
                continue
            if (
                row.source != old.source
                or row.target != old.target
                or normalize_target_language(row.language)
                != normalize_target_language(old.language)
                or row.edit_revision != old.edit_revision
                or row.metadata_revision != old.metadata_revision
                or row.chapter_id != old.chapter_id
                or row.manually_edited != old.manually_edited
            ):
                changed.add(row.row_id)
        return changed

    @staticmethod
    def _rule_identity_map(rules: Sequence[GlossaryRule]) -> dict[str, set[tuple[object, ...]]]:
        result: dict[str, set[tuple[object, ...]]] = {}
        for rule in rules:
            identity: tuple[object, ...] = (
                str(rule.source),
                str(rule.target),
                normalize_target_language(rule.target_language),
                rule.target_match_mode.value,
                tuple(sorted(str(variant) for variant in rule.target_variants)),
            )
            result.setdefault(str(rule.source), set()).add(identity)
        return result

    def _rule_change_rows(
        self,
        before: ReviewSnapshot,
        snapshot: ReviewSnapshot,
        previous: ReviewReport,
        cancelled: Callable[[], bool] | None,
    ) -> set[str] | None:
        old_rules = {
            normalize_target_language(language): self._rule_identity_map(rules)
            for language, rules in before.rules_by_language
        }
        new_rules = {
            normalize_target_language(language): self._rule_identity_map(rules)
            for language, rules in snapshot.rules_by_language
        }
        changed_by_language: dict[str, set[str]] = {}
        for language in sorted(set(old_rules) | set(new_rules)):
            old = old_rules.get(language, {})
            new = new_rules.get(language, {})
            diff = {source for source in set(old) | set(new) if old.get(source) != new.get(source)}
            if diff:
                changed_by_language[language] = diff
        if not changed_by_language:
            return None
        matchers = {
            language: GlossaryMatcher(sources) for language, sources in changed_by_language.items()
        }
        affected: set[str] = set()
        for row in snapshot.rows:
            _check_cancelled(cancelled)
            language = normalize_target_language(row.language) or snapshot.default_language
            matcher = matchers.get(language)
            if matcher is None:
                continue
            if list(matcher.find(row.source, cancelled=cancelled)):
                affected.add(row.row_id)
        for finding in previous.findings:
            if finding.kind not in {
                QualityIssueType.GLOSSARY_MISS,
                QualityIssueType.GLOSSARY_REVIEW,
            }:
                continue
            source_term = str(finding.evidence.get("source_term", ""))
            language = normalize_target_language(finding.language) or snapshot.default_language
            if source_term in changed_by_language.get(language, set()):
                affected.add(finding.row_id)
        return affected

    @staticmethod
    def _repeated_finding(
        row: ReviewRow, first: ReviewRow, snapshot: ReviewSnapshot
    ) -> ReviewFinding:
        language = normalize_target_language(row.language) or snapshot.default_language
        language_known = bool(row.language.strip()) and row.language_known
        normalized_target = normalize_line_text(row.target)
        evidence: dict[str, object] = {
            "detector_version": DETECTOR_VERSION,
            "language": language,
            "language_known": language_known,
            "source": row.source,
            "target": row.target,
            "source_digest": text_digest(row.source),
            "target_digest": text_digest(row.target),
            "first_line_index": first.line_index,
            "first_line_number": first.line_index + 1,
            "first_row_id": first.row_id,
            "first_source": first.source,
            "first_target": first.target,
            "normalized_target_digest": text_digest(normalized_target),
        }
        evidence_hash = compute_evidence_hash(QualityIssueType.REPEATED_TRANSLATION, evidence)
        key = finding_key(row.row_id, QualityIssueType.REPEATED_TRANSLATION, evidence_hash)
        return ReviewFinding(
            key=key,
            row_id=row.row_id,
            line_index=row.line_index,
            chapter_id=row.chapter_id,
            severity=QualitySeverity.WARNING,
            kind=QualityIssueType.REPEATED_TRANSLATION,
            message=f"译文与第 {first.line_index + 1} 行重复。",
            evidence=evidence,
            evidence_hash=evidence_hash,
            state=DISPOSITION_OPEN,
            language=language,
            language_known=language_known,
            manually_edited=row.manually_edited,
        )

    def refresh(
        self,
        previous: ReviewReport,
        snapshot: ReviewSnapshot,
        changed_row_ids: Iterable[str],
        *,
        cancelled: Callable[[], bool] | None = None,
        previous_snapshot: ReviewSnapshot | None = None,
    ) -> ReviewReport:
        """Incremental local recheck with a safe full fallback."""
        before = previous_snapshot if previous_snapshot is not None else self._last_snapshot
        if not self._can_incremental(previous, before, snapshot):
            return self.inspect(snapshot, cancelled=cancelled)
        assert before is not None
        changed = self._collect_changed_row_ids(before, snapshot, changed_row_ids)
        if previous.rules_digest != snapshot.rules_digest:
            affected_rule_rows = self._rule_change_rows(before, snapshot, previous, cancelled)
            if affected_rule_rows is None:
                return self.inspect(snapshot, cancelled=cancelled)
            changed |= affected_rule_rows
        if not changed:
            report = self._apply_dispositions_to_report(
                snapshot, self._make_report(snapshot, previous.findings)
            )
            self._last_snapshot = snapshot
            self._last_report = report
            return report

        before_rows_by_id = {row.row_id: row for row in before.rows}
        new_rows_by_id = {row.row_id: row for row in snapshot.rows}
        before_norms = {row.row_id: normalize_line_text(row.target) for row in before.rows}
        affected_norms: set[str] = set()
        for row_id in changed:
            old_row = before_rows_by_id.get(row_id)
            new_row = new_rows_by_id.get(row_id)
            if old_row is not None and old_row.source.strip() and old_row.target.strip():
                old_norm = before_norms.get(row_id, "")
                if len(old_norm) >= 8:
                    affected_norms.add(old_norm)
            if new_row is not None and new_row.source.strip() and new_row.target.strip():
                new_norm = normalize_line_text(new_row.target)
                if len(new_norm) >= 8:
                    affected_norms.add(new_norm)

        old_groups: dict[str, set[str]] = {}
        new_groups: dict[str, list[ReviewRow]] = {}
        if affected_norms:
            for row in before.rows:
                _check_cancelled(cancelled)
                if not row.source.strip() or not row.target.strip():
                    continue
                norm = before_norms.get(row.row_id, "")
                if len(norm) >= 8 and norm in affected_norms:
                    old_groups.setdefault(norm, set()).add(row.row_id)
            for row in snapshot.rows:
                _check_cancelled(cancelled)
                if not row.source.strip() or not row.target.strip():
                    continue
                norm = normalize_line_text(row.target)
                if len(norm) >= 8 and norm in affected_norms:
                    new_groups.setdefault(norm, []).append(row)

        affected_repeat_rows: set[str] = set()
        new_repeated: list[ReviewFinding] = []
        for norm in sorted(affected_norms):
            old_ids = old_groups.get(norm, set())
            new_group = new_groups.get(norm, [])
            new_ids = {row.row_id for row in new_group}
            affected_repeat_rows |= old_ids | new_ids
            if new_group:
                first = new_group[0]
                for row in new_group[1:]:
                    _check_cancelled(cancelled)
                    new_repeated.append(self._repeated_finding(row, first, snapshot))

        rules_map = dict(snapshot.rules_by_language)
        # Share one matcher per language across the whole edit batch. Repetition
        # is rebuilt above using both old and new groups, including unchanged rows.
        changed_rows = {row.line_index: row for row in snapshot.rows if row.row_id in changed}
        issues = inspect_quality_rows(
            (self._check_row(row) for row in changed_rows.values()),
            default_language=snapshot.language,
            rules_by_language=rules_map,
            cancelled=cancelled,
        )
        local_findings = self._findings_from_issues(
            changed_rows,
            (
                issue
                for issue in issues
                if issue.issue_type is not QualityIssueType.REPEATED_TRANSLATION
            ),
            cancelled,
        )

        findings: list[ReviewFinding] = []
        seen_keys: set[str] = set()
        for finding in previous.findings:
            if finding.row_id in changed:
                continue
            if (
                finding.kind is QualityIssueType.REPEATED_TRANSLATION
                and finding.row_id in affected_repeat_rows
            ):
                continue
            if finding.key in seen_keys:
                continue
            seen_keys.add(finding.key)
            findings.append(finding)
        for finding in (*local_findings, *new_repeated):
            if finding.key in seen_keys:
                continue
            seen_keys.add(finding.key)
            findings.append(finding)

        report = self._apply_dispositions_to_report(snapshot, self._make_report(snapshot, findings))
        self._last_snapshot = snapshot
        self._last_report = report
        return report

    def plan_retranslation(
        self, snapshot: ReviewSnapshot, selected_keys: Iterable[str]
    ) -> ReviewPlan:
        """Build a Q3 dispatch plan for user-selected findings.

        Rows are deduplicated across findings, grouped by normalized target
        language, and manual/empty/unknown-language/INFO/handled findings are
        skipped. Pure local planning: no provider call and no write.
        """
        keys = tuple(str(key) for key in selected_keys)
        if (
            self._last_snapshot is not None
            and self._last_report is not None
            and self._last_snapshot.identity == snapshot.identity
            and self._last_report.identity == snapshot.identity
        ):
            report = self._last_report
        else:
            report = self.inspect(snapshot)
        findings_by_key = {finding.key: finding for finding in report.findings}
        rows_by_id = {row.row_id: row for row in snapshot.rows}
        stale_keys: list[str] = []
        row_findings: dict[str, list[ReviewFinding]] = {}
        seen_keys: set[str] = set()
        for key in keys:
            if key in seen_keys:
                continue
            seen_keys.add(key)
            finding = findings_by_key.get(key)
            if finding is None:
                stale_keys.append(key)
                continue
            if finding.row_id not in rows_by_id:
                stale_keys.append(key)
                continue
            row_findings.setdefault(finding.row_id, []).append(finding)

        skipped_manual: list[RetranslationTarget] = []
        skipped_empty: list[RetranslationTarget] = []
        skipped_unknown: list[RetranslationTarget] = []
        skipped_info: list[RetranslationTarget] = []
        skipped_handled: list[RetranslationTarget] = []
        grouped: dict[str, list[RetranslationTarget]] = {}
        selected_row_ids: set[str] = set()

        def target_for(row: ReviewRow) -> RetranslationTarget:
            return RetranslationTarget(
                row_id=row.row_id,
                line_index=row.line_index,
                chapter_id=row.chapter_id,
                source=row.source,
                target=row.target,
                language=normalize_target_language(row.language),
                edit_revision=row.edit_revision,
                metadata_revision=row.metadata_revision,
            )

        for row_id in sorted(
            row_findings,
            key=lambda item: (
                rows_by_id[item].line_index,
                rows_by_id[item].row_id,
            ),
        ):
            row = rows_by_id[row_id]
            selected_row_ids.add(row_id)
            target = target_for(row)
            active = [f for f in row_findings[row_id] if f.state == DISPOSITION_OPEN]
            if not active:
                skipped_handled.append(target)
                continue
            if row.manually_edited:
                skipped_manual.append(target)
                continue
            if not row.source.strip():
                skipped_empty.append(target)
                continue
            language = normalize_target_language(row.language)
            if not row.language_known or not language:
                skipped_unknown.append(target)
                continue
            if not any(f.severity is not QualitySeverity.INFO for f in active):
                skipped_info.append(target)
                continue
            grouped.setdefault(language, []).append(target)

        groups: list[RetranslationGroup] = []
        estimated_input = 0
        estimated_output = 0
        for language in sorted(grouped):
            targets = tuple(
                sorted(grouped[language], key=lambda item: (item.line_index, item.row_id))
            )
            groups.append(RetranslationGroup(language=language, targets=targets))
            estimated_input += estimate_tokens(translation_system_prompt(language, "", ""))
            for position, target in enumerate(targets, start=1):
                marked = f"[LINE_{position:03d}]{target.source}\n"
                tokens = estimate_tokens(marked)
                estimated_input += tokens
                estimated_output += tokens

        effective_targets = tuple(target for group in groups for target in group.targets)
        digest_payload = {
            "schema": "quality-retranslation-plan-v1",
            "book_id": snapshot.book_id,
            "session_id": snapshot.session_id,
            "document_version": snapshot.document_version,
            "selected_keys": list(keys),
            "targets": [
                [
                    target.row_id,
                    target.language,
                    text_digest(target.source),
                    text_digest(target.target),
                    target.edit_revision,
                    target.metadata_revision,
                ]
                for target in effective_targets
            ],
        }
        plan_digest = hashlib.sha256(
            json.dumps(
                digest_payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
        ).hexdigest()
        return ReviewPlan(
            book_id=snapshot.book_id,
            session_id=snapshot.session_id,
            document_version=snapshot.document_version,
            selected_item_count=len(keys),
            selected_row_count=len(selected_row_ids),
            groups=tuple(groups),
            skipped_manual=tuple(skipped_manual),
            skipped_empty=tuple(skipped_empty),
            skipped_unknown_language=tuple(skipped_unknown),
            skipped_info=tuple(skipped_info),
            skipped_handled=tuple(skipped_handled),
            skipped_stale_keys=tuple(stale_keys),
            estimated_input_tokens=estimated_input,
            estimated_output_tokens=estimated_output,
            plan_digest=plan_digest,
        )

    def reload_dispositions(
        self,
        snapshot: ReviewSnapshot,
        report: ReviewReport,
    ) -> ReviewReport:
        updated = self._apply_dispositions_to_report(snapshot, report)
        self._last_snapshot = snapshot
        self._last_report = updated
        return updated

    def set_disposition(
        self,
        key: str,
        disposition: str,
        *,
        expected_revision: int | None = None,
        snapshot: ReviewSnapshot | None = None,
        report: ReviewReport | None = None,
    ) -> None:
        active_snapshot = snapshot if snapshot is not None else self._last_snapshot
        active_report = report if report is not None else self._last_report
        if active_snapshot is None or active_report is None:
            raise ValueError("尚未生成质检报告")
        if disposition not in VALID_DISPOSITIONS:
            raise ValueError(f"未知的处理状态：{disposition}")
        finding = next((item for item in active_report.findings if item.key == key), None)
        if finding is None:
            raise KeyError(key)
        revision = finding.disposition_revision if expected_revision is None else expected_revision
        self._store.set(
            active_snapshot.book_id,
            finding.row_id,
            finding.kind.value,
            finding.evidence_hash,
            disposition,
            expected_revision=revision,
            updated_at=self._clock(),
        )
        updated = self._apply_dispositions_to_report(active_snapshot, active_report)
        self._last_snapshot = active_snapshot
        self._last_report = updated


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise QualityCheckCancelled("quality check cancelled")


@dataclass(frozen=True, slots=True)
class RetranslationTarget:
    row_id: str
    line_index: int
    chapter_id: str
    source: str
    target: str
    language: str
    edit_revision: int = 0
    metadata_revision: int = 0


@dataclass(frozen=True, slots=True)
class RetranslationGroup:
    language: str
    targets: tuple[RetranslationTarget, ...]


@dataclass(frozen=True, slots=True)
class ReviewPlan:
    book_id: str
    session_id: str
    document_version: int
    selected_item_count: int
    selected_row_count: int
    groups: tuple[RetranslationGroup, ...]
    skipped_manual: tuple[RetranslationTarget, ...] = ()
    skipped_empty: tuple[RetranslationTarget, ...] = ()
    skipped_unknown_language: tuple[RetranslationTarget, ...] = ()
    skipped_info: tuple[RetranslationTarget, ...] = ()
    skipped_handled: tuple[RetranslationTarget, ...] = ()
    skipped_stale_keys: tuple[str, ...] = ()
    estimated_input_tokens: int = 0
    estimated_output_tokens: int = 0
    plan_digest: str = ""

    @property
    def effective_targets(self) -> tuple[RetranslationTarget, ...]:
        return tuple(target for group in self.groups for target in group.targets)

    @property
    def effective_rows(self) -> int:
        return len(self.effective_targets)

    @property
    def languages(self) -> tuple[str, ...]:
        return tuple(group.language for group in self.groups)

    @property
    def skipped_rows(self) -> int:
        return len(
            {
                target.row_id
                for category in (
                    self.skipped_manual,
                    self.skipped_empty,
                    self.skipped_unknown_language,
                    self.skipped_info,
                    self.skipped_handled,
                )
                for target in category
            }
        )


def retranslation_plan_text(plan: ReviewPlan) -> str:
    """Human-readable preview of a Q3 plan (no source text)."""
    group_text = (
        "、".join(
            f"{language_display(group.language, known=True)} {len(group.targets)} 行"
            for group in plan.groups
        )
        or "无"
    )
    lines = [
        f"定向重译预览：选中 {plan.selected_item_count} 项（{plan.selected_row_count} 行），"
        f"有效 {plan.effective_rows} 行；按语言串行：{group_text}",
        (
            "跳过："
            f"人工编辑 {len(plan.skipped_manual)} 行，"
            f"空原文 {len(plan.skipped_empty)} 行，"
            f"语言不明 {len(plan.skipped_unknown_language)} 行，"
            f"仅待复核/INFO {len(plan.skipped_info)} 行，"
            f"已忽略/已确认 {len(plan.skipped_handled)} 行，"
            f"已失效选中项 {len(plan.skipped_stale_keys)} 项"
        ),
        (
            f"预计输入 {plan.estimated_input_tokens} token，"
            f"输出 {plan.estimated_output_tokens} token（估算，不含重试与动态术语；非计费承诺）"
        ),
        "只发送确认过的有效行；生成成功不代表问题已解决，完成后将逐行重新检查。",
    ]
    return "\n".join(lines)


class QualityCheckRunner:
    """Threaded inspector with generation guard; no Tk dependency.

    Starting a new check invalidates older generations. ``take_latest`` only
    returns the outcome belonging to the newest generation, so background
    workers returning out of order cannot replace a newer report.
    """

    def __init__(self, *, session_factory: Callable[[], QualitySession] = QualitySession) -> None:
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self._generation = 0
        self._cancel_event: threading.Event | None = None
        self._queue: queue.SimpleQueue[QualityCheckOutcome] = queue.SimpleQueue()
        self._latest_finished = False

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def latest_pending(self) -> bool:
        with self._lock:
            return self._generation > 0 and not self._latest_finished

    def start(
        self,
        snapshot: ReviewSnapshot,
        *,
        previous: ReviewReport | None = None,
        previous_snapshot: ReviewSnapshot | None = None,
        changed_row_ids: Iterable[str] = (),
        session: QualitySession | None = None,
    ) -> int:
        with self._lock:
            previous_cancel = self._cancel_event
            self._generation += 1
            generation = self._generation
            cancel_event = threading.Event()
            self._cancel_event = cancel_event
            self._latest_finished = False
        if previous_cancel is not None:
            previous_cancel.set()
        check_session = session if session is not None else self._session_factory()
        changed_rows = tuple(changed_row_ids)

        def _worker() -> None:
            # CPU-bound detection and evidence hashing can otherwise starve Tk's
            # event loop on Windows. Yield only in the worker, never in pure checks.
            next_yield = time.monotonic() + 0.008

            def cancelled() -> bool:
                nonlocal next_yield
                if time.monotonic() >= next_yield:
                    time.sleep(0.0005)
                    next_yield = time.monotonic() + 0.008
                return cancel_event.is_set()

            try:
                if previous is not None:
                    report = check_session.refresh(
                        previous,
                        snapshot,
                        changed_rows,
                        cancelled=cancelled,
                        previous_snapshot=previous_snapshot,
                    )
                else:
                    report = check_session.inspect(snapshot, cancelled=cancelled)
            except QualityCheckCancelled:
                outcome = QualityCheckOutcome(
                    generation=generation, snapshot=snapshot, cancelled=True
                )
            except Exception as exc:  # noqa: BLE001 - surfaced as a safe UI message
                outcome = QualityCheckOutcome(
                    generation=generation,
                    snapshot=snapshot,
                    error_message=str(exc) or exc.__class__.__name__,
                )
            else:
                outcome = QualityCheckOutcome(
                    generation=generation, snapshot=snapshot, report=report
                )
            # A cancelled check must not keep a full manuscript alive until the
            # next check. Publish only while this generation can still be consumed.
            with self._lock:
                if generation == self._generation and not self._latest_finished:
                    self._queue.put(outcome)

        thread = threading.Thread(
            target=_worker,
            name=f"quality-check-{generation}",
            daemon=True,
        )
        thread.start()
        return generation

    def cancel(self) -> int:
        """Cancel the active check and return the invalidated generation."""
        with self._lock:
            self._cancel_event.set() if self._cancel_event is not None else None
            self._generation += 1
            generation = self._generation
            self._latest_finished = True
            self._drain()
        return generation

    def take_latest(self) -> QualityCheckOutcome | None:
        """Drain completed outcomes; return only the newest generation's result."""
        if self._latest_finished:
            # Discard stale results while no current check is pending.
            self._drain()
            return None
        result: QualityCheckOutcome | None = None
        while True:
            try:
                outcome = self._queue.get_nowait()
            except queue.Empty:
                break
            with self._lock:
                if outcome.generation != self._generation:
                    continue
                self._latest_finished = True
                result = outcome
        return result

    def _drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return


def build_review_snapshot(
    *,
    book_id: str,
    session_id: str,
    document_version: int,
    language: str,
    rows: Sequence[ReviewRow],
    rules_by_language: Sequence[tuple[str, Sequence[GlossaryRule]]] = (),
) -> ReviewSnapshot:
    return ReviewSnapshot(
        book_id=book_id,
        session_id=session_id,
        document_version=document_version,
        language=language,
        rows=tuple(rows),
        rules_by_language=tuple(
            (language_key, tuple(rules)) for language_key, rules in rules_by_language
        ),
    )


def write_report_file(
    report: ReviewReport,
    path: str | Path,
    *,
    include_content: bool = False,
    include_rules: bool = False,
) -> None:
    """Write the export report atomically (temporary file then replace)."""
    from ..infrastructure.atomic_file import write_json_atomic

    write_json_atomic(
        Path(path),
        report.to_export_dict(
            include_content=include_content,
            include_rules=include_rules,
        ),
    )
