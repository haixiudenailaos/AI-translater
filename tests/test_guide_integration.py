"""Cross-feature acceptance with synthetic books and no provider connections."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from src.application.document_state_store import DocumentStateManifest, DocumentStateStore
from src.application.glossary_runtime import runtime_for_mapping_dir
from src.application.image_workflow import ImageWorkflow, book_id_for_mapping
from src.application.usage_ledger import AccountingBlocked, MemoryUsageLedger
from src.core.image_text_translator import ImageTextTranslator
from src.core.image_translator import ImageTranslator
from src.core.translator import TranslatorEngine
from src.domain.glossary import GlossaryRule
from tests.test_image_resume import _Config, _png, _write_images
from tests.test_quality_retranslation import _FakeController
from tests.test_quality_window import _acceptance_window, requires_display


@pytest.mark.parametrize("change", ["none", "row", "model", "session"])
def test_real_versions_across_quality_groups(monkeypatch, change):
    w = _acceptance_window()
    w._document.replace(["value 1", "value 2"], ["", ""])
    for i, language in enumerate(("en", "zh")):
        w._document.update_target(i, "错误 3", target_language=language)
    api = dict(
        model_name="model",
        provider="demo",
        input_price_per_million=2,
        output_price_per_million=4,
        price_currency="CNY",
    )
    w.config_manager.get_api_config = lambda **kw: dict(api)
    c = _FakeController(w._document, commit_map={0: "one 1", 1: "二 2"})
    w.translation_controller = c
    ask = Mock(return_value=True)
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", ask)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    report = w.run_quality_check()
    ok, reason = w.plan_quality_retranslation([f.key for f in report.findings])
    assert ok, reason
    assert len(c.calls) == 1
    if change == "row":
        w._document.update_target(1, "变化 5")
    elif change == "model":
        api["model_name"] = "other"
    elif change == "session":
        w.file_importer.session.session_id = "other"
    w._on_quality_retranslation_terminal(NS())
    assert len(c.calls) == (2 if change == "none" else 1)
    assert "CNY" in ask.call_args.args[1]


def test_series_without_book_glossary_uses_manifest_identity(tmp_path):
    book = "a" * 32
    DocumentStateStore.for_directory(tmp_path).publish_manifest(
        DocumentStateManifest(book, "b" * 32)
    )
    provider = Mock(return_value=[GlossaryRule("Alice", "爱丽丝", "zh")])
    runtime = runtime_for_mapping_dir(
        NS(get_glossary_rules=lambda language: ()), tmp_path, series_rules_provider=provider
    )
    assert runtime.snapshot("zh").rules == tuple(provider.return_value)
    provider.assert_called_once_with(book, "zh")
    assert book_id_for_mapping(tmp_path) == book


def test_strict_translation_without_ledger_cannot_dispatch():
    engine = TranslatorEngine.__new__(TranslatorEngine)
    run = NS(
        budget_mode="strict",
        book_id="book",
        model_name="demo",
        price_scheme=None,
        usage_feature="text",
        usage_origin="editor",
    )
    with pytest.raises(AccountingBlocked):
        context = engine._usage_context_for_transport(run, lambda **kwargs: None, 0)
        if context:
            context.begin_physical_attempt(1, input_tokens=100, max_output_tokens=100)


def setup_images(tmp_path, monkeypatch):
    _write_images(tmp_path, {"a": _png("red"), "b": _png("blue")})
    generate = Mock(return_value=NS(data=[NS(url="https://example.invalid/img.png")]))
    monkeypatch.setattr(
        ImageTranslator, "_get_client", lambda self: NS(images=NS(generate=generate))
    )
    monkeypatch.setattr(
        "src.core.image_utils.canonicalize_for_ark_image_generation",
        lambda data, mime: (data, mime),
    )
    monkeypatch.setattr(
        "src.core.image_utils.convert_to_png_bytes", lambda data, mime: (data, mime)
    )
    monkeypatch.setattr("src.core.image_translator._safe_download_image", lambda url: _png("green"))
    monkeypatch.setattr(
        ImageTextTranslator,
        "detect_text_in_image",
        lambda *a: dict(status="foreign_text", text_content="Text"),
    )
    t = ImageTextTranslator(_Config())
    t.usage_ledger = MemoryUsageLedger()
    return t, generate


def test_subset_counts_and_charge_reuse(tmp_path, monkeypatch):
    t, generate = setup_images(tmp_path, monkeypatch)
    t.process_all_images(str(tmp_path), "zh", skip_ocr=True)
    assert len(t.process_all_images(str(tmp_path), "zh", skip_ocr=True, only_paths=["b"])) == 2
    assert t.last_summary["failed"] == 0 and t.last_summary["translated"] == 1
    assert generate.call_count == 2
    assert len(t.usage_ledger.list_attempts(book_id_for_mapping(tmp_path))) == 2


def test_detection_only_never_generates(tmp_path, monkeypatch):
    t, generate = setup_images(tmp_path, monkeypatch)
    t.process_all_images(
        str(tmp_path), "zh", only_paths=["a"], force_ocr_paths=["a"], detection_only=True
    )
    generate.assert_not_called()


def test_pending_download_not_rebilled_on_disk_error(tmp_path, monkeypatch):
    t, generate = setup_images(tmp_path, monkeypatch)
    monkeypatch.setattr("src.core.image_translator.time.sleep", lambda *a: None)
    monkeypatch.setattr(
        "src.infrastructure.image_result_store.ImageResultStore.store_product",
        Mock(side_effect=OSError("disk full")),
    )
    t.process_all_images(str(tmp_path), "zh", skip_ocr=True, only_paths=["a"])
    assert generate.call_count == 1
    workflow = t._create_workflow(tmp_path, "zh")
    assert workflow.precheck("a", _png("red")).state == "pending_download"


def test_product_survives_interruption_before_ready_without_url(tmp_path, monkeypatch):
    from src.infrastructure.image_result_store import ImageResultStore

    t, generate = setup_images(tmp_path, monkeypatch)
    generate.return_value.data[0].url = "https://example.invalid/img.png?temporary=1"
    store_product = ImageResultStore.store_product

    def interrupted(*args):
        store_product(*args)
        raise OSError("interrupted after rename")

    with monkeypatch.context() as patch:
        patch.setattr(ImageResultStore, "store_product", staticmethod(interrupted))
        t.process_all_images(str(tmp_path), "zh", skip_ocr=True, only_paths=["a"])
    from src.application.image_workflow import ImageWorkflowService

    assert (
        ImageWorkflowService(tmp_path).list_items("zh", verify=False)[0].state == "pending_recovery"
    )
    download = Mock(side_effect=AssertionError("unexpected download"))
    monkeypatch.setattr("src.core.image_translator._safe_download_image", download)
    assert "a" in t.process_all_images(str(tmp_path), "zh", skip_ocr=True, only_paths=["a"])
    download.assert_not_called()
    assert generate.call_count == 1


def test_changed_image_model_never_reuses_adoption(tmp_path, monkeypatch):
    t, generate = setup_images(tmp_path, monkeypatch)
    t.process_all_images(str(tmp_path), "zh", skip_ocr=True, only_paths=["a"])
    changed = ImageWorkflow(tmp_path, target_language="zh", model="new")
    assert changed.precheck("a", _png("red")).state == "proceed"


def test_strict_generation_without_price_never_sends(tmp_path, monkeypatch):
    t, generate = setup_images(tmp_path, monkeypatch)
    t.config_manager.get_app_config = lambda: {"budget_control_mode": "strict"}
    t.process_all_images(str(tmp_path), "zh", skip_ocr=True)
    generate.assert_not_called()


@pytest.mark.parametrize("candidate", [True, False])
def test_auxiliary_cost_bound_to_original_book(tmp_path, candidate):
    w = _acceptance_window()
    w.storage_paths = NS(books_dir=tmp_path)
    w._book_context = NS(book_id="first")
    w.config_manager.is_api_configured = lambda: True
    seen = []

    def complete(prompt, *, system_prompt, temperature, usage_context):
        seen.append(usage_context)

    w.translator = NS(get=lambda: NS(api=NS(complete_auxiliary=complete)))
    request = w._candidate_ai_request_fn() if candidate else w._automatic_glossary_request_fn()
    w._book_context = NS(book_id="second")
    for _ in range(2):
        request("example") if candidate else request("example", "example")
    assert [c.book_id for c in seen] == ["first", "first"]
    assert seen[0].run_id == seen[1].run_id
    assert seen[0].logical_request_id != seen[1].logical_request_id


def test_quality_worker_error_releases_queue(monkeypatch):
    from src.ui.translation_controller import TranslationController

    w = _acceptance_window()
    w._document.replace(["value 1"], [""])
    w._document.update_target(0, "错误 3", target_language="zh")
    w.translation_controller = _FakeController(w._document)
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *args, **kw: True)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    report = w.run_quality_check()
    assert w.plan_quality_retranslation([f.key for f in report.findings])[0]
    c = TranslationController.__new__(TranslationController)
    c._current_mode = "quality_recheck"
    c._current_run_id = "run"
    c._retire_run = Mock()
    c._take_pending_result = Mock(return_value=None)
    c._handle_translation_failed = Mock()
    c._on_run_terminal = lambda result, mode: w._on_quality_retranslation_terminal(result)
    c._dispatch_terminal_event(NS(run_id="run", message="worker error"), is_failed=True)
    assert not w._quality_retranslation_busy
    assert len(w._last_quality_retranslation_report["failed"]) == 1


def test_download_recovery_and_fixed_cost_after_restart(tmp_path, monkeypatch):
    from decimal import Decimal

    from src.application.image_workflow import ImageWorkflowService
    from src.domain.pricing import units_to_cost
    from src.infrastructure.sqlite_usage_ledger import SqliteUsageLedger
    from src.ui.export_helpers import load_image_translation_result

    t, generate = setup_images(tmp_path, monkeypatch)
    book = book_id_for_mapping(tmp_path)
    t.usage_ledger = SqliteUsageLedger(tmp_path / "usage")
    t.config_manager.get_api_config = lambda **kw: dict(
        price_currency="CNY", image_ocr_price="0.02", image_generation_price="0.2"
    )
    monkeypatch.setattr(
        "src.core.image_translator._safe_download_image", Mock(side_effect=OSError("offline"))
    )
    t.process_all_images(str(tmp_path), "zh", only_paths=["a"])
    assert generate.call_count == 1
    service = ImageWorkflowService(tmp_path)
    assert service.list_items("zh")[0].state == "pending_recovery"
    reopened = SqliteUsageLedger(tmp_path / "usage")
    assert len(reopened.list_attempts(book)) == 2
    assert units_to_cost(reopened.summary(book)[0].spent_units) == Decimal("0.22")
    download = Mock(return_value=_png("green"))
    monkeypatch.setattr("src.core.image_translator.safe_download_image", download)
    w = _acceptance_window()
    w.root = Mock()
    w._image_review_mapping_and_language = lambda: (tmp_path, "zh")
    w.config_manager = t.config_manager
    w._retry_image_review_failed()
    w._image_review_worker.join(5)
    assert not w._image_review_worker.is_alive()
    download.assert_called_once()
    assert generate.call_count == 1
    assert set(load_image_translation_result(tmp_path, target_language="zh")) == {"a"}
    assert not load_image_translation_result(tmp_path, target_language="en")
    service.restore_original("a", "zh")
    assert not t.process_all_images(str(tmp_path), "zh", only_paths=["a"])
    assert len(reopened.list_attempts(book)) == 2
    assert not load_image_translation_result(tmp_path, target_language="zh")


def test_same_book_image_jobs_and_adoptions_are_exclusive(tmp_path, monkeypatch):
    from src.application.book_write_lease import BookWriteLeaseService, WriteLeaseConflict
    from src.application.image_workflow import ImageWorkflowService

    t, generate = setup_images(tmp_path, monkeypatch)
    with BookWriteLeaseService().acquire(tmp_path / "image_translation_result.json", "queue"):
        with pytest.raises(WriteLeaseConflict):
            t.process_all_images(str(tmp_path), "zh")
        with pytest.raises(WriteLeaseConflict):
            ImageWorkflowService(tmp_path).restore_original("a", "zh")
    generate.assert_not_called()


@requires_display
@pytest.mark.parametrize("change", ["none", "edit", "session"])
def test_tk_recheck_is_async_and_discards_stale_results(monkeypatch, change):
    import time
    import tkinter as tk

    w = _acceptance_window()
    w.root = tk.Tk()
    w.root.withdraw()
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    try:
        snap = w._capture_quality_snapshot()
        w._quality_retranslation_identity = snap.identity
        w._quality_retranslation_busy = True
        w._quality_retranslation_results = dict(
            processed=[snap.rows[0]], cancelled=[], conflict_skipped=[], failed=[]
        )
        w._finish_quality_retranslation()
        assert w._quality_retranslation_busy
        if change == "edit":
            w._document.update_target(0, "已修改")
        if change == "session":
            w._reset_quality_state_for_document_change()
        deadline = time.monotonic() + 3
        while w._quality_retranslation_busy and time.monotonic() < deadline:
            w.root.update()
            time.sleep(0.005)
        assert not w._quality_retranslation_busy
        report = w._last_quality_retranslation_report
        if change == "session":
            assert report is None
        else:
            assert len(report["still_issues"]) == 1
            assert ("无法读取" in report["still_issues"][0]["messages"][0]) == (change == "edit")
    finally:
        w.root.destroy()


def test_strict_auxiliary_requires_real_output_cap():
    import json

    import httpx

    from src.api.base_api import BaseAPI
    from src.application.spend_control import evaluate_spend
    from src.application.usage_ledger import UsageAccountingContext
    from src.domain.errors import TranslationRequestError
    from tests.test_spend_limit import PRICE

    assert not evaluate_spend(None, "book", "CNY", 1, mode="strict").allowed
    calls = []

    def reply(request):
        calls.append(json.loads(request.content))
        return httpx.Response(
            200,
            json=dict(
                choices=[dict(message=dict(content="ok"))],
                usage=dict(prompt_tokens=2, completion_tokens=1),
            ),
        )

    ledger = MemoryUsageLedger()
    ctx = UsageAccountingContext(
        ledger,
        "book",
        "run",
        "logical",
        "candidate_analysis",
        "editor",
        "demo-model",
        PRICE,
        "strict",
    )
    api = BaseAPI(
        dict(
            provider="example",
            model_name="demo-model",
            base_url="https://example.invalid/v1",
            api_key="test",
            enable_cache=False,
            api_max_attempts=1,
        )
    )
    api._current_client = httpx.Client(transport=httpx.MockTransport(reply))
    try:
        with pytest.raises(TranslationRequestError):
            api.complete("hello", usage_context=ctx)
        assert not calls and not ledger.list_attempts("book")
        api.config["max_output_tokens"] = 123
        assert api.complete("hello", usage_context=ctx) == "ok"
        assert calls[0]["max_tokens"] == 123
        assert len(ledger.list_attempts("book")) == 1
    finally:
        api.close()


def test_temporary_download_address_not_saved_or_rebilled(tmp_path, monkeypatch):
    from src.application.image_workflow import ImageWorkflowService

    t, generate = setup_images(tmp_path, monkeypatch)
    url = "https://example.invalid/p.png?temporary=synthetic"
    generate.return_value.data[0].url = url
    monkeypatch.setattr(
        "src.core.image_translator._safe_download_image", Mock(side_effect=OSError(url))
    )
    for _ in range(2):
        t.process_all_images(str(tmp_path), "zh", only_paths=["a"], skip_ocr=True)
    service = ImageWorkflowService(tmp_path)
    item = service.list_items("zh")[0]
    assert item.state == "sent_unknown" and not item.pending_url_present
    assert "synthetic" not in item.reason_code
    assert not service.store.get_attempt(item.attempt_id).pending_url
    assert generate.call_count == 1


def test_svg_import_and_download_are_png():
    from io import BytesIO

    from PIL import Image

    from src.core.image_translator import _rasterize_safe_svg
    from src.core.image_utils import convert_to_png_bytes

    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="28" height="18"><rect width="28" height="18" fill="red"/></svg>'
    source, mime = convert_to_png_bytes(svg, "image/svg+xml")
    assert mime == "image/png"
    for data in (source, _rasterize_safe_svg(svg)):
        with Image.open(BytesIO(data)) as image:
            assert image.format == "PNG" and image.size == (28, 18)
            assert image.convert("RGB").getpixel((8, 8)) == (255, 0, 0)
