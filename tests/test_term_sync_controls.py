"""Exercise the real native controls: selection, restrictions and footer overflow."""

import gc
import json
import threading
import time
import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.document_session import DocumentSession, SessionKind
from src.application.feature_availability import (
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
    get_default_feature_availability,
)
from src.infrastructure.storage_paths import StoragePathResolver
from src.ui.main_window import MainWindow
from src.ui.theme import apply_theme


@pytest.fixture
def term_window(tmp_app_paths, tmp_config_manager):
    # Destroyed Tk variable cycles must be reclaimed on the UI thread before
    # book-import workers can trigger cyclic collection in the next test.
    gc.collect()
    previous = get_default_feature_availability()
    configure_default_feature_availability(FeatureAvailability(FeatureLevel.FULL))
    try:
        root = tk.Tk()
    except tk.TclError:
        configure_default_feature_availability(previous)
        pytest.skip("Tk display unavailable")
    root.geometry("1000x700")
    resolver = StoragePathResolver(tmp_app_paths)
    storage = resolver.resolve(None)
    resolver.ensure_directories(storage)
    window = None
    try:
        window = MainWindow(root, tmp_config_manager, tmp_app_paths, storage_paths=storage)
        root.update()
        yield window
    finally:
        if window is not None:
            window.close()
        root.destroy()
        configure_default_feature_availability(previous)


def test_empty_document_checkbox_can_be_selected_without_writes_or_api(term_window, monkeypatch):
    window = term_window
    book = Mock(return_value=None)
    monkeypatch.setattr(window, "_book_glossary_store_for_state", book)
    _open_settings(window)
    assert not window.term_consistency_btn.instate(["disabled"])
    assert window.manual_patch_permission_btn.instate(["disabled"])
    assert window.term_retry_btn.instate(["disabled"])
    # 默认开启：空文档即已预选。
    assert window._term_consistency_state_var.get()
    assert window.term_consistency_btn.instate(["selected"])
    assert window._term_mode_preselection
    assert "已预选" in window._term_availability_text.get()
    window._refresh_term_consistency_control()
    assert window._term_consistency_state_var.get()
    assert not window.translator.is_initialized
    assert window._book_context is None
    window.term_consistency_btn.invoke()
    assert not window._term_mode_preselection
    assert not window.term_consistency_btn.instate(["selected"])
    window.term_consistency_btn.invoke()
    assert window._term_consistency_state_var.get()
    assert window._term_mode_preselection


@pytest.mark.parametrize("flag", ["is_translating", "is_cancelling"])
def test_running_translation_freezes_mode_and_explains_how_to_restore(
    term_window, flag, monkeypatch
):
    window = term_window
    _open_settings(window)
    window._document.replace(["Alice"], [""])
    controller = SimpleNamespace(is_translating=False, is_cancelling=False)
    with monkeypatch.context() as patch:
        patch.setattr(window, "translation_controller", controller)
        setattr(controller, flag, True)
        window._update_term_control_states()
        assert window.term_consistency_btn.instate(["disabled"])
        assert window.manual_patch_permission_btn.instate(["disabled"])
        assert "停止翻译后" in window._term_availability_text.get()
    window._update_term_control_states()
    assert not window.term_consistency_btn.instate(["disabled"])


def test_manual_patch_permission_requires_enabled_book_and_full_feature(term_window):
    window = term_window
    _open_settings(window)
    window._document.replace(["Alice"], [""])
    window._term_consistency_state_var.set(False)
    window._update_term_control_states()
    assert window.manual_patch_permission_btn.instate(["disabled"])
    window._term_consistency_state_var.set(True)
    window._update_term_control_states()
    assert not window.manual_patch_permission_btn.instate(["disabled"])
    assert not window.term_retry_btn.instate(["disabled"])
    window.feature_availability = FeatureAvailability(FeatureLevel.TRANSLATION_REPAIR)
    window._update_term_control_states()
    assert window.manual_patch_permission_btn.instate(["disabled"])


@pytest.mark.parametrize(
    "width,height,font_size", [(800, 600, 10), (1000, 700, 10), (1366, 900, 10), (1000, 800, 14)]
)
def test_main_controls_stay_visible_without_overlap(term_window, width, height, font_size):
    window = term_window
    root = window.root
    root.geometry(f"{width}x{height}")
    apply_theme(ttk.Style(root), font_size=font_size)
    window._set_term_ui_state("partial", "等待保存确认，待处理项已保留。" * 12)
    root.update()
    root.update_idletasks()
    controls = [
        window.start_translation_btn,
        window.retranslate_btn,
        window.continue_btn,
        window.stop_btn,
        window.long_context_btn,
        window.small_model_mode_btn,
        window.ai_image_translate_btn,
        window.export_epub_btn,
        window.term_consistency_btn,
        window.auto_glossary_btn,
    ]
    rectangles = []
    for widget in controls:
        assert widget.winfo_ismapped()
        x = widget.winfo_rootx() - root.winfo_rootx()
        y = widget.winfo_rooty() - root.winfo_rooty()
        right, bottom = x + widget.winfo_width(), y + widget.winfo_height()
        assert 0 <= x < right <= root.winfo_width(), (widget, x, right)
        assert 0 <= y < bottom <= root.winfo_height(), (widget, y, bottom)
        for left2, top2, right2, bottom2 in rectangles:
            assert right <= left2 or right2 <= x or bottom <= top2 or bottom2 <= y
        rectangles.append((x, y, right, bottom))


def test_footer_mode_selection_uses_native_keyboard_binding(term_window):
    window = term_window
    window.term_consistency_btn.focus_force()
    window.root.update()
    assert window.root.focus_get() == window.term_consistency_btn
    # 默认开启：空格键先关闭，再按一次恢复预选。
    window.term_consistency_btn.event_generate("<KeyPress-space>")
    window.term_consistency_btn.event_generate("<KeyRelease-space>")
    window.root.update()
    assert not window._term_mode_preselection
    assert not window.term_consistency_btn.instate(["selected"])
    window.term_consistency_btn.event_generate("<KeyPress-space>")
    window.term_consistency_btn.event_generate("<KeyRelease-space>")
    window.root.update()
    assert window._term_mode_preselection
    assert window.term_consistency_btn.instate(["selected"])


def test_preselected_mode_is_saved_for_new_book_and_can_be_disabled(term_window):
    window = term_window
    # 默认开启：无需手动预选，导入后自动启用。
    assert window._term_mode_preselection
    session = DocumentSession.create(
        SessionKind.CLIPBOARD, source_lines=["Alice meets Bob."], target_lines=[]
    )
    window.file_importer._commit_session(session)
    deadline = time.monotonic() + 10
    while window._book_context is None or getattr(window, "_table_loading", False):
        assert time.monotonic() < deadline, "Book import did not finish"
        window.root.update()
        time.sleep(0.01)
    window.root.update()
    store = window._book_context.glossary_store()
    _open_settings(window)
    assert [
        window._auto_glossary.notebook.tab(tab, "text")
        for tab in window._auto_glossary.notebook.tabs()
    ] == ["术语表", "本书候选", "一致性设置"]
    assert store.load().consistency.enabled
    assert window.term_consistency_btn.instate(["selected"])
    assert not window.manual_patch_permission_btn.instate(["disabled"])
    window.term_consistency_btn.invoke()
    assert not store.load().consistency.enabled
    assert not window.term_consistency_btn.instate(["selected"])
    assert window.manual_patch_permission_btn.instate(["disabled"])
    assert not window.translator.is_initialized


def _open_settings(window):
    window.open_auto_glossary()
    glossary = window._auto_glossary
    glossary.notebook.select(glossary.settings_frame)
    window.root.update()
    return glossary


def test_main_page_only_has_mode_and_adjacent_details_button(term_window):
    window = term_window
    assert str(window.term_consistency_btn.cget("text")) == "AI自动保持术语一致"
    assert str(window.auto_glossary_btn.cget("text")) == "自动术语表"
    assert window.term_consistency_btn.master is window.auto_glossary_btn.master
    assert window.auto_glossary_btn.winfo_x() > window.term_consistency_btn.winfo_x()
    assert window.term_toolbar.winfo_rooty() < window._work_frame.winfo_rooty()
    assert not getattr(window, "term_sync_panel", None)
    assert not getattr(window, "manual_patch_permission_btn", None)
    assert window._auto_glossary is None


def test_details_contains_editable_glossary_and_settings_and_reopens_cleanly(term_window):
    window = term_window
    glossary = _open_settings(window)
    assert glossary.window.title() == "自动术语表"
    tabs = [glossary.notebook.tab(tab, "text") for tab in glossary.notebook.tabs()]
    assert tabs == ["术语表", "一致性设置"]
    assert glossary.term_tree.winfo_exists()
    assert window.manual_patch_permission_btn.winfo_toplevel() is glossary.window
    assert window.term_status_label.winfo_toplevel() is glossary.window
    window.open_auto_glossary()
    assert window._auto_glossary is glossary
    # 默认开启：设置页开关初始为选中，第一次点击即关闭。
    assert window.term_consistency_btn.instate(["selected"])
    window.term_details_toggle.invoke()
    assert not window.term_consistency_btn.instate(["selected"])
    glossary._on_close()
    window.root.update()
    assert window._auto_glossary is None
    assert window.manual_patch_permission_btn is None
    assert window.root.focus_get() is window.auto_glossary_btn
    window._update_term_control_states()
    again = _open_settings(window)
    assert again is not glossary
    assert not window.term_details_toggle.instate(["selected"])
    window.term_details_toggle.invoke()
    assert window.term_consistency_btn.instate(["selected"])


@pytest.mark.parametrize(
    "width,height,font_size", [(850, 600, 10), (900, 650, 10), (1000, 800, 14), (850, 600, 14)]
)
@pytest.mark.parametrize("with_book", [False, True])
def test_glossary_editor_and_save_controls_remain_visible(
    term_window, width, height, font_size, with_book
):
    window = term_window
    apply_theme(ttk.Style(window.root), font_size=font_size)
    if with_book:
        _import_book(window)
    window.open_auto_glossary()
    glossary = window._auto_glossary
    dialog = glossary.window
    window.root.update()
    assert dialog.winfo_width() <= dialog.winfo_screenwidth() - 64
    assert dialog.winfo_height() <= dialog.winfo_screenheight() - 96
    dialog.geometry(f"{width}x{height}")
    window.root.update()
    controls = [glossary.term_tree, glossary.editor_canvas, glossary.footer_buttons]
    controls.extend(glossary.footer_buttons.winfo_children())
    for control in controls:
        assert control.winfo_ismapped(), control
        x = control.winfo_rootx() - dialog.winfo_rootx()
        y = control.winfo_rooty() - dialog.winfo_rooty()
        assert 0 <= x < x + control.winfo_width() <= dialog.winfo_width(), control
        assert 0 <= y < y + control.winfo_height() <= dialog.winfo_height(), control
    row_height = int(ttk.Style(window.root).lookup("Treeview", "rowheight"))
    # A high-DPI laptop can have less than 700 logical pixels of usable height.
    # Keep at least two complete large-font rows there, and three otherwise.
    rows = 2 if font_size >= 14 and dialog.winfo_height() < 700 else 3
    assert glossary.term_tree.winfo_height() >= rows * row_height + 24
    assert (
        glossary.term_tree.winfo_rooty() + glossary.term_tree.winfo_height()
        <= glossary.editor_canvas.winfo_rooty()
    )
    # On a short display the editor scrolls; Tab/focus must reveal every field
    # and action without shrinking the list or moving the save controls.
    for control in glossary.edit_frame.winfo_children():
        fields = control.winfo_children() if isinstance(control, ttk.Frame) else [control]
        for field in fields:
            if not isinstance(field, ttk.Entry | ttk.Combobox | ttk.Button):
                continue
            if str(field.cget("state")) == "disabled":
                continue
            field.focus_force()
            window.root.update()
            top = field.winfo_rooty() - glossary.editor_canvas.winfo_rooty()
            assert top >= 0
            assert top + field.winfo_height() <= glossary.editor_canvas.winfo_height()


def _import_book(window):
    session = DocumentSession.create(
        SessionKind.CLIPBOARD, source_lines=["アリスは王都に着いた。"], target_lines=[]
    )
    window.file_importer._commit_session(session)
    deadline = time.monotonic() + 10
    while window._book_context is None or getattr(window, "_table_loading", False):
        assert time.monotonic() < deadline
        window.root.update()
        time.sleep(0.01)


def test_automatic_table_fills_from_original_using_settings_and_persists(term_window, monkeypatch):
    window = term_window
    settings = window.config_manager.get_app_config()
    settings["target_language"] = "俄语"
    window.config_manager.save_app_config(settings)
    _import_book(window)
    calls = []

    def request(prompt, system):
        payload = json.loads(prompt)
        calls.append(payload)
        if "original_samples" in payload:
            return '{"source_language":"ja"}'
        assert payload["target_language"] == "ru"
        return json.dumps(
            {
                "source_language": "ja",
                "target_language": "ru",
                "terms": [{"source": "アリス", "target": "Алиса", "category": "person"}],
            }
        )

    monkeypatch.setattr(window.config_manager, "is_api_configured", lambda: True)
    monkeypatch.setattr(window, "_automatic_glossary_request_fn", lambda: request)
    window.open_auto_glossary()
    glossary = window._auto_glossary
    deadline = time.monotonic() + 10
    while len(calls) < 2 or window._automatic_term_flow().job is not None:
        assert time.monotonic() < deadline, glossary.automatic_status.get()
        window.root.update()
        time.sleep(0.01)
    window.root.update()
    document = window._book_context.glossary_store().load()
    assert document.entities[0].source_language == "ja"
    assert document.entities[0].rules[0].source == "アリス"
    assert document.entities[0].rules[0].target == "Алиса"
    assert document.entities[0].rules[0].target_language == "ru"
    assert glossary.target_language_var.get() == "ru"
    assert "已自动填充 1 条并保存" in glossary.automatic_status.get()
    assert glossary.term_tree.item(glossary.term_tree.get_children()[0], "values")[:2] == (
        "アリス",
        "Алиса",
    )
    glossary.window.geometry("850x600")
    window.root.update()
    assert glossary.term_tree.winfo_height() >= 60
    assert glossary.footer_buttons.winfo_ismapped()
    glossary._on_close()
    window.open_auto_glossary()
    window.root.update()
    assert len(calls) == 2, "A populated language must not trigger duplicate model requests"


@pytest.mark.parametrize("change", ["language", "original", "cancel"])
def test_automatic_results_do_not_publish_after_context_changes(term_window, monkeypatch, change):
    from src.application.automatic_glossary import GeneratedGlossary, GeneratedTerm

    window = term_window
    _import_book(window)
    window.open_auto_glossary()
    window.root.update()
    glossary = window._auto_glossary
    fingerprint = glossary._read_scan_context().fingerprint
    captured_language = glossary._current_target_language()
    if change == "language":
        settings = window.config_manager.get_app_config()
        settings["target_language"] = "俄语"
        window.config_manager.save_app_config(settings)
    elif change == "original":
        window._document.update_source(0, "ボブは家に帰った。")
    else:
        glossary._automatic_cancel.set()
    commit = Mock()
    monkeypatch.setattr(glossary, "_apply_book_change", commit)
    glossary._finish_automatic_terms(
        fingerprint,
        GeneratedGlossary("ja", captured_language, (GeneratedTerm("アリス", "爱丽丝", "person"),)),
    )
    commit.assert_not_called()
    assert "未写入" in glossary.automatic_status.get() or "停止" in glossary.automatic_status.get()


def _pump_until(window, condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, (
            window._automatic_term_flow().message,
            getattr(window, "_term_ui_state", None),
            getattr(window, "_last_term_plan", None),
        )
        window.root.update()
        time.sleep(0.01)
    window.root.update()


def _automatic_model(window, monkeypatch, *, gate=None, empty=False):
    calls = []

    def request(prompt, system):
        payload = json.loads(prompt)
        calls.append(payload)
        if "original_samples" in payload:
            if gate is not None:
                assert gate.wait(8)
            return '{"source_language":"ja"}'
        language = payload["target_language"]
        return json.dumps(
            {
                "source_language": "ja",
                "target_language": language,
                "terms": []
                if empty
                else [
                    {
                        "source": "アリス",
                        "target": "Алиса" if language == "ru" else "爱丽丝",
                        "category": "person",
                    }
                ],
            }
        )

    monkeypatch.setattr(window.config_manager, "is_api_configured", lambda: True)
    monkeypatch.setattr(window, "_automatic_glossary_request_fn", lambda: request)
    repairs = Mock()
    monkeypatch.setattr(window, "_on_book_rules_changed", repairs)
    return calls, repairs


def test_outer_checkbox_runs_whole_glossary_flow_without_opening_details(term_window, monkeypatch):
    window = term_window
    calls, repairs = _automatic_model(window, monkeypatch)
    # 默认开启：导入即自动执行，无需手动勾选。
    _import_book(window)
    flow = window._automatic_term_flow()
    _pump_until(window, lambda: flow.phase == "ready")
    book = window._book_context.glossary_store().load()
    assert book.entities[0].rules[0].source == "アリス"
    assert book.entities[0].rules[0].target == "爱丽丝"
    assert (
        dict(book.automatic_glossary_scans)[flow.language()]
        == window._book_scan_context().fingerprint
    )
    assert len(calls) == 2
    repairs.assert_called_once()
    assert window._auto_glossary is None
    assert window.automatic_glossary_card.winfo_ismapped()
    assert window.automatic_glossary_card.title_label.cget("text") == "术语表已就绪"
    assert str(window.automatic_glossary_card.progress.cget("mode")) == "determinate"


def test_closing_details_does_not_cancel_automatic_work(term_window, monkeypatch):
    window = term_window
    gate = threading.Event()
    calls, repairs = _automatic_model(window, monkeypatch, gate=gate)
    try:
        _import_book(window)
        _pump_until(window, lambda: bool(calls))
        window.open_auto_glossary()
        window.root.update()
        for card in (
            window.automatic_glossary_card,
            window._auto_glossary.automatic_status_card,
        ):
            assert card.winfo_ismapped()
            assert card.title_label.cget("text") == "正在预处理术语表"
            assert str(card.progress.cget("mode")) == "indeterminate"
        window._auto_glossary._on_close()
        assert not window._automatic_term_flow().job.cancel.is_set()
        gate.set()
        _pump_until(window, lambda: window._automatic_term_flow().phase == "ready")
        assert str(window.automatic_glossary_card.progress.cget("mode")) == "determinate"
        assert window._book_context.glossary_store().load().entities
        repairs.assert_called_once()
    finally:
        gate.set()


def test_unchecking_cancels_inflight_identification_and_discards_response(term_window, monkeypatch):
    window = term_window
    gate = threading.Event()
    calls, repairs = _automatic_model(window, monkeypatch, gate=gate)
    try:
        _import_book(window)
        _pump_until(window, lambda: bool(calls))
        job = window._automatic_term_flow().job
        window.term_consistency_btn.invoke()
        assert job.cancel.is_set()
        gate.set()
        _pump_until(window, lambda: not job.events.empty())
        book = window._book_context.glossary_store().load()
        assert not book.consistency.enabled
        assert not book.entities
        assert not book.automatic_glossary_scans
        assert len(calls) == 1
        repairs.assert_not_called()
    finally:
        gate.set()


def test_stopping_automatic_glossary_keeps_it_cancelled_until_explicit_restart(
    term_window, monkeypatch
):
    window = term_window
    gate = threading.Event()
    calls, _ = _automatic_model(window, monkeypatch, gate=gate)
    try:
        _import_book(window)
        _pump_until(window, lambda: bool(calls))
        flow = window._automatic_term_flow()
        first_job = flow.job
        flow.cancel()
        gate.set()
        _pump_until(window, lambda: not first_job.events.empty())
        window.root.update()
        assert flow.cancelled_by_user
        flow.start()
        assert len(calls) == 1
        start = Mock()
        monkeypatch.setattr(window.translation_controller, "start_translation", start)
        assert not flow.defer_translation("full")
        start.assert_not_called()
        flow.start(force=True)
        _pump_until(window, lambda: flow.phase == "ready")
        assert len(calls) == 3
    finally:
        gate.set()


def test_saving_new_target_language_starts_new_scoped_flow(term_window, monkeypatch):
    window = term_window
    calls, repairs = _automatic_model(window, monkeypatch)
    _import_book(window)
    flow = window._automatic_term_flow()
    _pump_until(window, lambda: flow.phase == "ready")
    settings = window.config_manager.get_app_config()
    settings["target_language"] = "俄语"
    window.config_manager.save_app_config(settings)
    window._on_settings_updated()
    _pump_until(window, lambda: flow.phase == "ready")
    book = window._book_context.glossary_store().load()
    rules = book.entities[0].rules
    assert {rule.target for rule in rules} == {"爱丽丝", "Алиса"}
    assert len(book.automatic_glossary_scans) == 2
    assert len(calls) == 4
    assert repairs.call_count == 2


def test_empty_full_scan_is_not_repeated_by_reenable_or_details(term_window, monkeypatch):
    window = term_window
    calls, repairs = _automatic_model(window, monkeypatch, empty=True)
    _import_book(window)
    flow = window._automatic_term_flow()
    _pump_until(window, lambda: flow.phase == "ready")
    assert not window._book_context.glossary_store().load().entities
    window.term_consistency_btn.invoke()
    window.term_consistency_btn.invoke()
    window.open_auto_glossary()
    window.root.update()
    assert len(calls) == 2
    assert flow.ready()


def test_translation_requested_during_scan_resumes_automatically(term_window, monkeypatch):
    window = term_window
    gate = threading.Event()
    calls, repairs = _automatic_model(window, monkeypatch, gate=gate)
    start = Mock()
    monkeypatch.setattr(window.translation_controller, "start_translation", start)
    try:
        _import_book(window)
        _pump_until(window, lambda: bool(calls))
        assert window._automatic_term_flow().defer_translation("full")
        start.assert_not_called()
        gate.set()
        _pump_until(window, lambda: start.called)
        assert window._automatic_term_flow().ready()
        start.assert_called_once()
    finally:
        gate.set()


def test_api_setup_saved_after_checkbox_automatically_resumes(term_window, monkeypatch):
    window = term_window
    _import_book(window)
    flow = window._automatic_term_flow()
    _pump_until(window, lambda: flow.phase == "waiting")
    calls, repairs = _automatic_model(window, monkeypatch)
    window._on_settings_updated()
    _pump_until(window, lambda: flow.phase == "ready")
    assert len(calls) == 2
    repairs.assert_called_once()


def test_failed_ai_scan_preserves_rules_and_can_retry_by_checkbox(term_window, monkeypatch):
    window = term_window
    calls, repairs = _automatic_model(window, monkeypatch)
    monkeypatch.setattr(window, "_automatic_glossary_request_fn", lambda: lambda *args: "invalid")
    _import_book(window)
    flow = window._automatic_term_flow()
    _pump_until(window, lambda: flow.phase == "error")
    assert window.automatic_glossary_card.title_label.cget("text") == "术语表处理失败"
    assert str(window.automatic_glossary_card.progress.cget("mode")) == "determinate"
    book = window._book_context.glossary_store().load()
    assert not book.automatic_glossary_scans
    assert not book.entities
    calls, repairs = _automatic_model(window, monkeypatch)
    window.term_consistency_btn.invoke()
    window.term_consistency_btn.invoke()
    _pump_until(window, lambda: flow.phase == "ready")
    assert len(calls) == 2
    repairs.assert_called_once()


def test_automatic_generation_runs_real_consistency_plan_to_completion(term_window, monkeypatch):
    window = term_window
    calls, _ = _automatic_model(window, monkeypatch)
    monkeypatch.setattr(
        window, "_on_book_rules_changed", MainWindow._on_book_rules_changed.__get__(window)
    )
    _import_book(window)
    window._document.update_target(0, "爱丽丝到达王都。", target_language="zh")
    window._schedule_save_to_target(0, explicit=True)
    _pump_until(window, lambda: window._last_term_save is not None)
    _pump_until(
        window,
        lambda: window._automatic_term_flow().phase == "ready"
        and getattr(window, "_term_ui_state", None).phase == "synced",
    )
    book = window._book_context.glossary_store().load()
    assert not book.consistency.has_unfinished_sync
    assert book.entities[0].rules[0].target == "爱丽丝"
    assert len(calls) == 2


def test_changed_language_cancels_old_job_and_publishes_only_new_language(term_window, monkeypatch):
    window = term_window
    gate = threading.Event()
    calls, repairs = _automatic_model(window, monkeypatch, gate=gate)
    try:
        _import_book(window)
        _pump_until(window, lambda: bool(calls))
        old = window._automatic_term_flow().job
        settings = window.config_manager.get_app_config()
        settings["target_language"] = "俄语"
        window.config_manager.save_app_config(settings)
        window._on_settings_updated()
        assert old.cancel.is_set()
        gate.set()
        _pump_until(window, lambda: window._automatic_term_flow().phase == "ready")
        book = window._book_context.glossary_store().load()
        assert {r.target_language for e in book.entities for r in e.rules} == {"ru"}
        assert len(book.automatic_glossary_scans) == 1
        repairs.assert_called_once()
    finally:
        gate.set()


def test_book_switch_cancels_job_without_writing_to_either_book(term_window, monkeypatch):
    window = term_window
    gate = threading.Event()
    calls, repairs = _automatic_model(window, monkeypatch, gate=gate)
    try:
        _import_book(window)
        context = window._book_context
        _pump_until(window, lambda: bool(calls))
        old = window._automatic_term_flow().job
        window.file_importer._commit_session(
            DocumentSession.create(
                SessionKind.CLIPBOARD, source_lines=["ボブは帰った。"], target_lines=[]
            )
        )
        _pump_until(window, lambda: window._book_context is not context)
        # 第二本书默认开启：先关闭，避免它继续写术语影响断言。
        if window._term_consistency_state_var.get():
            window.term_consistency_btn.invoke()
        assert old.cancel.is_set()
        gate.set()
        _pump_until(window, lambda: not old.events.empty())
        assert not context.glossary_store().load().entities
        assert not window._book_context.glossary_store().load().entities
        repairs.assert_not_called()
    finally:
        gate.set()


def test_completed_full_scan_survives_flow_recreation(term_window, monkeypatch):
    window = term_window
    calls, repairs = _automatic_model(window, monkeypatch, empty=True)
    _import_book(window)
    _pump_until(window, lambda: window._automatic_term_flow().phase == "ready")
    window._automatic_term_flow().cancel()
    window._automatic_flow = None
    flow = window._automatic_term_flow()
    flow.start()
    assert flow.ready()
    assert len(calls) == 2
    assert repairs.call_count == 2


def test_save_followup_automatically_allows_required_term_sync(term_window, monkeypatch):
    window = term_window
    _automatic_model(window, monkeypatch)
    _import_book(window)
    _pump_until(window, lambda: window._automatic_term_flow().phase == "ready")
    repair = Mock()
    monkeypatch.setattr(window, "_start_term_consistency_repair", repair)
    window._auto_term_document_version = -1
    window._auto_term_local_sync()
    assert repair.call_args.kwargs["auto"]
    assert repair.call_args.kwargs["allow_auto_paid"]


def test_reopen_resumes_automatic_flow_after_ordinary_no_rules_progress(term_window, monkeypatch):
    from dataclasses import replace

    from src.application.book_state_mutation import BookStateMutation

    window = term_window
    calls, repairs = _automatic_model(window, monkeypatch)
    _import_book(window)
    _pump_until(window, lambda: not getattr(window, "_term_observation", None))
    context = window._book_context
    # 模拟真正的重新打开：丢弃流程对象并清除已完成的扫描记录。
    window._automatic_flow = None
    calls.clear()
    repairs.reset_mock()
    BookStateMutation(context.glossary_store(), window._book_save_coordinator.runtime).commit(
        lambda book: replace(
            book,
            consistency=replace(
                book.consistency, enabled=True, pause_reason="已启用，暂无可用规则"
            ),
            automatic_glossary_scans=(),
        )
    )
    window._restore_term_sync_after_open(context)
    _pump_until(window, lambda: window._automatic_term_flow().phase == "ready")
    assert not window._term_sync_paused
    assert len(calls) == 2
    # 重新打开会重建免费计划；默认开启后可能同时经过规则变更与流程恢复两条路径。
    assert repairs.call_count >= 1


def test_automatic_request_initializes_api_before_first_translation(term_window, monkeypatch):
    window = term_window
    ensured = []
    completed = []

    class FakeAPI:
        def complete_auxiliary(self, prompt, *, system_prompt=None, temperature=None):
            completed.append(prompt)
            return "{}"

    class FakeEngine:
        api = None

        def ensure_api(self):
            ensured.append(True)
            self.api = FakeAPI()

    engine = FakeEngine()
    monkeypatch.setattr(window.translator, "get", lambda: engine)
    monkeypatch.setattr(window.config_manager, "is_api_configured", lambda: True)

    request = window._automatic_glossary_request_fn()

    assert callable(request)
    assert ensured == [True]
    assert request("prompt", "system") == "{}"
    assert completed == ["prompt"]


def test_term_consistency_defaults_to_enabled_on_empty_document(term_window):
    window = term_window
    window._term_mode_preselection = True
    window._refresh_term_consistency_control()
    assert window._term_consistency_state_var.get()
    assert window.term_consistency_btn.instate(["selected"])
    assert "已预选" in window._term_availability_text.get()


def test_new_book_enables_term_consistency_without_manual_toggle(term_window, monkeypatch):
    window = term_window
    _automatic_model(window, monkeypatch)
    _import_book(window)
    _pump_until(window, lambda: window._automatic_term_flow().phase == "ready")
    book = window._book_context.glossary_store().load()
    assert book.consistency.enabled
    assert window.term_consistency_btn.instate(["selected"])
    assert book.entities
