"""C1 read-only cost preview built on the shared batch planner."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from ..config.translation_profile import DEFAULT_TRANSLATION_INPUT_TOKENS
from ..domain.pricing import (
    PriceScheme,
    PricingError,
    calculate_cost,
    configured_price_scheme,
    format_cost,
)
from ..domain.project import TranslationProject
from ..domain.translation import TranslationOptions
from ..domain.translation_policy import ResolvedContextBudget
from ..utils.token_estimator import estimate_tokens
from .batch_planner import PlannedBatch, compute_protocol_overhead, plan_batches
from .context_budget import resolve_model_context_tokens, resolve_standard_budget
from .translation_prompt import hunyuan_user_prompt, translation_system_prompt


class CacheProbe(Protocol):
    def probe(self, text: str, context: Mapping[str, Any] | None = None) -> bool: ...


CacheProbeFn = Callable[[str, Mapping[str, Any]], bool]


@dataclass(frozen=True, slots=True)
class CostPreview:
    plan_digest: str
    action: str
    book_name: str
    target_language: str
    provider: str
    model_name: str
    price_id: str
    currency: str
    pending_lines: int
    estimated_requests: int
    estimated_input_tokens: int
    estimated_output_tokens: int
    billable_input_tokens: int
    billable_output_tokens: int
    confirmable_cache_hits: int
    estimated_cost: Decimal | None
    cost_low: Decimal | None
    cost_high: Decimal | None
    price_configured: bool
    price_note: str
    dynamic_glossary_included: bool
    uncovered_items: tuple[str, ...] = ()
    book_spent: Decimal | None = None
    book_spend_currency: str = ""

    @property
    def cache_discounted(self) -> bool:
        return self.confirmable_cache_hits > 0

    def to_dict(self) -> dict[str, object]:
        """Metadata-only summary; never includes source or target text."""
        return {
            "plan_digest": self.plan_digest,
            "action": self.action,
            "book_name": self.book_name,
            "target_language": self.target_language,
            "provider": self.provider,
            "model_name": self.model_name,
            "price_id": self.price_id,
            "currency": self.currency,
            "pending_lines": self.pending_lines,
            "estimated_requests": self.estimated_requests,
            "estimated_input_tokens": self.estimated_input_tokens,
            "estimated_output_tokens": self.estimated_output_tokens,
            "billable_input_tokens": self.billable_input_tokens,
            "billable_output_tokens": self.billable_output_tokens,
            "confirmable_cache_hits": self.confirmable_cache_hits,
            "estimated_cost": (
                format(self.estimated_cost, "f") if self.estimated_cost is not None else None
            ),
            "cost_low": format(self.cost_low, "f") if self.cost_low is not None else None,
            "cost_high": format(self.cost_high, "f") if self.cost_high is not None else None,
            "price_configured": self.price_configured,
            "price_note": self.price_note,
            "dynamic_glossary_included": self.dynamic_glossary_included,
            "uncovered_items": list(self.uncovered_items),
        }


def _cache_lookup(
    cache_probe: CacheProbe | CacheProbeFn | None, text: str, context: dict[str, Any]
) -> bool:
    if cache_probe is None:
        return False
    if callable(cache_probe):
        try:
            return bool(cache_probe(text, context))
        except Exception:  # noqa: BLE001 - preview never calls the network
            return False
    probe = getattr(cache_probe, "probe", None)
    if callable(probe):
        try:
            return bool(probe(text, context))
        except Exception:  # noqa: BLE001
            return False
    return False


def _batch_user_prompt(batch: PlannedBatch, target_language: str, *, is_hunyuan: bool) -> str:
    if is_hunyuan:
        return hunyuan_user_prompt(target_language, "\n".join(batch.source_lines))
    marked = [f"[LINE_{index:03d}]{line}" for index, line in enumerate(batch.source_lines, start=1)]
    return "\n".join(marked)


def _cache_context(
    *,
    api_config: Mapping[str, Any],
    options: TranslationOptions,
    prompt_schema_version: int,
    base_prompt: str,
    glossary_override: str | None = None,
) -> dict[str, Any]:
    prompt_version = hashlib.sha256(
        f"schema:{prompt_schema_version}\n{base_prompt}".encode()
    ).hexdigest()[:16]
    if glossary_override is not None:
        glossary_version = glossary_override
    else:
        glossary_version = hashlib.sha256(b"[]").hexdigest()
    return {
        "provider": str(api_config.get("provider", "")),
        "target_language": options.target_language,
        "model_name": options.model_name,
        "temperature": options.temperature,
        "prompt_version": prompt_version,
        "prompt_schema_version": prompt_schema_version,
        "glossary_version": glossary_version,
        "normalization_version": "line-marker-v3-validated",
        "endpoint": str(api_config.get("base_url", "")),
    }


def _selected_pending(
    project: TranslationProject, selected_indices: Sequence[int] | None
) -> tuple[int, ...]:
    lines = project.original_lines
    if selected_indices is None:
        return tuple(project.get_pending_indices())
    return tuple(
        index
        for index in dict.fromkeys(selected_indices)
        if 0 <= index < len(lines) and lines[index].strip()
    )


def _plan_digest(
    *,
    project: TranslationProject,
    pending: Sequence[int],
    options: TranslationOptions,
    action: str,
    provider: str,
    price_id: str,
    rules_digest: str,
) -> str:
    scope = hashlib.sha256(
        json.dumps(
            [
                [
                    index,
                    hashlib.sha256(project.original_lines[index].encode("utf-8")).hexdigest(),
                    hashlib.sha256(
                        (
                            project.translated_lines[index]
                            if index < len(project.translated_lines)
                            else ""
                        ).encode("utf-8")
                    ).hexdigest(),
                ]
                for index in pending
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    payload = {
        "schema": "cost-preview-plan-v1",
        "action": action,
        "project": project.project_id,
        "source_path_hash": hashlib.sha256(str(project.source_path).encode("utf-8")).hexdigest(),
        "provider": provider,
        "model": options.model_name,
        "target_language": options.target_language,
        "batch_size": options.batch_size,
        "temperature": options.temperature,
        "price_id": price_id,
        "rules_digest": rules_digest,
        "scope": scope,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_cost_preview(
    project: TranslationProject,
    options: TranslationOptions,
    *,
    action: str = "补译",
    provider: str = "",
    api_config: Mapping[str, Any] | None = None,
    app_config: Mapping[str, Any] | None = None,
    selected_indices: Sequence[int] | None = None,
    budget: ResolvedContextBudget | None = None,
    base_prompt: str = "",
    is_hunyuan: bool = False,
    glossary_snapshot: Any = None,
    glossary_terms_count: int = 0,
    cache_probe: CacheProbe | CacheProbeFn | None = None,
    price_scheme: PriceScheme | None = None,
    book_spent: Decimal | None = None,
    book_spend_currency: str = "",
) -> CostPreview:
    """Estimate requests/tokens/cost without network, disk writes or UI."""
    source_lines = project.original_lines
    pending = _selected_pending(project, selected_indices)
    config = dict(api_config or {})
    resolved_budget = budget or resolve_standard_budget(
        configured_input_budget=DEFAULT_TRANSLATION_INPUT_TOKENS,
        model_context_tokens=resolve_model_context_tokens(config),
        max_batch_lines=options.batch_size,
    )
    protocol = compute_protocol_overhead(
        "" if is_hunyuan else translation_system_prompt(options.target_language, base_prompt, "")
    )
    batches = plan_batches(source_lines, pending, budget=resolved_budget, protocol=protocol)
    prompt_schema_version = int((app_config or {}).get("prompt_schema_version", 1) or 1)

    uncovered: list[str] = []
    dynamic_included = False
    if is_hunyuan:
        dynamic_included = True  # protocol has no dynamic glossary section
        if glossary_terms_count:
            uncovered.append("Hunyuan-MT 协议不注入动态术语")
    elif glossary_snapshot is not None:
        dynamic_included = True
    elif glossary_terms_count:
        uncovered.append("未含动态术语")

    total_input = 0
    total_output = 0
    billable_input = 0
    billable_output = 0
    cache_hits = 0
    base_protocol_tokens = protocol.fixed_tokens
    for batch in batches:
        glossary_version: str | None = None
        if is_hunyuan:
            prompt = hunyuan_user_prompt(options.target_language, "\n".join(batch.source_lines))
            batch_input = estimate_tokens(prompt)
            batch_output = estimate_tokens("\n".join(batch.source_lines))
            batch_system = ""
        else:
            batch_system = translation_system_prompt(options.target_language, base_prompt, "")
            glossary_version = None
            if glossary_snapshot is not None:
                try:
                    payload = glossary_snapshot.batch_payload(batch.source_lines)
                except Exception:  # noqa: BLE001 - missing snapshot details fail closed
                    uncovered.append("动态术语快照不可用")
                    payload = None
                if payload is not None:
                    batch_system = batch_system + payload.prompt
                    glossary_version = payload.digest
            extra = estimate_tokens(batch_system) - base_protocol_tokens
            batch_input = batch.estimated_input_tokens + max(0, extra)
            batch_output = batch.estimated_output_basis_tokens
        total_input += batch_input
        total_output += batch_output
        prompt = _batch_user_prompt(batch, options.target_language, is_hunyuan=is_hunyuan)
        context = _cache_context(
            api_config=config,
            options=options,
            prompt_schema_version=prompt_schema_version,
            base_prompt=base_prompt,
            glossary_override=glossary_version if not is_hunyuan else "",
        )
        hit = bool(cache_probe is not None and _cache_lookup(cache_probe, prompt, context))
        if hit:
            cache_hits += 1
        else:
            billable_input += batch_input
            billable_output += batch_output

    if cache_probe is None:
        uncovered.append("缓存命中未核实")
    if not pending:
        uncovered.append("没有待翻译内容")

    scheme = price_scheme
    price_note = ""
    if scheme is not None and not scheme.matches(
        provider=provider or str(config.get("provider", "")),
        endpoint_id=scheme.endpoint_id,
        model=options.model_name,
    ):
        scheme = None
        price_note = "价格方案与当前模型或端点不匹配"
    if scheme is None:
        if not price_note:
            configured = configured_price_scheme(
                {
                    **config,
                    "provider": provider or config.get("provider", ""),
                    "model_name": options.model_name,
                }
            )
            scheme = configured
        if scheme is None and not price_note:
            price_note = "价格未配置"

    currency = scheme.currency if scheme is not None else str(config.get("price_currency", ""))
    estimated_cost: Decimal | None = None
    cost_low: Decimal | None = None
    cost_high: Decimal | None = None
    if scheme is not None:
        try:
            point = calculate_cost(
                scheme,
                input_tokens=billable_input,
                cached_input_tokens=0,
                output_tokens=billable_output,
                input_includes_cached=True,
            )
            estimated_cost = point.total_cost
            cost_low = calculate_cost(
                scheme,
                input_tokens=billable_input,
                cached_input_tokens=0,
                output_tokens=billable_output // 2,
                input_includes_cached=True,
            ).total_cost
            cost_high = calculate_cost(
                scheme,
                input_tokens=billable_input,
                cached_input_tokens=0,
                output_tokens=(billable_output * 3) // 2,
                input_includes_cached=True,
            ).total_cost
        except PricingError as exc:
            uncovered.append(f"费用待核：{exc}")
            price_note = str(exc)
    else:
        uncovered.append("价格未配置")

    rules_digest = ""
    if glossary_snapshot is not None:
        digest_fn = getattr(glossary_snapshot, "execution_digest", None)
        if callable(digest_fn):
            try:
                rules_digest = str(digest_fn())
            except Exception:  # noqa: BLE001
                rules_digest = ""

    return CostPreview(
        plan_digest=_plan_digest(
            project=project,
            pending=pending,
            options=options,
            action=action,
            provider=provider or str(config.get("provider", "")),
            price_id=scheme.price_id if scheme is not None else "",
            rules_digest=rules_digest,
        ),
        action=action,
        book_name=project.source_path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
        target_language=options.target_language,
        provider=provider or str(config.get("provider", "")),
        model_name=options.model_name,
        price_id=scheme.price_id if scheme is not None else "",
        currency=currency,
        pending_lines=len(pending),
        estimated_requests=len(batches),
        estimated_input_tokens=total_input,
        estimated_output_tokens=total_output,
        billable_input_tokens=billable_input,
        billable_output_tokens=billable_output,
        confirmable_cache_hits=cache_hits,
        estimated_cost=estimated_cost,
        cost_low=cost_low,
        cost_high=cost_high,
        price_configured=scheme is not None and estimated_cost is not None,
        price_note=price_note,
        dynamic_glossary_included=dynamic_included,
        uncovered_items=tuple(dict.fromkeys(uncovered)),
        book_spent=book_spent,
        book_spend_currency=book_spend_currency,
    )


def format_cost_preview(preview: CostPreview) -> str:
    """Render the compact read-only summary shown in preflight areas."""
    lines = [
        f"费用预估 · {preview.action} · {preview.book_name}",
        f"目标 {preview.target_language} · {preview.provider}/{preview.model_name}",
        f"目标 {preview.pending_lines} 行 · 预计请求 {preview.estimated_requests} 批",
        (
            f"估计输入 {preview.estimated_input_tokens} token · "
            f"输出 {preview.estimated_output_tokens} token"
        ),
    ]
    if preview.confirmable_cache_hits:
        lines.append(
            f"本地缓存可确认命中 {preview.confirmable_cache_hits} 批"
            f"（计费估算按 {preview.billable_input_tokens} 输入 / "
            f"{preview.billable_output_tokens} 输出）"
        )
    else:
        lines.append("本地缓存命中未核实（不预先减价）")
    if preview.price_configured and preview.estimated_cost is not None:
        lines.append(
            f"按用量估算 {format_cost(preview.estimated_cost, preview.currency)}"
            f"（情景范围 {format_cost(preview.cost_low, preview.currency)} – "
            f"{format_cost(preview.cost_high, preview.currency)}；"
            "输出按 0.5×–1.5× 浮动，不含重试，非账单）"
        )
        lines.append(f"价格版本 {preview.price_id}")
    else:
        lines.append(f"价格未配置：仅显示估计数量（{preview.price_note or '未知单价'}）")
    if preview.book_spent is not None:
        currency = preview.book_spend_currency or preview.currency
        lines.append(f"本书累计已记录 {format_cost(preview.book_spent, currency)}")
    if preview.uncovered_items:
        lines.append("未覆盖项：" + "；".join(preview.uncovered_items))
    return "\n".join(lines)


__all__ = [
    "CostPreview",
    "build_cost_preview",
    "format_cost_preview",
]
