"""C3 optional budget reminder and strict admission tests."""

from __future__ import annotations

import threading
from decimal import Decimal

import pytest

from src.application.spend_control import evaluate_spend, reserve_with_control
from src.application.usage_ledger import (
    BUDGET_MODE_OFF,
    BUDGET_MODE_REMIND,
    BUDGET_MODE_STRICT,
    STATE_METERED,
    LedgerError,
    MemoryUsageLedger,
    ReserveRequest,
    UsageAmounts,
    provider_cost_units,
)
from src.domain.pricing import PriceScheme
from src.infrastructure.sqlite_usage_ledger import SqliteUsageLedger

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
)


def _request(attempt_id: str = "att-1", reserved_units: int = 30 * U // 100) -> ReserveRequest:
    return ReserveRequest(
        attempt_id=attempt_id,
        book_id="book-1",
        run_id="run-1",
        logical_request_id=f"logical-{attempt_id}",
        attempt_no=1,
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        price_id=PRICE.price_id,
        currency="CNY",
        reserved_units=reserved_units,
        started_utc="2026-12-15T00:00:00Z",
    )


def _seed(ledger, units: int) -> None:
    attempt = ledger.reserve(_request("att-seed", reserved_units=units))
    ledger.mark_sent(attempt.attempt_id)
    ledger.finalize(
        attempt.attempt_id,
        state=STATE_METERED,
        meter_source="provider_usage",
        cost_units=units,
    )


def test_budget_control_is_off_by_default():
    ledger = MemoryUsageLedger()
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    ledger.set_budget("book-1", "CNY", U, mode=BUDGET_MODE_STRICT)
    _seed(ledger, 95 * U // 100)
    check = evaluate_spend(ledger, "book-1", "CNY", 30 * U // 100, mode=BUDGET_MODE_OFF)
    assert check.allowed and not check.warning
    attempt, check = reserve_with_control(ledger, _request(), scheme=PRICE, mode=BUDGET_MODE_OFF)
    assert attempt is not None
    assert check.allowed


def test_remind_mode_warns_but_allows_and_strict_blocks_without_insert():
    ledger = MemoryUsageLedger()
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    ledger.set_budget("book-1", "CNY", U, mode=BUDGET_MODE_STRICT)
    _seed(ledger, 60 * U // 100)

    reminder = evaluate_spend(ledger, "book-1", "CNY", 50 * U // 100, mode=BUDGET_MODE_REMIND)
    assert reminder.allowed
    assert reminder.warning
    assert reminder.reason_code == "over_limit_reminder"

    threshold = evaluate_spend(ledger, "book-1", "CNY", 25 * U // 100, mode=BUDGET_MODE_REMIND)
    assert threshold.allowed and threshold.warning
    assert threshold.reason_code == "threshold_reminder"

    attempt, check = reserve_with_control(
        ledger,
        _request(reserved_units=50 * U // 100),
        scheme=PRICE,
        mode=BUDGET_MODE_STRICT,
    )
    assert attempt is None
    assert not check.allowed
    assert check.reason_code == "budget_exceeded"
    attempts = ledger.list_attempts("book-1")
    assert len(attempts) == 1  # denied reservation was not inserted


def test_strict_mode_requires_price_and_ledger():
    ledger = MemoryUsageLedger()
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    attempt, check = reserve_with_control(ledger, _request(), scheme=None, mode=BUDGET_MODE_STRICT)
    assert attempt is None
    assert check.reason_code == "price_missing"
    assert ledger.list_attempts("book-1") == []

    attempt, check = reserve_with_control(None, _request(), scheme=PRICE, mode=BUDGET_MODE_STRICT)
    assert attempt is None
    assert check.reason_code == "ledger_unavailable"

    # Off/remind mode degrades statistics without blocking the request.
    attempt, check = reserve_with_control(None, _request(), scheme=PRICE, mode=BUDGET_MODE_REMIND)
    assert attempt is None
    assert check.allowed
    assert check.warning


def test_ledger_failure_degrades_in_remind_but_blocks_in_strict():
    class BrokenLedger:
        def budget_status(self, *_args, **_kwargs):
            raise LedgerError("disk full")

        def reserve(self, *_args, **_kwargs):
            raise LedgerError("disk full")

    attempt, check = reserve_with_control(
        BrokenLedger(), _request(), scheme=PRICE, mode=BUDGET_MODE_REMIND
    )
    assert attempt is None
    assert check.allowed and check.warning
    assert check.reason_code == "ledger_unavailable"

    attempt, check = reserve_with_control(
        BrokenLedger(), _request(), scheme=PRICE, mode=BUDGET_MODE_STRICT
    )
    assert attempt is None
    assert not check.allowed
    assert check.reason_code == "ledger_unavailable"


def test_two_windows_strict_limit_race(tmp_path):
    ledger = SqliteUsageLedger(tmp_path / "accounting")
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    _seed(ledger, 60 * U // 100)
    ledger.set_budget("book-1", "CNY", U, mode=BUDGET_MODE_STRICT)
    barrier = threading.Barrier(3)
    results: list[str] = []
    lock = threading.Lock()

    def worker(suffix: str) -> None:
        barrier.wait()
        attempt, check = reserve_with_control(
            ledger,
            _request(f"att-{suffix}", 30 * U // 100),
            scheme=PRICE,
            mode=BUDGET_MODE_STRICT,
        )
        with lock:
            results.append("ok" if attempt is not None else check.reason_code)

    threads = [
        threading.Thread(target=worker, args=("a",)),
        threading.Thread(target=worker, args=("b",)),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)
    assert sorted(results) == ["budget_exceeded", "ok"]


def test_lost_request_keeps_reservation_and_late_usage_reconciles(tmp_path):
    ledger = SqliteUsageLedger(tmp_path / "accounting")
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    ledger.set_budget("book-1", "CNY", U, mode=BUDGET_MODE_STRICT)
    _seed(ledger, 60 * U // 100)
    attempt, check = reserve_with_control(
        ledger, _request("att-lost"), scheme=PRICE, mode=BUDGET_MODE_STRICT
    )
    assert attempt is not None and check.allowed
    ledger.mark_sent(attempt.attempt_id)
    ledger.finalize(attempt.attempt_id, state="unknown", meter_source="connection_lost")
    status = ledger.budget_status("book-1", "CNY")
    assert status.spent_units == 60 * U // 100
    assert status.held_units == 30 * U // 100
    assert status.committed_units == 90 * U // 100

    blocked, denied = reserve_with_control(
        ledger, _request("att-next"), scheme=PRICE, mode=BUDGET_MODE_STRICT
    )
    assert blocked is None
    assert denied.reason_code == "budget_exceeded"

    ledger.finalize(
        attempt.attempt_id,
        state=STATE_METERED,
        meter_source="late_usage",
        amounts=UsageAmounts(input_tokens=10, cached_tokens=0, output_tokens=5),
        cost_units=8 * U // 100,
    )
    status = ledger.budget_status("book-1", "CNY")
    assert status.held_units == 0
    assert status.spent_units == 68 * U // 100
    allowed, check = reserve_with_control(
        ledger, _request("att-next"), scheme=PRICE, mode=BUDGET_MODE_STRICT
    )
    assert allowed is not None and check.allowed


def test_base_api_records_provider_usage_in_ledger():
    import httpx

    from src.api.base_api import BaseAPI
    from src.application.usage_ledger import UsageAccountingContext, usage_from_provider

    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        body = (
            'data: {"choices":[{"delta":{"content":"[LINE_001]你好"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":100,"completion_tokens":20,'
            '"prompt_tokens_details":{"cached_tokens":10}}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    api = BaseAPI(
        {
            "provider": "example",
            "model_name": "demo-model",
            "base_url": "https://api.example.com/v1",
            "api_key": "test",
            "enable_cache": False,
            "enable_stream": True,
            "stream_include_usage": True,
            "api_max_attempts": 1,
        }
    )
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    ledger = MemoryUsageLedger()
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    context = UsageAccountingContext(
        ledger=ledger,
        book_id="book-1",
        run_id="run-1",
        logical_request_id="logical-1",
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        price_scheme=PRICE,
    )
    try:
        result = api.translate_stream_enhanced(
            "[LINE_001]hello",
            None,
            {"provider": "example", "target_language": "中文", "model_name": "demo-model"},
            usage_context=context,
        )
    finally:
        api.close()
    assert result == "[LINE_001]你好"
    attempts = ledger.list_attempts("book-1")
    assert calls == 1
    assert len(attempts) == 1
    attempt = attempts[0]
    assert attempt.state == STATE_METERED
    assert attempt.meter_source == "provider_usage"
    assert attempt.input_tokens == 100
    assert attempt.cached_tokens == 10
    assert attempt.output_tokens == 20
    amounts = usage_from_provider(
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 10},
        }
    )
    assert amounts is not None
    assert attempt.cost_units == provider_cost_units(PRICE, amounts)
    assert ledger.summary("book-1")[0].metered_units == attempt.cost_units


def test_base_api_estimated_unknown_and_strict_block_before_send():
    import httpx

    from src.api.base_api import BaseAPI
    from src.application.usage_ledger import UsageAccountingContext
    from src.domain.errors import TranslationRequestError

    stream_body = (
        'data: {"choices":[{"delta":{"content":"[LINE_001]ok"},"finish_reason":"stop"}]}\n\n'
        "data: [DONE]\n\n"
    )
    calls = 0

    def no_usage_handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, text=stream_body)

    def _api(handler):
        api = BaseAPI(
            {
                "provider": "example",
                "model_name": "demo-model",
                "base_url": "https://api.example.com/v1",
                "api_key": "test",
                "enable_cache": False,
                "enable_stream": True,
                "api_max_attempts": 1,
            }
        )
        api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
        return api

    ledger = MemoryUsageLedger()
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")
    context = UsageAccountingContext(
        ledger=ledger,
        book_id="book-1",
        run_id="run-1",
        logical_request_id="logical-no-usage",
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        price_scheme=PRICE,
    )
    api = _api(no_usage_handler)
    try:
        result = api.translate_stream_enhanced(
            "[LINE_001]hello",
            None,
            {"provider": "example", "target_language": "中文", "model_name": "demo-model"},
            usage_context=context,
        )
    finally:
        api.close()
    assert result == "[LINE_001]ok"
    attempt = ledger.list_attempts("book-1")[0]
    assert attempt.state == "estimated"
    assert attempt.meter_source == "local_estimate"
    assert attempt.cost_units is not None

    def offline_handler(request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("offline", request=request)

    offline_context = UsageAccountingContext(
        ledger=ledger,
        book_id="book-1",
        run_id="run-2",
        logical_request_id="logical-offline",
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        price_scheme=PRICE,
    )
    api = _api(offline_handler)
    try:
        with pytest.raises(TranslationRequestError):
            api.translate_stream_enhanced(
                "[LINE_001]hello",
                None,
                {"provider": "example", "target_language": "中文", "model_name": "demo-model"},
                usage_context=offline_context,
            )
    finally:
        api.close()
    unknown = ledger.list_attempts("book-1", run_id="run-2")[0]
    assert unknown.state == "unknown"
    assert unknown.reserved_units > 0
    assert ledger.budget_status("book-1", "CNY").held_units == unknown.reserved_units

    ledger.set_budget("book-1", "CNY", 0, mode=BUDGET_MODE_STRICT)
    before_calls = calls
    strict_context = UsageAccountingContext(
        ledger=ledger,
        book_id="book-1",
        run_id="run-3",
        logical_request_id="logical-strict",
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        price_scheme=PRICE,
        budget_mode=BUDGET_MODE_STRICT,
    )
    api = _api(no_usage_handler)
    try:
        with pytest.raises(TranslationRequestError) as error:
            api.translate_stream_enhanced(
                "[LINE_001]hello",
                None,
                {"provider": "example", "target_language": "中文", "model_name": "demo-model"},
                usage_context=strict_context,
            )
    finally:
        api.close()
    assert calls == before_calls
    assert ledger.list_attempts("book-1", run_id="run-3") == []
    assert "预算" in str(error.value)


def test_base_api_local_cache_hit_is_recorded_separately(tmp_path):
    import sqlite3

    import httpx

    from src.api.base_api import BaseAPI
    from src.application.usage_ledger import UsageAccountingContext
    from src.infrastructure.sqlite_usage_ledger import SqliteUsageLedger

    ledger = SqliteUsageLedger(tmp_path / "accounting")
    ledger.record_price_snapshot(PRICE, captured_utc="2026-12-15T00:00:00Z")

    def should_not_send(request):
        raise AssertionError("cache hit must not hit the network")

    api = BaseAPI(
        {
            "provider": "example",
            "model_name": "demo-model",
            "base_url": "https://api.example.com/v1",
            "api_key": "test",
            "enable_cache": True,
            "cache_config": {"max_entries": 10, "ttl_hours": 24},
            "enable_stream": True,
            "api_max_attempts": 1,
        }
    )
    api._current_client = httpx.Client(transport=httpx.MockTransport(should_not_send))
    cache_context = {
        "provider": "example",
        "target_language": "中文",
        "model_name": "demo-model",
    }
    assert api.cache is not None
    api.cache.set("[LINE_001]hello", "[LINE_001]缓存译文", cache_context)
    context = UsageAccountingContext(
        ledger=ledger,
        book_id="book-1",
        run_id="run-1",
        logical_request_id="logical-cache",
        feature="text_translation",
        origin="editor",
        model_id="demo-model",
        price_scheme=PRICE,
    )
    replayed: list[str] = []
    try:
        result = api.translate_stream_enhanced(
            "[LINE_001]hello",
            replayed.append,
            cache_context,
            usage_context=context,
        )
    finally:
        api.close()
    assert result == "[LINE_001]缓存译文"
    assert replayed == ["[LINE_001]缓存译文"]
    assert ledger.list_attempts("book-1") == []
    connection = sqlite3.connect(ledger.path)
    try:
        count = connection.execute("SELECT COUNT(*) FROM usage_cache_hit").fetchone()[0]
    finally:
        connection.close()
    assert count == 1
