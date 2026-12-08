"""稳定单元格命令（CellEditCommand）撤销/重做守卫测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from src.application.cell_edit_stack import CellEditCommand
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_sync_history import MetadataRowChange, TermChangeGroupEntry
from src.application.translation_document import TranslationDocument
from src.ui.main_window import MainWindow


def _window(source_lines: list[str], target_lines: list[str]):
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    window._document.replace(source_lines, target_lines)
    items = {index: f"row-{index}" for index in range(len(source_lines))}
    window._all_items = [items[index] for index in range(len(source_lines))]
    window._table_adapter = SimpleNamespace(item_id=lambda index: items.get(index))
    window.translation_table = Mock()
    window.translation_table.item.side_effect = lambda item_id, key=None, **kwargs: (
        ["1", "src", "old"] if key == "values" else None
    )
    window._row_values_cache = {}
    window._manually_edited_items = set()
    window._undo_stack = []
    window._redo_stack = []
    window.file_importer = SimpleNamespace(session=Mock())
    window._schedule_save_to_target = Mock()
    window.refresh_action_state = Mock()
    window._schedule_word_count_refresh = Mock()
    window.update_status = Mock()
    window._on_manual_target_edit = Mock()
    return window


def _record(window, index: int, old: str, new: str) -> CellEditCommand:
    row = window._document.row(index)
    window._document.update_target(index, new, manually_edited=True)
    command = CellEditCommand(
        row_id=row.row_id,
        column=2,
        old_value=old,
        new_value=new,
        metadata_revision=window._document.row(index).metadata_revision,
    )
    window._undo_stack.append(command)
    return command


def test_record_edit_captures_row_identity_and_revision():
    window = _window(["Alice"], ["艾丽斯"])
    window._record_edit("row-0", 2, "艾丽斯", "爱丽丝")
    command = window._undo_stack[-1]
    assert command.row_id == window._document.row(0).row_id
    assert command.column == 2
    assert command.new_value == "爱丽丝"
    assert command.metadata_revision == window._document.row(0).metadata_revision


def test_undo_and_redo_restore_only_when_row_unchanged():
    window = _window(["Alice"], ["艾丽斯"])
    _record(window, 0, "艾丽斯", "爱丽丝")
    window.undo()
    assert window._document.row(0).target == "艾丽斯"
    assert len(window._redo_stack) == 1
    window.redo()
    assert window._document.row(0).target == "爱丽丝"


def test_undo_refuses_when_row_changed_after_edit():
    window = _window(["Alice"], ["艾丽斯"])
    _record(window, 0, "艾丽斯", "爱丽丝")
    # 其他操作（例如人工再改或机器补修）改了同一行：普通撤销不得覆盖它。
    window._document.update_target(0, "别的译法", manually_edited=True)
    window.undo()
    assert window._document.row(0).target == "别的译法"
    # 失效命令保留诊断，退出活动栈，不阻挡其他行历史。
    assert not window._undo_stack
    assert len(window._disabled_cell_commands) == 1
    assert window.update_status.called


def test_undo_refuses_when_row_identity_changed():
    window = _window(["Alice"], ["艾丽斯"])
    command = _record(window, 0, "艾丽斯", "爱丽丝")
    # 模拟原文被替换：相同索引但是不同行身份。
    window._document.replace(["Alicia"], ["爱丽丝"])
    window.undo()
    assert window._document.row(0).row_id != command.row_id
    assert not window._undo_stack
    assert window._disabled_cell_commands[0][0] == command


def test_absorb_cell_edits_prefers_group_id():
    window = _window(["Alice", "Bob"], ["爱丽丝", "鲍勃"])
    first = _record(window, 0, "艾丽斯", "爱丽丝").with_group("group-1")
    second = _record(window, 1, "波布", "鲍勃")
    window._undo_stack = [first, second]
    entry = TermChangeGroupEntry(
        group_id="group-1",
        created_at="2026-12-03T00:00:00+00:00",
        status="committed",
        edited_rows=(MetadataRowChange(row_id=first.row_id, index=0, edit_id=first.edit_id),),
    )
    window._absorb_cell_edits(entry)
    assert window._undo_stack == [second]


def test_absorb_cell_edits_refuses_unlinked_legacy_pairs():
    window = _window(["Alice", "Bob"], ["爱丽丝", "鲍勃"])
    legacy = _record(window, 0, "艾丽斯", "爱丽丝")
    kept = _record(window, 1, "波布", "鲍勃")
    window._undo_stack = [legacy, kept]
    entry = TermChangeGroupEntry(
        group_id="group-2",
        created_at="2026-12-03T00:00:00+00:00",
        status="committed",
        edited_rows=(
            MetadataRowChange(
                row_id=legacy.row_id, index=0, before_target="艾丽斯", after_target="爱丽丝"
            ),
        ),
    )
    window._absorb_cell_edits(entry)
    assert window._undo_stack == [legacy, kept]
