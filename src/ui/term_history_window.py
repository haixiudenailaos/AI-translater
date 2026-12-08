"""Select a concrete term group before previewing its inverse operation."""

import tkinter as tk
from tkinter import ttk


class TermHistoryWindow:
    def __init__(self, parent, history, *, execute, can_edit):
        self.history = history
        self.execute = execute
        self.can_edit = can_edit
        self.window = tk.Toplevel(parent)
        self.window.title("术语同步历史")
        self.window.transient(parent)
        self.window.geometry("850x460")
        self.window.minsize(640, 320)
        self.window.bind("<Escape>", lambda _event: self.window.destroy())
        frame = ttk.Frame(self.window, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="选择一个术语组，再预览撤销或重做；后来修改的内容会保留。").pack(
            anchor=tk.W
        )
        self.retention_status = ttk.Label(frame, wraplength=800)
        self.retention_status.pack(anchor=tk.W, fill=tk.X)
        table_frame = ttk.Frame(frame)
        table_frame.pack(fill=tk.BOTH, expand=True, pady=8)
        self.tree = ttk.Treeview(
            table_frame,
            columns=("time", "status", "rows", "rules", "group"),
            show="headings",
            selectmode="browse",
        )
        for key, label, width in (
            ("time", "时间", 180),
            ("status", "状态", 100),
            ("rows", "行数", 55),
            ("rules", "规则数", 65),
            ("group", "组 ID", 280),
        ):
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=45, stretch=key in ("time", "group"))
        scroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        actions = ttk.Frame(frame)
        actions.pack(fill=tk.X)
        self.undo = ttk.Button(
            actions, text="预览撤销所选组…", command=lambda: self._apply(undo=True)
        )
        self.redo = ttk.Button(
            actions, text="预览重做所选组…", command=lambda: self._apply(undo=False)
        )
        self.undo.pack(side=tk.LEFT, padx=(0, 8))
        self.redo.pack(side=tk.LEFT)
        ttk.Button(actions, text="刷新", command=self.refresh).pack(side=tk.RIGHT)
        ttk.Button(actions, text="关闭", command=self.window.destroy).pack(side=tk.RIGHT, padx=8)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._selection_changed())
        self.refresh()
        self.tree.focus_set()

    def refresh(self):
        self.retention_status.configure(
            text=(
                self.history.annotation_expiration_notice()
                or "已完成历史按最近20组、30天及50MiB预算保留；过期后不可撤销。"
            )
        )
        selected = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        for group in self.history.groups():
            undoable = self.history.group_for_action(group.group_id, undo=True) is not None
            redoable = self.history.group_for_action(group.group_id, undo=False) is not None
            state = "可撤销" if undoable else "已撤销，可重做" if redoable else group.status
            self.tree.insert(
                "",
                tk.END,
                iid=group.group_id,
                values=(
                    group.created_at,
                    state,
                    len(group.edited_rows) + len(group.propagated_rows),
                    len(group.rule_changes),
                    group.group_id,
                ),
            )
        for entry in self.history.metadata_headers(limit=20):
            self.tree.insert(
                "",
                tk.END,
                values=(
                    entry["created_at"],
                    "语言标注",
                    entry.get("rows_count", len(entry.get("rows", []))),
                    0,
                    "",
                ),
            )
        if selected and self.tree.exists(selected[0]):
            self.tree.selection_set(selected[0])
        self._selection_changed()

    def _selected_group(self):
        selection = self.tree.selection()
        return (
            selection[0]
            if selection and self.history.find_group(selection[0]) is not None
            else None
        )

    def _selection_changed(self):
        group_id = self._selected_group()
        for button, undo in ((self.undo, True), (self.redo, False)):
            allowed = (
                self.can_edit and group_id and self.history.group_for_action(group_id, undo=undo)
            )
            button.configure(state=tk.NORMAL if allowed else tk.DISABLED)

    def _apply(self, *, undo):
        group_id = self._selected_group()
        if (
            not self.can_edit
            or not group_id
            or self.history.group_for_action(group_id, undo=undo) is None
        ):
            return
        self.execute(group_id, undo=undo)
        self.refresh()
