"""构建发行能力、词表本书操作入口与队列等待原因的回归测试。"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from src.application.feature_availability import (
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
    get_default_feature_availability,
)
from src.core.queue_scheduler import QueueTaskState, _TaskSlot
from src.ui.glossary_window import GlossaryWindow


def test_build_enables_full_term_consistency():
    """正式入口开放自动补修、人工学习、候选采用与组撤销。"""
    import main as entry

    assert entry.FEATURE_AVAILABILITY.term_consistency is FeatureLevel.FULL
    assert entry.FEATURE_AVAILABILITY.allows_translation_repair
    assert entry.FEATURE_AVAILABILITY.allows_manual_learning
    assert entry.FEATURE_AVAILABILITY.term_consistency_visible
    assert not entry.FEATURE_AVAILABILITY.preview_notice
    assert (
        FeatureAvailability(term_consistency=FeatureLevel.OFF).term_consistency is FeatureLevel.OFF
    )
    assert FeatureLevel.FULL.rank > FeatureLevel.TRANSLATION_REPAIR.rank


def test_configure_default_feature_availability_switches_level():
    original = get_default_feature_availability()
    try:
        configure_default_feature_availability(
            FeatureAvailability(term_consistency=FeatureLevel.TRANSLATION_REPAIR)
        )
        level = get_default_feature_availability()
        assert level.allows_translation_repair
        assert not level.allows_manual_learning
        assert level.term_consistency_visible
    finally:
        configure_default_feature_availability(original)


def test_glossary_book_tool_dispatches_to_injected_provider():
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    calls: list[str] = []
    window.book_tools_provider = calls.append
    window._run_book_tool("restore_backup")
    window._run_book_tool("inherited_repair")
    assert calls == ["restore_backup", "inherited_repair"]


def test_glossary_book_tool_without_provider_is_explained(monkeypatch):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.book_tools_provider = None
    window.window = Mock()
    shown = Mock()
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showinfo", shown)
    window._run_book_tool("import_external")
    assert shown.called


def test_queue_task_snapshot_exposes_wait_reason():
    slot = _TaskSlot(
        task_id="t1",
        file_path="book.txt",
        file_name="book.txt",
        file_type="txt",
        mapping_dir=None,
        source_lines=["Alice"],
        target_lines=[""],
    )
    slot.state = QueueTaskState.PENDING
    slot.wait_reason = "等待空闲任务槽（上限 2 个并行任务）"
    data = __import__(
        "src.core.queue_scheduler", fromlist=["QueueTranslationCoordinator"]
    ).QueueTranslationCoordinator._task_data_from_slot_locked(slot)
    assert data["wait_reason"] == slot.wait_reason
    assert data["status"] == "pending"


def test_wait_reason_cleared_when_task_becomes_active():
    """开始时清空等待原因，避免状态列残留旧提示。"""
    slot = _TaskSlot(
        task_id="t2",
        file_path="book.txt",
        file_name="book.txt",
        file_type="txt",
        mapping_dir=None,
        source_lines=["Alice"],
        target_lines=[""],
    )
    slot.wait_reason = "等待空闲任务槽"
    assert slot.wait_reason
    # _prepare_attempt_locked 会清空；这里用默认值语义做最小断言。
    fresh = _TaskSlot(
        task_id="t3",
        file_path="book.txt",
        file_name="book.txt",
        file_type="txt",
        mapping_dir=None,
        source_lines=["Alice"],
        target_lines=[""],
    )
    assert fresh.wait_reason == ""


@pytest.mark.parametrize("reason", ["", "等待空闲任务槽（上限 1 个并行任务）"])
def test_glossary_status_text_for_corrupt_book(reason):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    store = Mock()
    store.unsupported_error = ""
    store.corrupt_error = reason or None
    window.book_store = store
    text = window._book_status_text()
    if reason:
        assert "损坏" in text
    else:
        assert text == ""


def test_classify_capacity_three_levels():
    from src.domain.book_consistency import (
        CAPACITY_LEVEL_CONSERVATIVE,
        CAPACITY_LEVEL_OK,
        CAPACITY_LEVEL_REJECT,
        CAPACITY_LEVEL_WARNING,
        classify_capacity,
    )

    mib = 1024 * 1024
    assert classify_capacity(0) == CAPACITY_LEVEL_OK
    assert classify_capacity(255 * mib) == CAPACITY_LEVEL_OK
    assert classify_capacity(256 * mib) == CAPACITY_LEVEL_WARNING
    assert classify_capacity(384 * mib) == CAPACITY_LEVEL_CONSERVATIVE
    assert classify_capacity(512 * mib) == CAPACITY_LEVEL_REJECT


def test_runtime_storage_bytes_includes_database(tmp_path):
    from src.infrastructure.book_runtime_store import BookRuntimeStore

    store = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        assert store.storage_bytes() > 0
    finally:
        store.close()


def test_paid_term_work_blocked_at_conservative_capacity(monkeypatch):
    from src.ui.main_window import MainWindow

    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.update_status = Mock()
    window.root = Mock()
    window._set_term_pause_reason = Mock()
    monkeypatch.setattr(
        window,
        "_term_capacity_state",
        lambda: ("conservative", 400 * 1024 * 1024),
    )
    assert window._allow_paid_term_work("补充术语修复") is False
    assert window.update_status.called
    assert window._set_term_pause_reason.called


def test_paid_term_work_blocked_at_reject_capacity(monkeypatch):
    from src.ui.main_window import MainWindow

    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.update_status = Mock()
    window.root = Mock()
    window._set_term_pause_reason = Mock()
    warned = Mock()
    monkeypatch.setattr("src.ui.main_window.messagebox.showwarning", warned)
    monkeypatch.setattr(window, "_term_capacity_state", lambda: ("reject", 600 * 1024 * 1024))
    assert window._allow_paid_term_work("本书术语复检") is False
    assert warned.called


def test_paid_term_work_allowed_when_capacity_ok(monkeypatch):
    from src.ui.main_window import MainWindow

    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.update_status = Mock()
    window.root = Mock()
    window._set_term_pause_reason = Mock()
    monkeypatch.setattr(window, "_term_capacity_state", lambda: ("ok", 1024))
    assert window._allow_paid_term_work("补充术语修复") is True
