"""Q1 read-only quality center window.

The window only renders computed reports and forwards user intents through
injected callbacks. It never calls the translation provider and never mutates
book content or language metadata.
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from collections.abc import Callable, Mapping, Sequence
from tkinter import filedialog, ttk
from typing import Any

from ..application.quality_review import QualityIssueType, QualitySeverity
from ..application.quality_session import (
    DISPOSITION_ACKNOWLEDGED,
    DISPOSITION_IGNORED,
    DISPOSITION_OPEN,
    ReviewFinding,
    ReviewReport,
    ReviewRow,
    ReviewSnapshot,
    language_display,
    write_report_file,
)
from ..utils.logger import get_logger
from .theme import COLORS

logger = get_logger(__name__)

STATE_NO_BOOK = "no_book"
STATE_LOADING = "loading"
STATE_IDLE = "idle"
STATE_CHECKING = "checking"
STATE_READY = "ready"
STATE_STALE = "stale"
STATE_CANCELLED = "cancelled"
STATE_ERROR = "error"
STATE_EMPTY = "empty"

SEVERITY_LABELS = {
    QualitySeverity.ERROR: "错误",
    QualitySeverity.WARNING: "警告",
    QualitySeverity.INFO: "待复核",
}

ISSUE_TYPE_LABELS = {
    QualityIssueType.MISSING_TRANSLATION: "漏译",
    QualityIssueType.INTERNAL_MARKER: "内部标记",
    QualityIssueType.NUMBER_MISMATCH: "数字不一致",
    QualityIssueType.UNCHANGED_TRANSLATION: "疑似未翻译",
    QualityIssueType.LENGTH_ANOMALY: "长度异常",
    QualityIssueType.REPEATED_TRANSLATION: "译文重复",
    QualityIssueType.GLOSSARY_MISS: "术语未命中",
    QualityIssueType.GLOSSARY_REVIEW: "术语待复核",
}

STATUS_LABELS = {
    DISPOSITION_OPEN: "待处理",
    DISPOSITION_IGNORED: "已忽略",
    DISPOSITION_ACKNOWLEDGED: "已确认",
}

_RENDER_CHUNK_SIZE = 200


def chapter_display(chapter_id: str) -> str:
    value = chapter_id.strip() if chapter_id else ""
    return value or "未分章"


def _string_items(value: object) -> list[str]:
    if isinstance(value, list | tuple):
        return [str(item) for item in value]
    return []


class QualityWindow:
    """Single-purpose read-only quality center view."""

    def __init__(
        self,
        parent: Any,
        *,
        context_provider: Callable[[], Mapping[str, Any]],
        request_check: Callable[[], object],
        cancel_check: Callable[[], object],
        locate_row: Callable[[str], tuple[str, str]],
        edit_row: Callable[[str], tuple[str, str] | None],
        on_closed: Callable[[], None] | None = None,
        initial_result: tuple[int, ReviewSnapshot, ReviewReport] | None = None,
        initial_checking_generation: int | None = None,
        export_writer: Callable[..., None] = write_report_file,
        focus_target: Any | None = None,
        set_disposition: Callable[[str, str, int], tuple[bool, str]] | None = None,
        plan_retranslation: Callable[[Sequence[str]], tuple[bool, str]] | None = None,
    ) -> None:
        self._parent = parent
        self._context_provider = context_provider
        self._request_check = request_check
        self._cancel_check = cancel_check
        self._locate_row = locate_row
        self._edit_row = edit_row
        self._set_disposition = set_disposition
        self._plan_retranslation = plan_retranslation
        self._on_closed = on_closed
        self._export_writer = export_writer
        self._focus_target = focus_target
        self._return_focus: Any | None = None
        try:
            self._return_focus = parent.focus_get()
        except Exception:  # noqa: BLE001 - focus lookup is best effort
            self._return_focus = None

        self._closed = False
        self._active_generation = -1
        self._checking = False
        self._cancelled = False
        self._error_message = ""
        self._notice_message = ""
        self._report: ReviewReport | None = None
        self._snapshot: ReviewSnapshot | None = None
        self._rows_by_id: dict[str, ReviewRow] = {}
        self._rows_by_line: dict[int, ReviewRow] = {}
        self._findings_by_key: dict[str, ReviewFinding] = {}
        self._filtered: list[ReviewFinding] = []
        self._chapter_label_to_id: dict[str, str] = {}
        self._type_label_to_kind: dict[str, QualityIssueType] = {
            label: kind for kind, label in ISSUE_TYPE_LABELS.items()
        }
        self._context: dict[str, Any] = {}
        self._render_generation = 0
        self._render_after_id: str | None = None
        self._search_after_id: str | None = None
        self._export_poll_id: str | None = None
        self._export_queue: queue.SimpleQueue[tuple[bool, str, str]] = queue.SimpleQueue()
        self._pending_exports = 0
        self.state = STATE_NO_BOOK

        self.window = tk.Toplevel(parent)
        self.window.title("质检中心")
        self.window.geometry("980x680")
        self.window.minsize(720, 520)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self.window.bind("<FocusIn>", self._on_focus_in, add="+")

        self._build_ui()
        self._on_filter_change()
        if initial_result is not None:
            generation, snapshot, report = initial_result
            self.show_result(generation, snapshot, report)
        if initial_checking_generation is not None:
            self.show_checking(initial_checking_generation)
        self.refresh_context_state()
        self.table.focus_set()

    # ── UI construction ───────────────────────────────────────────

    def _build_ui(self) -> None:
        main = ttk.Frame(self.window, padding=10)
        main.pack(fill=tk.BOTH, expand=True)
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(4, weight=1, minsize=70)
        main.grid_rowconfigure(5, weight=1)

        header = ttk.Frame(main)
        header.grid(row=0, column=0, sticky="ew")
        self.title_var = tk.StringVar(value="质检中心")
        header.grid_columnconfigure(0, weight=1)
        ttk.Label(
            header, textvariable=self.title_var, font=("TkDefaultFont", 11, "bold"), width=1
        ).grid(row=0, column=0, sticky="ew")
        actions = ttk.Frame(header)
        actions.grid(row=0, column=1, sticky="e")
        self.recheck_btn = ttk.Button(actions, text="重新检查", command=self._on_recheck)
        self.recheck_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.cancel_btn = ttk.Button(actions, text="取消", command=self._on_cancel)
        self.cancel_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.export_btn = ttk.Button(actions, text="导出报告", command=self._on_export)
        self.export_btn.pack(side=tk.LEFT)

        self.stats_var = tk.StringVar(value="")
        stats = ttk.Label(main, textvariable=self.stats_var)
        stats.grid(row=1, column=0, sticky="ew", pady=(8, 4))

        filters = ttk.Frame(main)
        filters.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        filters.grid_columnconfigure(1, weight=1)
        filters.grid_columnconfigure(3, weight=1)
        ttk.Label(filters, text="章节").grid(row=0, column=0)
        self.chapter_var = tk.StringVar(value="全部章节")
        self.chapter_filter = ttk.Combobox(
            filters,
            textvariable=self.chapter_var,
            values=("全部章节",),
            state="readonly",
            width=18,
        )
        self.chapter_filter.grid(row=0, column=1, sticky="ew", padx=(4, 12))
        self.chapter_filter.bind("<<ComboboxSelected>>", lambda _event: self._on_filter_change())
        ttk.Label(filters, text="类型").grid(row=0, column=2)
        self.type_var = tk.StringVar(value="全部类型")
        self.type_filter = ttk.Combobox(
            filters,
            textvariable=self.type_var,
            values=("全部类型", *ISSUE_TYPE_LABELS.values()),
            state="readonly",
            width=14,
        )
        self.type_filter.grid(row=0, column=3, sticky="ew", padx=(4, 12))
        self.type_filter.bind("<<ComboboxSelected>>", lambda _event: self._on_filter_change())
        self.unresolved_only_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            filters,
            text="只看未解决",
            variable=self.unresolved_only_var,
            command=self._on_filter_change,
        ).grid(row=0, column=4, sticky="w")
        search = ttk.Frame(filters)
        search.grid(row=1, column=0, columnspan=5, sticky="ew", pady=(4, 0))
        search.grid_columnconfigure(1, weight=1)
        ttk.Label(search, text="搜索原文或译文").grid(row=0, column=0)
        self.search_var = tk.StringVar()
        self.search_entry = ttk.Entry(search, textvariable=self.search_var, width=12)
        self.search_entry.grid(row=0, column=1, sticky="ew", padx=(4, 12))
        self.search_entry.bind("<KeyRelease>", self._on_search_key)
        self.search_entry.bind("<Return>", lambda _event: self._on_filter_change())
        self.visible_var = tk.StringVar(value="显示 0 / 0 项")
        ttk.Label(search, textvariable=self.visible_var).grid(row=0, column=2)

        self.state_var = tk.StringVar(value="")
        self.state_label = ttk.Label(
            main, textvariable=self.state_var, wraplength=900, takefocus=True
        )
        self.state_label.grid(row=3, column=0, sticky="ew", pady=(0, 4))

        table_frame = ttk.Frame(main)
        table_frame.grid(row=4, column=0, sticky="nsew")
        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)
        columns = ("chapter", "line", "severity", "kind", "reason", "status")
        self.table = ttk.Treeview(
            table_frame, columns=columns, show="headings", selectmode="extended", height=5
        )
        for key, label, width, stretch in (
            ("chapter", "章节", 150, False),
            ("line", "原文行号", 75, False),
            ("severity", "级别", 70, False),
            ("kind", "类型", 110, False),
            ("reason", "原因", 360, True),
            ("status", "状态", 80, False),
        ):
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=50, anchor="w", stretch=stretch)
        self.table.column("line", anchor="center")
        self.table.column("severity", anchor="center")
        self.table.column("status", anchor="center")
        scroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.table.tag_configure("error", foreground=COLORS["danger"])
        self.table.tag_configure("warning", foreground=COLORS["warning"])
        self.table.tag_configure("info", foreground=COLORS["muted"])
        self.table.tag_configure("ignored", foreground=COLORS["muted"])
        self.table.bind("<<TreeviewSelect>>", self._on_select)
        self.table.bind("<Double-Button-1>", self._on_activate)
        self.table.bind("<Return>", self._on_activate)

        detail = ttk.LabelFrame(main, text="问题详情", padding=8)
        detail.grid(row=5, column=0, sticky="nsew", pady=(8, 0))
        detail.grid_columnconfigure(1, weight=1)
        self.detail_header_var = tk.StringVar(value="选择一条问题查看详情")
        self.detail_header_label = ttk.Label(
            detail, textvariable=self.detail_header_var, wraplength=880
        )
        self.detail_header_label.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.prev_text = self._make_readonly_text(detail, height=2)
        self.source_text = self._make_readonly_text(detail, height=3)
        self.target_text = self._make_readonly_text(detail, height=3)
        self.next_text = self._make_readonly_text(detail, height=2)
        self.evidence_text = self._make_readonly_text(detail, height=4)
        for row_index, label_text, widget in (
            (1, "前一句", self.prev_text),
            (2, "原文", self.source_text),
            (3, "译文", self.target_text),
            (4, "后一句", self.next_text),
            (5, "原因/证据", self.evidence_text),
        ):
            ttk.Label(detail, text=label_text).grid(
                row=row_index, column=0, sticky="nw", padx=(0, 8), pady=2
            )
            detail.grid_rowconfigure(row_index, weight=int(str(widget.cget("height"))))
            widget.grid(row=row_index, column=1, sticky="nsew", pady=2)

        detail_actions = ttk.Frame(detail)
        detail_actions.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.locate_btn = ttk.Button(detail_actions, text="定位正文", command=self._locate_selected)
        self.locate_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.edit_btn = ttk.Button(detail_actions, text="编辑译文", command=self._edit_selected)
        self.edit_btn.pack(side=tk.LEFT)
        self.retranslate_btn = ttk.Button(
            detail_actions, text="重译所选行…", command=self._plan_selected_retranslation
        )
        self.retranslate_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.ignore_btn = ttk.Button(detail_actions, text="忽略此项", command=self._toggle_ignore)
        self.ignore_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.ack_btn = ttk.Button(
            detail_actions, text="标记已确认", command=self._toggle_acknowledge
        )
        self.ack_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.notice_var = tk.StringVar(value="")
        ttk.Label(detail_actions, textvariable=self.notice_var).pack(side=tk.LEFT, padx=(12, 0))

        main.bind("<Configure>", self._on_configure, add="+")

    def _make_readonly_text(self, parent: Any, *, height: int) -> tk.Text:
        widget = tk.Text(
            parent,
            height=height,
            wrap=tk.WORD,
            state=tk.DISABLED,
            relief=tk.SOLID,
            borderwidth=1,
            background=COLORS["surface"],
            foreground=COLORS["text"],
            highlightthickness=0,
        )
        return widget

    def _on_configure(self, event: Any) -> None:
        width = max(200, int(getattr(event, "width", 0) or 0) - 30)
        self.state_label.configure(wraplength=width)
        self.detail_header_label.configure(wraplength=width)

    def _on_focus_in(self, event: Any) -> None:
        if self._closed:
            return
        if event.widget is self.window or event.widget is self.table:
            self.refresh_context_state()

    # ── Context / state ──────────────────────────────────────────

    def _read_context(self) -> dict[str, Any]:
        try:
            context = self._context_provider()
        except Exception as exc:  # noqa: BLE001 - window must stay usable
            logger.debug("读取质检上下文失败: %s", exc)
            return {"context_error": "无法读取正文或术语规则，请重新检查。", "identity": None}
        if isinstance(context, Mapping):
            return dict(context)
        return {"has_book": False, "loading": False, "identity": None}

    def refresh_context_state(self) -> None:
        if self._closed:
            return
        self._context = self._read_context()
        book_label = str(self._context.get("book_label", "") or "当前书籍")
        language = str(self._context.get("language", "") or "")
        language_label = str(
            self._context.get("language_label", "")
            or language_display(language, known=bool(language.strip()))
        )
        if self._context.get("has_book", False):
            self.title_var.set(f"质检中心    {book_label} · {language_label}")
        else:
            self.title_var.set("质检中心")
        self._update_state()

    def _stale_reason(self) -> str:
        report = self._report
        if report is None:
            return ""
        identity = self._context.get("identity")
        if not isinstance(identity, tuple) or len(identity) != 5:
            return ""
        report_identity = report.identity
        if identity == report_identity:
            return ""
        if identity[0] != report_identity[0] or identity[1] != report_identity[1]:
            return "当前书籍或会话已变化，报告已过期；请重新检查。"
        if identity[2] != report_identity[2]:
            return "正文已编辑，报告已过期；请重新检查。"
        if identity[3] != report_identity[3]:
            return "目标语言已变化，报告已过期；请重新检查。"
        if identity[4] != report_identity[4]:
            return "术语规则已变化，报告已过期；请重新检查。"
        return "报告已过期；请重新检查。"

    def _update_state(self) -> None:
        if self._closed:
            return
        context = self._context
        message = ""
        if context.get("context_error"):
            state = STATE_ERROR
            message = str(context["context_error"])
        elif not context.get("has_book", False):
            state = STATE_NO_BOOK
            message = "尚未打开书籍或文本。请先在主窗口导入内容。"
        elif context.get("loading", False):
            state = STATE_LOADING
            message = "书籍正在加载，完成后可运行质检。"
        elif self._checking:
            state = STATE_CHECKING
            message = "正在检查……"
        elif self._cancelled and self._report is None:
            state = STATE_CANCELLED
            message = "检查已取消。"
        elif self._error_message and self._report is None:
            state = STATE_ERROR
            message = f"检查失败：{self._error_message}"
        elif self._report is None:
            state = STATE_IDLE
            message = "尚未运行质检。点击“重新检查”生成本地报告。"
        elif self._error_message:
            state = STATE_ERROR
            message = f"检查失败：{self._error_message}（仍显示上次报告，已标记过期）"
        elif self._cancelled:
            state = STATE_CANCELLED
            message = "检查已取消，保留上次报告并标记为过期。"
        else:
            stale_reason = self._stale_reason()
            if stale_reason:
                state = STATE_STALE
                message = stale_reason
            elif not self._report.affected_rows:
                state = STATE_EMPTY
                message = (
                    "未发现问题。"
                    if not self._report.findings
                    else "未发现问题（仅统计待处理项）。"
                )
                if self._report.ignored_count:
                    message += f"已忽略 {self._report.ignored_count} 项。"
                if self._report.acknowledged_count:
                    message += f"已确认 {self._report.acknowledged_count} 项。"
            else:
                state = STATE_READY
                message = "检查完成。"
        self.state = state
        if context.get("disposition_persistent") is False:
            note = "无持久书籍身份：忽略/确认仅在本次会话有效，关闭后失效。"
            message = f"{message}\n{note}" if message else note
        self.state_var.set(message)
        self._update_stats()
        self._update_button_states()

    def _update_stats(self) -> None:
        report = self._report
        if report is None:
            self.stats_var.set("错误 0 项    警告 0 项    待复核 0 项    涉及 0 行    已忽略 0 项")
            return
        text = (
            f"错误 {report.error_count} 项    警告 {report.warning_count} 项    "
            f"待复核 {report.review_count} 项    涉及 {report.affected_rows} 行    "
            f"已忽略 {report.ignored_count} 项"
        )
        if report.acknowledged_count:
            text += f"    已确认 {report.acknowledged_count} 项"
        self.stats_var.set(text)

    def _selected_finding(self) -> ReviewFinding | None:
        try:
            selection = self.table.selection()
        except Exception:  # noqa: BLE001
            return None
        if not selection:
            return None
        return self._findings_by_key.get(selection[0])

    def _update_button_states(self) -> None:
        context = self._context
        can_check = bool(
            context.get("has_book") or context.get("context_error")
        ) and not context.get("loading", False)
        finding = self._selected_finding()
        has_finding = finding is not None
        # No outstanding findings does not prevent restoring an ignored item.
        fresh = self.state in (STATE_READY, STATE_EMPTY)
        saving = bool(context.get("saving"))
        self.recheck_btn.configure(state=tk.NORMAL if can_check and not saving else tk.DISABLED)
        self.cancel_btn.configure(state=tk.NORMAL if self._checking else tk.DISABLED)
        self.export_btn.configure(state=tk.NORMAL if self._report is not None else tk.DISABLED)
        self.locate_btn.configure(state=tk.NORMAL if fresh and has_finding else tk.DISABLED)
        self.edit_btn.configure(state=tk.NORMAL if fresh and has_finding else tk.DISABLED)
        self.retranslate_btn.configure(
            state=tk.NORMAL
            if fresh and has_finding and self._plan_retranslation is not None and not saving
            else tk.DISABLED
        )
        disposition_enabled = (
            fresh and has_finding and self._set_disposition is not None and not saving
        )
        if finding is not None:
            self.ignore_btn.configure(
                text="撤销忽略" if finding.state == DISPOSITION_IGNORED else "忽略此项"
            )
            self.ack_btn.configure(
                text="恢复待处理" if finding.state == DISPOSITION_ACKNOWLEDGED else "标记已确认"
            )
        else:
            self.ignore_btn.configure(text="忽略此项")
            self.ack_btn.configure(text="恢复待处理")
        self.ignore_btn.configure(state=tk.NORMAL if disposition_enabled else tk.DISABLED)
        self.ack_btn.configure(state=tk.NORMAL if disposition_enabled else tk.DISABLED)

    # ── Background outcomes / generations ─────────────────────────

    def show_checking(self, generation: int) -> None:
        if self._closed or generation < self._active_generation:
            return
        self._active_generation = generation
        self._checking = True
        self._cancelled = False
        self._error_message = ""
        self.notice_var.set("")
        self._context = self._read_context()
        self._update_state()

    def show_result(
        self,
        generation: int,
        snapshot: ReviewSnapshot,
        report: ReviewReport,
        *,
        preserve_selection: bool = False,
    ) -> None:
        if self._closed or generation < self._active_generation:
            return
        self._active_generation = generation
        self._checking = False
        self._cancelled = False
        self._error_message = ""
        if not preserve_selection:
            self.notice_var.set("")
        self._report = report
        self._snapshot = snapshot
        self._rows_by_id = {row.row_id: row for row in snapshot.rows}
        self._rows_by_line = {row.line_index: row for row in snapshot.rows}
        self._findings_by_key = {finding.key: finding for finding in report.findings}
        self._refresh_chapter_options()
        self._context = self._read_context()
        self._on_filter_change(select_first=not preserve_selection)

    def show_cancelled(self, generation: int) -> None:
        if self._closed or generation < self._active_generation:
            return
        self._active_generation = generation
        self._checking = False
        self._cancelled = True
        self._error_message = ""
        self._context = self._read_context()
        self._update_state()

    def show_error(self, generation: int, message: str) -> None:
        if self._closed or generation < self._active_generation:
            return
        self._active_generation = generation
        self._checking = False
        self._cancelled = False
        self._error_message = message or "未知错误"
        self._context = self._read_context()
        self._update_state()

    def _on_recheck(self) -> None:
        if self._closed:
            return
        self.notice_var.set("")
        try:
            self._request_check()
        except Exception as exc:  # noqa: BLE001 - surface a safe message
            self.show_error(self._active_generation, str(exc) or exc.__class__.__name__)

    def _on_cancel(self) -> None:
        if self._closed:
            return
        try:
            self._cancel_check()
        except Exception as exc:  # noqa: BLE001
            self.show_error(self._active_generation, str(exc) or exc.__class__.__name__)
            return
        if self._checking:
            self.show_cancelled(self._active_generation)

    # ── Filtering & rendering ─────────────────────────────────────

    def _refresh_chapter_options(self) -> None:
        chapters: list[str] = []
        seen: set[str] = set()
        if self._snapshot is not None:
            for row in sorted(self._snapshot.rows, key=lambda item: item.line_index):
                key = row.chapter_id
                if key not in seen:
                    seen.add(key)
                    chapters.append(key)
        labels: list[str] = ["全部章节"]
        mapping: dict[str, str] = {}
        for chapter_id in chapters:
            label = chapter_display(chapter_id)
            if label in mapping:
                continue
            mapping[label] = chapter_id
            labels.append(label)
        self._chapter_label_to_id = mapping
        self.chapter_filter.configure(values=tuple(labels))
        if self.chapter_var.get() not in labels:
            self.chapter_var.set("全部章节")

    def _on_search_key(self, _event: Any = None) -> None:
        if self._closed:
            return
        if self._search_after_id is not None:
            try:
                self.window.after_cancel(self._search_after_id)
            except Exception:  # noqa: BLE001
                pass
        self._search_after_id = self.window.after(200, self._run_scheduled_filter)

    def _run_scheduled_filter(self) -> None:
        self._search_after_id = None
        if not self._closed:
            self._on_filter_change()

    def _on_filter_change(self, *, select_first: bool = False) -> None:
        if self._closed:
            return
        self._render_filtered(self._filtered_findings(), select_first=select_first)
        self._update_state()

    def _filtered_findings(self) -> list[ReviewFinding]:
        report = self._report
        if report is None:
            return []
        chapter_label = self.chapter_var.get()
        chapter_filter_active = chapter_label != "全部章节"
        chapter_key = self._chapter_label_to_id.get(chapter_label, "\x00")
        type_label = self.type_var.get()
        kind_filter_active = type_label != "全部类型"
        kind_key = self._type_label_to_kind.get(type_label)
        unresolved_only = bool(self.unresolved_only_var.get())
        query = self.search_var.get().strip().casefold()
        result: list[ReviewFinding] = []
        for finding in report.findings:
            if unresolved_only and finding.state != DISPOSITION_OPEN:
                continue
            if chapter_filter_active and finding.chapter_id != chapter_key:
                continue
            if kind_filter_active and finding.kind is not kind_key:
                continue
            if query:
                row = self._rows_by_id.get(finding.row_id)
                if row is None:
                    source = str(finding.evidence.get("source", ""))
                    target = str(finding.evidence.get("target", ""))
                else:
                    source, target = row.source, row.target
                if query not in source.casefold() and query not in target.casefold():
                    continue
            result.append(finding)
        return result

    def _render_filtered(self, findings: Sequence[ReviewFinding], *, select_first: bool) -> None:
        previous_selection = ""
        try:
            selection = self.table.selection()
            if selection:
                previous_selection = selection[0]
        except Exception:  # noqa: BLE001
            previous_selection = ""
        self._render_generation += 1
        generation = self._render_generation
        if self._render_after_id is not None:
            try:
                self.window.after_cancel(self._render_after_id)
            except Exception:  # noqa: BLE001
                pass
            self._render_after_id = None
        try:
            existing = self.table.get_children()
            if existing:
                self.table.delete(*existing)
        except Exception:  # noqa: BLE001
            pass
        if previous_selection and not select_first:
            # Keep the nearest surviving successor when the current issue disappears.
            pos = next(
                (i for i, f in enumerate(self._filtered) if f.key == previous_selection), None
            )
            if (
                pos is not None
                and findings
                and not any(f.key == previous_selection for f in findings)
            ):
                previous_selection = findings[min(pos, len(findings) - 1)].key
        self._filtered = list(findings)
        total = len(self._report.findings) if self._report is not None else 0
        self.visible_var.set(f"显示 {len(self._filtered)} / {total} 项")
        first_key = self._filtered[0].key if self._filtered else ""
        if not self._filtered:
            self._clear_detail()
            if previous_selection and self.window.focus_get() is self.table:
                self.state_label.focus_set()
            self._update_button_states()
            return
        chunk = self._filtered[:_RENDER_CHUNK_SIZE]
        for finding in chunk:
            self._insert_finding_row(finding)
        if len(self._filtered) > _RENDER_CHUNK_SIZE:
            self._render_after_id = self.window.after(
                1,
                lambda: self._render_chunk(
                    generation, _RENDER_CHUNK_SIZE, select_first, first_key, previous_selection
                ),
            )
            if select_first:
                self._select_key(first_key)
            return
        self._finish_render(select_first, first_key, previous_selection)

    def _render_chunk(
        self,
        generation: int,
        start: int,
        select_first: bool,
        first_key: str,
        previous_selection: str,
    ) -> None:
        self._render_after_id = None
        if self._closed or generation != self._render_generation:
            return
        end = min(start + _RENDER_CHUNK_SIZE, len(self._filtered))
        for finding in self._filtered[start:end]:
            self._insert_finding_row(finding)
        if end < len(self._filtered):
            self._render_after_id = self.window.after(
                1,
                lambda: self._render_chunk(
                    generation, end, select_first, first_key, previous_selection
                ),
            )
            return
        # A user may have navigated the first chunk while the rest was inserted.
        if not self.table.selection():
            self._finish_render(select_first, first_key, previous_selection)

    def _finish_render(self, select_first: bool, first_key: str, previous_selection: str) -> None:
        if self._closed:
            return
        if select_first:
            self._select_key(first_key)
        elif previous_selection and self.table.exists(previous_selection):
            self._select_key(previous_selection)
        elif self._filtered:
            self._select_key(first_key)
        else:
            self._clear_detail()
            self.table.focus_set()
        self._update_button_states()

    def _insert_finding_row(self, finding: ReviewFinding) -> None:
        severity_label = SEVERITY_LABELS.get(finding.severity, finding.severity.value)
        kind_label = ISSUE_TYPE_LABELS.get(finding.kind, finding.kind.value)
        status_label = STATUS_LABELS.get(finding.state, finding.state)
        tag = "ignored" if finding.state != DISPOSITION_OPEN else finding.severity.value
        try:
            self.table.insert(
                "",
                tk.END,
                iid=finding.key,
                values=(
                    chapter_display(finding.chapter_id),
                    finding.line_number,
                    severity_label,
                    kind_label,
                    self._row_reason(finding),
                    status_label,
                ),
                tags=(tag,),
            )
        except tk.TclError:
            pass

    def _row_reason(self, finding: ReviewFinding) -> str:
        evidence = finding.evidence
        kind = finding.kind
        if kind is QualityIssueType.NUMBER_MISMATCH:
            source_numbers = "、".join(_string_items(evidence.get("source_numbers")))
            target_numbers = "、".join(_string_items(evidence.get("target_numbers")))
            if source_numbers or target_numbers:
                return f"{source_numbers or '无'} → {target_numbers or '无'}"
        elif kind is QualityIssueType.INTERNAL_MARKER:
            markers = _string_items(evidence.get("markers"))
            if markers:
                return f"残留标记 {'、'.join(markers)}"
        elif kind is QualityIssueType.UNCHANGED_TRANSLATION:
            similarity = evidence.get("similarity")
            if isinstance(similarity, int | float):
                return f"相似度 {similarity:.2f}"
        elif kind is QualityIssueType.LENGTH_ANOMALY:
            return (
                f"{evidence.get('source_length', '?')} → "
                f"{evidence.get('target_length', '?')} 字符"
            )
        elif kind is QualityIssueType.REPEATED_TRANSLATION:
            first_line_number = evidence.get("first_line_number")
            if first_line_number is not None:
                return f"与第 {first_line_number} 行重复"
        elif kind in (QualityIssueType.GLOSSARY_MISS, QualityIssueType.GLOSSARY_REVIEW):
            return f"{evidence.get('source_term', '')} → {evidence.get('expected_target', '')}"
        return finding.message

    def _select_key(self, key: str) -> None:
        if not key:
            self._clear_detail()
            return
        try:
            if not self.table.exists(key):
                self._clear_detail()
                return
            self.table.selection_set(key)
            self.table.focus(key)
            self.table.see(key)
            self._on_select()
        except tk.TclError:
            pass

    # ── Detail ────────────────────────────────────────────────────

    def _on_select(self, _event: Any = None) -> None:
        if self._closed:
            return
        finding = self._selected_finding()
        if finding is None:
            self._clear_detail()
            self._update_button_states()
            return
        self._show_detail(finding)
        self._update_button_states()

    def _clear_detail(self) -> None:
        self.detail_header_var.set("选择一条问题查看详情")
        for widget in (
            self.prev_text,
            self.source_text,
            self.target_text,
            self.next_text,
            self.evidence_text,
        ):
            self._set_text(widget, "（无）")

    def _set_text(self, widget: tk.Text, text: str) -> None:
        try:
            widget.configure(state=tk.NORMAL)
            widget.delete("1.0", tk.END)
            widget.insert("1.0", text)
            widget.configure(state=tk.DISABLED)
        except tk.TclError:
            pass

    def _show_detail(self, finding: ReviewFinding) -> None:
        row = self._rows_by_id.get(finding.row_id) or self._rows_by_line.get(finding.line_index)
        severity_label = SEVERITY_LABELS.get(finding.severity, finding.severity.value)
        kind_label = ISSUE_TYPE_LABELS.get(finding.kind, finding.kind.value)
        status_label = STATUS_LABELS.get(finding.state, finding.state)
        self.detail_header_var.set(
            f"第 {finding.line_number} 行 · {chapter_display(finding.chapter_id)} · "
            f"{severity_label} · {kind_label} · {status_label} · "
            f"语言：{finding.language_label}"
        )
        prev_row = self._rows_by_line.get(finding.line_index - 1)
        next_row = self._rows_by_line.get(finding.line_index + 1)
        self._set_text(
            self.prev_text,
            f"第 {prev_row.line_index + 1} 行：{prev_row.source}" if prev_row else "（无）",
        )
        source = row.source if row is not None else str(finding.evidence.get("source", ""))
        target = row.target if row is not None else str(finding.evidence.get("target", ""))
        self._set_text(self.source_text, source if source else "（空）")
        self._set_text(self.target_text, target if target.strip() else "（空）")
        self._set_text(
            self.next_text,
            f"第 {next_row.line_index + 1} 行：{next_row.source}" if next_row else "（无）",
        )
        self._set_text(self.evidence_text, self._format_evidence(finding))

    def _format_evidence(self, finding: ReviewFinding) -> str:
        evidence = finding.evidence
        kind = finding.kind
        lines = [finding.message]
        if kind is QualityIssueType.MISSING_TRANSLATION:
            lines.append("原文非空，译文为空。")
        elif kind is QualityIssueType.INTERNAL_MARKER:
            markers = _string_items(evidence.get("markers"))
            lines.append("残留标记：" + ("、".join(markers) if markers else "（无）"))
            lines.append("不会自动删除类似正文的标记片段，请人工确认。")
        elif kind is QualityIssueType.NUMBER_MISMATCH:

            def _join(key: str) -> str:
                values = _string_items(evidence.get(key))
                return "、".join(values) if values else "无"

            lines.append(f"原文数字：{_join('source_numbers')}")
            lines.append(f"译文数字：{_join('target_numbers')}")
            lines.append(f"缺失：{_join('missing')}    增加：{_join('added')}")
            repeated_parts: list[str] = []
            for label, key in (("原文重复", "repeated_source"), ("译文重复", "repeated_target")):
                counts = evidence.get(key)
                if isinstance(counts, Mapping) and counts:
                    repeated_parts.append(
                        label
                        + "："
                        + "、".join(f"{key_item}×{count}" for key_item, count in counts.items())
                    )
            lines.append("    ".join(repeated_parts) if repeated_parts else "重复数字：无")
            lines.append("日期、单位和数字含义交由人工判断。")
        elif kind is QualityIssueType.UNCHANGED_TRANSLATION:
            similarity = evidence.get("similarity")
            lines.append(
                f"规范化相似度：{similarity}（阈值 0.92）"
                if similarity is not None
                else "译文与原文高度相似。"
            )
        elif kind is QualityIssueType.LENGTH_ANOMALY:
            lines.append(
                f"原文 {evidence.get('source_length', '?')} 字符，"
                f"译文 {evidence.get('target_length', '?')} 字符，"
                f"比例 {evidence.get('ratio', '?')}（仅提示，不推断必然漏译）。"
            )
        elif kind is QualityIssueType.REPEATED_TRANSLATION:
            first_line_number = evidence.get("first_line_number")
            if first_line_number is None:
                first_index = evidence.get("first_line_index")
                if isinstance(first_index, int):
                    first_line_number = first_index + 1
            lines.append(
                f"同组首行：第 {first_line_number if first_line_number is not None else '?'} 行"
            )
            first_row_id = evidence.get("first_row_id")
            first_row = (
                self._rows_by_id.get(str(first_row_id)) if first_row_id is not None else None
            )
            if first_row is not None:
                lines.append(f"首行原文：{first_row.source}")
                lines.append(f"首行译文：{first_row.target}")
            lines.append("允许同一句对白重复出现；确认后可忽略此项。")
        elif kind in (QualityIssueType.GLOSSARY_MISS, QualityIssueType.GLOSSARY_REVIEW):
            lines.append(f"原词：{evidence.get('source_term', '')}")
            lines.append(f"期望译名：{evidence.get('expected_target', '')}")
            variants = _string_items(evidence.get("expected_variants"))
            lines.append("允许变体：" + ("、".join(variants) if variants else "无"))
            rule_language = str(evidence.get("rule_language", "") or "")
            lines.append(
                f"匹配方式：{evidence.get('match_mode', '')}    "
                f"规则语言：{language_display(rule_language, known=bool(rule_language.strip()))}"
            )
            lines.append(f"当前语言：{finding.language_label}")
            if kind is QualityIssueType.GLOSSARY_REVIEW:
                lines.append("词形或分词不确定，需人工复核；不会自动改写译文。")
        return "\n".join(lines)

    # ── Actions ──────────────────────────────────────────────────

    def _on_activate(self, _event: Any = None) -> str:
        self._locate_selected()
        return "break"

    def _can_act_on_report(self) -> bool:
        # The underlying book may have changed since the last FocusIn event.
        self.refresh_context_state()
        return self.state in (STATE_READY, STATE_EMPTY)

    def _locate_selected(self) -> None:
        if not self._can_act_on_report():
            return
        finding = self._selected_finding()
        if finding is None:
            return
        try:
            code, message = self._locate_row(finding.row_id)
        except Exception as exc:  # noqa: BLE001
            code, message = "missing", str(exc) or "定位失败"
        if code == "missing":
            self.notice_var.set(message or "正文已变化，请复检")
        else:
            self.notice_var.set(message or "已定位到正文")
            self.refresh_context_state()

    def _edit_selected(self) -> None:
        if not self._can_act_on_report():
            return
        finding = self._selected_finding()
        if finding is None:
            return
        try:
            result = self._edit_row(finding.row_id)
        except Exception as exc:  # noqa: BLE001
            self.notice_var.set(str(exc) or "无法打开编辑器")
            return
        if result is not None:
            code, message = result
            self.notice_var.set(
                message or ("正文已变化，请复检" if code == "missing" else "已打开译文编辑器")
            )
        else:
            self.notice_var.set("已打开译文编辑器")

    def _selected_findings(self) -> list[ReviewFinding]:
        try:
            selection = self.table.selection()
        except Exception:  # noqa: BLE001
            return []
        findings: list[ReviewFinding] = []
        for key in selection:
            finding = self._findings_by_key.get(key)
            if finding is not None:
                findings.append(finding)
        return findings

    def _plan_selected_retranslation(self) -> None:
        if not self._can_act_on_report() or self._plan_retranslation is None:
            return
        findings = self._selected_findings()
        if not findings:
            self.notice_var.set("请先选择要重译的问题行")
            return
        keys = tuple(finding.key for finding in findings)
        try:
            ok, message = self._plan_retranslation(keys)
        except Exception as exc:  # noqa: BLE001
            self.notice_var.set(str(exc) or "无法生成重译计划")
            return
        self.notice_var.set(message or ("已提交重译计划" if ok else "未启动重译"))

    def _toggle_ignore(self) -> None:
        finding = self._selected_finding()
        if finding is None or not self._can_act_on_report():
            return
        target = DISPOSITION_OPEN if finding.state == DISPOSITION_IGNORED else DISPOSITION_IGNORED
        self._apply_selected_disposition(target)

    def _toggle_acknowledge(self) -> None:
        finding = self._selected_finding()
        if finding is None or not self._can_act_on_report():
            return
        target = (
            DISPOSITION_OPEN
            if finding.state == DISPOSITION_ACKNOWLEDGED
            else DISPOSITION_ACKNOWLEDGED
        )
        self._apply_selected_disposition(target)

    def _apply_selected_disposition(self, disposition: str) -> None:
        finding = self._selected_finding()
        if finding is None or self._set_disposition is None:
            return
        try:
            ok, message = self._set_disposition(
                finding.key, disposition, finding.disposition_revision
            )
        except Exception as exc:  # noqa: BLE001
            self.notice_var.set(str(exc) or "保存处理状态失败")
            return
        default_message = {
            DISPOSITION_IGNORED: "已忽略此项",
            DISPOSITION_ACKNOWLEDGED: "已标记为已确认",
            DISPOSITION_OPEN: "已恢复为待处理",
        }.get(disposition, "")
        self.notice_var.set(message or (default_message if ok else "保存处理状态失败"))

    # ── Export ───────────────────────────────────────────────────

    def _on_export(self) -> None:
        if self._closed or self._report is None:
            return
        path = filedialog.asksaveasfilename(
            parent=self.window,
            title="导出质检报告",
            defaultextension=".json",
            initialfile="quality_report.json",
            filetypes=[("JSON 文件", "*.json"), ("所有文件", "*.*")],
        )
        if not path:
            return
        self._open_export_options_dialog(path)

    def _open_export_options_dialog(self, path: str) -> None:
        dialog = tk.Toplevel(self.window)
        dialog.title("导出质检报告")
        dialog.transient(self.window)
        dialog.geometry("560x260")
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text=(
                "默认字段：报告版本、生成时间、语言、统计、行号、类型、原因码、处理状态。\n"
                "勾选后才会额外包含原文/译文或规则证据内容。"
            ),
            wraplength=520,
        ).pack(anchor=tk.W)
        ttk.Label(frame, text=f"目标文件：{path}", wraplength=520).pack(anchor=tk.W, pady=(8, 4))
        include_content = tk.BooleanVar(value=False)
        include_rules = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            frame, text="包含原文与译文（含章节、语言与详情文本）", variable=include_content
        ).pack(anchor=tk.W, pady=2)
        ttk.Checkbutton(
            frame, text="包含规则/证据内容（术语原词、期望译名、变体等）", variable=include_rules
        ).pack(anchor=tk.W, pady=2)
        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(12, 0))

        def _confirm() -> None:
            dialog.destroy()
            self._start_export(
                path,
                include_content=bool(include_content.get()),
                include_rules=bool(include_rules.get()),
            )

        ttk.Button(buttons, text="导出", command=_confirm).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 6))
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.grab_set()
        dialog.focus_set()

    def _start_export(
        self, path: str, *, include_content: bool = False, include_rules: bool = False
    ) -> None:
        if self._closed or self._report is None:
            return
        report = self._report
        self._notice_message = f"正在导出到 {path}…"
        self.notice_var.set(self._notice_message)
        self._pending_exports += 1

        def _worker() -> None:
            try:
                self._export_writer(
                    report,
                    path,
                    include_content=include_content,
                    include_rules=include_rules,
                )
            except Exception as exc:  # noqa: BLE001 - report failure to UI
                self._export_queue.put((False, str(exc) or exc.__class__.__name__, path))
            else:
                self._export_queue.put((True, "", path))

        threading.Thread(target=_worker, name="quality-export", daemon=True).start()
        self._schedule_export_poll()

    def _schedule_export_poll(self) -> None:
        if self._closed or self._export_poll_id is not None:
            return
        try:
            self._export_poll_id = self.window.after(30, self._poll_export)
        except tk.TclError:
            self._export_poll_id = None

    def _poll_export(self) -> None:
        self._export_poll_id = None
        if self._closed:
            return
        while True:
            try:
                succeeded, message, path = self._export_queue.get_nowait()
            except queue.Empty:
                break
            self._pending_exports = max(0, self._pending_exports - 1)
            if succeeded:
                self.notice_var.set(f"已导出：{path}")
            else:
                self.notice_var.set(f"导出失败：{message}")
        if self._pending_exports > 0:
            self._schedule_export_poll()

    # ── Lifecycle ────────────────────────────────────────────────

    def is_alive(self) -> bool:
        if self._closed:
            return False
        try:
            return bool(self.window.winfo_exists())
        except Exception:  # noqa: BLE001
            return False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for attribute in ("_render_after_id", "_search_after_id", "_export_poll_id"):
            after_id = getattr(self, attribute, None)
            if after_id is not None:
                try:
                    self.window.after_cancel(after_id)
                except Exception:  # noqa: BLE001
                    pass
                setattr(self, attribute, None)
        if self._on_closed is not None:
            try:
                self._on_closed()
            except Exception as exc:  # noqa: BLE001
                logger.debug("质检窗口关闭回调失败: %s", exc)
        target = self._focus_target if self._focus_target is not None else self._return_focus
        if target is not None:
            try:
                if target is not self._parent and not target.winfo_exists():
                    target = None
            except Exception:  # noqa: BLE001
                target = None
        try:
            self.window.destroy()
        except Exception:  # noqa: BLE001
            pass
        if target is not None:
            try:
                target.focus_set()
            except Exception:  # noqa: BLE001
                pass
