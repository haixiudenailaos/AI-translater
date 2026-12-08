"""Native, keyboard-accessible book/version selection with a read-only preview."""

import tkinter as tk
from collections.abc import Callable, Sequence
from queue import Empty, SimpleQueue
from threading import Event, Thread
from tkinter import ttk
from typing import TypeVar

T = TypeVar("T")


def run_book_worker(
    parent, status: str, work: Callable[[Callable[[], bool]], T], *, cancellable: bool = True
) -> T | None:
    """Keep Tk responsive while the worker reads or publishes a backup."""
    window = tk.Toplevel(parent)
    window.title("恢复新版备份")
    window.transient(parent)
    frame = ttk.Frame(window, padding=16)
    frame.pack(fill=tk.BOTH, expand=True)
    ttk.Label(frame, text=status, wraplength=420).pack(anchor=tk.W)
    cancelled = Event()
    queue: SimpleQueue[tuple[T | None, Exception | None]] = SimpleQueue()
    received: list[tuple[T | None, Exception | None]] = []
    poll_id: str | None = None

    def stop(_event=None):
        if cancellable:
            cancelled.set()
            if poll_id is not None:
                window.after_cancel(poll_id)
            window.destroy()

    def perform():
        try:
            queue.put((work(cancelled.is_set), None))
        except Exception as exc:
            queue.put((None, exc))

    def poll():
        nonlocal poll_id
        try:
            received.append(queue.get_nowait())
        except Empty:
            poll_id = window.after(25, poll)
            return
        poll_id = None
        window.destroy()

    if cancellable:
        button = ttk.Button(frame, text="取消", command=stop)
        button.pack(anchor=tk.E, pady=(12, 0))
        button.focus_set()
        window.bind("<Escape>", stop)
    window.protocol("WM_DELETE_WINDOW", stop)
    window.grab_set()
    Thread(target=perform, name="book-recovery", daemon=cancellable).start()
    poll_id = window.after(25, poll)
    window.wait_window()
    if not received:
        cancelled.set()
        return None
    result, exception = received[0]
    if exception is not None:
        raise exception
    return result


def choose_book_item(parent, title: str, items: Sequence[tuple[str, str]]) -> int | None:
    if not items:
        return None
    window = tk.Toplevel(parent)
    window.title(title)
    window.transient(parent)
    window.geometry("760x480")
    frame = ttk.Frame(window, padding=12)
    frame.pack(fill=tk.BOTH, expand=True)
    ttk.Label(frame, text="选择一项，核对下方范围与差异后继续：").pack(anchor=tk.W)
    listing = ttk.Treeview(
        frame, columns=("label",), show="headings", selectmode="browse", height=8
    )
    listing.heading("label", text="书籍 / 备份版本")
    listing.column("label", width=680)
    scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=listing.yview)
    listing.configure(yscrollcommand=scroll.set)
    scroll.pack(side=tk.RIGHT, fill=tk.Y)
    listing.pack(fill=tk.BOTH, expand=True, pady=8)
    for index, (label, _detail) in enumerate(items):
        listing.insert("", tk.END, iid=str(index), values=(label,))
    preview = tk.Text(frame, height=9, wrap=tk.WORD, state=tk.DISABLED)
    preview.pack(fill=tk.BOTH, expand=True)
    buttons = ttk.Frame(frame)
    buttons.pack(fill=tk.X, pady=(10, 0))
    selected: list[int] = []

    def show_preview(_event=None):
        current = listing.selection()
        if current:
            preview.configure(state=tk.NORMAL)
            preview.delete("1.0", tk.END)
            preview.insert("1.0", items[int(current[0])][1])
            preview.configure(state=tk.DISABLED)

    def accept(_event=None):
        current = listing.selection()
        if current:
            selected.append(int(current[0]))
            window.destroy()

    ttk.Button(buttons, text="取消", command=window.destroy).pack(side=tk.RIGHT)
    ttk.Button(buttons, text="选择并继续", command=accept).pack(side=tk.RIGHT, padx=8)
    listing.bind("<<TreeviewSelect>>", show_preview)
    listing.bind("<Return>", accept)
    window.bind("<Escape>", lambda _event: window.destroy())
    listing.selection_set("0")
    show_preview()
    listing.focus_set()
    window.grab_set()
    window.wait_window()
    return selected[0] if selected else None
