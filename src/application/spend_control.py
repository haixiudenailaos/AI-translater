"""C3 optional budget reminders and strict pre-dispatch admission."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from ..domain.pricing import PriceScheme
from .usage_ledger import (
    BUDGET_MODE_OFF,
    BUDGET_MODE_STRICT,
    BudgetDenied,
    BudgetStatus,
    LedgerError,
    ReserveRequest,
    UsageAttempt,
    UsageLedger,
)

DEFAULT_REMIND_RATIO = Decimal("0.8")


@dataclass(frozen=True, slots=True)
class SpendCheck:
    allowed: bool
    warning: bool
    reason_code: str
    mode: str
    status: BudgetStatus | None
    required_units: int
    message: str = ""


def evaluate_spend(
    ledger: UsageLedger | None,
    book_id: str,
    currency: str,
    required_units: int,
    *,
    mode: str = BUDGET_MODE_OFF,
    remind_ratio: Decimal = DEFAULT_REMIND_RATIO,
) -> SpendCheck:
    """Read-only check for reminders. Strict mode is enforced atomically by reserve."""
    if ledger is None and mode == BUDGET_MODE_STRICT:
        return SpendCheck(
            False,
            False,
            "ledger_unavailable",
            mode,
            None,
            required_units,
            "严格预算模式需要可写账本，请求未发送。",
        )
    if mode == BUDGET_MODE_OFF or ledger is None:
        return SpendCheck(True, False, "budget_off", mode, None, required_units)
    try:
        status = ledger.budget_status(book_id, currency)
    except LedgerError as exc:
        if mode == BUDGET_MODE_STRICT:
            return SpendCheck(
                False,
                False,
                "ledger_unavailable",
                mode,
                None,
                required_units,
                f"严格预算模式无法读取账本：{exc}",
            )
        return SpendCheck(
            True,
            True,
            "ledger_unavailable",
            mode,
            None,
            required_units,
            f"账本不可用，已降级并可能存在统计缺口：{exc}",
        )
    if status.limit_units is None or not status.enabled:
        return SpendCheck(True, False, "no_limit", mode, status, required_units)
    projected = status.committed_units + required_units
    if projected > status.limit_units:
        if mode == BUDGET_MODE_STRICT:
            return SpendCheck(
                False,
                True,
                "budget_exceeded",
                mode,
                status,
                required_units,
                "等待预算：本次请求会超过本书预算上限。",
            )
        return SpendCheck(
            True,
            True,
            "over_limit_reminder",
            mode,
            status,
            required_units,
            "预算提醒：本次请求预计会超过本书预算上限。",
        )
    if status.limit_units > 0 and Decimal(projected) >= Decimal(status.limit_units) * remind_ratio:
        return SpendCheck(
            True,
            True,
            "threshold_reminder",
            mode,
            status,
            required_units,
            "预算提醒：本书已接近预算上限。",
        )
    return SpendCheck(True, False, "within_limit", mode, status, required_units)


def reserve_with_control(
    ledger: UsageLedger | None,
    request: ReserveRequest,
    *,
    scheme: PriceScheme | None = None,
    mode: str = BUDGET_MODE_OFF,
) -> tuple[UsageAttempt | None, SpendCheck]:
    """Reserve an attempt using atomic strict admission when enabled.

    Strict mode never sends without a known price and usable ledger. Off/remind
    degrade to statistics-only when the ledger is unavailable.
    """
    required = request.reserved_units
    if mode == BUDGET_MODE_STRICT:
        if scheme is None:
            return None, SpendCheck(
                False,
                False,
                "price_missing",
                mode,
                None,
                required,
                "严格预算模式需要完整价格配置；请求未发送。",
            )
        if ledger is None:
            return None, SpendCheck(
                False,
                False,
                "ledger_unavailable",
                mode,
                None,
                required,
                "严格预算模式需要可写账本；请求未发送。",
            )
    if ledger is None:
        return None, SpendCheck(
            True,
            True,
            "ledger_unavailable",
            mode,
            None,
            required,
            "费用账本不可用，本次未记录费用。",
        )
    precheck = evaluate_spend(ledger, request.book_id, request.currency, required, mode=mode)
    if not precheck.allowed:
        return None, precheck
    try:
        attempt = ledger.reserve(request, budget_mode=mode)
    except BudgetDenied as exc:
        return None, SpendCheck(
            False,
            True,
            "budget_exceeded",
            mode,
            exc.status,
            required,
            "等待预算：本次请求会超过本书预算上限，未发送。",
        )
    except LedgerError as exc:
        if mode == BUDGET_MODE_STRICT:
            return None, SpendCheck(
                False,
                False,
                "ledger_unavailable",
                mode,
                None,
                required,
                f"严格预算模式下账本写入失败，请求未发送：{exc}",
            )
        return None, SpendCheck(
            True, True, "ledger_unavailable", mode, None, required, f"费用记录失败：{exc}"
        )
    return attempt, precheck


__all__ = [
    "DEFAULT_REMIND_RATIO",
    "SpendCheck",
    "evaluate_spend",
    "reserve_with_control",
]
