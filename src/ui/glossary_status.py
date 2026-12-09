"""A shared, visible status for glossary preparation in both native windows."""

import tkinter as tk
from tkinter import ttk

from .theme import COLORS


class GlossaryStatusCard(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent, style="Term.TFrame", padding=0)
        self.columnconfigure(1, weight=1)
        self._phase = None
        self._stripe = tk.Frame(self, width=4, background=COLORS["accent"])
        self._stripe.grid(row=0, column=0, sticky=tk.NS)
        content = ttk.Frame(self, style="Term.TFrame", padding=(12, 8))
        content.grid(row=0, column=1, sticky=tk.EW)
        header = ttk.Frame(content, style="Term.TFrame")
        header.pack(fill=tk.X)
        self.actions = ttk.Frame(header, style="Term.TFrame")
        self.actions.pack(side=tk.RIGHT, padx=(8, 0))
        self.title_label = ttk.Label(header, style="Term.Title.TLabel")
        self.title_label.pack(side=tk.LEFT)
        self.message_label = ttk.Label(content, style="Term.TLabel", wraplength=600, anchor=tk.W)
        self.message_label.pack(fill=tk.X, pady=(4, 6))
        self.progress = ttk.Progressbar(content, maximum=100, takefocus=False)
        self.progress.pack(fill=tk.X)
        content.bind(
            "<Configure>",
            lambda event: self.message_label.configure(wraplength=max(100, event.width - 24)),
        )
        self.set_state("识别原文术语 → 保存目标语言译名 → 同步一致性", "idle")

    def set_state(self, message: str, phase: str) -> None:
        titles = {
            "idle": ("自动术语表", "accent"),
            "running": ("正在预处理术语表", "accent"),
            "waiting": ("术语表等待处理", "warning"),
            "ready": ("术语表已就绪", "accent_pressed"),
            "error": ("术语表处理失败", "danger"),
            "stopped": ("术语处理已停止", "muted"),
        }
        title, color = titles.get(phase, titles["idle"])
        self.title_label.configure(text=title, foreground=COLORS[color])
        self._stripe.configure(background=COLORS[color])
        self.message_label.configure(text=message)
        # Start once per transition so frequent batch messages don't reset motion.
        if phase != self._phase:
            self.progress.stop()
            if phase == "running":
                self.progress.configure(mode="indeterminate", value=0)
                self.progress.start(20)
            else:
                self.progress.configure(mode="determinate", value=100 if phase == "ready" else 0)
            self._phase = phase

    def destroy(self):
        self.progress.stop()
        super().destroy()
