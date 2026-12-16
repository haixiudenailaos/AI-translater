"""Versioned series history with cancellable, paginated impact review."""

from __future__ import annotations

import tkinter as tk
from queue import Empty, SimpleQueue
from threading import Event, Thread
from tkinter import messagebox, ttk


def show_history(owner, record):
    service = owner.service
    changes = service.store.list_changes(record.series_id)[::-1]
    if not changes:
        owner.notice_var.set("所选系列暂无发布记录。")
        return None
    win = tk.Toplevel(owner.window)
    win.title(f"系列变更与影响 · {record.display_name}")
    win.geometry("870x540")
    bar = ttk.Frame(win, padding=8)
    bar.pack(fill="x")
    picker = ttk.Combobox(
        bar,
        state="readonly",
        width=36,
        values=[f"版本 {c.new_revision} · {c.created_utc}" for c in changes],
    )
    picker.pack(side="left")
    picker.current(0)
    status = tk.StringVar(win, value="扫描仅检查译文，不会修改正文或调用模型。")
    ttk.Label(win, textvariable=status, wraplength=830).pack(anchor="w", padx=8)
    headings = ("书籍 ID", "行号", "语言", "类型", "命中术语")
    table = ttk.Treeview(win, columns=headings, show="headings", height=16)
    for h, width in zip(headings, (260, 65, 80, 110, 260), strict=False):
        table.heading(h, text=h)
        table.column(h, width=width)
    scroll = ttk.Scrollbar(win, command=table.yview)
    table.configure(yscrollcommand=scroll.set)
    footer = ttk.Frame(win, padding=6)
    footer.pack(side="bottom", fill="x")
    scroll.pack(side="right", fill="y")
    table.pack(fill="both", expand=True)
    stop = Event()
    win.bind("<Destroy>", lambda event: stop.set() if event.widget == win else None)
    page = 0
    rows = []
    page_label = tk.StringVar(win)

    def display(delta=0):
        nonlocal page
        pages = max(1, (len(rows) + 99) // 100)
        page = min(pages - 1, max(0, page + delta))
        table.delete(*table.get_children())
        for row in rows[page * 100 : page * 100 + 100]:
            table.insert("", "end", values=row)
        page_label.set(f"第 {page+1}/{pages} 页")

    def reset(event=None):
        rows.clear()
        display()
        status.set("请选择扫描或继续。不会改写正文。")

    picker.bind("<<ComboboxSelected>>", reset)

    def scan(resume=False):
        if owner._scan_inputs is None:
            status.set("未连接书库，无法读取各卷。")
            return
        try:
            reader, rules, valid = owner._scan_inputs()
        except Exception as exc:
            status.set(f"读取书库失败：{exc}")
            return
        reset()
        for button in controls:
            button.configure(state="disabled")
        picker.configure(state="disabled")
        stop.clear()
        change = changes[picker.current()]
        mailbox = SimpleQueue()

        def worker():
            try:
                outcome = reader.scan_impact(
                    change.change_id,
                    cancelled=stop.is_set,
                    resume=resume,
                    global_rules=rules,
                    progress=lambda i, n: mailbox.put(("progress", f"已扫描 {i}/{n} 卷")),
                )
                mailbox.put(("done", outcome))
            except Exception as exc:
                mailbox.put(("error", str(exc)))

        def poll():
            if not win.winfo_exists():
                return
            try:
                while True:
                    kind, result = mailbox.get_nowait()
                    if kind != "progress":
                        break
                    status.set(result)
            except Empty:
                win.after(60, poll)
                return
            picker.configure(state="readonly")
            for button in controls:
                button.configure(state="normal")
            if kind == "error":
                status.set(f"扫描失败：{result}")
                return
            try:
                stale = not valid() or service.store.get_series(record.series_id) != record
            except Exception as exc:
                status.set(f"无法复核扫描结果：{exc}")
                return
            if stale:
                status.set("当前书、正文或系列已变更，请刷新后重新扫描。")
                return
            status.set(
                f"已扫描 {result.scanned_books} 卷，未扫描 {len(result.unscanned_books)} 卷 · 机器 {result.affected_machine_rows} 行，人工 {result.manual_rows} 行，语言待核 {result.unknown_language_rows} 行，无影响 {result.unaffected_rows} 行。"
            )
            rows.extend(
                (book, "", "", "未扫描", "离线、已变化或中断") for book in result.unscanned_books
            )
            for d in result.details:
                rows.append(
                    (
                        d["book_id"],
                        d["index"] + 1 if d["index"] is not None else "",
                        d["language"],
                        "语言待核" if not d["language"] else ("人工" if d["manual"] else "机器"),
                        "、".join(d["hits"]),
                    )
                )
            display()

        Thread(target=worker, daemon=True, name="series-impact").start()
        win.after(40, poll)

    def revert():
        change = changes[picker.current()]
        if not messagebox.askyesno(
            "确认撤销",
            f"将系列规则恢复到版本 {change.new_revision} 发布之前，并创建反向版本。不会修改正文或费用。继续？",
            parent=win,
        ):
            return
        try:
            service.revert(change.change_id, expected_revision=record.revision, actor="ui")
        except Exception as exc:
            status.set(f"未撤销：{exc}")
            return
        owner._changed()
        owner.refresh()
        owner.notice_var.set("已发布反向版本，可在变更与影响中扫描。")
        win.destroy()

    controls = []
    for title, command in (
        ("扫描", scan),
        ("继续扫描", lambda: scan(True)),
        ("撤销此版本", revert),
    ):
        button = ttk.Button(bar, text=title, command=command)
        button.pack(side="left", padx=3)
        controls.append(button)
    ttk.Button(bar, text="暂停扫描", command=stop.set).pack(side="left")
    ttk.Button(footer, text="上一页", command=lambda: display(-1)).pack(side="left")
    ttk.Label(footer, textvariable=page_label).pack(side="left")
    ttk.Button(footer, text="下一页", command=lambda: display(1)).pack(side="left")
    display()
    return win
