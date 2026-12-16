"""UXF-007: translation preflight summaries without UI dependencies."""

import math
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterable

from ..config.translation_profile import DEFAULT_TRANSLATION_INPUT_TOKENS
from ..domain.project import TranslationProject
from ..domain.translation import TranslationOptions
from ..domain.translation_policy import ResolvedContextBudget
from ..utils.token_estimator import estimate_tokens
from .batch_planner import compute_protocol_overhead, plan_batches
from .context_budget import resolve_model_context_tokens, resolve_standard_budget
from .translation_prompt import hunyuan_user_prompt, translation_system_prompt


class PreflightSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


def _private_price_number(value: object) -> float | None:
    """Legacy preflight accepts numeric or string prices; invalid stays unknown."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


@dataclass(frozen=True)
class PreflightIssue:
    code: str
    severity: PreflightSeverity
    message: str
    line_indices: tuple[int, ...] = ()


@dataclass(frozen=True)
class PreflightReport:
    action: str
    file_name: str
    file_type: str
    target_language: str
    provider: str
    model_name: str
    total_lines: int
    translated_lines: int
    pending_lines: int
    manually_edited_lines: int
    estimated_input_tokens: int
    estimated_output_tokens: int
    estimated_cost: float | None
    glossary_terms: int
    image_count: int
    issues: tuple[PreflightIssue, ...]

    @property
    def can_start(self) -> bool:
        return not any(issue.severity is PreflightSeverity.ERROR for issue in self.issues)


def build_preflight_report(
    project: TranslationProject,
    options: TranslationOptions,
    *,
    action: str = "补译",
    provider: str = "",
    glossary_terms: Iterable[object] = (),
    image_count: int = 0,
    input_price_per_million: float | None = None,
    output_price_per_million: float | None = None,
    long_line_threshold: int = 2_000,
    selected_indices: Iterable[int] | None = None,
    budget: ResolvedContextBudget | None = None,
    base_prompt: str = "",
    is_hunyuan: bool = False,
) -> PreflightReport:
    """Summarize a proposed translation without exposing sensitive source text."""
    lines = project.original_lines
    if selected_indices is None:
        pending = project.get_pending_indices()
    else:
        # Explicit selections may include already translated or manually edited rows.
        pending = tuple(
            index
            for index in dict.fromkeys(selected_indices)
            if 0 <= index < len(lines) and lines[index].strip()
        )

    # Stable preview, before dynamic glossary injection, retries and cache lookups.
    budget = budget or resolve_standard_budget(
        configured_input_budget=DEFAULT_TRANSLATION_INPUT_TOKENS,
        model_context_tokens=resolve_model_context_tokens(None),
        max_batch_lines=options.batch_size,
    )
    protocol = compute_protocol_overhead(
        "" if is_hunyuan else translation_system_prompt(options.target_language, base_prompt, "")
    )
    batches = plan_batches(lines, pending, budget=budget, protocol=protocol)
    if is_hunyuan:
        input_tokens = output_tokens = 0
        for batch in batches:
            content = "\n".join(batch.source_lines)
            input_tokens += estimate_tokens(hunyuan_user_prompt(options.target_language, content))
            output_tokens += estimate_tokens(content)
    else:
        input_tokens = sum(batch.estimated_input_tokens for batch in batches)
        output_tokens = sum(batch.estimated_output_basis_tokens for batch in batches)
    estimated_cost = None
    input_price = _private_price_number(input_price_per_million)
    output_price = _private_price_number(output_price_per_million)
    if input_price is not None and output_price is not None:
        estimated_cost = (input_tokens * input_price + output_tokens * output_price) / 1_000_000

    issues: list[PreflightIssue] = []
    long_lines = tuple(
        index for index in pending if len(project.original_lines[index]) > long_line_threshold
    )
    if long_lines:
        issues.append(
            PreflightIssue(
                "long_source_lines",
                PreflightSeverity.WARNING,
                f"{len(long_lines)} 行超过 {long_line_threshold} 字符，可能需要拆分。",
                long_lines,
            )
        )
    if not pending:
        issues.append(
            PreflightIssue(
                "nothing_to_translate",
                PreflightSeverity.INFO,
                "没有待翻译内容。",
            )
        )
    if not options.model_name.strip():
        issues.append(
            PreflightIssue("missing_model", PreflightSeverity.ERROR, "尚未选择翻译模型。")
        )
    if not options.target_language.strip():
        issues.append(
            PreflightIssue("missing_target_language", PreflightSeverity.ERROR, "尚未选择目标语言。")
        )

    return PreflightReport(
        action=action,
        file_name=Path(project.source_path).name,
        file_type=project.file_type,
        target_language=options.target_language,
        provider=provider,
        model_name=options.model_name,
        total_lines=len(project.original_lines),
        translated_lines=project.translated_count,
        pending_lines=len(pending),
        manually_edited_lines=len(project.manually_edited_indices),
        estimated_input_tokens=input_tokens,
        estimated_output_tokens=output_tokens,
        estimated_cost=estimated_cost,
        glossary_terms=sum(1 for _ in glossary_terms),
        image_count=image_count,
        issues=tuple(issues),
    )
