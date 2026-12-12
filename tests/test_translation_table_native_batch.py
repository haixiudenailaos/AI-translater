"""Exercise real Tcl batching: one boundary crossing, exact values and callbacks."""

import tkinter as tk
from tkinter import ttk
from unittest.mock import Mock

import pytest

from src.ui.translation_table_adapter import TranslationTableAdapter


def _tk_display_available() -> bool:
    """真实 Tk 需要显示环境；无 X 显示的 Linux CI 需要跳过。"""
    try:
        root = tk.Tk()
    except tk.TclError:
        return False
    root.destroy()
    return True


pytestmark = pytest.mark.skipif(not _tk_display_available(), reason="需要可用的 Tk 显示环境")


@pytest.fixture
def native_table():
    root = tk.Tk()
    root.withdraw()
    tree = ttk.Treeview(root, columns=("number", "source", "target", "extra"))
    items = [
        tree.insert("", "end", values=(index, f"source-{index}", "old", "keep"), tags=("marked",))
        for index in range(50)
    ]
    adapter = TranslationTableAdapter(tree)
    adapter.set_items(items)
    yield root, tree, items, adapter
    root.destroy()


def test_batch_uses_one_python_tcl_call_and_preserves_extra_columns(native_table):
    _, tree, items, adapter = native_table
    native_tk = tree.tk

    class CountCalls:
        def __init__(self):
            self.count = 0

        def call(self, *args):
            self.count += 1
            return native_tk.call(*args)

        def splitlist(self, value):
            return native_tk.splitlist(value)

    counter = CountCalls()
    cache = {}
    callback = Mock()
    adapter.set_row_values_cache(cache)
    adapter.set_change_callback(callback)
    tree.tk = counter
    try:
        assert (
            adapter.apply_target_updates({index: f"new-{index}" for index in range(50)})
            == items[-1]
        )
        assert counter.count == 1
    finally:
        tree.tk = native_tk
    callback.assert_called_once()
    for index, item in enumerate(items):
        assert tree.item(item, "values") == (str(index), f"source-{index}", f"new-{index}", "keep")
        assert tree.item(item, "tags") == ("marked",)
        assert cache[item] == (f"source-{index}", f"new-{index}")


@pytest.mark.parametrize(
    "target",
    [
        '{译文} [set ::translation_injected yes]; "$word" \\ path\n第二行',
        "\x00带空字符 ไทย 日本語 🙂",
        "  trimmed  ",
    ],
)
def test_translated_text_is_data_and_never_tcl_code(native_table, target):
    root, tree, items, adapter = native_table
    assert adapter.apply_target_updates({0: target}) == items[0]
    assert tree.item(items[0], "values")[2] == target.strip()
    assert not root.tk.getboolean(root.tk.call("info", "exists", "::translation_injected"))


def test_empty_and_unchanged_updates_keep_callback_and_cache_semantics(native_table):
    _, tree, items, adapter = native_table
    callback = Mock()
    cache = {}
    adapter.set_change_callback(callback)
    adapter.set_row_values_cache(cache)
    assert adapter.apply_target_updates({0: "old", 1: "  ", 500: "out of bounds"}) == items[0]
    assert tree.item(items[1], "values")[2] == "old"
    assert cache == {}
    callback.assert_not_called()
    assert adapter.apply_streaming_preview({0: "  "}) == items[0]
    assert tree.item(items[0], "values")[2] == ""
    assert cache[items[0]] == ("source-0", "")
    callback.assert_called_once()
    assert adapter.apply_target_updates({}, skip_empty=False) is None
    assert adapter.apply_target_updates({1: ""}, skip_empty=False) == items[1]
    assert tree.item(items[1], "values")[2] == ""
    assert callback.call_count == 2
