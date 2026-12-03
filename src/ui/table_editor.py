#!/usr/bin/env python3
"""
通用 Treeview 单元格编辑组件
可复用于 MainWindow 和 TaskDetailWindow。
"""

import tkinter as tk
from tkinter import ttk
from typing import Callable


class TableCellEditor:
    """为 ttk.Treeview 提供双击编辑能力。

    用法：
        editor = TableCellEditor(tree, editable_columns={1, 2}, on_save=my_callback)
        tree.bind('<Double-Button-1>', editor.on_double_click)

    on_save(item_id, col_index, old_value, new_value) 在值变更时被调用；
    notify_unchanged_columns 可为需要登记人工确认的列启用同值提交。
    """

    def __init__(
        self,
        tree: ttk.Treeview,
        *,
        editable_columns: set | None = None,
        on_save: Callable | None = None,
        notify_unchanged_columns: set[int] | None = None,
        font: tuple = ("微软雅黑", 10),
    ):
        self.tree = tree
        self.editable_columns = editable_columns or {1, 2}
        self.on_save = on_save
        self.notify_unchanged_columns = notify_unchanged_columns or set()
        self.font = font

        self.edit_entry: tk.Entry | None = None
        self.editing_item: str | None = None
        self.editing_column: int | None = None

    def on_double_click(self, event):
        """双击单元格进入编辑"""
        if self.edit_entry:
            self.save()

        region = self.tree.identify_region(event.x, event.y)
        if region != "cell":
            return

        column = self.tree.identify_column(event.x)
        col_idx = int(column.replace("#", "")) - 1
        if col_idx not in self.editable_columns:
            return

        item = self.tree.identify_row(event.y)
        if not item:
            return

        values = self.tree.item(item)["values"]
        if not values or col_idx >= len(values):
            return

        bbox = self.tree.bbox(item, column)
        if not bbox:
            return

        self._begin_edit(item, col_idx, bbox)

    def start_edit_selected(self, column: int | None = None) -> bool:
        """UX-6：键盘触发编辑（F2/Enter）。

        对当前选中行的指定列启动内联编辑；``column`` 为 None 时选择
        ``editable_columns`` 中最小的可编辑列。返回是否成功启动编辑。
        """
        if self.edit_entry:
            # 已在编辑中，保留焦点
            self.edit_entry.focus_set()
            return True
        sel = self.tree.selection()
        if not sel:
            return False
        item = sel[0]
        col_idx = column if column is not None else min(self.editable_columns)
        if col_idx not in self.editable_columns:
            return False
        values = self.tree.item(item)["values"]
        if not values or col_idx >= len(values):
            return False
        bbox = self.tree.bbox(item, f"#{col_idx + 1}")
        if not bbox:
            return False
        self._begin_edit(item, col_idx, bbox)
        return True

    def _begin_edit(self, item: str, col_idx: int, bbox: tuple) -> None:
        """在指定位置启动 Entry 编辑。"""
        self.editing_item = item
        self.editing_column = col_idx

        values = self.tree.item(item)["values"]
        self.edit_entry = tk.Entry(self.tree, font=self.font, relief=tk.SOLID, borderwidth=1)
        self.edit_entry.insert(0, values[col_idx])
        self.edit_entry.select_range(0, tk.END)
        self.edit_entry.focus_set()
        self.edit_entry.place(x=bbox[0], y=bbox[1], width=bbox[2], height=bbox[3])

        self.edit_entry.bind("<Return>", lambda e: self.save())
        self.edit_entry.bind("<Escape>", lambda e: self.cancel())
        self.edit_entry.bind("<FocusOut>", lambda e: self.save())

    def save(self):
        """保存编辑并销毁 Entry

        P0-2：不再直接修改 Treeview，只提交 edit command。
        由调用方（MainWindow._on_cell_edited）负责更新 Treeview 和 TranslationDocument，
        确保模型与视图保持一致。
        """
        if not self.edit_entry or not self.editing_item or self.editing_column is None:
            return

        new_value = self.edit_entry.get()
        values = list(self.tree.item(self.editing_item)["values"])
        old_value = values[self.editing_column]

        item_id = self.editing_item
        col_idx = self.editing_column

        self._destroy_entry()

        if self.on_save and (old_value != new_value or col_idx in self.notify_unchanged_columns):
            self.on_save(item_id, col_idx, old_value, new_value)

    def cancel(self):
        """取消编辑"""
        self._destroy_entry()

    def _destroy_entry(self):
        if self.edit_entry:
            self.edit_entry.destroy()
            self.edit_entry = None
        self.editing_item = None
        self.editing_column = None
