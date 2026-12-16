"""Price schemes and exact Decimal cost calculation (C1).

Prices are always parsed from strings into :class:`Decimal`; binary floating
point is never used for money arithmetic. Ledger amounts use integer units of
``10^-12`` currency units so storage is exact across SQLite and processes.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

PRICING_SCHEMA_VERSION = 1
COST_UNIT_SCALE = 1_000_000_000_000  # 10^-12 currency unit
_ONE_MILLION = Decimal(1_000_000)
_ZERO = Decimal(0)


class PricingError(ValueError):
    """Invalid or incomplete price data."""


def parse_price(value: object, *, field: str = "price") -> Decimal:
    """Parse a finite, non-negative price from a string or number."""
    if isinstance(value, bool):
        raise PricingError(f"{field} 必须是有限非负数值")
    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise PricingError(f"{field} 不能为空")
        try:
            parsed = Decimal(text)
        except InvalidOperation as exc:
            raise PricingError(f"{field} 不是有效数值") from exc
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, float):
        parsed = Decimal(str(value))
    else:
        raise PricingError(f"{field} 必须是有限非负数值")
    if not parsed.is_finite() or parsed < 0:
        raise PricingError(f"{field} 必须是有限非负数值")
    return parsed


def format_price(value: Decimal) -> str:
    """Canonical non-scientific decimal string, preserving meaningful zeros."""
    if not value.is_finite():
        raise PricingError("价格必须是有限数值")
    if value == 0:
        return "0"
    rounded = value.normalize()
    text = format(rounded, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def normalize_currency(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PricingError("必须填写明确的币种")
    currency = value.strip().upper()
    if len(currency) > 12 or any(ch.isspace() for ch in currency):
        raise PricingError("币种格式无效")
    return currency


def validate_utc_timestamp(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PricingError(f"{field} 必须填写 UTC 时间")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PricingError(f"{field} 不是有效 ISO UTC 时间") from exc
    if parsed.tzinfo is None:
        raise PricingError(f"{field} 必须包含时区")
    return text


@dataclass(frozen=True, slots=True)
class PriceScheme:
    """One immutable price version.

    ``price_id`` identifies the price snapshot. Provider/model/endpoint are
    metadata used to require a matching scheme; secrets and full query URLs
    never belong here.
    """

    price_id: str
    provider: str
    endpoint_id: str
    model: str
    currency: str
    input_price_per_million: Decimal
    cached_input_price_per_million: Decimal | None
    output_price_per_million: Decimal
    image_per_unit: Decimal | None = None
    valid_from_utc: str = ""
    schema_version: int = PRICING_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != PRICING_SCHEMA_VERSION:
            raise PricingError(f"不支持的价格方案版本：{self.schema_version}")
        for field_name in ("price_id", "provider", "endpoint_id", "model", "currency"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise PricingError(f"价格方案缺少 {field_name}")
        if any(ch.isspace() for ch in self.price_id):
            raise PricingError("price_id 不能包含空白")
        if not self.valid_from_utc:
            object.__setattr__(self, "valid_from_utc", "1970-01-01T00:00:00Z")
        validate_utc_timestamp(self.valid_from_utc, field="valid_from_utc")
        for field_name in (
            "input_price_per_million",
            "cached_input_price_per_million",
            "output_price_per_million",
            "image_per_unit",
        ):
            value = getattr(self, field_name)
            if value is None and field_name in ("cached_input_price_per_million", "image_per_unit"):
                continue
            if not isinstance(value, Decimal):
                raise PricingError(f"{field_name} 必须是 Decimal")
            if not value.is_finite() or value < 0:
                raise PricingError(f"{field_name} 必须是有限非负数值")

    @property
    def identity(self) -> tuple[str, str, str, str, str]:
        return (self.provider, self.endpoint_id, self.model, self.currency, self.price_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "price_id": self.price_id,
            "provider": self.provider,
            "endpoint_id": self.endpoint_id,
            "model": self.model,
            "currency": self.currency,
            "input_price_per_million": format_price(self.input_price_per_million),
            "cached_input_price_per_million": (
                format_price(self.cached_input_price_per_million)
                if self.cached_input_price_per_million is not None
                else None
            ),
            "output_price_per_million": format_price(self.output_price_per_million),
            "image_per_unit": (
                format_price(self.image_per_unit) if self.image_per_unit is not None else None
            ),
            "valid_from_utc": self.valid_from_utc,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> PriceScheme:
        version = data.get("schema_version", PRICING_SCHEMA_VERSION)
        if (
            isinstance(version, bool)
            or not isinstance(version, int | float)
            or int(version) != version
        ):
            raise PricingError("schema_version 无效")
        if int(version) != PRICING_SCHEMA_VERSION:
            raise PricingError(f"不支持的价格方案版本：{version!r}")
        text_fields: dict[str, str] = {}
        for field_name in ("price_id", "provider", "endpoint_id", "model"):
            raw = data.get(field_name)
            if not isinstance(raw, str) or not raw.strip():
                raise PricingError(f"价格方案缺少 {field_name}")
            text_fields[field_name] = raw.strip()
        cached_raw = data.get("cached_input_price_per_million")
        image_raw = data.get("image_per_unit")
        return cls(
            price_id=text_fields["price_id"],
            provider=text_fields["provider"],
            endpoint_id=text_fields["endpoint_id"],
            model=text_fields["model"],
            currency=normalize_currency(data.get("currency")),
            input_price_per_million=parse_price(
                data.get("input_price_per_million"), field="input_price_per_million"
            ),
            cached_input_price_per_million=(
                None
                if cached_raw is None or cached_raw == ""
                else parse_price(cached_raw, field="cached_input_price_per_million")
            ),
            output_price_per_million=parse_price(
                data.get("output_price_per_million"), field="output_price_per_million"
            ),
            image_per_unit=(
                None
                if image_raw is None or image_raw == ""
                else parse_price(image_raw, field="image_per_unit")
            ),
            valid_from_utc=str(data.get("valid_from_utc") or "1970-01-01T00:00:00Z"),
        )

    def matches(
        self,
        *,
        provider: str,
        endpoint_id: str,
        model: str,
        currency: str | None = None,
    ) -> bool:
        if (
            self.provider != str(provider).strip()
            or self.endpoint_id != str(endpoint_id).strip()
            or self.model != str(model).strip()
        ):
            return False
        if currency is not None:
            try:
                normalized = normalize_currency(currency)
            except PricingError:
                return False
            if normalized != self.currency:
                return False
        return True


def endpoint_identity(base_url: str) -> str:
    """Return a stable non-secret endpoint identifier (never the full URL)."""
    normalized = (base_url or "").strip().rstrip("/")
    if not normalized:
        return "unconfigured"
    return "ep_" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def configured_price_scheme(api_config: Mapping[str, Any]) -> PriceScheme | None:
    """Build a price scheme from the existing settings fields.

    Missing/invalid configured prices return ``None`` (unknown), never a zero
    price. An explicit ``0`` remains a deliberately free price.
    """
    input_raw = api_config.get("input_price_per_million")
    output_raw = api_config.get("output_price_per_million")
    if input_raw is None or output_raw is None:
        return None
    if input_raw == "" or output_raw == "":
        return None
    currency_raw = api_config.get("price_currency", "")
    provider = str(api_config.get("provider", "") or "").strip()
    model = str(api_config.get("model_name", "") or "").strip()
    if not provider or not model:
        return None
    try:
        currency = normalize_currency(currency_raw)
        input_price = parse_price(input_raw, field="input_price_per_million")
        output_price = parse_price(output_raw, field="output_price_per_million")
        cached_raw = api_config.get("cached_input_price_per_million")
        cached_price = (
            None
            if cached_raw is None or cached_raw == ""
            else parse_price(cached_raw, field="cached_input_price_per_million")
        )
    except PricingError:
        return None
    endpoint = endpoint_identity(str(api_config.get("base_url", "") or ""))
    payload = json.dumps(
        [
            provider,
            endpoint,
            model,
            currency,
            format_price(input_price),
            format_price(output_price),
            format_price(cached_price) if cached_price is not None else None,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    price_id = "cfg-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return PriceScheme(
        price_id=price_id,
        provider=provider,
        endpoint_id=endpoint,
        model=model,
        currency=currency,
        input_price_per_million=input_price,
        cached_input_price_per_million=cached_price,
        output_price_per_million=output_price,
    )


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    input_tokens: int
    cached_input_tokens: int
    regular_input_tokens: int
    output_tokens: int
    image_units: int
    regular_input_cost: Decimal
    cached_input_cost: Decimal
    output_cost: Decimal
    image_cost: Decimal
    total_cost: Decimal
    currency: str
    price_id: str


def calculate_cost(
    scheme: PriceScheme,
    *,
    input_tokens: int,
    cached_input_tokens: int = 0,
    output_tokens: int,
    image_units: int = 0,
    input_includes_cached: bool = True,
) -> CostBreakdown:
    """Calculate cost with exact Decimal arithmetic.

    ``input_includes_cached`` reflects whether the provider's ``input_tokens``
    already includes the cached prompt tokens. When true, cached tokens are
    subtracted before applying the regular input price.
    """
    values: tuple[object, ...] = (
        input_tokens,
        cached_input_tokens,
        output_tokens,
        image_units,
    )
    if any(type(v) is not int or int(v) < 0 for v in values):
        raise PricingError("token 与计价单位必须是非负整数")
    if input_includes_cached:
        if cached_input_tokens > input_tokens:
            raise PricingError("缓存输入 token 不能超过总输入 token")
        regular_input = input_tokens - cached_input_tokens
    else:
        regular_input = input_tokens
    if cached_input_tokens and scheme.cached_input_price_per_million is None:
        # Blank cached price is unknown, not free; do not pre-discount it.
        regular_input += cached_input_tokens
        billed_cached_tokens = 0
        cached_price = scheme.input_price_per_million
    else:
        billed_cached_tokens = cached_input_tokens
        cached_price = scheme.cached_input_price_per_million or _ZERO
    if image_units and scheme.image_per_unit is None:
        raise PricingError("缺少图片计价单价，费用待核")

    regular_cost = Decimal(regular_input) * scheme.input_price_per_million / _ONE_MILLION
    cached_cost = Decimal(billed_cached_tokens) * cached_price / _ONE_MILLION
    output_cost = Decimal(output_tokens) * scheme.output_price_per_million / _ONE_MILLION
    image_cost = Decimal(image_units) * (scheme.image_per_unit or _ZERO)
    total = regular_cost + cached_cost + output_cost + image_cost
    return CostBreakdown(
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        regular_input_tokens=regular_input,
        output_tokens=output_tokens,
        image_units=image_units,
        regular_input_cost=regular_cost,
        cached_input_cost=cached_cost,
        output_cost=output_cost,
        image_cost=image_cost,
        total_cost=total,
        currency=scheme.currency,
        price_id=scheme.price_id,
    )


def cost_to_units(value: Decimal) -> int:
    """Convert a currency amount into exact integer 10^-12 units."""
    if not value.is_finite() or value < 0:
        raise PricingError("金额必须是非负有限数值")
    units = (value * COST_UNIT_SCALE).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(units)


def cost_units_ceil(value: Decimal) -> int:
    """Round a budget reservation amount upward so small calls never become 0."""
    if not value.is_finite() or value < 0:
        raise PricingError("金额必须是非负有限数值")
    scaled = value * COST_UNIT_SCALE
    rounded = scaled.to_integral_value(rounding=ROUND_CEILING)
    return int(rounded)


def units_to_cost(units: int) -> Decimal:
    if units < 0:
        raise PricingError("费用单位必须是非负整数")
    return Decimal(units) / COST_UNIT_SCALE


def format_cost(value: Decimal | None, currency: str = "") -> str:
    """Human-readable display formatting; rounding happens only here."""
    if value is None:
        return "价格未配置"
    text = f"{value:.4f}"
    return f"{text} {currency}".strip()


__all__ = [
    "COST_UNIT_SCALE",
    "PRICING_SCHEMA_VERSION",
    "CostBreakdown",
    "PriceScheme",
    "PricingError",
    "calculate_cost",
    "configured_price_scheme",
    "cost_to_units",
    "cost_units_ceil",
    "endpoint_identity",
    "format_cost",
    "format_price",
    "normalize_currency",
    "parse_price",
    "units_to_cost",
    "validate_utc_timestamp",
]
