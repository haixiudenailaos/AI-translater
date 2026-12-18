"""C2 usage ledger tests: idempotency, recovery, concurrency and faults."""

from __future__ import annotations

import sqlite3
import threading
import tkinter as tk
from decimal import Decimal

import pytest

from src.application.usage_ledger import (
    BUDGET_MODE_STRICT,
    STATE_ESTIMATED,
    STATE_METERED,
    STATE_RELEASED,
    STATE_SENT,
    STATE_UNKNOWN,
    BudgetDenied,
    CacheHitEvent,
    LedgerConflict,
    LedgerError,
    LedgerUnavailableError,
    LedgerVersionError,
    MemoryUsageLedger,
    ReserveRequest,
    UsageAdjustment,
    UsageAmounts,
    estimate_reservation,
    provider_cost_units,
    usage_from_provider,
)
from src.domain.pricing import PriceScheme, PricingError
from src.infrastructure.sqlite_usage_ledger import SqliteUsageLedger


def _tk_display_available() -> bool:
    try:
        root = tk.Tk()
    except tk.TclError:
        return False
    root.destroy()
    return True


requires_display = pytest.mark.skipif(not _tk_display_available(), reason="需要可用的 Tk 显示环境")

U = 10**12
PRICE = PriceScheme(
    price_id="demo-chat-v1",
    provider="example",
    endpoint_id="ep_demo",
    model="demo-model",
    currency="CNY",
    input_price_per_million=Decimal("2.00"),
    cached_input_price_per_million=Decimal("0.50"),
    output_price_per_million=Decimal("6.00"),
    valid_from_utc="2026-12-01T00:00:00Z",
)


@pytest.fixture(params=["memory", "sqlite"])
def ledger(request, tmp_path):
    if request.param == "memory":
        instance = MemoryUsageLedger(clock=lambda: "2026-12-15T00:00:00Z")
    else:
        instance = SqliteUsageLedger(tmp_path / "accounting", clock=lambda: "2026-12-15T00:00:00Z")
    instance.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    return instance


def _request(
    attempt_id: str = "att-1",
    *,
    logical: str = "logical-1",
    attempt_no: int = 1,
    reserved_units: int = 3 * U // 10,
    run_id: str = "run-1",
    book_id: str = "book-1",
    feature: str = "text_translation",
    currency: str = "CNY",
    price_id: str = "demo-chat-v1",
    parent: str = "",
) -> ReserveRequest:
    return ReserveRequest(
        attempt_id=attempt_id,
        book_id=book_id,
        run_id=run_id,
        logical_request_id=logical,
        attempt_no=attempt_no,
        feature=feature,
        origin="editor",
        model_id="demo-model",
        price_id=price_id,
        currency=currency,
        reserved_units=reserved_units,
        started_utc="2026-12-15T00:00:00Z",
        parent_request_id=parent,
    )


@requires_display
def test_invoice_window_reconciles_once_and_sets_budget(ledger, monkeypatch):
    from tkinter import ttk
    from unittest.mock import Mock

    from src.ui.usage_window import show_usage

    root = tk.Tk()
    root.withdraw()
    try:
        ledger.reserve(_request())
        ledger.mark_sent("att-1")
        ledger.finalize("att-1", state=STATE_UNKNOWN, meter_source="timeout")
        config = Mock()
        config.get_api_config.return_value = {"price_currency": "CNY"}
        config.get_app_config.return_value = {"budget_control_mode": "strict"}
        values = iter(["0.08", "2"])
        monkeypatch.setattr("tkinter.simpledialog.askstring", lambda *a, **kw: next(values))
        monkeypatch.setattr("tkinter.messagebox.askyesno", lambda *a, **kw: True)
        monkeypatch.setattr("tkinter.messagebox.showerror", lambda *a, **kw: pytest.fail(str(a)))
        win = show_usage(root, ledger, "book-1", config)
        children = [c for panel in win.winfo_children() for c in panel.winfo_children()]
        table = next(c for c in children if isinstance(c, ttk.Treeview))
        buttons = {c.cget("text"): c for c in children if isinstance(c, ttk.Button)}
        table.selection_set("att-1")
        buttons["按账单核销"].invoke()
        assert ledger.summary("book-1")[0].committed_units == 8 * U // 100
        with pytest.raises(LedgerError):
            ledger.finalize(
                "att-1",
                state=STATE_METERED,
                meter_source="manual_invoice",
                cost_units=0,
                expected_state=STATE_UNKNOWN,
            )
        buttons["调整预算"].invoke()
        assert ledger.get_budget("book-1", "CNY").limit_units == 2 * U
    finally:
        root.destroy()


def test_reserve_is_idempotent_by_attempt_id_and_unique_key(ledger):
    first = ledger.reserve(_request())
    assert first.state == "reserved"
    replay = ledger.reserve(_request())
    assert replay == first
    same_key = ledger.reserve(_request("att-other"))
    assert same_key.attempt_id == "att-1"
    attempts = ledger.list_attempts("book-1")
    assert len(attempts) == 1
    assert attempts[0].reserved_units == 3 * U // 10
    summary = ledger.summary("book-1")
    assert summary[0].pending_units == 3 * U // 10
    assert summary[0].committed_units == 3 * U // 10


def test_sent_metered_duplicate_terminal_never_double_charges(ledger):
    attempt = ledger.reserve(_request())
    sent = ledger.mark_sent(attempt.attempt_id, sent_utc="2026-12-15T00:00:01Z")
    assert sent.state == STATE_SENT
    amounts = UsageAmounts(input_tokens=1000, cached_tokens=200, output_tokens=100)
    finalized = ledger.finalize(
        attempt.attempt_id,
        state=STATE_METERED,
        meter_source="provider_usage",
        amounts=amounts,
        cost_units=8 * U // 100,
    )
    assert finalized.state == STATE_METERED
    assert finalized.cost_units == 8 * U // 100
    assert finalized.input_tokens == 1000
    for _ in range(3):
        duplicate = ledger.finalize(
            attempt.attempt_id,
            state=STATE_METERED,
            meter_source="provider_usage",
            amounts=amounts,
            cost_units=999 * U,
        )
        assert duplicate.cost_units == 8 * U // 100
    summary = ledger.summary("book-1")
    assert summary[0].metered_units == 8 * U // 100
    assert summary[0].pending_units == 0
    assert len(ledger.list_attempts("book-1")) == 1


def test_estimated_can_be_replaced_by_metered_but_not_downgraded(ledger):
    attempt = ledger.reserve(_request())
    ledger.mark_sent(attempt.attempt_id)
    estimated = ledger.finalize(
        attempt.attempt_id,
        state=STATE_ESTIMATED,
        meter_source="local_estimate",
        cost_units=25 * U // 100,
    )
    assert estimated.state == STATE_ESTIMATED
    late_unknown = ledger.finalize(
        attempt.attempt_id,
        state=STATE_UNKNOWN,
        meter_source="late_timeout",
    )
    assert late_unknown.state == STATE_ESTIMATED
    meter = ledger.finalize(
        attempt.attempt_id,
        state=STATE_METERED,
        meter_source="provider_usage",
        cost_units=8 * U // 100,
    )
    assert meter.state == STATE_METERED
    assert ledger.summary("book-1")[0].estimated_units == 0
    assert ledger.summary("book-1")[0].metered_units == 8 * U // 100


def test_release_only_before_send_and_unknown_keeps_hold(ledger):
    reserved = ledger.reserve(_request("att-release"))
    released = ledger.release(reserved.attempt_id)
    assert released.state == STATE_RELEASED
    assert ledger.summary("book-1")[0].pending_units == 0
    with pytest.raises(LedgerError):
        ledger.finalize(reserved.attempt_id, state=STATE_UNKNOWN, meter_source="x")

    sent = ledger.reserve(_request("att-sent", logical="logical-2"))
    ledger.mark_sent(sent.attempt_id)
    unchanged = ledger.release(sent.attempt_id)
    assert unchanged.state == STATE_SENT
    unknown = ledger.finalize(sent.attempt_id, state=STATE_UNKNOWN, meter_source="network_timeout")
    assert unknown.state == STATE_UNKNOWN
    assert unknown.reserved_units == 3 * U // 10
    assert ledger.summary("book-1")[0].pending_units == 3 * U // 10
    late = ledger.finalize(
        sent.attempt_id,
        state=STATE_METERED,
        meter_source="late_usage",
        cost_units=8 * U // 100,
    )
    assert late.state == STATE_METERED
    assert ledger.summary("book-1")[0].pending_units == 0
    assert ledger.summary("book-1")[0].metered_units == 8 * U // 100


def test_retries_and_split_batches_use_distinct_rows(ledger):
    first = ledger.reserve(_request("att-1", logical="batch-1", attempt_no=1))
    second = ledger.reserve(_request("att-2", logical="batch-1", attempt_no=2))
    assert first.attempt_id != second.attempt_id
    split = ledger.reserve(
        _request(
            "att-3",
            logical="batch-1a",
            attempt_no=1,
            parent="batch-1",
        )
    )
    assert split.parent_request_id == "batch-1"
    assert len(ledger.list_attempts("book-1")) == 3
    assert ledger.summary("book-1")[0].pending_units == 9 * U // 10


def test_cache_hit_event_is_idempotent_and_not_a_physical_attempt(ledger):
    event = CacheHitEvent(
        event_id="hit-1",
        book_id="book-1",
        run_id="run-1",
        logical_request_id="batch-1",
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        created_utc="2026-12-15T00:00:00Z",
    )
    assert ledger.record_cache_hit(event) is True
    assert ledger.record_cache_hit(event) is False
    duplicate_key = CacheHitEvent(
        event_id="hit-2",
        book_id="book-1",
        run_id="run-1",
        logical_request_id="batch-1",
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        created_utc="2026-12-15T00:00:01Z",
    )
    assert ledger.record_cache_hit(duplicate_key) is False
    assert ledger.list_attempts("book-1") == []


def test_adjustments_and_currency_isolation(ledger):
    attempt = ledger.reserve(_request("att-1"))
    ledger.finalize(
        attempt.attempt_id,
        state=STATE_METERED,
        meter_source="provider_usage",
        cost_units=10 * U,
    )
    adjustment = UsageAdjustment(
        adjustment_id="adj-1",
        book_id="book-1",
        currency="CNY",
        attempt_id=attempt.attempt_id,
        delta_units=-2 * U,
        reason="statement correction",
        created_utc="2026-12-15T01:00:00Z",
    )
    assert ledger.add_adjustment(adjustment) == adjustment
    assert ledger.add_adjustment(adjustment) == adjustment
    usd = ledger.reserve(
        _request(
            "att-usd",
            logical="logical-usd",
            currency="USD",
            price_id="",
            reserved_units=5 * U,
        )
    )
    ledger.finalize(
        usd.attempt_id,
        state=STATE_METERED,
        meter_source="provider_usage",
        cost_units=5 * U,
    )
    summary = {item.currency: item for item in ledger.summary("book-1")}
    assert summary["CNY"].metered_units == 10 * U
    assert summary["CNY"].adjustments_units == -2 * U
    assert summary["CNY"].spent_units == 8 * U
    assert summary["USD"].spent_units == 5 * U
    assert ledger.list_attempts("book-1", run_id="missing") == []


def test_budget_conditional_revision_and_status(ledger):
    policy = ledger.set_budget("book-1", "CNY", 100 * U, expected_revision=0)
    assert policy.policy_revision == 1
    assert policy.mode == BUDGET_MODE_STRICT
    with pytest.raises(LedgerConflict):
        ledger.set_budget("book-1", "CNY", 50 * U, expected_revision=0)
    second = ledger.set_budget("book-1", "CNY", 50 * U, expected_revision=1)
    assert second.policy_revision == 2
    assert ledger.get_budget("book-1", "CNY") == second
    status = ledger.budget_status("book-1", "CNY")
    assert status.limit_units == 50 * U
    assert status.remaining_units == 50 * U


def _seed_spend(ledger, units: int, attempt_id: str = "att-spent") -> None:
    request = _request(attempt_id, logical=f"logical-{attempt_id}", reserved_units=units)
    attempt = ledger.reserve(request)
    ledger.mark_sent(attempt.attempt_id)
    ledger.finalize(
        attempt.attempt_id,
        state=STATE_METERED,
        meter_source="provider_usage",
        cost_units=units,
    )


@pytest.mark.parametrize("backend", ["sqlite"])
def test_two_threads_competing_for_one_budget_have_one_winner(tmp_path, backend):
    ledger = SqliteUsageLedger(tmp_path / "accounting", clock=lambda: "2026-12-15T00:00:00Z")
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    _seed_spend(ledger, 60 * U // 100)
    ledger.set_budget("book-1", "CNY", U, mode=BUDGET_MODE_STRICT)

    barrier = threading.Barrier(3)
    outcomes: list[str] = []
    attempts: list[str] = []
    lock = threading.Lock()

    def worker(suffix: str) -> None:
        barrier.wait()
        try:
            attempt = ledger.reserve(
                _request(
                    f"att-{suffix}",
                    logical=f"logical-{suffix}",
                    reserved_units=30 * U // 100,
                ),
                budget_mode=BUDGET_MODE_STRICT,
            )
        except BudgetDenied:
            with lock:
                outcomes.append("denied")
        else:
            with lock:
                outcomes.append("ok")
                attempts.append(attempt.attempt_id)

    threads = [
        threading.Thread(target=worker, args=("a",)),
        threading.Thread(target=worker, args=("b",)),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)
    assert sorted(outcomes) == ["denied", "ok"]
    assert len(attempts) == 1
    # Actual cost is lower than reservation: the denied request can now proceed.
    ledger.finalize(
        attempts[0],
        state=STATE_METERED,
        meter_source="provider_usage",
        cost_units=8 * U // 100,
    )
    status = ledger.budget_status("book-1", "CNY")
    assert status.spent_units == 68 * U // 100
    assert status.held_units == 0
    retry = ledger.reserve(
        _request("att-c", logical="logical-c", reserved_units=30 * U // 100),
        budget_mode=BUDGET_MODE_STRICT,
    )
    assert retry.state == "reserved"
    status = ledger.budget_status("book-1", "CNY")
    assert status.committed_units == 98 * U // 100
    assert status.remaining_units == 2 * U // 100


def test_reopen_keeps_pending_unknown_and_price_snapshot(tmp_path):
    path = tmp_path / "accounting"
    first = SqliteUsageLedger(path, clock=lambda: "2026-12-15T00:00:00Z")
    first.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    sent = first.reserve(_request("att-sent"))
    first.mark_sent(sent.attempt_id)
    unknown = first.reserve(_request("att-unknown", logical="logical-unknown"))
    first.mark_sent(unknown.attempt_id)
    first.finalize(unknown.attempt_id, state=STATE_UNKNOWN, meter_source="lost")

    reopened = SqliteUsageLedger(path)
    attempts = {attempt.attempt_id: attempt for attempt in reopened.list_attempts("book-1")}
    assert attempts["att-sent"].state == STATE_SENT
    assert attempts["att-sent"].reserved_units == 3 * U // 10
    assert attempts["att-unknown"].state == STATE_UNKNOWN
    status = reopened.budget_status("book-1", "CNY")
    assert status.held_units == 6 * U // 10
    # Duplicate price snapshot is idempotent; changed rates under same id conflict.
    reopened.record_price_snapshot(PRICE, captured_utc="2026-12-16T00:00:00Z")
    with pytest.raises(LedgerConflict):
        reopened.record_price_snapshot(
            PriceScheme(
                price_id=PRICE.price_id,
                provider=PRICE.provider,
                endpoint_id=PRICE.endpoint_id,
                model=PRICE.model,
                currency=PRICE.currency,
                input_price_per_million=Decimal("9"),
                cached_input_price_per_million=PRICE.cached_input_price_per_million,
                output_price_per_million=PRICE.output_price_per_million,
            ),
            captured_utc="2026-12-16T00:00:00Z",
        )
    late = reopened.finalize(
        "att-unknown",
        state=STATE_METERED,
        meter_source="late_usage",
        cost_units=12 * U // 100,
    )
    assert late.state == STATE_METERED
    assert reopened.budget_status("book-1", "CNY").held_units == 3 * U // 10


def test_future_schema_and_corrupt_database_are_not_overwritten(tmp_path):
    ledger_dir = tmp_path / "accounting"
    ledger_dir.mkdir()
    db_path = ledger_dir / "usage.sqlite3"
    connection = sqlite3.connect(db_path)
    connection.execute("CREATE TABLE future_table (id INTEGER PRIMARY KEY)")
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()
    before = db_path.read_bytes()
    ledger = SqliteUsageLedger(ledger_dir)
    with pytest.raises(LedgerVersionError):
        ledger.list_attempts("book-1")
    with pytest.raises(LedgerVersionError):
        ledger.reserve(_request())
    assert db_path.read_bytes() == before

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    corrupt_path = corrupt_dir / "usage.sqlite3"
    corrupt_path.write_bytes(b"not a sqlite database")
    corrupt = SqliteUsageLedger(corrupt_dir)
    with pytest.raises(LedgerUnavailableError):
        corrupt.summary("book-1")
    with pytest.raises(LedgerUnavailableError):
        corrupt.reserve(_request())


def test_unwritable_ledger_surfaces_clear_error(tmp_path):
    target = tmp_path / "accounting" / "usage.sqlite3"
    target.mkdir(parents=True)
    ledger = SqliteUsageLedger(tmp_path / "accounting")
    with pytest.raises(LedgerUnavailableError):
        ledger.reserve(_request(price_id="", currency="CNY"))


def test_reservation_estimate_and_provider_usage_normalization():
    reserved = estimate_reservation(
        PRICE,
        input_tokens=100_000,
        max_output_tokens=40_000,
    )
    assert reserved == 44 * U // 100  # cached part unknown -> all input at normal price
    amounts = usage_from_provider(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "completion_tokens_details": {"reasoning_tokens": 50},
            "prompt_tokens_details": {"cached_tokens": 300},
        }
    )
    assert amounts == UsageAmounts(input_tokens=1000, cached_tokens=300, output_tokens=200)
    assert amounts is not None
    assert provider_cost_units(PRICE, amounts) == cost_units_for(amounts)
    assert usage_from_provider({"prompt_tokens": 10}) is None
    assert usage_from_provider({"prompt_tokens": True, "completion_tokens": 1}) is None
    with pytest.raises(PricingError):
        estimate_reservation(None, input_tokens=1, max_output_tokens=1)


def cost_units_for(amounts: UsageAmounts) -> int:
    from src.domain.pricing import calculate_cost, cost_to_units

    return cost_to_units(
        calculate_cost(
            PRICE,
            input_tokens=amounts.input_tokens,
            cached_input_tokens=amounts.cached_tokens,
            output_tokens=amounts.output_tokens,
        ).total_cost
    )
