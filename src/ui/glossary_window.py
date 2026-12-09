#!/usr/bin/env python3
"""
术语库管理窗口模块
"""

import copy
import json
import logging
import math
import threading
import tkinter as tk
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, cast

from ..application.book_glossary_store import BookGlossaryCorruptError, BookGlossaryStore
from ..application.candidate_ai_analysis import NEW_ENTITY_MARKER
from ..application.candidate_scan_context import CandidateScanContext
from ..application.candidate_store import CandidateStore
from ..application.term_consistency import PlanRow
from ..domain.book_glossary import (
    ENTITY_CATEGORIES,
    RULE_STATUS_CONFIRMED,
    RULE_STATUS_PENDING,
    BookAliasRule,
    BookEntity,
    BookGlossaryDocument,
)
from ..domain.glossary import (
    GlossaryRule,
    TargetMatchMode,
    glossary_language_notice,
    normalize_glossary_payload,
    normalize_target_language,
)
from ..domain.term_candidate import (
    CANDIDATE_STATUS_CONFIRMED,
    CANDIDATE_STATUS_IGNORED,
    CANDIDATE_STATUS_PENDING,
    CandidateDocument,
)
from ..infrastructure.book_runtime_store import BookRuntimeStore
from ..utils.file_handler import write_json_atomic
from .glossary_status import GlossaryStatusCard
from .theme import COLORS

_MODE_LABELS = {"自动": "auto", "连续文字": "continuous", "独立词": "word", "词形复核": "inflected"}
_MODE_NAMES = {value: key for key, value in _MODE_LABELS.items()}
_STATUS_LABELS = {"confirmed": "已确认", "pending": "待确认"}

logger = logging.getLogger(__name__)


class GlossaryWindow:
    def __init__(
        self,
        parent,
        config_manager,
        book_store: BookGlossaryStore | None = None,
        book_context_provider=None,
        *,
        settings_builder: Callable[[ttk.Frame], None] | None = None,
    ):
        self.parent = parent
        self.config_manager = config_manager
        self._settings_builder = settings_builder
        self.automatic_request_provider: Callable[[], Callable[[str, str], Any] | None] | None = (
            None
        )
        self._automatic_thread: threading.Thread | None = None
        self._automatic_cancel = threading.Event()
        self._automatic_events: SimpleQueue[tuple[str, Any]] = SimpleQueue()
        self._automatic_poll_id = None
        self.automatic_start: Callable[[], None] | None = None
        self.automatic_stop: Callable[[], None] | None = None
        self.automatic_maybe_start: Callable[[], None] | None = None
        from ..application.feature_availability import get_default_feature_availability

        self.feature_availability = get_default_feature_availability()
        # 实体术语方案 §11：本书作用域的可选存储；None 表示仅全局词表。
        self.book_store: BookGlossaryStore | None = book_store
        # 返回 CandidateScanContext；旧三元组按语言未知处理。
        self.book_context_provider = book_context_provider
        # 返回 (prompt -> 模型文本) 可调用或 None；AI 分析默认关闭（§13）。
        self.ai_request_provider = None
        # 本书维护动作（继承补修/恢复/导入/导出）由主窗口注入，避免第二套用例。
        self.book_tools_provider: Callable[[str], None] | None = None
        # 本书运行库（SQLite 单写连接）：候选采用按 §7.3 先准备快照再发布规则。
        self.book_runtime_provider: Callable[[], object] | None = None
        self.book_rule_rows_provider: Callable[[], Sequence[PlanRow]] | None = None
        self.book_rules_changed: Callable[[], None] | None = None
        self.book_write_guard: Callable[[], None] | None = None
        self._ai_analysis_thread: threading.Thread | None = None
        self._ai_cancel = threading.Event()
        self._ai_generation = 0
        # 候选扫描的迟到事件过滤（§11）：generation 不匹配的回调直接丢弃。
        self._candidate_generation = 0
        self._candidate_scan_thread: threading.Thread | None = None
        self._candidate_cancel = threading.Event()
        self._candidate_document: CandidateDocument | None = None
        self._candidate_store: CandidateStore | None = None

        # P1-7：搜索 debounce 的 after_id，避免每次按键都重建整个列表
        self._search_after_id = None
        # P2-4：术语索引 + 分块渲染状态。
        # _term_index 缓存原文、译文、分类、小写索引、目标语言与检查方式，
        # 避免每次搜索都对 5000 术语重复 lower() 字符串。
        # _render_generation 用于取消过期的分块渲染任务（用户快速输入时）。
        self._term_index: list[tuple[str, str, str, str, str, str, str, str]] = []
        self._render_generation = 0
        self._render_after_id = None

        # 创建术语库窗口
        self.window = tk.Toplevel(parent)
        self.window.title("自动术语表" if settings_builder is not None else "术语库管理")
        self.window.transient(parent)
        self.window.grab_set()

        # P1-7：使用 deepcopy 创建工作副本，避免用户编辑直接修改
        # ConfigManager 的内部状态。所有修改操作在工作副本上进行，保存时原子提交。
        self.glossary_data: dict[str, Any] = copy.deepcopy(config_manager.get_glossary())
        getter = getattr(config_manager, "get_app_config", None)
        app = cast(dict[str, Any], getter()) if callable(getter) else {}
        self._default_language = normalize_target_language(str(app.get("target_language", "中文")))
        self.glossary_data = normalize_glossary_payload(
            self.glossary_data, default_target_language=self._default_language
        )
        # 本书术语文档工作副本（§5）：进入本书作用域时按需加载。
        self._book_document: BookGlossaryDocument | None = None
        self._book_loaded = False
        self._scope = tk.StringVar(value="global" if book_store is None else "book")
        self._scope_display = tk.StringVar(value="全局" if book_store is None else "本书")
        # P1-7：dirty 标记，关闭时据此弹 Save/Discard/Cancel
        self._dirty = False
        load_error = getattr(config_manager, "glossary_load_error", "")
        if isinstance(load_error, str) and load_error:
            messagebox.showwarning(
                "术语库未载入", f"原文件已保留，请修复后重新导入。\n{load_error}"
            )
        load_warning = getattr(config_manager, "glossary_load_warning", "")
        if isinstance(load_warning, str) and load_warning:
            messagebox.showwarning("术语库迁移提示", load_warning)

        self.setup_ui()
        self.center_window()
        self.load_terms()
        if self.book_store is not None:
            self.load_candidates()

        # P1-7：拦截窗口关闭动作（Escape / WM_DELETE_WINDOW / 关闭按钮），
        # 有未保存修改时弹 Save/Discard/Cancel 三选一。
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)
        self.window.bind("<Escape>", lambda _event: self._on_close())
        self.window.bind("<Destroy>", self._on_destroy_restore_focus, add="+")

    def _on_destroy_restore_focus(self, event: tk.Event) -> None:
        """P2-1：窗口销毁后把焦点还给父窗口。"""
        if event.widget is not self.window:
            return
        parent = self.parent
        try:
            if parent is not None and parent.winfo_exists():
                parent.focus_set()
        except tk.TclError:
            pass

    def center_window(self):
        """Open with room for the table, while fitting smaller laptop displays."""
        self.window.update_idletasks()
        screen_width = self.window.winfo_screenwidth()
        screen_height = self.window.winfo_screenheight()
        width = min(1120, screen_width - 64)
        height = min(860, screen_height - 96)
        row_height = int(ttk.Style(self.window).lookup("Treeview", "rowheight") or 28)
        reserved_height = (
            self.content_panes.winfo_rooty()
            - self.window.winfo_rooty()
            + self.footer_buttons.winfo_reqheight()
            + 32
        )
        minimum_height = max(600, reserved_height + 3 * row_height + 80 + 88)
        self.window.minsize(min(850, width), min(minimum_height, height))
        x = max(0, (screen_width - width) // 2)
        y = max(0, (screen_height - height) // 2 - 16)
        self.window.geometry(f"{width}x{height}+{x}+{y}")

    def setup_ui(self):
        """设置界面"""
        # 主框架
        container = ttk.Frame(self.window)
        container.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        automatic = getattr(self, "_settings_builder", None) is not None
        if automatic:
            header = ttk.Frame(container)
            header.pack(fill=tk.X, pady=(0, 8))
            ttk.Label(header, text="自动术语表", font="AppFontLarge").pack(side=tk.LEFT)
            hint = ttk.Label(
                header,
                text="AI识别原文并生成目标语言译名 · 识别会调用 API"
                if self.book_store is not None
                else "导入前可查看全局术语，并预选自动同步。",
                foreground=COLORS["muted"],
                font="AppFontSmall",
                wraplength=600,
            )
            hint.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(16, 0))
            hint.bind("<Configure>", lambda event: hint.configure(wraplength=max(100, event.width)))

        # 实体术语方案 §11：术语与候选分页；候选页仅本书作用域可用。
        self.notebook = ttk.Notebook(container)
        self.notebook.pack(fill=tk.BOTH, expand=True)
        main_frame = ttk.Frame(self.notebook)
        self.notebook.add(main_frame, text="术语表" if automatic else "术语")
        if self.book_store is not None:
            candidate_frame = ttk.Frame(self.notebook)
            self.notebook.add(candidate_frame, text="本书候选")
            self._setup_candidate_tab(candidate_frame)
        settings_builder = getattr(self, "_settings_builder", None)
        if settings_builder is not None:
            self.settings_frame = ttk.Frame(self.notebook, padding=12)
            self.notebook.add(self.settings_frame, text="一致性设置")
            settings_builder(self.settings_frame)

        # 实体术语方案 §11：作用域切换（全局 / 本书）。
        scope_frame = ttk.Frame(main_frame)
        scope_frame.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(scope_frame, text="作用域:").pack(side=tk.LEFT)
        scope_values = ["全局"] + (["本书"] if self.book_store is not None else [])
        scope_combo = ttk.Combobox(
            scope_frame,
            textvariable=self._scope_display,
            values=scope_values,
            state="readonly",
            width=8,
        )
        scope_combo.pack(side=tk.LEFT, padx=(5, 10))
        self.scope_combo = scope_combo
        scope_combo.bind("<<ComboboxSelected>>", lambda _e: self.on_scope_change())
        self.scope_hint_label = ttk.Label(
            scope_frame,
            text="本书规则的修改对后续派发的批次生效；运行中的批次保持已取版本。",
            foreground=COLORS["muted"],
            wraplength=600,
        )
        self.scope_hint_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.scope_hint_label.bind(
            "<Configure>",
            lambda event: self.scope_hint_label.configure(wraplength=max(100, event.width)),
        )

        # 工具栏
        self.create_toolbar(main_frame)
        self.language_notice_label = ttk.Label(main_frame, wraplength=780)
        self.language_notice_label.pack(fill=tk.X, pady=(0, 6))
        self.language_notice_label.bind(
            "<Configure>",
            lambda event: self.language_notice_label.configure(wraplength=max(100, event.width)),
        )
        if automatic and self.book_store is not None:
            self._create_automatic_controls(main_frame)

        # Keep save actions visible; the editor can scroll instead of squeezing
        # a populated table down to its headings on short/high-DPI displays.
        footer = ttk.Frame(main_frame)
        footer.pack(side=tk.BOTTOM, fill=tk.X, pady=(8, 0))
        self.create_buttons(footer)
        self.content_panes = tk.PanedWindow(
            main_frame,
            orient=tk.VERTICAL,
            sashwidth=8,
            sashrelief=tk.RAISED,
            background=COLORS["surface_muted"],
            borderwidth=0,
            opaqueresize=True,
        )
        self.content_panes.pack(fill=tk.BOTH, expand=True)
        list_host = ttk.Frame(self.content_panes)
        editor_host = ttk.Frame(self.content_panes)
        row_height = int(ttk.Style(self.window).lookup("Treeview", "rowheight") or 28)
        self.content_panes.add(list_host, minsize=3 * row_height + 80, stretch="always")
        self.content_panes.add(editor_host, minsize=80, stretch="never")
        self.content_panes.bind(
            "<Configure>",
            lambda event: self.content_panes.paneconfigure(
                list_host, minsize=min(3 * row_height + 80, max(80, event.height - 88))
            ),
        )
        self.create_term_list(list_host)
        self._create_scrollable_editor(editor_host)

    def _create_scrollable_editor(self, parent):
        self.editor_canvas = canvas = tk.Canvas(
            parent,
            background=COLORS["surface"],
            borderwidth=0,
            highlightthickness=0,
            yscrollincrement=1,
        )
        scrollbar = ttk.Scrollbar(parent, orient=tk.VERTICAL, command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        content = ttk.Frame(canvas)
        item = canvas.create_window((0, 0), window=content, anchor=tk.NW)
        self.create_edit_area(content)

        def update_region(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"), height=content.winfo_reqheight())

        content.bind("<Configure>", update_region)
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(item, width=event.width))

        def scroll(event):
            if content.winfo_height() > canvas.winfo_height():
                canvas.yview_scroll(-int(event.delta / 120) * 36, "units")
                return "break"

        def reveal(event):
            widget = event.widget
            top = widget.winfo_rooty() - content.winfo_rooty()
            bottom = top + widget.winfo_height()
            visible_top = canvas.canvasy(0)
            visible_bottom = visible_top + canvas.winfo_height()
            if top < visible_top:
                canvas.yview_moveto(top / max(1, content.winfo_height()))
            elif bottom > visible_bottom:
                canvas.yview_moveto(
                    (bottom - canvas.winfo_height()) / max(1, content.winfo_height())
                )

        def bind_children(widget):
            widget.bind("<MouseWheel>", scroll, add="+")
            widget.bind("<FocusIn>", reveal, add="+")
            for child in widget.winfo_children():
                bind_children(child)

        bind_children(content)
        canvas.bind("<MouseWheel>", scroll)
        canvas.bind("<Prior>", lambda _event: canvas.yview_scroll(-1, "pages"))
        canvas.bind("<Next>", lambda _event: canvas.yview_scroll(1, "pages"))

    def create_toolbar(self, parent):
        """创建工具栏"""
        toolbar_frame = ttk.Frame(parent)
        toolbar_frame.pack(fill=tk.X, pady=(0, 10))

        # 搜索框
        ttk.Label(toolbar_frame, text="搜索:").pack(side=tk.LEFT)
        self.search_var = tk.StringVar()
        search_entry = ttk.Entry(toolbar_frame, textvariable=self.search_var, width=20)
        search_entry.pack(side=tk.LEFT, padx=(5, 10))
        search_entry.bind("<KeyRelease>", self.on_search)

        # 分类筛选
        ttk.Label(toolbar_frame, text="分类:").pack(side=tk.LEFT)
        self.category_var = tk.StringVar(value="全部")
        categories = ["全部"] + self.glossary_data.get("categories", [])
        category_combo = ttk.Combobox(
            toolbar_frame,
            textvariable=self.category_var,
            values=categories,
            state="readonly",
            width=10,
        )
        category_combo.pack(side=tk.LEFT, padx=(5, 10))
        category_combo.bind("<<ComboboxSelected>>", self.on_category_change)

        # 导入导出按钮
        ttk.Button(toolbar_frame, text="导入", command=self.import_terms).pack(
            side=tk.RIGHT, padx=(5, 0)
        )
        ttk.Button(toolbar_frame, text="导出", command=self.export_terms).pack(side=tk.RIGHT)

    def create_term_list(self, parent):
        """创建术语列表"""
        list_frame = ttk.LabelFrame(parent, text="术语列表", padding=5)
        list_frame.pack(fill=tk.BOTH, expand=True)
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)

        # 创建Treeview
        columns = ("source", "target", "category", "target_language", "target_match_mode", "status")
        self.term_tree = ttk.Treeview(list_frame, columns=columns, show="headings", height=10)

        # 设置列标题
        self.term_tree.heading("source", text="原文术语")
        self.term_tree.heading("target", text="译文术语")
        self.term_tree.heading("category", text="分类")
        self.term_tree.heading("target_language", text="目标语言")
        self.term_tree.heading("target_match_mode", text="译法检查")
        self.term_tree.heading("status", text="状态")

        # 设置列宽
        self.term_tree.column("source", width=200)
        self.term_tree.column("target", width=200)
        self.term_tree.column("category", width=100)
        self.term_tree.column("target_language", width=95)
        self.term_tree.column("target_match_mode", width=95)
        self.term_tree.column("status", width=70)

        # 滚动条
        tree_scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.term_tree.yview)
        self.term_tree.configure(yscrollcommand=tree_scroll.set)

        horizontal_scroll = ttk.Scrollbar(
            list_frame, orient=tk.HORIZONTAL, command=self.term_tree.xview
        )
        self.term_tree.configure(xscrollcommand=horizontal_scroll.set)
        self.term_tree.grid(row=0, column=0, sticky=tk.NSEW)
        tree_scroll.grid(row=0, column=1, sticky=tk.NS)
        horizontal_scroll.grid(row=1, column=0, sticky=tk.EW)

        # 绑定选择事件
        self.term_tree.bind("<<TreeviewSelect>>", self.on_term_select)

    def create_edit_area(self, parent):
        """创建编辑区域"""
        edit_frame = ttk.LabelFrame(parent, text="术语编辑", padding=5)
        self.edit_frame = edit_frame
        edit_frame.pack(fill=tk.X, pady=(0, 8))

        # 原文术语
        ttk.Label(edit_frame, text="原文术语:").grid(
            row=0, column=0, sticky=tk.W, padx=(0, 10), pady=3
        )
        self.source_var = tk.StringVar()
        source_entry = ttk.Entry(edit_frame, textvariable=self.source_var, width=18)
        source_entry.grid(row=0, column=1, sticky=tk.EW, padx=(0, 20), pady=3)

        # 译文术语
        ttk.Label(edit_frame, text="译文术语:").grid(
            row=0, column=2, sticky=tk.W, padx=(0, 10), pady=3
        )
        self.target_var = tk.StringVar()
        target_entry = ttk.Entry(edit_frame, textvariable=self.target_var, width=18)
        target_entry.grid(row=0, column=3, sticky=tk.EW, pady=3)

        # 分类
        ttk.Label(edit_frame, text="分类:").grid(row=1, column=0, sticky=tk.W, padx=(0, 10), pady=3)
        self.edit_category_var = tk.StringVar(value="通用")
        category_combo = ttk.Combobox(
            edit_frame,
            textvariable=self.edit_category_var,
            values=self.glossary_data.get("categories", []),
            width=15,
        )
        category_combo.grid(row=1, column=1, sticky=tk.EW, padx=(0, 20), pady=3)
        ttk.Label(edit_frame, text="目标语言:").grid(row=1, column=2, sticky=tk.W, pady=3)
        self.target_language_var = tk.StringVar(value=self._default_language)
        ttk.Entry(
            edit_frame,
            textvariable=self.target_language_var,
            width=18,
            state="readonly" if self._settings_builder is not None else "normal",
        ).grid(row=1, column=3, sticky=tk.EW, pady=3)
        ttk.Label(edit_frame, text="译法检查:").grid(row=2, column=0, sticky=tk.W, pady=3)
        self.target_mode_var = tk.StringVar(value="自动")
        ttk.Combobox(
            edit_frame,
            textvariable=self.target_mode_var,
            values=list(_MODE_LABELS),
            state="readonly",
            width=15,
        ).grid(row=2, column=1, sticky=tk.EW, padx=(0, 20), pady=3)
        ttk.Label(edit_frame, text="允许译法（用 | 分隔）:").grid(
            row=3, column=0, sticky=tk.W, pady=3
        )
        self.target_variants_var = tk.StringVar()
        ttk.Entry(edit_frame, textvariable=self.target_variants_var).grid(
            row=3, column=1, columnspan=3, sticky=tk.EW, pady=3
        )
        ttk.Label(edit_frame, text="确认状态:").grid(row=4, column=0, sticky=tk.W, pady=3)
        self.rule_status_var = tk.StringVar(value="已确认")
        self.rule_status_combo = ttk.Combobox(
            edit_frame,
            textvariable=self.rule_status_var,
            values=list(_STATUS_LABELS.values()),
            state="readonly",
            width=15,
        )
        self.rule_status_combo.grid(row=4, column=1, sticky=tk.EW, padx=(0, 20), pady=3)
        # 全局词表没有待确认状态：仅本书作用域允许选择。
        if self.book_store is None:
            self.rule_status_combo.configure(state=tk.DISABLED)
        ttk.Label(
            edit_frame, text="目标语言可填名称或代码，如俄语 / ru。词形近似仅供人工复核。"
        ).grid(row=5, column=0, columnspan=4, sticky=tk.W, pady=(0, 5))
        edit_frame.columnconfigure(1, weight=1)
        edit_frame.columnconfigure(3, weight=1)

        # 操作按钮
        button_frame = ttk.Frame(edit_frame)
        button_frame.grid(row=2, column=2, columnspan=2, pady=3)

        ttk.Button(button_frame, text="添加", command=self.add_term).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(button_frame, text="更新", command=self.update_term).pack(
            side=tk.LEFT, padx=(0, 5)
        )
        ttk.Button(button_frame, text="删除", command=self.delete_term).pack(side=tk.LEFT)

    def create_buttons(self, parent):
        """创建底部按钮"""
        button_frame = ttk.Frame(parent)
        self.footer_buttons = button_frame
        button_frame.pack(fill=tk.X)

        ttk.Button(button_frame, text="保存", command=self.save_glossary).pack(
            side=tk.RIGHT, padx=(5, 0)
        )
        # P1-7：关闭按钮走 _on_close，检查 dirty 后再决定是否关闭
        ttk.Button(button_frame, text="关闭", command=self._on_close).pack(side=tk.RIGHT)
        if self.book_store is not None:
            # S1-8/S3-4：本书恢复/导入/继承补修入口与主窗口工具菜单同一用例。
            ttk.Button(button_frame, text="本书操作…", command=self.open_book_actions).pack(
                side=tk.LEFT
            )
            self.book_status_label = ttk.Label(
                button_frame, text=self._book_status_text(), foreground=COLORS["muted"]
            )
            self.book_status_label.pack(side=tk.LEFT, padx=(8, 0))

    def _create_automatic_controls(self, parent) -> None:
        self.automatic_status_card = GlossaryStatusCard(parent)
        self.automatic_status_card.pack(fill=tk.X, pady=(0, 8))
        row = self.automatic_status_card.actions
        self.automatic_generate_button = ttk.Button(
            row,
            text="AI识别并填充",
            command=self.start_automatic_terms,
        )
        self.automatic_generate_button.pack(side=tk.LEFT, padx=(0, 8))
        self.automatic_stop_button = ttk.Button(
            row,
            text="停止识别",
            command=self.stop_automatic_terms,
            state=tk.DISABLED,
        )
        self.automatic_stop_button.pack(side=tk.LEFT)
        self.automatic_status = tk.StringVar(
            value=f"原文：AI识别本书主要语言 → 译文：{self._current_target_language()}（按设置）"
        )
        self.automatic_status.trace_add(
            "write",
            lambda *_args: self.automatic_status_card.message_label.configure(
                text=self.automatic_status.get()
            ),
        )
        self.automatic_status_card.set_state(self.automatic_status.get(), "idle")

    def _set_automatic_status(self, message: str, phase: str) -> None:
        self.automatic_status.set(message)
        card = getattr(self, "automatic_status_card", None)
        if card is not None:
            card.set_state(message, phase)

    def maybe_generate_automatic_terms(self) -> None:
        """An enabled, empty book table fills on opening; existing tables stay intact."""
        if self.automatic_maybe_start is not None:
            self.automatic_maybe_start()
            return
        if self.book_store is None:
            return
        document = self._ensure_book_document()
        if document is None or not document.consistency.enabled:
            return
        language = self._current_target_language()
        if any(
            rule.target_language == language
            for entity in document.entities
            for rule in entity.rules
        ):
            return
        self.start_automatic_terms()

    def start_automatic_terms(self) -> None:
        if self.automatic_start is not None:
            self.automatic_start()
            return
        if self._automatic_thread is not None or self.book_store is None:
            return
        if not self.feature_availability.allows_manual_learning:
            self._set_automatic_status("当前发行版本未开放 AI 自动术语填充。", "error")
            return
        if not self._in_book_scope:
            self._set_automatic_status(
                "请切换到「本书」作用域，自动识别结果按书籍保存。", "waiting"
            )
            return
        try:
            context = self._read_scan_context()
            if not any(line.strip() for line in context.source_lines):
                raise ValueError("请先导入含原文的书籍")
            language = self._current_target_language()
            provider = self.automatic_request_provider
            # Do not initialise a translation engine merely by opening an empty UI.
            if not self.config_manager.is_api_configured():
                raise ValueError("请先在设置中配置 API 和目标语言，再点击「AI识别并填充」。")
            request = provider() if callable(provider) else None
            if request is None:
                raise ValueError("当前 API 不支持术语识别，请检查设置")
            guard = self.book_write_guard
            if callable(guard):
                guard()
            inherited = tuple(
                (rule.source, rule.target)
                for rule in self.config_manager.get_glossary_rules(language)
            )
            existing = inherited + tuple(
                (rule["source"], rule["target"])
                for rule in self._book_rules_flat()
                if rule["target_language"] == language
            )
        except Exception as exc:  # noqa: BLE001 - visible, retryable failure
            self._set_automatic_status(str(exc), "error")
            return
        self._automatic_cancel.clear()
        self.automatic_generate_button.configure(state=tk.DISABLED)
        self.scope_combo.configure(state=tk.DISABLED)
        self.automatic_stop_button.configure(state=tk.NORMAL)
        self._set_automatic_status("正在识别本书主要语言；AI 请求会使用已配置的 API。", "running")

        events = self._automatic_events
        cancel = self._automatic_cancel

        def worker():
            from ..application.automatic_glossary import generate_glossary

            try:
                result = generate_glossary(
                    context.source_lines,
                    language,
                    request=request,
                    existing=existing,
                    cancel=cancel,
                    progress=lambda message: events.put(("progress", message)),
                )
                events.put(("done", (context.fingerprint, result)))
            except Exception as exc:  # noqa: BLE001
                events.put(("error", str(exc)))

        self._automatic_thread = threading.Thread(
            target=worker, name="automatic-glossary", daemon=True
        )
        self._automatic_thread.start()
        self._automatic_poll_id = self.window.after(50, self._poll_automatic_terms)

    def stop_automatic_terms(self) -> None:
        if self.automatic_stop is not None:
            self.automatic_stop()
        else:
            self._automatic_cancel.set()

    def _poll_automatic_terms(self) -> None:
        self._automatic_poll_id = None
        while True:
            try:
                kind, payload = self._automatic_events.get_nowait()
            except Empty:
                break
            if kind == "progress":
                self._set_automatic_status(payload, "running")
                continue
            self._automatic_thread = None
            self.automatic_generate_button.configure(state=tk.NORMAL)
            self.scope_combo.configure(state="readonly")
            self.automatic_stop_button.configure(state=tk.DISABLED)
            if kind == "error":
                self._set_automatic_status(
                    payload, "stopped" if self._automatic_cancel.is_set() else "error"
                )
            else:
                fingerprint, result = payload
                try:
                    self._finish_automatic_terms(fingerprint, result)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("自动术语表保存失败")
                    self._set_automatic_status(f"保存失败：{str(exc)[:180]}", "error")
        if self._automatic_thread is not None:
            self._automatic_poll_id = self.window.after(50, self._poll_automatic_terms)

    def _finish_automatic_terms(self, fingerprint, result) -> None:
        from ..application.automatic_glossary import merge_generated_glossary

        if self._automatic_cancel.is_set():
            self._set_automatic_status("已停止识别，术语表保持不变。", "stopped")
            return
        if self._current_target_language() != result.target_language:
            self._set_automatic_status("目标语言已变更，本次结果未写入；请重新识别。", "waiting")
            return
        if self._read_scan_context().fingerprint != fingerprint:
            self._set_automatic_status("书籍原文已变更，本次结果未写入；请重新识别。", "waiting")
            return
        if not self._apply_book_change(lambda doc: merge_generated_glossary(doc, result)):
            self._set_automatic_status("AI 识别完成，但保存失败；请检查提示后重试。", "error")
            return
        self.target_language_var.set(result.target_language)
        self.load_terms()
        self._set_automatic_status(
            f"原文 {result.source_language} → 译文 {result.target_language} · 已自动填充 {len(result.terms)} 条并保存",
            "ready",
        )

    def _book_status_text(self) -> str:
        store = self.book_store
        if store is None:
            return ""
        if store.unsupported_error:
            return "本书术语表由更新版本创建：只读；可导出旧版兼容副本。"
        if store.corrupt_error:
            return "本书术语表损坏：普通保存已阻止；可用“本书操作…”恢复备份或导入外部修改。"
        return ""

    def open_book_actions(self) -> None:
        """本书维护入口：继承补修、恢复备份、外部导入、兼容导出。"""
        menu = tk.Menu(self.window, tearoff=0)
        menu.add_command(
            label="按继承规则补修…", command=lambda: self._run_book_tool("inherited_repair")
        )
        menu.add_separator()
        menu.add_command(
            label="恢复新版备份…", command=lambda: self._run_book_tool("restore_backup")
        )
        menu.add_command(
            label="作为外部修改导入…", command=lambda: self._run_book_tool("import_external")
        )
        menu.add_command(
            label="导出旧版兼容副本…", command=lambda: self._run_book_tool("export_legacy")
        )
        try:
            x = self.window.winfo_pointerx()
            y = self.window.winfo_pointery()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _run_book_tool(self, action: str) -> None:
        provider = getattr(self, "book_tools_provider", None)
        if not callable(provider):
            messagebox.showinfo(
                "本书操作",
                "请从主窗口“工具”菜单执行该操作（当前窗口未接入本书工具）。",
                parent=self.window,
            )
            return
        provider(action)

    # ── 本书候选页（实体术语方案 §11，迭代 2） ────────────

    def _setup_candidate_tab(self, frame) -> None:
        """Build the book-candidates tab: scan toolbar, list, context pane."""
        self._candidate_store = (
            CandidateStore(self.book_store.path.parent) if self.book_store else None
        )
        toolbar = ttk.Frame(frame)
        toolbar.pack(fill=tk.X, pady=(8, 4))
        self.scan_button = ttk.Button(toolbar, text="扫描候选", command=self.start_candidate_scan)
        self.scan_button.pack(side=tk.LEFT)
        self.cancel_scan_button = ttk.Button(
            toolbar, text="取消扫描", command=self.cancel_candidate_scan, state=tk.DISABLED
        )
        self.cancel_scan_button.pack(side=tk.LEFT, padx=(5, 10))
        self.resume_adoptions_button = ttk.Button(
            toolbar, text="继续待完成采用", command=self.resume_pending_adoptions, state=tk.DISABLED
        )
        self.resume_adoptions_button.pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(
            toolbar, text="归属旧建议语言…", command=self.assign_unscoped_candidate_suggestions
        ).pack(side=tk.LEFT, padx=(0, 10))
        self.candidate_status_label = ttk.Label(toolbar, text="")
        self.candidate_status_label.pack(side=tk.LEFT, padx=(0, 10))
        if self.book_context_provider is None:
            self.scan_button.configure(state=tk.DISABLED)
            self.candidate_status_label.config(text="当前会话没有可扫描的书籍内容。")

        list_frame = ttk.LabelFrame(frame, text="候选列表", padding=5)
        list_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 6))
        columns = (
            "source",
            "frequency",
            "category",
            "suggestion",
            "entity",
            "reading",
            "status",
            "signals",
        )
        self.candidate_tree = ttk.Treeview(list_frame, columns=columns, show="headings", height=12)
        self.candidate_tree.heading("source", text="原文")
        self.candidate_tree.heading("frequency", text="次数")
        self.candidate_tree.heading("category", text="类型")
        self.candidate_tree.column("category", width=70)
        self.candidate_tree.heading("suggestion", text="建议译法")
        self.candidate_tree.heading("entity", text="归属实体")
        self.candidate_tree.heading("reading", text="读音")
        self.candidate_tree.heading("status", text="状态")
        self.candidate_tree.heading("signals", text="信号")
        self.candidate_tree.column("source", width=160)
        self.candidate_tree.column("frequency", width=55, anchor=tk.E)
        self.candidate_tree.column("suggestion", width=120)
        self.candidate_tree.column("entity", width=110)
        self.candidate_tree.column("reading", width=90)
        self.candidate_tree.column("status", width=70)
        self.candidate_tree.column("signals", width=160)
        scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.candidate_tree.yview)
        self.candidate_tree.configure(yscrollcommand=scroll.set)
        self.candidate_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.candidate_tree.bind("<<TreeviewSelect>>", self.on_candidate_select)

        context_frame = ttk.LabelFrame(frame, text="上下文（最多 3 处）", padding=5)
        context_frame.pack(fill=tk.X, pady=(0, 6))
        self.candidate_context = tk.Text(context_frame, height=5, wrap=tk.WORD, state=tk.DISABLED)
        self.candidate_context.pack(fill=tk.BOTH, expand=True)

        action_frame = ttk.Frame(frame)
        action_frame.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(action_frame, text="确认译法:").pack(side=tk.LEFT)
        self.candidate_target_var = tk.StringVar()
        ttk.Entry(action_frame, textvariable=self.candidate_target_var, width=24).pack(
            side=tk.LEFT, padx=(5, 10)
        )
        ttk.Button(action_frame, text="确认选中", command=self.confirm_selected_candidates).pack(
            side=tk.LEFT, padx=(0, 5)
        )
        ttk.Button(action_frame, text="保存草稿", command=self.save_candidate_draft).pack(
            side=tk.LEFT, padx=(0, 5)
        )
        ttk.Button(action_frame, text="忽略选中", command=self.ignore_selected_candidates).pack(
            side=tk.LEFT, padx=(0, 5)
        )
        ttk.Button(action_frame, text="恢复待定", command=self.restore_selected_candidates).pack(
            side=tk.LEFT
        )
        ttk.Label(
            action_frame,
            text="多选按各条建议确认；规则对后续批次生效。",
            foreground="#666666",
        ).pack(side=tk.LEFT, padx=(10, 0))

        # 实体术语方案 §7/§13：AI 分析独立按钮，默认关闭，可取消，发送前展示
        # 候选数与 token 估算（§11）。
        ai_frame = ttk.Frame(frame)
        ai_frame.pack(fill=tk.X, pady=(0, 6))
        self.ai_enabled_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            ai_frame,
            text="启用候选 AI 分析（默认关闭，产生 API 调用费用）",
            variable=self.ai_enabled_var,
            command=self._on_ai_toggle,
        ).pack(side=tk.LEFT)
        self.analyze_button = ttk.Button(
            ai_frame, text="分析候选译名", command=self.start_ai_analysis, state=tk.DISABLED
        )
        self.analyze_button.pack(side=tk.LEFT, padx=(10, 5))
        self.cancel_ai_button = ttk.Button(
            ai_frame, text="取消分析", command=self.cancel_ai_analysis, state=tk.DISABLED
        )
        self.cancel_ai_button.pack(side=tk.LEFT)
        self.ai_status_label = ttk.Label(ai_frame, text="", foreground="#666666")
        self.ai_status_label.pack(side=tk.LEFT, padx=(10, 0))

    def _on_ai_toggle(self) -> None:
        if self.ai_enabled_var.get():
            provider = self.ai_request_provider() if self.ai_request_provider else None
            if provider is None:
                self.ai_enabled_var.set(False)
                messagebox.showwarning(
                    "无法启用", "API 尚未配置或当前没有可用模型连接。", parent=self.window
                )
                return
            self._refresh_ai_analysis_controls()
        else:
            self.analyze_button.configure(state=tk.DISABLED)

    def _refresh_ai_analysis_controls(self) -> None:
        button = getattr(self, "analyze_button", None)
        if button is None:
            return
        enabled = getattr(self, "ai_enabled_var", None)
        available = (
            enabled is not None
            and enabled.get()
            and getattr(self, "_candidate_scan_thread", None) is None
            and getattr(self, "_ai_analysis_thread", None) is None
        )
        button.configure(state=tk.NORMAL if available else tk.DISABLED)

    def start_ai_analysis(self) -> None:
        """发送前展示估算并确认；按数量与 token 双限分批（§7/§11）。"""
        if (
            self._ai_analysis_thread is not None
            or getattr(self, "_candidate_scan_thread", None) is not None
        ):
            return
        document = self._candidate_document
        if document is None or not document.candidates:
            messagebox.showinfo("提示", "请先扫描候选。", parent=self.window)
            return
        provider = self.ai_request_provider() if self.ai_request_provider else None
        if provider is None:
            messagebox.showwarning("无法分析", "API 未配置。", parent=self.window)
            return
        language = self._current_target_language()
        suggestions_usable = self._suggestions_usable_for(language)
        pending = [
            candidate
            for candidate in document.candidates
            # 只分析当前语言的待确认候选：其他语言已确认过的词也要为当前
            # 语言生成建议，已有当前语言建议的候选不重发（§7.4）。
            if candidate.effective_status(language) == CANDIDATE_STATUS_PENDING
            and not (suggestions_usable and candidate.suggested_target)
        ]
        if not pending:
            messagebox.showinfo(
                "提示", "没有待分析候选（已有建议或人工状态的不重发）。", parent=self.window
            )
            return
        from ..application.candidate_ai_analysis import (
            AnalysisBudgetError,
            estimate_analysis_totals,
        )

        confirmed_entities = [
            {"id": entity.id, "label": entity.label}
            for entity in (self._book_document.entities if self._book_document else ())
        ]
        try:
            input_tokens, output_tokens = estimate_analysis_totals(
                pending, confirmed_entities, target_language=language
            )
        except AnalysisBudgetError as exc:
            messagebox.showwarning("候选分析超出预算", str(exc), parent=self.window)
            return
        cost_note = self._estimate_cost_note(input_tokens, output_tokens)
        confirmed = messagebox.askyesno(
            "AI 分析候选译名",
            f"将发送 {len(pending)} 条候选（不含已有建议或人工状态）。\n"
            f"预计输入 ≈ {input_tokens} token，输出 ≈ {output_tokens} token。\n"
            f"{cost_note}\n"
            "取消后不再派发新批次；在途请求可能已计费。是否继续？",
            parent=self.window,
        )
        if not confirmed:
            return
        self._ai_estimate = (input_tokens, output_tokens)
        self._ai_generation += 1
        generation = self._ai_generation
        self._ai_thread_generation = generation
        self._ai_cancel.clear()
        self.analyze_button.configure(state=tk.DISABLED)
        self.cancel_ai_button.configure(state=tk.NORMAL)
        self.ai_status_label.config(text="分析中…")

        def deliver_batch(batch) -> None:
            self._post_to_ui(lambda b=batch: self._on_ai_batch(generation, b, language))

        def worker():
            from ..application.candidate_ai_analysis import (
                AnalysisConfig,
                run_candidate_analysis,
            )

            result = run_candidate_analysis(
                pending,
                confirmed_entities,
                request_fn=provider,
                config=AnalysisConfig(),
                cancel_event=self._ai_cancel,
                on_batch_done=deliver_batch,
                target_language=language,
            )
            self._post_to_ui(lambda: self._on_ai_done(generation, result))

        def guarded():
            try:
                worker()
            except Exception as exc:  # noqa: BLE001
                logger.error("AI 分析失败: %s", exc)
                self._post_to_ui(lambda: self._on_ai_done(generation, None))

        self._ai_analysis_thread = threading.Thread(target=guarded, name="ai-analysis", daemon=True)
        self._ai_analysis_thread.start()

    def _estimate_cost_note(self, input_tokens: int, output_tokens: int) -> str:
        """§12：未配置单价只显示 token；配置了单价给出费用区间。"""
        api_config: dict[str, Any] = {}
        getter = getattr(self.config_manager, "get_api_config", None)
        if callable(getter):
            try:
                loaded = getter(load_secret=False)
                if isinstance(loaded, dict):
                    api_config = cast(dict[str, Any], loaded)
            except Exception:  # noqa: BLE001
                api_config = {}
        input_price = api_config.get("input_price_per_million")
        output_price = api_config.get("output_price_per_million")
        if any(
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
            or value < 0
            for value in (input_price, output_price)
        ):
            return "未配置单价，仅估算 token（实际用量以服务返回为准）。"
        input_cost = input_tokens / 1_000_000 * float(cast(float, input_price))
        output_cost = output_tokens / 1_000_000 * float(cast(float, output_price))
        low, high = input_cost * 0.7 + output_cost * 0.5, input_cost * 1.3 + output_cost * 1.5
        currency = str(api_config.get("price_currency", "配置币种")) or "配置币种"
        return (
            f"估计费用区间 {low:.4f}–{high:.4f} {currency}"
            "（输入按 ±30%、输出按 ±50% 粗估，不含重试；非计费承诺）。"
        )

    def _on_ai_batch(self, generation, batch, language: str = "") -> None:
        """迟到事件过滤：generation 不匹配直接丢弃（§11）。"""
        if generation != self._ai_generation:
            return
        from ..application.candidate_ai_analysis import apply_analysis_suggestions

        document = self._candidate_document
        if document is None:
            return
        if not language:
            language = self._current_target_language()

        expected_language = document.suggestion_language

        def apply(latest):
            if (
                latest.suggestion_language != expected_language
                and latest.suggestion_language != language
            ):
                raise ValueError("候选分析语言已变更，请重新分析")
            return apply_analysis_suggestions(latest, batch.suggestions, target_language=language)

        store = self._candidate_store
        try:
            document = (
                store.update_latest(document, apply) if store is not None else apply(document)
            )
        except (OSError, ValueError) as exc:
            logger.error("AI 建议保存失败: %s", exc)
            return
        self._candidate_document = document
        self._render_candidates(document)

    def _on_ai_done(self, generation, result) -> None:
        if generation != self._ai_generation:
            # A scan invalidates in-flight results but retains the thread handle
            # until its terminal callback, so a second analysis cannot overlap.
            if getattr(self, "_ai_thread_generation", None) == generation:
                self._ai_analysis_thread = None
                self._ai_thread_generation = None
                self.ai_status_label.config(text="原分析已取消；扫描结束后可重新分析。")
                self._refresh_ai_analysis_controls()
            return
        self._ai_analysis_thread = None
        self._ai_thread_generation = None
        self._refresh_ai_analysis_controls()
        self.cancel_ai_button.configure(state=tk.DISABLED)
        if result is None:
            self.ai_status_label.config(text="分析失败，详见日志。")
            return
        parts = [f"完成 {result.completed_batches}/{result.total_batches} 批"]
        if result.failed_batches:
            parts.append(f"失败 {len(result.failed_batches)} 批（其余已保留）")
        if result.usage:
            parts.append(f"用量 {result.usage}")
        else:
            estimate = getattr(self, "_ai_estimate", None)
            if estimate is not None:
                parts.append(
                    f"服务未返回 usage；发送前全选估算：输入 ≈ {estimate[0]}、输出 ≈ {estimate[1]} token（非实测，未计重试）"
                )
            else:
                parts.append("服务未返回 usage；估算不可用")
        if result.cancelled:
            parts.append("已取消（在途请求可能已计费）")
        self.ai_status_label.config(text="；".join(parts))

    def cancel_ai_analysis(self) -> None:
        self._ai_cancel.set()

    def _candidate_store_directory(self) -> Path | None:
        if self.book_store is None:
            return None
        return self.book_store.path.parent

    def _current_target_language(self) -> str:
        """实时读取配置的目标语言；窗口存活期间切换语言也能感知。

        候选建议、AI 分析与确认规则都必须绑定当前目标语言（建议按目标
        语言保存，跨语言的建议不得复用）。配置不可用时回退到打开窗口时
        的默认值。
        """
        getter = getattr(self, "config_manager", None)
        getter = getattr(getter, "get_app_config", None)
        if callable(getter):
            try:
                app = getter()
                if isinstance(app, dict):
                    normalized = normalize_target_language(str(app.get("target_language", "")))
                    if normalized:
                        return normalized
            except Exception:  # noqa: BLE001 - 配置读取失败按默认语言处理
                pass
        return self._default_language

    def _suggestions_usable_for(self, language: str) -> bool:
        """当前文档中的建议是否可用于 ``language``（按语言戳记判断）。"""
        document = self._candidate_document
        if document is None:
            return False
        return document.suggestions_match_language(language)

    def _post_to_ui(self, callback) -> None:
        """Worker 线程把回调投递到 Tk 主线程；解释器/窗口销毁后静默丢弃。

        generation 过滤在回调内部执行，这里只兜住生命周期竞态
        （审核发现 5 的防御性守卫）。
        """
        try:
            self.window.after(0, callback)
        except (tk.TclError, RuntimeError):
            logger.debug("窗口已关闭，丢弃迟到的后台回调")

    def start_candidate_scan(self) -> None:
        """后台扫描候选；窗口关闭后迟到事件被 generation 过滤（§11）。"""
        if self.book_context_provider is None or self._candidate_scan_thread is not None:
            return
        try:
            context = self._read_scan_context()
            source_lines = context.source_lines
            fingerprint = context.fingerprint
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("扫描失败", f"无法读取当前书籍内容：{exc}", parent=self.window)
            return
        if not source_lines:
            messagebox.showinfo("扫描候选", "当前文档没有可扫描的内容。", parent=self.window)
            return
        ai_cancel = getattr(self, "_ai_cancel", None)
        if ai_cancel is not None:
            ai_cancel.set()
        self._ai_generation = getattr(self, "_ai_generation", 0) + 1
        if getattr(self, "_ai_analysis_thread", None) is not None:
            self.cancel_ai_button.configure(state=tk.DISABLED)
            self.ai_status_label.config(text="候选扫描已取消原分析，等待在途请求结束。")
        self._candidate_generation += 1
        generation = self._candidate_generation
        language = self._current_target_language()
        translated_lines = context.evidence_lines(language)
        self._candidate_cancel.clear()
        analyze_button = getattr(self, "analyze_button", None)
        if analyze_button is not None:
            analyze_button.configure(state=tk.DISABLED)
        self.scan_button.configure(state=tk.DISABLED)
        self.cancel_scan_button.configure(state=tk.NORMAL)
        self.candidate_status_label.config(text="正在扫描候选…")

        def worker():
            from ..application.candidate_recall import recall_candidates

            document, occurrences = recall_candidates(
                source_lines,
                chapter_ids=context.chapter_ids or None,
                cancel_event=self._candidate_cancel,
            )
            if self._candidate_cancel.is_set():
                self._post_to_ui(lambda: self._on_candidate_scan_done(generation, None, []))
                return
            document = CandidateDocument(
                source_fingerprint=fingerprint,
                extractor_version=document.extractor_version,
                candidates=document.candidates,
                truncated_count=document.truncated_count,
                languages=document.languages,
            )
            # 统计译法建议（§7：本地对齐，不新增 AI 请求）；
            # 建议按当前目标语言戳记，跨语言不复用。
            from ..application.translation_evidence import (
                TranslationEvidenceAligner,
                apply_evidence_suggestions,
            )

            summary = TranslationEvidenceAligner(source_lines, translated_lines).summarize(
                document.candidates
            )
            document = apply_evidence_suggestions(document, summary, target_language=language)
            self._post_to_ui(
                lambda: self._on_candidate_scan_done(generation, document, occurrences)
            )

        def worker_guard():
            try:
                worker()
            except Exception as exc:  # noqa: BLE001
                logger.error("候选扫描失败: %s", exc)
                self._post_to_ui(lambda: self._on_candidate_scan_done(generation, None, []))

        self._candidate_scan_thread = threading.Thread(
            target=worker_guard, name="candidate-scan", daemon=True
        )
        self._candidate_scan_thread.start()

    def cancel_candidate_scan(self) -> None:
        self._candidate_cancel.set()

    def _read_scan_context(self) -> CandidateScanContext:
        provider = self.book_context_provider
        if provider is None:
            return CandidateScanContext((), (), "")
        context = provider()
        if isinstance(context, CandidateScanContext):
            return context
        source, target, fingerprint = context
        return CandidateScanContext(tuple(source), tuple(target), fingerprint)

    def _on_candidate_scan_done(self, generation, document, occurrences) -> None:
        """迟到事件过滤：generation 不匹配或窗口已销毁时丢弃（§11）。"""
        if generation != self._candidate_generation:
            return
        self._candidate_scan_thread = None
        self.scan_button.configure(state=tk.NORMAL)
        self.cancel_scan_button.configure(state=tk.DISABLED)
        self._refresh_ai_analysis_controls()
        cancel = getattr(self, "_candidate_cancel", None)
        if cancel is not None and cancel.is_set():
            self.candidate_status_label.config(text="扫描已取消，原候选与出现位置保持不变。")
            return
        if document is None:
            self.candidate_status_label.config(text="扫描失败，详见日志。")
            return
        store = self._candidate_store
        if store is not None:
            try:
                scanned = document
                old_document = store.load()
                if store.corrupt_error:
                    import hashlib

                    digest = hashlib.sha256(store.candidates_path.read_bytes()).hexdigest()
                    if not messagebox.askyesno(
                        "重建损坏候选",
                        "候选文件已损坏。重建将保留原文件备份，并使用本次扫描结果；无法读取的人工状态不会自动恢复。是否确认重建？",
                        parent=self.window,
                    ):
                        return
                    store.rebuild_corrupt(document, expected_digest=digest)
                else:
                    document = store.load_preserving_human_state(document)
            except Exception as exc:  # noqa: BLE001
                logger.error("候选结果保存失败: %s", exc)
                self.candidate_status_label.config(text="候选保存失败，保留原列表；详见日志。")
                return
            try:
                store.write_scan_occurrences(scanned, document, occurrences, previous=old_document)
            except Exception as exc:  # noqa: BLE001
                logger.error("候选已保存，但出现位置索引保存失败: %s", exc)
                self._candidate_document = document
                self.candidate_status_label.config(
                    text="候选已保存，但出现位置索引保存失败；请重新扫描。"
                )
                self._render_candidates(document)
                return
        self._candidate_document = document
        note = f"扫描完成：{len(document.candidates)} 条候选。"
        if store is not None and store.corrupt_error:
            note += " 原候选文件损坏，已另存恢复备份。"
        if document.truncated_count:
            note += f" 已按频次截断 {document.truncated_count} 条（提高上限可在设置调整）。"
        stale = getattr(self, "_candidate_stale_note", "")
        self.candidate_status_label.config(text=note + stale)
        self._render_candidates(document)

    def _render_candidates(self, document) -> None:
        for item in self.candidate_tree.get_children():
            self.candidate_tree.delete(item)
        status_labels = {
            CANDIDATE_STATUS_PENDING: "待确认",
            CANDIDATE_STATUS_CONFIRMED: "已确认",
            CANDIDATE_STATUS_IGNORED: "已忽略",
        }
        language = self._current_target_language()
        # 建议只随其所属目标语言展示；其他语言的建议不复用（问题 2）。
        suggestions_usable = document.suggestions_match_language(language)
        for candidate in document.candidates:
            candidate = candidate.project_for(language)
            self.candidate_tree.insert(
                "",
                tk.END,
                iid=candidate.id,
                values=(
                    candidate.source,
                    candidate.frequency,
                    (
                        {
                            "person": "人物",
                            "place": "地点",
                            "organization": "组织",
                            "term": "术语",
                            "other": "其他",
                        }.get(candidate.category_hint, "未知")
                        if suggestions_usable
                        else "未知"
                    ),
                    candidate.suggested_target if suggestions_usable else "",
                    self._entity_suggestion_label(candidate) if suggestions_usable else "",
                    candidate.suggested_reading if suggestions_usable else "",
                    "原文已变化，待重新关联"
                    if candidate.needs_reassociation
                    else "采用待继续"
                    if candidate.state_for(language).adoption_intent
                    else "旧建议语言未确认"
                    if candidate.legacy_unscoped_suggestion is not None
                    else status_labels.get(candidate.effective_status(language), candidate.status),
                    "、".join(candidate.signals),
                ),
            )

    def _entity_suggestion_label(self, candidate) -> str:
        """归属建议的展示文本：实体名称、``新实体`` 或空。"""
        if not candidate.suggested_entity_id:
            return ""
        if candidate.suggested_entity_id == NEW_ENTITY_MARKER:
            return "新实体"
        document = self._book_document
        entity = document.find_entity(candidate.suggested_entity_id) if document else None
        return entity.label if entity else candidate.suggested_entity_id

    def load_candidates(self) -> None:
        """Load any stored candidates at window open (staleness noted)."""
        store = self._candidate_store
        if store is None:
            return
        document = store.load()
        if document is None:
            if store.corrupt_error:
                self.candidate_status_label.config(
                    text=f"候选文件损坏，已保留原文件：{store.corrupt_error}"
                )
            return
        self._candidate_document = document
        fingerprint = ""
        if self.book_context_provider is not None:
            try:
                fingerprint = self._read_scan_context().fingerprint
            except Exception:  # noqa: BLE001
                fingerprint = ""
        # Switch the display projection while retaining every language channel.
        language = self._current_target_language()
        stamped_language = document.suggestion_language
        language_note = ""
        document = document.project_suggestions_for(language)
        self._candidate_document = document
        if stamped_language and stamped_language != language:
            language_note = f" 已显示当前语言（{language}）的建议。"
        note = f"已有 {len(document.candidates)} 条候选。" + language_note
        waiting = sum(
            bool(candidate.state_for(language).adoption_intent) for candidate in document.candidates
        )
        if waiting:
            note += f" {waiting} 条采用待继续；可选择候选后点击“继续待完成采用”。"
        button = getattr(self, "resume_adoptions_button", None)
        if button is not None:
            button.configure(state=tk.NORMAL if waiting else tk.DISABLED)
        if store.staleness(document, fingerprint) in {"stale", "missing"}:
            note += " 原文已变化，候选信息可能过期，建议重新扫描。"
            self._candidate_stale_note = "（候选已过期）"
        else:
            self._candidate_stale_note = ""
        self.candidate_status_label.config(text=note + self._candidate_stale_note)
        self._render_candidates(document)

    def resume_pending_adoptions(self) -> None:
        """Retry durable intents with their original operation IDs and current drafts."""
        if not self._candidate_adoption_available():
            return
        store = self._candidate_store
        document = store.load() if store else None
        if document is None:
            return
        language = self._current_target_language()
        selected_ids = set(self._selected_candidate_ids())
        selected = [
            item
            for item in document.candidates
            if item.state_for(language).adoption_intent
            and (not selected_ids or item.id in selected_ids)
        ]
        if not selected:
            messagebox.showinfo(
                "继续候选采用", "所选候选没有待继续的采用操作。", parent=self.window
            )
            return
        targets = {
            item.id: item.effective_target_for(language)
            if document.suggestions_match_language(language)
            else item.draft_for(language)
            for item in selected
        }
        if any(not target for target in targets.values()):
            messagebox.showwarning(
                "继续候选采用", "采用草稿缺失，请先填写目标译法并重新确认。", parent=self.window
            )
            return
        from ..application.candidate_confirmation import adoption_input

        for item in selected:
            state = item.state_for(language)
            intent = state.adoption_intent
            if intent and not adoption_input(state, str(targets[item.id]).strip()).matches(
                intent.get("input_channel"),
                intent.get("input_revision"),
                intent.get("value_digest"),
            ):
                messagebox.showwarning(
                    "采用输入已变化", "待继续操作的译法已变化，请重新确认采用。", parent=self.window
                )
                return
        try:
            self._adopt_candidates_with_receipts(
                selected,
                targets,
                language,
                document.suggestions_match_language(language),
                self._book_runtime(),
            )
        except (OSError, ValueError, RuntimeError) as exc:
            messagebox.showwarning("候选采用待继续", str(exc), parent=self.window)
        finally:
            self.load_candidates()

    def _candidate_adoption_available(self) -> bool:
        from ..application.feature_availability import get_default_feature_availability

        availability = getattr(self, "feature_availability", get_default_feature_availability())
        if availability.allows_manual_learning:
            return True
        messagebox.showinfo(
            "候选采用",
            availability.preview_notice or "当前发行版本尚未开放候选采用。",
            parent=self.window,
        )
        return False

    def assign_unscoped_candidate_suggestions(self) -> None:
        document, store = self._candidate_document, self._candidate_store
        if document is None or store is None:
            return
        selected = set(self._selected_candidate_ids())
        ids = {
            c.id
            for c in document.candidates
            if c.id in selected and c.legacy_unscoped_suggestion is not None
        }
        if not ids:
            messagebox.showinfo("归属旧建议语言", "请选中语言未确认的旧建议。", parent=self.window)
            return
        language = simpledialog.askstring(
            "归属旧建议语言",
            "明确填写这些旧建议的目标语言代码（例如 en、zh-hans）；不会自动采用。",
            parent=self.window,
        )
        if not language or not language.strip():
            return
        language = normalize_target_language(language)
        if not messagebox.askyesno(
            "归属旧建议语言",
            f"将 {len(ids)} 条旧建议归属到 {language}，保存为待确认草稿，是否继续？",
            parent=self.window,
        ):
            return
        from dataclasses import replace

        def assign(latest):
            if latest.document_revision != document.document_revision:
                raise ValueError("候选已变化，请刷新后重新归属")
            return replace(
                latest,
                candidates=tuple(
                    c.assign_legacy_suggestion(language) if c.id in ids else c
                    for c in latest.candidates
                ),
                document_revision=latest.document_revision + 1,
            )

        try:
            self._candidate_document = store.update_latest(document, assign)
            self.load_candidates()
        except (OSError, ValueError) as exc:
            messagebox.showwarning("归属未保存", str(exc), parent=self.window)

    def _selected_candidate_ids(self) -> list[str]:
        return list(self.candidate_tree.selection())

    def on_candidate_select(self, _event=None) -> None:
        ids = self._selected_candidate_ids()
        document = self._candidate_document
        if not ids or document is None:
            return
        candidate = document.find_by_nfc(
            str(self.candidate_tree.item(ids[0], "values")[0])
        ) or next((c for c in document.candidates if c.id == ids[0]), None)
        if candidate is None:
            return
        # 建议属于其他目标语言时不预填，避免被确认为当前语言的规则。
        candidate = candidate.project_for(self._current_target_language())
        usable = self._suggestions_usable_for(self._current_target_language())
        language = self._current_target_language()
        draft = candidate.draft_for(language)
        if usable:
            self.candidate_target_var.set(
                draft if draft is not None else candidate.effective_target_for(language)
            )
        else:
            self.candidate_target_var.set("")
        self.candidate_context.configure(state=tk.NORMAL)
        self.candidate_context.delete("1.0", tk.END)
        if candidate.needs_reassociation:
            self.candidate_context.insert(
                tk.END, "原文已变化，待重新关联；草稿及采用凭证已保留。\n"
            )
        if candidate.legacy_unscoped_suggestion is not None:
            self.candidate_context.insert(
                tk.END,
                f"旧建议（语言未确认）：{candidate.legacy_unscoped_suggestion}\n"
                "请使用“归属旧建议语言…”明确指定语言，再确认采用。\n",
            )
        for index, snippet in enumerate(candidate.snippets):
            evidence_id = (
                candidate.evidence_ids[index] if index < len(candidate.evidence_ids) else ""
            )
            self.candidate_context.insert(
                tk.END, (f"[{evidence_id}] " if evidence_id else "") + snippet + "\n"
            )
        if usable and candidate.suggested_evidence_ids:
            self.candidate_context.insert(
                tk.END, "AI 引用证据：" + "、".join(candidate.suggested_evidence_ids) + "\n"
            )
        self.candidate_context.configure(state=tk.DISABLED)

    def save_candidate_draft(self) -> bool:
        """Persist a draft without adopting a rule or authorising propagation."""
        from dataclasses import replace

        ids = self._selected_candidate_ids()
        document, store = self._candidate_document, self._candidate_store
        if len(ids) != 1 or document is None or store is None:
            messagebox.showinfo("保存草稿", "请选择一个候选。", parent=self.window)
            return False
        language = self._current_target_language()
        candidate = next(c for c in document.candidates if c.id == ids[0])
        revision = candidate.state_for(language).draft_revision
        value = self.candidate_target_var.get()

        def update(latest):
            current = next(c for c in latest.candidates if c.id == candidate.id)
            if current.state_for(language).draft_revision != revision:
                raise ValueError("候选草稿已变化，请刷新后重试")
            return replace(
                latest,
                candidates=tuple(
                    c.with_draft(language, value, origin="user") if c.id == candidate.id else c
                    for c in latest.candidates
                ),
                document_revision=latest.document_revision + 1,
            )

        try:
            self._candidate_document = store.update_latest(document, update)
        except (OSError, ValueError) as exc:
            messagebox.showwarning("草稿未保存", str(exc), parent=self.window)
            return False
        return True

    def _apply_candidate_status(self, status: str) -> None:
        """批量确认/忽略候选；确认时写入本书规则（§11）。"""
        if status == CANDIDATE_STATUS_CONFIRMED and not self._candidate_adoption_available():
            return
        ids = self._selected_candidate_ids()
        document = self._candidate_document
        if not ids or document is None:
            messagebox.showinfo("提示", "请先选择候选。", parent=self.window)
            return
        # 规则与确认状态都绑定当前目标语言；其他语言的建议不复用（问题 2）。
        language = self._current_target_language()
        suggestions_usable = self._suggestions_usable_for(language)
        if status == CANDIDATE_STATUS_CONFIRMED:
            selected = [candidate for candidate in document.candidates if candidate.id in ids]
            edited_value = self.candidate_target_var.get().strip()
            targets = {
                candidate.id: (
                    edited_value
                    if len(ids) == 1
                    else candidate.effective_target_for(language).strip()
                    if suggestions_usable
                    else ""
                )
                for candidate in selected
            }
            if not selected or any(not target for target in targets.values()):
                messagebox.showwarning(
                    "缺少译法",
                    "确认候选前请填写或选择建议译法。多选时按各条建议确认；"
                    "缺少建议或建议属于其他目标语言的候选请单独填写。",
                    parent=self.window,
                )
                return
            book_store = self.book_store
            if book_store is None:
                return
            # S3-3：单条编辑值先作为人工草稿持久化，采用成功后再标记已采用；
            # 关闭/重开不丢失，也不会被下一次 AI 建议覆盖。
            if (
                len(ids) == 1
                and self._candidate_store is not None
                and targets[selected[0].id]
                != (
                    selected[0].effective_target_for(language).strip()
                    if suggestions_usable
                    else (selected[0].draft_for(language) or "").strip()
                )
            ):
                from dataclasses import replace as _replace

                draft_value = targets[selected[0].id]

                def _persist_draft(doc):
                    observed = selected[0].state_for(language)
                    latest_candidate = next(
                        item for item in doc.candidates if item.id == selected[0].id
                    )
                    if latest_candidate.state_for(language) != observed:
                        raise ValueError("候选草稿已更新，请刷新后重新确认采用。")
                    candidates = tuple(
                        item.with_draft(language, draft_value, origin="user")
                        if item.id == selected[0].id
                        else item
                        for item in doc.candidates
                    )
                    if candidates == doc.candidates:
                        return doc
                    return _replace(
                        doc,
                        candidates=candidates,
                        document_revision=doc.document_revision + 1,
                    )

                try:
                    document = self._candidate_store.update_latest(document, _persist_draft)
                    self._candidate_document = document
                    selected = [
                        candidate for candidate in document.candidates if candidate.id in ids
                    ]
                except ValueError as exc:
                    messagebox.showwarning("草稿未保存", str(exc), parent=self.window)
                    return
            try:
                if self._candidate_store is not None:
                    self._candidate_store.checked_latest(document)
                runtime = self._book_runtime()
                if self._candidate_store is None or runtime is None:
                    raise ValueError("运行库或候选存储不可用，草稿已保留，采用未发布")
                self._adopt_candidates_with_receipts(
                    selected, targets, language, suggestions_usable, runtime
                )
                document = self._candidate_store.load() or document
                self._book_loaded = False
                self._book_document = book_store.load()
            except (ValueError, OSError, RuntimeError) as exc:
                if self._candidate_store is not None:
                    self.load_candidates()
                messagebox.showerror("确认失败", str(exc), parent=self.window)
                return
        updates = {candidate_id: status for candidate_id in ids}

        def apply(latest):
            return latest.with_candidate_statuses(
                updates,
                confirmed_language=language if status == CANDIDATE_STATUS_CONFIRMED else None,
            )

        store = self._candidate_store
        try:
            if status != CANDIDATE_STATUS_CONFIRMED:
                document = (
                    store.update_latest(document, apply) if store is not None else apply(document)
                )
        except (OSError, ValueError) as exc:
            messagebox.showerror("保存失败", f"候选状态保存失败：{exc}", parent=self.window)
            return
        self._candidate_document = document
        self._render_candidates(document)
        if status == CANDIDATE_STATUS_CONFIRMED:
            self._book_loaded = False  # 术语页下次进入时重新加载
            if self._scope.get() == "book":
                self.load_terms()

    def _book_runtime(self):
        """当前本书运行库（由主窗口注入）；不可用时采用入口保留草稿。"""
        provider = getattr(self, "book_runtime_provider", None)
        if not callable(provider):
            return None
        try:
            return provider()
        except Exception as exc:  # noqa: BLE001 - 读取失败由写入口阻止发布
            logger.warning("读取本书运行库失败: %s", exc)
            return None

    def _adopt_candidates_with_receipts(
        self, selected, targets, language, suggestions_usable, runtime
    ) -> None:
        """按 §7.3 逐条采用：intent → 规则+pending+回执 → 候选 receipt。"""
        if not self._candidate_adoption_available():
            return
        from ..application.book_state_mutation import find_alias_rule, with_pending_change
        from ..application.candidate_confirmation import adopt_candidate, adoption_input
        from ..domain.book_consistency import PendingSyncChange

        if self._candidate_store is None or self.book_store is None:
            raise ValueError("候选或本书词表存储不可用")
        guard = getattr(self, "book_write_guard", None)
        if callable(guard):
            guard()
        self._all_global_rules()  # Fail before preparing an adoption intent.
        pending_candidate_errors: list[str] = []
        for candidate in selected:
            candidate = candidate.project_for(language)
            entity_id = (
                self._resolve_entity_binding(candidate, ask=len(selected) == 1)
                if suggestions_usable
                else ""
            )
            if entity_id is None:
                raise ValueError("已取消候选归属确认")
            declined_binding = bool(candidate.suggested_entity_id) and not entity_id
            reading = (
                candidate.suggested_reading if suggestions_usable and not declined_binding else ""
            )
            target = targets[candidate.id].strip()
            category = self._candidate_category(candidate)

            def transform(
                document,
                candidate=candidate,
                entity_id=entity_id,
                reading=reading,
                target=target,
                category=category,
            ):
                from ..application.term_rule_changes import prepare_rule_transition, rule_catalog
                from ..domain.glossary import select_glossary_rules

                inherited = next(
                    (
                        item
                        for item in select_glossary_rules(
                            rule_catalog(self._all_global_rules(), document), language
                        )
                        if item.source == candidate.source
                    ),
                    None,
                )
                rule = BookAliasRule(
                    source=candidate.source,
                    target=target,
                    target_language=language,
                    status=RULE_STATUS_CONFIRMED,
                    origin="candidate_adoption",
                    target_match_mode=inherited.target_match_mode
                    if inherited
                    else TargetMatchMode.AUTO,
                    target_variants=tuple(
                        value
                        for value in inherited.target_variants
                        if value not in (target, inherited.target)
                    )
                    if inherited
                    else (),
                    retired_targets=(inherited.target,)
                    if inherited and inherited.target != target
                    else (),
                )
                updated = self._upsert_book_rule(
                    rule,
                    category,
                    document=document,
                    entity_id=entity_id,
                    reading_evidence=(reading,) if reading else (),
                )
                if updated.consistency.enabled:
                    found = find_alias_rule(document.entities, candidate.source, language)
                    retired = (
                        (found[1].target,)
                        if found is not None and found[1].target != target
                        else ()
                    )
                    updated = with_pending_change(
                        updated,
                        PendingSyncChange(
                            rule_key=f"{candidate.source}\x1f{language}",
                            language=language,
                            retired_targets=retired,
                            status="pending",
                        ),
                    )
                provider = cast(
                    Callable[[], Sequence[PlanRow]] | None,
                    getattr(self, "book_rule_rows_provider", None),
                )
                return prepare_rule_transition(
                    document,
                    updated,
                    global_rules=self._all_global_rules(),
                    runtime=runtime,
                    rows=tuple(provider()) if callable(provider) else (),
                    adopted_keys=(rule.key,),
                )

            current = self._candidate_store.load()
            if current is None:
                raise ValueError("候选文件不可读")
            result = adopt_candidate(
                candidates=self._candidate_store,
                expected=current,
                books=self.book_store,
                runtime=runtime,
                candidate_id=candidate.id,
                language=language,
                source=candidate.source,
                target=target,
                expected_input=adoption_input(candidate.state_for(language), target),
                previous_snapshot_digest=getattr(runtime, "latest_committed_digest", lambda: "")(),
                rule_transform=transform,
            )
            if not result.rule_committed:
                raise ValueError(result.reason or "候选规则未提交")
            if not result.candidate_updated:
                pending_candidate_errors.append(f"{candidate.source}: {result.reason}")
        callback = getattr(self, "book_rules_changed", None)
        if callable(callback):
            callback()
        if pending_candidate_errors:
            messagebox.showwarning(
                "采用已提交，候选待恢复",
                "规则已采用；以下候选状态待恢复（重开或重新采用会按操作 ID 补齐）：\n"
                + "\n".join(pending_candidate_errors),
                parent=self.window,
            )

    def _candidate_category(self, candidate) -> str:
        """AI 类别建议映射为实体分类；越界/缺失回退 other。"""
        hint = candidate.category_hint.strip()
        return hint if hint in ENTITY_CATEGORIES else "other"

    def _resolve_entity_binding(self, candidate, *, ask: bool) -> str | None:
        """Resolve the entity binding used when confirming one candidate.

        Returns an entity id, ``NEW_ENTITY_MARKER`` (create a new entity),
        ``""`` (legacy grouping by source label), or ``None`` when the user
        cancelled.  AI 的实体归属建议在确认时交给用户选择（问题 4）；多选
        沿用"各条建议"策略，不再逐条弹窗。
        """
        suggested = candidate.suggested_entity_id
        if not suggested:
            return ""
        document = self._book_document
        if suggested == NEW_ENTITY_MARKER:
            label = ""
        else:
            entity = document.find_entity(suggested) if document else None
            if entity is None:
                return ""  # 建议引用的实体已不存在：退回按原文归并
            label = entity.label or suggested
        if not ask:
            return suggested
        reading = f"，读音 {candidate.suggested_reading}" if candidate.suggested_reading else ""
        if suggested == NEW_ENTITY_MARKER:
            detail = (
                f"AI 建议将「{candidate.source}」确认为新实体"
                f"（类别 {self._candidate_category(candidate)}{reading}）。\n\n"
                "是=新建实体绑定，否=按原文自动归并，取消=不确认。"
            )
        else:
            detail = (
                f"AI 建议将「{candidate.source}」归属到已有实体「{label}」{reading}。\n\n"
                "是=按建议归属，否=按原文自动归并，取消=不确认。"
            )
        choice = messagebox.askyesnocancel("实体归属", detail, parent=self.window)
        if choice is None:
            return None
        return suggested if choice else ""

    def confirm_selected_candidates(self) -> None:
        self._apply_candidate_status(CANDIDATE_STATUS_CONFIRMED)

    def ignore_selected_candidates(self) -> None:
        self._apply_candidate_status(CANDIDATE_STATUS_IGNORED)

    def restore_selected_candidates(self) -> None:
        self._apply_candidate_status(CANDIDATE_STATUS_PENDING)

    # ── 作用域支持（实体术语方案 §11） ──────────────────

    @property
    def _in_book_scope(self) -> bool:
        # getattr 回退兼容最小构造的测试替身（__new__ 绕过 __init__）。
        scope = getattr(self, "_scope", None)
        store = getattr(self, "book_store", None)
        return scope is not None and scope.get() == "book" and store is not None

    def _ensure_book_document(self) -> BookGlossaryDocument | None:
        """Lazy-load the book glossary document for the work copy."""
        if self.book_store is None:
            return None
        if not self._book_loaded:
            self._book_loaded = True
            self._book_document = self.book_store.load()
            if self._book_document is None and self.book_store.corrupt_error:
                self._offer_corrupt_book_recovery()
        return self._book_document

    def _offer_corrupt_book_recovery(self) -> None:
        """损坏后的显式恢复入口：隔离损坏文件并从上一有效备份恢复。

        普通保存已被存储层阻止（避免空工作副本覆盖备份）；这里提供唯一
        允许替换损坏文件的路径，且必须经过用户确认。
        """
        store = self.book_store
        if store is None or not store.corrupt_error:
            return
        if not messagebox.askyesno(
            "本书术语表损坏",
            f"原文件已保留，普通保存已被阻止。\n{store.corrupt_error}\n\n是否从上一有效备份恢复？",
            parent=self.window,
        ):
            return
        try:
            document = store.recover_from_backup()
        except (OSError, ValueError) as exc:
            messagebox.showerror("恢复失败", f"本书术语表恢复失败：{exc}", parent=self.window)
            return
        if document is None:
            messagebox.showwarning(
                "没有可用备份",
                "损坏文件已隔离保留；此后将从空表开始，可正常保存。",
                parent=self.window,
            )
            return
        self._book_document = document

    def on_scope_change(self) -> None:
        """切换全局/本书作用域；有未保存修改时先询问。"""
        target = "book" if self._scope_display.get() == "本书" else "global"
        if target == self._scope.get():
            return
        if self._dirty:
            if not messagebox.askyesno(
                "未保存的修改",
                "当前作用域有未保存的修改，切换后将丢弃。是否继续？",
                parent=self.window,
            ):
                self._scope_display.set("本书" if self._scope.get() == "book" else "全局")
                return
            self._dirty = False
        self._scope.set(target)
        self.load_terms()

    def _book_rules_flat(self) -> list[dict[str, Any]]:
        """Flatten the book document into editable term dicts."""
        document = self._ensure_book_document()
        if document is None:
            return []
        rows: list[dict[str, Any]] = []
        for entity in document.entities:
            for rule in entity.rules:
                rows.append(
                    {
                        "source": rule.source,
                        "target": rule.target,
                        "category": entity.category,
                        "target_language": rule.target_language,
                        "target_match_mode": rule.target_match_mode.value,
                        "target_variants": list(rule.target_variants),
                        "status": rule.status,
                    }
                )
        return rows

    def load_terms(self):
        """加载术语到列表。

        P2-4：构建 _term_index 一次性预计算 lowered 字符串，搜索时不再
        对每个术语重复 lower()。同时触发一次全量渲染（分块）。
        """
        if getattr(self, "_settings_builder", None) is not None:
            self._default_language = self._current_target_language()
            if hasattr(self, "target_language_var"):
                self.target_language_var.set(self._default_language)
        if self._in_book_scope:
            terms = self._book_rules_flat()
            store = self.book_store
            scope_note = f"作用域：本书（{store.path.name if store else ''}）。"
            if store is not None and store.corrupt_error:
                scope_note += "本书术语表损坏，普通保存已被阻止；可从上一有效备份恢复。"
            if hasattr(self, "language_notice_label"):
                self.language_notice_label.config(text=scope_note)
            if hasattr(self, "scope_hint_label"):
                self.scope_hint_label.config(text="修改对后续批次生效；运行中批次保留原规则。")
        else:
            terms = self.glossary_data.get("terms", [])
            if hasattr(self, "language_notice_label"):
                rules = (
                    GlossaryRule.from_mapping(term, default_target_language=self._default_language)
                    for term in terms
                )
                notice = glossary_language_notice(rules, self._default_language)
                self.language_notice_label.config(
                    text=f"当前目标语言：{self._default_language}。"
                    + (notice or "具体语言规则优先，缺项时使用通用语言规则。")
                )
            if hasattr(self, "scope_hint_label"):
                self.scope_hint_label.config(text="全局词表对所有翻译任务生效。")
        if getattr(self, "_settings_builder", None) is not None and hasattr(self, "content_panes"):
            # The scope selector already identifies a healthy book table. Keep
            # warnings visible, without spending another row on duplicate scope text.
            if (
                self._in_book_scope
                and self.book_store is not None
                and not self.book_store.corrupt_error
            ):
                self.language_notice_label.pack_forget()
            elif not self.language_notice_label.winfo_manager():
                self.language_notice_label.pack(
                    fill=tk.X,
                    pady=(0, 6),
                    before=getattr(self, "automatic_status_card", self.content_panes),
                )
        if getattr(self, "_settings_builder", None) is not None:
            terms = [term for term in terms if term["target_language"] == self._default_language]
        self._term_index = [
            (
                term.get("source", ""),
                term.get("target", ""),
                term.get("category", "通用"),
                term.get("source", "").lower(),
                term.get("target", "").lower(),
                term["target_language"],
                term.get("target_match_mode", "auto"),
                _STATUS_LABELS.get(term.get("status", "confirmed"), ""),
            )
            for term in terms
        ]
        # 全量渲染（无筛选）
        self._render_terms(self._term_index)

    def _render_terms(self, rows):
        """P2-4：分块渲染术语到 Treeview。

        ``rows`` 是 [(source, target, category, source_lower, target_lower), ...]。
        先清空 Treeview，再按 250 行/批插入，用 after(1) 让出主线程，
        避免 5000 术语一次性阻塞 UI。
        """
        # 取消上一个未完成的渲染任务
        if self._render_after_id is not None:
            try:
                self.window.after_cancel(self._render_after_id)
            except Exception:
                pass
            self._render_after_id = None
        self._render_generation += 1
        generation = self._render_generation

        # 清空现有项目
        for item in self.term_tree.get_children():
            self.term_tree.delete(item)

        self._render_chunk(rows, 0, generation)

    def _render_chunk(self, rows, start, generation):
        """P2-4：分块插入术语行。generation 不匹配时立即中止。"""
        if generation != self._render_generation or not self.window.winfo_exists():
            self._render_after_id = None
            return
        chunk_size = 250
        end = min(start + chunk_size, len(rows))
        for i in range(start, end):
            source, target, category, _src_lower, _tgt_lower, language, mode, status = rows[i]
            self.term_tree.insert(
                "",
                tk.END,
                values=(
                    source,
                    target,
                    category,
                    language,
                    _MODE_NAMES.get(mode, mode),
                    status,
                ),
            )
        if end < len(rows):
            self._render_after_id = self.window.after(
                1, lambda: self._render_chunk(rows, end, generation)
            )
        else:
            self._render_after_id = None

    def on_search(self, event=None):
        """搜索术语。

        P1-7：使用 debounce（300ms）避免每次按键都重建整个列表。
        对于 5000 术语的场景，逐按键重建会导致明显卡顿。
        """
        # 取消前一个 debounce 定时器
        if self._search_after_id is not None:
            try:
                self.window.after_cancel(self._search_after_id)
            except Exception:
                pass
            self._search_after_id = None

        # 300ms 后执行实际搜索
        self._search_after_id = self.window.after(300, self._do_search)

    def _do_search(self):
        """实际执行搜索（由 debounce 定时器调用）。

        P2-4：使用 _term_index 预计算的 lowered 字符串，搜索时只做
        substring 检查，不再对 5000 术语重复 lower()。匹配结果交给
        _render_terms 分块渲染。
        """
        self._search_after_id = None
        search_text = self.search_var.get().lower()
        category = self.category_var.get()

        # 使用索引筛选
        matched = []
        for row in self._term_index:
            source, target, term_category, source_lower, target_lower, language, _mode, _status = (
                row
            )
            # 分类筛选
            if category != "全部" and term_category != category:
                continue
            # 搜索筛选
            if search_text and not any(
                search_text in value for value in (source_lower, target_lower, language)
            ):
                continue
            matched.append(row)

        self._render_terms(matched)

    def on_category_change(self, event=None):
        """分类改变事件"""
        self.on_search()

    def on_term_select(self, event=None):
        """术语选择事件"""
        selection = self.term_tree.selection()
        if selection:
            item = self.term_tree.item(selection[0])
            values = item["values"]

            self.source_var.set(values[0])
            self.target_var.set(values[1])
            self.edit_category_var.set(values[2])
            self.target_language_var.set(values[3])
            self.target_mode_var.set(values[4])
            if self._in_book_scope:
                variants, status = self._find_book_rule(str(values[0]), str(values[3]))
                self.target_variants_var.set(variants)
                self.rule_status_var.set(_STATUS_LABELS.get(status, _STATUS_LABELS["confirmed"]))
                return
            key = (str(values[0]), str(values[3]))
            term = next(
                term
                for term in self.glossary_data["terms"]
                if (term["source"], term["target_language"]) == key
            )
            self.target_variants_var.set(" | ".join(term.get("target_variants", [])))

    def _find_book_rule(self, source: str, language: str) -> tuple[str, str]:
        """Return (variants joined, status) for one book rule; '' when absent."""
        document = self._ensure_book_document()
        if document is None:
            return "", RULE_STATUS_CONFIRMED
        normalized = normalize_target_language(language)
        for entity in document.entities:
            for rule in entity.rules:
                if rule.source == source and rule.target_language == normalized:
                    return " | ".join(rule.target_variants), rule.status
        return "", RULE_STATUS_CONFIRMED

    def _edited_term(self):
        term = {
            "source": self.source_var.get().strip(),
            "target": self.target_var.get().strip(),
            "category": self.edit_category_var.get().strip() or "通用",
            "target_language": self._current_target_language()
            if getattr(self, "_settings_builder", None) is not None
            else normalize_target_language(self.target_language_var.get()),
            "target_match_mode": _MODE_LABELS.get(self.target_mode_var.get(), "auto"),
            "target_variants": [
                value.strip()
                for value in self.target_variants_var.get().split("|")
                if value.strip()
            ],
        }
        try:
            GlossaryRule.from_mapping(term)
        except ValueError as exc:
            messagebox.showwarning("输入错误", str(exc))
            return None
        return term

    @staticmethod
    def _term_key(term):
        return GlossaryRule.from_mapping(term).key

    # ── 本书作用域的规则变更（实体术语方案 §5） ────────────

    def _edited_book_rule(self) -> BookAliasRule | None:
        base = self._edited_term()
        if base is None:
            return None
        status_label = self.rule_status_var.get()
        status = (
            RULE_STATUS_PENDING
            if status_label == _STATUS_LABELS[RULE_STATUS_PENDING]
            else RULE_STATUS_CONFIRMED
        )
        try:
            return BookAliasRule.from_mapping(
                {
                    "source": base["source"],
                    "target": base["target"],
                    "target_language": base["target_language"],
                    "target_match_mode": base["target_match_mode"],
                    "target_variants": base["target_variants"],
                    "status": status,
                    "origin": "user_confirmed",
                }
            )
        except ValueError as exc:
            messagebox.showwarning("输入错误", str(exc))
            return None

    def _apply_book_change(self, mutate) -> bool:
        """Apply a mutation to the book document work copy and save atomically.

        ``mutate(document)`` returns the updated document.  Save failures keep
        the work copy unchanged and report the error; the stored file stays
        intact (§4).  损坏状态阻止普通保存：新增/修改规则必须先通过显式恢复
        入口处理，避免建立在空工作副本上的保存覆盖上一有效备份。
        """
        store = self.book_store
        if store is None:
            messagebox.showwarning("本书术语", "本书作用域不可用。", parent=self.window)
            return False
        document = self._ensure_book_document()
        if document is None and store.corrupt_error:
            messagebox.showwarning(
                "本书术语表损坏",
                "普通保存已被阻止以保留上一有效备份；请先恢复备份或修复文件后重试。",
                parent=self.window,
            )
            return False
        if document is None:
            document = BookGlossaryDocument(book_id="book")
        try:
            from ..application.book_state_mutation import BookStateConflict, BookStateMutation
            from ..application.term_rule_changes import prepare_rule_transition

            runtime = cast(BookRuntimeStore | None, self._book_runtime())
            guard = getattr(self, "book_write_guard", None)
            if callable(guard):
                guard()
            rows_provider = cast(
                Callable[[], Sequence[PlanRow]] | None,
                getattr(self, "book_rule_rows_provider", None),
            )
            rows = tuple(rows_provider()) if callable(rows_provider) else ()
            global_rules = self._all_global_rules()

            def transform(latest):
                if latest.entities != document.entities:
                    raise BookStateConflict("词表规则已被其他操作修改，请刷新后重试。")
                return prepare_rule_transition(
                    latest, mutate(latest), global_rules=global_rules, runtime=runtime, rows=rows
                )

            updated = BookStateMutation(store, runtime).commit(transform).document
        except BookGlossaryCorruptError as exc:
            messagebox.showerror("本书术语表损坏", str(exc), parent=self.window)
            return False
        except ValueError as exc:
            messagebox.showwarning("规则冲突", str(exc), parent=self.window)
            return False
        except RuntimeError as exc:
            messagebox.showwarning("保存失败", str(exc), parent=self.window)
            return False
        except OSError as exc:
            messagebox.showerror("保存失败", f"本书术语表保存失败：{exc}", parent=self.window)
            return False
        self._book_document = updated
        self._dirty = False
        callback = getattr(self, "book_rules_changed", None)
        if callable(callback):
            callback()
        return True

    def _all_global_rules(self):
        from ..domain.glossary import GlossaryRule

        config = getattr(self, "config_manager", None)
        if config is None:
            return ()
        snapshot = config.get_glossary()
        error = getattr(config, "glossary_load_error", "")
        if error:
            raise RuntimeError(
                f"全局术语表载入失败，已保留原规则、待办和观察基线：{error}。"
                "请在术语窗口修复文件后重新导入，或恢复有效备份后重试。"
            )
        return tuple(
            GlossaryRule.from_mapping(
                item, default_target_language=str(snapshot.get("legacy_target_language", ""))
            )
            for item in snapshot["terms"]
        )

    def _upsert_book_rule(
        self,
        rule: BookAliasRule,
        category: str,
        *,
        document: BookGlossaryDocument | None = None,
        entity_id: str | None = None,
        reading_evidence: Sequence[str] = (),
        replace_key: tuple[str, str] | None = None,
    ) -> BookGlossaryDocument:
        """Insert or replace one alias rule, grouping entities by source alias.

        ``entity_id`` binds the rule to a specific entity (AI 实体归属建议):
        an existing id attaches the rule in place, ``NEW`` creates a fresh
        entity labelled by the source word, and a missing id falls back to
        the label grouping.  ``reading_evidence`` is appended to the owning
        entity's reading evidence — 读音建议只作证据，不写入确认读音.
        """
        document = document or self._ensure_book_document() or BookGlossaryDocument(book_id="book")
        from dataclasses import replace

        from ..application.book_state_mutation import find_alias_rule, merge_alias_replacement

        previous = find_alias_rule(document.entities, *(replace_key or rule.key))
        rule = merge_alias_replacement(previous[1] if previous else None, rule)
        if replace_key is not None and previous is not None and replace_key != rule.key:
            if find_alias_rule(document.entities, *rule.key) is not None:
                raise ValueError("修改后会与已有术语绑定冲突")
            owner = previous[0]
            document = replace(
                document,
                entities=tuple(
                    replace(
                        entity,
                        rules=tuple(item for item in entity.rules if item.key != replace_key),
                    )
                    if entity.id == owner.id
                    else entity
                    for entity in document.entities
                ),
            )
            entity_id = owner.id
        if entity_id == NEW_ENTITY_MARKER or any(
            entity.id == entity_id for entity in document.entities
        ):
            # Moving a binding must not leave the same key on its former entity.
            document = replace(
                document,
                entities=tuple(
                    replace(
                        entity, rules=tuple(item for item in entity.rules if item.key != rule.key)
                    )
                    if entity.id != entity_id
                    else entity
                    for entity in document.entities
                ),
            )
        entities: list[BookEntity] = list(document.entities)
        evidence = tuple(item for item in reading_evidence if item)

        def merged_evidence(entity: BookEntity) -> tuple[str, ...]:
            return entity.reading_evidence + tuple(
                item for item in evidence if item and item not in entity.reading_evidence
            )

        if entity_id:
            index = next((i for i, item in enumerate(entities) if item.id == entity_id), None)
            if index is not None:
                # 指定实体仍存在：原位绑定，分类与名称保持实体自身值。
                entity = entities[index]
                kept = [item for item in entity.rules if item.key != rule.key]
                kept.append(rule)
                entities[index] = BookEntity(
                    id=entity.id,
                    category=entity.category,
                    label=entity.label or rule.source,
                    source_language=entity.source_language,
                    reading_evidence=merged_evidence(entity),
                    confirmed_reading=entity.confirmed_reading,
                    rules=tuple(kept),
                    execution_revision=entity.execution_revision + 1,
                    note=entity.note,
                )
                return document.with_entities(entities)
            if entity_id == NEW_ENTITY_MARKER:
                entities.append(
                    BookEntity(
                        id=f"e_{uuid.uuid4().hex[:10]}",
                        category=category,
                        label=rule.source,
                        source_language="",
                        reading_evidence=evidence,
                        rules=(rule,),
                    )
                )
                return document.with_entities(entities)
            # 指定实体已不存在：退回按原文归并。

        replaced = False
        for index, entity in enumerate(entities):
            if not any(item.key == rule.key for item in entity.rules):
                continue
            # 这个 (source, language) 绑定属于该实体：原位替换。
            kept = [item for item in entity.rules if item.key != rule.key]
            kept.append(rule)
            entities[index] = BookEntity(
                id=entity.id,
                category=category,
                label=entity.label or rule.source,
                source_language=entity.source_language,
                reading_evidence=merged_evidence(entity),
                confirmed_reading=entity.confirmed_reading,
                rules=tuple(kept),
                execution_revision=entity.execution_revision + 1,
                note=entity.note,
            )
            replaced = True
            break
        if not replaced:
            entity = next((item for item in entities if item.label == rule.source), None)
            if entity is None:
                entities.append(
                    BookEntity(
                        id=f"e_{uuid.uuid4().hex[:10]}",
                        category=category,
                        label=rule.source,
                        source_language="",
                        reading_evidence=evidence,
                        rules=(rule,),
                    )
                )
            else:
                bumped = BookEntity(
                    id=entity.id,
                    category=entity.category,
                    label=entity.label,
                    source_language=entity.source_language,
                    reading_evidence=merged_evidence(entity),
                    confirmed_reading=entity.confirmed_reading,
                    rules=tuple((*entity.rules, rule)),
                    execution_revision=entity.execution_revision + 1,
                    note=entity.note,
                )
                entities[entities.index(entity)] = bumped
        return document.with_entities(entities)

    def _delete_book_rule(
        self, source: str, language: str, *, document=None
    ) -> BookGlossaryDocument:
        document = document or self._ensure_book_document()
        if document is None:
            raise ValueError("本书术语表尚未载入")
        normalized = normalize_target_language(language)
        entities: list[BookEntity] = []
        for entity in document.entities:
            kept = tuple(
                rule
                for rule in entity.rules
                if not (rule.source == source and rule.target_language == normalized)
            )
            if kept:
                entities.append(
                    BookEntity(
                        id=entity.id,
                        category=entity.category,
                        label=entity.label,
                        source_language=entity.source_language,
                        reading_evidence=entity.reading_evidence,
                        confirmed_reading=entity.confirmed_reading,
                        rules=kept,
                        execution_revision=entity.execution_revision + 1,
                        note=entity.note,
                    )
                )
        return document.with_entities(entities)

    def add_term(self):
        """添加术语"""
        if self._in_book_scope:
            rule = self._edited_book_rule()
            if rule is None:
                return
            document = self._ensure_book_document()
            existing = next(
                (
                    item
                    for entity in (document.entities if document else ())
                    for item in entity.rules
                    if item.key == rule.key
                ),
                None,
            )
            if existing is not None:
                messagebox.showwarning("术语已存在", "该目标语言已有此原文术语，请使用更新功能")
                return
            if self._apply_book_change(
                lambda doc: self._upsert_book_rule(
                    rule, self.edit_category_var.get().strip() or "other", document=doc
                )
            ):
                self._after_book_edit("术语已添加")
            return

        new_term = self._edited_term()
        if new_term is None:
            return

        # 检查是否已存在
        for term in self.glossary_data["terms"]:
            if self._term_key(term) == self._term_key(new_term):
                messagebox.showwarning("术语已存在", "该目标语言已有此原文术语，请使用更新功能")
                return

        # 添加新术语
        self.glossary_data["terms"].append(new_term)
        # P1-7：标记工作副本有未保存修改
        self._dirty = True

        # 刷新列表
        self.load_terms()

        # 清空输入框
        self.source_var.set("")
        self.target_var.set("")
        self.edit_category_var.set("通用")
        self.target_variants_var.set("")

        messagebox.showinfo("添加成功", "术语已添加")

    def _after_book_edit(self, success_message: str) -> None:
        self.load_terms()
        self._clear_inputs()
        messagebox.showinfo("保存成功", success_message + "（后续派发的批次生效）")

    def _clear_inputs(self) -> None:
        self.source_var.set("")
        self.target_var.set("")
        self.edit_category_var.set("通用")
        self.target_variants_var.set("")
        self.rule_status_var.set("已确认")

    def update_term(self):
        """更新术语"""
        selection = self.term_tree.selection()
        if not selection:
            messagebox.showwarning("选择错误", "请先选择要更新的术语")
            return
        item = self.term_tree.item(selection[0])
        original_key = (str(item["values"][0]), str(item["values"][3]))

        if self._in_book_scope:
            rule = self._edited_book_rule()
            if rule is None:
                return
            from dataclasses import replace

            rule = replace(rule, origin="user_edit")
            document = self._ensure_book_document()
            clash = next(
                (
                    existing
                    for entity in (document.entities if document else ())
                    for existing in entity.rules
                    if existing.key == rule.key
                    and (existing.source, existing.target_language) != original_key
                ),
                None,
            )
            if clash is not None:
                messagebox.showwarning("术语已存在", "修改后会与同一目标语言的其他术语冲突")
                return
            if self._apply_book_change(
                lambda doc: self._upsert_book_rule(
                    rule,
                    self.edit_category_var.get().strip() or "other",
                    document=doc,
                    replace_key=original_key,
                )
            ):
                self._after_book_edit("术语已更新")
            return

        updated = self._edited_term()
        if updated is None:
            return

        if any(
            (term["source"], term["target_language"]) != original_key
            and self._term_key(term) == self._term_key(updated)
            for term in self.glossary_data["terms"]
        ):
            messagebox.showwarning("术语已存在", "修改后会与同一目标语言的其他术语冲突")
            return

        # 更新术语
        for term in self.glossary_data["terms"]:
            if (term["source"], term["target_language"]) == original_key:
                term.update(updated)
                # P1-7：标记工作副本有未保存修改
                self._dirty = True
                break

        # 刷新列表
        self.load_terms()
        messagebox.showinfo("更新成功", "术语已更新")

    def delete_term(self):
        """删除术语"""
        selection = self.term_tree.selection()
        if not selection:
            messagebox.showwarning("选择错误", "请先选择要删除的术语")
            return

        if messagebox.askyesno("确认删除", "确定要删除选中的术语吗？"):
            item = self.term_tree.item(selection[0])
            key_to_delete = (str(item["values"][0]), str(item["values"][3]))

            if self._in_book_scope:
                if self._apply_book_change(
                    lambda doc: self._delete_book_rule(
                        key_to_delete[0], key_to_delete[1], document=doc
                    )
                ):
                    self._after_book_edit("术语已删除")
                return

            # 删除术语
            self.glossary_data["terms"] = [
                term
                for term in self.glossary_data["terms"]
                if (term["source"], term["target_language"]) != key_to_delete
            ]
            # P1-7：标记工作副本有未保存修改
            self._dirty = True

            # 刷新列表
            self.load_terms()

            # 清空输入框
            self.source_var.set("")
            self.target_var.set("")
            self.edit_category_var.set("通用")
            self.target_variants_var.set("")

            messagebox.showinfo("删除成功", "术语已删除")

    def import_terms(self):
        """导入术语"""
        file_path = filedialog.askopenfilename(
            title="导入术语库", filetypes=[("JSON文件", "*.json"), ("所有文件", "*.*")]
        )

        if file_path:
            try:
                with open(file_path, encoding="utf-8") as f:
                    imported_data = json.load(f)

                if self._in_book_scope:
                    self._import_book_terms(imported_data)
                    return

                if "terms" in imported_data:
                    imported_data = cast(
                        dict[str, Any],
                        normalize_glossary_payload(
                            imported_data, default_target_language=self._default_language
                        ),
                    )
                    # 合并术语
                    existing_sources = {
                        self._term_key(term) for term in self.glossary_data["terms"]
                    }
                    new_terms = [
                        term
                        for term in imported_data["terms"]
                        if self._term_key(term) not in existing_sources
                    ]

                    self.glossary_data["terms"].extend(new_terms)

                    # 合并分类
                    if "categories" in imported_data:
                        existing_categories = set(self.glossary_data["categories"])
                        new_categories = [
                            cat
                            for cat in imported_data["categories"]
                            if cat not in existing_categories
                        ]
                        self.glossary_data["categories"].extend(new_categories)

                    # P1-7：标记工作副本有未保存修改
                    self._dirty = True

                    self.load_terms()
                    messagebox.showinfo("导入成功", f"成功导入 {len(new_terms)} 个术语")
                else:
                    messagebox.showerror("导入错误", "文件格式不正确")

            except Exception as e:
                messagebox.showerror("导入错误", f"导入失败: {str(e)}")

    def _import_book_terms(self, imported_data: Any) -> None:
        """Import flat terms as confirmed book rules (dedup by existing key)."""
        if not isinstance(imported_data, dict) or "terms" not in imported_data:
            messagebox.showerror("导入错误", "文件格式不正确")
            return
        try:
            normalized = normalize_glossary_payload(
                cast(dict[str, Any], imported_data),
                default_target_language=self._default_language,
            )
        except ValueError as exc:
            messagebox.showerror("导入错误", f"导入失败: {exc}")
            return
        document = self._ensure_book_document() or BookGlossaryDocument(book_id="book")
        existing_keys = {rule.key for entity in document.entities for rule in entity.rules}
        imported = 0
        raw_terms = normalized.get("terms", [])
        if not isinstance(raw_terms, list):
            messagebox.showerror("导入错误", "文件格式不正确")
            return
        try:
            for raw in cast("list[dict[str, Any]]", raw_terms):
                rule = BookAliasRule.from_mapping(
                    {
                        "source": raw.get("source"),
                        "target": raw.get("target"),
                        "target_language": raw.get("target_language"),
                        "target_match_mode": raw.get("target_match_mode", "auto"),
                        "target_variants": raw.get("target_variants", []),
                        "status": RULE_STATUS_CONFIRMED,
                    }
                )
                if rule.key in existing_keys:
                    continue
                existing_keys.add(rule.key)
                imported += 1
                document = self._upsert_book_rule(
                    rule, str(raw.get("category", "other")), document=document
                )
            if not self._apply_book_change(lambda latest: latest.with_entities(document.entities)):
                return
        except (ValueError, OSError) as exc:
            messagebox.showerror("导入错误", f"导入失败: {exc}")
            return
        self.load_terms()
        messagebox.showinfo("导入成功", f"成功导入 {imported} 个本书术语")

    def export_terms(self):
        """导出术语"""
        file_path = filedialog.asksaveasfilename(
            title="导出术语库",
            defaultextension=".json",
            filetypes=[("JSON文件", "*.json"), ("所有文件", "*.*")],
        )

        if file_path:
            try:
                if self._in_book_scope:
                    # 导出为兼容的扁平 terms 结构（含状态字段）。
                    payload = {
                        "schema_version": 2,
                        "terms": self._book_rules_flat(),
                    }
                else:
                    payload = self.glossary_data
                # BUG-006：使用原子写入，失败时旧文件保持不变
                write_json_atomic(Path(file_path), payload)

                messagebox.showinfo("导出成功", f"术语库已导出到: {Path(file_path).name}")

            except Exception as e:
                messagebox.showerror("导出错误", f"导出失败: {str(e)}")

    def save_glossary(self):
        """保存术语库。

        P1-7：ConfigManager.save_glossary 内部走 write_json_atomic 原子写入，
        成功后将 self.glossary 替换为传入的工作副本——工作副本成为新的真相源，
        dirty 标记重置为 False。

        本书作用域（实体术语方案 §8）：每次编辑已即时原子保存，保存按钮
        仅确认当前状态。
        """
        if self._in_book_scope:
            messagebox.showinfo("保存成功", "本书术语表已在每次修改时即时保存")
            return
        if self.config_manager.save_glossary(self.glossary_data):
            # P1-7：原子提交成功，工作副本与磁盘一致
            self._dirty = False
            callback = getattr(self, "book_rules_changed", None)
            if callable(callback):
                callback()
            messagebox.showinfo("保存成功", "术语库已保存")
        else:
            messagebox.showerror("保存失败", "术语库保存失败")

    def _on_close(self) -> None:
        """P1-7：关闭窗口前的 dirty 检查。

        - 无未保存修改：直接销毁窗口。
        - 有未保存修改：弹三选一对话框
            * 保存：原子提交，成功后销毁；失败则保留窗口。
            * 不保存：丢弃修改，直接销毁。
            * 取消：保留窗口（焦点回编辑区）。
        """
        if not self._dirty:
            self._destroy_with_candidate_cleanup()
            return

        choice = messagebox.askyesnocancel(
            "未保存的修改",
            "术语库有未保存的修改，是否保存？",
        )
        if choice is None:
            # 用户取消，保留窗口
            return
        if choice:
            # 保存
            if self.config_manager.save_glossary(self.glossary_data):
                self._dirty = False
                callback = getattr(self, "book_rules_changed", None)
                if callable(callback):
                    callback()
                self._destroy_with_candidate_cleanup()
            else:
                messagebox.showerror("保存失败", "术语库保存失败，未关闭窗口")
        else:
            # 不保存，丢弃修改
            self._destroy_with_candidate_cleanup()

    def _destroy_with_candidate_cleanup(self) -> None:
        """候选扫描的迟到回调按 generation 丢弃（§11）。"""
        automatic_cancel = getattr(self, "_automatic_cancel", None)
        if automatic_cancel is not None:
            automatic_cancel.set()
        poll_id = getattr(self, "_automatic_poll_id", None)
        if poll_id is not None:
            self.window.after_cancel(poll_id)
            self._automatic_poll_id = None
        generation = getattr(self, "_candidate_generation", None)
        if generation is not None:
            self._candidate_generation = generation + 1
        cancel = getattr(self, "_candidate_cancel", None)
        if cancel is not None:
            cancel.set()
        ai_cancel = getattr(self, "_ai_cancel", None)
        if ai_cancel is not None:
            ai_cancel.set()
        ai_generation = getattr(self, "_ai_generation", None)
        if ai_generation is not None:
            self._ai_generation = ai_generation + 1
        self._ai_thread_generation = None
        self.window.destroy()
