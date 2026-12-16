"""C1 price/cost preview tests."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from src.application.cost_preview import build_cost_preview, format_cost_preview
from src.application.glossary_runtime import build_snapshot
from src.core.smart_cache import SmartCache
from src.domain.glossary import GlossaryRule
from src.domain.pricing import (
    CostBreakdown,
    PriceScheme,
    PricingError,
    calculate_cost,
    configured_price_scheme,
    cost_to_units,
    cost_units_ceil,
    format_cost,
    format_price,
    parse_price,
    units_to_cost,
)
from src.domain.project import TranslationProject
from src.domain.translation import TranslationOptions


def _project(source, target=None) -> TranslationProject:
    target = target if target is not None else [""] * len(source)
    return TranslationProject(
        project_id="book-1",
        source_path="vol1.txt",
        source_fingerprint="fp",
        file_type="txt",
        mapping_dir="",
        original_lines=list(source),
        translated_lines=list(target),
    )


def _scheme(**overrides) -> PriceScheme:
    values = {
        "price_id": "demo-chat-v1",
        "provider": "example",
        "endpoint_id": "ep_demo",
        "model": "demo-model",
        "currency": "CNY",
        "input_price_per_million": Decimal("2.00"),
        "cached_input_price_per_million": Decimal("0.50"),
        "output_price_per_million": Decimal("6.00"),
        "image_per_unit": None,
        "valid_from_utc": "2026-12-01T00:00:00Z",
    }
    values.update(overrides)
    return PriceScheme(**values)  # type: ignore[arg-type]


def test_hand_calculation_matches_guide_example():
    breakdown = calculate_cost(
        _scheme(),
        input_tokens=100_000,
        cached_input_tokens=20_000,
        output_tokens=40_000,
    )
    assert breakdown.regular_input_tokens == 80_000
    assert breakdown.regular_input_cost == Decimal("0.16")
    assert breakdown.cached_input_cost == Decimal("0.01")
    assert breakdown.output_cost == Decimal("0.24")
    assert breakdown.total_cost == Decimal("0.41")
    assert isinstance(breakdown, CostBreakdown)


def test_cached_tokens_semantics_and_free_price():
    # Provider input_tokens excluding cached part: cached tokens are added as separate.
    breakdown = calculate_cost(
        _scheme(),
        input_tokens=80_000,
        cached_input_tokens=20_000,
        output_tokens=40_000,
        input_includes_cached=False,
    )
    assert breakdown.regular_input_tokens == 80_000
    assert breakdown.total_cost == Decimal("0.41")

    # Blank cached price is unknown, never free: bill cached at normal input price.
    unknown_cache = calculate_cost(
        _scheme(cached_input_price_per_million=None),
        input_tokens=100_000,
        cached_input_tokens=20_000,
        output_tokens=40_000,
    )
    assert unknown_cache.cached_input_cost == Decimal("0")
    assert unknown_cache.regular_input_tokens == 100_000
    assert unknown_cache.total_cost == Decimal("0.44")

    # Explicit zero cached price is deliberately free.
    free_cache = calculate_cost(
        _scheme(cached_input_price_per_million=Decimal("0")),
        input_tokens=100_000,
        cached_input_tokens=20_000,
        output_tokens=40_000,
    )
    assert free_cache.total_cost == Decimal("0.40")

    free_scheme = _scheme(
        input_price_per_million=Decimal("0"),
        cached_input_price_per_million=Decimal("0"),
        output_price_per_million=Decimal("0"),
    )
    assert calculate_cost(free_scheme, input_tokens=10, output_tokens=5).total_cost == Decimal("0")


def test_money_units_and_decimal_validation():
    assert parse_price("2.00") == Decimal("2.00")
    assert format_price(parse_price("2.00")) == "2"
    assert format_price(Decimal("0.000001")) == "0.000001"
    assert units_to_cost(cost_to_units(Decimal("0.41"))) == Decimal("0.41")
    assert cost_units_ceil(Decimal("0.0000000000001")) == 1
    assert format_cost(None, "CNY") == "价格未配置"
    with pytest.raises(PricingError):
        parse_price("-1")
    with pytest.raises(PricingError):
        parse_price("NaN")
    with pytest.raises(PricingError):
        parse_price(True)
    with pytest.raises(PricingError):
        calculate_cost(
            _scheme(),
            input_tokens=10,
            cached_input_tokens=11,
            output_tokens=1,
        )


def test_price_scheme_mapping_round_trip_and_config_resolution():
    scheme = _scheme()
    parsed = PriceScheme.from_mapping(
        {
            **scheme.to_dict(),
            "input_price_per_million": "2.00",
            "output_price_per_million": "6.00",
        }
    )
    assert parsed == scheme
    assert parsed.to_dict()["schema_version"] == 1
    with pytest.raises(PricingError):
        PriceScheme.from_mapping({**scheme.to_dict(), "currency": ""})
    with pytest.raises(PricingError):
        PriceScheme.from_mapping({**scheme.to_dict(), "schema_version": 2})
    with pytest.raises(PricingError):
        PriceScheme.from_mapping({**scheme.to_dict(), "image_per_unit": "-0.1"})

    base = {
        "provider": "example",
        "model_name": "demo-model",
        "base_url": "https://example.invalid/v1?key=secret",
        "input_price_per_million": 2.0,
        "output_price_per_million": 6.0,
        "price_currency": "cny",
    }
    configured = configured_price_scheme(base)
    assert configured is not None
    assert configured.currency == "CNY"
    assert "secret" not in configured.price_id
    assert configured.price_id.startswith("cfg-")
    assert configured_price_scheme({**base, "input_price_per_million": None}) is None
    assert configured_price_scheme({**base, "price_currency": ""}) is None
    assert configured_price_scheme({**base, "output_price_per_million": -1}) is None


def test_preview_uses_config_price_and_never_leaks_text():
    project = _project(["Hero says hello.", "Second line here."])
    options = TranslationOptions(target_language="中文", model_name="demo-model", batch_size=20)
    api_config = {
        "provider": "example",
        "model_name": "demo-model",
        "base_url": "https://example.invalid/v1",
        "input_price_per_million": "2.00",
        "cached_input_price_per_million": "0.50",
        "output_price_per_million": "6.00",
        "price_currency": "CNY",
    }
    preview = build_cost_preview(
        project,
        options,
        action="补译",
        provider="example",
        api_config=api_config,
        base_prompt="translate faithfully",
    )
    assert preview.pending_lines == 2
    assert preview.estimated_requests == 1
    assert preview.estimated_input_tokens > 0
    assert preview.estimated_output_tokens > 0
    assert preview.confirmable_cache_hits == 0
    assert preview.price_configured
    assert preview.currency == "CNY"
    assert (
        preview.estimated_cost
        == calculate_cost(
            _scheme(price_id=preview.price_id),
            input_tokens=preview.billable_input_tokens,
            output_tokens=preview.billable_output_tokens,
        ).total_cost
    )
    assert preview.cost_low <= preview.estimated_cost <= preview.cost_high
    assert "Hero says hello." not in json.dumps(preview.to_dict(), ensure_ascii=False)
    text = format_cost_preview(preview)
    assert "费用预估" in text
    assert "非账单" in text
    assert "Hero says hello." not in text


def test_preview_missing_price_is_unknown_not_zero():
    project = _project(["hello"])
    options = TranslationOptions(target_language="中文", model_name="demo-model")
    preview = build_cost_preview(
        project,
        options,
        provider="example",
        api_config={
            "provider": "example",
            "model_name": "demo-model",
            "base_url": "https://example.invalid/v1",
        },
    )
    assert preview.estimated_cost is None
    assert preview.price_configured is False
    assert preview.price_note == "价格未配置"
    assert "价格未配置" in format_cost_preview(preview)
    assert "0.0000" not in format_cost_preview(preview)


def test_preview_explicit_zero_price_is_free_and_mismatch_is_unknown():
    project = _project(["hello"])
    options = TranslationOptions(target_language="中文", model_name="demo-model")
    api_config = {
        "provider": "example",
        "model_name": "demo-model",
        "base_url": "https://example.invalid/v1",
        "input_price_per_million": "0",
        "output_price_per_million": "0",
        "price_currency": "USD",
    }
    preview = build_cost_preview(project, options, provider="example", api_config=api_config)
    assert preview.estimated_cost == Decimal("0")
    assert preview.price_configured is True

    mismatched = build_cost_preview(
        project,
        options,
        provider="other-provider",
        api_config=api_config,
        price_scheme=_scheme(),
    )
    assert mismatched.price_configured is False
    assert "不匹配" in mismatched.price_note


def test_preview_confirmable_cache_hit_discounts_without_claiming_unknown():
    project = _project(["hello", "world"])
    options = TranslationOptions(target_language="中文", model_name="demo-model")
    api_config = {
        "provider": "example",
        "model_name": "demo-model",
        "base_url": "https://example.invalid/v1",
        "input_price_per_million": "2",
        "output_price_per_million": "6",
        "price_currency": "CNY",
    }
    plain = build_cost_preview(project, options, provider="example", api_config=api_config)
    cached = build_cost_preview(
        project,
        options,
        provider="example",
        api_config=api_config,
        cache_probe=lambda _text, _context: True,
    )
    assert plain.confirmable_cache_hits == 0
    assert "缓存命中未核实" in plain.uncovered_items
    assert cached.confirmable_cache_hits == 1
    assert cached.billable_input_tokens == 0
    assert cached.billable_output_tokens == 0
    assert cached.estimated_cost == Decimal("0")
    # The raw planned estimate still reports the full planned totals.
    assert cached.estimated_input_tokens == plain.estimated_input_tokens
    assert cached.estimated_input_tokens > 0


def test_cache_probe_has_no_stats_or_lru_side_effects():
    cache = SmartCache(max_entries=2, ttl_hours=24)
    cache.set("first", "one", {"k": 1})
    cache.set("second", "two", {"k": 2})
    stats_before = cache.get_stats()
    assert cache.probe("first", {"k": 1}) is True
    assert cache.probe("missing", {"k": 1}) is False
    assert cache.get_stats() == stats_before
    # Probe must not make the probed item most-recently-used.
    cache.set("third", "three", {"k": 3})
    assert cache.get("first", {"k": 1}) is None
    assert cache.get("second", {"k": 2}) == "two"


def test_preview_counts_dynamic_glossary_and_plan_digest_changes():
    project = _project(["Hero arrives with a very long sword."])
    options = TranslationOptions(target_language="中文", model_name="demo-model")
    api_config = {
        "provider": "example",
        "model_name": "demo-model",
        "base_url": "https://example.invalid/v1",
    }
    snapshot = build_snapshot(
        target_language="中文",
        rules=[GlossaryRule("Hero", "英雄", "中文")],
    )
    without = build_cost_preview(
        project,
        options,
        provider="example",
        api_config=api_config,
        glossary_terms_count=1,
    )
    with_glossary = build_cost_preview(
        project,
        options,
        provider="example",
        api_config=api_config,
        glossary_snapshot=snapshot,
        glossary_terms_count=1,
    )
    assert without.dynamic_glossary_included is False
    assert "未含动态术语" in without.uncovered_items
    assert with_glossary.dynamic_glossary_included is True
    assert with_glossary.estimated_input_tokens > without.estimated_input_tokens

    changed_project = _project(["Hero arrives with a very long sword!"])
    changed = build_cost_preview(
        changed_project,
        options,
        provider="example",
        api_config=api_config,
        glossary_snapshot=snapshot,
        glossary_terms_count=1,
    )
    assert changed.plan_digest != with_glossary.plan_digest

    selected = build_cost_preview(
        _project(["first line", "second line"]),
        options,
        provider="example",
        api_config=api_config,
        selected_indices=[1],
    )
    assert selected.pending_lines == 1
    assert (
        selected.plan_digest
        != build_cost_preview(
            _project(["first line", "second line"]),
            options,
            provider="example",
            api_config=api_config,
            selected_indices=[0],
        ).plan_digest
    )


def test_main_window_preflight_builds_cost_preview_without_writing_ledger(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from src.application.usage_ledger import STATE_METERED, ReserveRequest
    from src.ui.main_window import MainWindow

    api_config = {
        "provider": "example",
        "model_name": "demo-model",
        "base_url": "https://example.invalid/v1",
        "temperature": 0.3,
        "input_price_per_million": "2.00",
        "cached_input_price_per_million": "0.50",
        "output_price_per_million": "6.00",
        "price_currency": "CNY",
    }
    app_config = {
        "target_language": "中文",
        "batch_lines": 20,
        "preflight_confirm_warnings": True,
        "budget_control_mode": "off",
    }

    class Config:
        def get_app_config(self):
            return app_config

        def get_api_config(self, *, load_secret=False):
            assert load_secret is False
            return api_config

    project = _project(["hello world", "second line"])
    window = MainWindow.__new__(MainWindow)
    window._build_runtime_project = lambda: project
    window._glossary_pairs = lambda: ()
    window.config_manager = Config()
    window.root = object()
    window.storage_paths = SimpleNamespace(books_dir=tmp_path / "books")
    window._current_book_context = lambda: SimpleNamespace(book_id="book-1")
    window._book_glossary_store_for_state = lambda: None
    statuses: list[str] = []
    window.update_status = statuses.append
    dialogs: list[str] = []
    monkeypatch.setattr(
        "src.ui.main_window.messagebox.showerror",
        lambda *args, **kwargs: dialogs.append("error"),
    )
    monkeypatch.setattr(
        "src.ui.main_window.messagebox.askyesno",
        lambda *args, **kwargs: dialogs.append("warning") or True,
    )

    ledger = window._get_usage_ledger()
    scheme = configured_price_scheme(api_config)
    assert scheme is not None
    ledger.record_price_snapshot(scheme, captured_utc="2026-12-15T00:00:00Z")
    attempt = ledger.reserve(
        ReserveRequest(
            attempt_id="att-existing",
            book_id="book-1",
            run_id="run-1",
            logical_request_id="old",
            attempt_no=1,
            feature="text_translation",
            origin="editor",
            model_id="demo-model",
            price_id=scheme.price_id,
            currency="CNY",
            reserved_units=10**12,
            started_utc="2026-12-15T00:00:00Z",
        )
    )
    ledger.finalize(
        attempt.attempt_id,
        state=STATE_METERED,
        meter_source="provider_usage",
        cost_units=10**12,
    )

    assert window._run_preflight("full")
    preview = window._last_cost_preview
    assert preview is not None
    assert preview.price_configured
    assert preview.estimated_cost is not None
    assert preview.book_spent == Decimal("1")
    assert preview.book_spend_currency == "CNY"
    assert dialogs == []
    assert statuses and "估算" in statuses[-1]
    # Preview is read-only: no new attempts were inserted.
    assert len(ledger.list_attempts("book-1")) == 1


def test_main_window_strict_and_remind_budget_modes(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from src.ui.main_window import MainWindow

    api_config = {
        "provider": "example",
        "model_name": "demo-model",
        "base_url": "https://example.invalid/v1",
        "temperature": 0.3,
        "input_price_per_million": "2.00",
        "output_price_per_million": "6.00",
        "price_currency": "CNY",
    }
    app_config = {
        "target_language": "中文",
        "batch_lines": 20,
        "preflight_confirm_warnings": True,
    }

    class Config:
        def get_app_config(self):
            return app_config

        def get_api_config(self, *, load_secret=False):
            return api_config

    project = _project(["hello world", "second line"])
    window = MainWindow.__new__(MainWindow)
    window._build_runtime_project = lambda: project
    window._glossary_pairs = lambda: ()
    window.config_manager = Config()
    window.root = object()
    window.storage_paths = SimpleNamespace(books_dir=tmp_path / "books")
    window._current_book_context = lambda: SimpleNamespace(book_id="book-1")
    window._book_glossary_store_for_state = lambda: None
    window.update_status = lambda _message: None
    errors: list[str] = []
    dialogs: list[str] = []
    monkeypatch.setattr(
        "src.ui.main_window.messagebox.showerror",
        lambda *args, **kwargs: errors.append("error"),
    )
    monkeypatch.setattr(
        "src.ui.main_window.messagebox.askyesno",
        lambda *args, **kwargs: dialogs.append("warning") or False,
    )
    ledger = window._get_usage_ledger()
    scheme = configured_price_scheme(api_config)
    assert scheme is not None
    ledger.record_price_snapshot(scheme, captured_utc="2026-12-15T00:00:00Z")
    ledger.set_budget("book-1", "CNY", 0, mode="strict")

    app_config["budget_control_mode"] = "strict"
    assert not window._run_preflight("full")
    assert errors == ["error"]
    assert dialogs == []

    errors.clear()
    app_config["budget_control_mode"] = "remind"
    assert not window._run_preflight("full")
    assert dialogs == ["warning"]
    assert errors == []
