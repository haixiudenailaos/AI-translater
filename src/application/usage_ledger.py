"""C2/C3 append-only usage ledger interfaces and in-memory implementation."""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Protocol

from ..domain.pricing import (
    CostBreakdown,
    PriceScheme,
    PricingError,
    calculate_cost,
    cost_to_units,
    cost_units_ceil,
)

LEDGER_SCHEMA_VERSION = 1

STATE_RESERVED = "reserved"
STATE_SENT = "sent"
STATE_METERED = "metered"
STATE_ESTIMATED = "estimated"
STATE_UNKNOWN = "unknown"
STATE_RELEASED = "released"
VALID_ATTEMPT_STATES = frozenset(
    {
        STATE_RESERVED,
        STATE_SENT,
        STATE_METERED,
        STATE_ESTIMATED,
        STATE_UNKNOWN,
        STATE_RELEASED,
    }
)
PENDING_STATES = frozenset({STATE_RESERVED, STATE_SENT, STATE_UNKNOWN})

FEATURE_TEXT = "text_translation"
FEATURE_SELECTED = "selected_translation"
FEATURE_QUALITY = "quality_retranslation"
FEATURE_TERM_PATCH = "term_reconciliation"
FEATURE_AUTO_GLOSSARY = "auto_glossary"
FEATURE_CANDIDATE_ANALYSIS = "candidate_analysis"
FEATURE_IMAGE_OCR = "image_ocr"
FEATURE_IMAGE_GEN = "image_generation"
FEATURE_CONNECTION_TEST = "connection_test"

BUDGET_MODE_OFF = "off"
BUDGET_MODE_REMIND = "remind"
BUDGET_MODE_STRICT = "strict"
VALID_BUDGET_MODES = frozenset({BUDGET_MODE_OFF, BUDGET_MODE_REMIND, BUDGET_MODE_STRICT})


class LedgerError(RuntimeError):
    """Base error for ledger operations."""


class LedgerVersionError(LedgerError):
    """Database schema is newer than this build; never overwrite it."""


class LedgerUnavailableError(LedgerError):
    """Ledger is corrupt, locked, read-only or otherwise unusable."""


class LedgerConflict(LedgerError):
    """Conditional update or unique identity conflict."""


class BudgetDenied(LedgerError):
    """Strict budget reservation would exceed the configured limit."""

    def __init__(self, status: BudgetStatus, required_units: int) -> None:
        self.status = status
        self.required_units = required_units
        super().__init__(
            f"等待预算：已记录 {status.spent_units} + 保留 {status.held_units} + "
            f"本次 {required_units} 超过上限 {status.limit_units}"
        )


@dataclass(frozen=True, slots=True)
class UsageAttempt:
    attempt_id: str
    book_id: str
    run_id: str
    logical_request_id: str
    attempt_no: int
    feature: str
    origin: str
    model_id: str
    price_id: str
    state: str
    meter_source: str
    input_tokens: int | None
    cached_tokens: int | None
    output_tokens: int | None
    image_units: int | None
    reserved_units: int
    cost_units: int | None
    currency: str
    started_utc: str
    finished_utc: str | None
    parent_request_id: str = ""
    updated_utc: str = ""


@dataclass(frozen=True, slots=True)
class ReserveRequest:
    attempt_id: str
    book_id: str
    run_id: str
    logical_request_id: str
    attempt_no: int
    feature: str
    origin: str
    model_id: str
    price_id: str
    currency: str
    reserved_units: int
    started_utc: str
    parent_request_id: str = ""


@dataclass(frozen=True, slots=True)
class UsageAmounts:
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    image_units: int = 0


@dataclass(frozen=True, slots=True)
class CacheHitEvent:
    event_id: str
    book_id: str
    run_id: str
    logical_request_id: str
    feature: str
    origin: str
    model_id: str
    created_utc: str


@dataclass(frozen=True, slots=True)
class UsageAdjustment:
    adjustment_id: str
    book_id: str
    currency: str
    attempt_id: str
    delta_units: int
    reason: str
    created_utc: str
    applied: bool = True


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    book_id: str
    currency: str
    limit_units: int
    policy_revision: int
    enabled: bool = True
    mode: str = BUDGET_MODE_STRICT


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    book_id: str
    currency: str
    spent_units: int
    held_units: int
    limit_units: int | None
    policy_revision: int = 0
    enabled: bool = False
    mode: str = BUDGET_MODE_OFF

    @property
    def committed_units(self) -> int:
        return self.spent_units + self.held_units

    @property
    def remaining_units(self) -> int | None:
        if self.limit_units is None:
            return None
        return max(0, self.limit_units - self.committed_units)

    @property
    def would_exceed(self) -> bool:
        return self.limit_units is not None and self.committed_units > self.limit_units


@dataclass(frozen=True, slots=True)
class CurrencyUsage:
    currency: str
    metered_units: int
    estimated_units: int
    pending_units: int
    adjustments_units: int

    @property
    def spent_units(self) -> int:
        return self.metered_units + self.estimated_units + self.adjustments_units

    @property
    def held_units(self) -> int:
        return self.pending_units

    @property
    def committed_units(self) -> int:
        return self.spent_units + self.held_units


class UsageLedger(Protocol):
    def record_price_snapshot(self, scheme: PriceScheme, *, captured_utc: str) -> None: ...
    def reserve(
        self, request: ReserveRequest, *, budget_mode: str = BUDGET_MODE_OFF
    ) -> UsageAttempt: ...
    def mark_sent(self, attempt_id: str, *, sent_utc: str | None = None) -> UsageAttempt: ...
    def release(self, attempt_id: str, *, finished_utc: str | None = None) -> UsageAttempt: ...
    def finalize(
        self,
        attempt_id: str,
        *,
        state: str,
        meter_source: str,
        expected_state: str | None = None,
        amounts: UsageAmounts | None = None,
        cost_units: int | None = None,
        finished_utc: str | None = None,
    ) -> UsageAttempt: ...
    def get_attempt(self, attempt_id: str) -> UsageAttempt | None: ...
    def list_attempts(self, book_id: str, *, run_id: str | None = None) -> list[UsageAttempt]: ...
    def record_cache_hit(self, event: CacheHitEvent) -> bool: ...
    def add_adjustment(self, adjustment: UsageAdjustment) -> UsageAdjustment: ...
    def summary(self, book_id: str) -> tuple[CurrencyUsage, ...]: ...
    def set_budget(
        self,
        book_id: str,
        currency: str,
        limit_units: int,
        *,
        enabled: bool = True,
        mode: str = BUDGET_MODE_STRICT,
        expected_revision: int | None = None,
        updated_utc: str = "",
    ) -> BudgetPolicy: ...
    def get_budget(self, book_id: str, currency: str) -> BudgetPolicy | None: ...
    def budget_status(self, book_id: str, currency: str) -> BudgetStatus: ...


def estimate_reservation(
    scheme: PriceScheme | None,
    *,
    input_tokens: int,
    max_output_tokens: int,
    image_units: int = 0,
    cached_input_tokens: int = 0,
) -> int:
    """Compute R (reservation upper bound) in 10^-12 units, rounded up."""
    if input_tokens < 0 or max_output_tokens < 0 or image_units < 0 or cached_input_tokens < 0:
        raise PricingError("预留估算输入必须是非负整数")
    if scheme is None:
        raise PricingError("价格未配置，无法计算严格预算保留金额")
    breakdown: CostBreakdown = calculate_cost(
        scheme,
        input_tokens=input_tokens,
        cached_input_tokens=cached_input_tokens,
        output_tokens=max_output_tokens,
        image_units=image_units,
        input_includes_cached=True,
    )
    return cost_units_ceil(breakdown.total_cost)


class AccountingBlocked(LedgerError):
    """A strict budget/ledger condition prevented a physical request."""

    def __init__(self, reason_code: str, message: str) -> None:
        self.reason_code = reason_code
        super().__init__(message)


def _now_utc() -> str:
    return _utc_now()


def new_logical_request_id(prefix: str = "logical") -> str:
    return f"{prefix}:{uuid.uuid4().hex[:16]}"


@dataclass
class UsageAccountingContext:
    """Per-logical-request accounting identity passed to the transport layer.

    It is immutable with respect to book/run/model/price identity; only
    ``last_warning`` records a non-blocking reminder/degradation message.
    """

    ledger: UsageLedger | None
    book_id: str
    run_id: str
    logical_request_id: str
    feature: str
    origin: str
    model_id: str
    price_scheme: PriceScheme | None = None
    budget_mode: str = BUDGET_MODE_OFF
    currency: str = ""
    parent_request_id: str = ""
    clock: Callable[[], str] = field(default_factory=lambda: _now_utc)
    last_warning: str = ""

    @property
    def price_id(self) -> str:
        return self.price_scheme.price_id if self.price_scheme is not None else ""

    def _record_warning(self, message: str) -> None:
        if message:
            self.last_warning = message

    def attempt_id_for(self, attempt_no: int) -> str:
        safe = ":".join(
            (
                self.book_id or "unscoped",
                self.run_id or "run",
                self.logical_request_id or "logical",
                str(attempt_no),
                self.feature,
            )
        )
        digest = hashlib.sha256(safe.encode("utf-8")).hexdigest()[:24]
        return f"{self.origin or 'app'}:{digest}"

    def begin_physical_attempt(
        self,
        attempt_no: int,
        *,
        input_tokens: int,
        max_output_tokens: int,
        image_units: int = 0,
    ) -> UsageAttempt | None:
        """Create the durable reservation immediately before a physical call."""
        scheme = self.price_scheme
        if self.ledger is None:
            if self.budget_mode == BUDGET_MODE_STRICT:
                raise AccountingBlocked(
                    "ledger_unavailable",
                    "严格预算模式需要可写账本；请求未发送。",
                )
            return None
        if scheme is not None:
            try:
                self.ledger.record_price_snapshot(scheme, captured_utc=self.clock())
            except LedgerError as exc:
                if self.budget_mode == BUDGET_MODE_STRICT:
                    raise AccountingBlocked("ledger_unavailable", str(exc)) from exc
                self._record_warning(f"价格快照写入失败：{exc}")
        try:
            reserved = estimate_reservation(
                scheme,
                input_tokens=max(0, input_tokens),
                max_output_tokens=max(0, max_output_tokens),
                image_units=max(0, image_units),
            )
        except PricingError as exc:
            if self.budget_mode == BUDGET_MODE_STRICT:
                raise AccountingBlocked(
                    "price_missing", f"严格预算模式缺少完整价格：{exc}"
                ) from exc
            reserved = 0
            self._record_warning(str(exc))
        currency = scheme.currency if scheme is not None else (self.currency or "UNKNOWN")
        request = ReserveRequest(
            attempt_id=self.attempt_id_for(attempt_no),
            book_id=self.book_id,
            run_id=self.run_id,
            logical_request_id=self.logical_request_id,
            attempt_no=attempt_no,
            feature=self.feature,
            origin=self.origin,
            model_id=self.model_id,
            price_id=self.price_id,
            currency=currency,
            reserved_units=reserved,
            started_utc=self.clock(),
            parent_request_id=self.parent_request_id,
        )
        from .spend_control import reserve_with_control

        attempt, check = reserve_with_control(
            self.ledger, request, scheme=scheme, mode=self.budget_mode
        )
        if check.message:
            self._record_warning(check.message)
        if attempt is None and not check.allowed:
            raise AccountingBlocked(check.reason_code, check.message or "预算限制阻止发送")
        return attempt

    def mark_sent(self, attempt: UsageAttempt | None) -> None:
        if attempt is None or self.ledger is None:
            return
        try:
            self.ledger.mark_sent(attempt.attempt_id, sent_utc=self.clock())
        except LedgerError as exc:
            if self.budget_mode == BUDGET_MODE_STRICT:
                raise AccountingBlocked("ledger_unavailable", str(exc)) from exc
            self._record_warning(str(exc))

    def release(self, attempt: UsageAttempt | None) -> None:
        if attempt is None or self.ledger is None:
            return
        try:
            self.ledger.release(attempt.attempt_id, finished_utc=self.clock())
        except LedgerError as exc:
            self._record_warning(str(exc))

    def complete_with_usage(
        self,
        attempt: UsageAttempt | None,
        usage: object,
        *,
        estimated_input_tokens: int,
        estimated_output_tokens: int,
    ) -> None:
        if attempt is None or self.ledger is None:
            return
        amounts = usage_from_provider(usage)
        try:
            if amounts is not None:
                cost_units = (
                    provider_cost_units(self.price_scheme, amounts) if self.price_scheme else None
                )
                self.ledger.finalize(
                    attempt.attempt_id,
                    state=STATE_METERED,
                    meter_source="provider_usage",
                    amounts=amounts,
                    cost_units=cost_units,
                    finished_utc=self.clock(),
                )
                return
            estimated = UsageAmounts(
                input_tokens=max(0, estimated_input_tokens),
                cached_tokens=0,
                output_tokens=max(0, estimated_output_tokens),
            )
            cost_units = None
            if self.price_scheme is not None:
                try:
                    cost_units = cost_to_units(
                        calculate_cost(
                            self.price_scheme,
                            input_tokens=estimated.input_tokens,
                            output_tokens=estimated.output_tokens,
                        ).total_cost
                    )
                except PricingError:
                    cost_units = None
            self.ledger.finalize(
                attempt.attempt_id,
                state=STATE_ESTIMATED,
                meter_source="local_estimate",
                amounts=estimated,
                cost_units=cost_units,
                finished_utc=self.clock(),
            )
        except LedgerError as exc:
            self._record_warning(str(exc))

    def complete_unknown(
        self, attempt: UsageAttempt | None, *, meter_source: str = "result_unknown"
    ) -> None:
        if attempt is None or self.ledger is None:
            return
        try:
            self.ledger.finalize(
                attempt.attempt_id,
                state=STATE_UNKNOWN,
                meter_source=meter_source,
                finished_utc=self.clock(),
            )
        except LedgerError as exc:
            self._record_warning(str(exc))

    def complete_image_unit(self, attempt: UsageAttempt | None) -> None:
        """A completed operation is known before the image download succeeds."""
        if attempt is None or self.ledger is None:
            return
        amounts = UsageAmounts(0, 0, 0, 1)
        cost = provider_cost_units(self.price_scheme, amounts) if self.price_scheme else None
        try:
            self.ledger.finalize(
                attempt.attempt_id,
                state=STATE_METERED,
                meter_source="image_unit",
                amounts=amounts,
                cost_units=cost,
                finished_utc=self.clock(),
            )
        except LedgerError as exc:
            self._record_warning(str(exc))

    def record_cache_hit(self) -> None:
        if self.ledger is None:
            return
        event_id = "cache:" + self.attempt_id_for(0)
        try:
            self.ledger.record_cache_hit(
                CacheHitEvent(
                    event_id=event_id,
                    book_id=self.book_id,
                    run_id=self.run_id,
                    logical_request_id=self.logical_request_id,
                    feature=self.feature,
                    origin=self.origin,
                    model_id=self.model_id,
                    created_utc=self.clock(),
                )
            )
        except LedgerError as exc:
            self._record_warning(str(exc))


def usage_from_provider(usage: object) -> UsageAmounts | None:
    """Normalize provider usage without double-counting reasoning tokens."""
    if not isinstance(usage, Mapping):
        return None
    mapping: Mapping[str, object] = usage  # type: ignore[assignment]
    input_raw = mapping.get("prompt_tokens", mapping.get("input_tokens"))
    output_raw = mapping.get("completion_tokens", mapping.get("output_tokens"))
    if isinstance(input_raw, bool) or not isinstance(input_raw, int) or input_raw < 0:
        return None
    if isinstance(output_raw, bool) or not isinstance(output_raw, int) or output_raw < 0:
        return None
    cached = 0
    for details_key in ("prompt_tokens_details", "input_tokens_details"):
        details = mapping.get(details_key)
        if isinstance(details, Mapping):
            details_map: Mapping[str, object] = details  # type: ignore[assignment]
            nested = details_map.get("cached_tokens")
            if isinstance(nested, int) and not isinstance(nested, bool) and nested >= 0:
                cached = nested
                break
    if cached == 0:
        for key in ("cached_tokens", "prompt_cache_hit_tokens"):
            nested = mapping.get(key)
            if isinstance(nested, int) and not isinstance(nested, bool) and nested >= 0:
                cached = nested
                break
    cached = min(cached, input_raw)
    # completion_tokens already includes reasoning tokens when a provider reports
    # them; never add reasoning_tokens on top.
    return UsageAmounts(
        input_tokens=input_raw,
        cached_tokens=cached,
        output_tokens=output_raw,
        image_units=0,
    )


def provider_cost_units(
    scheme: PriceScheme,
    amounts: UsageAmounts,
) -> int | None:
    try:
        breakdown = calculate_cost(
            scheme,
            input_tokens=amounts.input_tokens,
            cached_input_tokens=amounts.cached_tokens,
            output_tokens=amounts.output_tokens,
            image_units=amounts.image_units,
            input_includes_cached=True,
        )
    except PricingError:
        return None
    return cost_to_units(breakdown.total_cost)


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class MemoryUsageLedger:
    """In-memory ledger for tests and read-only fallback contexts."""

    def __init__(self, *, clock: Callable[[], str] | None = None) -> None:
        self._clock = clock or _utc_now
        self._lock = threading.RLock()
        self._prices: dict[str, dict[str, object]] = {}
        self._attempts: dict[str, UsageAttempt] = {}
        self._attempt_keys: dict[tuple[str, str, str, int], str] = {}
        self._cache_hits: dict[str, CacheHitEvent] = {}
        self._cache_keys: set[tuple[str, str, str, str]] = set()
        self._adjustments: dict[str, UsageAdjustment] = {}
        self._budgets: dict[tuple[str, str], BudgetPolicy] = {}

    def record_price_snapshot(self, scheme: PriceScheme, *, captured_utc: str) -> None:
        with self._lock:
            current = self._prices.get(scheme.price_id)
            payload = scheme.to_dict()
            if current is not None:
                if current["payload"] != payload:
                    raise LedgerConflict(f"价格快照 {scheme.price_id} 已存在且内容不同")
                return
            self._prices[scheme.price_id] = {"payload": payload, "captured_utc": captured_utc}

    def _validate_reserve(self, request: ReserveRequest) -> None:
        for name in (
            "attempt_id",
            "book_id",
            "run_id",
            "logical_request_id",
            "feature",
            "model_id",
            "currency",
        ):
            if not isinstance(getattr(request, name), str) or not getattr(request, name).strip():
                raise LedgerError(f"usage 记录缺少 {name}")
        if request.attempt_no < 1:
            raise LedgerError("attempt_no 必须 >= 1")
        if request.reserved_units < 0:
            raise LedgerError("reserved_units 不能为负数")

    def _status_locked(
        self, book_id: str, currency: str, policy: BudgetPolicy | None
    ) -> BudgetStatus:
        spent = 0
        held = 0
        for attempt in self._attempts.values():
            if attempt.book_id != book_id or attempt.currency != currency:
                continue
            if attempt.state == STATE_METERED:
                spent += attempt.cost_units or attempt.reserved_units
            elif attempt.state == STATE_ESTIMATED:
                if attempt.cost_units is None:
                    held += attempt.reserved_units
                else:
                    spent += attempt.cost_units
            elif attempt.state in PENDING_STATES:
                held += attempt.reserved_units
        for adjustment in self._adjustments.values():
            if adjustment.book_id == book_id and adjustment.currency == currency:
                spent += adjustment.delta_units
        spent = max(0, spent)
        if policy is not None:
            return BudgetStatus(
                book_id=book_id,
                currency=currency,
                spent_units=spent,
                held_units=held,
                limit_units=policy.limit_units,
                policy_revision=policy.policy_revision,
                enabled=policy.enabled,
                mode=policy.mode,
            )
        return BudgetStatus(book_id, currency, spent, held, None)

    def reserve(
        self, request: ReserveRequest, *, budget_mode: str = BUDGET_MODE_OFF
    ) -> UsageAttempt:
        self._validate_reserve(request)
        if budget_mode not in VALID_BUDGET_MODES:
            raise LedgerError(f"未知预算模式：{budget_mode}")
        with self._lock:
            unique_key = (
                request.book_id,
                request.run_id,
                request.logical_request_id,
                request.attempt_no,
            )
            existing_id = self._attempt_keys.get(unique_key)
            if existing_id is not None:
                existing = self._attempts[existing_id]
                if existing.attempt_id != request.attempt_id:
                    return existing
                return existing
            existing = self._attempts.get(request.attempt_id)
            if existing is not None:
                return existing
            policy = self._budgets.get((request.book_id, request.currency))
            if budget_mode == BUDGET_MODE_STRICT and policy is not None and policy.enabled:
                status = self._status_locked(request.book_id, request.currency, policy)
                if (
                    status.limit_units is not None
                    and status.committed_units + request.reserved_units > status.limit_units
                ):
                    raise BudgetDenied(status, request.reserved_units)
            attempt = UsageAttempt(
                attempt_id=request.attempt_id,
                book_id=request.book_id,
                run_id=request.run_id,
                logical_request_id=request.logical_request_id,
                attempt_no=request.attempt_no,
                feature=request.feature,
                origin=request.origin,
                model_id=request.model_id,
                price_id=request.price_id,
                state=STATE_RESERVED,
                meter_source="",
                input_tokens=None,
                cached_tokens=None,
                output_tokens=None,
                image_units=None,
                reserved_units=request.reserved_units,
                cost_units=None,
                currency=request.currency,
                started_utc=request.started_utc,
                finished_utc=None,
                parent_request_id=request.parent_request_id,
                updated_utc=request.started_utc,
            )
            self._attempts[attempt.attempt_id] = attempt
            self._attempt_keys[unique_key] = attempt.attempt_id
            return attempt

    def mark_sent(self, attempt_id: str, *, sent_utc: str | None = None) -> UsageAttempt:
        with self._lock:
            attempt = self._attempts.get(attempt_id)
            if attempt is None:
                raise LedgerError(f"未知 usage attempt：{attempt_id}")
            if attempt.state != STATE_RESERVED:
                return attempt
            updated = replace(
                attempt,
                state=STATE_SENT,
                updated_utc=sent_utc or self._clock(),
            )
            self._attempts[attempt_id] = updated
            return updated

    def release(self, attempt_id: str, *, finished_utc: str | None = None) -> UsageAttempt:
        with self._lock:
            attempt = self._attempts.get(attempt_id)
            if attempt is None:
                raise LedgerError(f"未知 usage attempt：{attempt_id}")
            if attempt.state != STATE_RESERVED:
                return attempt
            timestamp = finished_utc or self._clock()
            updated = replace(
                attempt,
                state=STATE_RELEASED,
                finished_utc=timestamp,
                updated_utc=timestamp,
            )
            self._attempts[attempt_id] = updated
            return updated

    def finalize(
        self,
        attempt_id: str,
        *,
        state: str,
        meter_source: str,
        expected_state: str | None = None,
        amounts: UsageAmounts | None = None,
        cost_units: int | None = None,
        finished_utc: str | None = None,
    ) -> UsageAttempt:
        if state not in (STATE_METERED, STATE_ESTIMATED, STATE_UNKNOWN):
            raise LedgerError(f"终态无效：{state}")
        if cost_units is not None and cost_units < 0:
            raise LedgerError("cost_units 不能为负数")
        with self._lock:
            attempt = self._attempts.get(attempt_id)
            if attempt is None:
                raise LedgerError(f"未知 usage attempt：{attempt_id}")
            if attempt.state == STATE_RELEASED:
                raise LedgerError("已释放的预留不能写入终态")
            if expected_state is not None and attempt.state != expected_state:
                raise LedgerConflict("该请求已更新，请刷新后核对。")
            if attempt.state == STATE_METERED:
                return attempt
            if attempt.state == STATE_ESTIMATED and state != STATE_METERED:
                return attempt
            timestamp = finished_utc or self._clock()
            updated = replace(
                attempt,
                state=state,
                meter_source=meter_source,
                cost_units=cost_units,
                updated_utc=timestamp,
                finished_utc=timestamp,
                input_tokens=(
                    amounts.input_tokens if amounts is not None else attempt.input_tokens
                ),
                cached_tokens=(
                    amounts.cached_tokens if amounts is not None else attempt.cached_tokens
                ),
                output_tokens=(
                    amounts.output_tokens if amounts is not None else attempt.output_tokens
                ),
                image_units=(amounts.image_units if amounts is not None else attempt.image_units),
            )
            self._attempts[attempt_id] = updated
            return updated

    def get_attempt(self, attempt_id: str) -> UsageAttempt | None:
        with self._lock:
            return self._attempts.get(attempt_id)

    def list_attempts(self, book_id: str, *, run_id: str | None = None) -> list[UsageAttempt]:
        with self._lock:
            return sorted(
                (
                    attempt
                    for attempt in self._attempts.values()
                    if attempt.book_id == book_id and (run_id is None or attempt.run_id == run_id)
                ),
                key=lambda attempt: (attempt.started_utc, attempt.attempt_id),
            )

    def record_cache_hit(self, event: CacheHitEvent) -> bool:
        with self._lock:
            key = (
                event.book_id,
                event.run_id,
                event.logical_request_id,
                event.feature,
            )
            if event.event_id in self._cache_hits or key in self._cache_keys:
                return False
            self._cache_hits[event.event_id] = event
            self._cache_keys.add(key)
            return True

    def add_adjustment(self, adjustment: UsageAdjustment) -> UsageAdjustment:
        with self._lock:
            existing = self._adjustments.get(adjustment.adjustment_id)
            if existing is not None:
                return existing
            self._adjustments[adjustment.adjustment_id] = adjustment
            return adjustment

    def summary(self, book_id: str) -> tuple[CurrencyUsage, ...]:
        with self._lock:
            currencies = {
                attempt.currency
                for attempt in self._attempts.values()
                if attempt.book_id == book_id
            } | {
                adjustment.currency
                for adjustment in self._adjustments.values()
                if adjustment.book_id == book_id
            }
            results: list[CurrencyUsage] = []
            for currency in sorted(currencies):
                metered = estimated = pending = adjustments = 0
                for attempt in self._attempts.values():
                    if attempt.book_id != book_id or attempt.currency != currency:
                        continue
                    if attempt.state == STATE_METERED:
                        metered += attempt.cost_units or 0
                    elif attempt.state == STATE_ESTIMATED:
                        if attempt.cost_units is None:
                            pending += attempt.reserved_units
                        else:
                            estimated += attempt.cost_units
                    elif attempt.state in PENDING_STATES:
                        pending += attempt.reserved_units
                for adjustment in self._adjustments.values():
                    if adjustment.book_id == book_id and adjustment.currency == currency:
                        adjustments += adjustment.delta_units
                results.append(
                    CurrencyUsage(
                        currency=currency,
                        metered_units=metered,
                        estimated_units=estimated,
                        pending_units=pending,
                        adjustments_units=adjustments,
                    )
                )
            return tuple(results)

    def set_budget(
        self,
        book_id: str,
        currency: str,
        limit_units: int,
        *,
        enabled: bool = True,
        mode: str = BUDGET_MODE_STRICT,
        expected_revision: int | None = None,
        updated_utc: str = "",
    ) -> BudgetPolicy:
        if limit_units < 0:
            raise LedgerError("预算上限不能为负数")
        if mode not in VALID_BUDGET_MODES:
            raise LedgerError(f"未知预算模式：{mode}")
        with self._lock:
            key = (book_id, currency)
            current = self._budgets.get(key)
            current_revision = current.policy_revision if current is not None else 0
            if expected_revision is not None and expected_revision != current_revision:
                raise LedgerConflict("预算策略版本冲突")
            policy = BudgetPolicy(
                book_id=book_id,
                currency=currency,
                limit_units=limit_units,
                policy_revision=current_revision + 1,
                enabled=enabled,
                mode=mode,
            )
            self._budgets[key] = policy
            return policy

    def get_budget(self, book_id: str, currency: str) -> BudgetPolicy | None:
        with self._lock:
            return self._budgets.get((book_id, currency))

    def budget_status(self, book_id: str, currency: str) -> BudgetStatus:
        with self._lock:
            policy = self._budgets.get((book_id, currency))
            return self._status_locked(book_id, currency, policy)


__all__ = [
    "BUDGET_MODE_OFF",
    "BUDGET_MODE_REMIND",
    "BUDGET_MODE_STRICT",
    "BudgetDenied",
    "BudgetPolicy",
    "BudgetStatus",
    "CacheHitEvent",
    "CurrencyUsage",
    "FEATURE_AUTO_GLOSSARY",
    "FEATURE_CANDIDATE_ANALYSIS",
    "FEATURE_CONNECTION_TEST",
    "FEATURE_IMAGE_GEN",
    "FEATURE_IMAGE_OCR",
    "FEATURE_QUALITY",
    "FEATURE_SELECTED",
    "FEATURE_TERM_PATCH",
    "FEATURE_TEXT",
    "LEDGER_SCHEMA_VERSION",
    "LedgerConflict",
    "LedgerError",
    "LedgerUnavailableError",
    "LedgerVersionError",
    "MemoryUsageLedger",
    "ReserveRequest",
    "STATE_ESTIMATED",
    "STATE_METERED",
    "STATE_RELEASED",
    "STATE_RESERVED",
    "STATE_SENT",
    "STATE_UNKNOWN",
    "UsageAdjustment",
    "UsageAmounts",
    "UsageAttempt",
    "UsageLedger",
    "VALID_ATTEMPT_STATES",
    "VALID_BUDGET_MODES",
    "estimate_reservation",
    "provider_cost_units",
    "usage_from_provider",
]
