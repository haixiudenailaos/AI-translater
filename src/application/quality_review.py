"""UXF-008: deterministic post-translation quality inspection."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from enum import Enum
from typing import Iterable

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


@dataclass(frozen=True)
class QualityIssue:
    issue_id: str
    issue_type: QualityIssueType
    severity: QualitySeverity
    line_index: int
    message: str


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
                    **asdict(issue),
                    "issue_type": issue.issue_type.value,
                    "severity": issue.severity.value,
                }
                for issue in self.issues
            ],
        }


def inspect_quality(
    project: TranslationProject,
    *,
    glossary_terms: Iterable[GlossaryRule | tuple[str, str]] = (),
    ignored_issue_ids: Iterable[str] = (),
    target_language: str | None = None,
) -> QualityReport:
    """Check deterministic line-level quality signals without calling an LLM."""
    ignored = set(ignored_issue_ids)
    language = normalize_target_language(
        project.model_snapshot.target_language if target_language is None else target_language
    )
    rules: dict[str, list[GlossaryRule]] = {}
    language_rules = (
        (
            entry
            if isinstance(entry, GlossaryRule)
            else GlossaryRule(*entry, target_language=language)
        )
        for entry in glossary_terms
    )
    for rule in select_glossary_rules(language_rules, language):
        if not rule.source or not rule.target:
            continue
        targets = rules.setdefault(rule.source, [])
        if rule not in targets:
            targets.append(rule)
    matcher = GlossaryMatcher(rules)
    issues: list[QualityIssue] = []
    targets_seen: dict[str, int] = {}

    def add(
        issue_type: QualityIssueType,
        severity: QualitySeverity,
        index: int,
        message: str,
        *,
        rule: GlossaryRule | None = None,
    ) -> None:
        issue_id = f"{issue_type.value}:{index}"
        if rule is not None:
            # Old type:index glossary ignores must not hide changed rules.
            evidence = json.dumps(
                [
                    "target-policy-v3",
                    rule.source,
                    rule.target,
                    rule.target_language,
                    language,
                    rule.target_match_mode.value,
                    rule.target_variants,
                    project.original_lines[index],
                    project.translated_lines[index],
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            issue_id += ":" + hashlib.sha256(evidence.encode("utf-8")).hexdigest()[:20]
        if issue_id not in ignored:
            issues.append(QualityIssue(issue_id, issue_type, severity, index, message))

    for index, source in enumerate(project.original_lines):
        if not source or not source.strip():
            continue
        target = project.translated_lines[index] if index < len(project.translated_lines) else ""
        if not target or not target.strip():
            add(
                QualityIssueType.MISSING_TRANSLATION,
                QualitySeverity.ERROR,
                index,
                "原文非空但译文为空。",
            )
            continue

        normalized_source = "".join(source.split()).casefold()
        normalized_target = "".join(target.split()).casefold()
        if (
            len(normalized_source) >= 4
            and SequenceMatcher(None, normalized_source, normalized_target).ratio() >= 0.92
        ):
            add(
                QualityIssueType.UNCHANGED_TRANSLATION,
                QualitySeverity.WARNING,
                index,
                "译文与原文高度相似，可能未翻译。",
            )
        if _LINE_MARKER_RE.search(target):
            add(
                QualityIssueType.INTERNAL_MARKER,
                QualitySeverity.ERROR,
                index,
                "译文残留内部行号标记。",
            )
        if sorted(_NUMBER_RE.findall(source)) != sorted(_NUMBER_RE.findall(target)):
            add(
                QualityIssueType.NUMBER_MISMATCH,
                QualitySeverity.WARNING,
                index,
                "原文和译文中的数字不一致。",
            )
        if len(source) >= 20 and (
            len(target) < len(source) * 0.15 or len(target) > len(source) * 6
        ):
            add(
                QualityIssueType.LENGTH_ANOMALY,
                QualitySeverity.WARNING,
                index,
                "译文长度与原文差异异常。",
            )
        previous_index = targets_seen.get(normalized_target)
        if previous_index is not None and len(normalized_target) >= 8:
            add(
                QualityIssueType.REPEATED_TRANSLATION,
                QualitySeverity.WARNING,
                index,
                f"译文与第 {previous_index + 1} 行重复。",
            )
        else:
            targets_seen[normalized_target] = index
        prepared_target: PreparedTargetText | None = None
        for source_term in matcher.find(source):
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
                        index,
                        (
                            f"术语“{source_term}”的译法“{rule.target}”需人工确认词形或分词。"
                            if uncertain
                            else f"术语“{source_term}”未使用指定译法“{rule.target}”。"
                        ),
                        rule=rule,
                    )

    return QualityReport(
        total_lines=len(project.original_lines),
        checked_lines=sum(1 for line in project.original_lines if line and line.strip()),
        issues=tuple(issues),
    )
