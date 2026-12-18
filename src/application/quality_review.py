"""UXF-008: deterministic post-translation quality inspection.

Q1 extends the existing detectors with structured evidence so the read-only
quality center can show details without parsing Chinese messages or using
absolute line numbers as persistent identity. Detector thresholds and the
legacy ``inspect_quality`` entry point stay compatible.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import Enum

from ..domain.glossary import GlossaryRule, normalize_target_language, select_glossary_rules
from ..domain.project import TranslationProject
from .glossary_matching import (
    GlossaryMatcher,
    PreparedTargetText,
    match_target,
    requires_segmentation,
)

# 与 TranslatorEngine 的行号协议对齐：模型常把 ``[LINE_001]`` 改写成
# ``[LINE-001]`` / ``[LINE 1]``，这些同样不得出现在终稿译文中。
_LINE_MARKER_RE = re.compile(
    r"[\[［【]\s*LINE\s*[_\-‐‑‒–—－:：.．\s]*\d+\s*[\]］】]",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")

DETECTOR_VERSION = "quality-detector-v1"
GLOSSARY_POLICY_VERSION = "target-policy-v3"


class QualityCheckCancelled(RuntimeError):
    """Raised when a local quality inspection is cancelled cooperatively."""


def normalize_line_text(text: str) -> str:
    """Shared whitespace/case normalization for repeat and unchanged checks."""
    return "".join(text.split()).casefold()


def number_tokens(text: str) -> list[str]:
    """Return numeric tokens in document order (dates/units stay human-reviewed)."""
    return [match.group(0) for match in _NUMBER_RE.finditer(text)]


def line_marker_tokens(text: str) -> list[str]:
    """Return internal line-marker fragments found in translated text."""
    return [match.group(0) for match in _LINE_MARKER_RE.finditer(text)]


def unchanged_similarity(source: str, target: str) -> tuple[bool, float]:
    """Return whether source/target look unchanged and the exact ratio."""
    normalized_source = normalize_line_text(source)
    normalized_target = normalize_line_text(target)
    if len(normalized_source) < 4:
        return False, 0.0
    ratio = SequenceMatcher(None, normalized_source, normalized_target).ratio()
    return ratio >= 0.92, ratio


def _quality_unchanged_similarity(source: str, target: str) -> tuple[bool, float]:
    """Fast quality-path variant that preserves the detector decision.

    ``quick_ratio`` is an upper bound. When it is below the threshold, the
    row cannot produce an unchanged finding, so the matching-block pass and
    its diagnostic ratio are unnecessary.
    """
    normalized_source = normalize_line_text(source)
    normalized_target = normalize_line_text(target)
    if len(normalized_source) < 4:
        return False, 0.0
    if normalized_source == normalized_target:
        return True, 1.0
    matcher = SequenceMatcher(None, normalized_source, normalized_target)
    if matcher.quick_ratio() < 0.92:
        return False, 0.0
    ratio = matcher.ratio()
    return ratio >= 0.92, ratio


def is_length_anomaly(source: str, target: str) -> bool:
    """Existing deterministic length threshold; does not infer missing text."""
    return len(source) >= 20 and (len(target) < len(source) * 0.15 or len(target) > len(source) * 6)


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_text_digest = text_digest


class QualitySeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class QualityIssueType(str, Enum):
    MISSING_TRANSLATION = "missing_translation"
    UNCHANGED_TRANSLATION = "unchanged_translation"
    INTERNAL_MARKER = "internal_marker"
    NUMBER_MISMATCH = "number_mismatch"
    LENGTH_ANOMALY = "length_anomaly"
    REPEATED_TRANSLATION = "repeated_translation"
    GLOSSARY_MISS = "glossary_miss"
    GLOSSARY_REVIEW = "glossary_review"


SEVERITY_ORDER: dict[QualitySeverity, int] = {
    QualitySeverity.ERROR: 0,
    QualitySeverity.WARNING: 1,
    QualitySeverity.INFO: 2,
}

ISSUE_TYPE_ORDER: dict[QualityIssueType, int] = {
    issue_type: index for index, issue_type in enumerate(QualityIssueType)
}


@dataclass(frozen=True)
class QualityIssue:
    issue_id: str
    issue_type: QualityIssueType
    severity: QualitySeverity
    line_index: int
    message: str
    evidence: Mapping[str, object] = field(default_factory=dict[str, object])


@dataclass(frozen=True)
class QualityReport:
    total_lines: int
    checked_lines: int
    issues: tuple[QualityIssue, ...]

    @property
    def error_count(self) -> int:
        return sum(issue.severity is QualitySeverity.ERROR for issue in self.issues)

    @property
    def glossary_miss_lines(self) -> int:
        return len(
            {
                issue.line_index
                for issue in self.issues
                if issue.issue_type is QualityIssueType.GLOSSARY_MISS
            }
        )

    @property
    def glossary_review_lines(self) -> int:
        return len(
            {
                issue.line_index
                for issue in self.issues
                if issue.issue_type is QualityIssueType.GLOSSARY_REVIEW
            }
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "total_lines": self.total_lines,
            "checked_lines": self.checked_lines,
            "error_count": self.error_count,
            "glossary_miss_lines": self.glossary_miss_lines,
            "glossary_review_lines": self.glossary_review_lines,
            "issues": [
                {
                    "issue_id": issue.issue_id,
                    "issue_type": issue.issue_type.value,
                    "severity": issue.severity.value,
                    "line_index": issue.line_index,
                    "message": issue.message,
                }
                for issue in self.issues
            ],
        }


@dataclass(frozen=True)
class QualityCheckRow:
    """Immutable row view consumed by the deterministic local detectors."""

    line_index: int
    source: str
    target: str = ""
    row_id: str = ""
    chapter_id: str = ""
    language: str = ""
    language_known: bool = True


def _rules_by_source(
    language: str, entries: Iterable[GlossaryRule | tuple[str, str]]
) -> dict[str, list[GlossaryRule]]:
    rules: dict[str, list[GlossaryRule]] = {}
    converted: list[GlossaryRule] = []
    for entry in entries:
        rule = (
            entry
            if isinstance(entry, GlossaryRule)
            else GlossaryRule(*entry, target_language=language)
        )
        converted.append(rule)
    for rule in select_glossary_rules(converted, language):
        if not rule.source or not rule.target:
            continue
        targets = rules.setdefault(rule.source, [])
        if rule not in targets:
            targets.append(rule)
    return rules


def _check_cancelled(cancelled: Callable[[], bool] | None) -> None:
    if cancelled is not None and cancelled():
        raise QualityCheckCancelled("quality check cancelled")


def inspect_quality_rows(
    rows: Iterable[QualityCheckRow],
    *,
    default_language: str,
    rules_by_language: Mapping[str, Iterable[GlossaryRule]] | None = None,
    glossary_terms: Iterable[GlossaryRule | tuple[str, str]] = (),
    ignored_issue_ids: Iterable[str] = (),
    cancelled: Callable[[], bool] | None = None,
) -> tuple[QualityIssue, ...]:
    """Run the eight deterministic checks with structured evidence.

    ``rules_by_language`` maps normalized target languages to the effective
    rules for that language. ``glossary_terms`` keeps the legacy single-language
    entry path and is applied to ``default_language``.
    """
    ignored = set(ignored_issue_ids)
    default_lang = normalize_target_language(default_language)
    prepared: dict[str, tuple[GlossaryMatcher, dict[str, list[GlossaryRule]]]] = {}

    def matcher_for(language: str) -> tuple[GlossaryMatcher, dict[str, list[GlossaryRule]]] | None:
        key = normalize_target_language(language) or default_lang
        cached = prepared.get(key)
        if cached is not None:
            return cached if cached[1] else None
        entries: list[GlossaryRule | tuple[str, str]] = []
        if rules_by_language is not None:
            for raw_language, rules in rules_by_language.items():
                if normalize_target_language(raw_language) == key:
                    entries.extend(rules)
        if normalize_target_language(key) == default_lang:
            entries.extend(glossary_terms)
        rules_map = _rules_by_source(key, entries)
        matcher = GlossaryMatcher(rules_map)
        prepared[key] = (matcher, rules_map)
        return (matcher, rules_map) if rules_map else None

    issues: list[QualityIssue] = []
    targets_seen: dict[str, QualityCheckRow] = {}

    def add(
        issue_type: QualityIssueType,
        severity: QualitySeverity,
        row: QualityCheckRow,
        language: str,
        language_known: bool,
        message: str,
        *,
        rule: GlossaryRule | None = None,
        extra_evidence: Mapping[str, object] | None = None,
    ) -> None:
        issue_id = f"{issue_type.value}:{row.line_index}"
        evidence: dict[str, object] = {
            "detector_version": DETECTOR_VERSION,
            "language": language,
            "language_known": bool(language_known),
            "source": row.source,
            "target": row.target,
            "source_digest": _text_digest(row.source),
            "target_digest": _text_digest(row.target),
        }
        if extra_evidence:
            evidence.update(extra_evidence)
        if rule is not None:
            evidence.update(
                {
                    "policy_version": GLOSSARY_POLICY_VERSION,
                    "source_term": rule.source,
                    "expected_target": rule.target,
                    "expected_variants": list(rule.target_variants),
                    "match_mode": rule.target_match_mode.value,
                    "rule_language": rule.target_language,
                    "target_language": language,
                    "rule_id": (
                        f"{rule.source}\x1f{rule.target_language}\x1f{rule.target}"
                        f"\x1f{rule.target_match_mode.value}"
                    ),
                }
            )
            # Old type:index glossary ignores must not hide changed rules.
            ignored_evidence = json.dumps(
                [
                    GLOSSARY_POLICY_VERSION,
                    rule.source,
                    rule.target,
                    rule.target_language,
                    language,
                    rule.target_match_mode.value,
                    rule.target_variants,
                    row.source,
                    row.target,
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            issue_id += ":" + hashlib.sha256(ignored_evidence.encode("utf-8")).hexdigest()[:20]
        if issue_id not in ignored:
            issues.append(
                QualityIssue(issue_id, issue_type, severity, row.line_index, message, evidence)
            )

    for row in rows:
        _check_cancelled(cancelled)
        source, target = row.source, row.target
        if not source or not source.strip():
            continue
        language = normalize_target_language(row.language) or default_lang
        language_known = bool(row.language.strip()) and row.language_known
        if not target or not target.strip():
            add(
                QualityIssueType.MISSING_TRANSLATION,
                QualitySeverity.ERROR,
                row,
                language,
                language_known,
                "原文非空但译文为空。",
            )
            continue

        unchanged, similarity = _quality_unchanged_similarity(source, target)
        if unchanged:
            add(
                QualityIssueType.UNCHANGED_TRANSLATION,
                QualitySeverity.WARNING,
                row,
                language,
                language_known,
                "译文与原文高度相似，可能未翻译。",
                extra_evidence={"similarity": round(similarity, 4)},
            )
        markers = line_marker_tokens(target)
        if markers:
            add(
                QualityIssueType.INTERNAL_MARKER,
                QualitySeverity.ERROR,
                row,
                language,
                language_known,
                "译文残留内部行号标记。",
                extra_evidence={"markers": markers},
            )
        source_numbers = number_tokens(source)
        target_numbers = number_tokens(target)
        if sorted(source_numbers) != sorted(target_numbers):
            source_counts = Counter(source_numbers)
            target_counts = Counter(target_numbers)
            add(
                QualityIssueType.NUMBER_MISMATCH,
                QualitySeverity.WARNING,
                row,
                language,
                language_known,
                "原文和译文中的数字不一致。",
                extra_evidence={
                    "source_numbers": source_numbers,
                    "target_numbers": target_numbers,
                    "missing": sorted((source_counts - target_counts).elements()),
                    "added": sorted((target_counts - source_counts).elements()),
                    "repeated_source": {
                        value: count for value, count in sorted(source_counts.items()) if count > 1
                    },
                    "repeated_target": {
                        value: count for value, count in sorted(target_counts.items()) if count > 1
                    },
                },
            )
        if is_length_anomaly(source, target):
            add(
                QualityIssueType.LENGTH_ANOMALY,
                QualitySeverity.WARNING,
                row,
                language,
                language_known,
                "译文长度与原文差异异常。",
                extra_evidence={
                    "source_length": len(source),
                    "target_length": len(target),
                    "ratio": round(len(target) / len(source), 4),
                },
            )
        normalized_target = normalize_line_text(target)
        first_row = targets_seen.get(normalized_target)
        if first_row is not None and len(normalized_target) >= 8:
            add(
                QualityIssueType.REPEATED_TRANSLATION,
                QualitySeverity.WARNING,
                row,
                language,
                language_known,
                f"译文与第 {first_row.line_index + 1} 行重复。",
                extra_evidence={
                    "first_line_index": first_row.line_index,
                    "first_line_number": first_row.line_index + 1,
                    "first_row_id": first_row.row_id,
                    "first_source": first_row.source,
                    "first_target": first_row.target,
                    "normalized_target_digest": _text_digest(normalized_target),
                },
            )
        else:
            targets_seen[normalized_target] = row
        matched = matcher_for(language)
        if matched is None:
            continue
        matcher, rules = matched
        prepared_target: PreparedTargetText | None = None
        for source_term in matcher.find(source, cancelled=cancelled):
            if prepared_target is None:
                prepared_target = PreparedTargetText(target)
            for rule in rules[source_term]:
                result = match_target(
                    prepared_target,
                    rule.target,
                    target_language=language,
                    mode=rule.target_match_mode,
                    variants=rule.target_variants,
                )
                if not result.confirmed:
                    uncertain = result.needs_review or requires_segmentation(source_term)
                    add(
                        QualityIssueType.GLOSSARY_REVIEW
                        if uncertain
                        else QualityIssueType.GLOSSARY_MISS,
                        QualitySeverity.INFO if uncertain else QualitySeverity.WARNING,
                        row,
                        language,
                        language_known,
                        (
                            f"术语“{source_term}”的译法“{rule.target}”需人工确认词形或分词。"
                            if uncertain
                            else f"术语“{source_term}”未使用指定译法“{rule.target}”。"
                        ),
                        rule=rule,
                        extra_evidence={"needs_review": uncertain},
                    )

    return tuple(issues)


def inspect_quality(
    project: TranslationProject,
    *,
    glossary_terms: Iterable[GlossaryRule | tuple[str, str]] = (),
    ignored_issue_ids: Iterable[str] = (),
    target_language: str | None = None,
) -> QualityReport:
    """Check deterministic line-level quality signals without calling an LLM."""
    language = normalize_target_language(
        project.model_snapshot.target_language if target_language is None else target_language
    )
    rows = tuple(
        QualityCheckRow(
            line_index=index,
            source=source,
            target=project.translated_lines[index] if index < len(project.translated_lines) else "",
            language=language,
            language_known=True,
        )
        for index, source in enumerate(project.original_lines)
    )
    issues = inspect_quality_rows(
        rows,
        default_language=language,
        glossary_terms=glossary_terms,
        ignored_issue_ids=ignored_issue_ids,
    )
    return QualityReport(
        total_lines=len(project.original_lines),
        checked_lines=sum(1 for line in project.original_lines if line and line.strip()),
        issues=issues,
    )
