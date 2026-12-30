#!/usr/bin/env python3
"""
主窗口界面模块
UI 骨架：只负责布局和组件创建，业务逻辑委托给各 controller。
"""

import hashlib
import queue
import threading
import tkinter as tk
import uuid
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import TYPE_CHECKING, Any, cast

from ..application.autosave import (
    CLEAN,
    DIRTY,
    SAVE_FAILED,
    SAVING,
    AutosaveCoordinator,
    SaveResult,
)
from ..application.cell_edit_stack import CellEditCommand, EditSource
from ..application.context_budget import (
    describe_budget,
    resolve_long_budget,
    resolve_model_context_tokens,
    resolve_model_max_output_tokens,
    resolve_standard_budget,
)
from ..application.document_session import SessionKind
from ..application.term_pending_overflow import all_pending
from ..application.translation_document import TranslationDocument
from ..application.usage import UsageStatistics
from ..config.translation_profile import (
    DEFAULT_TRANSLATION_BATCH_LINES,
    DEFAULT_TRANSLATION_INPUT_TOKENS,
    MAX_STABLE_TRANSLATION_BATCH_LINES,
    MAX_STABLE_TRANSLATION_INPUT_TOKENS,
    SMALL_MODEL_MODE_CONFIG_KEY,
    build_queue_policy_from_app_config,
)
from ..domain.book_consistency import USER_DISABLED_PAUSE_REASON, sync_pause_reason
from ..domain.epub_export import EpubDocumentSnapshot
from ..domain.glossary import GlossaryRule
from ..utils.logger import get_logger
from .file_importer import FileImporter
from .glossary_status import GlossaryStatusCard
from .image_translation_handler import ImageTranslationHandler
from .lazy_service import LazyService
from .onboarding import OnboardingController, OnboardingPanel
from .table_editor import TableCellEditor
from .theme import COLORS, FONT_APP_BOLD, accent_button_options, apply_theme
from .translation_controller import PendingTermWrite, TranslationController
from .translation_table_adapter import TranslationTableAdapter
from .wrapping_row import WrappingRow

if TYPE_CHECKING:
    from ..domain.project import TranslationProject
    from ..domain.translation_policy import ResolvedContextBudget

logger = get_logger(__name__)


def _release_idle_write_after(method):
    """Every completed/no-op/failed command yields its lease once saving is idle."""
    from functools import wraps

    @wraps(method)
    def run(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        finally:
            self._release_book_write_if_idle()

    return run


def _term_feature_required(*, manual=False):
    """Enforce release capability inside actions, including direct callbacks."""
    from functools import wraps

    def decorate(method):
        @wraps(method)
        def guarded(self, *args, **kwargs):
            if not self._term_action_allowed(manual=manual):
                return False
            return method(self, *args, **kwargs)

        return guarded

    return decorate


#: 容量暂停原因前缀：只清理本模块写入的原因，不覆盖其他业务的暂停说明。
_CAPACITY_PAUSE_PREFIX = "存储容量："
#: §8.2：旧复检的历史快照重建免费预算；超时只保留待核，不扩到自动修补。
TERM_HISTORY_CHECK_BUDGET_SECONDS = 20.0


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _book_pending_changes(book, context):
    state = book.consistency
    if not state.pending_overflow_ref:
        return state.pending_sync_changes
    if context is None:
        raise RuntimeError("没有本书上下文，无法核验待办历史")
    return all_pending(state, context.history_dir)


@contextmanager
def _book_write_lease(resource: str, owner: str, leases=()):
    """S1-6：写正文/映射输出前取得本书写占用；冲突转成可见的保存失败原因。"""
    from ..application.book_write_lease import (
        BookWriteLeaseService,
        WriteIntent,
        WriteLeaseConflict,
        normalize_resource,
    )

    normalized = normalize_resource(resource)
    for held in leases:
        if (
            held.resource == normalized
            and held.intent is WriteIntent.WRITE
            and not held._released
            and held._handle is not None
        ):
            yield
            return
    service = BookWriteLeaseService()
    try:
        lease = service.acquire(resource, owner, intent=WriteIntent.WRITE)
    except WriteLeaseConflict as exc:
        raise OSError(service.wait_message(exc)) from exc
    try:
        yield
    finally:
        lease.release()


class _LazyTextFileWriter:
    """Preserve lazy startup while exposing the autosave worker's typed dependency."""

    def __init__(self, service: LazyService, lease_provider=lambda: ()) -> None:
        self._service = service
        self._lease_provider = lease_provider

    def write_file(self, file_path: str, content: str) -> object:
        with _book_write_lease(file_path, "主编辑器", self._lease_provider()):
            return self._service.get().write_file(file_path, content)


class _LazyEpubTranslationWriter:
    """Resolve the EPUB service only when an autosave needs to persist a mapping."""

    def __init__(self, service: LazyService, lease_provider=lambda: ()) -> None:
        self._service = service
        self._lease_provider = lease_provider

    def save_translations(self, mapping_dir: str, translated_lines: list[str]) -> None:
        with _book_write_lease(mapping_dir, "主编辑器", self._lease_provider()):
            self._service.get().save_translations(mapping_dir, translated_lines)


class _BookUsageSink:
    """Worker publishes immutable consumption; only the Tk mailbox pump touches UI/model."""

    def __init__(self, window: "MainWindow") -> None:
        self._mailbox = window._book_usage_mailbox
        self._context = window._current_book_context()
        self._document = window._document

    def submit_usage(self, _fingerprint: str, rows: list[dict[str, object]]) -> None:
        self._mailbox.put((self._context, self._document, rows))


class MainWindow:
    _term_plan_worker: threading.Thread | None = None
    _term_completed_plan_cache: tuple[TranslationDocument, int, str, Any] | None = None

    def __init__(self, root, config_manager, app_paths=None, *, storage_paths=None):
        self.root = root
        self.config_manager = config_manager
        self.app_paths = app_paths
        # STORAGE-3：统一数据目录对象（ResolvedStoragePaths），由 bootstrap 注入
        self.storage_paths = storage_paths
        # 术语一致性发行能力（构建时注入；默认 off，阶段一预览使用 storage_preview）
        from ..application.feature_availability import get_default_feature_availability

        self.feature_availability = get_default_feature_availability()
        self._book_registry = None
        self._book_context = None
        self._book_save_coordinator = None
        self._usage_buffer = None
        self._usage_snapshot_builder = None
        self._pending_usage_sequence = 0
        self._book_usage_mailbox = queue.SimpleQueue()
        self._book_usage_closed = False
        self._book_usage_polling = False
        self._term_consistency_coordinator = None
        self._last_term_plan_timings = {}
        self._term_check_cache_binding = None
        self._term_check_cache_miss = ""
        self._term_cache_worker = None
        self._term_consistency_state_var = tk.BooleanVar(value=False)
        # 术语一致性默认开启：空文档即预选，新书导入/首次打开自动启用。
        self._term_mode_preselection = True
        self._manual_patch_permission_var = tk.BooleanVar(value=False)
        self._term_status_text = tk.StringVar(value="已关闭")
        self._term_availability_text = tk.StringVar()
        self._auto_glossary = None
        self._automatic_flow = None
        # §4.1.1：主窗口实际写入时的书籍写占用（实际输出/状态资源）。
        self._book_write_lease = None
        self._book_lease_context_id = None
        self._book_lease_retry_after_id = None
        self._book_lease_retry_delay = 1000
        if storage_paths is not None:
            from ..application.book_registry import BookRegistry

            self._book_registry = BookRegistry(
                storage_paths.books_dir, projects_dir=storage_paths.projects_dir
            )
        from ..core.queue_provider import ProviderLimiterRegistry

        # 应用级文本请求额度：主编辑器和后台队列通过同一注册表取槽。
        self._provider_limiter_registry = ProviderLimiterRegistry()
        self.translator = LazyService(
            "src.core.translator",
            "TranslatorEngine",
            config_manager,
            limiter_registry=self._provider_limiter_registry,
            cache_dir=(storage_paths.cache_dir if storage_paths is not None else None),
        )
        self.file_handler = LazyService("src.utils.file_handler", "FileHandler")
        self.epub_processor = LazyService(
            "src.core.epub_processor",
            "EPUBProcessor",
            app_paths=app_paths,
            storage_paths=storage_paths,
        )

        # PERF §8：自动保存状态由 AutosaveCoordinator 管理（generation 状态机），
        # 旧的 _save_in_progress / _save_dirty_again / _save_thread 跨线程布尔标志已移除。
        self._undo_stack = []
        self._redo_stack = []
        self._manually_edited_items = set()
        self._hidden_items = set()
        self._all_items = []
        # P2-4：缓存每行的 (source, target) 文本，避免 apply_review_filter
        # 对 10,000 行逐行调用 ``table.item(item, "values")``——每次 Tk 调用
        # 都要走 Tcl 解释器，5000+ 行会引入 200ms+ 卡顿。
        self._row_values_cache: dict[str, tuple[str, str]] = {}
        self._table_load_after_id = None
        self._table_load_generation = 0
        # 字数统计的 debounce 句柄：翻译/编辑热路径只调度，不逐次全量计数。
        self._word_count_after_id = None
        self._table_loading = False
        self._api_configured = None
        self._api_status_queue = queue.SimpleQueue()
        self._api_status_thread = None
        self._api_status_after_id = None
        self._queue_status_after_id = None
        self._closed = False
        self._image_translation_busy = False
        # P0-5：独立于 autosave 的未保存编辑标记
        self._unsaved_edits = False
        self._review_filter_var = tk.StringVar(value="全部")
        self._quality_issue_items: set[str] | None = None
        # Q1 质检中心：本地检查 runner、最近报告与单例窗口状态。
        self._quality_check_generation = 0
        self._quality_checking = False
        self._quality_check_runner = None
        self._quality_check_poll_id = None
        self._quality_last_result = None
        self._quality_interruption: str | None = None
        self._quality_write_pending = None
        self._quality_refresh_rules = False
        self._quality_window = None
        self._quality_locate_restore = None
        self._quality_memory_store = None
        self._quality_persistent_store = None
        self._quality_pending_changed_rows: set[str] = set()
        self._quality_refresh_after_id = None
        self._quality_preserve_selection = False
        # Q3 定向重译：串行语言组、当前活动组与逐行复检报告。
        self._quality_retranslation_plan = None
        self._quality_retranslation_queue: list[Any] = []
        self._quality_retranslation_active = None
        self._quality_retranslation_results = None
        self._quality_retranslation_busy = False
        self._quality_retranslation_identity = None
        self._last_quality_retranslation_report = None
        self._series_window = None
        self._image_review_window = None
        self._image_review_worker = None
        self._last_preflight_report = None
        self._last_cost_preview = None
        self._usage_ledger = None
        self._usage_statistics = UsageStatistics()
        self._last_usage_snapshot: dict[str, int | float] = {}
        self._search_var = tk.StringVar()
        self._search_case_var = tk.BooleanVar(value=False)
        self._search_regex_var = tk.BooleanVar(value=False)
        self._small_model_mode_var = tk.BooleanVar(
            value=bool(self.config_manager.get_app_config().get(SMALL_MODEL_MODE_CONFIG_KEY, False))
        )
        # 新手指导自动展示仅在首次 API 状态返回后评估一次
        self._onboarding_auto_evaluated = False

        self.setup_ui()

        # PERF §7：文档状态模型（业务状态唯一真相来源）和表格适配器。
        # _document 在 Tk 主线程修改，后台保存只接收不可变快照。
        self._document = TranslationDocument()
        self._table_adapter = TranslationTableAdapter(self.translation_table)
        # P2-4：把行值缓存注入适配器，翻译热路径更新译文时同步写缓存，
        # apply_review_filter 直接读缓存，避免逐行 Tcl 调用。
        self._table_adapter.set_row_values_cache(self._row_values_cache)
        # 翻译/流式预览更新译文时通知字数统计刷新（debounce，避免逐事件计数）。
        self._table_adapter.set_change_callback(self._schedule_word_count_refresh)

        # ── 初始化控制器 ────────────────────────────
        self.file_importer = FileImporter(
            root=self.root,
            config_manager=self.config_manager,
            file_handler=self.file_handler,
            epub_processor=self.epub_processor,
            table_loader=self.load_data_to_table,
            status_updater=self.update_status,
            image_translation_starter=None,  # 延迟绑定，见下方
            confirm_replace_session=self.confirm_save_before_replace,
            confirm_stop_active_translation=self.confirm_stop_translation_before_replace,
            document=self._document,
            background_book_loading=True,
        )
        # P0-3：FileImporter 通过该回调读取当前 dirty 状态。
        self.file_importer.is_dirty_callback = lambda: self.has_unsaved_changes
        # S1-1/S1-4：注入稳定书籍身份登记与元数据恢复回调。
        self.file_importer.book_registry = self._book_registry
        self.file_importer.book_context_callback = self._on_book_context_ready
        self.file_importer.full_metadata_required = self._on_full_metadata_required

        self.image_handler = ImageTranslationHandler(
            root=self.root,
            config_manager=self.config_manager,
            status_updater=self.update_status,
            image_progress_updater=self.update_image_progress,
            get_mapping_dir=lambda: self.file_importer.current_mapping_dir,
            open_settings=self.open_settings,
            busy_state_updater=self._set_image_translation_busy,
        )

        self.image_handler.usage_ledger_provider = self._get_usage_ledger
        self.image_handler.book_id_provider = self._current_series_book_id

        # 导入确认后直接运行 V1.5 智能检测流程。
        self.file_importer.image_translation_starter = lambda: (
            self.image_handler.start_default_image_translation()
        )

        self.translation_controller = TranslationController(
            root=self.root,
            config_manager=self.config_manager,
            translator=self.translator,
            file_handler=self.file_handler,
            epub_processor=self.epub_processor,
            translation_table=self.translation_table,
            progress_var=self.progress_var,
            progress_bar=self.progress_bar,
            start_btn=self.start_translation_btn,
            translate_btn=self.translate_btn,
            retranslate_btn=self.retranslate_btn,
            continue_btn=self.continue_btn,
            stop_btn=self.stop_btn,
            status_updater=self.update_status,
            get_table_data=self.get_table_data,
            schedule_save=self._schedule_save_to_target,
            open_settings=self.open_settings,
            get_source_path=lambda: self.file_importer.current_source_path,
            get_mapping_dir=lambda: self.file_importer.current_mapping_dir,
            document=self._document,
            table_adapter=self._table_adapter,
            # P0-3：保存语义修复——Ctrl+S 直接写当前 target，无目标时 Save As 并写回 session。
            get_target_path=lambda: self.file_importer.current_target_path,
            update_target_path=lambda p: self.file_importer.update_session_target_path(p),
            on_save_success=self._mark_clean_after_save,
            save_document=self._save_book_document,
            preflight_callback=self._run_preflight,
            on_run_terminal=self._record_translation_usage,
            on_retranslated=self._on_rows_retranslated,
            mode_toggle=self.small_model_mode_btn,
            long_context_btn=self.long_context_btn,
            backup_dir=(
                storage_paths.translation_backups_dir if storage_paths is not None else None
            ),
            capture_export_snapshot=self.capture_epub_export_snapshot,
            get_session_id=lambda: self.file_importer.session.session_id,
            get_chapter_ids=lambda: tuple(self.file_importer.session.line_chapter_ids or ()),
            on_document_rows_changed=self._on_quality_row_indices_changed,
        )
        # S1-5/S2-3：真实提交的消费描述符进入本书同代保存缓冲；
        # 运行数据库由 BookRegistry/BookContext 提供，不再写旧 JSON。
        self.translation_controller.feature_availability = self.feature_availability
        self.translation_controller.usage_sink = _BookUsageSink(self)
        self.translation_controller.usage_ledger_provider = self._get_usage_ledger
        self.translation_controller.series_rules_provider = self._series_rules_for_book
        self.translation_controller.get_book_context = lambda: getattr(self, "_book_context", None)
        self.translation_controller._term_run_start_callback = self._on_text_run_start
        self.translation_controller._term_run_finished_callback = self._on_text_run_finished
        if self.feature_availability.allows_translation_repair:
            self.translation_controller.context_menu.insert_command(
                1, label="标注译文语言…", command=self.annotate_translation_language
            )
            self.translation_controller.context_menu.insert_command(
                2, label="设为本书术语…", command=self.set_selected_book_term
            )

        # PERF §8：自动保存协调器（generation 状态机 + 单飞 + debounce）。
        # 工作线程只做文件 I/O，通过队列返回结果，主线程轮询更新状态。
        # cancel_callback 用于实际取消已调度的 debounce/max_delay 回调（§8 D-1）。
        self._autosave = AutosaveCoordinator(
            document=self._document,
            file_handler=_LazyTextFileWriter(
                self.file_handler, lambda: tuple(getattr(self, "_book_write_lease", None) or ())
            ),
            epub_processor=_LazyEpubTranslationWriter(
                self.epub_processor, lambda: tuple(getattr(self, "_book_write_lease", None) or ())
            ),
            schedule_callback=self.root.after,
            result_callback=self._on_save_result,
            cancel_callback=self.root.after_cancel,
        )

        # 新手指导控制器：在全部控件与控制器创建完成后初始化。
        # 面板回调通过 lambda 延迟引用 self.onboarding，避免初始化顺序问题。
        self.onboarding = OnboardingController(
            root=self.root,
            panel=OnboardingPanel(
                self._onboarding_host,
                on_back=lambda: self.onboarding.back(),
                on_next=lambda: self.onboarding.next(),
                on_postpone=lambda: self.onboarding.postpone(),
                on_dismiss=lambda: self.onboarding.dismiss(),
                on_visibility_changed=self._set_onboarding_host_visible,
            ),
            config_manager=self.config_manager,
            targets={
                "settings": lambda: self.settings_btn,
                "import": lambda: self.import_file_btn,
                "translate": lambda: self.start_translation_btn,
                "review": lambda: self.review_filter,
            },
            actions={
                "open_settings": self.open_settings,
                "import_file": self.file_importer.import_file,
                "paste_text": self.file_importer.import_clipboard,
            },
            status_updater=self.update_status,
        )

        self.setup_bindings()
        # Initial status rendering must not construct the HTTP client. The
        # settings callback refreshes it later only if it has been used.
        self._on_settings_updated(refresh_engine=False)
        # 术语一致性默认开启：启动时即为空文档显示预选状态。
        self._refresh_term_consistency_control()

    # ── UI 布局 ─────────────────────────────────────────

    def setup_ui(self):
        main_frame = ttk.Frame(self.root)
        main_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        self.create_menu()
        self.create_toolbar(main_frame)

        # Reserve the footer before packing the expandable work area.  When
        # Windows display scaling increases Tk's requested widget sizes, a
        # footer packed after the work area can fall outside the client area.
        footer_frame = ttk.Frame(main_frame)
        footer_frame.pack(side=tk.BOTTOM, fill=tk.X)
        self.create_control_panel(footer_frame)
        self.create_status_bar(footer_frame)

        self.create_onboarding_host(main_frame)
        self.create_work_area(main_frame)

    def create_onboarding_host(self, parent):
        """创建新手指导宿主；仅在引导显示时加入布局。"""
        self._onboarding_host = ttk.Frame(parent)

    def _set_onboarding_host_visible(self, visible: bool) -> None:
        """同步引导宿主的布局状态，让工作区在引导结束后立即恢复。"""
        host = self._onboarding_host
        if not visible:
            host.pack_forget()
            return

        try:
            if host.winfo_manager():
                return
        except (tk.TclError, AttributeError):
            pass

        pack_options = {"fill": tk.X, "pady": (0, 6)}
        work_frame = getattr(self, "_work_frame", None)
        if work_frame is not None:
            pack_options["before"] = work_frame
        host.pack(**pack_options)

    def create_toolbar(self, parent):
        toolbar_frame = ttk.Frame(parent)
        toolbar_frame.pack(fill=tk.X, pady=(0, 10))
        toolbar_frame.grid_columnconfigure(1, weight=1)

        left_frame = ttk.Frame(toolbar_frame)
        left_frame.grid(row=0, column=0, sticky=tk.W)
        self.import_file_btn = ttk.Button(
            left_frame, text="导入文件", command=lambda: self.file_importer.import_file()
        )
        self.import_file_btn.pack(side=tk.LEFT, padx=(0, 5))
        self.paste_text_btn = ttk.Button(
            left_frame, text="粘贴文本", command=lambda: self.file_importer.import_clipboard()
        )
        self.paste_text_btn.pack(side=tk.LEFT, padx=(0, 5))
        self.queue_translate_btn = tk.Button(
            left_frame,
            text="批量翻译队列",
            command=self.open_concurrent,
            borderwidth=0,
            cursor="hand2",
            font=("TkDefaultFont", 10, "bold"),
            padx=12,
            pady=5,
            **accent_button_options(),
        )
        self.queue_translate_btn.pack(side=tk.LEFT, padx=(7, 0))

        # 项目名只占用中间的弹性空间。width=1 让长文件名服从网格分配，
        # 内容不足时由 Label 自然裁切，不会把右侧关键操作挤出窗口。
        self.project_label = ttk.Label(
            toolbar_frame,
            text="未打开项目",
            width=1,
            anchor=tk.W,
        )
        self.project_label.grid(row=0, column=1, sticky=tk.EW, padx=12)

        right_frame = ttk.Frame(toolbar_frame)
        right_frame.grid(row=0, column=2, sticky=tk.E)
        self.settings_btn = ttk.Button(right_frame, text="设置", command=self.open_settings)
        self.settings_btn.pack(side=tk.RIGHT, padx=(5, 0))
        self.save_status_label = ttk.Label(right_frame, text="保存: 未保存")
        self.save_status_label.pack(side=tk.RIGHT, padx=(0, 12))
        self.model_label = ttk.Label(right_frame, text="", width=24, anchor=tk.E)
        self.model_label.pack(side=tk.RIGHT, padx=(0, 12))
        self._create_term_toolbar(toolbar_frame)

    def _create_term_toolbar(self, parent):
        """Keep the mode and its details entry adjacent above the work area."""
        self.term_consistency_btn = None
        availability = getattr(self, "feature_availability", None)
        if availability is None or not availability.term_consistency_visible:
            return
        self.term_toolbar = ttk.Frame(parent, padding=(0, 8, 0, 0))
        self.term_toolbar.grid(row=1, column=0, columnspan=3, sticky=tk.EW)
        self.term_consistency_btn = ttk.Checkbutton(
            self.term_toolbar,
            text="AI自动保持术语一致",
            style="Control.TCheckbutton",
            variable=self._term_consistency_state_var,
            command=self._on_term_consistency_toggled,
            takefocus=True,
        )
        self.term_consistency_btn.pack(side=tk.LEFT)
        self.auto_glossary_btn = ttk.Button(
            self.term_toolbar,
            text="自动术语表",
            style="Control.TButton",
            command=self.open_auto_glossary,
            takefocus=True,
        )
        self.auto_glossary_btn.pack(side=tk.LEFT, padx=(12, 0))
        self.automatic_glossary_card = GlossaryStatusCard(parent)
        self.automatic_glossary_card.grid(row=2, column=0, columnspan=3, sticky=tk.EW, pady=(8, 0))
        self.automatic_glossary_card.grid_remove()

    def create_menu(self):
        menu_bar = tk.Menu(self.root)
        file_menu = tk.Menu(menu_bar, tearoff=0)
        file_menu.add_command(
            label="导入文件", accelerator="Ctrl+O", command=lambda: self.file_importer.import_file()
        )
        file_menu.add_command(
            label="粘贴文本", command=lambda: self.file_importer.import_clipboard()
        )
        file_menu.add_command(
            label="保存译文",
            accelerator="Ctrl+S",
            command=lambda: self.translation_controller.save_translation(),
        )
        export_menu = tk.Menu(file_menu, tearoff=0)
        export_menu.add_command(
            label="导出对照文件", command=lambda: self.translation_controller.export_comparison()
        )
        export_menu.add_command(
            label="导出 EPUB", command=lambda: self.translation_controller.export_epub_file()
        )
        export_menu.add_command(
            label="导出双语 EPUB",
            command=lambda: self.translation_controller.export_bilingual_epub_file(),
        )
        self._export_menu = export_menu
        self._bilingual_export_action_index = export_menu.index("end")
        file_menu.add_cascade(label="导出", menu=export_menu)
        menu_bar.add_cascade(label="文件", menu=file_menu)

        edit_menu = tk.Menu(menu_bar, tearoff=0)
        edit_menu.add_command(label="撤销", accelerator="Ctrl+Z", command=self.undo)
        edit_menu.add_command(label="重做", accelerator="Ctrl+Y", command=self.redo)
        edit_menu.add_separator()
        edit_menu.add_command(label="查找", accelerator="Ctrl+F", command=self.focus_search)
        edit_menu.add_command(
            label="编辑当前行", accelerator="F2", command=self.open_context_editor
        )
        edit_menu.add_command(label="清空选中译文", command=self.clear_selected_translations)
        edit_menu.add_command(
            label="翻译选中行",
            command=self._translate_selected_rows_with_lease,
        )
        menu_bar.add_cascade(label="编辑", menu=edit_menu)

        self.project_menu = tk.Menu(menu_bar, tearoff=0)
        # P1-10：主命令收敛——工具栏的 translate_btn 是单一上下文主动作
        # （refresh_action_state 按 文档/API/待翻译 状态动态切换文案与命令）。
        # 菜单里的 F5/F6 是该主动作两个子分支（开始新翻译 / 继续暂停后翻译）
        # 的显式入口，复用同一组 controller 方法，避免新增平行命令。
        self.project_menu.add_command(
            label="翻译未完成行", accelerator="F5", command=self._run_primary_action
        )
        self.project_menu.add_command(
            label="继续翻译", accelerator="F6", command=self._continue_translation
        )
        self.project_menu.add_command(label="运行质检", command=self.run_quality_check)
        self.project_menu.add_command(label="查看最近报告", command=self.open_quality_window)
        self.project_menu.add_command(
            label="图片翻译...", command=lambda: self.image_handler.start_image_translation()
        )
        self.project_menu.add_command(label="图片结果…", command=self.open_image_review_window)
        self._project_ai_image_action_index = self.project_menu.index("end")
        menu_bar.add_cascade(label="项目", menu=self.project_menu)

        tools_menu = tk.Menu(menu_bar, tearoff=0)
        tools_menu.add_command(label="批量翻译队列...", command=self.open_concurrent)
        tools_menu.add_command(label="术语库", command=self.open_glossary)
        tools_menu.add_command(label="系列术语库…", command=self.open_series_window)
        tools_menu.add_command(label="本书术语复检", command=self.run_book_term_recheck)
        tools_menu.add_command(label="本书预算控制…", command=self.configure_book_budget)
        tools_menu.add_command(label="本书请求明细与对账…", command=self.open_usage_details)
        # §4.1.1：显式保存并让出写占用，让队列任务继续。
        tools_menu.add_command(
            label="保存并让出书籍写入权限…", command=self.save_and_yield_book_write
        )
        availability = getattr(self, "feature_availability", None)
        if availability is not None and availability.term_consistency_visible:
            tools_menu.add_command(
                label="重试选中行的术语补修…", command=self.retry_selected_term_repairs
            )
            tools_menu.add_command(
                label="恢复未完成的术语撤销…", command=self.recover_pending_term_inverse
            )
            tools_menu.add_command(label="设为本书术语…", command=self.set_selected_book_term)
            tools_menu.add_separator()
            tools_menu.add_command(label="补充术语修复", command=self.run_term_consistency_repair)
            tools_menu.add_command(
                label="应用待应用的人工术语片段…",
                command=self.apply_pending_manual_term_patches,
            )
            tools_menu.add_command(
                label="保留此处译法…（行例外）", command=self.keep_selected_row_terms
            )
            tools_menu.add_command(
                label="按继承规则补修…", command=self.preview_inherited_rule_repair
            )
            tools_menu.add_command(
                label="标注译文语言…", command=self.annotate_translation_language
            )
            tools_menu.add_command(
                label="按行号范围标注语言…", command=self.annotate_translation_language_range
            )
            tools_menu.add_command(label="撤销语言标注…", command=self.undo_language_annotation)
            tools_menu.add_command(label="重做语言标注…", command=self.redo_language_annotation)
            tools_menu.add_command(label="术语同步历史…", command=self.show_term_sync_history)
            tools_menu.add_command(label="停止术语同步", command=self.stop_term_sync)
            tools_menu.add_command(label="撤销本次术语同步…", command=self.undo_term_sync_group)
            tools_menu.add_command(label="重做本次术语同步…", command=self.redo_term_sync_group)
            tools_menu.add_separator()
            tools_menu.add_command(label="恢复新版备份…", command=self.restore_book_backup)
            tools_menu.add_command(
                label="关联已有书籍…", command=lambda: self.file_importer.associate_existing_book()
            )
            tools_menu.add_command(
                label="作为外部修改导入…", command=self.import_external_book_changes
            )
            tools_menu.add_command(
                label="导出旧版兼容副本…", command=self.export_legacy_compatible_copy
            )
        tools_menu.add_separator()
        tools_menu.add_command(label="设置", command=self.open_settings)
        menu_bar.add_cascade(label="工具", menu=tools_menu)

        help_menu = tk.Menu(menu_bar, tearoff=0)
        help_menu.add_command(label="新手指导", command=self.open_onboarding)
        help_menu.add_separator()
        help_menu.add_command(label="支持作者", command=self.open_support_dialog)
        menu_bar.add_cascade(label="帮助", menu=help_menu)
        self.root.config(menu=menu_bar)

    def create_work_area(self, parent):
        self._work_frame = ttk.LabelFrame(parent, text="翻译内容对照表", padding=5)
        self._work_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 10))
        work_frame = self._work_frame

        review_bar = ttk.Frame(work_frame)
        review_bar.pack(fill=tk.X, pady=(0, 5))
        ttk.Label(review_bar, text="筛选:").pack(side=tk.LEFT)
        self.review_filter = ttk.Combobox(
            review_bar,
            textvariable=self._review_filter_var,
            values=("全部", "未翻译", "手工修改", "质检问题"),
            state="readonly",
            width=11,
        )
        self.review_filter.pack(side=tk.LEFT, padx=(4, 12))
        self.review_filter.bind("<<ComboboxSelected>>", lambda _event: self.apply_review_filter())
        ttk.Label(review_bar, text="搜索:").pack(side=tk.LEFT)
        self.search_entry = ttk.Entry(review_bar, textvariable=self._search_var, width=28)
        self.search_entry.pack(side=tk.LEFT, padx=(4, 4))
        self.search_entry.bind("<Return>", lambda _event: self.find_next())
        ttk.Checkbutton(review_bar, text="区分大小写", variable=self._search_case_var).pack(
            side=tk.LEFT
        )
        ttk.Checkbutton(review_bar, text="正则", variable=self._search_regex_var).pack(side=tk.LEFT)
        ttk.Button(review_bar, text="上一个", command=lambda: self.find_next(reverse=True)).pack(
            side=tk.RIGHT
        )
        ttk.Button(review_bar, text="下一个", command=self.find_next).pack(
            side=tk.RIGHT, padx=(0, 4)
        )

        self.empty_state = ttk.Frame(work_frame, padding=12)
        ttk.Label(self.empty_state, text="导入内容后即可开始翻译", font=FONT_APP_BOLD).pack(
            pady=(4, 8)
        )
        empty_actions = ttk.Frame(self.empty_state)
        empty_actions.pack()
        ttk.Button(
            empty_actions, text="导入文件", command=lambda: self.file_importer.import_file()
        ).pack(side=tk.LEFT, padx=4)
        ttk.Button(
            empty_actions, text="粘贴文本", command=lambda: self.file_importer.import_clipboard()
        ).pack(side=tk.LEFT, padx=4)
        ttk.Button(empty_actions, text="打开最近项目", command=self.open_recent_project).pack(
            side=tk.LEFT, padx=4
        )
        self.empty_state.pack(fill=tk.X, pady=(4, 8))

        table_container = ttk.Frame(work_frame)
        table_container.pack(fill=tk.BOTH, expand=True)

        columns = ("line_number", "source_text", "target_text")
        self.translation_table = ttk.Treeview(
            table_container,
            columns=columns,
            show="headings",
            selectmode="extended",
            # The table expands into all remaining space.  A smaller requested
            # row count keeps the complete footer visible on high-DPI displays.
            height=5,
        )
        self.translation_table.heading("line_number", text="行号")
        self.translation_table.heading("source_text", text="原文")
        self.translation_table.heading("target_text", text="译文")
        self.translation_table.column(
            "line_number", width=60, minwidth=50, anchor="center", stretch=False
        )
        self.translation_table.column("source_text", width=400, minwidth=200, anchor="w")
        self.translation_table.column("target_text", width=400, minwidth=200, anchor="w")

        vsb = ttk.Scrollbar(
            table_container, orient="vertical", command=self.translation_table.yview
        )
        hsb = ttk.Scrollbar(
            table_container, orient="horizontal", command=self.translation_table.xview
        )
        self.translation_table.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.translation_table.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_container.grid_rowconfigure(0, weight=1)
        table_container.grid_columnconfigure(0, weight=1)

        # 单元格编辑
        self._cell_editor = TableCellEditor(
            self.translation_table,
            editable_columns={1, 2},
            on_save=self._on_cell_edited,
            notify_unchanged_columns={2},
        )
        self.translation_table.bind("<Double-Button-1>", self._cell_editor.on_double_click)
        self.translation_table.bind("<F2>", lambda _event: self.open_context_editor())

        # P2-1：补齐键盘等价路径，避免操作只能依赖双击和右键
        # Enter：打开上下文编辑器（与 F2 等价，符合桌面列表交互直觉）
        self.translation_table.bind("<Return>", lambda _event: self.open_context_editor())
        # Shift+F10 与 Menu 键：等价于右键，弹出上下文菜单
        self.translation_table.bind("<Shift-F10>", self._show_context_menu_from_keyboard)
        self.translation_table.bind("<App>", self._show_context_menu_from_keyboard)
        # Delete：清空选中行译文（多选时弹确认，避免误删）
        self.translation_table.bind("<Delete>", lambda _event: self.clear_selected_translations())

        # 右键菜单（由 TranslationController 管理）
        self.translation_table.bind(
            "<Button-3>", lambda e: self.translation_controller.show_context_menu(e)
        )

        self.setup_table_styles()

    def setup_table_styles(self):
        """P2-2：通过 theme.apply_theme 统一应用 token、named font 和对比度。

        “界面字号”不再只更新 Treeview：``apply_theme`` 会把 named font
        ``AppFont`` 注册到 ttk.Style 默认 widget，后续 ``update_font_size``
        通过 nametofont 即可全局生效。
        """
        style = ttk.Style()
        font_family = self.config_manager.get_app_config().get("ui_font_family", "TkDefaultFont")
        font_size = self.config_manager.get_app_config().get("ui_font_size", 10)
        apply_theme(style, font_family=font_family, font_size=font_size)

    def create_control_panel(self, parent):
        self.control_panel = control_frame = ttk.Frame(parent, padding=(0, 8, 0, 4))
        control_frame.pack(fill=tk.X)

        self.translation_action_row = action_row = WrappingRow(control_frame)
        action_row.pack(fill=tk.X, pady=(0, 8))
        action_row.add(ttk.Label(action_row, text="文本翻译", style="Control.Title.TLabel"))

        self.start_translation_btn = tk.Button(
            action_row,
            text="开始翻译",
            font=FONT_APP_BOLD,
            padx=12,
            pady=5,
            relief=tk.FLAT,
            borderwidth=1,
            highlightthickness=2,
            highlightbackground=COLORS["surface"],
            highlightcolor=COLORS["focus_ring"],
            disabledforeground=COLORS["muted"],
            **accent_button_options(),
            state=tk.DISABLED,
            command=self._run_primary_action,
        )
        action_row.add(self.start_translation_btn)
        # 主翻译入口会随上下文切换文案；保留旧属性名供控制器兼容使用。
        self.translate_btn = self.start_translation_btn
        self.retranslate_btn = ttk.Button(
            action_row,
            text="重新翻译",
            style="Control.TButton",
            state=tk.DISABLED,
            command=self._retranslate_all,
        )
        action_row.add(self.retranslate_btn)
        self.continue_btn = ttk.Button(
            action_row, text="继续翻译", style="Control.TButton", command=self._continue_translation
        )
        action_row.add(self.continue_btn)
        self.stop_btn = ttk.Button(
            action_row,
            text="停止",
            style="Control.TButton",
            state=tk.DISABLED,
            command=self._stop_translation_with_lease,
        )
        action_row.add(self.stop_btn)

        self.long_context_btn = ttk.Button(
            action_row,
            text="超长上下文翻译",
            style="Control.TButton",
            state=tk.DISABLED,
            command=self._start_long_context_translation,
        )
        action_row.add(self.long_context_btn)

        self.small_model_mode_btn = ttk.Checkbutton(
            action_row,
            text="小模型（逐行）",
            style="Control.TCheckbutton",
            variable=self._small_model_mode_var,
            command=self._on_small_model_mode_changed,
        )
        action_row.add(self.small_model_mode_btn)

        right_control = ttk.Frame(action_row)
        action_row.add(right_control)
        self.ai_image_translate_btn = ttk.Button(
            right_control,
            text="图片翻译...",
            style="Control.TButton",
            command=lambda: self.image_handler.start_image_translation(),
        )
        self.ai_image_translate_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.export_epub_btn = ttk.Button(
            right_control,
            text="导出 EPUB",
            style="Control.TButton",
            command=lambda: self.translation_controller.export_epub_file(),
        )
        self.export_epub_btn.pack(side=tk.LEFT, padx=(0, 8))
        self.more_actions_menu = tk.Menu(right_control, tearoff=0)
        self.more_actions_menu.add_command(label="运行质检", command=self.run_quality_check)
        self.more_actions_menu.add_command(label="查看最近报告", command=self.open_quality_window)
        self.more_actions_menu.add_command(
            label="图片翻译...", command=lambda: self.image_handler.start_image_translation()
        )
        self._ai_image_action_index = self.more_actions_menu.index("end")
        self.more_actions_menu.add_separator()
        self.more_actions_menu.add_command(
            label="导出对照文件", command=lambda: self.translation_controller.export_comparison()
        )
        self.more_actions_menu.add_command(
            label="导出 EPUB", command=lambda: self.translation_controller.export_epub_file()
        )
        self._epub_action_index = self.more_actions_menu.index("end")
        self.more_actions_menu.add_command(
            label="导出双语 EPUB",
            command=lambda: self.translation_controller.export_bilingual_epub_file(),
        )
        self._bilingual_epub_action_index = self.more_actions_menu.index("end")
        ttk.Menubutton(
            right_control, text="更多操作", menu=self.more_actions_menu, style="Control.TMenubutton"
        ).pack(side=tk.LEFT)

        progress_row = ttk.Frame(control_frame)
        progress_row.pack(fill=tk.X)
        ttk.Label(progress_row, text="文本进度").pack(side=tk.LEFT, padx=(0, 8))
        self.progress_var = tk.DoubleVar()
        self.progress_bar = ttk.Progressbar(
            progress_row, variable=self.progress_var, maximum=100, length=200
        )
        self.progress_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.task_summary_label = ttk.Label(progress_row, text="", width=20)
        self.task_summary_label.pack(side=tk.LEFT, padx=(12, 16))
        ttk.Label(progress_row, text="图片进度").pack(side=tk.LEFT, padx=(0, 8))
        self.image_progress_label = ttk.Label(progress_row, text="待机", width=12)
        self.image_progress_label.pack(side=tk.LEFT)

    def _create_term_settings_panel(self, parent):
        """Build advanced options only inside the automatic-glossary window."""
        self.term_sync_panel = card = ttk.Frame(
            parent, style="Term.TFrame", padding=12, relief=tk.SOLID, borderwidth=1
        )
        card.pack(fill=tk.X, pady=(0, 8))
        header = WrappingRow(card, style="Term.TFrame")
        header.pack(fill=tk.X)
        header.add(ttk.Label(header, text="自动保持术语一致", style="Term.Title.TLabel"))
        self.term_details_toggle = header.add(
            ttk.Checkbutton(
                header,
                text="启用术语一致性（预览）"
                if self.feature_availability.preview_notice
                else "启用术语一致性",
                style="Term.Toggle.TCheckbutton",
                variable=self._term_consistency_state_var,
                command=self._on_term_consistency_toggled,
                takefocus=True,
            )
        )
        self.manual_patch_permission_btn = header.add(
            ttk.Checkbutton(
                header,
                text="允许自动修补人工行片段",
                style="Term.TCheckbutton",
                variable=self._manual_patch_permission_var,
                command=self._on_manual_patch_permission_toggled,
                takefocus=True,
            )
        )
        self.term_status_label = ttk.Label(
            card, textvariable=self._term_status_text, style="Term.TLabel", wraplength=600
        )
        self.term_status_label.pack(fill=tk.X, pady=(4, 0))
        self.term_availability_label = ttk.Label(
            card,
            textvariable=self._term_availability_text,
            style="Term.Hint.TLabel",
            wraplength=600,
        )
        self.term_availability_label.pack(fill=tk.X, pady=(4, 0))
        self.term_action_row = actions = WrappingRow(card, style="Term.TFrame")
        actions.pack(fill=tk.X, pady=(8, 0))
        self.term_pending_btn = actions.add(
            ttk.Button(
                actions,
                text="查看待处理",
                style="Control.TButton",
                command=self.show_pending_term_work,
            )
        )
        self.term_retry_btn = actions.add(
            ttk.Button(
                actions,
                text="重试选中行",
                style="Control.TButton",
                command=self.retry_selected_term_repairs,
            )
        )
        self.term_history_btn = actions.add(
            ttk.Button(
                actions,
                text="同步历史",
                style="Control.TButton",
                command=self.show_term_sync_history,
            )
        )
        self.term_stop_btn = actions.add(
            ttk.Button(
                actions, text="停止同步", style="Control.TButton", command=self.stop_term_sync
            )
        )
        self.term_cost_label = ttk.Label(
            card,
            text="必要的术语重译会调用 API 并产生费用；可随时停止同步。",
            style="Term.Hint.TLabel",
            wraplength=600,
        )
        self.term_cost_label.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(
            parent,
            text="导入前仅作预选，导入后按本书保存。重试前请先在主界面选择需要处理的译文行。",
            style="Term.Hint.TLabel",
            wraplength=600,
            padding=12,
        ).pack(fill=tk.X)
        card.bind("<Configure>", self._resize_term_sync_panel, add="+")
        self._update_term_control_states()

    def _resize_term_sync_panel(self, event):
        # Wrap long pause/error messages inside the card instead of growing the window.
        width = max(120, event.width - 28)
        for label in (self.term_status_label, self.term_availability_label, self.term_cost_label):
            label.configure(wraplength=width)

    def create_status_bar(self, parent):
        status_frame = ttk.Frame(parent)
        status_frame.pack(fill=tk.X)
        # 字数统计：紧凑显示在状态栏最左端（界面左下角），不额外占用布局行。
        self.word_count_var = tk.StringVar(value="字数 原文 0 / 译文 0")
        self.word_count_label = ttk.Label(
            status_frame,
            textvariable=self.word_count_var,
            relief=tk.SUNKEN,
            width=26,
            anchor=tk.W,
        )
        self.word_count_label.pack(side=tk.LEFT, padx=(0, 4))
        self.status_label = ttk.Label(status_frame, text="就绪", relief=tk.SUNKEN)
        self.status_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.api_status_label = ttk.Label(status_frame, text="API: 未配置", relief=tk.SUNKEN)
        self.api_status_label.pack(side=tk.RIGHT, padx=(5, 0))

    # ── 绑定 & 回调 ────────────────────────────────────

    def setup_bindings(self):
        self.root.bind("<F5>", lambda e: self._run_primary_action())
        self.root.bind("<F6>", lambda e: self._continue_translation())
        shortcuts = {
            "o": lambda: self.file_importer.import_file(),
            "s": lambda: self.translation_controller.save_translation(),
            "f": self.focus_search,
            "z": self.undo,
            "y": self.redo,
        }
        for key, command in shortcuts.items():
            self.root.bind(f"<Control-{key}>", lambda _event, action=command: action())
            self.root.bind(f"<Command-{key}>", lambda _event, action=command: action())
        # macOS convention for redo; Windows/Linux keep Ctrl+Y above.
        self.root.bind("<Command-Shift-Z>", lambda _event: self.redo())

    def _on_cell_edited(self, item_id, col_idx, old_value, new_value):
        """P0-2：人工编辑写回唯一模型。

        TableCellEditor 不再直接修改 Treeview，而是通过此回调提交 edit command。
        _apply_cell_value 同时更新 Treeview 和 TranslationDocument，
        确保模型与视图保持一致，避免已编辑内容按旧值保存或导出。
        """
        self._apply_cell_value(item_id, col_idx, new_value, source="user_edit")

    # ── 表格数据操作 ───────────────────────────────────

    def load_data_to_table(self, source_lines, target_lines=None):
        # P0-4：替换文档前使翻译控制器的当前 run_id 失效，
        # 防止旧翻译任务的迟到事件写入新文档的行索引。
        if hasattr(self, "translation_controller"):
            self.translation_controller.invalidate_session()
        self._reset_quality_state_for_document_change()

        self._table_load_generation += 1
        generation = self._table_load_generation
        if self._table_load_after_id is not None:
            try:
                self.root.after_cancel(self._table_load_after_id)
            except Exception:
                pass
            self._table_load_after_id = None

        existing_items = self.translation_table.get_children()
        if existing_items:
            self.translation_table.delete(*existing_items)
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._manually_edited_items.clear()
        self._hidden_items.clear()
        self._quality_issue_items = None
        self._usage_statistics = UsageStatistics()
        self._last_usage_snapshot = {}
        # P2-4：行值缓存随表格清空一起重置。
        # getattr 兜底——部分测试用 MainWindow.__new__ 跳过 __init__，
        # 此时 _row_values_cache 未初始化（load_data_to_table 是它们的入口）。
        cache = getattr(self, "_row_values_cache", None)
        if cache is not None:
            cache.clear()
        self._all_items.clear()
        # PERF §7.5 步骤2：同步重置表格适配器（item ID 映射）。
        self._table_adapter.reset()

        # Work on copies: callers retain ownership of their parsed content.
        source_lines = list(source_lines)
        while source_lines and not source_lines[-1].strip():
            source_lines.pop()

        target_lines = list(target_lines) if target_lines is not None else []
        while len(target_lines) > len(source_lines) and not target_lines[-1].strip():
            target_lines.pop()

        while len(target_lines) < len(source_lines):
            target_lines.append("")
        if len(target_lines) > len(source_lines):
            target_lines = target_lines[: len(source_lines)]

        # PERF §7.5 步骤2：导入时同时填充模型（唯一真相来源）。
        # Treeview 分块加载在 _load_table_chunk 中追加 item ID 到适配器。
        # FileImporter 已将导入内容写入共享文档模型；直接调用此方法的旧
        # 调用方仍需更新模型，但相同内容不重复递增 version。
        if (
            self._document.source_lines() != source_lines
            or self._document.target_lines() != target_lines
        ):
            self._document.replace(source_lines, target_lines)

        # A successful import starts a clean session. Clear UI/autosave dirty
        # flags left by the previous document after the replacement is ready.
        self._unsaved_edits = False
        autosave = getattr(self, "_autosave", None)
        if autosave is not None:
            try:
                autosave.mark_clean()
            except Exception as exc:
                logger.debug("重置导入前的自动保存状态失败: %s", exc)
        session = getattr(getattr(self, "file_importer", None), "session", None)
        if session is not None:
            session.mark_clean()

        # 新手指导：确认非空内容后通知导入完成事件。空内容不完成本步骤。
        onboarding = getattr(self, "onboarding", None)
        if onboarding is not None and source_lines:
            onboarding.notify("content_loaded", count=len(source_lines))

        self._table_loading = True
        if hasattr(self, "start_translation_btn"):
            self.start_translation_btn.config(state=tk.DISABLED)
        self.translate_btn.config(text="正在加载", state=tk.DISABLED)
        self.continue_btn.config(state=tk.DISABLED)
        self.update_status(f"正在加载 0/{len(source_lines)} 行")
        source_path = getattr(getattr(self, "file_importer", None), "current_source_path", None)
        self._load_table_chunk(source_lines, target_lines, 0, generation, source_path)

    def _load_table_chunk(self, source_lines, target_lines, start, generation, source_path):
        if generation != self._table_load_generation:
            return

        chunk_size = 250
        end = min(start + chunk_size, len(source_lines))
        for i in range(start, end):
            source = source_lines[i]
            line_num = i + 1
            target = target_lines[i] if i < len(target_lines) else ""
            item = self.translation_table.insert(
                "",
                "end",
                values=(line_num, source, target),
                tags=("evenrow" if i % 2 == 0 else "oddrow",),
            )
            self._all_items.append(item)
            # P2-4：填充行值缓存，apply_review_filter 直接读缓存
            self._row_values_cache[item] = (source, target)
            # PERF §7.5 步骤2：同步维护适配器的行号→item ID 映射。
            self._table_adapter.append_item(item)

        if end < len(source_lines):
            self.update_status(f"正在加载 {end}/{len(source_lines)} 行")
            self._table_load_after_id = self.root.after(
                1,
                lambda: self._load_table_chunk(
                    source_lines, target_lines, end, generation, source_path
                ),
            )
            return

        self._table_load_after_id = None
        self._table_loading = False
        self.translation_table.tag_configure("evenrow", background=COLORS["row_even"])
        self.translation_table.tag_configure("oddrow", background=COLORS["row_odd"])
        self.project_label.config(
            text=source_path.name if source_path else f"临时文本 ({len(source_lines)} 行)"
        )
        if source_path:
            self._remember_recent_file(source_path)
        if source_lines:
            self.empty_state.pack_forget()
        self._set_save_status("已加载")
        self.continue_btn.config(state=tk.NORMAL)
        self.refresh_action_state()
        self._refresh_word_count()

    # ── 校对工作流 ────────────────────────────────────

    def _record_edit(
        self,
        item_id,
        col_idx,
        old_value,
        new_value,
        *,
        before_state=None,
        before_revisions=None,
        source: EditSource = "user_edit",
    ):
        if old_value == new_value:
            return
        row_index = self._row_index_of(item_id)
        if row_index is None:
            return
        row = self._document.row(row_index)
        command = CellEditCommand(
            source=source,
            row_id=row.row_id,
            column=col_idx,
            old_value=old_value,
            new_value=new_value,
            metadata_revision=row.metadata_revision,
            edit_revision=row.edit_revision if before_state is not None else -1,
            before_state=before_state,
            after_state=self._capture_cell_state(row) if before_state is not None else None,
            before_revisions=before_revisions,
            after_revisions=(row.edit_revision, row.metadata_revision)
            if before_state is not None
            else None,
        )
        self._undo_stack.append(command)
        self._undo_stack = self._undo_stack[-200:]
        self._redo_stack.clear()

    def _apply_cell_command(
        self,
        command: CellEditCommand,
        *,
        target_value: str,
        expected_current: str,
        source,
    ) -> bool:
        """按稳定身份应用单元格命令；行身份/当前值/语言版本已变化时拒绝恢复。"""
        self._cell_command_conflict = ""
        index = self._row_index_of_row_id(command.row_id)
        if index < 0:
            self._cell_command_conflict = "该行已不存在"
            self.update_status("该行已不存在，未恢复本次编辑")
            return False
        row = self._document.row(index)
        current = row.target if command.is_target else row.source
        if current != expected_current:
            self._cell_command_conflict = "该行内容已变化"
            # 行内容已被其他操作修改：保留现状，不写回旧文本/旧语言。
            self.update_status("该行内容已变化，未恢复本次编辑以避免覆盖")
            return False
        if (command.is_target or command.before_state is not None) and (
            row.metadata_revision != command.metadata_revision
        ):
            self._cell_command_conflict = "该行语言元数据已变化"
            self.update_status("该行语言元数据已变化，未恢复本次编辑")
            return False
        if command.edit_revision >= 0 and row.edit_revision != command.edit_revision:
            self._cell_command_conflict = "该行编辑版本已变化"
            self.update_status("该行编辑版本已变化，未恢复本次编辑")
            return False
        item_id = self._table_adapter.item_id(index)
        if item_id is None:
            return False
        state = command.before_state if source == "cell_undo" else command.after_state
        return self._apply_cell_value(
            item_id, command.column, target_value, source=source, record=False, restore_state=state
        )

    @staticmethod
    def _capture_cell_state(row):
        from ..application.cell_edit_stack import CellRowState

        return CellRowState.capture(row)

    def _cell_command_receipt(self, command, *, before):
        from dataclasses import replace

        if command.before_state is None:
            return command
        row = self._document.row(self._row_index_of_row_id(command.row_id))
        revisions = (row.edit_revision, row.metadata_revision)
        return replace(
            command,
            edit_revision=row.edit_revision,
            metadata_revision=row.metadata_revision,
            before_revisions=revisions if before else command.before_revisions,
            after_revisions=command.after_revisions if before else revisions,
        )

    def _rebase_cell_stack(self, stack, restored_command, *, undone):
        row_id = restored_command.row_id
        index = next((i for i in range(len(stack) - 1, -1, -1) if stack[i].row_id == row_id), -1)
        if index < 0:
            return
        command = stack[index]
        expected = command.after_state if undone else command.before_state
        edge = command.after_revisions if undone else command.before_revisions
        restored_edge = (
            restored_command.before_revisions if undone else restored_command.after_revisions
        )
        if expected is None or edge is None or edge != restored_edge:
            return
        row = self._document.row(self._row_index_of_row_id(row_id))
        if self._capture_cell_state(row) == expected:
            stack[index] = self._cell_command_receipt(command, before=not undone)

    def _row_index_of_row_id(self, row_id: str) -> int:
        return self._document.find_row_index(row_id)

    def _apply_cell_value(
        self, item_id, col_idx, value, *, source, record=True, restore_state=None
    ):
        from typing import get_args

        from ..application.cell_edit_stack import EditSource

        if source not in get_args(EditSource):
            raise ValueError(f"未知编辑来源：{source}")
        values = list(self.translation_table.item(item_id, "values"))
        if not values or col_idx >= len(values):
            return False
        old_value = values[col_idx]
        row_index = self._row_index_of(item_id)
        before_state = (
            self._capture_cell_state(self._document.row(row_index))
            if record and row_index is not None
            else None
        )
        before_revisions = (
            (
                self._document.row(row_index).edit_revision,
                self._document.row(row_index).metadata_revision,
            )
            if record and row_index is not None
            else None
        )
        if (
            old_value == value
            and restore_state is None
            and not (col_idx == 2 and source == "user_edit")
        ):
            return False
        if not self._acquire_book_write_lease("编辑"):
            return False
        values[col_idx] = value
        self.translation_table.item(item_id, values=values)
        # P2-4：同步更新行值缓存，保持 apply_review_filter 读到最新值
        if col_idx in (1, 2):
            cached = self._row_values_cache.get(item_id)
            if cached is None:
                source_text = values[1] if len(values) > 1 else ""
                target_text = values[2] if len(values) > 2 else ""
                self._row_values_cache[item_id] = (str(source_text), str(target_text))
            else:
                source_text, target_text = cached
                if col_idx == 1:
                    self._row_values_cache[item_id] = (str(value), target_text)
                else:
                    self._row_values_cache[item_id] = (source_text, str(value))
        # PERF §7.4/§7.5 步骤5：人工编辑同时更新文档模型，
        # 保持模型与 Treeview 一致。撤销/重做也走此路径。
        row_index = self._row_index_of(item_id)
        if row_index is not None:
            if restore_state is not None:
                row = self._document.row(row_index)
                changed = self._document.restore_cell_state(
                    row_index,
                    restore_state,
                    edit_revision=row.edit_revision,
                    metadata_revision=row.metadata_revision,
                )
            elif col_idx == 2:
                # 撤销/重做/程序写回保持该行原有手工标记，不把机器行变成人工行。
                existing = self._document.row(row_index)
                changed = self._document.update_target(
                    row_index,
                    value,
                    manually_edited=True if source == "user_edit" else existing.manually_edited,
                )
            elif col_idx == 1:
                changed = self._document.update_source(row_index, value)
            else:
                changed = old_value != value
            if not changed:
                return False
        if record:
            self._record_edit(
                item_id,
                col_idx,
                old_value,
                value,
                before_state=before_state,
                before_revisions=before_revisions,
                source=source,
            )
        if row_index is not None and not self._document.row(row_index).manually_edited:
            self._manually_edited_items.discard(item_id)
        else:
            self._manually_edited_items.add(item_id)
        # P0-3：dirty 状态独立于 target_path 与 autosave。
        # 剪贴板会话没有 target_path，但人工编辑仍需进入关闭保护，
        # 因此这里无条件标记未保存，再让 _schedule_save_to_target 决定是否触发后台写入。
        self._unsaved_edits = True
        session = getattr(getattr(self, "file_importer", None), "session", None)
        if session is not None:
            session.mark_dirty()
        self._schedule_save_to_target()
        self.refresh_action_state()
        if col_idx in (1, 2):
            self._schedule_word_count_refresh()
        if row_index is not None:
            self._notify_quality_context_changed(row_index)
        else:
            self._notify_quality_context_changed()
        # 只有真实人工编辑译文才可能学习术语；撤销/重做/程序写回不学习。
        if source == "user_edit" and col_idx == 2 and old_value != value and row_index is not None:
            self._on_manual_target_edit(row_index, old_value, value)
        return True

    def _on_manual_target_edit(self, row_index: int, old_value: str, new_value: str) -> None:
        """模式启用时把人工改词映射为本书规则并安排同步（§6）。"""
        availability = getattr(self, "feature_availability", None)
        if availability is None or not availability.allows_manual_learning:
            return
        store = self._book_glossary_store_for_state()
        if store is None:
            return
        document = store.load()
        if document is None or not document.consistency.enabled:
            return
        try:
            self._ensure_term_storage_writable()
        except Exception as exc:
            self.update_status(f"正文编辑已保留，术语学习暂停：{exc}")
            return
        row = self._document.row(row_index)
        language = row.target_language
        if not language:
            self.update_status("译文语言未知：请先显式标注语言，再确认术语变更。")
            return
        from ..application.book_state_mutation import (
            ORIGIN_USER_EDIT,
            BookStateMutation,
            merge_term_change,
        )
        from ..application.glossary_edit_learning import propose_term_changes
        from ..application.term_rule_changes import prepare_rule_transition
        from ..domain.book_consistency import PendingSyncChange
        from ..domain.glossary import GlossaryRule

        rules = self._effective_glossary_rules(language)
        source_line = self._document.row(row_index).source
        proposal = propose_term_changes(
            source_line=source_line,
            old_target=old_value,
            new_target=new_value,
            language=language,
            rules=rules,
        )
        if not proposal.proposals:
            if proposal.ambiguous:
                self.update_status(
                    "待确认术语映射：本次编辑无法唯一定位术语，请手动“设为本书术语”。"
                )
            return
        try:
            snapshot = self.config_manager.get_glossary()
            self._ensure_global_glossary_readable()
            global_rules = tuple(
                GlossaryRule.from_mapping(
                    item, default_target_language=str(snapshot.get("legacy_target_language", ""))
                )
                for item in snapshot["terms"]
            )
        except Exception as exc:
            self.update_status(f"正文编辑已保留，全局规则无法核验，术语学习暂停：{exc}")
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        mutation = BookStateMutation(store, runtime)
        import uuid

        from ..application.book_state_mutation import find_alias_rule
        from ..application.term_sync_history import MetadataRowChange, TermChangeGroupEntry

        history = self._term_sync_history()
        if history is None:
            self.update_status("撤销日志不可用，术语规则未修改。")
            return
        group_id = uuid.uuid4().hex
        command = self._undo_stack[-1] if self._undo_stack else None
        before_rules = []
        for item in proposal.proposals:
            found = find_alias_rule(document.entities, item.source, item.language)
            before_rules.append(found[1].to_dict() if found else {})
        group = TermChangeGroupEntry(
            group_id=group_id,
            created_at=_utc_now(),
            status="prepared",
            rule_changes=tuple(
                (x.source, x.language, x.old_target, x.new_target) for x in proposal.proposals
            ),
            rule_before=tuple(before_rules),
            source_language=language,
            edited_rows=(
                MetadataRowChange(
                    row_id=row.row_id,
                    index=row_index,
                    before_language=language,
                    after_language=language,
                    before_revision=row.metadata_revision,
                    after_revision=row.metadata_revision,
                    before_edit_revision=row.edit_revision - 1,
                    after_edit_revision=row.edit_revision,
                    before_target=old_value,
                    after_target=new_value,
                    edit_id=command.edit_id if command else "",
                    rule_keys=tuple(f"{x.source}\x1f{x.language}" for x in proposal.proposals),
                ),
            ),
        )
        try:
            history.record_group(group)
        except OSError as exc:
            self.update_status(f"术语日志未保存，规则未修改：{exc}")
            return
        rule_keys = [f"{item.source}\x1f{item.language}" for item in proposal.proposals]

        def transform(current):
            from ..application.book_state_mutation import BookStateConflict

            if self._effective_glossary_rules(language) != rules:
                raise BookStateConflict("有效规则已变化，请重新确认术语映射")
            updated = current
            for item in proposal.proposals:
                updated = merge_term_change(
                    updated,
                    source=item.source,
                    target=item.new_target,
                    language=item.language,
                    origin=ORIGIN_USER_EDIT,
                    operation_id=group_id,
                    match_mode=next(
                        rule.target_match_mode for rule in rules if rule.key == item.rule_key
                    ),
                    variants=tuple(
                        v
                        for rule in rules
                        if rule.key == item.rule_key
                        for v in rule.target_variants
                        if v not in (item.old_target, item.new_target)
                    ),
                    pending=PendingSyncChange(
                        rule_key=f"{item.source}\x1f{item.language}",
                        language=item.language,
                        retired_targets=(item.old_target,),
                        status="pending",
                        change_group=group_id,
                    ),
                )
            return prepare_rule_transition(
                current,
                updated,
                global_rules=global_rules,
                runtime=runtime,
                rows=self._term_rule_rows(),
                adopted_keys=tuple((item.source, item.language) for item in proposal.proposals),
            )

        try:
            mutation.commit(
                transform,
                expected_revision=document.revision,
                previous_snapshot_digest=runtime.latest_committed_digest() if runtime else "",
            )
        except Exception as exc:
            logger.error("保存人工术语学习失败: %s", exc)
            self.update_status(f"正文编辑已保留，术语未同步：{exc}")
            return
        from dataclasses import replace

        current = store.load()
        assert current is not None
        after_rules = []
        for item in proposal.proposals:
            found = find_alias_rule(current.entities, item.source, item.language)
            after_rules.append(found[1].to_dict() if found else {})
        effects = replace(group, rule_keys=tuple(rule_keys), rule_after=tuple(after_rules))
        history.record_group(effects)
        self._queue_term_group_completion(history, (effects,), self._document)
        self._link_last_cell_edit_to_group(group_id)
        self.update_status(
            "已更新本书术语，正在安排免费本地同步。"
            + (" 其余差异保留待确认，可手动“设为本书术语”。" if proposal.ambiguous else "")
        )
        self.root.after(0, self._on_book_rules_changed)

    def _link_last_cell_edit_to_group(self, group_id: str) -> None:
        if not self._undo_stack:
            return
        command = self._undo_stack[-1]
        if command.group_id or not command.is_target:
            return
        self._undo_stack[-1] = command.with_group(group_id)

    def _row_index_of(self, item_id) -> int | None:
        """根据 item ID 查找文档行号。"""
        lookup = getattr(getattr(self, "_table_adapter", None), "find_row_index", None)
        if callable(lookup):
            index = lookup(item_id)
            return index if isinstance(index, int) and index >= 0 else None
        try:
            return self._all_items.index(item_id)
        except ValueError:
            return None

    # ── 字数统计 ──────────────────────────────────────

    def _schedule_word_count_refresh(self) -> None:
        """延迟刷新字数统计。

        翻译流式预览/连续编辑会在短时间内触发大量更新，统一合并为
        一次全量计数，避免热路径反复遍历整篇文档。
        """
        if getattr(self, "word_count_var", None) is None:
            return
        # 已有排程则直接合并本次请求：流式翻译持续触发时保证每 300ms 最多统计一次。
        if getattr(self, "_word_count_after_id", None) is not None:
            return
        self._word_count_after_id = self.root.after(300, self._refresh_word_count)

    def _refresh_word_count(self) -> None:
        """统计原文/译文字数（不计空白字符），显示在左下角。"""
        self._word_count_after_id = None
        label_var = getattr(self, "word_count_var", None)
        if label_var is None:
            return
        # 优先读行值缓存：它与表格显示内容一致（含流式预览），且无需 Tcl 调用。
        cache = getattr(self, "_row_values_cache", None)
        if cache is not None:
            pairs = cache.values()
        else:
            document = getattr(self, "_document", None)
            if document is None:
                return
            pairs = (
                (document.row(i).source, document.row(i).target) for i in range(document.row_count)
            )

        source_chars = 0
        target_chars = 0
        for source, target in pairs:
            source_chars += sum(len(part) for part in str(source).split())
            target_chars += sum(len(part) for part in str(target).split())
        label_var.set(f"字数 原文 {source_chars:,} / 译文 {target_chars:,}")

    def _note_term_cell_undo(self, command, *, undone: bool) -> None:
        if not command.group_id:
            return
        # Cell undo/redo takes over this edit; it never renews an earlier sync grant.
        self._pause_term_cell_group(command.group_id)
        from dataclasses import replace

        history = self._term_sync_history()
        entry = history.find_group(command.group_id) if history else None
        index = self._row_index_of_row_id(command.row_id)
        if entry is None or history is None or index < 0:
            return
        row = self._document.row(index)
        changes = tuple(
            replace(
                c,
                cell_undone=undone,
                cell_revision=row.edit_revision,
                cell_metadata_revision=row.metadata_revision,
                after_edit_revision=c.after_edit_revision if undone else row.edit_revision,
            )
            if c.edit_id == command.edit_id
            else c
            for c in entry.edited_rows
        )
        updated = replace(entry, edited_rows=changes)
        history.record_group(updated)
        if entry.group_id in getattr(self, "_pending_term_groups", {}):
            self._queue_term_group_completion(history, (updated,), self._document)

    def _pause_term_cell_group(self, group_id: str) -> None:
        """Persist a group pause without stopping unrelated plans or requests."""
        from ..application.book_state_mutation import BookStateMutation
        from ..application.term_group_pause import pause_group

        paused = getattr(self, "_term_cell_paused_groups", set())
        paused.add(group_id)
        self._term_cell_paused_groups = paused
        store = self._book_glossary_store_for_state()
        if store is None:
            return
        runtime = getattr(getattr(self, "_book_save_coordinator", None), "runtime", None)
        try:
            result = BookStateMutation(store, runtime).commit(
                lambda book: pause_group(
                    book, _book_pending_changes(book, self._current_book_context()), group_id
                )
            )
            # A shared request cannot cancel half a batch. Stop it only when it
            # contains this group; its completion will resume unaffected work.
            controller = getattr(self, "translation_controller", None)
            if (
                controller is not None
                and getattr(controller, "is_translating", False)
                and getattr(controller, "_current_mode", None) == "term_recheck"
            ):
                from ..application.term_run_guard import RelevantRules

                keys = self._cell_paused_term_keys(result.document)
                current_run = getattr(self, "_term_controller_runs", {}).get(
                    getattr(controller, "_current_run_id", "")
                )
                requested = getattr(self, "_term_requested_rows", {}).get(current_run, ())
                languages = {language for _, language in keys}
                relevant = RelevantRules(
                    tuple(
                        rule
                        for language in languages
                        for rule in self._effective_glossary_rules(language)
                        if rule.key in keys
                    )
                )
                if any(relevant.for_source(self._document.row(i).source) for i in requested):
                    interrupted = getattr(self, "_term_cell_interrupted_runs", set())
                    interrupted.add(current_run)
                    self._term_cell_interrupted_runs = interrupted
                    controller.stop_translation()
        except Exception as exc:
            self._term_storage_error = f"该术语组暂停状态未保存，请重试保存：{exc}"
            if runtime is not None:
                runtime.enhancement_error = self._term_storage_error
            self.update_status(self._term_storage_error)

    def _cell_paused_term_keys(self, book):
        from ..application.term_group_pause import paused_rule_keys

        pending = _book_pending_changes(book, self._current_book_context())
        groups = getattr(self, "_term_cell_paused_groups", set())
        return paused_rule_keys(pending) | frozenset(
            (source, language)
            for key, change in pending.items()
            for source, _, language in (key.partition("\x1f"),)
            if change.change_group in groups
        )

    def _resume_term_cell_groups(self, store, book, selected_rule_keys=None):
        """Only a new explicit repair may renew a cell-undo group's work."""
        from dataclasses import replace

        from ..application.book_state_mutation import BookStateMutation
        from ..application.term_group_pause import CELL_UNDO_PAUSE_REASON

        context = self._current_book_context()
        resumed = set()

        def resume(current):
            pending = dict(_book_pending_changes(current, context))
            for key, change in tuple(pending.items()):
                source, _, language = key.partition("\x1f")
                if change.pause_reason == CELL_UNDO_PAUSE_REASON and (
                    selected_rule_keys is None or (source, language) in selected_rule_keys
                ):
                    pending[key] = replace(change, status="pending", pause_reason="")
                    resumed.add(change.change_group)
            return replace(
                current, consistency=replace(current.consistency, pending_sync_changes=pending)
            )

        runtime = getattr(getattr(self, "_book_save_coordinator", None), "runtime", None)
        result = BookStateMutation(store, runtime).commit(resume, expected_revision=book.revision)
        getattr(self, "_term_cell_paused_groups", set()).difference_update(resumed)
        return result.document

    def undo(self):
        self._run_cell_history(undo=True)

    def redo(self):
        self._run_cell_history(undo=False)

    def _run_cell_history(self, *, undo):
        stack = self._undo_stack if undo else self._redo_stack
        opposite = self._redo_stack if undo else self._undo_stack
        skipped = 0
        while stack:
            command = stack.pop()
            if self._apply_cell_command(
                command,
                target_value=command.old_value if undo else command.new_value,
                expected_current=command.new_value if undo else command.old_value,
                source="cell_undo" if undo else "cell_redo",
            ):
                opposite.append(self._cell_command_receipt(command, before=undo))
                self._rebase_cell_stack(stack, command, undone=undo)
                self._note_term_cell_undo(command, undone=undo)
                detail = "已撤销编辑" if undo else "已重做编辑"
                if command.group_id:
                    detail += "；仅操作单元格，关联术语同步已暂停，可在历史中撤销术语组。"
                if skipped:
                    detail += f" 已禁用 {skipped} 条失效编辑；其他行历史可继续操作。"
                self.update_status(detail)
                return
            reason = getattr(self, "_cell_command_conflict", "")
            if not reason:
                # Write occupancy and temporarily unavailable views can be retried.
                stack.append(command)
                return
            invalid = [command]
            # Never jump across a broken version edge on the same row, including
            # its other column. Keep group/edit IDs intact in disabled receipts.
            for history_stack in (stack, opposite):
                invalid.extend(item for item in history_stack if item.row_id == command.row_id)
                history_stack[:] = [item for item in history_stack if item.row_id != command.row_id]
            disabled = getattr(self, "_disabled_cell_commands", [])
            disabled.extend((item, reason) for item in invalid)
            self._disabled_cell_commands = disabled[-200:]
            skipped += len(invalid)
        self.update_status(
            f"已禁用 {skipped} 条失效编辑：{self._cell_command_conflict}；保留当前内容及术语组历史。"
            if skipped
            else "没有可撤销的编辑"
            if undo
            else "没有可重做的编辑"
        )

    def focus_search(self):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, tk.END)
        return "break"

    def find_next(self, reverse=False):
        import re

        query = self._search_var.get()
        if not query:
            return self.focus_search()
        flags = 0 if self._search_case_var.get() else re.IGNORECASE
        try:
            matcher = re.compile(query if self._search_regex_var.get() else re.escape(query), flags)
        except re.error as exc:
            self.update_status(f"搜索表达式无效: {exc}")
            return
        items = list(self.translation_table.get_children())
        current = self.translation_table.selection()
        start = (
            items.index(current[-1])
            if current and current[-1] in items
            else (-1 if not reverse else 0)
        )
        ordered = (
            items[start + 1 :] + items[: start + 1]
            if not reverse
            else list(reversed(items[:start])) + list(reversed(items[start:]))
        )
        for item in ordered:
            values = self.translation_table.item(item, "values")
            if matcher.search(str(values[1])) or matcher.search(str(values[2])):
                self.translation_table.selection_set(item)
                self.translation_table.focus(item)
                self.translation_table.see(item)
                return
        self.update_status("未找到匹配内容")

    def apply_review_filter(self):
        mode = self._review_filter_var.get()
        # 从第一条重新显示的行开始按文档顺序重新挂接后缀，避免将它排到已有行之后。
        # 可见性不变时不调用 Tk，读取行值优先使用编辑时同步的缓存。
        reorder_suffix = False
        cache = getattr(self, "_row_values_cache", None) or {}
        for item in self._all_items:
            cached = cache.get(item)
            if cached is None:
                # 兜底：缓存未命中（理论上不应发生），回退到 Tk 调用
                values = self.translation_table.item(item, "values")
                source, target = str(values[1]).strip(), str(values[2]).strip()
            else:
                source, target = cached[0].strip(), cached[1].strip()
            visible = mode == "全部"
            if mode == "未翻译":
                visible = bool(source and not target)
            elif mode == "手工修改":
                visible = item in self._manually_edited_items
            elif mode == "质检问题":
                quality_items = getattr(self, "_quality_issue_items", None)
                visible = (
                    item in quality_items
                    if quality_items is not None
                    else bool(source and (not target or source == target))
                )
            if visible:
                if item in self._hidden_items:
                    self._hidden_items.remove(item)
                    reorder_suffix = True
                if reorder_suffix:
                    self.translation_table.reattach(item, "", "end")
            elif item not in self._hidden_items:
                self._hidden_items.add(item)
                self.translation_table.detach(item)

    def clear_selected_translations(self):
        selected = self.translation_table.selection()
        if not selected:
            self.update_status("请先选择需要清空的行")
            return
        # P2-1：多选清空属于破坏性操作，必须显式确认；
        # 单选直接清空（属于常规编辑，可由 Ctrl+Z 撤销）。
        if len(selected) > 1:
            confirmed = messagebox.askyesno(
                "确认清空",
                f"将清空 {len(selected)} 行译文，确定继续吗？",
                default="no",
            )
            if not confirmed:
                return
        for item in selected:
            self._apply_cell_value(item, 2, "", source="user_edit")
        self.update_status(f"已清空 {len(selected)} 行译文")

    def _show_context_menu_from_keyboard(self, event: tk.Event) -> None:
        """P2-1：Shift+F10 / Menu 键触发右键菜单的键盘等价路径。

        在选中行可见区域的中央位置弹出菜单，避免依赖鼠标坐标。
        """
        table = self.translation_table
        selected = table.selection()
        if not selected:
            return
        try:
            bbox = table.bbox(selected[0])
        except KeyError:
            return
        if not bbox:
            return
        # bbox = (x, y, width, height) 相对于 table widget
        x = bbox[0] + max(0, bbox[2] // 2)
        y = bbox[1] + max(0, bbox[3] // 2)
        try:
            root_x = table.winfo_rootx() + x
            root_y = table.winfo_rooty() + y
        except tk.TclError:
            return
        # 构造一个轻量事件对象复用 show_context_menu
        try:
            # tk_popup 接受屏幕坐标
            self.translation_controller.context_menu.tk_popup(root_x, root_y)
        finally:
            self.translation_controller.context_menu.grab_release()

    def open_context_editor(self):
        selected = self.translation_table.selection()
        if not selected:
            self.update_status("请先选择一行")
            return
        item = selected[0]
        values = self.translation_table.item(item, "values")
        items = self._all_items
        index = items.index(item) if item in items else 0
        dialog = tk.Toplevel(self.root)
        dialog.title(f"校对第 {values[0]} 行")
        dialog.geometry("820x540")
        dialog.minsize(500, 400)
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        before = self.translation_table.item(items[index - 1], "values") if index else None
        after = (
            self.translation_table.item(items[index + 1], "values")
            if index + 1 < len(items)
            else None
        )
        # 上一行上下文标签：随对话框宽度动态调整折行宽度
        prev_label = ttk.Label(frame, text=f"上一行: {before[1] if before else '无'}")
        prev_label.pack(fill=tk.X, anchor=tk.W)
        prev_label.bind("<Configure>", lambda e: prev_label.configure(wraplength=e.width - 4))
        ttk.Label(frame, text="原文").pack(anchor=tk.W, pady=(10, 2))
        source = tk.Text(frame, height=7, wrap=tk.WORD, state=tk.NORMAL)
        source.insert("1.0", values[1])
        source.configure(state=tk.DISABLED)
        source.pack(fill=tk.X)
        ttk.Label(frame, text="译文").pack(anchor=tk.W, pady=(10, 2))
        target = tk.Text(frame, height=10, wrap=tk.WORD)
        target.insert("1.0", values[2])
        target.pack(fill=tk.BOTH, expand=True)
        # 下一行上下文标签：随对话框宽度动态调整折行宽度
        next_label = ttk.Label(frame, text=f"下一行: {after[1] if after else '无'}")
        next_label.pack(fill=tk.X, anchor=tk.W, pady=(8, 0))
        next_label.bind("<Configure>", lambda e: next_label.configure(wraplength=e.width - 4))

        def save_and_close():
            self._apply_cell_value(
                item, 2, target.get("1.0", tk.END).rstrip("\n"), source="user_edit"
            )
            dialog.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X, pady=(10, 0))
        save_btn = ttk.Button(buttons, text="保存", command=save_and_close)
        save_btn.pack(side=tk.RIGHT)
        cancel_btn = ttk.Button(buttons, text="取消", command=dialog.destroy)
        cancel_btn.pack(side=tk.RIGHT, padx=(0, 5))
        target.focus_set()
        # P2-1：模态窗口补 Escape 关闭、Ctrl+S 保存、焦点恢复
        # 不绑定 Return：target 是多行 Text，Enter 用于换行；
        # Ctrl+S 已提供键盘保存路径，符合桌面校对工具惯例。
        dialog.bind("<Control-s>", lambda _event: save_and_close())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.bind("<Destroy>", lambda _event: self.translation_table.focus_set(), add="+")

    def _quality_failure(self, message: str) -> None:
        self._quality_checking = False
        self._quality_preserve_selection = False
        self._quality_interruption = message or "未知错误"
        self.update_status(f"质检失败：{self._quality_interruption}")
        window = MainWindow._live_quality_window(self)
        if window is not None:
            window.show_error(getattr(self, "_quality_check_generation", 0), message)

    def _try_quality_snapshot(self):
        try:
            return MainWindow._capture_quality_snapshot(self)
        except Exception as exc:
            # Never report a clean inspection when the book's rules were unreadable.
            if getattr(self, "_quality_checking", False):
                self.cancel_quality_check()
            MainWindow._quality_failure(self, f"无法读取正文或术语规则，请修复后重试。{exc}")
            return None

    def run_quality_check(self):
        if getattr(self, "_quality_write_pending", None) is not None:
            self.update_status("正在保存质检处理状态，请稍后再检查。")
            return None
        if getattr(self, "_table_loading", False):
            self.update_status("内容仍在加载，请稍后再运行质检")
            return None
        snapshot = MainWindow._try_quality_snapshot(self)
        if snapshot is None:
            return None
        if not snapshot.rows:
            self.update_status("请先导入书籍或文本后再运行质检")
            window = MainWindow._live_quality_window(self)
            if window is not None:
                window.refresh_context_state()
            return None
        self._quality_refresh_rules = False
        self._quality_interruption = None
        pending_rows = getattr(self, "_quality_pending_changed_rows", None)
        if isinstance(pending_rows, set):
            pending_rows.clear()
        after = getattr(getattr(self, "root", None), "after", None)
        if not callable(after):
            # 最小构造的测试替身或同步调用环境：直接执行纯检查。
            from ..application.quality_session import QualitySession

            session = QualitySession(store=MainWindow._quality_store_for_snapshot(self, snapshot))
            report = session.inspect(snapshot)
            generation = getattr(self, "_quality_check_generation", 0) + 1
            self._quality_check_generation = generation
            self._quality_checking = False
            self._quality_preserve_selection = False
            self._quality_last_result = (generation, snapshot, report)
            MainWindow._apply_quality_report(self, snapshot, report)
            window = MainWindow._live_quality_window(self)
            if window is not None:
                window.show_result(generation, snapshot, report)
            return report
        runner = MainWindow._quality_runner(self)
        from ..application.quality_session import QualitySession

        session = QualitySession(store=MainWindow._quality_store_for_snapshot(self, snapshot))
        generation = runner.start(snapshot, session=session)
        self._quality_check_generation = generation
        self._quality_checking = True
        self._quality_preserve_selection = False
        window = MainWindow._live_quality_window(self)
        if window is not None:
            window.show_checking(generation)
        self.update_status("正在执行本地质检…")
        MainWindow._schedule_quality_poll(self)
        return None

    def _quality_runner(self):
        runner = getattr(self, "_quality_check_runner", None)
        if runner is None:
            from ..application.quality_session import QualityCheckRunner

            runner = QualityCheckRunner()
            self._quality_check_runner = runner
        return runner

    def _live_quality_window(self):
        window = getattr(self, "_quality_window", None)
        if window is None:
            return None
        try:
            if window.is_alive():
                return window
        except Exception:  # noqa: BLE001
            pass
        self._quality_window = None
        return None

    def _schedule_quality_poll(self):
        if getattr(self, "_closed", False):
            return
        if getattr(self, "_quality_check_poll_id", None) is not None:
            return
        root = getattr(self, "root", None)
        if root is None:
            return
        after = getattr(root, "after", None)
        if not callable(after):
            return
        try:
            self._quality_check_poll_id = after(25, self._poll_quality_check)
        except Exception:  # noqa: BLE001
            self._quality_check_poll_id = None

    def _poll_quality_check(self):
        self._quality_check_poll_id = None
        if getattr(self, "_closed", False):
            return
        runner = getattr(self, "_quality_check_runner", None)
        if runner is None:
            return
        try:
            outcome = runner.take_latest()
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取质检结果失败: %s", exc)
            outcome = None
        if outcome is not None and outcome.generation == self._quality_check_generation:
            generation = outcome.generation
            window = self._live_quality_window()
            preserve_selection = bool(getattr(self, "_quality_preserve_selection", False))
            self._quality_checking = False
            self._quality_preserve_selection = False
            if outcome.report is not None and outcome.snapshot is not None:
                if not self._quality_snapshot_is_current(outcome.snapshot):
                    self._quality_failure("正文、语言或术语已变化，已丢弃过期结果，请重新检查。")
                else:
                    self._quality_last_result = (generation, outcome.snapshot, outcome.report)
                    MainWindow._apply_quality_report(
                        self,
                        outcome.snapshot,
                        outcome.report,
                        preserve_selection=preserve_selection,
                    )
                    if window is not None:
                        window.show_result(
                            generation,
                            outcome.snapshot,
                            outcome.report,
                            preserve_selection=preserve_selection,
                        )
            elif outcome.cancelled:
                self._quality_interruption = ""
                if window is not None:
                    window.show_cancelled(generation)
            else:
                self._quality_failure(outcome.error_message)
        if runner.latest_pending:
            self._schedule_quality_poll()
        else:
            self._quality_checking = False
            if getattr(self, "_quality_pending_changed_rows", None) and not getattr(
                self, "_closed", False
            ):
                MainWindow._schedule_quality_incremental_refresh(self)

    def cancel_quality_check(self):
        runner = getattr(self, "_quality_check_runner", None)
        if runner is not None:
            try:
                generation = runner.cancel()
            except Exception:  # noqa: BLE001
                generation = getattr(self, "_quality_check_generation", 0) + 1
        else:
            generation = getattr(self, "_quality_check_generation", 0) + 1
        self._quality_check_generation = generation
        self._quality_checking = False
        poll_id = getattr(self, "_quality_check_poll_id", None)
        if poll_id is not None:
            root = getattr(self, "root", None)
            cancel = getattr(root, "after_cancel", None)
            if callable(cancel):
                try:
                    cancel(poll_id)
                except Exception:  # noqa: BLE001
                    pass
            self._quality_check_poll_id = None
        pending = getattr(self, "_quality_pending_changed_rows", None)
        if pending is not None:
            pending.clear()
        self._quality_refresh_rules = False
        self._quality_interruption = ""
        window = self._live_quality_window()
        if window is not None:
            window.show_cancelled(generation)
        self.update_status("已取消质检")

    def _capture_quality_snapshot(self):
        from ..application.quality_session import ReviewRow, ReviewSnapshot
        from ..application.translation_document import derive_row_id
        from ..domain.glossary import normalize_target_language

        language = MainWindow._current_quality_language(self)
        session = getattr(getattr(self, "file_importer", None), "session", None)
        context_getter = getattr(self, "_current_book_context", None)
        context = context_getter() if callable(context_getter) else None
        book_id = str(getattr(context, "book_id", "") or getattr(session, "book_id", "") or "")
        session_id = str(getattr(session, "session_id", "") or "")
        document = getattr(self, "_document", None)
        rows: list[Any] = []
        if document is not None:
            chapter_ids = list(getattr(session, "line_chapter_ids", ()) or ())
            if len(chapter_ids) != document.row_count:
                chapter_ids = []
            for index in range(document.row_count):
                row = document.row(index)
                rows.append(
                    ReviewRow(
                        row_id=row.row_id,
                        line_index=index,
                        chapter_id=chapter_ids[index] if chapter_ids else "",
                        source=row.source,
                        target=row.target,
                        language=row.target_language,
                        manually_edited=row.manually_edited,
                        edit_revision=row.edit_revision,
                        metadata_revision=row.metadata_revision,
                    )
                )
            document_version = document.version
        else:
            project_getter = getattr(self, "_build_runtime_project", None)
            project = project_getter() if callable(project_getter) else None
            if project is None:
                return None
            project_language = getattr(
                getattr(project, "model_snapshot", None), "target_language", ""
            )
            if not language and isinstance(project_language, str):
                language = project_language
            chapter_ids = list(getattr(project, "line_chapter_ids", ()) or ())
            source_lines = list(getattr(project, "original_lines", ()) or ())
            target_lines = list(getattr(project, "translated_lines", ()) or ())
            if len(chapter_ids) != len(source_lines):
                chapter_ids = []
            manually_edited = set(getattr(project, "manually_edited_indices", ()) or ())
            for index, source in enumerate(source_lines):
                chapter_id = chapter_ids[index] if chapter_ids else ""
                rows.append(
                    ReviewRow(
                        row_id=derive_row_id(index, source, chapter_id),
                        line_index=index,
                        chapter_id=chapter_id,
                        source=source,
                        target=target_lines[index] if index < len(target_lines) else "",
                        manually_edited=index in manually_edited,
                    )
                )
            document_version = 0
        languages: set[str] = set()
        if language.strip():
            languages.add(normalize_target_language(language))
        for row_language in {row.language for row in rows if row.language}:
            if row_language.strip():
                languages.add(normalize_target_language(row_language))
        if not languages:
            languages.add("")
        rules_by_language = tuple(
            (lang, MainWindow._quality_rules_for_language(self, lang)) for lang in sorted(languages)
        )
        return ReviewSnapshot(
            book_id=book_id,
            session_id=session_id,
            document_version=document_version,
            language=language,
            rows=tuple(rows),
            rules_by_language=rules_by_language,
        )

    def _current_quality_language(self) -> str:
        config_manager = getattr(self, "config_manager", None)
        getter = getattr(config_manager, "get_app_config", None)
        app_config: Any = {}
        if callable(getter):
            try:
                app_config = getter() or {}
            except Exception:  # noqa: BLE001
                app_config = {}
        if hasattr(app_config, "get"):
            try:
                value = app_config.get("target_language", "")
                if isinstance(value, str):
                    return value
            except Exception:  # noqa: BLE001
                pass
        return ""

    def _quality_rules_for_language(self, language: str) -> tuple[GlossaryRule, ...]:
        getter = getattr(self, "_effective_glossary_rules", None)
        if callable(getter):
            try:
                rules = getter(language)
            except TypeError:
                # Older adapters expose a zero-argument callback.
                from inspect import signature

                if signature(getter).parameters:
                    raise
                rules = getter()
        else:
            getter = getattr(getattr(self, "config_manager", None), "get_glossary_rules", None)
            rules = getter(language) if callable(getter) else ()
        if not isinstance(rules, Iterable):
            raise TypeError("未能读取术语规则")
        return tuple(rule for rule in rules if isinstance(rule, GlossaryRule))

    def _current_quality_rules_digest(self, snapshot=None) -> str:
        from ..application.quality_session import rules_digest_for
        from ..domain.glossary import normalize_target_language

        last = getattr(self, "_quality_last_result", None)
        if snapshot is None and last is not None:
            snapshot = last[1]
        languages = {key for key, _ in getattr(snapshot, "rules_by_language", ())}
        default = normalize_target_language(MainWindow._current_quality_language(self))
        if default or not languages:
            languages.add(default)
        pairs = tuple(
            (language, MainWindow._quality_rules_for_language(self, language))
            for language in sorted(languages)
        )
        return rules_digest_for(pairs)

    def _quality_snapshot_is_current(self, snapshot) -> bool:
        try:
            context = self._quality_context_state(snapshot)
        except Exception as exc:
            logger.warning("无法核验质检报告：%s", exc)
            return False
        return not context["loading"] and snapshot.identity == context["identity"]

    def _quality_context_state(self, snapshot=None) -> dict[str, object]:
        from ..domain.glossary import normalize_target_language

        document = getattr(self, "_document", None)
        session = getattr(getattr(self, "file_importer", None), "session", None)
        project_getter = getattr(self, "_build_runtime_project", None)
        project = None
        if document is None and callable(project_getter):
            try:
                project = project_getter()
            except Exception:  # noqa: BLE001
                project = None
        row_count = (
            document.row_count
            if document is not None
            else len(getattr(project, "original_lines", ()) or ())
        )
        has_book = session is not None or row_count > 0
        document_version = document.version if document is not None else 0
        context_getter = getattr(self, "_current_book_context", None)
        context = context_getter() if callable(context_getter) else None
        book_id = str(getattr(context, "book_id", "") or getattr(session, "book_id", "") or "")
        session_id = str(getattr(session, "session_id", "") or "")
        language = MainWindow._current_quality_language(self)
        source_path = getattr(getattr(self, "file_importer", None), "current_source_path", None)
        if source_path:
            book_label = Path(str(source_path)).stem or Path(str(source_path)).name
        elif row_count:
            book_label = "临时文本"
        else:
            book_label = "当前书籍"
        return {
            "book_label": book_label,
            "language": language,
            "language_label": language or "未设置目标语言",
            "has_book": bool(has_book),
            "loading": bool(getattr(self, "_table_loading", False)),
            "disposition_persistent": MainWindow._quality_disposition_persistent(self),
            "saving": getattr(self, "_quality_write_pending", None) is not None,
            "identity": (
                book_id,
                session_id,
                document_version,
                normalize_target_language(language),
                MainWindow._current_quality_rules_digest(self, snapshot),
            ),
        }

    def _apply_quality_report(self, snapshot, report, *, preserve_selection=False):
        document = getattr(self, "_document", None)
        adapter = getattr(self, "_table_adapter", None)
        items: set[str] = set()
        first_item = None
        # issue_findings excludes INFO and processed findings in a single pass.
        for finding in report.issue_findings:
            item = None
            if document is not None and adapter is not None:
                index = document.find_row_index(finding.row_id)
                if index >= 0:
                    item = adapter.item_id(index)
            elif adapter is not None:
                item = adapter.item_id(finding.line_index)
            if item is None:
                continue
            items.add(item)
            if first_item is None:
                first_item = item
        self._quality_issue_items = items
        if preserve_selection:
            # Automatic checks must not jump to the first issue during editing or translation.
            review_filter = getattr(self, "_review_filter_var", None)
            if review_filter is not None and review_filter.get() == "质检问题":
                self.apply_review_filter()
            return
        # 新手指导：通知质检已接触，不自动把总状态改为 completed
        onboarding = getattr(self, "onboarding", None)
        if onboarding is not None:
            onboarding.notify("quality_check_run", issue_count=len(items))
        if items:
            review_filter = getattr(self, "_review_filter_var", None)
            if review_filter is not None and hasattr(review_filter, "set"):
                review_filter.set("质检问题")
            self.apply_review_filter()
            if first_item is not None and first_item in self._quality_issue_items:
                self.translation_table.selection_set(first_item)
                self.translation_table.see(first_item)
            self.update_status(
                f"质检发现 {len(items)} 行问题（错误 {report.error_count}，可在筛选中查看）；"
                f"词形/分词待核 {report.review_rows} 行"
            )
        else:
            review_filter = getattr(self, "_review_filter_var", None)
            if review_filter is not None and review_filter.get() == "质检问题":
                self.apply_review_filter()
            self.update_status(f"质检完成，词形/分词待人工复核 {report.review_rows} 行")

    def open_quality_window(self):
        window = self._live_quality_window()
        if window is not None:
            try:
                window.window.lift()
                window.window.focus_force()
            except Exception:  # noqa: BLE001
                pass
            window.refresh_context_state()
            return window
        from .quality_window import QualityWindow

        initial_result = getattr(self, "_quality_last_result", None)
        checking_generation = None
        runner = getattr(self, "_quality_check_runner", None)
        if (
            getattr(self, "_quality_checking", False)
            and runner is not None
            and runner.latest_pending
        ):
            checking_generation = getattr(self, "_quality_check_generation", None)
        window = QualityWindow(
            self.root,
            context_provider=self._quality_context_state,
            request_check=self.run_quality_check,
            cancel_check=self.cancel_quality_check,
            locate_row=self.locate_quality_row,
            edit_row=self.edit_quality_row,
            on_closed=self._on_quality_window_closed,
            initial_result=initial_result,
            initial_checking_generation=checking_generation,
            focus_target=getattr(self, "translation_table", None),
            set_disposition=self.set_quality_disposition,
            plan_retranslation=self.plan_quality_retranslation,
        )
        self._quality_window = window
        interruption = getattr(self, "_quality_interruption", None)
        if checking_generation is None and interruption is not None:
            generation = getattr(self, "_quality_check_generation", 0)
            if interruption:
                window.show_error(generation, interruption)
            else:
                window.show_cancelled(generation)
        return window

    def _on_quality_window_closed(self):
        self._quality_window = None
        self._restore_quality_locate_filter()

    def _notify_quality_context_changed(self, row_index: int | None = None):
        if row_index is not None and getattr(self, "_quality_last_result", None) is not None:
            MainWindow._on_quality_row_indices_changed(self, (row_index,))
            return
        window = self._live_quality_window()
        if window is not None:
            try:
                window.refresh_context_state()
            except Exception as exc:  # noqa: BLE001
                logger.debug("刷新质检窗口状态失败: %s", exc)

    def _quality_store_for_snapshot(self, snapshot):
        from ..application.quality_session import MemoryDispositionStore

        book_id = str(getattr(snapshot, "book_id", "") or "")
        memory = getattr(self, "_quality_memory_store", None)
        if memory is None:
            memory = MemoryDispositionStore()
            self._quality_memory_store = memory
        if not book_id:
            return memory
        try:
            from ..infrastructure.review_store import (
                SqliteReviewDispositionStore,
                validate_book_id,
            )

            validate_book_id(book_id)
        except ValueError:
            return memory
        storage_paths = getattr(self, "storage_paths", None)
        books_dir = getattr(storage_paths, "books_dir", None)
        if books_dir is None:
            app_paths = getattr(self, "app_paths", None)
            data_dir = getattr(app_paths, "data_dir", None)
            if data_dir is not None:
                books_dir = Path(str(data_dir)) / "books"
        if books_dir is None:
            return memory
        review_dir = (Path(str(books_dir)) / "review").resolve()
        store = getattr(self, "_quality_persistent_store", None)
        if store is None or getattr(store, "directory", None) != review_dir:
            store = SqliteReviewDispositionStore(review_dir)
            self._quality_persistent_store = store
        return store

    def open_series_window(self):
        """Open the S1/S3 series glossary window (singleton)."""
        existing = getattr(self, "_series_window", None)
        if existing is not None:
            try:
                if existing.is_alive():
                    existing.window.lift()
                    existing.window.focus_force()
                    existing.refresh()
                    return existing
            except Exception:  # noqa: BLE001
                pass
            self._series_window = None
        from .series_window import SeriesWindow

        def document_provider(book_id: str):
            if book_id != MainWindow._current_series_book_id(self):
                return None
            store = MainWindow._current_book_glossary_store(self)
            if store is None:
                return None
            try:
                return store.load()
            except Exception:  # noqa: BLE001
                return None

        def on_changed() -> None:
            MainWindow._notify_quality_context_changed(self)
            MainWindow._on_quality_rules_changed(self)
            self.update_status("系列术语规则已更新；已有正文不会被自动改写。")

        def scan_inputs():
            from ..application.series_reader import saved_series_rows
            from ..application.series_service import SeriesService
            from ..domain.glossary import GlossaryRule

            registry = self._book_registry
            current = self._current_series_book_id()
            doc = self._document
            version = doc.version
            rows = tuple(
                dict(
                    index=i,
                    row_id=r.row_id,
                    source=r.source,
                    target=r.target,
                    language=r.target_language,
                    manually_edited=r.manually_edited,
                )
                for i in range(doc.row_count)
                for r in (doc.row(i),)
            )

            def current_glossary():
                store = MainWindow._current_book_glossary_store(self) if current else None
                if store is None:
                    return None
                value = store.load()
                if store.corrupt_error or (value and value.book_id != current):
                    raise ValueError("当前书术语表不可用或书籍身份不符")
                return value

            active_glossary = current_glossary()

            def document(bid):
                if bid == current:
                    return active_glossary
                ctx = registry.book(bid) if registry else None
                if ctx is None:
                    raise ValueError("书籍未登记")
                store = ctx.glossary_store()
                value = store.load()
                if store.corrupt_error or (value and value.book_id != bid):
                    raise ValueError("术语表不可用")
                return value

            def read(bid):
                if bid == current:
                    return rows
                if registry is None:
                    raise ValueError("书籍未登记")
                return saved_series_rows(registry, bid)

            glossary = self.config_manager.get_glossary()
            self._ensure_global_glossary_readable()
            rules = tuple(
                GlossaryRule.from_mapping(
                    term, default_target_language=glossary.get("legacy_target_language", "")
                )
                for term in glossary["terms"]
            )

            def valid():
                return (
                    self._document is doc
                    and self._current_series_book_id() == current
                    and doc.version == version
                    and self.config_manager.get_glossary() == glossary
                    and self._series_books_dir() == directory
                    and current_glossary() == active_glossary
                )

            directory = self._series_books_dir()
            if directory is None:
                raise ValueError("数据目录不可用")
            return (
                SeriesService(directory, book_document_provider=document, rows_provider=read),
                rules,
                valid,
            )

        window = SeriesWindow(
            self.root,
            scan_inputs=scan_inputs,
            books_dir_provider=lambda: MainWindow._series_books_dir(self),
            book_id_provider=lambda: MainWindow._current_series_book_id(self),
            book_document_provider=document_provider,
            target_language_provider=lambda: str(
                self.config_manager.get_app_config().get("target_language", "中文")
            ),
            on_changed=on_changed,
        )
        self._series_window = window
        return window

    def open_image_review_window(self):
        """Open the I3 image result preview/review window (singleton)."""
        existing = getattr(self, "_image_review_window", None)
        if existing is not None:
            try:
                if existing.is_alive():
                    existing.window.lift()
                    existing.window.focus_force()
                    existing.refresh()
                    return existing
            except Exception:  # noqa: BLE001
                pass
            self._image_review_window = None
        mapping_dir = getattr(getattr(self, "file_importer", None), "current_mapping_dir", None)
        if not mapping_dir:
            messagebox.showwarning("图片结果", "请先导入含图片的 EPUB 文件。", parent=self.root)
            return None
        from .image_review_window import ImageReviewWindow

        window = ImageReviewWindow(
            self.root,
            mapping_dir_provider=lambda: getattr(
                getattr(self, "file_importer", None), "current_mapping_dir", None
            ),
            target_language_provider=lambda: str(
                self.config_manager.get_app_config().get("target_language", "中文")
            ),
            price_config=self.config_manager,
            retry_detection=self._retry_image_review_detection,
            retry_failed=self._retry_image_review_failed,
            regenerate=self._regenerate_image_review_item,
            on_closed=lambda: setattr(self, "_image_review_window", None),
        )
        self._image_review_window = window
        return window

    def _image_review_mapping_and_language(self) -> tuple[Path | None, str]:
        raw = getattr(getattr(self, "file_importer", None), "current_mapping_dir", None)
        mapping = Path(str(raw)) if raw else None
        language = str(self.config_manager.get_app_config().get("target_language", "中文"))
        return mapping, language

    def _start_image_review_worker(
        self,
        mapping_dir: Path,
        target_language: str,
        *,
        only_paths=None,
        force_ocr_paths=None,
        force_regenerate_paths=None,
        detection_only=False,
        recover_paths=(),
    ) -> bool:
        from ..application.image_workflow import ImageWorkflowService

        service = ImageWorkflowService(mapping_dir)
        source_version = service.source_version()
        notices: list[str] = []
        ledger = self._get_usage_ledger()
        book_id = self._current_series_book_id()
        worker = getattr(self, "_image_review_worker", None)
        if worker is not None and worker.is_alive():
            return False

        def run() -> None:
            from ..core.image_text_translator import ImageTextTranslator

            translator = None
            try:
                for path in recover_paths:
                    if source_version != service.source_version():
                        raise ValueError("原图已变化，请刷新。")
                    if not service.recover_pending(path, target_language):
                        notices.append("部分译图未能下载，已保留待恢复状态，未重新生成。")
                if not only_paths:
                    return
                if source_version != service.source_version():
                    raise ValueError("原图已变化，请刷新。")
                translator = ImageTextTranslator(self.config_manager)
                translator.usage_ledger = ledger
                translator.usage_book_id = book_id
                if force_ocr_paths:
                    translator.process_all_images(
                        str(mapping_dir),
                        target_language,
                        only_paths=force_ocr_paths,
                        force_ocr_paths=force_ocr_paths,
                        detection_only=True,
                        require_ocr=True,
                    )
                    if translator.last_summary.get("failed"):
                        notices.append("存在检测失败项，请刷新查看。")
                generated = [path for path in only_paths if path not in (force_ocr_paths or ())]
                if generated and not detection_only:
                    translator.process_all_images(
                        str(mapping_dir),
                        target_language,
                        only_paths=generated,
                        force_regenerate_paths=force_regenerate_paths,
                        skip_ocr=True,
                    )
                    if translator.last_summary.get("failed"):
                        notices.append("存在未完成图片，请刷新并核对费用后再重试。")
            except Exception as exc:  # noqa: BLE001
                logger.warning("图片结果操作失败: %s", type(exc).__name__)
                notices.append("图片结果操作未完成，请检查任务占用、配置及预算后刷新。")
            finally:
                if translator is not None:
                    translator.close()

        thread = threading.Thread(target=run, name="image-review-action", daemon=True)
        self._image_review_worker = thread
        thread.start()

        def poll():
            if getattr(self, "_closed", False):
                return
            if thread.is_alive():
                self.root.after(150, poll)
            elif self._image_review_mapping_and_language() == (mapping_dir, target_language):
                self.update_status(
                    " ".join(dict.fromkeys(notices)) or "图片结果操作已结束，请刷新查看。"
                )

        self.root.after(150, poll)
        return True

    def _retry_image_review_detection(self, image_path: str) -> str:
        mapping, language = self._image_review_mapping_and_language()
        if mapping is None:
            return "请先导入 EPUB。"
        checker = getattr(self.config_manager, "is_image_ocr_configured", None)
        if callable(checker):
            try:
                if not checker():
                    return "当前未配置 OCR，无法重试检测。"
            except Exception:  # noqa: BLE001
                pass
        from .usage_window import image_estimate

        if not messagebox.askyesno(
            "重试检测",
            "仅重新调用 OCR 检测此图。" + image_estimate(self.config_manager, 1, 0) + "是否继续？",
            parent=self.root,
        ):
            return "已取消检测。"
        if self._image_review_mapping_and_language() != (mapping, language):
            return "书籍或语言已变化，请刷新。"
        if not self._start_image_review_worker(
            mapping,
            language,
            only_paths=[image_path],
            force_ocr_paths=[image_path],
            detection_only=True,
        ):
            return "已有图片任务正在运行，请稍后重试。"
        return "已开始重试检测，完成后点击刷新查看。"

    def _retry_image_review_failed(self) -> str:
        mapping, language = self._image_review_mapping_and_language()
        if mapping is None:
            return "请先导入 EPUB。"
        from ..application.image_workflow import ImageWorkflowService

        try:
            items = ImageWorkflowService(mapping).list_items(language, verify=False)
        except Exception as exc:  # noqa: BLE001
            return f"读取失败项失败：{exc}"
        failed = [
            item
            for item in items
            if item.state in {"detection_failed", "generation_failed", "pending_recovery"}
        ]
        if not failed:
            return "没有明确失败或待恢复的图片。"
        recover = [item.image_path for item in failed if item.state == "pending_recovery"]
        only_paths = [item.image_path for item in failed if item.state != "pending_recovery"]
        force_ocr = [item.image_path for item in failed if item.state == "detection_failed"]
        from .usage_window import image_estimate

        if only_paths and not messagebox.askyesno(
            "确认重试",
            f"仅重试 OCR {len(force_ocr)} 张，重试生成 {len(only_paths)-len(force_ocr)} 张，可能产生费用。另有 {len(recover)} 张只恢复下载。\n"
            + image_estimate(self.config_manager, len(force_ocr), len(only_paths) - len(force_ocr))
            + "\n是否继续？",
            parent=self.root,
        ):
            return "已取消重试。"
        if (
            self._image_review_mapping_and_language() != (mapping, language)
            or ImageWorkflowService(mapping).source_version() != failed[0].source_version
        ):
            return "书籍、图片或语言已变化，请刷新。"
        if not self._start_image_review_worker(
            mapping,
            language,
            recover_paths=recover,
            only_paths=only_paths,
            force_ocr_paths=force_ocr,
        ):
            return "已有图片任务正在运行，请稍后重试。"
        return f"已开始重试 {len(failed)} 张失败图片，完成后点击刷新查看。"

    def _regenerate_image_review_item(self, image_path: str) -> str:
        mapping, language = self._image_review_mapping_and_language()
        if mapping is None:
            return "请先导入 EPUB。"
        if not self._start_image_review_worker(
            mapping,
            language,
            only_paths=[image_path],
            force_regenerate_paths=[image_path],
        ):
            return "已有图片任务正在运行，请稍后重试。"
        return "已开始重新生成本张图片，完成后点击刷新查看。"

    def _get_usage_ledger(self):
        """Resolve the per-data-root SQLite usage ledger (C2/C3)."""
        from ..infrastructure.sqlite_usage_ledger import SqliteUsageLedger

        storage_paths = getattr(self, "storage_paths", None)
        books_dir = getattr(storage_paths, "books_dir", None)
        if books_dir is None:
            app_paths = getattr(self, "app_paths", None)
            data_dir = getattr(app_paths, "data_dir", None)
            if data_dir is not None:
                books_dir = Path(str(data_dir)) / "books"
        if books_dir is None:
            return None
        directory = (Path(str(books_dir)) / "accounting").resolve()
        ledger = getattr(self, "_usage_ledger", None)
        if ledger is None or getattr(ledger, "directory", None) != directory:
            try:
                ledger = SqliteUsageLedger(directory)
            except Exception as exc:  # noqa: BLE001 - preview degrades, strict mode blocks
                logger.warning("初始化费用账本失败: %s", exc)
                return None
            self._usage_ledger = ledger
        return ledger

    def open_usage_details(self):
        from .usage_window import show_usage

        show_usage(
            self.root, self._get_usage_ledger(), self._current_series_book_id(), self.config_manager
        )

    def configure_book_budget(self):
        """Set or disable the current book's per-currency budget policy (C3)."""
        from decimal import Decimal, DecimalException

        from ..application.usage_ledger import BUDGET_MODE_STRICT, LedgerError
        from ..domain.pricing import (
            PricingError,
            configured_price_scheme,
            units_to_cost,
        )
        from .usage_window import amount_units

        context_getter = getattr(self, "_current_book_context", None)
        context = context_getter() if callable(context_getter) else None
        book_id = str(getattr(context, "book_id", "") or "")
        if not book_id:
            messagebox.showwarning("本书预算控制", "请先打开书籍再设置预算。", parent=self.root)
            return
        ledger = self._get_usage_ledger()
        if ledger is None:
            messagebox.showwarning(
                "本书预算控制", "当前没有可用的数据目录，无法保存预算策略。", parent=self.root
            )
            return
        api_config = self.config_manager.get_api_config(load_secret=False)
        scheme = configured_price_scheme(api_config)
        currency = (
            scheme.currency
            if scheme is not None
            else str(api_config.get("price_currency", "") or "CNY").strip().upper()
        )
        try:
            status = ledger.budget_status(book_id, currency)
            policy = ledger.get_budget(book_id, currency)
        except LedgerError as exc:
            messagebox.showerror("本书预算控制", f"读取预算失败：{exc}", parent=self.root)
            return
        current_limit = (
            format(units_to_cost(policy.limit_units), "f")
            if policy is not None and policy.enabled
            else ""
        )
        summary = (
            f"书籍 {book_id[:12]} · 币种 {currency}\n"
            f"已记录 {units_to_cost(status.spent_units):.4f} · "
            f"待核/保留 {units_to_cost(status.held_units):.4f}"
        )
        raw = simpledialog.askstring(
            "本书预算控制",
            summary + "\n\n请输入本书预算上限（金额）；留空取消；输入 off 关闭该币种预算控制。",
            initialvalue=current_limit,
            parent=self.root,
        )
        if raw is None:
            return
        text = str(raw).strip()
        if not text:
            return
        app_config = self.config_manager.get_app_config()
        mode = str(app_config.get("budget_control_mode", "off") or "off")
        try:
            if text.lower() == "off":
                if policy is None:
                    messagebox.showinfo(
                        "本书预算控制", "当前没有已保存的预算策略。", parent=self.root
                    )
                    return
                updated = ledger.set_budget(
                    book_id,
                    currency,
                    policy.limit_units,
                    enabled=False,
                    mode="off",
                    expected_revision=policy.policy_revision,
                )
                messagebox.showinfo(
                    "本书预算控制",
                    f"已关闭 {updated.currency} 预算控制；账本历史保留。",
                    parent=self.root,
                )
                return
            amount = Decimal(text)
            if not amount.is_finite() or amount < 0:
                raise PricingError("预算上限必须是非负数字")
            limit_units = amount_units(text)
            updated = ledger.set_budget(
                book_id,
                currency,
                limit_units,
                enabled=True,
                mode=mode if mode in {"off", "remind", "strict"} else BUDGET_MODE_STRICT,
                expected_revision=policy.policy_revision if policy is not None else 0,
            )
        except (PricingError, ValueError, DecimalException, LedgerError) as exc:
            messagebox.showerror("本书预算控制", f"保存预算失败：{exc}", parent=self.root)
            return
        messagebox.showinfo(
            "本书预算控制",
            f"已保存本书 {updated.currency} 预算上限 {amount:.4f}；"
            f"控制模式由设置页“预算控制模式”决定（当前：{updated.mode}）。",
            parent=self.root,
        )

    def _usage_accounting_context(self, feature: str, run_id: str):
        """Build one logical-request accounting context for auxiliary work."""
        from ..application.usage_ledger import (
            BUDGET_MODE_OFF,
            UsageAccountingContext,
            new_logical_request_id,
        )
        from ..domain.pricing import configured_price_scheme

        ledger = MainWindow._get_usage_ledger(self)
        api_config: dict[str, Any] = {}
        getter = getattr(self.config_manager, "get_api_config", None)
        if callable(getter):
            try:
                loaded = getter(load_secret=False)
                if isinstance(loaded, dict):
                    api_config = cast(dict[str, Any], loaded)
            except Exception:  # noqa: BLE001
                api_config = {}
        app_config = self.config_manager.get_app_config()
        context_getter = getattr(self, "_current_book_context", None)
        context = context_getter() if callable(context_getter) else None
        book_id = str(getattr(context, "book_id", "") or "")
        if not book_id:
            session = getattr(getattr(self, "file_importer", None), "session", None)
            session_id = getattr(session, "session_id", "") or ""
            book_id = f"session:{session_id}" if session_id else "session-unscoped"
        mode = str(app_config.get("budget_control_mode", BUDGET_MODE_OFF) or BUDGET_MODE_OFF)
        return UsageAccountingContext(
            ledger=ledger,
            book_id=book_id,
            run_id=run_id,
            logical_request_id=new_logical_request_id(feature),
            feature=feature,
            origin="editor",
            model_id=str(api_config.get("model_name", "")),
            price_scheme=configured_price_scheme(api_config),
            budget_mode=mode,
        )

    def _quality_pricing(self):
        from ..domain.pricing import configured_price_scheme, endpoint_identity

        getter = getattr(self.config_manager, "get_api_config", None)
        raw = getter(load_secret=False) if callable(getter) else {}
        api = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
        app = self.config_manager.get_app_config()
        scheme = configured_price_scheme(api)
        identity = (
            api.get("provider"),
            api.get("model_name"),
            endpoint_identity(str(api.get("base_url", ""))),
            scheme,
            app.get("budget_control_mode"),
            app.get("translation_prompt"),
            app.get("batch_lines"),
            app.get(SMALL_MODEL_MODE_CONFIG_KEY),
        )
        return identity, scheme

    def plan_quality_retranslation(self, selected_keys) -> tuple[bool, str]:
        """Q3: preview and dispatch only user-confirmed quality rows."""
        from ..application.quality_session import (
            QualitySession,
            retranslation_plan_text,
        )

        last = getattr(self, "_quality_last_result", None)
        if last is None or len(last) < 3:
            return False, "暂无有效质检报告，请重新检查。"
        _generation, snapshot, _report = last
        if getattr(self, "_quality_checking", False):
            return False, "正在复检，请稍后再选择重译。"
        if getattr(self, "_quality_interruption", None) is not None:
            return False, "质检报告已过期，请重新检查。"
        if hasattr(getattr(self, "_document", None), "version") and not (
            MainWindow._quality_snapshot_is_current(self, snapshot)
        ):
            return False, "质检报告已过期，请重新检查后再选择重译。"
        if getattr(self, "_quality_retranslation_busy", False):
            return False, "已有定向重译计划正在执行。"
        controller = getattr(self, "translation_controller", None)
        if controller is not None and getattr(controller, "is_translating", False):
            return False, "已有翻译任务正在运行，请等待结束后再重试。"
        checker = getattr(self.config_manager, "is_api_configured", None)
        if callable(checker):
            try:
                if not checker():
                    messagebox.showwarning(
                        "质检定向重译", "请先在设置中配置 API 后再重试。", parent=self.root
                    )
                    return False, "API 未配置，未启动重译。"
            except Exception as exc:  # noqa: BLE001
                logger.debug("检查 API 配置失败: %s", exc)
        try:
            session = QualitySession(store=MainWindow._quality_store_for_snapshot(self, snapshot))
            plan = session.plan_retranslation(snapshot, selected_keys)
        except Exception as exc:  # noqa: BLE001
            return False, f"无法生成重译计划：{exc}"
        from ..domain.pricing import calculate_cost, format_cost

        pricing, scheme = self._quality_pricing()
        text = retranslation_plan_text(plan)
        if scheme is not None:
            amount = calculate_cost(
                scheme,
                input_tokens=plan.estimated_input_tokens,
                output_tokens=plan.estimated_output_tokens,
            ).total_cost
            text += f"\n预计费用 {format_cost(amount,scheme.currency)} · {scheme.model} · {scheme.price_id}（不含重试和动态术语）"
        else:
            text += "\n价格未配置，费用未知。"
        if (
            plan.effective_rows
            and pricing[4] == "strict"
            and (scheme is None or self._get_usage_ledger() is None)
        ):
            return False, "严格预算模式需要价格和可用账本，本次未发送。"
        if plan.effective_rows == 0:
            messagebox.showinfo("定向重译预览", text, parent=self.root)
            return False, "没有可重译的有效行。"
        approved = messagebox.askyesno(
            "确认定向重译",
            text + "\n\n只发送以上有效行；是否开始？",
            parent=self.root,
        )
        if not approved:
            return False, "已取消定向重译。"
        if hasattr(getattr(self, "_document", None), "version") and not (
            MainWindow._quality_snapshot_is_current(self, snapshot)
        ):
            return False, "正文已变化，请重新检查后再选择重译。"
        if controller is None or not hasattr(controller, "retranslate_indices"):
            return False, "当前没有可用的翻译控制器。"
        if getattr(controller, "is_translating", False):
            return False, "已有翻译任务正在运行，请等待结束后再重试。"
        if self._quality_last_result is not last or self._quality_pricing()[0] != pricing:
            return False, "报告、模型或价格已变化，请重新确认。"
        self._quality_approved_pricing = pricing
        self._quality_retranslation_plan = plan
        self._quality_retranslation_identity = snapshot.identity
        self._quality_retranslation_queue = list(plan.groups)
        self._quality_retranslation_active = None
        self._quality_retranslation_results = {
            "processed": [],
            "failed": [],
            "conflict_skipped": [],
            "cancelled": [],
        }
        self._quality_retranslation_busy = True
        self._last_quality_retranslation_report = None
        started = MainWindow._dispatch_next_quality_group(self)
        if not started:
            return False, "未能启动定向重译，请检查当前状态。"
        return True, f"已开始定向重译：{plan.effective_rows} 行（按语言串行）。"

    def _quality_retranslation_snapshot_current(self) -> bool:
        identity = getattr(self, "_quality_retranslation_identity", None)
        if identity is None:
            return False
        last = getattr(self, "_quality_last_result", None)
        if last is None or len(last) < 3:
            return False
        # Earlier groups can legitimately increment the document version. Check
        # the remaining rows against their frozen evidence at dispatch instead.
        try:
            context = self._quality_context_state(last[1])
            current = context["identity"]
            if not isinstance(current, tuple) or len(current) != 5:
                return False
            return bool(
                not context["loading"]
                and current[:2] == identity[:2]
                and current[3:] == identity[3:]
                and self._quality_pricing()[0] == self._quality_approved_pricing
            )
        except Exception:
            return False

    def _dispatch_next_quality_group(self) -> bool:
        from ..application.quality_session import RetranslationGroup
        from ..domain.glossary import normalize_target_language

        while True:
            queue = getattr(self, "_quality_retranslation_queue", None)
            if not queue:
                MainWindow._finish_quality_retranslation(self)
                return bool(getattr(self, "_quality_retranslation_busy", False) is False)
            group = queue.pop(0)
            if not isinstance(group, RetranslationGroup):
                continue
            if not MainWindow._quality_retranslation_snapshot_current(self):
                results = self._quality_retranslation_results
                if isinstance(results, dict):
                    results["conflict_skipped"].extend(group.targets)
                remaining = getattr(self, "_quality_retranslation_queue", [])
                if isinstance(results, dict):
                    for rest in remaining:
                        results["conflict_skipped"].extend(rest.targets)
                self._quality_retranslation_queue = []
                MainWindow._finish_quality_retranslation(self)
                return False
            document = getattr(self, "_document", None)
            targets_by_index: dict[int, Any] = {}
            conflict: list[Any] = []
            for target in group.targets:
                index = (
                    document.find_row_index(target.row_id)
                    if document is not None and hasattr(document, "find_row_index")
                    else target.line_index
                )
                if document is None or index < 0 or index >= document.row_count:
                    conflict.append(target)
                    continue
                row = document.row(index)
                if (
                    row.row_id != target.row_id
                    or row.source != target.source
                    or row.target != target.target
                    or normalize_target_language(row.target_language) != target.language
                    or row.edit_revision != target.edit_revision
                    or row.metadata_revision != target.metadata_revision
                    or getattr(row, "manually_edited", False)
                ):
                    conflict.append(target)
                    continue
                targets_by_index[index] = target
            results = getattr(self, "_quality_retranslation_results", None)
            if isinstance(results, dict) and conflict:
                results["conflict_skipped"].extend(conflict)
                self._quality_retranslation_results = results
            if not targets_by_index:
                continue
            indices = tuple(sorted(targets_by_index))
            active = {
                "group": group,
                "indices": indices,
                "targets_by_index": targets_by_index,
                "targets": tuple(targets_by_index[index] for index in indices),
            }
            self._quality_retranslation_active = active
            controller = getattr(self, "translation_controller", None)
            started = False
            if controller is not None:
                try:
                    started = bool(
                        controller.retranslate_indices(
                            indices,
                            run_label="quality_recheck",
                            target_language=group.language,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("启动质检定向重译失败: %s", exc)
                    started = False
            if not started:
                self._quality_retranslation_active = None
                if isinstance(results, dict):
                    results["failed"].extend(active["targets"])
                    self._quality_retranslation_results = results
                remaining = getattr(self, "_quality_retranslation_queue", [])
                if isinstance(results, dict):
                    for rest in remaining:
                        results["failed"].extend(rest.targets)
                self._quality_retranslation_queue = []
                MainWindow._finish_quality_retranslation(self)
                return False
            return True

    def _advance_quality_retranslation(self) -> None:
        if getattr(self, "_closed", False):
            MainWindow._finish_quality_retranslation(self)
            return
        if not getattr(self, "_quality_retranslation_busy", False):
            return
        if getattr(self, "_quality_retranslation_active", None) is not None:
            return
        MainWindow._dispatch_next_quality_group(self)

    def _on_quality_retranslation_terminal(self, result) -> None:
        active = getattr(self, "_quality_retranslation_active", None)
        results = getattr(self, "_quality_retranslation_results", None)
        if not isinstance(active, dict) or not isinstance(results, dict):
            return
        controller = getattr(self, "translation_controller", None)
        skipped_indices = set(getattr(controller, "_skipped_write_indices", set()) or ())
        indices = active["indices"]
        targets_by_index = active["targets_by_index"]
        failed_absolute: set[int] = set()
        for relative in getattr(result, "failed_indices", ()) or ():
            if isinstance(relative, int) and 0 <= relative < len(indices):
                failed_absolute.add(indices[relative])
        document = getattr(self, "_document", None)
        is_cancelled = bool(getattr(result, "is_cancelled", False))
        is_failed = bool(getattr(result, "is_failed", False))
        for index in indices:
            target = targets_by_index[index]
            row = None
            current_index = -1
            if document is not None and hasattr(document, "find_row_index"):
                current_index = document.find_row_index(target.row_id)
                if 0 <= current_index < document.row_count:
                    row = document.row(current_index)
            conflict = (
                index in skipped_indices
                or current_index != index
                or row is None
                or row.source != target.source
                or getattr(row, "manually_edited", False)
            )
            if conflict:
                results["conflict_skipped"].append(target)
            elif is_cancelled:
                if row is not None and row.target != target.target:
                    results["processed"].append(target)
                else:
                    results["cancelled"].append(target)
            elif is_failed or index in failed_absolute:
                results["failed"].append(target)
            else:
                results["processed"].append(target)
        self._quality_retranslation_active = None
        if is_cancelled or is_failed:
            remaining = getattr(self, "_quality_retranslation_queue", []) or []
            category = "cancelled" if is_cancelled else "failed"
            for group in remaining:
                results[category].extend(getattr(group, "targets", ()))
            self._quality_retranslation_queue = []
            MainWindow._finish_quality_retranslation(self)
            return
        after = getattr(getattr(self, "root", None), "after", None)
        if callable(after):
            try:
                after(0, MainWindow._advance_quality_retranslation, self)
                return
            except Exception as exc:  # noqa: BLE001
                logger.debug("调度下一语言组失败: %s", exc)
        MainWindow._advance_quality_retranslation(self)

    def _finish_quality_retranslation(self) -> None:
        if not getattr(self, "_quality_retranslation_busy", False):
            return
        self._quality_retranslation_busy = False
        self._quality_retranslation_active = None
        self._quality_retranslation_queue = []
        results = getattr(self, "_quality_retranslation_results", None)
        if not isinstance(results, dict):
            results = {"processed": [], "failed": [], "conflict_skipped": [], "cancelled": []}
        self._quality_retranslation_results = None

        snapshot = None
        try:
            snapshot = MainWindow._capture_quality_snapshot(self)
            identity = getattr(self, "_quality_retranslation_identity", None)
            if snapshot is None or identity is None or snapshot.identity[:2] != identity[:2]:
                snapshot = None
        except Exception as exc:  # noqa: BLE001
            snapshot = None
            logger.debug("定向重译后捕获快照失败: %s", exc)
        from ..application.quality_session import QualityCheckRunner, QualitySession

        previous_result = getattr(self, "_quality_last_result", None)
        previous_snapshot = None
        previous_report = None
        if isinstance(previous_result, tuple) and len(previous_result) >= 3:
            previous_snapshot = previous_result[1]
            previous_report = previous_result[2]
        changed_row_ids = tuple(
            target.row_id
            for target in results.get("processed", ())
            if getattr(target, "row_id", "")
        )

        if snapshot is None or not results["processed"]:
            self._show_quality_retranslation_report(results, None)
            return
        final_session = QualitySession(store=MainWindow._quality_store_for_snapshot(self, snapshot))
        if isinstance(self.root, tk.Misc):
            runner = QualityCheckRunner()
            self._quality_final_runner = runner
            self._quality_retranslation_busy = True

            def poll():
                if getattr(self, "_quality_final_runner", None) is not runner or getattr(
                    self, "_closed", False
                ):
                    runner.cancel()
                    return
                outcome = runner.take_latest()
                if outcome is None:
                    self.root.after(40, poll)
                    return
                self._quality_final_runner = None
                self._quality_retranslation_busy = False
                report = (
                    outcome.report if self._quality_snapshot_is_current(outcome.snapshot) else None
                )
                self._show_quality_retranslation_report(results, report)

            try:
                runner.start(
                    snapshot,
                    previous=previous_report,
                    previous_snapshot=previous_snapshot,
                    changed_row_ids=changed_row_ids,
                    session=final_session,
                )
                self.root.after(40, poll)
                return
            except Exception as exc:
                runner.cancel()
                self._quality_final_runner = None
                self._quality_retranslation_busy = False
                logger.warning("启动定向重译复检失败: %s", exc)
                self._show_quality_retranslation_report(results, None)
                return
        try:
            if previous_report is not None and previous_snapshot is not None and changed_row_ids:
                report = final_session.refresh(
                    previous_report,
                    snapshot,
                    changed_row_ids,
                    previous_snapshot=previous_snapshot,
                )
            else:
                report = final_session.inspect(snapshot)
        except Exception as exc:
            logger.debug("定向重译后复检失败: %s", exc)
            report = None
        self._show_quality_retranslation_report(results, report)

    def _show_quality_retranslation_report(self, results, report) -> None:
        from ..application.quality_review import QualitySeverity

        issues_by_row: dict[str, list[str]] = {}
        if report is not None:
            for finding in report.findings:
                if finding.severity is not QualitySeverity.INFO:
                    issues_by_row.setdefault(finding.row_id, []).append(finding.message)
        resolved: list[Any] = []
        still_issues: list[dict[str, Any]] = []
        for target in results["processed"]:
            messages = issues_by_row.get(target.row_id, [])
            if report is None:
                still_issues.append(
                    {
                        "target": target,
                        "messages": ("无法读取当前正文进行复检，请手动重新检查。",),
                    }
                )
            elif messages:
                still_issues.append({"target": target, "messages": tuple(messages)})
            else:
                resolved.append(target)
        report_data = {
            "resolved": resolved,
            "still_issues": still_issues,
            "conflict_skipped": list(results["conflict_skipped"]),
            "failed": list(results["failed"]),
            "cancelled": list(results["cancelled"]),
        }
        self._last_quality_retranslation_report = report_data
        summary = (
            "定向重译结果："
            f"已解决 {len(resolved)} 行，"
            f"仍有问题 {len(still_issues)} 行，"
            f"冲突跳过 {len(report_data['conflict_skipped'])} 行，"
            f"失败 {len(report_data['failed'])} 行，"
            f"取消/未开始 {len(report_data['cancelled'])} 行"
        )
        updater = getattr(self, "update_status", None)
        if callable(updater):
            updater(summary)
        lines = [summary]
        if still_issues:
            lines.append("")
            lines.append("仍有问题：")
            for item in still_issues[:8]:
                target = item["target"]
                lines.append(
                    f"· 第 {target.line_index + 1} 行："
                    + "；".join(str(message) for message in item["messages"][:2])
                )
            if len(still_issues) > 8:
                lines.append(f"… 其余 {len(still_issues) - 8} 行")
        if resolved:
            lines.append("")
            lines.append(
                "已解决行："
                + "、".join(str(target.line_index + 1) for target in resolved[:12])
                + ("…" if len(resolved) > 12 else "")
            )
        if report_data["failed"]:
            lines.append(
                "失败行："
                + "、".join(str(target.line_index + 1) for target in report_data["failed"][:12])
            )
        try:
            messagebox.showinfo("定向重译结果", "\n".join(lines), parent=self.root)
        except Exception as exc:  # noqa: BLE001
            logger.debug("显示定向重译结果失败: %s", exc)

    def _quality_disposition_persistent(self) -> bool:
        session = getattr(getattr(self, "file_importer", None), "session", None)
        context_getter = getattr(self, "_current_book_context", None)
        context = context_getter() if callable(context_getter) else None
        book_id = str(getattr(context, "book_id", "") or getattr(session, "book_id", "") or "")
        if not book_id:
            return False
        try:
            from ..infrastructure.review_store import is_valid_book_id

            if not is_valid_book_id(book_id):
                return False
        except Exception:  # noqa: BLE001
            return False
        storage_paths = getattr(self, "storage_paths", None)
        if getattr(storage_paths, "books_dir", None) is not None:
            return True
        app_paths = getattr(self, "app_paths", None)
        return getattr(app_paths, "data_dir", None) is not None

    def set_quality_disposition(
        self, key: str, disposition: str, expected_revision: int
    ) -> tuple[bool, str]:
        from ..application.quality_session import (
            DISPOSITION_ACKNOWLEDGED,
            DISPOSITION_IGNORED,
            DispositionConflict,
            QualitySession,
        )

        last = getattr(self, "_quality_last_result", None)
        if last is None or len(last) < 3:
            return (False, "暂无质检报告，请先重新检查。")
        generation, snapshot, report = last
        if getattr(self, "_quality_checking", False):
            return (False, "正在复检，请稍后再处理。")
        if getattr(self, "_quality_interruption", None) is not None:
            return (False, "质检报告已过期，请重新检查。")
        if hasattr(
            getattr(self, "_document", None), "version"
        ) and not self._quality_snapshot_is_current(snapshot):
            return (False, "质检报告已过期，请重新检查。")
        if getattr(self, "_quality_write_pending", None) is not None:
            return False, "正在保存质检处理状态，请稍后再处理。"
        session = QualitySession(store=MainWindow._quality_store_for_snapshot(self, snapshot))
        success_message = {
            DISPOSITION_IGNORED: "已忽略此项",
            DISPOSITION_ACKNOWLEDGED: "已标记为已确认",
        }.get(disposition, "已恢复为待处理")

        def write():
            try:
                session.set_disposition(
                    key,
                    disposition,
                    expected_revision=expected_revision,
                    snapshot=snapshot,
                    report=report,
                )
            except DispositionConflict:
                updated = session.reload_dispositions(snapshot, report)
                return updated, False, "处理状态已被其他窗口修改，已刷新为最新状态，请重试。"
            return session.report, True, success_message

        def publish(updated):
            self._quality_last_result = (generation, snapshot, updated)
            MainWindow._apply_quality_report(self, snapshot, updated, preserve_selection=True)
            window = MainWindow._live_quality_window(self)
            if window is not None:
                window.show_result(generation, snapshot, updated, preserve_selection=True)

        after = getattr(getattr(self, "root", None), "after", None)
        if not callable(after):
            try:
                updated, ok, message = write()
            except Exception as exc:
                return False, f"保存质检处理状态失败：{exc}"
            publish(updated)
            return ok, message

        # The worker captures immutable book evidence and the original store only.
        # A detached window may finish its write, but cannot refresh a new book.
        results: queue.SimpleQueue = queue.SimpleQueue()

        def worker():
            try:
                results.put(write())
            except Exception as exc:
                results.put((None, False, f"未能确认处理状态，请重新检查：{exc}"))

        def poll():
            if getattr(self, "_closed", False) or self._quality_write_pending is not results:
                return
            try:
                updated, _, message = results.get_nowait()
            except queue.Empty:
                after(25, poll)
                return
            self._quality_write_pending = None
            if self._quality_last_result is not last:
                return
            window = self._live_quality_window()
            if updated is not None and self._quality_snapshot_is_current(snapshot):
                publish(updated)
            elif window is not None:
                window.refresh_context_state()
            if window is not None:
                window.notice_var.set(message)
            else:
                self.update_status(message)

        self._quality_write_pending = results
        try:
            threading.Thread(target=worker, name="quality-disposition", daemon=True).start()
            after(25, poll)
        except Exception:
            self._quality_write_pending = None
            raise
        window = self._live_quality_window()
        if window is not None:
            window.refresh_context_state()
        return True, "正在保存质检处理状态…"

    def _on_quality_rules_changed(self) -> None:
        if getattr(self, "_quality_last_result", None) is None:
            return
        self._quality_refresh_rules = True
        MainWindow._schedule_quality_incremental_refresh(self)

    def _on_quality_row_indices_changed(self, indices) -> None:
        document = getattr(self, "_document", None)
        if document is None:
            return
        if getattr(self, "_quality_last_result", None) is None:
            MainWindow._notify_quality_context_changed(self)
            return
        row_ids: list[str] = []
        for index in indices:
            try:
                index_int = int(index)
                if 0 <= index_int < document.row_count:
                    row_ids.append(document.row(index_int).row_id)
            except Exception:  # noqa: BLE001
                continue
        if not row_ids:
            return
        pending = getattr(self, "_quality_pending_changed_rows", None)
        if not isinstance(pending, set):
            pending = set()
            self._quality_pending_changed_rows = pending
        pending.update(row_id for row_id in row_ids if row_id)
        MainWindow._schedule_quality_incremental_refresh(self)

    def _schedule_quality_incremental_refresh(self) -> None:
        if getattr(self, "_closed", False):
            return
        if getattr(self, "_quality_last_result", None) is None:
            return
        root = getattr(self, "root", None)
        existing = getattr(self, "_quality_refresh_after_id", None)
        cancel = getattr(root, "after_cancel", None)
        if existing is not None and callable(cancel):
            try:
                cancel(existing)
            except Exception:  # noqa: BLE001
                pass
            self._quality_refresh_after_id = None
        after = getattr(root, "after", None)
        if not callable(after):
            MainWindow._start_quality_incremental_refresh(self)
            return
        try:
            self._quality_refresh_after_id = after(250, self._start_quality_incremental_refresh)
        except Exception:  # noqa: BLE001
            self._quality_refresh_after_id = None

    def _start_quality_incremental_refresh(self) -> None:
        self._quality_refresh_after_id = None
        if getattr(self, "_closed", False):
            return
        last = getattr(self, "_quality_last_result", None)
        pending = getattr(self, "_quality_pending_changed_rows", None)
        rules_changed = getattr(self, "_quality_refresh_rules", False)
        if last is None or not isinstance(pending, set) or not (pending or rules_changed):
            return
        if (
            getattr(self, "_quality_checking", False)
            or getattr(self, "_quality_write_pending", None) is not None
        ):
            MainWindow._schedule_quality_incremental_refresh(self)
            return
        _, previous_snapshot, previous_report = last
        snapshot = MainWindow._try_quality_snapshot(self)
        if snapshot is None:
            return
        changed_rows = tuple(sorted(pending))
        pending.clear()
        self._quality_refresh_rules = False
        self._quality_interruption = None
        from ..application.quality_session import QualitySession

        session = QualitySession(store=MainWindow._quality_store_for_snapshot(self, snapshot))
        root = getattr(self, "root", None)
        after = getattr(root, "after", None)
        if not callable(after):
            report = session.refresh(
                previous_report,
                snapshot,
                changed_rows,
                previous_snapshot=previous_snapshot,
            )
            new_generation = getattr(self, "_quality_check_generation", 0) + 1
            self._quality_check_generation = new_generation
            self._quality_last_result = (new_generation, snapshot, report)
            MainWindow._apply_quality_report(self, snapshot, report, preserve_selection=True)
            window = MainWindow._live_quality_window(self)
            if window is not None:
                window.show_result(new_generation, snapshot, report, preserve_selection=True)
            return
        runner = MainWindow._quality_runner(self)
        new_generation = runner.start(
            snapshot,
            previous=previous_report,
            previous_snapshot=previous_snapshot,
            changed_row_ids=changed_rows,
            session=session,
        )
        self._quality_check_generation = new_generation
        self._quality_checking = True
        self._quality_preserve_selection = True
        window = self._live_quality_window()
        if window is not None:
            window.show_checking(new_generation)
        MainWindow._schedule_quality_poll(self)

    def locate_quality_row(self, row_id: str) -> tuple[str, str]:
        document = getattr(self, "_document", None)
        adapter = getattr(self, "_table_adapter", None)
        table = getattr(self, "translation_table", None)
        if document is None or adapter is None or table is None:
            return ("missing", "正文已变化，请复检")
        index = document.find_row_index(row_id)
        if index < 0:
            return ("missing", "正文已变化，请复检")
        item = adapter.item_id(index)
        if item is None:
            return ("missing", "正文已变化，请复检")
        hidden = item in getattr(self, "_hidden_items", set())
        switched = False
        if hidden:
            filter_var = getattr(self, "_review_filter_var", None)
            current_filter = "全部"
            if filter_var is not None:
                try:
                    current_filter = str(filter_var.get())
                except Exception:  # noqa: BLE001
                    current_filter = "全部"
            yview = None
            try:
                yview = table.yview()
            except Exception:  # noqa: BLE001
                yview = None
            if getattr(self, "_quality_locate_restore", None) is None:
                self._quality_locate_restore = (current_filter, yview)
            if filter_var is not None:
                try:
                    filter_var.set("全部")
                except Exception:  # noqa: BLE001
                    pass
            self.apply_review_filter()
            switched = True
            if item in getattr(self, "_hidden_items", set()):
                return ("missing", "正文已变化，请复检")
        try:
            table.selection_set(item)
            focus = getattr(table, "focus", None)
            if callable(focus):
                focus(item)
            table.see(item)
        except Exception:  # noqa: BLE001
            return ("missing", "正文已变化，请复检")
        self.update_status(f"已定位到第 {index + 1} 行")
        if switched:
            return ("switched", f"已临时切换为“全部”并定位到第 {index + 1} 行")
        return ("ok", f"已定位到第 {index + 1} 行")

    def edit_quality_row(self, row_id: str) -> tuple[str, str] | None:
        code, message = self.locate_quality_row(row_id)
        if code == "missing":
            return (code, message)
        try:
            self.open_context_editor()
        except Exception as exc:  # noqa: BLE001
            return ("error", f"无法打开编辑器：{exc}")
        return ("ok", "已打开译文编辑器；保存后请重新检查。")

    def _restore_quality_locate_filter(self):
        restore = getattr(self, "_quality_locate_restore", None)
        if restore is None:
            return
        self._quality_locate_restore = None
        original_filter, yview = restore
        filter_var = getattr(self, "_review_filter_var", None)
        if filter_var is None:
            return
        try:
            if str(filter_var.get()) != "全部":
                return
            filter_var.set(original_filter)
            self.apply_review_filter()
            table = getattr(self, "translation_table", None)
            if yview and table is not None:
                try:
                    table.yview_moveto(float(yview[0]))
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("恢复质检查看筛选失败: %s", exc)

    def _reset_quality_state_for_document_change(self):
        final_runner = getattr(self, "_quality_final_runner", None)
        if final_runner is not None:
            final_runner.cancel()
            self._quality_final_runner = None
        self._last_quality_retranslation_report = None
        runner = getattr(self, "_quality_check_runner", None)
        if runner is not None:
            try:
                runner.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._quality_check_generation = getattr(self, "_quality_check_generation", 0) + 1
        self._quality_checking = False
        poll_id = getattr(self, "_quality_check_poll_id", None)
        if poll_id is not None:
            root = getattr(self, "root", None)
            cancel = getattr(root, "after_cancel", None)
            if callable(cancel):
                try:
                    cancel(poll_id)
                except Exception:  # noqa: BLE001
                    pass
            self._quality_check_poll_id = None
        self._quality_last_result = None
        self._quality_interruption = None
        self._quality_write_pending = None
        self._quality_locate_restore = None
        self._quality_pending_changed_rows = set()
        self._quality_refresh_rules = False
        self._quality_memory_store = None
        self._quality_preserve_selection = False
        self._quality_retranslation_plan = None
        self._quality_retranslation_queue = []
        self._quality_retranslation_active = None
        self._quality_retranslation_results = None
        self._quality_retranslation_busy = False
        self._quality_retranslation_identity = None
        refresh_after = getattr(self, "_quality_refresh_after_id", None)
        if refresh_after is not None:
            root = getattr(self, "root", None)
            cancel = getattr(root, "after_cancel", None)
            if callable(cancel):
                try:
                    cancel(refresh_after)
                except Exception:  # noqa: BLE001
                    pass
            self._quality_refresh_after_id = None
        window = getattr(self, "_quality_window", None)
        self._quality_window = None
        if window is not None:
            try:
                window.close()
            except Exception as exc:  # noqa: BLE001
                logger.debug("关闭旧质检窗口失败: %s", exc)

    def _build_runtime_project(self) -> "TranslationProject":
        from ..domain.project import TranslationProject

        source_lines = self._document.source_lines()
        target_lines = self._document.target_lines()
        source_path = getattr(getattr(self, "file_importer", None), "current_source_path", None)
        mapping_dir = getattr(getattr(self, "file_importer", None), "current_mapping_dir", None)
        completed_indices = {
            index for index, target in enumerate(target_lines) if target and target.strip()
        }
        manually_edited_indices = {
            index
            for index in range(self._document.row_count)
            if self._document.is_manually_edited(index)
        }
        completed_indices.update(manually_edited_indices)
        session = getattr(getattr(self, "file_importer", None), "session", None)
        chapter_ids: list[str] = list(getattr(session, "line_chapter_ids", ()))
        if len(chapter_ids) != len(source_lines):
            chapter_ids = []
        return TranslationProject(
            project_id="active-session",
            source_path=str(source_path or ""),
            source_fingerprint="",
            file_type="epub" if mapping_dir else "txt",
            mapping_dir=str(mapping_dir or ""),
            original_lines=source_lines,
            line_chapter_ids=chapter_ids,
            translated_lines=target_lines,
            manually_edited_indices=manually_edited_indices,
            completed_indices=completed_indices,
        )

    def _glossary_pairs(self) -> tuple[tuple[str, str], ...]:
        getter = getattr(type(self.config_manager), "get_glossary_rules", None)
        if callable(getter):
            rules = self._effective_glossary_rules()
            return tuple((rule.source, rule.target) for rule in rules)
        terms = self.config_manager.get_glossary().get("terms", [])
        if not isinstance(terms, list):
            return ()
        return tuple(
            (str(term.get("source", "")), str(term.get("target", "")))
            for term in terms
            if isinstance(term, dict)
        )

    def _run_preflight(self, action: str) -> bool:
        if self._automatic_term_flow().defer_translation(action):
            return False
        project = self._build_runtime_project()
        if action == "retranslate":
            # 重译预检必须按全部非空原文估算，而不是把现有译文视为已完成。
            project.translated_lines = [""] * len(project.original_lines)
            project.completed_indices.clear()
            project.manually_edited_indices.clear()
        app_config = self.config_manager.get_app_config()
        api_config = self.config_manager.get_api_config(load_secret=False)
        from ..application.batch_planner import BatchPlanningError
        from ..application.cost_preview import build_cost_preview, format_cost_preview
        from ..application.glossary_runtime import build_snapshot
        from ..application.preflight import PreflightSeverity, build_preflight_report
        from ..application.translation_protocol_capabilities import (
            ProtocolId,
            resolve_translation_capabilities,
        )
        from ..domain.pricing import format_cost, units_to_cost
        from ..domain.translation import TranslationOptions

        batch_size = min(
            MAX_STABLE_TRANSLATION_BATCH_LINES,
            max(1, int(app_config.get("batch_lines", DEFAULT_TRANSLATION_BATCH_LINES))),
        )
        if app_config.get(SMALL_MODEL_MODE_CONFIG_KEY, False):
            batch_size = 1
        options = TranslationOptions(
            target_language=str(app_config.get("target_language", "")),
            model_name=str(api_config.get("model_name", "")),
            batch_size=batch_size,
            temperature=float(api_config.get("temperature", 0.3)),
        )
        budget_note = ""
        if action == "long_context":
            preview = self._long_context_preflight_note(api_config)
            if preview is None:
                return False
            budget, budget_note = preview
        else:
            budget = resolve_standard_budget(
                configured_input_budget=min(
                    MAX_STABLE_TRANSLATION_INPUT_TOKENS,
                    int(app_config.get("batch_max_input_tokens", DEFAULT_TRANSLATION_INPUT_TOKENS)),
                ),
                model_context_tokens=resolve_model_context_tokens(api_config),
                model_max_output_tokens=resolve_model_max_output_tokens(api_config),
                max_batch_lines=batch_size,
            )
        selected_indices = self._selected_row_indices() if action == "selected" else None
        base_prompt = str(app_config.get("translation_prompt", ""))
        is_hunyuan = (
            resolve_translation_capabilities(api_config).protocol_id == ProtocolId.HUNYUAN_MT.value
        )
        glossary_pairs = self._glossary_pairs()
        try:
            report = build_preflight_report(
                project,
                options,
                action=action,
                selected_indices=selected_indices,
                budget=budget,
                base_prompt=base_prompt,
                is_hunyuan=is_hunyuan,
                provider=str(api_config.get("provider", "")),
                glossary_terms=glossary_pairs,
                input_price_per_million=api_config.get("input_price_per_million"),
                output_price_per_million=api_config.get("output_price_per_million"),
            )
        except BatchPlanningError as exc:
            messagebox.showerror("翻译预检", str(exc), parent=self.root)
            return False
        self._last_preflight_report = report

        # C1：只读费用预估；绝不触发网络请求或写入账本。
        glossary_snapshot = None
        effective_getter = getattr(self, "_effective_glossary_rules", None)
        if callable(effective_getter) and glossary_pairs:
            try:
                rules: Any = effective_getter(options.target_language)
                if rules:
                    glossary_snapshot = build_snapshot(
                        target_language=options.target_language, rules=tuple(rules)
                    )
            except Exception as exc:  # noqa: BLE001 - 预估失败不阻断既有预检
                logger.debug("构建预检术语快照失败: %s", exc)
        try:
            cost_preview = build_cost_preview(
                project,
                options,
                action=action,
                provider=str(api_config.get("provider", "")),
                api_config=api_config,
                app_config=app_config,
                selected_indices=selected_indices,
                budget=budget,
                base_prompt=base_prompt,
                is_hunyuan=is_hunyuan,
                glossary_snapshot=glossary_snapshot,
                glossary_terms_count=len(glossary_pairs),
            )
            ledger = self._get_usage_ledger()
            context_getter = getattr(self, "_current_book_context", None)
            context = context_getter() if callable(context_getter) else None
            book_id = str(getattr(context, "book_id", "") or "")
            if ledger is not None and book_id and cost_preview.currency:
                try:
                    summary_rows = ledger.summary(book_id)
                    for row in summary_rows:
                        if row.currency == cost_preview.currency:
                            from dataclasses import replace as _replace

                            cost_preview = _replace(
                                cost_preview,
                                book_spent=units_to_cost(row.spent_units),
                                book_spend_currency=row.currency,
                            )
                            break
                except Exception as exc:  # noqa: BLE001
                    logger.debug("读取本书费用汇总失败: %s", exc)
            self._last_cost_preview = cost_preview
            budget_mode = str(app_config.get("budget_control_mode", "off") or "off")
            if budget_mode == "strict" and cost_preview.pending_lines > 0:
                if ledger is None:
                    messagebox.showerror(
                        "预算控制", "严格预算模式需要可用账本，本次未发送。", parent=self.root
                    )
                    return False
                if not cost_preview.price_configured:
                    messagebox.showerror(
                        "预算控制",
                        "严格预算模式需要完整的输入/输出单价与币种配置；本次请求未发送。",
                        parent=self.root,
                    )
                    return False
                from ..application.spend_control import evaluate_spend
                from ..domain.pricing import cost_units_ceil

                estimated = cost_preview.cost_high or cost_preview.estimated_cost
                required_units = cost_units_ceil(estimated) if estimated is not None else 0
                spend_check = evaluate_spend(
                    ledger,
                    book_id,
                    cost_preview.currency,
                    required_units,
                    mode=budget_mode,
                )
                if not spend_check.allowed:
                    messagebox.showerror(
                        "预算控制",
                        spend_check.message or "等待预算：本次请求会超过本书预算上限。",
                        parent=self.root,
                    )
                    return False
            elif (
                budget_mode == "remind"
                and ledger is not None
                and book_id
                and cost_preview.pending_lines > 0
                and cost_preview.price_configured
            ):
                from ..application.spend_control import evaluate_spend
                from ..domain.pricing import cost_units_ceil

                estimated = cost_preview.cost_high or cost_preview.estimated_cost
                required_units = cost_units_ceil(estimated) if estimated is not None else 0
                spend_check = evaluate_spend(
                    ledger,
                    book_id,
                    cost_preview.currency,
                    required_units,
                    mode=budget_mode,
                )
                warnings_from_budget = spend_check.message if spend_check.warning else ""
            else:
                warnings_from_budget = ""
        except Exception as exc:  # noqa: BLE001 - 费用预览故障保留原预检行为
            logger.warning("费用预估失败: %s", exc)
            self._last_cost_preview = None
            cost_preview = None
            warnings_from_budget = ""

        errors = [
            issue.message for issue in report.issues if issue.severity is PreflightSeverity.ERROR
        ]
        if errors:
            messagebox.showerror("翻译预检", "\n".join(errors), parent=self.root)
            return False
        # 超长模式沿用预算说明，不添加额外的确认对话框。
        warnings = [
            issue.message for issue in report.issues if issue.severity is PreflightSeverity.WARNING
        ]
        if warnings_from_budget:
            warnings.append(warnings_from_budget)
        if warnings and app_config.get("preflight_confirm_warnings", True) and not budget_note:
            dialog_text = (
                "\n".join(warnings)
                + f"\n\n待翻译 {report.pending_lines} 行，预计输入 {report.estimated_input_tokens} token。"
            )
            if cost_preview is not None:
                dialog_text += "\n\n" + format_cost_preview(cost_preview)
            approved = messagebox.askyesno(
                "翻译预检",
                dialog_text + "\n是否继续？",
                parent=self.root,
            )
            if not approved:
                return False
        summary = (
            f"预检通过：待翻译 {report.pending_lines} 行，"
            f"预计输入 {report.estimated_input_tokens} token"
        )
        if cost_preview is not None and cost_preview.price_configured:
            summary += f"；估算 {format_cost(cost_preview.estimated_cost, cost_preview.currency)}"
        if budget_note:
            summary += f"；{budget_note}"
        self.update_status(summary)
        return True

    def _long_context_preflight_note(
        self, api_config
    ) -> "tuple[ResolvedContextBudget, str] | None":
        """解析超长模式的预算并返回预算与展示文案；不可解析时提示并返回 ``None``。

        与运行时共用 ``resolve_long_budget``：预检显示的模式与有效预算必须与
        实际运行一致（LC-13）。
        """
        try:
            requested = self.config_manager.get_long_context_window_tokens()
            budget = resolve_long_budget(
                requested_context_tokens=requested,
                model_context_tokens=resolve_model_context_tokens(api_config),
                model_max_output_tokens=resolve_model_max_output_tokens(api_config),
            )
        except Exception as exc:  # noqa: BLE001 - 预算不可解析必须可见
            logger.error("超长上下文预算解析失败: %s", exc)
            messagebox.showerror("翻译预检", str(exc), parent=self.root)
            return None
        narrative = describe_budget(
            budget, model_context_tokens=resolve_model_context_tokens(api_config)
        )
        self.update_status(f"超长上下文翻译：{narrative.text}")
        return budget, narrative.text

    def _record_translation_usage(self, _result, _mode: str) -> None:
        get_snapshot = getattr(self.translator, "call_if_initialized", None)
        if callable(get_snapshot):
            snapshot = get_snapshot("get_usage_snapshot")
            if isinstance(snapshot, dict):
                self._usage_statistics.record_metrics_delta(snapshot, self._last_usage_snapshot)
                self._last_usage_snapshot = dict(snapshot)
        if _mode == "quality_recheck" and _result is not None:
            MainWindow._on_quality_retranslation_terminal(self, _result)

    def _run_primary_action(self):
        """P1-10：单一上下文主动作。

        工具栏的 ``translate_btn`` 是面向用户的主入口，``refresh_action_state``
        根据当前文档/API/待翻译状态动态切换其文案（导入文件 / 配置 API /
        翻译未完成行 / 重试失败行 / 运行质检）与命令。本方法是其中
        「翻译/导入/配置」分支的统一派发器；F5 菜单与按钮共用同一 command。

        「继续翻译」（F6）是暂停后恢复的显式子分支，保留为独立入口但
        复用同一 controller，避免平行命令分裂。
        """
        if self._table_loading:
            self.update_status("内容仍在加载，请稍候")
            return
        self._show_all_rows()
        if not self.translation_table.get_children():
            self.file_importer.import_file()
        elif self._api_configured is None:
            self._apply_api_status(self.config_manager.is_api_configured())
            self._run_primary_action()
        elif not self._api_configured:
            self.open_settings()
        else:
            # 新手指导：即将开始真实翻译前通知里程碑事件
            onboarding = getattr(self, "onboarding", None)
            if onboarding is not None:
                onboarding.notify("translation_started")
            # §4.1.1：翻译会写整本正文；队列持有同输出时先等待而不是并行写。
            self.translation_controller.start_translation()

    def _remember_recent_file(self, source_path):
        config = self.config_manager.get_app_config()
        recent_files = [path for path in config.get("recent_files", []) if path != str(source_path)]
        recent_files.insert(0, str(source_path))
        config["recent_files"] = recent_files[:8]
        self.config_manager.save_app_config(config)

    def open_recent_project(self):
        """最近项目：优先用 registry 的稳定书籍身份解析真实原文路径（S1-2）。"""
        recent_files = self._recent_source_paths()
        registry = getattr(self, "_book_registry", None)
        clipboard_books = (
            [context for context in registry.recent_books(limit=8) if context.kind == "clipboard"]
            if registry is not None
            else []
        )
        if not recent_files and not clipboard_books:
            self.update_status("没有可打开的最近项目")
            return
        menu = tk.Menu(self.root, tearoff=0)
        for context in clipboard_books:
            menu.add_command(
                label=f"恢复剪贴板书籍 · {context.book_id[:8]}",
                command=lambda selected=context: self.file_importer.restore_clipboard_book(
                    selected
                ),
            )
        for path in recent_files:
            menu.add_command(
                label=path.name,
                command=lambda selected=path: self.file_importer.import_file(str(selected)),
            )
        try:
            menu.tk_popup(self.root.winfo_pointerx(), self.root.winfo_pointery())
        finally:
            menu.grab_release()

    def _recent_source_paths(self) -> list[Path]:
        resolved: list[Path] = []
        registry = getattr(self, "_book_registry", None)
        if registry is not None:
            try:
                for context in registry.recent_books(limit=8):
                    source = getattr(context, "source_path", None)
                    if source is not None and Path(source).exists():
                        resolved.append(Path(source))
            except Exception as exc:  # noqa: BLE001 - registry 不可读时退回配置列表
                logger.warning("读取最近书籍失败: %s", exc)
        for raw in self.config_manager.get_app_config().get("recent_files", []):
            path = Path(raw)
            if path.exists() and path not in resolved:
                resolved.append(path)
        return resolved

    def _continue_translation(self):
        self._show_all_rows()
        self.translation_controller.continue_translation()

    def _on_small_model_mode_changed(self):
        enabled = bool(self._small_model_mode_var.get())
        config = self.config_manager.get_app_config()
        config[SMALL_MODEL_MODE_CONFIG_KEY] = enabled
        if not self.config_manager.save_app_config(config):
            self._small_model_mode_var.set(not enabled)
            messagebox.showerror("保存失败", "无法保存小模型模式设置。", parent=self.root)
            return
        policy = self._refresh_shared_translation_policy()
        if enabled:
            self.update_status(
                f"已开启小模型模式：逐行翻译，主界面与后台队列并发 {policy.max_in_flight_requests}"
            )
        else:
            self.update_status("已关闭小模型模式：恢复按设置分批翻译")
        # 小模型模式与超长上下文互斥：切换后立即刷新超长入口状态，不调用
        # 完整的 refresh_action_state（那会要求文档模型等全部控件就绪）。
        self._refresh_long_context_button_state()

    def _refresh_shared_translation_policy(self):
        policy = build_queue_policy_from_app_config(self.config_manager.get_app_config())
        self._provider_limiter_registry.update_limits(
            configured_max=policy.max_in_flight_requests,
            hard_cap=policy.hard_request_cap,
        )
        queue_manager = getattr(self, "_queue_manager", None)
        refresh_policy = getattr(queue_manager, "refresh_policy", None)
        if callable(refresh_policy):
            refresh_policy(policy)
        return policy

    def _retranslate_all(self):
        self._show_all_rows()
        self.translation_controller.retranslate_all()

    def _translate_selected_rows_with_lease(self) -> None:
        """§4.1.1：稀疏翻译同样占用实际输出，冲突时先等待。"""
        self.translation_controller.translate_selected_rows()

    def _stop_translation_with_lease(self) -> None:
        """停止后不再有写入；立即让出占用，队列可继续。"""
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None:
            flow.pending_action = None
        self.translation_controller.stop_translation()
        self._release_book_write_if_idle()

    def _start_long_context_translation(self) -> None:
        """主界面“超长上下文翻译”：翻译当前文档全部未完成行。

        沿用导入/API 校验、预检、运行锁和自动保存；过滤后的表格不是真相源。
        """
        if self._table_loading:
            self.update_status("内容仍在加载，请稍候")
            return
        self._show_all_rows()
        if not self.translation_table.get_children():
            self.file_importer.import_file()
            return
        if self._api_configured is None:
            self._apply_api_status(self.config_manager.is_api_configured())
        if not self.config_manager.is_api_configured():
            self.open_settings()
            return
        onboarding = getattr(self, "onboarding", None)
        if onboarding is not None:
            onboarding.notify("translation_started")
        self.translation_controller.start_long_context_translation()

    def _on_rows_retranslated(self, row_indices: set[int]) -> None:
        """Keep the manual-edit filter aligned with successful retranslations."""
        for row_index in row_indices:
            item_id = self._table_adapter.item_id(row_index)
            if item_id is not None:
                self._manually_edited_items.discard(item_id)

    def _show_all_rows(self):
        if self._hidden_items:
            self._review_filter_var.set("全部")
            self.apply_review_filter()

    def refresh_action_state(self):
        # 通过 __new__ 构造的最小测试替身可能没有部分属性；与 _has_* 的
        # hasattr 风格保持一致，缺属性时按"无文档"处理。
        if getattr(self, "_table_loading", False):
            if hasattr(self, "start_translation_btn"):
                self.start_translation_btn.config(state=tk.DISABLED)
            if hasattr(self, "retranslate_btn"):
                self.retranslate_btn.config(state=tk.DISABLED)
            self.translate_btn.config(text="正在加载", state=tk.DISABLED)
            return
        # PERF §7：从文档模型读取统计，避免逐行调用 Tk item()。
        source_lines = self._document.source_lines()
        target_lines = self._document.target_lines()
        has_content = bool(source_lines)
        api_configured = self._api_configured
        pending = 0
        completed = 0
        for source, target in zip(source_lines, target_lines, strict=True):
            src = source.strip()
            tgt = target.strip()
            if src:
                if tgt:
                    completed += 1
                else:
                    pending += 1
        is_epub = (
            bool(getattr(self.file_importer, "current_mapping_dir", None))
            if hasattr(self, "file_importer")
            else False
        )
        if not has_content:
            label, state = "导入文件", tk.NORMAL
        elif api_configured is None:
            label, state = "正在检查 API", tk.DISABLED
        elif not api_configured:
            label, state = "配置 API", tk.NORMAL
        elif pending:
            label, state = (
                ("重试失败行" if self._review_filter_var.get() == "质检问题" else "翻译未完成行"),
                tk.NORMAL,
            )
        else:
            label, state = "运行质检", tk.NORMAL
        self.translate_btn.config(
            text=label,
            state=state,
            command=self.run_quality_check
            if not pending and has_content and api_configured
            else self._run_primary_action,
        )
        if (
            hasattr(self, "start_translation_btn")
            and self.start_translation_btn is not self.translate_btn
        ):
            start_state = tk.NORMAL if has_content and pending and api_configured else tk.DISABLED
            self.start_translation_btn.config(state=start_state)
        if hasattr(self, "retranslate_btn"):
            retranslate_state = (
                tk.NORMAL if has_content and completed and api_configured else tk.DISABLED
            )
            self.retranslate_btn.config(state=retranslate_state)
        self._refresh_long_context_button_state(
            has_content=has_content, pending=pending, api_configured=api_configured
        )
        if hasattr(self, "more_actions_menu"):
            menu_state = tk.NORMAL if is_epub else tk.DISABLED
            if hasattr(self, "export_epub_btn"):
                self.export_epub_btn.config(state=menu_state)
            if self._epub_action_index is not None:
                self.more_actions_menu.entryconfigure(self._epub_action_index, state=menu_state)
            bilingual_state = tk.NORMAL if is_epub and has_content else tk.DISABLED
            bilingual_index = getattr(self, "_bilingual_epub_action_index", None)
            if bilingual_index is not None:
                self.more_actions_menu.entryconfigure(bilingual_index, state=bilingual_state)
            image_state = tk.DISABLED if self._image_translation_busy else menu_state
            if self._ai_image_action_index is not None:
                self.more_actions_menu.entryconfigure(
                    self._ai_image_action_index, state=image_state
                )
        export_menu = getattr(self, "_export_menu", None)
        bilingual_export_index = getattr(self, "_bilingual_export_action_index", None)
        if export_menu is not None and bilingual_export_index is not None:
            export_menu.entryconfigure(
                bilingual_export_index,
                state=tk.NORMAL if is_epub and has_content else tk.DISABLED,
            )
        if hasattr(self, "ai_image_translate_btn"):
            image_state = tk.NORMAL if is_epub and not self._image_translation_busy else tk.DISABLED
            self.ai_image_translate_btn.config(state=image_state)
        if hasattr(self, "project_menu"):
            project_image_state = (
                tk.NORMAL if is_epub and not self._image_translation_busy else tk.DISABLED
            )
            if self._project_ai_image_action_index is not None:
                self.project_menu.entryconfigure(
                    self._project_ai_image_action_index, state=project_image_state
                )
        if hasattr(self, "task_summary_label"):
            self.task_summary_label.config(text=f"待翻译 {pending} · 已完成 {completed}")
        # §5.1：只更新控件可用状态（不读词表文件），运行期间冻结、停止后恢复。
        self._update_term_control_states()

    def _update_term_control_states(self) -> None:
        """Allow preselection before import and explain temporary restrictions inline."""
        button = getattr(self, "term_consistency_btn", None)
        if button is None:
            return
        controller = getattr(self, "translation_controller", None)
        frozen = bool(
            getattr(controller, "is_translating", False)
            or getattr(controller, "is_cancelling", False)
        )
        has_document = bool(getattr(getattr(self, "_document", None), "row_count", 0))
        button.configure(state=tk.DISABLED if frozen else tk.NORMAL)
        details_toggle = getattr(self, "term_details_toggle", None)
        if details_toggle is not None:
            details_toggle.configure(state=tk.DISABLED if frozen else tk.NORMAL)
        mode_var = getattr(self, "_term_consistency_state_var", None)
        enabled = bool(mode_var.get()) if mode_var is not None else False
        availability = getattr(self, "feature_availability", None)
        permission_button = getattr(self, "manual_patch_permission_btn", None)
        if permission_button is not None:
            permission_button.configure(
                state=tk.NORMAL
                if has_document
                and enabled
                and not frozen
                and availability is not None
                and availability.allows_manual_learning
                else tk.DISABLED
            )
        for name in ("term_pending_btn", "term_history_btn"):
            action = getattr(self, name, None)
            if action is not None:
                action.configure(state=tk.NORMAL if has_document else tk.DISABLED)
        retry = getattr(self, "term_retry_btn", None)
        if retry is not None:
            retry.configure(
                state=tk.NORMAL
                if has_document
                and enabled
                and not frozen
                and availability is not None
                and availability.allows_translation_repair
                else tk.DISABLED
            )
        stop = getattr(self, "term_stop_btn", None)
        if stop is not None:
            stop.configure(
                state=tk.NORMAL
                if has_document and enabled and not getattr(self, "_term_sync_paused", False)
                else tk.DISABLED
            )
        hint = getattr(self, "_term_availability_text", None)
        if hint is not None:
            if frozen:
                text = "正文任务运行中，停止翻译后可更改开关与人工行修补权限。"
            elif not has_document:
                text = (
                    "已预选：导入书籍后自动识别、填充并同步。"
                    if enabled
                    else "可在导入前预选；导入书籍后可查看待处理项与同步历史。"
                )
            elif not enabled:
                text = "勾选后自动识别原文术语、生成目标语言译名并同步。"
            else:
                text = "本书术语自动维护中；可随时查看术语表，人工行修补权限单独设置。"
            if availability is not None and availability.preview_notice:
                text = availability.preview_notice + "。" + text
            hint.set(text)

    def _set_term_ui_state(self, phase: str, detail: str = "") -> None:
        from ..application.term_consistency_ui_state import TermConsistencyUiState, pause_detail

        binding = getattr(self, "_term_persisted_state", None)
        if binding is not None and binding[:2] == (self._current_book_context(), self._document):
            persisted = binding[2]
            if phase in ("ready", "synced") and persisted.enabled and persisted.has_unfinished_sync:
                phase = "partial"
            if phase == "no_rules" and (
                persisted.capacity_paused
                or persisted.open_runs
                or persisted.pending_sync_changes
                or persisted.pending_overflow_ref
            ):
                phase = "partial"
            reason = pause_detail(persisted)
            if reason and reason != detail:
                detail = f"{detail}；{reason}" if detail else reason

        state = TermConsistencyUiState(phase, detail)
        self._term_ui_state = state
        variable = getattr(self, "_term_status_text", None)
        if variable is not None:
            variable.set(state.text)
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None:
            flow.sync_state_changed(state)
        self._update_term_control_states()

    def _remember_term_state(self, state) -> None:
        self._term_persisted_state = (self._current_book_context(), self._document, state)

    def show_pending_term_work(self) -> None:
        from ..application.term_consistency_ui_state import pause_detail, pending_page

        dialog = tk.Toplevel(self.root)
        dialog.title("术语一致性待处理")
        dialog.transient(self.root)
        dialog.geometry("820x460")
        status = ttk.Label(dialog, text="正在免费检查，未派发 API 请求。", wraplength=780)
        status.pack(fill=tk.X, padx=10, pady=8)
        table_frame = ttk.Frame(dialog)
        table_frame.pack(fill=tk.BOTH, expand=True, padx=10)
        tree = ttk.Treeview(
            table_frame, columns=("row", "kind", "reason"), show="headings", selectmode="extended"
        )
        for column, text, width in (
            ("row", "全文行号", 80),
            ("kind", "分类", 120),
            ("reason", "原因", 560),
        ):
            tree.heading(column, text=text)
            tree.column(column, width=width, stretch=column == "reason")
        scrollbar = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        controls = ttk.Frame(dialog)
        controls.pack(fill=tk.X, padx=10, pady=8)
        language_controls = ttk.Frame(dialog)
        language_controls.pack(fill=tk.X, padx=10, pady=(0, 8))
        binding = (self._current_book_context(), self._document)
        view = {"plan": None, "offset": 0, "version": self._document.version}

        def current():
            return (
                dialog.winfo_exists()
                and binding == (self._current_book_context(), self._document)
                and view["version"] == self._document.version
            )

        def render(plan=None):
            if not current():
                return
            if plan is not None:
                view["plan"], view["offset"] = plan, 0
            tree.delete(*tree.get_children())
            if view["plan"] is None:
                return
            page = None
            saver = getattr(self, "_book_save_coordinator", None)
            store = self._book_glossary_store_for_state()
            book = store.load() if store is not None else None
            if saver is not None and book is not None:
                cache = getattr(self, "_term_completed_plan_cache", None)
                if (
                    cache
                    and cache[3] is view["plan"]
                    and book.consistency.review_index_ref == f"check:{cache[2]}"
                ):
                    stored_page = saver.runtime.completed_pending_page(
                        book.consistency.review_index_ref, offset=view["offset"]
                    )
                    if stored_page is not None:
                        page = stored_page
            if page is None:
                page = pending_page(view["plan"], offset=view["offset"])
            for n, (index, kind, reason) in enumerate(page):
                tree.insert("", tk.END, iid=f"{index}:{n}", values=(index + 1, kind, reason))
            detail = pause_detail(book.consistency) if book is not None else ""
            status.configure(
                text=f"第 {view['offset'] + 1}–{view['offset'] + len(page)} 项；每页最多200项。选中后可定位或明确重试。"
                + (f"\n{detail}" if detail else "")
            )

        def move(delta):
            view["offset"] = max(0, view["offset"] + delta)
            render()

        def selected():
            if not current():
                status.configure(text="书籍或正文已变化，请免费刷新后再操作。")
                return []
            return sorted({int(item.partition(":")[0]) for item in tree.selection()})

        def locate():
            indices = selected()
            if indices:
                self._show_all_rows()
                item = self._table_adapter.item_id(indices[0])
                if item:
                    self.translation_table.selection_set(item)
                    self.translation_table.focus(item)
                    self._table_adapter.see(indices[0])

        def annotate_unknown():
            indices = selected()
            if not indices:
                return
            unknown = [i for i in indices if not self._document.row(i).target_language]
            if not unknown:
                status.configure(text="请先选择译文语言未知的待核行。")
                return
            self.annotate_translation_language(indices=unknown)
            refresh()

        def refresh():
            if binding != (self._current_book_context(), self._document):
                status.configure(text="已切换书籍，请关闭后重新打开。")
                return
            view["version"] = self._document.version
            store = self._book_glossary_store_for_state()
            book = store.load() if store is not None else None
            detail = pause_detail(book.consistency) if book is not None else ""
            message = getattr(self, "_term_storage_error", "") or "正在免费检查…"
            status.configure(text=f"{message}\n{detail}" if detail else message)

            def check_when_idle():
                if not current():
                    return
                worker = getattr(self, "_term_plan_worker", None)
                if (
                    getattr(self, "_term_observation", None)
                    or getattr(self, "_term_plan_busy", False)
                    or (worker is not None and worker.is_alive())
                ):
                    dialog.after(100, check_when_idle)
                    return
                self._start_term_consistency_repair(check_only=True, on_plan_ready=render)

            check_when_idle()

        ttk.Button(controls, text="上一页", command=lambda: move(-200)).pack(side=tk.LEFT)
        ttk.Button(controls, text="下一页", command=lambda: move(200)).pack(side=tk.LEFT)
        ttk.Button(controls, text="定位选中行", command=locate).pack(side=tk.LEFT, padx=4)
        ttk.Button(language_controls, text="标注译文语言…", command=annotate_unknown).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(
            controls,
            text="重试选中行",
            command=lambda: self.retry_selected_term_repairs(selected()),
        ).pack(side=tk.LEFT, padx=4)
        ttk.Button(controls, text="免费刷新", command=refresh).pack(side=tk.LEFT, padx=4)
        ttk.Button(controls, text="重试核验", command=self.retry_book_metadata_verification).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(controls, text="恢复备份", command=self.restore_book_backup).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(controls, text="关闭", command=dialog.destroy).pack(side=tk.RIGHT)
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        refresh()

    def retry_book_metadata_verification(self) -> None:
        context = self._current_book_context()
        importer = self.file_importer
        if context is None or getattr(self.translation_controller, "is_translating", False):
            self.update_status("请先停止翻译，再核验书籍元数据。")
            return
        if self._document.has_dirty_rows:
            self.update_status("当前有未保存更改，请先保存正文或恢复备份，再重试核验。")
            return
        from dataclasses import replace

        from ..application.translation_document import TranslationDocument

        frozen = TranslationDocument()
        frozen.replace(self._document.source_lines(), self._document.target_lines())
        session = replace(importer.session, document=frozen)
        importer._open_book_in_background(session, existing_context=context)

    def _refresh_long_context_button_state(
        self, *, has_content=None, pending=None, api_configured=None
    ):
        """刷新“超长上下文翻译”按钮的可用状态。

        与“翻译未完成行”同一可用条件：有内容、有待翻译行、API 已配置，且小模型
        模式未开启（两者互斥）。不传状态参数时自行读取——用于小模型开关切换后
        的局部刷新，避免依赖完整控制器/文档模型。
        """
        button = getattr(self, "long_context_btn", None)
        if button is None:
            return
        if has_content is None or pending is None or api_configured is None:
            try:
                source_lines = self._document.source_lines()
                target_lines = self._document.target_lines()
                has_content = bool(source_lines)
                pending = sum(
                    1
                    for source, target in zip(source_lines, target_lines, strict=True)
                    if source.strip() and not target.strip()
                )
                api_configured = bool(self._api_configured)
            except AttributeError:
                # 最小测试替身没有文档模型：保持按钮原状，不猜测状态。
                return
        enabled = bool(
            has_content and pending and api_configured and not self._small_model_mode_var.get()
        )
        button.config(state=tk.NORMAL if enabled else tk.DISABLED)

    def _set_save_status(self, status):
        if hasattr(self, "save_status_label"):
            self.save_status_label.config(text=f"保存: {status}")

    def get_table_data(self):
        """PERF §7.5 步骤3：从文档模型返回副本，不调用 Tk API。

        保留方法签名以降低调用方改动。模型数据是业务状态的唯一真相来源。
        """
        return self._document.source_lines(), self._document.target_lines()

    def capture_epub_export_snapshot(self) -> EpubDocumentSnapshot:
        """在主线程一次性提交编辑并捕获双语导出所需的不可变快照。

        不插入 ``update()`` 或分块 ``after()``：提交编辑、读取会话、读取
        ``document.version`` 与复制原/译文 tuple 全部在同一个 Tk 回调内完成。
        """
        editor = getattr(self, "_cell_editor", None)
        if editor is not None:
            editor.save()

        session = getattr(getattr(self, "file_importer", None), "session", None)
        if session is None:
            raise ValueError("当前没有打开的文档")
        if session.kind is not SessionKind.EPUB:
            raise ValueError("当前会话不是 EPUB 项目")
        if session.source_path is None or session.mapping_dir is None:
            raise ValueError("当前 EPUB 会话缺少原文件或映射目录")

        document = session.document
        return EpubDocumentSnapshot(
            session_id=session.session_id,
            document_version=document.version,
            source_path=Path(session.source_path),
            mapping_dir=Path(session.mapping_dir),
            source_lines=tuple(document.source_lines()),
            target_lines=tuple(document.target_lines()),
        )

    # ── 实时保存 ───────────────────────────────────────

    # ── 书籍写占用（总体方案 §4.1.1） ────────────────

    def _release_book_write_lease(self) -> None:
        """释放主窗口持有的本书写占用；幂等，关闭/切书/让出时调用。"""
        leases = getattr(self, "_book_write_lease", None) or ()
        self._book_write_lease = None
        self._book_lease_context_id = None
        for lease in leases:
            try:
                lease.release()
            except Exception:  # noqa: BLE001 - 释放失败不阻断关闭/切书
                logger.debug("释放书籍写占用失败", exc_info=True)

    def _book_output_paths(self):
        importer = getattr(self, "file_importer", None)
        context = self._current_book_context()
        target = getattr(importer, "current_target_path", None)
        mapping = getattr(importer, "current_mapping_dir", None)
        if not target and context is not None:
            target = getattr(context, "target_path", None)
            if target is None and getattr(context, "kind", None) == "clipboard":
                target = context.directory / "clipboard_target.txt"
        return (Path(target) if target else None, Path(mapping) if mapping else None)

    def _expected_save_output(self, target: Path, mapping: Path | None):
        from ..application.book_output_revision import read_output_revision

        expected = getattr(self, "_book_output_revision", None)
        if expected is None:
            return None
        current, _ = self._book_output_paths()
        if current is not None and current.resolve() == target.resolve():
            return expected
        actual = read_output_revision(target, mapping)
        return (actual[0], *expected[1:]) if mapping is not None else actual

    def _acquire_book_write_lease(
        self, action: str, *, notify: bool = True, check_output: bool = True
    ) -> bool:
        """按实际输出/状态资源获取写占用；冲突时给出占用方而非静默禁用。"""
        if getattr(self, "_term_patch_active", False) and action != "保存":
            self.update_status("术语片段正在写入，请先停止剩余修补再开始其他写入。")
            return False
        if getattr(self, "_metadata_annotation_active", False) and action != "保存":
            self.update_status("语言标注正在写入，请先停止剩余标注再编辑或开始其他写入。")
            return False
        getter = getattr(self, "_current_book_context", None)
        context = getter() if callable(getter) else None
        if getattr(getattr(self, "file_importer", None), "book_recovery_only", False) is True:
            detail = "此书的术语状态不可核验。请先使用“恢复新版备份”，再继续写入。"
            self.update_status(detail)
            if notify:
                messagebox.showwarning("书籍恢复", detail, parent=self.root)
            return False
        if context is None:
            # 未登记书籍（旧项目/临时会话）保持既有行为，不新增阻塞。
            return True
        already_held = bool(getattr(self, "_book_write_lease", None)) and (
            getattr(self, "_book_lease_context_id", None) == id(context)
        )
        if not already_held:
            self._release_book_write_lease()
        from ..application.book_write_lease import (
            BookWriteLeaseService,
            WriteIntent,
            WriteLeaseConflict,
        )

        resources_getter = getattr(context, "write_resources", None)
        if not callable(resources_getter):
            return True
        resources = list(cast(list[Path | str], resources_getter()))
        output = getattr(getattr(self, "file_importer", None), "current_target_path", None)
        if output:
            resources.append(Path(output))
        try:
            leases = (
                (self._book_write_lease or [])
                if already_held
                else BookWriteLeaseService().acquire_many(
                    resources,
                    f"主窗口（{action}）",
                    intent=WriteIntent.WRITE,
                )
            )
            if check_output and not getattr(getattr(self, "_autosave", None), "is_saving", False):
                from ..application.book_output_revision import read_output_revision

                try:
                    revision = read_output_revision(*self._book_output_paths())
                    expected = getattr(self, "_book_output_revision", None)
                    if expected is not None and expected != revision:
                        raise RuntimeError("输出已被其他任务更新")
                except Exception:
                    if not already_held:
                        for lease in leases:
                            lease.release()
                    raise
        except WriteLeaseConflict as exc:
            message = BookWriteLeaseService.wait_message(exc)
            self.update_status(message.replace("\n", " "))
            if notify:
                messagebox.showwarning("书籍写入占用", message, parent=self.root)
            return False
        except (OSError, ValueError) as exc:
            logger.warning("获取书籍写占用失败: %s", exc)
            self.update_status(f"无法获取书籍写入权限，未启动写入：{exc}")
            return False
        except RuntimeError as exc:
            dirty = self._document.has_dirty_rows or bool(getattr(self, "_unsaved_edits", False))
            self.update_status(
                f"{exc}，当前未保存更改已保留，请另存或重新打开后处理冲突。"
                if dirty
                else f"{exc}，正在重新读取最新译文；完成后请重试。"
            )
            importer = getattr(self, "file_importer", None)
            reload_output = getattr(importer, "reload_current_output", None)
            if not dirty and callable(reload_output):
                self._release_book_write_lease()
                reload_output(context)
            return False
        self._book_write_lease = leases
        self._book_lease_context_id = id(context)
        return True

    def _schedule_book_lease_retry(self, delay_ms: int) -> None:
        """写占用冲突时保留 dirty，稍后重试保存（等待队列释放）。"""
        if getattr(self, "_book_lease_retry_after_id", None) is not None:
            return
        after = getattr(self.root, "after", None)
        if not callable(after):
            return
        self._book_lease_retry_delay = max(500, int(delay_ms))
        self._book_lease_retry_after_id = after(2000, self._retry_save_after_lease)

    def _retry_save_after_lease(self) -> None:
        self._book_lease_retry_after_id = None
        if getattr(self, "_closed", False):
            return
        self._schedule_save_to_target(getattr(self, "_book_lease_retry_delay", 1000))

    def _release_book_write_if_idle(self) -> bool:
        worker = getattr(getattr(self, "_book_save_coordinator", None), "term_commit_worker", None)
        if worker is not None and worker.has_pending():
            return False
        if getattr(self, "_term_patch_active", False):
            return False
        if getattr(self, "_metadata_annotation_active", False):
            return False
        controller = getattr(self, "translation_controller", None)
        if getattr(controller, "is_translating", False) or getattr(
            controller, "is_cancelling", False
        ):
            return False
        if getattr(getattr(self, "_autosave", None), "state", CLEAN) != CLEAN:
            return False
        if getattr(getattr(self, "_document", None), "has_dirty_rows", False):
            return False
        buffer = getattr(self, "_usage_buffer", None)
        if buffer is not None and buffer.peek()[1]:
            return False
        self._release_book_write_lease()
        return True

    def save_and_yield_book_write(self) -> bool:
        """Only a completed save may hand the actual output to another writer."""
        controller = getattr(self, "translation_controller", None)
        if getattr(controller, "is_translating", False):
            self._stop_translation_with_lease()
            self.update_status("正在停止翻译；保存完成后可再次让出书籍写入权限。")
            return False
        self._schedule_save_to_target(0, explicit=True)
        if not self.flush_pending_save(timeout=10.0) or not self._release_book_write_if_idle():
            self.update_status("本书尚未保存成功，写入权限未让出；请重试保存。")
            return False
        self.update_status("已保存并让出本书写入权限；队列任务可以继续。")
        return True

    def _schedule_save_to_target(self, delay_ms: int = 1000, *, explicit: bool = False):
        """PERF §8：调度自动保存（委托给 AutosaveCoordinator）。
        - 默认 debounce 1000ms（人工编辑），最大延迟 5000ms。
        - delay_ms=0 表示立即保存（停止翻译等关键事件），
          映射到 ``source="flush"`` 跳过 debounce 直接启动。
        - explicit=True 表示用户主动请求保存，不受自动保存偏好限制。
        - 保存期间的新编辑只增加 document.version，不启动并行写入（单飞）。
        - P0-3/P0-5：dirty 状态独立于 target_path 与 autosave。
          剪贴板会话没有 target_path，但仍需显示"有未保存更改"并进入关闭保护。
        - 只有文档模型实际发生变更时才进入 dirty；拒绝或同值更新不保存。
        """
        if self._table_loading:
            return
        buffer = getattr(self, "_usage_buffer", None)
        pending_usage = bool(buffer is not None and buffer.peek()[1])
        if not self._document.has_dirty_rows and not pending_usage:
            return
        app_config = self.config_manager.get_app_config()
        auto_save_enabled = app_config.get("auto_save", True)
        if getattr(self, "_disable_auto_save", False):
            auto_save_enabled = False
        should_save = auto_save_enabled or explicit
        tgt_path = getattr(self, "_explicit_save_path", None) or getattr(
            self.file_importer, "current_target_path", None
        )

        # P0-3：所有来源的文档更新（人工编辑、机器翻译、撤销/重做）
        # 都在这里进入会话 dirty 状态。dirty 与 target_path/autosave 开关
        # 无关；否则剪贴板会话的机器翻译结果无法触发关闭保护。
        self._unsaved_edits = True
        session = getattr(getattr(self, "file_importer", None), "session", None)
        if session is not None:
            session.mark_dirty()
        if delay_ms != 0:
            self._set_save_status("有未保存更改" if tgt_path else "有未保存更改（未指定文件）")

        # 未保存编辑本身持有写权限，与自动保存开关及是否已有输出路径无关。
        if not self._acquire_book_write_lease("保存", notify=False):
            self._set_save_status("等待书籍写入权限")
            if auto_save_enabled and not explicit:
                self._schedule_book_lease_retry(delay_ms)
            return

        # 无 target_path 时只跟踪 dirty 状态，不触发后台写入。
        if not tgt_path:
            context = self._current_book_context()
            if context is not None and getattr(context, "kind", "") == "clipboard":
                tgt_path = context.directory / "clipboard_target.txt"
            else:
                return

        # auto_save=False 时只跟踪 dirty 状态，不触发后台写入
        if not should_save:
            return

        # 同步保存路径到协调器（文件导入后路径可能变化）
        self._autosave.set_save_paths(
            tgt_path,
            getattr(self.file_importer, "current_mapping_dir", None),
        )

        if delay_ms == 0:
            # 立即保存：停止/完成/关闭/显式保存
            self._autosave.mark_dirty(source="flush")
        else:
            self._autosave.mark_dirty(source="edit", debounce_ms=delay_ms)

    def _persist_full_check_pending(self, reason: str) -> None:
        from dataclasses import replace

        from ..application.book_state_mutation import BookStateMutation

        store = self._book_glossary_store_for_state()
        if store is None:
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        try:
            result = BookStateMutation(store, getattr(coordinator, "runtime", None)).commit(
                lambda doc: replace(
                    doc,
                    consistency=replace(
                        doc.consistency,
                        requires_full_check=True,
                        pause_reason=sync_pause_reason(doc.consistency.pause_reason, reason),
                    ),
                )
            )
            self._remember_term_state(result.document.consistency)
            self._set_term_ui_state("partial")
        except Exception as exc:
            logger.error("无法保存术语待核状态，增强任务保持暂停：%s", exc)

    def _on_save_result(self, result: SaveResult) -> None:
        """PERF §8：保存结果回调（在主线程调用）。

        根据协调器状态更新保存状态标签。``AutosaveCoordinator`` 已完成
        状态转换，这里只负责 UI 展示。
        """
        state = self._autosave.state
        if result.succeeded or result.output_revision is not None:
            from ..application.book_output_revision import read_output_revision

            target = getattr(self, "_explicit_save_path", None)
            paths = self._book_output_paths()
            try:
                self._book_output_revision = result.output_revision or read_output_revision(
                    target or paths[0], paths[1]
                )
            except (OSError, ValueError, RuntimeError) as exc:
                self._autosave.mark_save_failed(str(exc))
                self._set_save_status("保存后输出校验失败")
                return
        if result.succeeded and result.metadata_succeeded:
            path = getattr(self, "_explicit_save_path", None)
            if path is not None:
                try:
                    context = self._current_book_context()
                    registry = getattr(self, "_book_registry", None)
                    if context is not None and registry is not None:
                        previous = registry.find_by_target(Path(path))
                        if previous is not None and previous.book_id != context.book_id:
                            messagebox.showwarning(
                                "译文路径已登记在其他书籍",
                                "该译文路径此前登记在另一本书名下。\n本次保存后，该路径改记为当前书籍；"
                                "另一本书仍可按原文路径或“最近书籍”恢复。",
                                parent=self.root,
                            )
                        registry.associate_target(context.book_id, Path(path))
                    self.file_importer.update_session_target_path(Path(path))
                except Exception as exc:
                    self._autosave.mark_save_failed(str(exc))
                    self._set_save_status("保存失败")
                    self.update_status(f"正文已保存，输出路径登记失败，请重试：{exc}")
                    return
                self._explicit_save_path = None
        if state == CLEAN and result.succeeded and result.metadata_succeeded:
            coordinator = getattr(self, "_book_save_coordinator", None)
            if (
                coordinator is not None
                and getattr(self, "_term_recovery_warning", "")
                and getattr(self, "_term_storage_error", "") == self._term_recovery_warning
                and not coordinator.recovery_warning
                and not coordinator.recovery_error
            ):
                self._term_storage_error = coordinator.runtime.term_attempts_recovery_error
                self._term_recovery_warning = ""
            if not self._commit_saved_term_groups(
                result.generation, getattr(result, "publish_receipts", None)
            ):
                return
            self._last_term_save = (
                getattr(self._current_book_context(), "book_id", ""),
                self._document,
                result.generation,
            )
            self._commit_term_inverse()
            self._set_save_status("已保存")
            self._commit_language_annotations(result.generation)
            # P0-5：保存成功时清除未保存标记
            self._unsaved_edits = False
            self._document.clear_dirty()
            buffer = getattr(self, "_usage_buffer", None)
            if buffer is not None:
                # 消费增量已与正文/元数据同代落盘，才能移除待保存副本。
                buffer.acknowledge(getattr(self, "_pending_usage_sequence", 0))
                if buffer.peek()[1]:
                    self._schedule_save_to_target(0)
            session = getattr(getattr(self, "file_importer", None), "session", None)
            if session is not None:
                session.mark_clean()
            # 自动术语模式在保存后继续一致性流程；其他会话保留本地补检。
            availability = getattr(self, "feature_availability", None)
            if availability is not None and availability.allows_translation_repair:
                self.root.after(120, self._auto_term_local_sync)
            # §4.1.1：本次写入已落盘且没有在途翻译时让出写占用，队列可继续。
            controller = getattr(self, "translation_controller", None)
            if not getattr(controller, "is_translating", False):
                self._release_book_write_if_idle()
        elif state == SAVING:
            self._set_save_status("正在保存")
        elif state == SAVE_FAILED:
            builder = getattr(self, "_usage_snapshot_builder", None)
            if builder is not None:
                builder.reset_after_failure()
            self._set_save_status("保存失败")
            if result and result.error_message:
                self.update_status(f"⚠ 自动保存失败: {result.error_message}")
            if result.metadata_error:
                self._term_sync_paused = True
                self._persist_full_check_pending(result.metadata_error)
                self.update_status(f"正文已保存，术语元数据未保存：{result.metadata_error}")
        elif state == DIRTY:
            self._set_save_status("有未保存更改")
        # SAVE_SCHEDULED 视为等待保存
        if state == "SAVE_SCHEDULED":
            self._set_save_status("等待保存")
        if result.maintenance_error:
            self._term_sync_paused = True
            self.update_status(result.maintenance_error)
            self._set_term_ui_state("partial", result.maintenance_error)
        if result.forward_release_error:
            self.update_status(result.forward_release_error)
            self._set_term_ui_state("partial", result.forward_release_error)

    @property
    def has_unsaved_changes(self) -> bool:
        """P0-5：检查是否有未保存的更改。

        dirty 独立于 autosave：自动保存关闭时仍能检测未保存状态；
        保存失败时也视为有未保存更改。
        """
        session = getattr(getattr(self, "file_importer", None), "session", None)
        if session is not None and session.dirty:
            return True
        if self._unsaved_edits:
            return True
        state = self._autosave.state
        return state in (DIRTY, SAVE_FAILED, "SAVE_SCHEDULED")

    def flush_pending_save(self, timeout: float = 5.0) -> bool:
        """PERF §8：等待后台保存完成（窗口关闭时调用）。

        委托给 ``AutosaveCoordinator.flush``，超时返回 False 且明确提示，
        绝不假装已保存。
        """
        if self._autosave.state == CLEAN:
            buffer = getattr(self, "_usage_buffer", None)
            return not self._document.has_dirty_rows and not (
                buffer is not None and buffer.peek()[1]
            )
        ok = self._autosave.flush(timeout=timeout)
        if not ok:
            logger.error("等待自动保存超时（%.1fs），可能丢失未保存数据", timeout)
            self.update_status("⚠ 自动保存超时，部分数据可能未保存")
        return ok

    def confirm_save_before_close(self) -> str:
        """P0-5：关闭前检查未保存更改，返回用户选择。

        返回值：
        - "save"：用户选择保存（调用方应执行保存并检查结果）
        - "discard"：用户选择放弃更改
        - "cancel"：用户取消关闭
        - "proceed"：无需保存，直接继续
        """
        if not self.has_unsaved_changes:
            return "proceed"
        result = messagebox.askyesnocancel(
            "未保存的更改",
            "当前文档有未保存的更改。\n\n是否在关闭前保存？",
            icon=messagebox.WARNING,
        )
        if result is None:
            return "cancel"
        if result:
            return "save"
        return "discard"

    def confirm_save_before_replace(self) -> str:
        """Run the Save/Discard/Cancel guard before replacing the session.

        Closing is handled by ``main.py`` and performs the save after asking.
        Imports need a callback that completes the save before returning, so a
        successful ``save`` choice can safely proceed with session replacement.
        """
        choice = self.confirm_save_before_close()
        if choice != "save":
            return choice
        return "proceed" if self.save_and_flush() else "cancel"

    def confirm_stop_translation_before_replace(self) -> bool:
        """Stop an active translation before replacing the document session.

        A new document must never merely invalidate an active run: the old
        request could continue consuming API quota and its missing terminal
        event would keep the UI in a busy state.  The controller performs the
        cancellation and atomically retires the old run before import commits.
        """
        controller = getattr(self, "translation_controller", None)
        if controller is None or not controller.is_translating:
            return True
        should_stop = messagebox.askyesno(
            "翻译正在进行",
            "当前翻译仍在运行。是否停止当前翻译并切换到新文档？\n\n已完成的译文会保留并触发保存。",
            icon=messagebox.WARNING,
            parent=self.root,
        )
        if not should_stop:
            return False
        return controller.cancel_for_session_replacement()

    def _save_book_document(self, output_path: Path, synchronous: bool = False) -> bool:
        """显式保存与自动保存共享同代提交，另存路径仅在成功后发布。"""
        from ..application.book_write_lease import (
            BookWriteLease,
            BookWriteLeaseService,
            normalize_resource,
        )

        output_path = Path(output_path)
        if self._autosave.is_saving and self._autosave._target_path != output_path:
            self.update_status("已有保存正在进行，请完成后再另存。")
            return False
        had_leases = bool(getattr(self, "_book_write_lease", None))
        current_target, _ = self._book_output_paths()
        if not self._acquire_book_write_lease(
            "保存",
            check_output=current_target is None
            or current_target.resolve() == output_path.resolve(),
        ):
            return False
        leases: list[BookWriteLease] = list(getattr(self, "_book_write_lease", None) or ())
        if not any(
            lease.resource == normalize_resource(output_path) and not lease._released
            for lease in leases
        ):
            try:
                leases.append(
                    BookWriteLeaseService().acquire(output_path, f"主窗口保存:{id(self)}")
                )
            except (RuntimeError, OSError) as exc:
                if not had_leases:
                    self._release_book_write_lease()
                self.update_status(f"未取得目标文件写入权限：{exc}")
                return False
            self._book_write_lease = leases
        self.translation_controller._backup_existing_output(output_path)
        self._explicit_save_path = output_path
        self._autosave.set_save_paths(
            output_path, getattr(self.file_importer, "current_mapping_dir", None)
        )
        self._unsaved_edits = True
        self._autosave.mark_dirty(source="flush")
        self._set_save_status("正在保存")
        if synchronous:
            return self.flush_pending_save(timeout=10.0)
        return True

    def save_and_flush(self) -> bool:
        """P0-5：执行同步保存并等待完成。返回是否成功。"""
        if not self._acquire_book_write_lease("保存"):
            return False
        tgt_path = getattr(self.file_importer, "current_target_path", None)
        if not tgt_path:
            # 剪贴板会话没有目标路径时，关闭/切换会话必须允许 Save As，
            # 否则 Save/Discard/Cancel 守卫中的“保存”分支永远失败。
            saved = self.translation_controller.save_translation(synchronous=True)
            return saved and not self.has_unsaved_changes
        ok = self._save_book_document(Path(tgt_path), True)
        if not ok:
            messagebox.showwarning(
                "保存失败",
                "保存超时或失败，请检查文件权限或磁盘空间。",
            )
        return ok

    def _mark_clean_after_save(self) -> None:
        """P0-3：Ctrl+S 保存成功后清除未保存状态。

        - 重置 ``_unsaved_edits`` 让关闭/切项目守卫不再拦截。
        - 调用 ``AutosaveCoordinator.clear_dirty`` 标记模型行为已保存，
          避免下一次 flush 重复写入。
        - 更新保存状态标签为"已保存"。
        """
        self._unsaved_edits = False
        session = getattr(getattr(self, "file_importer", None), "session", None)
        if session is not None:
            session.mark_clean()
        try:
            self._document.clear_dirty()
        except Exception as exc:
            logger.warning("清除 document dirty 标记失败: %s", exc)
        try:
            self._autosave.mark_clean()
        except Exception as exc:
            logger.warning("清除 autosave dirty 状态失败: %s", exc)
        self._set_save_status("已保存")

    def _debounce(self, key, delay_ms, callback):
        attr = f"_debounce_{key}"
        old_id = getattr(self, attr, None)
        if old_id:
            self.root.after_cancel(old_id)
        setattr(self, attr, self.root.after(delay_ms, callback))

    # ── 窗口打开 ──────────────────────────────────────

    def open_settings(self):
        from ..application.storage_settings import StorageSettingsService
        from .settings_window import SettingsWindow

        # STORAGE-4：数据与存储设置页的后端用例。未接入 app_paths 的
        # 旧调用路径（测试）下 service 为 None，设置页自动隐藏该区域。
        storage_service = None
        if self.app_paths is not None:
            storage_service = StorageSettingsService(
                self.config_manager,
                self.app_paths,
                is_task_active=self._has_unfinished_translation_tasks,
                active_paths=getattr(self, "storage_paths", None),
            )
        SettingsWindow(
            self.root,
            self.config_manager,
            self._on_settings_updated,
            app_paths=self.app_paths,
            storage_service=storage_service,
        )

    def _has_unfinished_translation_tasks(self) -> bool:
        """STORAGE-5：是否存在未完结的翻译任务（主界面或后台队列）。

        数据目录切换前必须确认没有任务正在向旧目录写入，否则会产生
        半新半旧路径（§1 原则）。
        """
        controller = getattr(self, "translation_controller", None)
        if controller is not None and getattr(controller, "is_translating", False):
            return True
        manager = getattr(self, "_queue_manager", None)
        if manager is not None:
            try:
                from ..domain.project import TaskStatus

                unfinished = {
                    TaskStatus.PENDING,
                    TaskStatus.RUNNING,
                    TaskStatus.PAUSED,
                    TaskStatus.PARTIAL,
                }
                summary_getter = getattr(manager, "get_task_summaries", None)
                tasks = cast(
                    list[object],
                    summary_getter() if callable(summary_getter) else manager.get_all_tasks(),
                )
                for task in tasks:
                    if getattr(task, "status", None) in unfinished:
                        return True
            except Exception:  # noqa: BLE001 - 查询失败按无任务处理
                pass
        return False

    def open_onboarding(self):
        """帮助 > 新手指导：手动重新打开引导，忽略自动展示条件。"""
        onboarding = getattr(self, "onboarding", None)
        if onboarding is not None:
            onboarding.start(force=True)

    # ── 术语一致性：身份 / 状态 / 保存链 ───────────────

    def _on_book_context_ready(self, session, context) -> None:
        """会话提交后绑定书籍上下文、保存协调器与消费缓冲。"""
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None:
            flow.cancel(user=False)
        self._reset_quality_state_for_document_change()
        # Finish old-book bookkeeping before handing its write lease to another owner.
        worker = getattr(getattr(self, "_book_save_coordinator", None), "term_commit_worker", None)
        if worker is not None:
            worker.close()
        # 切书/重新导入：旧书的写占用必须先释放，避免锁住已不使用的输出。
        self._release_book_write_lease()
        self._book_context = context
        from ..application.book_output_revision import read_output_revision

        autosave = getattr(self, "_autosave", None)
        if autosave is not None:
            autosave.output_guard = self._expected_save_output
        self._book_output_revision = (
            getattr(session, "output_revision", None)
            if getattr(session, "target_path", None) is not None
            else read_output_revision(*self._book_output_paths())
        )
        self.translation_controller.usage_sink = _BookUsageSink(self)
        if not getattr(self, "_book_usage_polling", False):
            self._book_usage_polling = True
            self.root.after(50, self._drain_book_usage_mailbox)
        self._pending_term_inverse = None
        self._pending_term_groups = {}
        self._term_repair_history = None
        self._term_receipt_retry_generation = None
        self._term_observation = None
        self._last_term_plan = None
        self._last_term_save = None
        self._term_run_bindings = {}
        self._term_finished_runs = {}
        self._prepared_term_open_run = ""
        self._term_sync_paused = False
        self._term_controller_runs = {}
        self._term_committed_rows = {}
        self._term_requested_rows = {}
        self._term_persisted_state = None
        self._term_inherited_repair = None
        self._term_scoped_runs = {}
        self._term_legacy_runs = set()
        self._term_cell_paused_groups = set()
        self._term_cell_interrupted_runs = set()
        self._term_run_followups = set()
        self._auto_term_document_version = -1
        self.translation_controller._term_commit_callback = self._on_term_rows_committed
        self.translation_controller._term_prepare_write_callback = (
            self._prepare_term_translation_writes
        )
        previous = self._book_save_coordinator
        if previous is not None:
            threading.Thread(target=previous.close, name="book-close", daemon=True).start()
        from ..application.book_save_coordinator import BookSaveCoordinator
        from ..application.glossary_usage_store import (
            PendingUsageBuffer,
            UsageSnapshotBuilder,
        )

        try:
            importer = getattr(self, "file_importer", None)
            coordinator = getattr(importer, "prepared_book_coordinator", None)
            if importer is not None:
                importer.prepared_book_coordinator = None
            error = getattr(importer, "book_recovery_error", "")
            if coordinator is None:
                if error:
                    raise RuntimeError(error)
                coordinator = BookSaveCoordinator(context)
                coordinator.reconcile_reopen(tuple(self._document.target_lines()))
            self._term_storage_error = (
                coordinator.recovery_error
                or coordinator.recovery_warning
                or coordinator.runtime.term_attempts_recovery_error
            )
            self._term_recovery_warning = coordinator.recovery_warning
        except Exception as exc:  # noqa: BLE001 - 元数据不可用不阻断正文
            logger.error("初始化书籍保存协调器失败: %s", exc)
            self._book_save_coordinator = None
            self._usage_buffer = None
            self._usage_snapshot_builder = None
            autosave = getattr(self, "_autosave", None)
            if autosave is not None:
                from ..application.book_save_coordinator import BlockedBookSave

                autosave.set_metadata_hook(BlockedBookSave(str(exc)))
            self._term_storage_error = str(exc)
            self._term_sync_paused = True
            self.update_status(f"术语元数据不可用：{exc}")
            self._set_term_ui_state("partial", str(exc))
            return
        self._book_save_coordinator = coordinator
        if (
            getattr(coordinator, "verified_reopen", False)
            and not coordinator.dirty_metadata_indices
            and not getattr(importer, "_prepared_structure_changed", False)
        ):
            self._last_term_save = (context.book_id, self._document, self._document.version)
        self._pending_metadata_operations = {}
        try:
            from ..application.term_sync_history import TermSyncHistory
            from ..application.translation_language_annotation import recover_language_annotations

            if not self._term_storage_error:
                recover_language_annotations(
                    self._document, TermSyncHistory(context.history_dir), coordinator.runtime
                )
                TermSyncHistory(context.history_dir).recover_prepared_groups(
                    self._document, coordinator.runtime, context.glossary_store()
                )
        except Exception as exc:
            logger.warning("语言标注准备记录尚待核验，保留原历史: %s", exc)
        self._usage_buffer = PendingUsageBuffer()
        self._usage_snapshot_builder = UsageSnapshotBuilder(coordinator.runtime)
        from ..application.term_consistency_coordinator import TermWorkLifecycle

        self._term_consistency_coordinator = TermWorkLifecycle()
        autosave = getattr(self, "_autosave", None)
        if autosave is not None:
            autosave.set_metadata_hook(coordinator)
            autosave.set_usage_provider(self._build_usage_delta)
            autosave.receipt_provider = self._freeze_term_receipts
        # 默认开启：本书从未被用户显式关闭时，打开即启用。
        # 用户主动关闭会写入 USER_DISABLED_PAUSE_REASON，重新打开时保持关闭。
        book = context.glossary_store().load()
        self._term_mode_preselection = False
        if (
            book is not None
            and not book.consistency.enabled
            and book.consistency.pause_reason != USER_DISABLED_PAUSE_REASON
        ):
            from dataclasses import replace

            from ..application.book_state_mutation import BookStateMutation

            try:
                BookStateMutation(context.glossary_store(), coordinator.runtime).commit(
                    lambda document: document.with_consistency(
                        replace(document.consistency, enabled=True)
                    )
                )
            except Exception as exc:
                self.update_status(f"默认启用术语一致性未保存，请重新勾选：{exc}")
        self._refresh_term_consistency_control(session)
        self._schedule_book_maintenance(coordinator)
        if self._term_storage_error:
            self._term_sync_paused = True
            self.update_status(self._term_storage_error)
            self._set_term_ui_state("partial", self._term_storage_error)
            return
        self._reconcile_candidate_adoptions(context)
        self._observe_global_glossary(
            context, background=True, on_done=lambda: self._restore_term_sync_after_open(context)
        )

    def _restore_term_sync_after_open(self, context) -> None:
        """Expose durable unfinished work and rebuild a free plan after observation."""
        if context is not self._current_book_context():
            return
        self._refresh_term_consistency_control()
        store = self._book_glossary_store_for_state()
        if store is None:
            return
        book = store.load()
        if book is None or not book.consistency.enabled:
            return
        self._term_sync_paused = bool(
            sync_pause_reason(book.consistency.pause_reason, "") or book.consistency.capacity_paused
        )
        flow = self._automatic_term_flow()
        flow.start()
        if flow.phase in {"running", "ready"} or not book.consistency.has_unfinished_sync:
            return
        self._set_term_ui_state("partial")
        availability = getattr(self, "feature_availability", None)
        if (
            availability is None
            or not availability.allows_translation_repair
            or getattr(self, "_term_storage_error", "")
        ):
            return
        document = self._document
        epoch = getattr(self, "_term_sync_epoch", 0)

        def check(languages=None, unresolved=False):
            if (
                getattr(self, "_closed", False)
                or context is not self._current_book_context()
                or document is not self._document
                or epoch != getattr(self, "_term_sync_epoch", 0)
            ):
                return
            latest = store.load()
            if latest is None or not latest.consistency.enabled:
                return
            worker = getattr(self, "_term_plan_worker", None)
            if (
                getattr(self, "_table_loading", False)
                or getattr(self, "_term_observation", None)
                or getattr(self, "_term_plan_busy", False)
                or (worker is not None and worker.is_alive())
                or getattr(self, "_term_patch_active", False)
                or getattr(self.translation_controller, "is_translating", False)
            ):
                self.root.after(100, lambda: check(languages, unresolved))
                return
            if languages is None:
                from ..domain.glossary import normalize_target_language

                try:
                    pending = _book_pending_changes(latest, context)
                except Exception as exc:
                    self._set_term_ui_state("partial", f"术语待办无法核验：{exc}")
                    return
                configured = normalize_target_language(
                    self.config_manager.get_app_config().get("target_language", "")
                )
                other_languages = {
                    normalize_target_language(item.language)
                    for item in (*pending.values(), *latest.consistency.open_runs.values())
                }
                for i in range(document.row_count):
                    row = document.row(i)
                    if row.target.strip() and row.target_language:
                        other_languages.add(normalize_target_language(row.target_language))
                languages = sorted(other_languages - {""}) or [configured]
            language, *remaining = languages

            def next_language(plan):
                self.root.after(
                    100, lambda: check(remaining, unresolved or not plan.is_fully_synced)
                )

            self._start_term_consistency_repair(
                auto=True,
                check_only=True,
                check_language=language,
                on_plan_ready=next_language if remaining else None,
                keep_full_check=unresolved or bool(remaining),
            )

        self.root.after(80, check)

    def _schedule_book_maintenance(self, coordinator) -> None:
        def tick():
            if (
                getattr(self, "_closed", False)
                or getattr(self, "_book_save_coordinator", None) is not coordinator
            ):
                return
            threading.Thread(
                target=lambda: coordinator.run_maintenance(idle=True),
                name="book-maintenance",
                daemon=True,
            ).start()
            if coordinator.maintenance_error:
                self._term_sync_paused = True
                self._set_term_ui_state("partial", coordinator.maintenance_error)
            self.root.after(30000, tick)

        self.root.after(30000, tick)

    def _reconcile_candidate_adoptions(self, context) -> None:
        """S3-3：重开时按操作 ID 补齐“规则已采用、候选回执未写”的记录。"""
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = getattr(coordinator, "runtime", None)
        if runtime is None or context is None:
            return
        from ..application.candidate_confirmation import reconcile_adoption_receipts
        from ..application.candidate_store import CandidateStore

        try:
            store = context.glossary_store()
            document = store.load()
            if document is None or not document.consistency.unacknowledged_candidate_adoptions:
                return
            reconciled = reconcile_adoption_receipts(
                CandidateStore(context.directory), store, runtime
            )
            if reconciled:
                logger.info("已补齐候选采用回执 %d 条", reconciled)
        except Exception as exc:  # noqa: BLE001 - 失败保留回执，下次重开继续
            logger.warning("补齐候选采用回执失败: %s", exc)

    def _term_rule_rows(self):
        from ..application.term_consistency import PlanRow

        return tuple(
            PlanRow(
                i,
                row.row_id,
                row.source,
                row.target,
                row.manually_edited,
                row.target_language,
                row.metadata_revision,
                row.edit_revision,
            )
            for i in range(self._document.row_count)
            for row in (self._document.row(i),)
        )

    def _observe_global_glossary(
        self, context, *, force_refresh=False, background=False, on_done=None
    ):
        """比较持久有效规则快照；撤除保护与观察基线一起原子提交。"""
        from dataclasses import replace

        from ..application.book_state_mutation import BookStateMutation
        from ..application.term_consistency import PlanRow
        from ..application.term_rule_changes import prepare_rule_transition, rule_catalog
        from ..domain.glossary import GlossaryRule
        from ..infrastructure.term_snapshot_codec import CanonicalRuleEncoder

        observation = object()
        self._term_observation = observation

        def finish():
            self._term_observation = None
            if callable(on_done):
                on_done()

        def fail(exc):
            self._term_observation = None
            self._term_sync_paused = True
            self._persist_full_check_pending(f"全局规则观察失败，保留原基线：{exc}")
            self.update_status(f"全局规则未同步：{exc}")

        store = context.glossary_store()
        document = store.load()
        if document is None:
            self._term_observation = None
            return
        snapshot = self.config_manager.get_glossary()
        try:
            self._ensure_global_glossary_readable()
        except RuntimeError as exc:
            fail(exc)
            return
        global_rules = tuple(
            GlossaryRule.from_mapping(
                item, default_target_language=str(snapshot.get("legacy_target_language", ""))
            )
            for item in snapshot["terms"]
        )
        digest = CanonicalRuleEncoder().encode(global_rules).digest
        runtime = getattr(getattr(self, "_book_save_coordinator", None), "runtime", None)
        if runtime is None:
            fail("运行库不可用，观察未完成")
            return
        try:
            ref = document.consistency.last_observed_effective_rules_ref
            if document.consistency.last_observed_global_digest and not ref:
                raise ValueError("旧有效规则快照缺失，无法核验撤除保护，请恢复一致备份")
            old_rules = (
                runtime.resolve_snapshot(ref, verify=True)
                if ref
                else rule_catalog(global_rules, document)
            )
        except Exception as exc:
            reason = f"术语恢复错误：旧有效规则引用无法核验，请恢复一致备份：{exc}"
            self._term_storage_error = reason
            runtime.enhancement_error = reason
            fail(reason)
            return
        if document.consistency.last_observed_global_digest == digest and not force_refresh:
            finish()
            return
        try:
            self._ensure_term_storage_writable()
            new_rules = rule_catalog(global_rules, document)
            removed = {rule.key for rule in old_rules} - {rule.key for rule in new_rules}
        except Exception as exc:
            fail(exc)
            return

        def release_pins(pins):
            # §4.3.1：本次准备的新有效规则快照在 JSON 发布或放弃后释放，
            # 发布之前由准备凭证固定，GC 不得回收。
            for token in pins:
                try:
                    runtime.delete_prepare_token(token)
                except RuntimeError:
                    logger.warning("释放有效规则快照准备凭证失败: %s", token)

        def prepare(rows, pins):
            updated = prepare_rule_transition(
                document,
                document,
                global_rules=global_rules,
                runtime=runtime,
                rows=rows,
                old_catalog=old_rules,
                pins=pins,
            )
            ref = updated.consistency.last_observed_effective_rules_ref
            if not ref:
                node, _ = runtime.import_encoded_snapshot(
                    CanonicalRuleEncoder().encode(new_rules), pins=pins
                )
                ref = node.digest
            return replace(
                updated,
                consistency=replace(
                    updated.consistency,
                    last_observed_effective_rules_ref=ref,
                    last_observed_global_digest=digest,
                ),
            )

        def publish(updated):
            try:
                BookStateMutation(store, runtime).commit(
                    lambda _doc: updated, expected_revision=document.revision
                )
            except Exception as exc:
                fail(exc)
                return
            finally:
                ref = updated.consistency.forward_only_policies_ref
                if ref and ref != document.consistency.forward_only_policies_ref:
                    runtime.delete_prepare_token(f"set-{ref}")
            finish()

        if not removed or not background:
            pins: list[str] = []
            try:
                updated = prepare(self._term_rule_rows() if removed else (), pins)
            except Exception as exc:
                release_pins(pins)
                fail(exc)
                return
            try:
                publish(updated)
            finally:
                release_pins(pins)
            return

        active_document = self._document
        version = active_document.version
        rows = []

        results = queue.SimpleQueue()

        def still_current():
            if (
                getattr(self, "_closed", False)
                or self._current_book_context() is not context
                or getattr(self, "_term_observation", None) is not observation
            ):
                return False
            if active_document.version != version or self._document is not active_document:
                self._observe_global_glossary(
                    context, force_refresh=force_refresh, background=True, on_done=on_done
                )
                return False
            return True

        def worker():
            pins: list[str] = []
            try:
                results.put((prepare(rows, pins), pins))
            except Exception as exc:
                results.put((exc, pins))

        def poll():
            valid = still_current()
            try:
                updated, pins = results.get_nowait()
            except queue.Empty:
                self.root.after(25, poll)
                return
            if not valid:
                if not isinstance(updated, Exception):
                    ref = updated.consistency.forward_only_policies_ref
                    if ref and ref != document.consistency.forward_only_policies_ref:
                        runtime.delete_prepare_token(f"set-{ref}")
                release_pins(pins)
                return
            if isinstance(updated, Exception):
                release_pins(pins)
                fail(updated)
            else:
                try:
                    publish(updated)
                finally:
                    release_pins(pins)

        def freeze(index=0):
            if not still_current():
                return
            end = min(index + 256, active_document.row_count)
            for row_index in range(index, end):
                row = active_document.row(row_index)
                rows.append(
                    PlanRow(
                        row_index,
                        row.row_id,
                        row.source,
                        row.target,
                        row.manually_edited,
                        row.target_language,
                        row.metadata_revision,
                        row.edit_revision,
                    )
                )
            if end < active_document.row_count:
                self.root.after(1, lambda: freeze(end))
            else:
                threading.Thread(target=worker, name="global-term-observation", daemon=True).start()
                self.root.after(25, poll)

        self.root.after(1, freeze)

    def _on_full_metadata_required(self, session) -> None:
        autosave = getattr(self, "_autosave", None)
        if autosave is not None:
            autosave.mark_full_metadata_pending()

    def _drain_book_usage_mailbox(self) -> None:
        if self._book_usage_closed:
            return
        self._drain_term_commit_results()
        while True:
            try:
                context, document, rows = self._book_usage_mailbox.get_nowait()
            except queue.Empty:
                break
            if context is self._current_book_context() and document is self._document:
                self._on_usage_rows(rows)
        self.root.after(50, self._drain_book_usage_mailbox)

    def _drain_term_commit_results(self) -> None:
        coordinator = getattr(self, "_book_save_coordinator", None)
        worker = getattr(coordinator, "term_commit_worker", None)
        if worker is None:
            return
        results = worker.drain()
        for batch, error in results:
            if error is not None:
                self._term_sync_paused = True
                self.update_status(f"正文已提交，术语同步记录失败；已暂停增强工作：{error}")
                controller = self.translation_controller
                if getattr(controller, "_current_run_id", None) == batch.controller_run:
                    controller.stop_translation()
        if results:
            self._release_book_write_if_idle()

    def _on_usage_rows(self, rows: list[dict[str, object]]) -> None:
        """接收真实提交的消费描述符，等待下一次同代保存落盘。"""
        buffer = getattr(self, "_usage_buffer", None)
        if buffer is None or not rows:
            return
        row_ids = {}
        for row in rows:
            index = row.get("index")
            if (
                isinstance(index, int)
                and not isinstance(index, bool)
                and 0 <= index < self._document.row_count
            ):
                current = self._document.row(index)
                if row.get("row_id", current.row_id) != current.row_id:
                    continue
                if ("committed_target" in row and row["committed_target"] != current.target) or (
                    "committed_source" in row and row["committed_source"] != current.source
                ):
                    continue
                row_ids[index] = self._document.row_id(index)
        if not row_ids:
            return
        # The activity worker can coalesce several dispatches. Group by the
        # frozen identity instead of replacing it with the mailbox-drain version.
        batches = {}
        for row in rows:
            identity = (
                str(row.get("run_id", "")),
                int(cast(int, row.get("dispatch_seq", 0))),
                int(cast(int, row.get("dispatch_revision", 0))),
                str(row.get("protocol_id", "")),
                str(row.get("execution_digest", "")),
                int(cast(int, row.get("book_revision", -1))),
                bool(row.get("normal_translation", False)),
            )
            batches.setdefault(identity, []).append(row)
        for identity, batch_rows in batches.items():
            (
                run_id,
                dispatch_seq,
                dispatch_revision,
                protocol_id,
                execution_digest,
                book_revision,
                normal_translation,
            ) = identity
            buffer.submit(
                batch_rows,
                row_ids=row_ids,
                run_id=run_id,
                dispatch_seq=dispatch_seq,
                dispatch_revision=dispatch_revision,
                protocol_id=protocol_id,
                execution_digest=execution_digest,
                book_revision=book_revision,
                normal_translation=normal_translation,
            )
        # 与正文/元数据同代保存：用 debounce 合并连续批次，不逐批强制写盘。
        self._schedule_save_to_target()

    def _build_usage_delta(self):
        """冻结本代消费增量（供 autosave 在同一事务落盘）。"""
        buffer = self._usage_buffer
        builder = self._usage_snapshot_builder
        if buffer is None or builder is None:
            return (), (), ()
        from ..application.glossary_usage_store import PendingUsage, usage_payload

        sequence, records = buffer.peek()
        if not records:
            self._pending_usage_sequence = sequence
            return (), (), ()
        self._pending_usage_sequence = sequence

        def encode_frozen():
            resolved: list[PendingUsage] = []
            nodes: dict[str, object] = {}
            for record in records:
                digest, node = (
                    builder.node_for_rules(record.rule_objects)
                    if record.rule_objects
                    else builder.node_for(record.rules_json)
                )
                if node is not None and digest:
                    nodes[digest] = node
                resolved.append(
                    PendingUsage(
                        sequence=record.sequence,
                        row_index=record.row_index,
                        row_id=record.row_id,
                        language=record.language,
                        batch_id=record.batch_id,
                        rules_json=record.rules_json,
                        rule_objects=record.rule_objects,
                        rules_digest=digest or record.rules_digest,
                        hits=record.hits,
                        run_id=record.run_id,
                        dispatch_seq=record.dispatch_seq,
                        dispatch_revision=record.dispatch_revision,
                        protocol_id=record.protocol_id,
                        execution_digest=record.execution_digest,
                        book_revision=record.book_revision,
                        normal_translation=record.normal_translation,
                        source_sha=record.source_sha,
                        target_sha=record.target_sha,
                        metadata_revision=record.metadata_revision,
                        edit_revision=record.edit_revision,
                    )
                )
            usage, batches = usage_payload(resolved)
            return usage, batches, tuple(nodes.values())

        return encode_frozen

    def _current_book_context(self):
        return getattr(self, "_book_context", None)

    def _book_glossary_store_for_state(self):
        context = self._current_book_context()
        if context is not None:
            return context.glossary_store()
        return self._current_book_glossary_store()

    def _refresh_term_consistency_control(self, session=None) -> None:
        store = self._book_glossary_store_for_state()
        enabled = (
            bool(getattr(self, "_term_mode_preselection", False))
            if self._document.row_count == 0 and store is None
            else False
        )
        allow_manual = False
        state = None
        if store is not None:
            document = store.load()
            if document is not None:
                state = document.consistency
                self._remember_term_state(state)
                enabled = document.consistency.enabled
                allow_manual = document.consistency.allow_manual_term_patches
        disable_unsaved = getattr(self, "_term_disable_unsaved_binding", None) == (
            self._current_book_context(),
            self._document,
        )
        if disable_unsaved:
            enabled = False
        variable = getattr(self, "_term_consistency_state_var", None)
        if variable is not None:
            variable.set(enabled)
        self._set_term_ui_state(
            "stopped"
            if disable_unsaved
            else "partial"
            if getattr(self, "_term_storage_error", "")
            or (enabled and state is not None and state.has_unfinished_sync)
            else "ready"
            if enabled
            else "disabled",
            "本次已停止，关闭状态未保存"
            if disable_unsaved
            else getattr(self, "_term_storage_error", ""),
        )
        permission_var = getattr(self, "_manual_patch_permission_var", None)
        if permission_var is not None:
            permission_var.set(allow_manual)
        self._update_term_control_states()

    def _on_term_consistency_toggled(self) -> None:
        """保存本书模式选择，再考虑是否安排工作；失败还原显示。"""
        if not self._term_action_allowed():
            self._term_consistency_state_var.set(False)
            return
        enabled = bool(self._term_consistency_state_var.get())
        controller = getattr(self, "translation_controller", None)
        if getattr(controller, "is_translating", False) or getattr(
            controller, "is_cancelling", False
        ):
            self._term_consistency_state_var.set(not enabled)
            self.update_status("正文任务运行中，停止后可切换术语一致性模式。")
            return
        store = self._book_glossary_store_for_state()
        if store is None:
            if self._document.row_count == 0:
                self._term_mode_preselection = enabled
                self.update_status(
                    "已预选术语一致性；导入书籍后自动识别、填充并同步。"
                    if enabled
                    else "已取消术语一致性预选。"
                )
                self._set_term_ui_state(
                    "ready" if enabled else "disabled", "导入新书后生效" if enabled else ""
                )
                return
            self.update_status("当前正文尚未登记书籍身份，请重新导入后启用术语一致性。")
            self._term_consistency_state_var.set(not enabled)
            return
        if not enabled:
            self.stop_term_sync()

        from dataclasses import replace

        from ..application.book_state_mutation import BookStateMutation

        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        mutation = BookStateMutation(store, runtime)
        try:
            mutation.commit(
                lambda document: document.with_consistency(
                    replace(
                        document.consistency,
                        enabled=enabled,
                        pause_reason=(
                            ""
                            if document.consistency.pause_reason == USER_DISABLED_PAUSE_REASON
                            else document.consistency.pause_reason
                        )
                        if enabled
                        else document.consistency.pause_reason or USER_DISABLED_PAUSE_REASON,
                    )
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("保存术语一致性模式失败: %s", exc)
            self._term_consistency_state_var.set(False)
            reason = f"模式状态未保存：{exc}" if enabled else f"本次已停止，关闭状态未保存：{exc}"
            if not enabled:
                self._term_disable_unsaved_binding = (self._current_book_context(), self._document)
                self._set_term_ui_state("stopped", reason)
            self.update_status(reason)
            messagebox.showerror("术语一致性", reason, parent=self.root)
            return
        self._term_disable_unsaved_binding = None
        if enabled:
            self._term_sync_paused = False
            sync = getattr(self, "_term_consistency_coordinator", None)
            if sync is not None:
                sync.resume()
            self.update_status("术语一致性已启用；正在自动识别、填充并同步本书术语。")
            if not self.feature_availability.allows_translation_repair:
                self.update_status(self.feature_availability.preview_notice or "术语一致性已启用")
        else:
            self.update_status("术语一致性已关闭；已保存的规则和待办会保留。")
        self._refresh_term_consistency_control()

        if enabled:
            flow = self._automatic_term_flow()
            flow.cancelled_by_user = False
            flow.start()

    @_term_feature_required(manual=True)
    def _on_manual_patch_permission_toggled(self) -> None:
        """按本书保存“允许自动修补其他人工行术语片段”（默认关闭）。"""
        controller = getattr(self, "translation_controller", None)
        if getattr(controller, "is_translating", False) or getattr(
            controller, "is_cancelling", False
        ):
            self._manual_patch_permission_var.set(not self._manual_patch_permission_var.get())
            self.update_status("正文任务运行中，停止后可修改人工行修补权限。")
            return
        store = self._book_glossary_store_for_state()
        if store is None:
            self._manual_patch_permission_var.set(not self._manual_patch_permission_var.get())
            return
        allowed = bool(self._manual_patch_permission_var.get())
        from dataclasses import replace

        from ..application.book_state_mutation import BookStateMutation

        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        try:
            BookStateMutation(store, runtime).commit(
                lambda document: document.with_consistency(
                    replace(document.consistency, allow_manual_term_patches=allowed)
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("保存人工补丁权限失败: %s", exc)
            self._manual_patch_permission_var.set(not allowed)
            messagebox.showerror("术语一致性", f"权限未保存：{exc}", parent=self.root)
            return
        self.update_status(
            "已允许自动修补其他人工行的确定术语片段。" if allowed else "已关闭人工行自动片段修补。"
        )

    def run_term_consistency_repair(self) -> None:
        """工具菜单入口：仅模式启用且有已有译文时可执行。"""
        store = self._book_glossary_store_for_state()
        if store is None:
            messagebox.showinfo("补充术语修复", "当前没有可用的本书术语状态。", parent=self.root)
            return
        document = store.load()
        if document is None or not document.consistency.enabled:
            messagebox.showinfo(
                "补充术语修复",
                "请先勾选「术语一致性」并保存本书规则；关闭状态只保留待办。",
                parent=self.root,
            )
            return
        if not self.feature_availability.allows_translation_repair:
            self.update_status(self.feature_availability.preview_notice or "自动修复尚未开放")
            messagebox.showinfo(
                "补充术语修复",
                self.feature_availability.preview_notice
                or "当前版本只提供存储预览，自动修复尚未开放。",
                parent=self.root,
            )
            return
        self._start_term_consistency_repair()

    @_term_feature_required(manual=True)
    def apply_pending_manual_term_patches(self) -> None:
        """工具菜单：预览并一键应用人工行的确定术语片段（§5.4）。"""
        store = self._book_glossary_store_for_state()
        if store is None:
            messagebox.showinfo(
                "应用人工术语片段", "当前没有可用的本书术语状态。", parent=self.root
            )
            return
        document = store.load()
        if document is None or not document.consistency.enabled:
            messagebox.showinfo(
                "应用人工术语片段",
                "请先启用「术语一致性」；关闭状态只保留待办。",
                parent=self.root,
            )
            return
        if not self.feature_availability.allows_translation_repair:
            messagebox.showinfo(
                "应用人工术语片段",
                self.feature_availability.preview_notice
                or "当前版本只提供存储预览，自动修复尚未开放。",
                parent=self.root,
            )
            return
        self._start_term_consistency_repair(apply_manual=True)

    def _current_book_glossary_store(self):
        """Resolve the current session's book glossary store, or ``None``.

        优先使用稳定书籍身份（TXT/EPUB/剪贴板统一）；旧会话回退到 EPUB
        映射目录，保证兼容既有行为。
        """
        context = getattr(self, "_book_context", None)
        if context is not None:
            return context.glossary_store()
        mapping_dir = getattr(getattr(self, "file_importer", None), "current_mapping_dir", None)
        if not mapping_dir:
            return None
        from ..application.book_glossary_store import BookGlossaryStore

        return BookGlossaryStore.for_directory(mapping_dir)

    # ── 术语一致性：语言标注 / 历史 / 恢复 / 兼容导出 ───

    def _term_sync_history(self):
        context = self._current_book_context()
        if context is None:
            return None
        from ..application.term_sync_history import TermSyncHistory

        return TermSyncHistory(context.history_dir, glossary_store=context.glossary_store())

    def _selected_row_indices(self) -> list[int]:
        selection = self.translation_table.selection()
        indices = []
        for item in selection:
            index = self._table_adapter.find_row_index(item)
            if index is not None and index >= 0:
                indices.append(index)
        return sorted(set(indices))

    def _prompt_language_dialog(
        self,
        title: str,
        *,
        prompt: str = "为已有译文标注语言（不会调用 API）：",
        extra_languages: tuple[str, ...] = (),
    ) -> str | None:
        """显式选择语言：初始“请选择”，不读取当前翻译下拉框当默认事实。"""
        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.transient(self.root)
        dialog.grab_set()
        dialog.resizable(False, False)
        from ..domain.glossary import normalize_target_language

        options = {
            "简体中文": "zh-hans",
            "繁体中文": "zh-hant",
            "英语": "en",
            "日语": "ja",
            "韩语": "ko",
            "法语": "fr",
            "德语": "de",
            "西班牙语": "es",
            "俄语": "ru",
        }
        for language in extra_languages:
            normalized = normalize_target_language(language)
            if normalized and normalized not in options.values():
                options[normalized] = normalized
        chosen = tk.StringVar(value="请选择")
        result: dict[str, str | None] = {"value": None}

        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=prompt).pack(anchor=tk.W)
        combo = ttk.Combobox(
            frame,
            textvariable=chosen,
            values=("请选择", *options),
            state="readonly",
            width=24,
        )
        combo.pack(fill=tk.X, pady=(8, 8))

        def _confirm() -> None:
            selection = chosen.get()
            if selection == "请选择":
                messagebox.showinfo(title, "请选择语言后再确认。", parent=dialog)
                return
            result["value"] = normalize_target_language(options[selection])
            dialog.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill=tk.X)
        ttk.Button(buttons, text="确定", command=_confirm).pack(side=tk.RIGHT)
        ttk.Button(buttons, text="取消", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 8))
        self.root.wait_window(dialog)
        return result["value"]

    def _metadata_action_context(self):
        if getattr(self, "_metadata_annotation_active", False):
            self.update_status("语言标注正在执行，请先停止剩余标注。")
            return None
        controller = getattr(self, "translation_controller", None)
        if (
            getattr(controller, "is_translating", False)
            or getattr(controller, "is_cancelling", False)
            or getattr(self, "_term_plan_busy", False)
            or getattr(self, "_pending_term_inverse", None)
            or getattr(self, "_table_loading", False)
        ):
            self.update_status("请先停止翻译或术语同步，再修改语言标注。")
            return None
        if getattr(getattr(self, "_autosave", None), "state", None) == SAVING:
            self.update_status("请等待当前保存完成，再修改语言标注。")
            return None
        context = self._current_book_context()
        store = self._book_glossary_store_for_state()
        coordinator = getattr(self, "_book_save_coordinator", None)
        if (
            context is None
            or store is None
            or store.load() is None
            or coordinator is None
            or getattr(context, "read_only", False)
            or getattr(self, "_read_only", False)
        ):
            self.update_status("当前书籍的写入或恢复状态不可用，未修改语言标注。")
            return None
        session = getattr(getattr(self, "file_importer", None), "session", None)
        return (
            id(context),
            id(self._document),
            getattr(session, "session_id", ""),
            self._document.version,
        )

    @_release_idle_write_after
    def _run_metadata_command(self, identity, command, action: str) -> None:
        if identity is None or self._metadata_action_context() != identity:
            self.update_status("书籍、正文或任务状态已变化，请重新选择语言标注操作。")
            return
        try:
            self._ensure_term_storage_writable()
        except Exception as exc:
            self.update_status(f"语言标注未修改：{exc}")
            return
        history = self._term_sync_history()
        if history is None:
            self.update_status("当前没有可写的书籍历史目录，未修改语言标注。")
            return
        context = self._current_book_context()
        if context is None or not self._acquire_book_write_lease("语言标注"):
            return
        try:
            result = command(history)
        except Exception as exc:
            self.update_status(f"{action}未完成，保留原值及历史：{exc}")
            return
        self._accept_metadata_result(context, result, action)

    def _accept_metadata_result(self, context, result, action):
        if not result.rows:
            self._release_book_write_if_idle()
        if result.rows:
            pending = getattr(self, "_pending_metadata_operations", {})
            pending[result.operation_id] = (context.book_id, self._document, self._document.version)
            self._pending_metadata_operations = pending
            # Autosave may schedule a local term check. An explicit metadata edit
            # authorises inspection only, never propagation or a model request.
            self._metadata_check_only = (self._document, self._document.version)
            prior = getattr(self, "_metadata_check_rows", None)
            if result.row_indices and not (prior and prior[0] is self._document):
                affected_indices = result.row_indices
            else:
                affected = set(prior[2]) if prior and prior[0] is self._document else set()
                affected.update(change.index for change in result.rows)
                affected_indices = tuple(sorted(affected))
            self._metadata_check_rows = (
                self._document,
                self._document.version,
                affected_indices,
            )
            self._auto_term_document_version = -1
            self._schedule_save_to_target(0)
            if getattr(self, "_quality_last_result", None) is not None:
                self._on_quality_row_indices_changed(affected_indices)
        detail = f"{action}：写入 {len(result.rows)} 行，跳过 {result.skipped} 行，冲突 {result.conflicts} 行。"
        if result.journal_error:
            detail += f"历史完成凭证未写入，保留准备记录待恢复：{result.journal_error}"
        elif result.rows:
            detail += "正在保存语言元数据；仅免费复检，不自动修补或付费。"
        self.update_status(detail)

    def _start_metadata_annotation_job(
        self, identity, indices, language, overwrite, *, inverse_kind=""
    ):
        """Freeze and apply in Tk slices; hashing and durable journals run off Tk."""
        from dataclasses import replace

        from ..application.translation_document import RowSeed
        from ..application.translation_language_annotation import (
            AnnotationSnapshot,
            SparseAnnotationSnapshot,
            annotate_language,
            invert_language_annotation_blocks,
        )

        if identity is None or self._metadata_action_context() != identity:
            return
        if getattr(self, "_metadata_annotation_active", False):
            self.update_status("语言标注正在执行，可使用停止同步取消剩余行。")
            return
        try:
            self._ensure_term_storage_writable()
        except Exception as exc:
            self.update_status(f"语言标注未修改：{exc}")
            return
        history = self._term_sync_history()
        context, document = self._current_book_context(), self._document
        if history is None or context is None or not self._acquire_book_write_lease("批量语言标注"):
            return
        self._metadata_annotation_active = True
        cancelled = threading.Event()
        self._metadata_annotation_cancel = cancelled
        version = document.version
        sources, targets, seeds = [], [], []
        # 逆操作只冻结本次历史条目涉及的行，不复制整本书（§5.6 大范围按块处理）。
        frozen_rows: dict[int, tuple[str, str, RowSeed]] = {}
        mailbox = queue.SimpleQueue()
        applied = []
        conflicts = 0

        def bound():
            return (
                self._document is document
                and self._current_book_context() is context
                and not getattr(self, "_closed", False)
            )

        def failed(error):
            self._metadata_annotation_active = False
            self._release_book_write_if_idle()
            self.update_status(f"语言标注未完成，已保留准备记录与正文：{error}")

        def frozen_text(index):
            if inverse_kind:
                entry = frozen_rows.get(index)
                return (entry[0], entry[1]) if entry is not None else (None, None)
            return sources[index], targets[index]

        def read_inverse_header():
            """Worker: read only the journal header and the row ids it references."""
            try:
                history.gc_metadata_blocks()
                header = (
                    history.latest_redoable_annotation_header()
                    if inverse_kind == "metadata_redo"
                    else history.latest_undoable_annotation_header()
                )
                if header is None:
                    raise ValueError("没有可执行的语言标注历史")
                row_ids = {
                    change.row_id
                    for change in history.iter_annotation_rows(header, cancelled=cancelled.is_set)
                }
                mailbox.put((header, row_ids))
            except Exception as exc:
                mailbox.put(exc)

        def poll_header():
            try:
                item = mailbox.get_nowait()
            except queue.Empty:
                self.root.after(20, poll_header)
                return
            if isinstance(item, Exception):
                failed(item)
                return
            header, row_ids = item
            freeze_inverse(header, sorted(row_ids))

        def freeze_inverse(header, row_ids, offset=0):
            if not bound() or document.version != version or cancelled.is_set():
                failed("冻结期间正文已变化或已停止，请重新选择")
                return
            end = min(offset + 128, len(row_ids))
            for row_id in row_ids[offset:end]:
                index = document.find_row_index(row_id)
                if index < 0:
                    continue
                row = document.row(index)
                frozen_rows[index] = (row.source, row.target, document.row_seed(index))
            if end < len(row_ids):
                self.root.after(1, lambda: freeze_inverse(header, row_ids, end))
                return
            threading.Thread(
                target=prepare_inverse, args=(header, document.row_count), daemon=True
            ).start()
            self.root.after(20, poll)

        def prepare_inverse(header, row_count):
            try:
                mailbox.put(
                    invert_language_annotation_blocks(
                        SparseAnnotationSnapshot(frozen_rows, row_count),
                        history,
                        header,
                        kind=inverse_kind,
                        prepare_only=True,
                        cancelled=cancelled.is_set,
                    )
                )
            except Exception as exc:
                mailbox.put(exc)

        def prepare():
            try:
                history.gc_metadata_blocks()
                frozen = AnnotationSnapshot(sources, targets, seeds)
                result = annotate_language(
                    frozen,
                    history,
                    indices,
                    language,
                    overwrite=overwrite,
                    prepare_only=True,
                    cancelled=cancelled.is_set,
                )
                mailbox.put(result)
            except Exception as exc:
                mailbox.put(exc)

        def freeze(offset=0):
            if not bound() or document.version != version or cancelled.is_set():
                failed("冻结期间正文已变化或已停止，请重新选择")
                return
            end = min(offset + 128, document.row_count)
            for index in range(offset, end):
                row = document.row(index)
                sources.append(row.source)
                targets.append(row.target)
                seeds.append(document.row_seed(index))
            if end < document.row_count:
                self.root.after(1, lambda: freeze(end))
            else:
                threading.Thread(target=prepare, daemon=True).start()
                self.root.after(20, poll)

        def poll():
            try:
                result = mailbox.get_nowait()
            except queue.Empty:
                self.root.after(20, poll)
                return
            if isinstance(result, Exception):
                failed(result)
                return
            apply(result)

        def apply(result, offset=0):
            nonlocal conflicts
            end = (
                min(offset + 128, len(result.rows))
                if bound() and not cancelled.is_set()
                else offset
            )
            for change in result.rows[offset:end]:
                row = document.row(change.index)
                frozen_source, frozen_target = frozen_text(change.index)
                if (
                    row.row_id != change.row_id
                    or row.metadata_revision != change.before_revision
                    or row.edit_revision != change.before_edit_revision
                    or row.source != frozen_source
                    or row.target != frozen_target
                ):
                    conflicts += 1
                    continue
                if document.restore_language(
                    change.index,
                    change.after_language,
                    change.after_source,
                    expected_metadata_revision=change.before_revision,
                ):
                    applied.append(change)
            if end < len(result.rows) and end > offset:
                # Persist partial effects through the existing same-generation saver.
                self._metadata_check_only = (document, document.version)
                self._schedule_save_to_target(0)
                self.root.after(1, lambda: apply(result, end))
                return

            def finish():
                try:
                    payload = history.annotation_header(result.operation_id)
                    if payload is not None:
                        history.record_annotation(
                            language=str(payload.get("language", "")),
                            source=str(payload.get("source", "")),
                            rows=applied,
                            kind=str(payload.get("kind", "metadata_annotation")),
                            related_operation_id=str(payload.get("related_operation_id", "")),
                            operation_id=result.operation_id,
                            status="effects" if applied else "aborted",
                        )
                    mailbox.put(
                        replace(
                            result,
                            rows=tuple(applied),
                            conflicts=conflicts,
                            skipped=result.skipped + len(result.rows) - end,
                            row_indices=tuple(sorted(c.index for c in applied)),
                        )
                    )
                except Exception as exc:
                    mailbox.put(exc)

            threading.Thread(target=finish, daemon=True).start()
            self.root.after(20, finish_poll)

        def finish_poll():
            try:
                result = mailbox.get_nowait()
            except queue.Empty:
                self.root.after(20, finish_poll)
                return
            self._metadata_annotation_active = False
            if isinstance(result, Exception):
                failed(result)
                if applied and bound():
                    self._schedule_save_to_target(0)
                return
            if bound():
                self._accept_metadata_result(
                    context, result, "语言标注" if not cancelled.is_set() else "语言标注已停止"
                )
            self._release_book_write_if_idle()

        self.update_status("正在准备语言标注；可用停止同步取消剩余行，不调用API。")
        if inverse_kind:
            threading.Thread(target=read_inverse_header, daemon=True).start()
            self.root.after(20, poll_header)
            return
        freeze()

    def _commit_language_annotations(self, generation: int) -> None:
        from ..application.translation_language_annotation import finish_language_annotation

        history = self._term_sync_history()
        if history is None:
            return
        pending = getattr(self, "_pending_metadata_operations", {})
        book_id = getattr(self._current_book_context(), "book_id", "")
        for operation_id, (book, document, version) in list(pending.items()):
            if book != book_id or document is not self._document or version > generation:
                continue
            try:
                finish_language_annotation(history, operation_id)
            except OSError as exc:
                self._set_save_status(f"语言元数据已保存，历史完成凭证待恢复：{exc}")
            else:
                pending.pop(operation_id, None)

    @_term_feature_required(manual=False)
    def annotate_translation_language_range(self) -> None:
        identity = self._metadata_action_context()
        if identity is None:
            return
        value = simpledialog.askstring(
            "按行号范围标注语言",
            "请输入全文行号或范围，例如 1-20,35,50-60。范围不受筛选影响。",
            parent=self.root,
        )
        if value is None:
            return
        from ..application.translation_language_annotation import parse_annotation_range

        try:
            indices = parse_annotation_range(value, self._document.row_count)
        except ValueError as exc:
            messagebox.showwarning("标注译文语言", str(exc), parent=self.root)
            return
        if self._metadata_action_context() != identity:
            self.update_status("选择范围期间正文已变化，请重新选择。")
            return
        self.annotate_translation_language(indices=indices)

    @_term_feature_required(manual=False)
    def annotate_translation_language(self, *, indices: list[int] | None = None) -> None:
        """Explicit metadata-only annotation with a durable intent before writes."""
        identity = self._metadata_action_context()
        if identity is None:
            return
        if self._document.row_count == 0:
            messagebox.showinfo("标注译文语言", "当前没有可标注的译文。", parent=self.root)
            return
        scope_label = "指定范围" if indices is not None else "选中行"
        indices = list(indices) if indices is not None else self._selected_row_indices()
        if not indices:
            if not messagebox.askyesno(
                "标注译文语言",
                "未选中行。是否为整本书中语言未知的已有译文标注语言？",
                parent=self.root,
            ):
                return
            indices = list(range(self._document.row_count))
            scope_label = "整本书"
        empty = known = unknown = 0
        distribution: dict[str, int] = {}
        for index in indices:
            row = self._document.row(index)
            if not row.target.strip():
                empty += 1
            elif row.target_language:
                known += 1
                distribution[row.target_language] = distribution.get(row.target_language, 0) + 1
            else:
                unknown += 1
        preview = (
            f"范围：{scope_label}，共 {len(indices)} 行。\n"
            f"已有语言：{known} 行；语言未知：{unknown} 行；空译文：{empty} 行（跳过）。\n"
            "标注只更新语言元数据，不修改正文、不调用 API、不学习词条。"
        )
        preview += "\n已有语言分布：" + (
            "、".join(f"{language}：{count} 行" for language, count in sorted(distribution.items()))
            or "无"
        )
        if not messagebox.askyesno("标注译文语言", preview, parent=self.root):
            return
        language = self._prompt_language_dialog("标注译文语言")
        if not language:
            return
        overwrite = bool(known) and messagebox.askyesno(
            "标注译文语言",
            f"有 {known} 行已有语言标记。是否覆盖这些语言标记？\n否：只标注未知行。",
            parent=self.root,
        )
        from ..application.translation_language_annotation import annotate_language

        if len(indices) > 256:
            self._start_metadata_annotation_job(identity, indices, language, overwrite)
            return
        self._run_metadata_command(
            identity,
            lambda history: annotate_language(
                self._document, history, indices, language, overwrite=overwrite
            ),
            "语言标注",
        )

    @_term_feature_required(manual=False)
    def undo_language_annotation(self) -> None:
        identity = self._metadata_action_context()
        if identity is None:
            return
        history = self._term_sync_history()
        if history is not None and history.has_large_metadata():
            if messagebox.askyesno(
                "撤销语言标注",
                "将分片条件撤销最近一次可撤销标注；冲突行保留，可停止剩余操作。是否继续？",
                parent=self.root,
            ):
                self._start_metadata_annotation_job(
                    identity, (), "", False, inverse_kind="metadata_undo"
                )
            return
        entry = history.latest_undoable_annotation() if history is not None else None
        if entry is None:
            notice = history.annotation_expiration_notice() if history is not None else ""
            messagebox.showinfo("撤销语言标注", "没有可撤销的语言标注。" + notice, parent=self.root)
            return
        if not messagebox.askyesno(
            "撤销语言标注",
            f"将撤销 {entry.created_at} 对 {len(entry.rows)} 行的语言标注。\n版本冲突的行会保留。是否继续？",
            parent=self.root,
        ):
            return
        from ..application.translation_language_annotation import invert_language_annotation

        self._run_metadata_command(
            identity,
            lambda history: invert_language_annotation(
                self._document, history, entry, kind="metadata_undo"
            ),
            "撤销语言标注",
        )

    @_term_feature_required(manual=False)
    def redo_language_annotation(self) -> None:
        identity = self._metadata_action_context()
        if identity is None:
            return
        history = self._term_sync_history()
        if history is not None and history.has_large_metadata():
            if messagebox.askyesno(
                "重做语言标注",
                "将分片条件重做最近一次已撤销标注；冲突行保留，可停止剩余操作。是否继续？",
                parent=self.root,
            ):
                self._start_metadata_annotation_job(
                    identity, (), "", False, inverse_kind="metadata_redo"
                )
            return
        entry = history.latest_redoable_annotation() if history is not None else None
        if entry is None:
            notice = history.annotation_expiration_notice() if history is not None else ""
            messagebox.showinfo("重做语言标注", "没有可重做的语言标注。" + notice, parent=self.root)
            return
        from ..application.translation_language_annotation import invert_language_annotation

        self._run_metadata_command(
            identity,
            lambda history: invert_language_annotation(
                self._document, history, entry, kind="metadata_redo"
            ),
            "重做语言标注",
        )

    def stop_term_sync(self) -> None:
        """停止术语同步：只取消令牌，保留已完成结果与待办（§5.5）。"""
        metadata_cancel = getattr(self, "_metadata_annotation_cancel", None)
        if metadata_cancel is not None:
            metadata_cancel.set()
        self._invalidate_term_sync_work()
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None:
            flow.cancel(user=True)
        self._set_term_ui_state("stopped")
        self.update_status("已停止术语同步：已完成修改保留，未执行的不再派发。")

    def _invalidate_term_sync_work(self) -> None:
        """Revoke scheduled plans and actual requests before an inverse can change state."""
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None:
            flow.cancel()
        patch_cancel = getattr(self, "_term_patch_cancel", None)
        if patch_cancel is not None:
            patch_cancel.set()
        cancel = getattr(self, "_term_plan_cancel", None)
        if cancel is not None:
            cancel.set()
        self._term_plan_token = None
        self._term_plan_busy = False
        self._term_authorized_retry = None
        self._term_sync_paused = True
        self._term_sync_epoch = getattr(self, "_term_sync_epoch", 0) + 1
        coordinator = getattr(self, "_term_consistency_coordinator", None)
        if coordinator is not None:
            coordinator.stop()
        controller = getattr(self, "translation_controller", None)
        if (
            controller is not None
            and getattr(controller, "_current_mode", None) == "term_recheck"
            and getattr(controller, "is_translating", False)
        ):
            controller.stop_translation()

    def _prepare_term_inverse(self) -> bool:
        self._invalidate_term_sync_work()
        if getattr(self, "_term_patch_active", False):
            self.update_status("正在停止术语片段修补并保存实际效果，请结束后重试术语撤销/重做。")
            return False
        controller = getattr(self, "translation_controller", None)
        if getattr(controller, "is_translating", False) or getattr(
            controller, "is_cancelling", False
        ):
            self.update_status("正在停止正文任务，请等待任务结束后重试术语撤销/重做。")
            return False
        return self._acquire_book_write_lease("术语撤销/重做")

    @_release_idle_write_after
    @_term_feature_required(manual=True)
    def recover_pending_term_inverse(self) -> None:
        history = self._term_sync_history()
        pending = history.pending_inverse() if history else None
        store = self._book_glossary_store_for_state()
        if pending is None or store is None or history is None:
            self.update_status("没有可恢复的术语撤销。")
            return
        entry, kind = pending
        if not messagebox.askyesno(
            "恢复术语撤销",
            "将按已保存的逆操作凭证继续恢复，后来修改的内容保留。不调用 API。是否继续？",
            parent=self.root,
        ):
            return
        from ..application.term_group_undo import resume_term_inverse

        if not self._prepare_term_inverse():
            return
        try:
            result = resume_term_inverse(
                document=self._document, entry=entry, store=store, history=history, kind=kind
            )
        except (ValueError, OSError) as exc:
            self.update_status(f"未继续恢复：{exc}")
            return
        self._pending_term_inverse = (
            history,
            result.receipt,
            kind,
            getattr(self._current_book_context(), "book_id", ""),
        )
        self._refresh_rows_after_group_restore(result.restored_row_ids)
        if self._document.has_dirty_rows:
            self._schedule_save_to_target(0)
        else:
            self._commit_term_inverse()
        self.update_status(
            f"恢复逆操作：已核验 {result.applied_rows} 行，保留冲突 {result.conflict_rows} 行。"
        )

    @_release_idle_write_after
    @_term_feature_required(manual=True)
    def undo_term_sync_group(self, group_id: str | None = None) -> None:
        """撤销最近一次术语同步组（S3-5）；与单元格 Ctrl+Z 相互独立。"""
        if getattr(self, "_pending_term_inverse", None):
            self.update_status("请先保存上一组撤销/重做结果，失败时可重试保存。")
            return
        history = self._term_sync_history()
        if history is None:
            messagebox.showinfo("撤销术语同步", "当前没有书籍历史目录。", parent=self.root)
            return
        entry = (
            history.group_for_action(group_id, undo=True)
            if group_id
            else history.latest_undoable_group()
        )
        if entry is None:
            messagebox.showinfo("撤销术语同步", "没有可撤销的术语同步组。", parent=self.root)
            return
        row_count = len(entry.edited_rows) + len(entry.propagated_rows)
        from ..application.term_group_undo import preview_term_inverse

        preview = preview_term_inverse(
            document=self._document,
            entry=entry,
            store=self._book_glossary_store_for_state(),
            history=history,
        )
        if not messagebox.askyesno(
            "撤销术语同步",
            f"将撤销术语同步组 {entry.related_group_id or entry.group_id}\n"
            f"时间：{entry.created_at}；{row_count} 行、"
            f"{len(entry.rule_changes)} 条规则。\n"
            f"{preview}\n"
            "只有仍属于本组写入值的行会恢复，后来编辑的行保留；"
            "同时会移除这些行对应的单元格撤销记录。历史保留最近30天、20组、50MiB先触者；待办及未完成凭证保留。是否继续？",
            parent=self.root,
        ):
            return
        store = self._book_glossary_store_for_state()
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        from ..application.term_group_undo import (
            DIRECTION_UNDO,
            undo_term_change_group,
        )

        if not self._prepare_term_inverse():
            return
        result = undo_term_change_group(
            document=self._document,
            entry=entry,
            store=store,
            runtime=runtime,
            history=history,
            defer_commit=True,
        )
        if result.restored_row_ids:
            self._refresh_rows_after_group_restore(result.restored_row_ids)
            from ..application.term_sync_history import KIND_GROUP_UNDO

            self._pending_term_inverse = (
                history,
                result.receipt,
                KIND_GROUP_UNDO,
                getattr(self._current_book_context(), "book_id", ""),
            )
            self._schedule_save_to_target(0)
        if result.succeeded and not result.restored_row_ids and result.receipt is not None:
            from dataclasses import replace

            from ..application.term_sync_history import KIND_GROUP_UNDO

            history.record_group(replace(result.receipt, status="committed"), kind=KIND_GROUP_UNDO)
            history.rebase_after_inverse(result.receipt)
            self._absorb_cell_edits(result.receipt)
        message = result.status_text(DIRECTION_UNDO)
        self.update_status(message)
        messagebox.showinfo("撤销术语同步", message, parent=self.root)

    @_release_idle_write_after
    @_term_feature_required(manual=True)
    def redo_term_sync_group(self, group_id: str | None = None) -> None:
        """重做最近一次已撤销的术语同步组（S3-5）。"""
        if getattr(self, "_pending_term_inverse", None):
            self.update_status("请先保存上一组撤销/重做结果，失败时可重试保存。")
            return
        history = self._term_sync_history()
        if history is None:
            messagebox.showinfo("重做术语同步", "当前没有书籍历史目录。", parent=self.root)
            return
        entry = (
            history.group_for_action(group_id, undo=False)
            if group_id
            else history.latest_redoable_group()
        )
        if entry is None:
            messagebox.showinfo("重做术语同步", "没有可重做的术语同步组。", parent=self.root)
            return
        from ..application.term_group_undo import preview_term_inverse

        preview = preview_term_inverse(
            document=self._document,
            entry=entry,
            store=self._book_glossary_store_for_state(),
            history=history,
        )
        if not messagebox.askyesno(
            "重做术语同步",
            f"将重做术语同步组 {entry.related_group_id or entry.group_id}\n"
            f"{len(entry.edited_rows) + len(entry.propagated_rows)} 行、{len(entry.rule_changes)} 条规则。\n"
            f"{preview}\n"
            "仅恢复仍符合撤销凭证的成员，后来修改的内容保留。"
            "开启术语一致性时将重新检查；若需调用 API，会另行确认。是否继续？",
            parent=self.root,
        ):
            return
        store = self._book_glossary_store_for_state()
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        from ..application.term_group_undo import (
            DIRECTION_REDO,
            redo_term_change_group,
        )

        if not self._prepare_term_inverse():
            return
        result = redo_term_change_group(
            document=self._document,
            entry=entry,
            store=store,
            runtime=runtime,
            history=history,
            defer_commit=True,
        )
        if result.restored_row_ids:
            self._refresh_rows_after_group_restore(result.restored_row_ids)
            from ..application.term_sync_history import KIND_GROUP_REDO

            self._pending_term_inverse = (
                history,
                result.receipt,
                KIND_GROUP_REDO,
                getattr(self._current_book_context(), "book_id", ""),
            )
            self._schedule_save_to_target(0)
        if result.succeeded and not result.restored_row_ids and result.receipt is not None:
            from dataclasses import replace

            from ..application.term_sync_history import KIND_GROUP_REDO

            history.record_group(replace(result.receipt, status="committed"), kind=KIND_GROUP_REDO)
            history.rebase_after_inverse(result.receipt)
            self._absorb_cell_edits(result.receipt)
            self._schedule_term_redo_check()
        message = result.status_text(DIRECTION_REDO)
        self.update_status(message)
        messagebox.showinfo("重做术语同步", message, parent=self.root)

    def _absorb_cell_edits(self, entry) -> None:
        """Only a committed inverse receipt may absorb the successful original commands."""
        changes = (*entry.edited_rows, *entry.propagated_rows)
        edit_ids = {x.edit_id for x in changes if x.edit_id} | set(entry.absorbed_edit_ids)
        root_id = entry.related_group_id or entry.group_id
        row_ids = {x.row_id for x in changes}

        def keep(command):
            if command.edit_id in edit_ids:
                return False
            # Old receipts can only match the same row AND same group.
            return not (
                command.row_id in row_ids
                and command.group_id == root_id
                and any(
                    command.old_value == c.after_target and command.new_value == c.before_target
                    for c in changes
                    if c.row_id == command.row_id
                )
            )

        self._undo_stack = [x for x in self._undo_stack if keep(x)]
        self._redo_stack = [x for x in self._redo_stack if keep(x)]

    def _commit_term_inverse(self) -> None:
        from dataclasses import replace

        pending = getattr(self, "_pending_term_inverse", None)
        if pending is None:
            return
        history, receipt, kind, book_id = pending
        if book_id != getattr(self._current_book_context(), "book_id", ""):
            return
        history.record_group(replace(receipt, status="committed"), kind=kind)
        history.rebase_after_inverse(receipt)
        self._absorb_cell_edits(receipt)
        self._pending_term_inverse = None
        from ..application.term_sync_history import KIND_GROUP_REDO

        if kind == KIND_GROUP_REDO:
            self._schedule_term_redo_check()

    def _schedule_term_redo_check(self) -> None:
        """Only a durable redo can trigger a fresh, session-scoped check."""
        context, document = self._current_book_context(), self._document
        epoch = getattr(self, "_term_sync_epoch", 0)
        version = document.version

        def recheck():
            if (
                getattr(self, "_closed", False)
                or self._current_book_context() is not context
                or self._document is not document
                or document.version != version
                or getattr(self, "_term_sync_epoch", 0) != epoch
            ):
                return
            store = self._book_glossary_store_for_state()
            state = store.load() if store else None
            if state is not None and state.consistency.enabled:
                self._start_term_consistency_repair(auto=False)

        self.root.after(0, recheck)

    def _refresh_rows_after_group_restore(self, row_ids) -> None:
        """组撤销/重做后按文档模型刷新可见单元格。"""
        refreshed_indices: list[int] = []
        for row_id in dict.fromkeys(str(item) for item in row_ids):
            index = self._row_index_of_row_id(row_id)
            if index < 0:
                continue
            item_id = self._table_adapter.item_id(index)
            if item_id is None:
                continue
            row = self._document.row(index)
            values = list(self.translation_table.item(item_id, "values"))
            if len(values) < 3:
                continue
            values[2] = row.target
            self.translation_table.item(item_id, values=values)
            self._row_values_cache[item_id] = (str(values[1]), row.target)
            refreshed_indices.append(index)
        if refreshed_indices:
            self._on_quality_row_indices_changed(tuple(refreshed_indices))

    def show_term_sync_history(self) -> None:
        history = self._term_sync_history()
        if history is None:
            messagebox.showinfo("术语同步历史", "当前没有书籍历史目录。", parent=self.root)
            return
        from .term_history_window import TermHistoryWindow

        binding = (self._current_book_context(), self._document)

        def execute(group_id, *, undo):
            if binding != (self._current_book_context(), self._document):
                self.update_status("书籍已切换，请重新打开术语同步历史。")
                return
            if undo:
                self.undo_term_sync_group(group_id)
            else:
                self.redo_term_sync_group(group_id)

        TermHistoryWindow(
            self.root,
            history,
            execute=execute,
            can_edit=self.feature_availability.allows_manual_learning,
        )

    def restore_book_backup(self) -> None:
        context = self._current_book_context()
        if context is None:
            messagebox.showinfo("恢复新版备份", "当前没有书籍上下文。", parent=self.root)
            return
        from ..application.book_format_migration import BookFormatMigration
        from .book_choice_dialog import choose_book_item, run_book_worker

        document, version = self._document, self._document.version
        target_path = getattr(self.file_importer, "current_target_path", None)
        migration = BookFormatMigration(
            context.with_target(target_path) if target_path else context
        )
        try:
            previews = run_book_worker(
                self.root,
                "正在读取备份列表…",
                lambda cancelled: migration.inspect_recovery(verify=False, cancelled=cancelled),
            )
        except Exception as exc:
            messagebox.showerror("恢复新版备份", f"无法读取备份列表：{exc}", parent=self.root)
            return
        if previews is None:
            return
        if not previews:
            messagebox.showinfo(
                "恢复新版备份", "没有可恢复的完整备份；不会用空库顶替。", parent=self.root
            )
            return
        selected = choose_book_item(
            self.root,
            "选择恢复备份",
            [
                (
                    f"{item.created_at}  {item.backup_id}",
                    f"书籍：{item.book_id}\nschema：{item.schema_version}\n"
                    f"文件：{', '.join(item.files)}\n选择后核验正文、规则和历史。"
                    if item.restorable
                    else f"仅格式备份／不可整书恢复：{item.reason}\n文件：{item.files}",
                )
                for item in previews
            ],
        )
        if selected is None:
            return
        preview = previews[selected]
        if not preview.restorable:
            messagebox.showinfo(
                "恢复新版备份", f"此备份不能整书恢复：{preview.reason}", parent=self.root
            )
            return
        try:
            details = run_book_worker(
                self.root,
                "正在核验所选备份的正文、规则和历史…",
                lambda cancelled: migration.verify_recovery(preview, cancelled=cancelled),
            )
        except Exception as exc:
            messagebox.showerror("恢复新版备份", f"备份核验失败：{exc}", parent=self.root)
            return
        if details is None:
            return
        if not messagebox.askyesno(
            "恢复新版备份",
            f"{details}\n\n恢复前会为当前数据建立恢复快照；是否继续？",
            parent=self.root,
        ):
            return
        if (
            self._current_book_context() is not context
            or self._document is not document
            or document.version != version
        ):
            self.update_status("核验期间书籍或正文已变化，未恢复备份。")
            return
        controller = self.translation_controller
        if (
            getattr(controller, "is_translating", False)
            and not controller.cancel_for_session_replacement()
        ):
            return
        cancel = getattr(self, "_term_plan_cancel", None)
        if cancel is not None:
            cancel.set()
        self._term_plan_token = None
        self._term_plan_busy = False
        self._term_authorized_retry = None
        self._term_sync_paused = True
        if self.has_unsaved_changes and not self.save_and_flush():
            return
        if not self._release_book_write_if_idle():
            self.update_status("保存尚未完成，未恢复备份。")
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        if coordinator is not None:
            coordinator.close()
        try:
            digest = getattr(preview, "manifest_digest", "")
            result = run_book_worker(
                self.root,
                "正在保存当前版本并恢复选定备份，请等待完成…",
                lambda _cancelled: (
                    migration.restore_backup(preview.backup_id, manifest_digest=digest)
                    if digest
                    else migration.restore_backup(preview.backup_id)
                ),
                cancellable=False,
            )
        except Exception as exc:
            self._on_book_context_ready(self.file_importer.session, context)
            messagebox.showerror("恢复新版备份", str(exc), parent=self.root)
            return
        if result is None:
            return
        if result.restored:
            from ..application.book_output_revision import read_output_revision
            from ..application.book_save_coordinator import BookSaveCoordinator, load_row_seeds
            from ..infrastructure.mapping_repository import load_line_chapter_ids

            old_sources = document.source_lines()

            def reload_restored(_cancelled):
                sources = migration.read_source_lines()
                targets = migration.read_body_lines()
                sources = old_sources if sources is None else sources
                targets = [""] * len(sources) if targets is None else targets
                chapters = (
                    load_line_chapter_ids(context.mapping_dir, sources)
                    if context.mapping_dir is not None
                    else []
                )
                seeds = load_row_seeds(context, sources, targets, chapters)
                output = read_output_revision(migration.context.target_path, context.mapping_dir)
                prepared = BookSaveCoordinator(migration.context)
                try:
                    prepared.reconcile_reopen(tuple(targets))
                    if prepared.recovery_error:
                        raise ValueError(prepared.recovery_error)
                except Exception:
                    prepared.close()
                    raise
                return sources, targets, chapters, seeds, output, prepared

            try:
                loaded = run_book_worker(
                    self.root, "正在重新打开已恢复的书籍…", reload_restored, cancellable=False
                )
                if loaded is None:
                    raise ValueError("未能读取已恢复的书籍")
                sources, targets, chapters, seeds, output, prepared = loaded
            except Exception as exc:
                self.file_importer.book_recovery_error = str(exc)
                self.file_importer.book_recovery_only = True
                self._on_book_context_ready(self.file_importer.session, context)
                self._term_sync_paused = True
                messagebox.showerror(
                    "恢复新版备份", f"文件已恢复，但重新核验失败：{exc}", parent=self.root
                )
                return
            self._document.replace(sources, targets, seeds=seeds, chapter_ids=chapters or None)
            self._undo_stack.clear()
            self._redo_stack.clear()
            self.load_data_to_table(sources, targets)
            self.file_importer.session.line_chapter_ids = tuple(chapters)
            self.file_importer.session.output_revision = output
            self.file_importer.book_recovery_error = ""
            self.file_importer.book_recovery_only = False
            self.file_importer.prepared_book_coordinator = prepared
        self._on_book_context_ready(self.file_importer.session, context)
        reopened = getattr(self, "_book_save_coordinator", None)
        reopen_error = getattr(reopened, "recovery_error", "") or getattr(
            self, "_term_storage_error", ""
        )
        if result.restored and reopen_error:
            messagebox.showerror(
                "恢复新版备份", f"文件已恢复，但重新核验失败：{reopen_error}", parent=self.root
            )
            return
        # 恢复的消费仅能用于匹配的正文；后续免费核验，不自动付费。
        self._term_sync_paused = True
        if result.restored:
            self._refresh_term_consistency_control()
            self.update_status(f"已恢复新版备份：{preview.backup_id}")
            messagebox.showinfo(
                "恢复新版备份",
                f"已恢复 {preview.backup_id}。恢复快照：{result.recovery_snapshot}",
                parent=self.root,
            )
        else:
            messagebox.showerror("恢复新版备份", result.reason, parent=self.root)

    def import_external_book_changes(self) -> None:
        context = self._current_book_context()
        if context is None:
            messagebox.showinfo("作为外部修改导入", "当前没有书籍上下文。", parent=self.root)
            return
        controller = self.translation_controller
        if getattr(controller, "is_translating", False) or getattr(
            controller, "is_cancelling", False
        ):
            messagebox.showinfo(
                "作为外部修改导入", "请先停止翻译，再导入外部规则。", parent=self.root
            )
            return
        captured_document = self._document
        version = captured_document.version
        path = filedialog.askopenfilename(
            title="选择外部术语表",
            filetypes=[("书籍术语表", "*.book_glossary.json"), ("JSON", "*.json")],
            parent=self.root,
        )
        if not path:
            return
        from ..application.book_format_migration import BookFormatMigration

        migration = BookFormatMigration(context)
        preview = migration.preview_external_changes(Path(path))
        if not preview.glossary_readable:
            messagebox.showerror("作为外部修改导入", preview.reason, parent=self.root)
            return
        if not preview.has_differences:
            messagebox.showinfo("作为外部修改导入", "没有规则差异。", parent=self.root)
            return
        sample = "\n".join(preview.rule_differences[:10])
        if not messagebox.askyesno(
            "作为外部修改导入",
            f"发现 {len(preview.rule_differences)} 条规则差异：\n{sample}\n\n"
            "确认后走统一规则提交；未知语言与消费保持未知，不自动学习或付费。",
            parent=self.root,
        ):
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        if (
            self._current_book_context() is not context
            or self._document is not captured_document
            or captured_document.version != version
        ):
            self.update_status("预览期间书籍或正文已变化，请重新预览外部规则。")
            return
        if getattr(controller, "is_translating", False) or getattr(
            controller, "is_cancelling", False
        ):
            self.update_status("预览期间翻译任务已启动，请先停止后再导入外部规则。")
            return

        def read_global_rules():
            snapshot = self.config_manager.get_glossary()
            if getattr(self.config_manager, "glossary_load_error", ""):
                raise ValueError(self.config_manager.glossary_load_error)
            return tuple(
                GlossaryRule.from_mapping(
                    item, default_target_language=str(snapshot.get("legacy_target_language", ""))
                )
                for item in snapshot["terms"]
            )

        try:
            self._ensure_term_storage_writable()
            if not self._acquire_book_write_lease("导入外部规则"):
                return
            self._invalidate_term_sync_work()
            result = migration.import_external_changes(
                Path(path),
                runtime=runtime,
                accept=True,
                preview=preview,
                global_rules=read_global_rules(),
                current_global_rules=read_global_rules,
                rows=self._term_rule_rows(),
            )
        except Exception as exc:
            messagebox.showerror("作为外部修改导入", str(exc), parent=self.root)
            return
        finally:
            self._release_book_write_if_idle()
        if result.applied:
            self.update_status(f"已导入外部规则差异：{result.changed_rules} 条")
            self._refresh_term_consistency_control()
            # Import grants a free preview only; keep all automatic work paused.
            self._start_term_consistency_repair(auto=True, check_only=True)
        else:
            messagebox.showerror("作为外部修改导入", result.reason, parent=self.root)

    def export_legacy_compatible_copy(self) -> None:
        context = self._current_book_context()
        if context is None:
            messagebox.showinfo("导出旧版兼容副本", "当前没有书籍上下文。", parent=self.root)
            return
        destination = filedialog.askdirectory(
            title="选择独立目录导出旧版兼容副本", parent=self.root
        )
        if not destination:
            return
        from pathlib import Path

        from ..application.book_format_migration import BookFormatMigration
        from ..application.candidate_store import CandidateStore
        from ..infrastructure.project_repository import compute_project_id

        source_path = getattr(self.file_importer, "current_source_path", None)
        target_path = getattr(self.file_importer, "current_target_path", None)
        source_text = "\n".join(self._document.source_lines())
        target_text = "\n".join(self._document.target_lines())
        project_id = compute_project_id(str(source_path or context.book_id), str(len(source_text)))
        candidate_language = ""
        candidate_store = CandidateStore(context.directory)
        if candidate_store.candidates_path.exists():
            candidates = candidate_store.load()
            if candidates is None:
                messagebox.showerror(
                    "导出旧版兼容副本",
                    candidate_store.unsupported_error or candidate_store.corrupt_error,
                    parent=self.root,
                )
                return
            languages = {candidates.suggestion_language}
            for candidate in candidates.candidates:
                languages.update(candidate.language_states)
                languages.update(candidate.confirmed_languages)
            candidate_language = self._prompt_language_dialog(
                "选择旧版候选导出语言",
                prompt="选择候选导出语言；仅保留该语言的建议值和状态。\n"
                "草稿来源、多语言状态及采用回执不进入旧版副本。",
                extra_languages=tuple(sorted(languages - {""})),
            )
            if not candidate_language:
                return
        try:
            result = BookFormatMigration(context).export_legacy_copy(
                Path(destination),
                project_id=project_id,
                source_path=source_path,
                target_path=target_path,
                source_text=source_text,
                target_text=target_text,
                candidate_language=candidate_language,
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("导出旧版兼容副本", str(exc), parent=self.root)
            return
        messagebox.showinfo(
            "导出旧版兼容副本",
            f"已导出到：{result.destination}\n" + "\n".join(result.notes),
            parent=self.root,
        )

    @_release_idle_write_after
    @_term_feature_required(manual=True)
    def set_selected_book_term(self) -> None:
        """Explicit mapping for an ambiguous edit, bound to the selected row language."""
        import uuid
        from dataclasses import replace

        from ..application.book_state_mutation import (
            ORIGIN_USER_EDIT,
            BookStateMutation,
            find_alias_rule,
            merge_term_change,
        )
        from ..application.term_rule_changes import prepare_rule_transition
        from ..application.term_sync_history import TermChangeGroupEntry
        from ..domain.book_consistency import PendingSyncChange
        from ..domain.book_glossary import merge_effective_rules
        from ..domain.glossary import GlossaryRule

        indices = self._selected_row_indices()
        if len(indices) != 1:
            self.update_status("请选中一行，再设为本书术语。")
            return
        row = self._document.row(indices[0])
        if not row.target_language:
            self.update_status("该行译文语言未知，请先标注语言。")
            return
        identity = (row.row_id, row.edit_revision, row.metadata_revision)
        source = simpledialog.askstring("设为本书术语", "输入本行原文中的术语：", parent=self.root)
        if not source:
            return
        target = simpledialog.askstring(
            "设为本书术语",
            f"[{row.target_language}] 输入本行译文中对应的术语译法：",
            parent=self.root,
        )
        if not target:
            return
        source, target = source.strip(), target.strip()
        current_row = self._document.row(indices[0])
        if (
            current_row.row_id,
            current_row.edit_revision,
            current_row.metadata_revision,
        ) != identity:
            self.update_status("正文已变化，请重新选择术语。")
            return
        if source not in row.source or target not in row.target:
            self.update_status("术语及译法必须分别出现在选中行的原文和译文中。")
            return
        store = self._book_glossary_store_for_state()
        book = store.load() if store else None
        history = self._term_sync_history()
        if (
            book is None
            or store is None
            or history is None
            or not self._acquire_book_write_lease("设为本书术语")
        ):
            return
        try:
            snapshot = self.config_manager.get_glossary()
            self._ensure_global_glossary_readable()
        except RuntimeError as exc:
            self.update_status(str(exc))
            return
        global_rules = tuple(
            GlossaryRule.from_mapping(
                item, default_target_language=str(snapshot.get("legacy_target_language", ""))
            )
            for item in snapshot["terms"]
        )
        series_rules = MainWindow._series_rules_for_book(
            self,
            str(getattr(book, "book_id", "") or MainWindow._current_series_book_id(self)),
            row.target_language,
        )
        effective = next(
            (
                rule
                for rule in merge_effective_rules(
                    (*global_rules, *series_rules),
                    book.confirmed_rules(),
                    row.target_language,
                )
                if rule.source == source
            ),
            None,
        )
        group_id = uuid.uuid4().hex
        found = find_alias_rule(book.entities, source, row.target_language)
        before = found[1] if found else None
        if before and before.target == target:
            self.update_status("本书已采用该术语译法。")
            return
        group = TermChangeGroupEntry(
            group_id,
            _utc_now(),
            "prepared",
            rule_changes=((source, row.target_language, before.target if before else "", target),),
            rule_before=(before.to_dict() if before else {},),
        )
        history.record_group(group)
        coordinator = getattr(self, "_book_save_coordinator", None)
        pending = PendingSyncChange(
            rule_key=f"{source}\x1f{row.target_language}",
            language=row.target_language,
            retired_targets=(effective.target,) if effective and effective.target != target else (),
            change_group=group_id,
        )
        try:
            result = BookStateMutation(store, coordinator.runtime if coordinator else None).commit(
                lambda doc: prepare_rule_transition(
                    doc,
                    merge_term_change(
                        doc,
                        source=source,
                        target=target,
                        language=row.target_language,
                        origin=ORIGIN_USER_EDIT,
                        operation_id=group_id,
                        match_mode=effective.target_match_mode if effective else None,
                        variants=tuple(
                            value
                            for value in effective.target_variants
                            if value not in (target, effective.target)
                        )
                        if effective
                        else None,
                        pending=pending,
                        retired_targets=pending.retired_targets,
                    ),
                    global_rules=global_rules,
                    runtime=coordinator.runtime if coordinator else None,
                    rows=self._term_rule_rows(),
                    adopted_keys=((source, row.target_language),),
                ),
                expected_revision=book.revision,
            )
            after = find_alias_rule(result.document.entities, source, row.target_language)
            history.record_group(
                replace(
                    group, status="committed", rule_after=(after[1].to_dict() if after else {},)
                )
            )
        except Exception as exc:
            self.update_status(f"术语采用未完成，已保留准备记录：{exc}")
            return
        self.update_status("已设为本书术语。")
        if book.consistency.enabled:
            self._on_book_rules_changed()

    @_term_feature_required(manual=True)
    def keep_selected_row_terms(self) -> None:
        """把选中行的明确违规术语记为行例外（S3-4“保留此处译法”）。"""
        indices = self._selected_row_indices()
        if not indices:
            messagebox.showinfo("保留此处译法", "请先选择要保留译法的行。", parent=self.root)
            return
        store = self._book_glossary_store_for_state()
        if store is None:
            messagebox.showinfo("保留此处译法", "当前没有本书术语状态。", parent=self.root)
            return
        document = store.load()
        if document is None:
            messagebox.showwarning(
                "保留此处译法",
                f"本书术语表不可读：{store.unsupported_error or store.corrupt_error}",
                parent=self.root,
            )
            return
        from ..application.term_consistency import PlanRow
        from ..application.term_policy_sets import (
            build_exception_candidates,
            publish_row_exceptions,
        )

        rows = tuple(
            PlanRow(
                index=index,
                row_id=self._document.row(index).row_id,
                source=self._document.row(index).source,
                target=self._document.row(index).target,
                manual=self._document.is_manually_edited(index),
                language=self._document.row(index).target_language,
                metadata_revision=self._document.row(index).metadata_revision,
                edit_revision=self._document.row(index).edit_revision,
            )
            for index in indices
        )
        candidates = tuple(
            item
            for language in sorted({row.language for row in rows if row.language})
            for item in build_exception_candidates(
                rows, self._effective_glossary_rules(language), language=language
            )
        )
        if not candidates:
            messagebox.showinfo(
                "保留此处译法",
                "已知语言行没有与其当前规则冲突的术语片段；语言未知的行请先标注语言。",
                parent=self.root,
            )
            return
        preview = "\n".join(
            f"{item.source_term}（第 {item.index + 1} 行）" for item in candidates[:20]
        )
        if len(candidates) > 20:
            preview += f"\n…共 {len(candidates)} 项"
        if not messagebox.askyesno(
            "保留此处译法",
            f"将为 {len(candidates)} 项术语片段保存“保留此处译法”例外：\n{preview}\n\n"
            "例外在译文或规则变化后会重新核验并交给你确认；"
            "例外不会调用 API、不修改正文。是否继续？",
            parent=self.root,
        ):
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        result = publish_row_exceptions(
            store=store,
            runtime=runtime,
            keys=(item.key for item in candidates),
        )
        if not result.committed:
            messagebox.showwarning(
                "保留此处译法", result.reason or "未保存例外。", parent=self.root
            )
            return
        self.update_status(
            f"已保留 {result.added} 项行例外（共 {result.total} 项）；此后复检不再自动改写这些片段。"
        )

    @_term_feature_required(manual=True)
    def preview_inherited_rule_repair(self) -> None:
        """预览并按需执行“按继承规则补修”（S3-4）。

        删除本书覆盖后继承规则只影响后续翻译；只有这里的显式确认才解除
        “仅向后生效”保护并登记 pending；确定片段免费修补，需 API 时再确认费用。
        """
        store = self._book_glossary_store_for_state()
        if store is None:
            messagebox.showinfo("按继承规则补修", "当前没有本书术语状态。", parent=self.root)
            return
        document = store.load()
        if document is None:
            messagebox.showwarning(
                "按继承规则补修",
                f"本书术语表不可读：{store.unsupported_error or store.corrupt_error}",
                parent=self.root,
            )
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        policies: frozenset[str] = frozenset()
        ref = document.consistency.forward_only_policies_ref
        if runtime is not None and ref:
            try:
                policies = runtime.load_immutable_set(ref)
            except Exception as exc:  # noqa: BLE001 - 旧策略块不可读时不猜
                logger.warning("仅向后策略块不可读，无法预览补修: %s", exc)
                messagebox.showwarning(
                    "按继承规则补修",
                    "已有“仅向后生效”策略块不可读，未解除任何保护。",
                    parent=self.root,
                )
                return
        from ..application.term_consistency import PlanRow
        from ..application.term_policy_sets import (
            build_inherited_repair_preview,
            confirm_inherited_rule_repair,
        )

        rows = tuple(
            PlanRow(
                index=index,
                row_id=self._document.row(index).row_id,
                source=self._document.row(index).source,
                target=self._document.row(index).target,
                manual=self._document.is_manually_edited(index),
                language=self._document.row(index).target_language,
                metadata_revision=self._document.row(index).metadata_revision,
                edit_revision=self._document.row(index).edit_revision,
            )
            for index in range(self._document.row_count)
        )
        from ..application.translation_language_annotation import parse_annotation_range

        version = self._document.version
        initial = (
            ",".join(str(i + 1) for i in self._selected_row_indices())
            or f"1-{self._document.row_count}"
        )
        value = simpledialog.askstring(
            "选择继承补修行范围",
            "输入全文行号或范围，例如 1-20,35；只解除范围内的保护。",
            initialvalue=initial,
            parent=self.root,
        )
        if value is None:
            return
        try:
            selected = set(parse_annotation_range(value, self._document.row_count))
        except ValueError as exc:
            messagebox.showwarning("按继承规则补修", str(exc), parent=self.root)
            return
        rows = tuple(row for row in rows if row.index in selected)
        try:
            previews = [
                build_inherited_repair_preview(
                    language=language,
                    rows=rows,
                    book_rules=document.confirmed_rules(),
                    inherited_rules=self._current_inherited_rules(language),
                    policies=policies,
                    mode_enabled=document.consistency.enabled,
                )
                for language in sorted({row.language for row in rows if row.language})
            ]
        except RuntimeError as exc:
            messagebox.showwarning("按继承规则补修", str(exc), parent=self.root)
            return
        choices = [(preview, candidate) for preview in previews for candidate in preview.candidates]
        if not choices:
            messagebox.showinfo(
                "按继承规则补修",
                "所选范围没有可补修项；语言未知的行请先标注语言。",
                parent=self.root,
            )
            return
        detail = "\n".join(
            f"{i + 1}. [{preview.language}] {candidate.source_term} → {candidate.inherited_target}（{len(candidate.row_indices)} 行）"
            for i, (preview, candidate) in enumerate(choices)
        )
        value = simpledialog.askstring(
            "选择继承规则",
            detail + "\n输入要解除保护的规则编号或范围；取消不修改。",
            initialvalue=f"1-{len(choices)}",
            parent=self.root,
        )
        if value is None:
            return
        try:
            chosen = set(parse_annotation_range(value, len(choices)))
        except ValueError as exc:
            messagebox.showwarning("按继承规则补修", str(exc), parent=self.root)
            return
        if not document.consistency.enabled:
            self.update_status("术语一致性未启用：仅预览，不解除保护。")
            return
        if not messagebox.askyesno(
            "确认继承规则补修",
            f"将解除所选范围内 {len(chosen)} 条规则的保护并免费检查。"
            "确定片段会本地修补；需要 API 的机器行将按语言另行确认费用。是否继续？",
            parent=self.root,
        ):
            return
        latest = store.load()
        if (
            latest is None
            or latest.revision != document.revision
            or self._document.version != version
        ):
            self.update_status("选择期间正文或规则已变化，请重新预览。")
            return
        for preview in previews:
            keys = [
                candidate.rule_key
                for i, (parent, candidate) in enumerate(choices)
                if i in chosen and parent is preview
            ]
            if not keys:
                continue
            result = confirm_inherited_rule_repair(
                store=store,
                runtime=runtime,
                preview=preview,
                selected_rule_keys=keys,
                current_inherited_rules=lambda language=preview.language: (
                    self._current_inherited_rules(language)
                ),
            )
            if not result.committed:
                messagebox.showwarning(
                    "按继承规则补修", result.reason or "未解除保护。", parent=self.root
                )
                return
        self.update_status("已解除所选规则/行范围的保护，开始检查；需要 API 时将确认费用。")
        scopes = []
        for preview in previews:
            selected_candidates = [
                candidate
                for i, (parent, candidate) in enumerate(choices)
                if i in chosen and parent is preview
            ]
            if selected_candidates:
                scopes.append(
                    (
                        frozenset(
                            self._document.row(index).row_id
                            for candidate in selected_candidates
                            for index in candidate.row_indices
                        ),
                        frozenset(candidate.rule_key for candidate in selected_candidates),
                    )
                )
        captured_document = self._document
        context = self._current_book_context()
        epoch = getattr(self, "_term_sync_epoch", 0)

        def repair_selected():
            if (
                self._document is captured_document
                and self._document.version == version
                and self._current_book_context() is context
                and getattr(self, "_term_sync_epoch", 0) == epoch
            ):
                self._run_inherited_repair_scopes(scopes)

        self.root.after(60, repair_selected)

    def _run_inherited_repair_scopes(self, scopes) -> None:
        """Run selected language scopes serially, with a separate fee confirmation."""
        token = object()
        self._term_inherited_repair = token
        context, document = self._current_book_context(), self._document
        controller = getattr(self, "translation_controller", None)
        epoch = getattr(self, "_term_sync_epoch", 0)

        def advance(index=0, waiting=False, attempts=0):
            if getattr(self, "_term_inherited_repair", None) is not token:
                return
            if (
                getattr(self, "_closed", False)
                or context is not self._current_book_context()
                or document is not self._document
                or epoch != getattr(self, "_term_sync_epoch", 0)
                or (waiting and getattr(self, "_term_sync_paused", False))
            ):
                self._term_inherited_repair = None
                return
            worker = getattr(self, "_term_plan_worker", None)
            if (
                getattr(self, "_term_plan_busy", False)
                or (worker is not None and worker.is_alive())
                or getattr(self, "_term_patch_active", False)
                or getattr(controller, "is_translating", False)
                or getattr(getattr(self, "_autosave", None), "state", CLEAN) == SAVING
                or getattr(self, "_term_scoped_runs", {})
                or (waiting and document.has_dirty_rows)
            ):
                if attempts < 600:
                    self.root.after(250, lambda: advance(index, waiting, attempts + 1))
                else:
                    self._term_inherited_repair = None
                    self.update_status("所选补修尚待保存或核验，待处理项已保留；可稍后重试。")
                return
            if index >= len(scopes):
                self._term_inherited_repair = None
                self._metadata_check_only = (document, document.version)
                return
            ids, keys = scopes[index]
            self._start_term_consistency_repair(
                auto=False, selected_row_ids=ids, selected_rule_keys=keys
            )
            self.root.after(100, lambda: advance(index + 1, True))

        advance()

    def _auto_term_local_sync(self) -> None:
        if (
            getattr(self, "_metadata_annotation_active", False)
            or getattr(self, "_term_inherited_repair", None)
            or getattr(self, "_term_scoped_runs", {})
        ):
            return
        """保存后继续本书自动一致性；未完成自动建表的旧会话只本地检查。"""
        if getattr(self, "_term_sync_paused", False) or getattr(self, "_term_observation", None):
            return
        if getattr(self, "_auto_term_running", False) or getattr(
            self, "_pending_term_inverse", None
        ):
            return
        availability = getattr(self, "feature_availability", None)
        if availability is None or not availability.allows_translation_repair:
            return
        # The terminal watcher owns the post-save check (including its exact
        # paid/scoped permissions). Wake it without waiting for its next retry.
        if self._document.version == getattr(self, "_auto_term_document_version", -1):
            return
        for run_id, binding in getattr(self, "_term_run_bindings", {}).items():
            if (
                binding[0] is self._current_book_context()
                and binding[1] is self._document
                and run_id in getattr(self, "_term_finished_runs", {})
                and getattr(self, "_term_committed_rows", {}).get(run_id, (-1,))[0]
                == self._document.version
                and run_id not in getattr(self, "_term_run_followups", set())
            ):
                self._watch_term_open_run(run_id)
                return
        store = self._book_glossary_store_for_state()
        document = store.load() if store is not None else None
        if document is None or not document.consistency.enabled:
            return
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None and flow.job is not None:
            return
        if getattr(self.translation_controller, "is_translating", False):
            return
        self._auto_term_document_version = self._document.version
        self._auto_term_running = True
        try:
            scope = getattr(self, "_metadata_check_rows", None)
            scoped = scope is not None and scope[:2] == (self._document, self._document.version)
            options = {}
            if scoped and scope is not None:
                options["selected_row_ids"] = frozenset(
                    self._document.row(i).row_id for i in scope[2]
                )
            self._start_term_consistency_repair(
                auto=True,
                allow_auto_paid=bool(document.automatic_glossary_scans),
                check_only=scoped
                or getattr(self, "_metadata_check_only", None)
                == (self._document, self._document.version),
                **options,
            )
        finally:
            self._auto_term_running = False

    def _term_action_allowed(self, *, manual=False) -> bool:
        from ..application.feature_availability import get_default_feature_availability

        availability = getattr(self, "feature_availability", get_default_feature_availability())
        allowed = (
            availability.allows_manual_learning
            if manual
            else availability.allows_translation_repair
        )
        if not allowed:
            self.update_status(
                availability.preview_notice or "当前发行版本尚未开放此术语增强操作。"
            )
        return allowed

    @_term_feature_required(manual=False)
    def _on_book_rules_changed(self) -> None:
        """显式规则编辑授权本次同步；重开与普通保存仍只免费检查。"""
        MainWindow._on_quality_rules_changed(self)
        self._auto_term_document_version = -1
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None and flow.job is not None:
            return
        context = self._current_book_context()
        epoch = getattr(self, "_term_sync_epoch", 0)

        controller = getattr(self, "translation_controller", None)

        def continue_repair():
            if (
                epoch == getattr(self, "_term_sync_epoch", 0)
                and not getattr(self, "_term_sync_paused", False)
                and not getattr(controller, "is_translating", False)
            ):
                self._start_term_consistency_repair(auto=True, allow_auto_paid=True)

        if context is not None:
            self._observe_global_glossary(
                context, force_refresh=True, background=True, on_done=continue_repair
            )
        else:
            continue_repair()

    def _term_completed_check_key(self, book, language, *, legacy=False):
        """Use the document revision in memory and a verified save receipt on disk."""
        from ..application.term_check_cache import check_key
        from ..application.term_consistency import rule_execution_digest
        from ..domain.glossary import normalize_target_language, select_glossary_rules

        language = normalize_target_language(language)
        context = self._current_book_context()
        saver = getattr(self, "_book_save_coordinator", None)
        runtime = getattr(saver, "runtime", None)
        if context is None or runtime is None or saver is None:
            return "", False
        saved = getattr(self, "_last_term_save", None)
        durable = bool(
            saved == (context.book_id, self._document, self._document.version)
            and not self._document.has_dirty_rows
            and getattr(getattr(self, "_autosave", None), "state", CLEAN) == CLEAN
        )
        manifest = saver.state_store.load() if durable else None
        if durable and (manifest is None or manifest.pending_save_token or not manifest.save_token):
            durable = False
        state = book.consistency
        history = context.history_dir / "term_sync_history.jsonl"
        try:
            stat = history.stat()
            history_revision = (stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns)
        except FileNotFoundError:
            history_revision = ()
        effective = self._effective_glossary_rules(language)
        rules = select_glossary_rules(book.confirmed_rules(), language) if legacy else effective
        book_rule_keys = {
            item.key for item in select_glossary_rules(book.confirmed_rules(), language)
        }
        pending = {
            key: change.to_dict()
            for key, change in _book_pending_changes(book, context).items()
            if normalize_target_language(change.language) == language
        }
        return check_key(
            [
                "completed-check-v1",
                context.book_id,
                runtime.database_uuid(),
                language,
                legacy,
                (manifest.save_token, manifest.digest_root, manifest.generation)
                if durable and manifest
                else (id(self._document), self._document.version),
                rule_execution_digest(rules),
                rule_execution_digest(effective),
                [
                    (rule.key, rule.retired_targets)
                    for entity in book.entities
                    for rule in entity.rules
                    if rule.key in book_rule_keys
                ],
                state.enabled,
                state.allow_manual_term_patches,
                self.feature_availability.allows_manual_learning,
                state.row_term_exceptions_ref,
                state.forward_only_policies_ref,
                pending,
                {
                    key: run.to_dict()
                    for key, run in state.open_runs.items()
                    if normalize_target_language(run.language) == language
                },
                runtime.history_stamp(),
                history_revision,
            ]
        ), durable

    def _start_term_consistency_repair(
        self,
        auto: bool = False,
        *,
        legacy: bool = False,
        check_only: bool = False,
        apply_manual: bool = False,
        allow_auto_paid: bool = False,
        selected_row_ids: frozenset[str] | None = None,
        selected_rule_keys: frozenset[tuple[str, str]] | None = None,
        on_plan_ready=None,
        explicit_retry: bool = False,
        check_language: str | None = None,
        keep_full_check: bool = False,
    ) -> None:
        """Freeze input in bounded Tk slices; history and matching run off the UI thread."""
        if legacy and (auto or apply_manual or allow_auto_paid):
            self.update_status("旧复检只接受用户显式检查和付费确认，不能自动执行增强操作。")
            return
        if not legacy and not self._term_action_allowed(manual=apply_manual):
            return
        import time

        from ..application.term_consistency import PlanRow
        from ..application.term_history_plan import build_history_plan

        if getattr(self, "_term_observation", None):
            if not auto:
                self.update_status("正在更新全局术语规则，请稍后重试。")
            return
        if auto and getattr(self, "_term_sync_paused", False) and not check_only:
            return
        if not legacy and not auto and not check_only:
            self._term_sync_paused = False
            coordinator = getattr(self, "_term_consistency_coordinator", None)
            if coordinator is not None:
                coordinator.resume()

        worker = getattr(self, "_term_plan_worker", None)
        if getattr(self, "_term_plan_busy", False) or (worker is not None and worker.is_alive()):
            if auto and allow_auto_paid and not getattr(self, "_term_authorized_retry", None):
                binding = (self._current_book_context(), self._document)
                self._term_authorized_retry = binding

                def retry_authorized():
                    if getattr(self, "_term_authorized_retry", None) is not binding:
                        return
                    self._term_authorized_retry = None
                    if (
                        not getattr(self, "_closed", False)
                        and self._current_book_context() is binding[0]
                        and self._document is binding[1]
                    ):
                        self._start_term_consistency_repair(auto=True, allow_auto_paid=True)

                self.root.after(100, retry_authorized)
            return
        self._term_apply_manual = apply_manual
        if getattr(getattr(self, "translation_controller", None), "is_translating", False):
            self.update_status("请先停止翻译，再检查术语。")
            return
        store = self._book_glossary_store_for_state()
        document = store.load() if store else None
        if document is None or store is None:
            self.update_status("本书术语状态不可读，已暂停补修。")
            return
        try:
            self._ensure_global_glossary_readable()
        except RuntimeError as exc:
            self._term_sync_paused = True
            self.update_status(str(exc))
            return
        context = self._current_book_context()
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator else None
        exceptions = protected = frozenset()
        try:
            for field in ("row_term_exceptions_ref", "forward_only_policies_ref"):
                ref = getattr(document.consistency, field)
                if not ref:
                    continue
                if runtime is None:
                    raise RuntimeError("保护数据的运行库不可用")
                loaded = runtime.load_immutable_set(ref)
                if field == "row_term_exceptions_ref":
                    exceptions = loaded
                else:
                    protected = loaded
        except Exception as exc:
            self.update_status(f"保护记录无法核验，已暂停自动修补和付费派发：{exc}")
            return
        try:
            if not auto and not check_only and not legacy and self._cell_paused_term_keys(document):
                document = self._resume_term_cell_groups(store, document, selected_rule_keys)
        except Exception as exc:
            self._term_storage_error = str(exc)
            if runtime is not None:
                runtime.enhancement_error = str(exc)
            self.update_status(f"术语组恢复状态未保存，未执行补修：{exc}")
            return
        language = (
            check_language
            if check_only and check_language is not None
            else str(self.config_manager.get_app_config().get("target_language", ""))
        )
        effective_rules = (
            self._effective_glossary_rules(language)
            if check_language is not None
            else self._effective_glossary_rules()
        )
        rules = document.confirmed_rules() if legacy else effective_rules
        from ..domain.glossary import select_glossary_rules

        rules = select_glossary_rules(rules, language)
        try:
            cache_key, durable_cache = self._term_completed_check_key(
                document, language, legacy=legacy
            )
        except RuntimeError as exc:
            self._term_sync_paused = True
            self._term_storage_error = str(exc)
            if runtime is not None:
                runtime.enhancement_error = str(exc)
            self.update_status(str(exc))
            self._set_term_ui_state("partial", str(exc))
            return
        cached_plan = None
        cached_ref = ""
        if cache_key and selected_row_ids is None and selected_rule_keys is None:
            cached = getattr(self, "_term_completed_plan_cache", None)
            if cached and cached[:3] == (self._document, self._document.version, cache_key):
                cached_plan = cached[3]
            elif (
                durable_cache
                and document.consistency.review_index_ref == f"check:{cache_key}"
                and getattr(self, "_term_check_cache_miss", "") != cache_key
            ):
                cached_ref = document.consistency.review_index_ref
        retired = {rule.key: rule.retired_targets for e in document.entities for rule in e.rules}
        started = time.perf_counter()
        version = self._document.version
        captured_document = self._document
        token = object()
        cancelled = threading.Event()
        self._term_plan_cancel = cancelled
        self._term_plan_token = token
        self._term_plan_busy = True
        rows = []
        result_queue = queue.SimpleQueue()

        def current():
            return (
                getattr(self, "_term_plan_token", None) is token
                and self._current_book_context() is context
                and self._document is captured_document
                and self._document.version == version
            )

        def poll():
            if not current():
                cancelled.set()
                if getattr(self, "_term_plan_token", None) is not token:
                    return
                self._term_plan_busy = False
                self.update_status("检查期间文档已变化，旧计划已丢弃，请重新检查。")
                return
            try:
                result = result_queue.get_nowait()
            except queue.Empty:
                self.root.after(30, poll)
                return
            self._term_plan_busy = False
            if result is None:
                self._term_check_cache_miss = cache_key
                self._start_term_consistency_repair(
                    auto=auto,
                    legacy=legacy,
                    check_only=check_only,
                    apply_manual=apply_manual,
                    allow_auto_paid=allow_auto_paid,
                    selected_row_ids=selected_row_ids,
                    selected_rule_keys=selected_rule_keys,
                    on_plan_ready=on_plan_ready,
                    explicit_retry=explicit_retry,
                    check_language=check_language,
                    keep_full_check=keep_full_check,
                )
                return
            if (
                auto
                and not check_only
                and runtime is not None
                and selected_row_ids is None
                and not isinstance(result, Exception)
                and result.plan.retranslation_indices
            ):
                from dataclasses import replace

                from ..application.term_run_guard import repair_attempt_entries

                # Only Tk reads mutable document rows. Revalidate the complete
                # plan after matching and SQLite lookups finish.
                frozen = tuple(
                    replace(captured_document.row(i)) for i in result.plan.retranslation_indices
                )

                def lookup():
                    entries = repair_attempt_entries(frozen, result.plan.language, effective_rules)
                    return runtime.available_term_attempts(entries)

                self._run_term_plan_task(lookup, lambda available: receive(result, available))
                return
            receive(result)

        def receive(result, available=None):
            latest = store.load()
            if (
                latest is None
                or (
                    (cached_plan is not None or cached_ref)
                    and self._term_completed_check_key(latest, language, legacy=legacy)[0]
                    != cache_key
                )
                or latest.execution_digest() != document.execution_digest()
                or (
                    latest.consistency.row_term_exceptions_ref
                    != document.consistency.row_term_exceptions_ref
                    or latest.consistency.forward_only_policies_ref
                    != document.consistency.forward_only_policies_ref
                    or latest.consistency.enabled != document.consistency.enabled
                    or latest.consistency.pending_overflow_ref
                    != document.consistency.pending_overflow_ref
                    or latest.consistency.allow_manual_term_patches
                    != document.consistency.allow_manual_term_patches
                    or (
                        self._effective_glossary_rules(language)
                        if check_language is not None
                        else self._effective_glossary_rules()
                    )
                    != effective_rules
                    or bool(getattr(self.config_manager, "glossary_load_error", ""))
                    or any(
                        self._effective_glossary_rules(lang) != captured
                        for lang, captured in scoped_effective_rules.items()
                    )
                )
            ):
                self.update_status("规则或保护已变化，请重新检查。")
                return
            if isinstance(result, Exception):
                self.update_status(f"术语检查失败，保留待办：{result}")
                return
            self._last_term_plan_timings = result.timings
            plan = result.plan
            if scoped_effective_rules:
                from dataclasses import replace

                from ..application.term_consistency import rule_execution_digest

                plan = replace(
                    plan,
                    execution_rule_digests={
                        lang: rule_execution_digest(captured)
                        for lang, captured in scoped_effective_rules.items()
                    },
                )
            self._term_check_cache_binding = (captured_document, version, legacy)
            if selected_row_ids is not None:
                from dataclasses import replace

                plan = replace(
                    plan,
                    patches=tuple(p for p in plan.patches if p.row_id in selected_row_ids),
                    manual_patch_proposals=tuple(
                        p for p in plan.manual_patch_proposals if p.row_id in selected_row_ids
                    ),
                    retranslation_indices=tuple(
                        i
                        for i in plan.retranslation_indices
                        if self._document.row(i).row_id in selected_row_ids
                    ),
                )
            self._last_term_plan = plan
            self._set_term_ui_state("partial")
            if callable(on_plan_ready):
                on_plan_ready(plan)
            if check_only:
                self._record_term_check(
                    document,
                    plan,
                    applied=0,
                    **({"legacy": True} if legacy else {}),
                    **({"keep_full_check": True} if keep_full_check else {}),
                )
                if getattr(self, "_metadata_check_rows", None) == metadata_scope:
                    self._metadata_check_rows = None
                self.update_status(
                    "本书规则免费复检完成；增强同步待办与未完成运行保留。"
                    if legacy
                    else "已启用，暂无可用规则"
                    if document.consistency.enabled and not plan.has_usable_rules
                    else "语言元数据免费复检完成；待处理项需显式补修，不自动改写或付费。"
                )
            else:
                manual = bool(getattr(self, "_term_apply_manual", False))
                self._term_apply_manual = False
                self._finish_term_consistency_plan(
                    document,
                    plan,
                    auto=auto,
                    legacy=legacy,
                    apply_manual=manual,
                    allow_auto_paid=allow_auto_paid,
                    _background=auto,
                    _available=available,
                    **({"explicit_retry": True} if explicit_retry else {}),
                )

        def work():
            # On Windows a CPU-bound scan can repeatedly win the GIL while Tk
            # schedules its next callback. Yield at existing cancellation points.
            next_yield = time.perf_counter() + 0.010

            def check_stop():
                nonlocal next_yield
                if time.perf_counter() >= next_yield:
                    time.sleep(0.0001)
                    next_yield = time.perf_counter() + 0.010
                return cancelled.is_set()

            try:
                for change in _book_pending_changes(document, context).values():
                    source, _, lang = change.rule_key.partition("\x1f")
                    retired[(source, lang)] = tuple(
                        dict.fromkeys((*retired.get((source, lang), ()), *change.retired_targets))
                    )
                if selected_row_ids is not None and (check_only or selected_rule_keys is not None):
                    from ..application.term_scoped_check import build_scoped_check

                    result_queue.put(
                        build_scoped_check(
                            book_id=context.book_id if context else "",
                            rows=rows,
                            rules_for_language=lambda lang: scoped_effective_rules.get(lang, ()),
                            action_rule_keys=(
                                frozenset(selected_rule_keys)
                                if selected_rule_keys is not None
                                else None
                            ),
                            runtime=runtime,
                            exceptions=exceptions,
                            protected=protected,
                            retired_targets=retired,
                            allow_manual_patches=document.consistency.allow_manual_term_patches
                            and self.feature_availability.allows_manual_learning,
                            cancelled=check_stop,
                        )
                    )
                    return
                result_queue.put(
                    build_history_plan(
                        book_id=context.book_id if context else "",
                        language=language,
                        rows=rows,
                        rules=effective_rules,
                        check_rules=rules if legacy else None,
                        runtime_path=context.runtime_db_path if runtime and context else None,
                        runtime_store=runtime,
                        retired_targets=retired,
                        keep_check_refs=(document.consistency.review_index_ref,),
                        exceptions=exceptions,
                        protected=protected,
                        allow_manual_patches=document.consistency.allow_manual_term_patches
                        and self.feature_availability.allows_manual_learning,
                        budget_seconds=10.0 if len(rules) <= 100 else 30.0,
                        started_at=started,
                        cancelled=check_stop,
                    )
                )
            except Exception as exc:
                result_queue.put(exc)

        metadata_scope = getattr(self, "_metadata_check_rows", None)
        if cached_plan is not None or cached_ref:
            from ..application.term_history_plan import HistoryPlanResult

            scoped_effective_rules = {}
            if cached_plan is not None:
                result_queue.put(HistoryPlanResult(cached_plan, {"reused": 1.0, "total_s": 0.0}))
            else:

                def read_cached():
                    from ..application.term_check_cache import load_check

                    plan = load_check(runtime, cached_ref)
                    if plan is not None and (
                        plan.signature != document.consistency.last_checked_signature
                        or dict(plan.summary)
                        != {
                            key: value
                            for key, value in document.consistency.last_check_summary.items()
                            if key != "applied"
                        }
                    ):
                        plan = None
                    result_queue.put(
                        HistoryPlanResult(plan, {"reused": 1.0, "total_s": 0.0})
                        if plan is not None
                        else None
                    )

                self._term_plan_worker = threading.Thread(target=read_cached, daemon=True)
                self._term_plan_worker.start()
            self.update_status("签名未变化，复用已完成的术语检查结果。")
            self.root.after(0, poll)
            return
        scope_indices = (
            metadata_scope[2]
            if check_only
            and selected_row_ids is not None
            and metadata_scope
            and metadata_scope[:2] == (captured_document, version)
            else tuple(
                i
                for i in range(captured_document.row_count)
                if selected_row_ids is None or captured_document.row(i).row_id in selected_row_ids
            )
        )
        scoped_effective_rules = (
            {
                lang: self._effective_glossary_rules(lang)
                for lang in {captured_document.row(i).target_language for i in scope_indices}
            }
            if selected_row_ids is not None and (check_only or selected_rule_keys is not None)
            else {}
        )

        def freeze(index=0):
            if not current():
                self._term_plan_busy = False
                return
            deadline = time.perf_counter() + 0.008
            end = index
            while end < min(index + 500, len(scope_indices)):
                offset = end
                i = scope_indices[offset]
                row = captured_document.row(i)
                rows.append(
                    PlanRow(
                        i,
                        row.row_id,
                        row.source,
                        row.target,
                        row.manually_edited,
                        row.target_language,
                        row.metadata_revision,
                        row.edit_revision,
                    )
                )
                end += 1
                if time.perf_counter() >= deadline:
                    break
            if end < len(scope_indices):
                self.root.after(1, lambda: freeze(end))
            else:
                worker = threading.Thread(target=work, daemon=True)
                self._term_plan_worker = worker
                worker.start()
                self.root.after(30, poll)

        self.update_status("正在免费检查术语历史与全文，可继续编辑或停止检查…")
        self._set_term_ui_state("checking")
        freeze()

    def _apply_term_patches_with_history(self, document, patches, *, manual_confirmed=False):
        """Synchronous adapter for non-Tk callers; UI uses the sliced patch job."""
        from dataclasses import replace

        from ..application.term_patch_application import FrozenPatchRows, prepare_term_patches

        self._ensure_term_storage_writable()
        self._ensure_global_glossary_readable()
        history = self._term_sync_history()
        store = self._book_glossary_store_for_state()
        if history is None or store is None:
            raise RuntimeError("同步历史不可用，正文未改写")
        coordinator = getattr(self, "_book_save_coordinator", None)
        prepared = prepare_term_patches(
            FrozenPatchRows({p.index: replace(document.row(p.index)) for p in patches}),
            patches,
            history=history,
            store=store,
            runtime=getattr(coordinator, "runtime", None),
            manual_confirmed=manual_confirmed,
        )
        applied = set()
        applied_operations = set()
        for operation in prepared.operations:
            if document.apply_term_target(operation.index, operation.change.after_target):
                applied.add(operation.index)
                applied_operations.add(
                    (
                        operation.group_id,
                        operation.change.row_id,
                        operation.change.before_edit_revision,
                    )
                )
        receipts = prepared.actual_receipts(applied_operations)
        history.record_groups(receipts)
        self._queue_term_group_completion(history, receipts, document)
        if applied:
            self._on_quality_row_indices_changed(tuple(applied))
        return {
            "applied": len(applied),
            "skipped": prepared.skipped,
            "conflicts": prepared.conflicts,
        }

    def _start_term_patch_job(self, book, plan, *, manual_confirmed=False, on_complete=None):
        """Freeze/apply bounded UI slices; all journal and state publication stays off Tk."""
        import time
        from dataclasses import replace

        from ..application.term_patch_application import FrozenPatchRows, prepare_term_patches

        if getattr(self, "_term_patch_active", False):
            return
        context, document = self._current_book_context(), self._document
        store, history = self._book_glossary_store_for_state(), self._term_sync_history()
        if store is None or history is None:
            self.update_status("同步历史不可用，正文未改写")
            return
        runtime = getattr(getattr(self, "_book_save_coordinator", None), "runtime", None)
        self._term_patch_active = True
        cancelled = threading.Event()
        self._term_patch_cancel = cancelled
        version = document.version
        indices = iter(dict.fromkeys(p.index for p in plan.patches))
        frozen = {}
        mailbox = queue.SimpleQueue()
        applied = set()
        applied_rows = set()
        offset = 0
        prepared = None
        error = ""

        def bound():
            return (
                self._current_book_context() is context
                and self._document is document
                and not getattr(self, "_closed", False)
            )

        def permission_signature(value):
            state = value.consistency
            return (
                value.execution_digest(),
                state.enabled,
                state.allow_manual_term_patches,
                state.row_term_exceptions_ref,
                state.forward_only_policies_ref,
            )

        permission = permission_signature(book)

        def validate():
            latest = store.load()
            if latest is None or permission_signature(latest) != permission:
                raise RuntimeError("规则、模式或人工修补权限已变化，剩余片段未写入")

        def failed(exc):
            self._term_patch_active = False
            self.update_status(f"片段修补未完成，已保留正文与准备日志：{exc}")
            self._release_book_write_if_idle()

        def prepare():
            try:
                validate()
                mailbox.put(
                    prepare_term_patches(
                        FrozenPatchRows(frozen),
                        plan.patches,
                        history=history,
                        store=store,
                        runtime=runtime,
                        manual_confirmed=manual_confirmed,
                        cancelled=cancelled.is_set,
                    )
                )
            except Exception as exc:
                mailbox.put(exc)

        def freeze():
            if not bound() or document.version != version or cancelled.is_set():
                failed("冻结期间正文已变化或已停止，请重新检查")
                return
            deadline = time.perf_counter() + 0.008
            for _ in range(500):
                index = next(indices, None)
                if index is None:
                    threading.Thread(target=prepare, daemon=True).start()
                    self.root.after(20, poll_prepared)
                    return
                frozen[index] = replace(document.row(index))
                if time.perf_counter() >= deadline:
                    break
            self.root.after(1, freeze)

        def poll_prepared():
            nonlocal prepared
            try:
                result = mailbox.get_nowait()
            except queue.Empty:
                self.root.after(20, poll_prepared)
                return
            if isinstance(result, Exception):
                failed(result)
                return
            prepared = result
            request_slice()

        def request_slice():
            # Check persisted permissions on the worker before each slice.
            # Stop/undo/mode changes also revoke the UI cancellation event.
            def check():
                try:
                    validate()
                    mailbox.put(None)
                except Exception as exc:
                    mailbox.put(exc)

            threading.Thread(target=check, daemon=True).start()
            self.root.after(1, poll_slice)

        def poll_slice():
            nonlocal error
            try:
                result = mailbox.get_nowait()
            except queue.Empty:
                self.root.after(5, poll_slice)
                return
            if isinstance(result, Exception):
                error = str(result)
                cancelled.set()
            apply_slice()

        def apply_slice():
            nonlocal offset, version, error
            assert prepared is not None
            # Effective global rules belong to the execution permission too.
            # Read config/Tk state here, at the actual UI write boundary.
            try:
                self._ensure_global_glossary_readable()
                from ..application.term_consistency import rule_execution_digest

                if any(
                    rule_execution_digest(self._effective_glossary_rules(language)) != digest
                    for language, digest in (
                        plan.execution_rule_digests or {plan.language: plan.rules_digest}
                    ).items()
                ):
                    raise RuntimeError("有效术语规则已变化，剩余片段未写入")
            except Exception as exc:
                cancelled.set()
                error = str(exc)
            if not bound() or document.version != version:
                cancelled.set()
                error = error or "书籍或正文已变化，剩余片段未写入"
            deadline = time.perf_counter() + 0.008
            count = 0
            while offset < len(prepared.operations) and not cancelled.is_set():
                operation = prepared.operations[offset]
                if operation.group_id in getattr(self, "_term_cell_paused_groups", set()):
                    offset += 1
                    continue
                change = operation.change
                row = document.row(operation.index)
                if (
                    row.row_id != change.row_id
                    or row.target != change.before_target
                    or row.source != frozen[operation.index].source
                    or row.metadata_revision != change.before_revision
                    or row.edit_revision != change.before_edit_revision
                ):
                    error = "行身份或版本已变化，剩余片段未写入"
                    cancelled.set()
                    break
                if document.apply_term_target(operation.index, change.after_target):
                    applied.add((operation.group_id, change.row_id, change.before_edit_revision))
                    applied_rows.add(operation.index)
                    self._refresh_rows_after_group_restore((change.row_id,))
                offset += 1
                count += 1
                version = document.version
                if count >= 100 or time.perf_counter() >= deadline:
                    break
            if offset < len(prepared.operations) and not cancelled.is_set():
                self.root.after(1, request_slice)
                return

            # Persist only actual effects before queuing completion receipts.
            def finish():
                try:
                    assert prepared is not None
                    receipts = prepared.actual_receipts(applied)
                    history.record_groups(receipts)
                    mailbox.put(receipts)
                except Exception as exc:
                    mailbox.put(exc)

            threading.Thread(target=finish, daemon=True).start()
            self.root.after(20, poll_finished)

        def poll_finished():
            try:
                result = mailbox.get_nowait()
            except queue.Empty:
                self.root.after(20, poll_finished)
                return
            self._term_patch_active = False
            if isinstance(result, Exception):
                failed(result)
                if applied_rows and bound():
                    self._schedule_save_to_target(0)
                return
            if bound():
                self._queue_term_group_completion(history, result, document)
                if applied_rows:
                    self._on_quality_row_indices_changed(tuple(applied_rows))
                    self._schedule_save_to_target(0)
                if cancelled.is_set():
                    self.update_status(
                        f"片段修补已停止，保留 {len(applied_rows)} 行已完成修改。{error}"
                    )
                elif callable(on_complete):
                    assert prepared is not None
                    on_complete(
                        {
                            "applied": len(applied_rows),
                            "skipped": prepared.skipped,
                            "conflicts": prepared.conflicts,
                        }
                    )
            self._release_book_write_if_idle()

        self._set_term_ui_state("patching")
        self.root.after(1, freeze)

    def _prepare_term_translation_writes(self, controller_run, updates):
        """Prepare durable group propagation receipts before accepting API repair rows."""
        import uuid
        from dataclasses import replace

        from ..application.book_state_mutation import BookStateMutation
        from ..application.term_run_guard import RelevantRules
        from ..application.term_sync_history import MetadataRowChange, TermChangeGroupEntry
        from ..application.translation_document import TranslationDocument
        from ..domain.book_consistency import PendingSyncChange

        try:
            self._ensure_global_glossary_readable()
            self._ensure_term_storage_writable()
            # A repair can span many batches. Keep one journal until the run ends
            # instead of retaining a complete parsed history per pending batch.
            context = self._current_book_context()
            cached = getattr(self, "_term_repair_history", None)
            if cached is None or cached[0] != controller_run or cached[1] is not context:
                history = self._term_sync_history()
                self._term_repair_history = (controller_run, context, history)
            else:
                history = cached[2]
            store = self._book_glossary_store_for_state()
            book = store.load() if store else None
            coordinator = getattr(self, "_book_save_coordinator", None)
            if history is None or store is None or book is None or coordinator is None:
                raise RuntimeError("术语组日志或运行库不可用")
            language = self.translation_controller._result_target_language
            pending_changes = _book_pending_changes(book, self._current_book_context())
            rules = RelevantRules(self._effective_glossary_rules(language))
            paused = self._cell_paused_term_keys(book)
            # The controller passes its mutable eligible-update set. Remove only
            # rows that would rewrite a paused group's term; other rows commit.
            group_ids = {}
            missing = {}
            changes = {}
            for index, target in tuple(updates.items()):
                row = self._document.row(index)
                relevant = rules.for_source(row.source)
                if any(rule.key in paused for rule in relevant):
                    updates.pop(index)
                    continue
                projected = TranslationDocument([replace(row)])
                if not projected.update_term_translation(0, target, target_language=language):
                    continue
                after = projected.row(0)
                keys = tuple(f"{r.source}\x1f{r.target_language}" for r in relevant)
                by_group = {}
                for key in keys:
                    if key not in group_ids:
                        pending = pending_changes.get(key)
                        group_id = pending.change_group if pending else ""
                        if not group_id:
                            group_id = missing[key] = uuid.uuid4().hex
                        group_ids[key] = group_id
                    by_group.setdefault(group_ids[key], []).append(key)
                for group_id, member_keys in by_group.items():
                    changes.setdefault(group_id, []).append(
                        MetadataRowChange(
                            row.row_id,
                            index,
                            before_language=row.target_language,
                            after_language=after.target_language,
                            before_source=row.language_source,
                            after_source=after.language_source,
                            before_revision=row.metadata_revision,
                            after_revision=after.metadata_revision,
                            before_edit_revision=row.edit_revision,
                            after_edit_revision=after.edit_revision,
                            before_target=row.target,
                            after_target=after.target,
                            source_sha=hashlib.sha256(row.source.encode("utf-8")).hexdigest(),
                            rule_keys=tuple(member_keys),
                        )
                    )
            groups = {
                group_id: TermChangeGroupEntry(
                    group_id=group_id,
                    created_at=_utc_now(),
                    status="prepared",
                    rule_keys=(key,),
                    source_language=language,
                )
                for key, group_id in missing.items()
            }
            if not changes:
                return None
            worker = getattr(coordinator, "term_commit_worker", None)
            controller = self.translation_controller
            background = (
                getattr(controller, "_committing_event", None) is not None
                and getattr(controller, "_event_pump", None) is not None
                and callable(getattr(worker, "stage_journal", None))
            )
            document = self._document
            runtime = coordinator.runtime
            paused_groups = frozenset(getattr(self, "_term_cell_paused_groups", ()))

            def attach(latest):
                pending = dict(latest.consistency.pending_sync_changes)
                for key, group_id in missing.items():
                    previous = pending_changes.get(key) or PendingSyncChange(
                        rule_key=key, language=language
                    )
                    if previous.change_group:
                        raise RuntimeError("术语待办已变化，请重新检查")
                    pending[key] = replace(previous, change_group=group_id)
                return replace(
                    latest, consistency=replace(latest.consistency, pending_sync_changes=pending)
                )

            def build():
                from ..application.glossary_activity import book_lock

                # Only projected changes and book services cross the thread boundary.
                # A new group must exist durably before the pending map refers to it.
                # Until Tk accepts the batch, it contains no speculative row effects.
                with book_lock(history.path):
                    existing_ids = set(changes).difference(groups)
                    existing = history.find_groups(existing_ids)
                    if existing_ids.difference(existing):
                        raise RuntimeError("关联术语组日志缺失")
                    if background and missing:
                        history.record_groups(tuple(groups.values()))
                    groups.update(existing)
                    receipts = tuple(
                        replace(
                            groups[group_id],
                            status="prepared",
                            journal_phase="effects",
                            propagated_rows=(*groups[group_id].propagated_rows, *members),
                        )
                        for group_id, members in changes.items()
                    )
                    if not background:
                        history.record_groups(receipts)
                    expected = book.revision
                    if missing:
                        change = BookStateMutation(store, runtime).commit(
                            attach, expected_revision=expected
                        )
                        expected = change.document.revision
                    publish = history.stage_groups(receipts) if background else None
                    return expected, receipts, publish

            if not background or worker is None:
                _, receipts, _ = build()
                return lambda: self._queue_term_group_completion(history, receipts, document)

            future = worker.stage_journal(build)

            def finish():
                try:
                    expected, receipts, publish = future.result()
                    if (
                        context is not self._current_book_context()
                        or document is not self._document
                    ):
                        raise RuntimeError("书籍或正文已切换")
                    self._ensure_global_glossary_readable()
                    self._ensure_term_storage_writable()
                    latest = store.load()
                    if (
                        latest is None
                        or latest.revision != expected
                        or paused_groups != frozenset(getattr(self, "_term_cell_paused_groups", ()))
                        or not publish()
                    ):
                        return None
                    return lambda: self._queue_term_group_completion(history, receipts, document)
                except Exception:
                    self._term_sync_paused = True
                    raise

            return PendingTermWrite(future.done, finish)
        except Exception:
            self._term_sync_paused = True
            raise

    def _queue_term_group_completion(self, history, receipts, document):
        pending = getattr(self, "_pending_term_groups", {})
        for receipt in receipts:
            if receipt.status == "abandoned":
                continue
            pending[receipt.group_id] = (
                getattr(self._current_book_context(), "book_id", ""),
                document,
                document.version,
                history,
                receipt,
            )
        self._pending_term_groups = pending

    def _saved_term_groups(self, generation: int):
        pending = getattr(self, "_pending_term_groups", {})
        book_id = getattr(self._current_book_context(), "book_id", "")
        return [
            (key, history, receipt)
            for key, (book, document, version, history, receipt) in pending.items()
            if book == book_id and document is self._document and version <= generation
        ]

    def _freeze_term_receipts(self, generation: int):
        """Serialize the completion journal with the save, publish only for CLEAN."""
        from dataclasses import replace

        from ..application.glossary_activity import book_lock

        ready = self._saved_term_groups(generation)
        if not ready:
            return None
        # stage_groups reads the cached journal under the same lock as the
        # repair worker. Publication checks its signature again on Tk.
        history = ready[0][1]
        store = history.glossary_store

        def stage():
            expected = store.load() if store is not None else None
            publish = history.stage_groups(
                tuple(replace(receipt, status="committed") for _, _, receipt in ready)
            )

            def finish():
                current = self._saved_term_groups(generation)
                if len(current) != len(ready) or any(
                    now[2] is not before[2] for now, before in zip(current, ready, strict=True)
                ):
                    return False
                if store is None:
                    return publish()
                lock = book_lock(store.path)
                if not lock.acquire(blocking=False):
                    return False
                try:
                    return store.load() == expected and publish()
                finally:
                    lock.release()

            return finish

        return stage

    def _commit_saved_term_groups(self, generation: int, publish=None) -> bool:
        from dataclasses import replace

        ready = self._saved_term_groups(generation)
        if not ready:
            return True
        try:
            if publish is None:
                ready[0][1].record_groups(
                    tuple(replace(receipt, status="committed") for _, _, receipt in ready)
                )
            elif not publish():
                # A concurrent repair can invalidate the staged file. Keep the
                # pending groups and rebuild on the save worker, never on Tk.
                if (
                    generation == self._document.version
                    and getattr(self, "_term_receipt_retry_generation", None) != generation
                ):
                    self._term_receipt_retry_generation = generation
                    self._autosave.mark_dirty(source="batch", debounce_ms=150)
                    return False
                raise RuntimeError("术语组记录被占用或已变化，请重试保存")
        except (OSError, RuntimeError) as exc:
            self._autosave.mark_save_failed(str(exc))
            self._set_save_status("术语组完成凭证未保存")
            self.update_status(f"正文已保存，术语组完成凭证待重试：{exc}")
            return False
        self._term_receipt_retry_generation = None
        for key, _, _ in ready:
            self._pending_term_groups.pop(key, None)
        return True

    def _paid_term_input_guard(self, plan):
        from ..application.term_consistency import rule_execution_digest

        if getattr(self.config_manager, "glossary_load_error", ""):
            self._term_sync_paused = True
            return None
        store = self._book_glossary_store_for_state()
        book = store.load() if store else None
        if book is None or rule_execution_digest(
            self._effective_glossary_rules(plan.language)
        ) != plan.execution_rule_digests.get(plan.language, plan.rules_digest):
            return None
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator else None
        refs = (
            book.consistency.row_term_exceptions_ref,
            book.consistency.forward_only_policies_ref,
        )
        try:
            _book_pending_changes(book, self._current_book_context())
            for ref in refs:
                if ref:
                    if runtime is None:
                        return None
                    runtime.load_immutable_set(ref)
            rows = []
            for index in plan.retranslation_indices:
                row = self._document.row(index)
                if row.manually_edited or row.target_language != plan.language:
                    return None
                rows.append(
                    (row.row_id, row.source, row.target, row.edit_revision, row.metadata_revision)
                )
        except Exception:
            return None
        session = getattr(getattr(self, "file_importer", None), "session", None)
        return (
            id(self._current_book_context()),
            getattr(session, "session_id", ""),
            id(self._document),
            tuple(rows),
            book.consistency.pending_overflow_ref,
            refs,
            book.consistency.enabled,
        )

    @_release_idle_write_after
    def _finish_term_consistency_plan(
        self,
        document,
        plan,
        *,
        auto=False,
        legacy=False,
        apply_manual=False,
        allow_auto_paid=False,
        explicit_retry=False,
        _patch_result=None,
        _background=False,
        _available=None,
    ) -> None:
        from dataclasses import replace

        try:
            self._ensure_global_glossary_readable()
        except RuntimeError as exc:
            self._term_sync_paused = True
            self.update_status(str(exc))
            return
        if legacy and (auto or apply_manual or allow_auto_paid):
            self.update_status("旧复检只接受用户显式检查和付费确认，不能自动执行增强操作。")
            return
        if not legacy and not self._term_action_allowed(manual=apply_manual):
            return
        coordinator_store = getattr(self, "_book_save_coordinator", None)
        if (
            not legacy
            and any(patch.manual for patch in plan.patches)
            and not self._term_action_allowed(manual=True)
        ):
            return
        runtime = getattr(coordinator_store, "runtime", None)
        if runtime is not None and plan.retranslation_indices:
            available = _available
            if available is None:
                from ..application.term_run_guard import repair_attempt_entries

                entries = repair_attempt_entries(
                    tuple(self._document.row(i) for i in plan.retranslation_indices),
                    plan.language,
                    self._effective_glossary_rules(plan.language),
                )
                available = runtime.available_term_attempts(entries)
            if explicit_retry:
                available = tuple(not unused for unused in available)
            blocked = tuple(
                i
                for i, free in zip(plan.retranslation_indices, available, strict=False)
                if not free
            )
            self._term_attempt_blocked_indices = blocked
            plan = replace(
                plan,
                retranslation_indices=tuple(
                    i
                    for i, free in zip(plan.retranslation_indices, available, strict=False)
                    if free
                ),
                review_pending_indices=tuple(
                    sorted(set(plan.review_pending_indices) | set(blocked))
                ),
            )
        if auto and not legacy:
            from ..application.term_group_pause import filter_paused_actions

            store = self._book_glossary_store_for_state()
            latest = store.load() if store else None
            if latest is None:
                self.update_status("术语组暂停状态不可读，保留待办。")
                return
            plan = filter_paused_actions(
                plan,
                self._cell_paused_term_keys(latest),
                self._effective_glossary_rules(plan.language),
                lambda index: self._document.row(index).source,
            )
            document = latest
        self._last_term_plan = plan

        if not document.consistency.enabled and not legacy:
            self.update_status("检查完成（仅预览）：请启用术语一致性后执行补修。")
            return
        applied = 0
        manual_confirmed = False
        if legacy:
            from dataclasses import replace

            plan = replace(
                plan,
                patches=(),
                retranslation_indices=tuple(
                    sorted(
                        (
                            set(plan.retranslation_indices)
                            | {p.index for p in plan.patches if not p.manual}
                        )
                        - set(plan.review_pending_indices)
                        - set(plan.exception_indices)
                        - set(plan.protected_indices)
                    )
                ),
            )
        if apply_manual and plan.manual_patch_proposals and document.consistency.enabled:
            # §5.4：人工行默认只生成待应用项；这里由用户显式确认后，只改
            # 已唯一定位的术语片段，不整行重译、不调用 API。
            from dataclasses import replace as _replace

            preview = "\n".join(
                f"第 {item.index + 1} 行：{item.old_fragment or '（该术语缺失）'}"
                f" → {item.new_fragment}"
                for item in plan.manual_patch_proposals[:20]
            )
            remaining = len(plan.manual_patch_proposals) - 20
            detail = f"\n…其余 {remaining} 项" if remaining > 0 else ""
            if not messagebox.askyesno(
                "应用待应用的人工术语片段",
                f"将只修改以下人工行中的确定术语片段"
                f"（共 {len(plan.manual_patch_proposals)} 项）：\n{preview}{detail}\n\n"
                "不改其他文字、不重译整行、不调用 API。是否继续？",
                parent=self.root,
            ):
                self.update_status("已取消应用人工术语片段；待应用项保留。")
            else:
                manual_confirmed = True
                actionable = tuple(p for p in plan.manual_patch_proposals if p.span[0] >= 0)
                applied_rows = {p.index for p in actionable}
                remaining = tuple(i for i in plan.manual_pending_indices if i not in applied_rows)
                plan = _replace(
                    plan,
                    patches=(*plan.patches, *actionable),
                    manual_patch_proposals=(),
                    manual_pending_indices=remaining,
                    summary={**plan.summary, "manual_patch_proposals": len(remaining)},
                )
        if plan.patches and document.consistency.enabled:
            store = self._book_glossary_store_for_state()
            latest = store.load() if store else None
            if (
                latest is None
                or not latest.consistency.enabled
                or latest.consistency.allow_manual_term_patches
                != document.consistency.allow_manual_term_patches
                or latest.execution_digest() != document.execution_digest()
                or latest.consistency.row_term_exceptions_ref
                != document.consistency.row_term_exceptions_ref
                or latest.consistency.forward_only_policies_ref
                != document.consistency.forward_only_policies_ref
            ):
                self.update_status("规则、保护或人工修补权限已变化，旧计划未执行，请重新检查。")
                return
            if _patch_result is None:
                if not self._acquire_book_write_lease("术语片段修补"):
                    return
                self._start_term_patch_job(
                    document,
                    plan,
                    manual_confirmed=manual_confirmed,
                    on_complete=lambda counts: self._finish_term_consistency_plan(
                        document,
                        plan,
                        auto=auto,
                        legacy=legacy,
                        allow_auto_paid=allow_auto_paid,
                        explicit_retry=explicit_retry,
                        _patch_result=counts,
                        _background=_background,
                    ),
                )
                return
            applied = _patch_result["applied"]

        def complete(recorded):
            self._complete_term_plan(
                document,
                plan,
                applied=applied,
                recorded=recorded,
                auto=auto,
                legacy=legacy,
                allow_auto_paid=allow_auto_paid,
                explicit_retry=explicit_retry,
                background=_background,
            )

        if _background:
            self._record_term_check(document, plan, applied=applied, on_recorded=complete)
        else:
            complete(
                self._record_term_check(
                    document, plan, applied=applied, **({"legacy": True} if legacy else {})
                )
            )

    def _complete_term_plan(
        self,
        document,
        plan,
        *,
        applied,
        recorded,
        auto,
        legacy,
        allow_auto_paid,
        explicit_retry,
        background,
    ):
        language = plan.language
        if legacy:
            completion = (
                "本书规则复检完成"
                if plan.has_usable_rules and plan.is_fully_synced
                else "本书规则复检部分完成：仍有待处理项"
                if plan.has_usable_rules
                else "本书暂无可用规则"
            )
            completion += "；仅检查本书规则，增强同步待办与未完成运行保留"
        elif not plan.has_usable_rules:
            completion = "已启用，暂无可用规则" if document.consistency.enabled else "暂无可用规则"
        elif plan.is_fully_synced:
            completion = "已完成全文术语同步" if recorded else "检查完成，等待保存确认"
        else:
            completion = "部分完成：仍有待处理项（待应用/待核/语言未知/需重译）"
        message = (
            f"{completion}。已修补 {applied} 行；待应用人工片段 "
            f"{len(plan.manual_pending_indices)} 行；待核 {plan.summary.get('review_items', len(plan.review_items))} 项；"
            f"语言未知 {len(plan.language_unknown_indices)} 行；"
            f"用户保留例外 {len(plan.exception_indices)} 行；"
            f"仅向后生效 {len(plan.protected_indices)} 行。"
        )
        if not plan.history_complete:
            message += (
                f" 历史检查未完成，{len(plan.history_unknown_indices)} 行待核；再次点击可免费续查。"
            )
        if plan.retranslation_indices and (not auto or allow_auto_paid):
            paid_guard = self._paid_term_input_guard(plan)
            if paid_guard is None:
                self.update_status("译文、规则或保护无法核验，请先重新免费检查。")
                return
            proceed = auto or messagebox.askyesno(
                "补充术语修复",
                f"{message}\n\n另有 {len(plan.retranslation_indices)} 行机器译文明确违规，"
                "需要调用 API 稀疏重译。是否现在继续？",
                parent=self.root,
            )
            if proceed:
                if not background and self._paid_term_input_guard(plan) != paid_guard:
                    self.update_status("确认期间译文、规则或保护已变化，未派发，请重新检查。")
                    return
                # S2：付费派发前先把 open run 落库；完成/转待办后才清。
                if not auto and not self._resume_term_capacity_pause():
                    return
                allowed = (
                    self._allow_paid_term_work("本书术语复检", legacy=True)
                    if legacy
                    else self._allow_paid_term_work("补充术语修复")
                )
                if not allowed:
                    return
                check_protocol = getattr(self.translation_controller, "_check_term_protocol", None)
                if callable(check_protocol) and not check_protocol():
                    return
                if background:
                    self._begin_term_open_run(
                        language,
                        plan.signature,
                        plan=plan,
                        explicit_retry=explicit_retry,
                        on_ready=lambda run_id: self._dispatch_term_repair(run_id, plan, legacy),
                        paid_guard=paid_guard,
                    )
                    return
                run_id = self._begin_term_open_run(
                    language,
                    plan.signature,
                    plan=plan,
                    **({"explicit_retry": True} if explicit_retry else {}),
                )
                if not run_id:
                    return
                if self._dispatch_term_repair(run_id, plan, legacy):
                    return
        self.update_status(message)
        if not plan.has_actionable_work and not auto:
            messagebox.showinfo(
                "本书术语复检" if legacy else "补充术语修复", message, parent=self.root
            )

    def _dispatch_term_repair(self, run_id, plan, legacy):
        language = plan.language
        runtime = getattr(getattr(self, "_book_save_coordinator", None), "runtime", None)
        self._prepared_term_open_run = run_id
        scoped = bool(plan.execution_rule_digests)
        try:
            accepted = self.translation_controller.retranslate_indices(
                plan.retranslation_indices,
                run_label="term_recheck",
                **({"target_language": language} if scoped else {}),
            )
        finally:
            self._prepared_term_open_run = ""
        if accepted:
            if legacy:
                legacy_runs = getattr(self, "_term_legacy_runs", set())
                legacy_runs.add(run_id)
                self._term_legacy_runs = legacy_runs
            if scoped:
                scopes = getattr(self, "_term_scoped_runs", {})
                scopes[run_id] = language
                self._term_scoped_runs = scopes
            controller_run = getattr(self.translation_controller, "_current_run_id", "")
            mapping = getattr(self, "_term_controller_runs", {})
            mapping[controller_run] = run_id
            self._term_controller_runs = mapping
            requests = getattr(self, "_term_requested_rows", {})
            requests[run_id] = set(plan.retranslation_indices)
            self._term_requested_rows = requests
            self._watch_term_open_run(run_id)
            self.update_status(f"开始重译 {len(plan.retranslation_indices)} 行（术语一致性）…")
            self._set_term_ui_state("retranslating")
            return True
        # False is the controller's proof that no worker was accepted.
        if runtime is not None:
            runtime.release_unstarted_term_attempts(run_id)
        self._finish_term_open_run(run_id)
        return False

    @_term_feature_required(manual=False)
    def retry_selected_term_repairs(self, indices=None) -> None:
        indices = self._selected_row_indices() if indices is None else indices
        if not indices:
            self.update_status("请先选中需要重试的行。")
            return
        document = self._document
        context = self._current_book_context()
        version = document.version
        selected = frozenset(document.row(i).row_id for i in indices)
        if not messagebox.askyesno(
            "重试术语补修",
            "上一次请求可能已产生费用。是否为选中行允许一次新的补修尝试？",
            parent=self.root,
        ):
            return
        if (
            self._document is not document
            or self._current_book_context() is not context
            or document.version != version
        ):
            self.update_status("确认期间书籍或正文已变化，请重新选择失败行。")
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        if coordinator is None:
            self.update_status("费用凭证存储不可用，未重试。")
            return
        try:
            self._ensure_term_storage_writable()
        except Exception as exc:
            self.update_status(f"重试未启动，保留原尝试凭证：{exc}")
            return
        self._start_term_consistency_repair(
            auto=False,
            selected_row_ids=selected,
            explicit_retry=True,
        )

    def _begin_term_open_run(
        self,
        language: str,
        signature: str,
        *,
        plan=None,
        explicit_retry=False,
        on_ready=None,
        paid_guard=None,
    ) -> str:
        """付费补修派发前持久化 open run（S2 §39）；返回 run_id。"""
        import uuid as _uuid

        run_id = f"term-{_uuid.uuid4().hex}"
        store = self._book_glossary_store_for_state()
        if store is None:
            return ""
        from ..application.book_state_mutation import BookStateMutation, with_open_run
        from ..domain.book_consistency import OpenRun

        session = getattr(getattr(self, "file_importer", None), "session", None)
        run = OpenRun(
            run_id=run_id,
            language=language,
            session_id=str(getattr(session, "session_id", "")),
            started_at=_utc_now(),
            document_signature=signature,
            status="running",
        )
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        try:
            if runtime is None:
                raise RuntimeError("费用凭证存储不可用")
            self._ensure_term_storage_writable()
            from dataclasses import replace

            from ..application.term_run_guard import repair_attempt_entries

            frozen = (
                tuple(replace(self._document.row(i)) for i in plan.retranslation_indices)
                if plan is not None
                else ()
            )
            rules = self._effective_glossary_rules(language) if plan is not None else ()
        except Exception as exc:
            self.update_status(f"运行准备失败，未派发付费补修：{exc}")
            return ""

        expected_revision = None

        def publish():
            # The open run must be durable before reserving any paid slots.
            entries = repair_attempt_entries(frozen, language, rules) if frozen else ()
            result = BookStateMutation(store, runtime).commit(
                lambda doc: with_open_run(doc, run),
                expected_revision=expected_revision,
            )
            if on_ready is not None:
                store.load()  # Re-parse the published file off Tk.
            return result.document, entries

        def reserve(entries):
            try:
                if plan is not None and not runtime.reserve_term_attempts(
                    entries, run_id, **({"retry": True} if explicit_retry else {})
                ):
                    self.update_status(
                        "相同术语修订已尝试补修；请选中失败行后使用“重试选中行的术语补修”。"
                    )
                    from ..application.book_state_mutation import without_open_run

                    BookStateMutation(store, runtime).commit(
                        lambda doc: without_open_run(doc, run_id)
                    )
                    return ""
            except Exception as exc:  # noqa: BLE001 - 准备失败禁止付费派发
                if runtime is not None:
                    try:
                        runtime.release_unstarted_term_attempts(run_id)
                        from ..application.book_state_mutation import without_open_run

                        BookStateMutation(store, runtime).commit(
                            lambda doc: without_open_run(doc, run_id)
                        )
                    except Exception:
                        logger.exception("未启动补修的尝试额度退还失败")
                logger.warning("术语补修运行标记写入失败: %s", exc)
                self.update_status(f"运行标记未保存，未派发付费补修：{exc}")
                return ""
            runs = getattr(self, "_term_run_bindings", {})
            runs[run_id] = (self._current_book_context(), self._document, self._document.version)
            self._term_run_bindings = runs
            self._last_term_save = None
            return run_id

        if on_ready is None:
            try:
                _, entries = publish()
            except Exception as exc:
                self.update_status(f"运行标记未保存，未派发付费补修：{exc}")
                return ""
            return reserve(entries)

        def ready(outcome):
            published, entries = outcome
            if (
                store.load() != published
                or self._paid_term_input_guard(plan) != paid_guard
                or not self._allow_paid_term_work("补充术语修复")
            ):
                threading.Thread(target=discard, daemon=True).start()
                self.update_status("准备期间译文、规则或保护已变化，未派发，请重新检查。")
                return
            accepted = reserve(entries)
            if accepted:
                on_ready(accepted)

        def discard():
            from ..application.book_state_mutation import without_open_run

            try:
                BookStateMutation(store, runtime).commit(lambda doc: without_open_run(doc, run_id))
            except Exception:
                logger.warning("未派发的运行标记留待下次恢复", exc_info=True)

        latest = store.load()
        if latest is None or not latest.consistency.enabled:
            self.update_status("本书术语状态已变化，未派发，请重新检查。")
            return ""
        expected_revision = latest.revision
        self._run_term_plan_task(publish, ready, discard=discard)
        return ""

    def _finish_term_open_run(self, run_id: str, *, incomplete: bool = False) -> None:
        """输出/保存完成或转持久待办后清除 open run；不存在时幂等。"""
        if not run_id:
            return
        store = self._book_glossary_store_for_state()
        if store is None:
            return
        from ..application.book_state_mutation import BookStateMutation, without_open_run

        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        try:
            from dataclasses import replace

            def completed(doc):
                doc = (
                    without_open_run(doc, run_id)
                    if not incomplete and run_id in doc.consistency.open_runs
                    else doc
                )
                if incomplete:
                    doc = replace(
                        doc,
                        consistency=replace(
                            doc.consistency,
                            requires_full_check=True,
                            pause_reason=sync_pause_reason(
                                doc.consistency.pause_reason,
                                "部分术语补修未完成，请复检并显式重试失败项。",
                            ),
                        ),
                    )
                return doc

            BookStateMutation(store, runtime).commit(completed)
        except Exception as exc:  # noqa: BLE001 - 清理失败保留标记，重开可识别
            logger.warning("术语补修运行标记清理失败: %s", exc)

    def _on_text_run_start(self, controller_run: str, mode: str, language: str) -> bool:
        accepted = False
        try:
            store = self._book_glossary_store_for_state()
            if store is None:
                accepted = self._current_book_context() is None and self._acquire_book_write_lease(
                    "翻译"
                )
                return accepted
            book = store.load()
            if book is None or store is None:
                self.update_status("本书术语状态不可读，翻译未启动。")
                return False
            if book.consistency.enabled:
                self._ensure_term_storage_writable()
            if not self._acquire_book_write_lease("翻译"):
                return False
            if book.consistency.enabled:
                run_id = getattr(self, "_prepared_term_open_run", "") or self._begin_term_open_run(
                    language, f"{controller_run}:{self._document.version}"
                )
                if not run_id:
                    return False
                mapping = getattr(self, "_term_controller_runs", {})
                mapping[controller_run] = run_id
                self._term_controller_runs = mapping
                self._set_term_ui_state("translating")
            accepted = True
            return True
        finally:
            if not accepted:
                # The controller sets is_translating before admission, but no
                # worker exists yet. Do not let that flag retain this lease.
                autosave = getattr(self, "_autosave", None)
                if getattr(autosave, "state", CLEAN) != SAVING:
                    self._release_book_write_lease()

    def _on_text_run_finished(self, controller_run: str, result, mode: str) -> None:
        self._term_repair_history = None
        run_id = getattr(self, "_term_controller_runs", {}).pop(controller_run, "")
        if run_id:
            self._set_term_ui_state("checking")
            finished = getattr(self, "_term_finished_runs", {})
            finished[run_id] = bool(
                result is not None and not result.is_cancelled and not result.is_failed
            )
            self._term_finished_runs = finished
            self.root.after(0, lambda: self._watch_term_open_run(run_id))
        self._release_book_write_if_idle()

    def _on_term_rows_committed(
        self, controller_run: str, indices: tuple[int, ...], generation: int
    ) -> None:
        run_id = getattr(self, "_term_controller_runs", {}).get(controller_run)
        if not run_id:
            return
        commits = getattr(self, "_term_committed_rows", {})
        previous = commits.get(run_id, (0, set()))
        commits[run_id] = (max(generation, previous[0]), previous[1] | set(indices))
        self._term_committed_rows = commits
        from dataclasses import replace

        from ..application.term_commit_worker import TermCommitBatch, record_term_commit

        store = self._book_glossary_store_for_state()
        if store is None:
            self._term_sync_paused = True
            return
        coordinator = getattr(self, "_book_save_coordinator", None)
        controller = self.translation_controller
        language = controller._result_target_language
        try:
            batch = TermCommitBatch(
                run_id=run_id,
                controller_run=controller_run,
                language=language,
                rows=tuple(replace(self._document.row(index)) for index in indices),
                mode=getattr(controller, "_current_mode", "") or "",
                rules_json=getattr(controller, "_committing_rules_json", ""),
                rule_objects=tuple(getattr(controller, "_committing_rule_objects", ())),
            )
            worker = getattr(coordinator, "term_commit_worker", None)
            if worker is not None:
                global_rules = tuple(self.config_manager.get_glossary_rules(language))
                self._ensure_global_glossary_readable()
                book_id = MainWindow._current_series_book_id(self)
                series_rules = (
                    MainWindow._series_rules_for_book(self, book_id, language) if book_id else ()
                )
                submitted = worker.submit(batch, (*global_rules, *series_rules))
                if (
                    batch.mode == "term_recheck"
                    and getattr(controller, "_committing_event", None) is not None
                    and getattr(controller, "_event_pump", None) is not None
                    and submitted is not None
                ):
                    # The worker owns the book lock while recording this batch.
                    # Let Tk process input instead of waiting on that lock in
                    # the next batch's rule check.
                    controller._event_pump.defer(submitted.done)
            else:
                # Standalone adapters without a book lifecycle remain synchronous.
                record_term_commit(
                    batch,
                    store,
                    coordinator.runtime if coordinator else None,
                    self._effective_glossary_rules(language),
                )
        except Exception as exc:
            # The pre-request open run remains a durable recovery root.
            self._term_sync_paused = True
            self.update_status(f"正文已提交，术语同步记录失败；已暂停增强工作：{exc}")
            controller.stop_translation()

    def _watch_term_open_run(self, run_id: str, attempts: int = 0) -> None:
        if not run_id:
            return
        if run_id in getattr(self, "_term_run_followups", set()):
            return
        binding = getattr(self, "_term_run_bindings", {}).get(run_id)
        if (
            binding is None
            or binding[0] is not self._current_book_context()
            or binding[1] is not self._document
        ):
            return
        self._drain_term_commit_results()
        worker = getattr(getattr(self, "_book_save_coordinator", None), "term_commit_worker", None)
        if worker is not None and worker.has_pending(run_id):
            self.root.after(50, lambda: self._watch_term_open_run(run_id, attempts))
            return
        controller = getattr(self, "translation_controller", None)
        state = getattr(getattr(self, "_autosave", None), "state", CLEAN)
        saved = getattr(self, "_last_term_save", None)
        run_commit = getattr(self, "_term_committed_rows", {}).get(run_id)
        finished = getattr(self, "_term_finished_runs", {})
        if (
            not getattr(controller, "is_translating", False)
            and run_commit is None
            and run_id in finished
        ):
            self._finish_term_open_run(run_id, incomplete=True)
            self._resume_other_term_groups_after_cell_undo(run_id)
            self._term_run_bindings.pop(run_id, None)
            getattr(self, "_term_scoped_runs", {}).pop(run_id, None)
            getattr(self, "_term_legacy_runs", set()).discard(run_id)
            return
        committed = (
            run_commit is not None
            and state == CLEAN
            and saved is not None
            and saved[0] == binding[0].book_id
            and saved[1] is self._document
            and saved[2] == self._document.version
            and saved[2] >= run_commit[0]
        )
        if getattr(controller, "is_translating", False) or not committed:
            if attempts < 600:
                self.root.after(1000, lambda: self._watch_term_open_run(run_id, attempts + 1))
            return
        if run_id not in finished:
            # A save receipt alone does not prove final rule validation completed.
            return
        if not finished[run_id] or getattr(self, "_term_sync_paused", False):
            self._finish_term_open_run(run_id, incomplete=True)
            self._resume_other_term_groups_after_cell_undo(run_id)
            self._term_run_bindings.pop(run_id, None)
            getattr(self, "_term_scoped_runs", {}).pop(run_id, None)
            getattr(self, "_term_legacy_runs", set()).discard(run_id)
            return
        followups = getattr(self, "_term_run_followups", set())
        followups.add(run_id)
        self._term_run_followups = followups
        self._auto_term_document_version = self._document.version
        if run_id in getattr(self, "_term_legacy_runs", set()):
            getattr(self, "_term_scoped_runs", {}).pop(run_id, None)
            self._start_term_consistency_repair(auto=True, check_only=True)
            return
        scope_language = getattr(self, "_term_scoped_runs", {}).pop(run_id, None)
        if scope_language is not None:
            self._start_term_consistency_repair(
                auto=True, check_only=True, check_language=scope_language
            )
        else:
            self._start_term_consistency_repair(auto=True, allow_auto_paid=True)

    def _resume_other_term_groups_after_cell_undo(self, run_id):
        interrupted = getattr(self, "_term_cell_interrupted_runs", set())
        if run_id not in interrupted:
            return
        interrupted.discard(run_id)
        if getattr(self, "_term_sync_paused", False):
            return
        if run_id in getattr(self, "_term_legacy_runs", set()) or run_id in getattr(
            self, "_term_scoped_runs", {}
        ):
            self._start_term_consistency_repair(auto=True, check_only=True)
        else:
            # This enhanced run already had a full-scope grant. Its paused group
            # is filtered at the action boundary; other groups retain that grant.
            self._start_term_consistency_repair(auto=True, allow_auto_paid=True)

    def _run_term_plan_task(self, task, ready, *, discard=None):
        """Run frozen work off Tk. Only the original plan may continue on Tk."""
        context, document = self._current_book_context(), self._document
        version, token = document.version, self._term_plan_token
        language = self.config_manager.get_app_config().get("target_language")
        mailbox = queue.SimpleQueue()
        self._term_plan_busy = True

        def work():
            try:
                mailbox.put(task())
            except Exception as exc:
                mailbox.put(exc)

        def poll():
            try:
                result = mailbox.get_nowait()
            except queue.Empty:
                self.root.after(15, poll)
                return
            owns_plan = self._term_plan_token is token
            if owns_plan:
                self._term_plan_busy = False
            if (
                not owns_plan
                or getattr(self, "_closed", False)
                or context is not self._current_book_context()
                or document is not self._document
                or version != document.version
                or getattr(self.translation_controller, "is_translating", False)
                or self.config_manager.get_app_config().get("target_language") != language
            ):
                if discard is not None and not isinstance(result, Exception):
                    threading.Thread(target=discard, daemon=True).start()
                if (
                    owns_plan
                    and context is self._current_book_context()
                    and not getattr(self, "_closed", False)
                    and not getattr(self.translation_controller, "is_translating", False)
                ):
                    self.update_status("检查期间正文或语言已变化，旧计划已丢弃，请重新检查。")
                return
            if isinstance(result, Exception):
                self.update_status(f"术语检查未完成，已停止自动补修：{result}")
                self._set_term_ui_state("partial")
                return
            ready(result)

        self._term_plan_worker = threading.Thread(target=work, name="term-plan", daemon=True)
        self._term_plan_worker.start()
        self.root.after(15, poll)

    def _record_term_check(
        self, document, plan, *, applied: int, keep_full_check=False, legacy=False, on_recorded=None
    ) -> bool:
        """把本次完整复检的签名/统计写回本书状态（S2-4/S2-5）。

        只有整本行都参与过计划才算一次完整复检；“已完成全文术语同步”仍以
        计划分类为准。旧菜单只覆盖本书规则，不具备增强完成记录的权限，
        不改待办、运行、全文检查标记、签名或持久检查缓存。
        """
        if legacy:
            return False
        store = self._book_glossary_store_for_state()
        if store is None:
            return False
        from dataclasses import replace as _replace

        from ..application.book_state_mutation import BookStateMutation

        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        summary = dict(plan.summary)
        summary["applied"] = applied
        has_usable_rules = getattr(plan, "has_usable_rules", True)
        saved = getattr(self, "_last_term_save", None)
        context = self._current_book_context()
        can_finish = bool(
            plan.history_complete
            and plan.summary.get("rows_checked", 0) == self._document.row_count
            and not applied
            and saved is not None
            and context is not None
            and bool(plan.signature)
            and getattr(plan, "book_id", context.book_id) == context.book_id
            and saved[0] == context.book_id
            and saved[1] is self._document
            and saved[2] == self._document.version
            and getattr(getattr(self, "_autosave", None), "state", CLEAN) == CLEAN
            and not getattr(self.translation_controller, "is_translating", False)
        )
        completed_runs = (
            {
                run_id
                for run_id, run in document.consistency.open_runs.items()
                if run.language == plan.language
                and (
                    run_id not in getattr(self, "_term_run_bindings", {})
                    or run_id in getattr(self, "_term_finished_runs", {})
                )
            }
            if can_finish
            else set()
        )

        def record(doc):
            state = doc.consistency
            runs = {key: run for key, run in state.open_runs.items() if key not in completed_runs}
            pending = {
                key: change
                for key, change in state.pending_sync_changes.items()
                if not (can_finish and plan.is_fully_synced and change.language == plan.language)
            }
            requires_full_check = (
                keep_full_check
                or not can_finish
                or not plan.is_fully_synced
                or bool(runs)
                or bool(pending)
                or any(
                    change.language != plan.language
                    for change in _book_pending_changes(doc, context).values()
                )
            )
            pause_reason = state.pause_reason
            if not requires_full_check:
                pause_reason = sync_pause_reason(pause_reason, "")
            elif not has_usable_rules and state.enabled:
                pause_reason = sync_pause_reason(pause_reason, "已启用，暂无可用规则")
            elif can_finish and not plan.is_fully_synced:
                pause_reason = sync_pause_reason(pause_reason, "术语复检部分完成，仍有待处理项")
            return _replace(
                doc,
                consistency=_replace(
                    state,
                    last_checked_signature=plan.signature
                    if plan.history_complete
                    else state.last_checked_signature,
                    last_check_summary=summary,
                    requires_full_check=requires_full_check,
                    open_runs=runs,
                    pending_sync_changes=pending,
                    pause_reason=pause_reason,
                ),
            )

        binding = getattr(self, "_term_check_cache_binding", None)
        cacheable = (
            runtime is not None
            and binding is not None
            and binding[:2] == (self._document, self._document.version)
            and plan.history_complete
            and not applied
            and summary.get("rows_checked", 0) == self._document.row_count
        )
        # Freeze UI-owned inputs before the worker starts. A spill may be
        # compacted by commit, so only project the post-check key without a spill.
        cache_key = ""
        if (
            cacheable
            and binding is not None
            and on_recorded is not None
            and not document.consistency.pending_overflow_ref
        ):
            try:
                cache_key, _ = self._term_completed_check_key(
                    record(document), plan.language, legacy=binding[2]
                )
            except Exception:
                logger.warning("无法生成检查缓存键，将只记录检查结果", exc_info=True)

        def publish():
            result = BookStateMutation(store, runtime).commit(
                record,
                expected_revision=document.revision,
                complete_pending_language=plan.language
                if can_finish and plan.is_fully_synced
                else None,
            )
            key = cache_key
            if cacheable and binding is not None and on_recorded is None:
                key, _ = self._term_completed_check_key(
                    result.document, plan.language, legacy=binding[2]
                )
            if key:
                ref = f"check:{key}"
                if result.document.consistency.review_index_ref != ref:
                    try:
                        result = BookStateMutation(store, runtime).commit(
                            lambda doc: _replace(
                                doc, consistency=_replace(doc.consistency, review_index_ref=ref)
                            ),
                            expected_revision=result.document.revision,
                        )
                    except Exception:
                        logger.warning("完成检查索引未发布，可免费重新检查", exc_info=True)

            if on_recorded is not None:
                # Refresh the validated parse before handing control back to Tk.
                latest = store.load()
                if latest != result.document:
                    raise RuntimeError("术语状态已变化，请重新检查")
            return result, key

        def finish(outcome):
            result, key = outcome
            if key and runtime is not None:
                from ..application.term_check_cache import save_check

                cache_runtime = runtime
                self._term_completed_plan_cache = (
                    self._document,
                    self._document.version,
                    key,
                    plan,
                )

                def persist_cache():
                    try:
                        # A missing cache is a miss until all pages publish atomically.
                        # Keep optional background work from changing the canonical
                        # revision while a subsequent UI operation is committing.
                        # §8.3：仍被书籍状态引用的旧结果不得被数量裁剪删除。
                        save_check(
                            cache_runtime,
                            key,
                            plan,
                            keep_refs=(
                                f"check:{key}",
                                document.consistency.review_index_ref,
                            ),
                        )
                    except Exception:
                        logger.warning("完成检查缓存未发布，可免费重新检查", exc_info=True)

                self._term_cache_worker = threading.Thread(target=persist_cache, daemon=True)
                self._term_cache_worker.start()
            self._remember_term_state(result.document.consistency)
            if document.consistency.enabled and not has_usable_rules:
                self._set_term_ui_state("no_rules")
            else:
                self._set_term_ui_state(
                    "synced" if can_finish and plan.is_fully_synced else "partial"
                )
            for run_id in completed_runs:
                getattr(self, "_term_run_bindings", {}).pop(run_id, None)
                getattr(self, "_term_finished_runs", {}).pop(run_id, None)
                getattr(self, "_term_legacy_runs", set()).discard(run_id)
                getattr(self, "_term_run_followups", set()).discard(run_id)
            return (
                can_finish
                and plan.is_fully_synced
                and not result.document.consistency.has_unfinished_sync
            )

        if on_recorded is not None:

            def ready(outcome):
                result, _ = outcome
                if store.load() != result.document:
                    self.update_status("检查期间术语状态已变化，请重新检查。")
                    return
                on_recorded(finish(outcome))

            self._run_term_plan_task(publish, ready)
            return False
        try:
            return finish(publish())
        except Exception as exc:  # noqa: BLE001 - 记录失败不影响已完成的修补
            logger.warning("记录术语复检结果失败: %s", exc)
            return False

    def _book_scan_context(self):
        """Capture scan inputs, chapters and known translation languages.

        空会话返回空列表，扫描按钮据此禁用；指纹按当前原文内容计算，
        候选文件据此判断过期（§4）。
        """
        source_lines = list(self._document.source_lines())
        translated_lines = list(self._document.target_lines())
        fingerprint = ""
        if source_lines:
            from ..infrastructure.project_repository import compute_text_fingerprint

            fingerprint = compute_text_fingerprint("\n".join(source_lines))
        from ..application.candidate_scan_context import CandidateScanContext

        session = getattr(getattr(self, "file_importer", None), "session", None)
        chapter_ids = tuple(getattr(session, "line_chapter_ids", ()))
        if len(chapter_ids) != len(source_lines):
            chapter_ids = ()
        return CandidateScanContext(
            tuple(source_lines),
            tuple(translated_lines),
            fingerprint,
            chapter_ids,
            tuple(self._document.row(index).target_language for index in range(len(source_lines))),
        )

    @staticmethod
    def _auxiliary_completion(complete, frozen, prompt, system_prompt):
        from dataclasses import replace
        from inspect import signature

        from ..application.usage_ledger import AccountingBlocked, new_logical_request_id

        kwargs = {"system_prompt": system_prompt, "temperature": 0.2}
        try:
            supported = "usage_context" in signature(complete).parameters
        except (TypeError, ValueError):
            supported = False
        if supported:
            kwargs["usage_context"] = replace(
                frozen, logical_request_id=new_logical_request_id(frozen.feature)
            )
        elif frozen.budget_mode == "strict":
            raise AccountingBlocked(
                "ledger_unavailable", "当前服务无法执行严格预算控制，未发送请求。"
            )
        return complete(prompt, **kwargs)

    def _candidate_ai_request_fn(self):
        """Return a (prompt -> text) callable, or ``None`` when unavailable.

        §7：候选分析复用引擎的传输实现，但使用独立客户端与取消标记；
        不写翻译缓存、不带行号协议，不改变正文任务的停止状态。
        """
        try:
            engine = self.translator.get()
            api = getattr(engine, "api", None)
            if api is None or not self.config_manager.is_api_configured():
                return None
            complete = getattr(api, "complete_auxiliary", None)
            if not callable(complete):
                return None

            from ..application.candidate_ai_analysis import build_analysis_system_prompt

            language = str(self.config_manager.get_app_config().get("target_language", "中文"))
            system_prompt = build_analysis_system_prompt(language)
            run_id = f"candidate:{uuid.uuid4().hex[:12]}"

            frozen = MainWindow._usage_accounting_context(self, "candidate_analysis", run_id)

            def request(prompt: str):
                return MainWindow._auxiliary_completion(complete, frozen, prompt, system_prompt)

            return request
        except Exception as exc:  # noqa: BLE001
            logger.warning("候选分析请求函数构建失败: %s", exc)
            return None

    def _automatic_glossary_request_fn(self):
        """Use the configured model with the captured glossary language protocol."""
        if not self.config_manager.is_api_configured():
            return None
        engine = self.translator.get()
        if getattr(engine, "api", None) is None:
            # 自动术语识别可能在首次翻译之前运行，引擎尚未构建客户端。
            engine.ensure_api()
        complete = getattr(getattr(engine, "api", None), "complete_auxiliary", None)
        if not callable(complete):
            return None

        frozen = MainWindow._usage_accounting_context(
            self, "auto_glossary", f"glossary:{uuid.uuid4().hex[:12]}"
        )

        def request(prompt: str, system_prompt: str):
            return MainWindow._auxiliary_completion(complete, frozen, prompt, system_prompt)

        return request

    def _automatic_term_flow(self):
        flow = getattr(self, "_automatic_flow", None)
        if flow is None:
            from .automatic_glossary_flow import AutomaticGlossaryFlow

            flow = self._automatic_flow = AutomaticGlossaryFlow(self)
        return flow

    def _ensure_global_glossary_readable(self) -> None:
        error = getattr(getattr(self, "config_manager", None), "glossary_load_error", "")
        if error:
            raise RuntimeError(
                f"全局术语表载入失败，已暂停术语同步并保留原观察基线：{error}。"
                "请在术语窗口修复文件后重新导入，或恢复有效备份后重试。"
            )

    def _current_inherited_rules(self, language: str) -> tuple[GlossaryRule, ...]:
        rules = self.config_manager.get_glossary_rules(language)
        self._ensure_global_glossary_readable()
        book_id = MainWindow._current_series_book_id(self)
        series_rules = MainWindow._series_rules_for_book(self, book_id, language)
        if not series_rules:
            return rules
        from ..domain.series import resolve_series_effective_rules

        return resolve_series_effective_rules(rules, series_rules, (), language)

    def _series_books_dir(self):
        storage_paths = getattr(self, "storage_paths", None)
        books_dir = getattr(storage_paths, "books_dir", None)
        if books_dir is not None:
            return Path(str(books_dir))
        app_paths = getattr(self, "app_paths", None)
        data_dir = getattr(app_paths, "data_dir", None)
        if data_dir is not None:
            return Path(str(data_dir)) / "books"
        return None

    def _current_series_book_id(self) -> str:
        context_getter = getattr(self, "_current_book_context", None)
        context = context_getter() if callable(context_getter) else None
        book_id = str(getattr(context, "book_id", "") or "")
        if not book_id:
            session = getattr(getattr(self, "file_importer", None), "session", None)
            book_id = str(getattr(session, "book_id", "") or "")
        return book_id

    def _series_rules_for_book(self, book_id: str, language: str) -> tuple[GlossaryRule, ...]:
        books_dir = MainWindow._series_books_dir(self)
        if books_dir is None or not book_id:
            return ()
        from ..application.series_service import load_series_rules_for_book

        try:
            rules = load_series_rules_for_book(books_dir, book_id, language)
            self._series_rule_error = ""
            return rules
        except Exception as exc:  # noqa: BLE001 - keep local translation usable, mark unavailable
            self._series_rule_error = str(exc)
            logger.warning("读取系列规则失败: %s", exc)
            raise

    def _effective_glossary_rules(self, language: str | None = None) -> tuple[GlossaryRule, ...]:
        """Global + series + book three-layer rules resolved deterministically (S2)."""
        language = language or str(self.config_manager.get_app_config().get("target_language", ""))
        global_rules = self.config_manager.get_glossary_rules(language)
        self._ensure_global_glossary_readable()
        store = self._current_book_glossary_store()
        book_rules: tuple[GlossaryRule, ...] = ()
        book_id = MainWindow._current_series_book_id(self)
        if store is not None:
            document = store.load()
            error = getattr(store, "corrupt_error", "") or getattr(store, "unsupported_error", "")
            if isinstance(error, str) and error:
                raise ValueError(error)
            if document is not None:
                book_rules = document.confirmed_rules()
                book_id = book_id or str(getattr(document, "book_id", "") or "")
        series_rules = MainWindow._series_rules_for_book(self, book_id, language)
        if not series_rules and store is None:
            return global_rules
        from ..domain.series import resolve_series_effective_rules

        return resolve_series_effective_rules(global_rules, series_rules, book_rules, language)

    def run_book_term_recheck(self):
        """Legacy explicit recheck remains available while enhanced mode is off."""
        self._start_term_consistency_repair(auto=False, legacy=True)

    def _term_capacity_state(self) -> tuple[str, int]:
        """书内存储体积与三级容量级别（§9.4）。"""
        from ..domain.book_consistency import (
            CAPACITY_LEVEL_CONSERVATIVE,
            CAPACITY_LEVEL_OK,
            classify_capacity,
        )

        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        if runtime is None:
            return CAPACITY_LEVEL_OK, 0
        try:
            total = runtime.capacity_bytes()
        except Exception as exc:  # noqa: BLE001 - 读不到体积不阻断免费工作
            logger.warning("读取本书存储体积失败: %s", exc)
            return CAPACITY_LEVEL_CONSERVATIVE, 0
        return classify_capacity(total), total

    def _ensure_term_storage_writable(self) -> None:
        if getattr(self, "_metadata_annotation_active", False):
            raise RuntimeError("语言标注正在写入，请先停止剩余标注")
        error = getattr(self, "_term_storage_error", "")
        coordinator = getattr(self, "_book_save_coordinator", None)
        if error or getattr(coordinator, "maintenance_error", ""):
            raise RuntimeError(error or getattr(coordinator, "maintenance_error", ""))
        runtime = getattr(coordinator, "runtime", None)
        if runtime is not None:
            runtime.ensure_enhancement_writable(16384)

    def _allow_paid_term_work(self, operation: str, *, legacy: bool = False) -> bool:
        """付费术语工作前的容量准入：保守级降为免费复检，拒绝级直接阻止。"""
        from ..domain.book_consistency import (
            CAPACITY_LEVEL_CONSERVATIVE,
            CAPACITY_LEVEL_REJECT,
            CAPACITY_LEVEL_WARNING,
        )

        if not legacy and not self._term_action_allowed():
            return False
        level, total = self._term_capacity_state()
        size_mib = total / (1024 * 1024) if total else 0
        if level == CAPACITY_LEVEL_REJECT:
            self._set_term_pause_reason(
                f"{_CAPACITY_PAUSE_PREFIX}已达 {size_mib:.0f} MiB，阻止新的付费请求。"
            )
            messagebox.showwarning(
                operation,
                f"本书术语数据已达 {size_mib:.0f} MiB（拒绝级 512 MiB）。\n"
                "已阻止新的付费请求；请先清理历史或导出旧版兼容副本。",
                parent=self.root,
            )
            return False
        if level == CAPACITY_LEVEL_CONSERVATIVE:
            self._set_term_pause_reason(
                f"{_CAPACITY_PAUSE_PREFIX}约 {size_mib:.0f} MiB，暂停付费重译，仅免费复检。"
            )
            self.update_status(
                f"本书术语数据约 {size_mib:.0f} MiB（保守级 384 MiB）："
                "已暂停付费重译，仅执行免费本地复检与待办登记。"
            )
            return False
        if level == CAPACITY_LEVEL_WARNING:
            self.update_status(
                f"本书术语数据约 {size_mib:.0f} MiB（预警 256 MiB）：建议导出兼容副本并清理历史。"
            )
        store = self._book_glossary_store_for_state()
        document = store.load() if store else None
        if store is not None and document is None:
            self.update_status("本书状态无法核验，未放行付费补修。")
            return False
        if document is not None and document.consistency.capacity_paused:
            self.update_status("容量暂停仍有效：请降到256 MiB以下，免费复检后显式继续补修。")
            return False
        return True

    def _resume_term_capacity_pause(self) -> bool:
        """Only the explicit paid-repair confirmation may release a capacity pause."""
        from dataclasses import replace

        from ..application.book_state_mutation import BookStateMutation
        from ..domain.book_consistency import CAPACITY_LEVEL_OK

        store = self._book_glossary_store_for_state()
        document = store.load() if store else None
        if store is not None and document is None:
            return False
        if store is None or document is None or not document.consistency.capacity_paused:
            return True
        level, _ = self._term_capacity_state()
        if level != CAPACITY_LEVEL_OK:
            self.update_status("容量暂停未解除：须降到256 MiB以下才能继续付费补修。")
            return False
        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = getattr(coordinator, "runtime", None)
        try:
            self._ensure_term_storage_writable()
            if runtime is None:
                raise RuntimeError("运行库不可用，无法校验容量恢复")
            runtime.validate_recovery_references()
            result = BookStateMutation(store, runtime).commit(
                lambda doc: replace(
                    doc,
                    consistency=replace(
                        doc.consistency,
                        capacity_paused=False,
                        pause_reason="\n".join(
                            line
                            for line in doc.consistency.pause_reason.splitlines()
                            if not line.startswith(_CAPACITY_PAUSE_PREFIX)
                        ),
                    ),
                ),
                expected_revision=document.revision,
            )
            self._remember_term_state(result.document.consistency)
        except Exception as exc:
            self.update_status(f"容量恢复校验或保存失败，继续保留付费暂停：{exc}")
            return False
        return True

    def _set_term_pause_reason(self, reason: str) -> None:
        """持久化容量暂停原因；空串表示清除（仅清理本模块写入的原因）。"""
        store = self._book_glossary_store_for_state()
        if store is None:
            return
        document = store.load()
        if document is None:
            return
        from dataclasses import replace as _replace

        from ..application.book_state_mutation import BookStateMutation

        def update_pause(doc):
            state = doc.consistency
            retained = [
                line
                for line in state.pause_reason.splitlines()
                if not line.startswith(_CAPACITY_PAUSE_PREFIX)
            ]
            updated = _replace(
                state,
                pause_reason="\n".join(([reason] if reason else []) + retained),
                capacity_paused=state.capacity_paused or reason.startswith(_CAPACITY_PAUSE_PREFIX),
            )
            return doc.with_consistency(updated) if updated != state else doc

        coordinator = getattr(self, "_book_save_coordinator", None)
        runtime = coordinator.runtime if coordinator is not None else None
        try:
            result = BookStateMutation(store, runtime).commit(update_pause)
            self._remember_term_state(result.document.consistency)
            self._set_term_ui_state("partial")
        except Exception as exc:  # noqa: BLE001 - 记录失败不阻断容量判断
            logger.warning("记录容量暂停原因失败: %s", exc)

    def _run_book_tool_action(self, action: str) -> None:
        """词表窗口“本书操作…”统一入口（S1-8）：复用主窗口用例，不建第二套。"""
        handlers = {
            "inherited_repair": self.preview_inherited_rule_repair,
            "restore_backup": self.restore_book_backup,
            "import_external": self.import_external_book_changes,
            "export_legacy": self.export_legacy_compatible_copy,
        }
        handler = handlers.get(action)
        if handler is None:
            return
        handler()

    def open_auto_glossary(self):
        """Open one automatic-glossary window with editable rules and settings."""
        existing = getattr(self, "_auto_glossary", None)
        if existing is not None and existing.window.winfo_exists():
            existing.window.lift()
            existing.window.focus_set()
            return
        self.open_glossary(automatic=True)

    def _clear_term_settings_controls(self, event):
        glossary = getattr(self, "_auto_glossary", None)
        if glossary is None or event.widget is not glossary.window:
            return
        self._auto_glossary = None
        for name in (
            "term_sync_panel",
            "term_details_toggle",
            "manual_patch_permission_btn",
            "term_status_label",
            "term_availability_label",
            "term_cost_label",
            "term_pending_btn",
            "term_retry_btn",
            "term_history_btn",
            "term_stop_btn",
            "term_action_row",
        ):
            setattr(self, name, None)
        button = getattr(self, "auto_glossary_btn", None)
        if button is not None and not getattr(self, "_closed", False):
            button.after_idle(button.focus_force)

    def open_glossary(self, *, automatic=False):
        from .glossary_window import GlossaryWindow

        # 实体术语方案 §11：第三位置参数为本书作用域存储（None = 仅全局）。
        # getattr 回退兼容最小构造的测试替身。
        store_getter = getattr(self, "_current_book_glossary_store", None)
        book_store: Any = store_getter() if callable(store_getter) else None
        context_provider = getattr(self, "_book_scan_context", None)
        options = {"settings_builder": self._create_term_settings_panel} if automatic else {}
        glossary = GlossaryWindow(
            self.root,
            self.config_manager,
            book_store,
            context_provider if callable(context_provider) else None,
            **options,
        )
        if automatic:
            self._auto_glossary = glossary
            glossary.window.bind("<Destroy>", self._clear_term_settings_controls, add="+")
        # AI 候选分析（§7/§13）：默认关闭；勾选后才经 provider 拿到模型请求函数。
        # getattr 回退兼容最小构造的测试替身。
        ai_provider = getattr(self, "_candidate_ai_request_fn", None)
        if callable(ai_provider):
            glossary.ai_request_provider = ai_provider  # type: ignore[assignment]
        # S1-8/S3-4：词表窗口的本书操作与主窗口工具菜单复用同一批用例。
        book_tool = getattr(self, "_run_book_tool_action", None)
        if callable(book_tool):
            glossary.book_tools_provider = cast(Callable[[str], None], book_tool)

        # S3-3：候选采用复用主窗口的单写运行库，避免第二个写连接。
        def _runtime_provider():
            coordinator = getattr(self, "_book_save_coordinator", None)
            return getattr(coordinator, "runtime", None)

        from ..application.feature_availability import get_default_feature_availability

        glossary.feature_availability = getattr(
            self, "feature_availability", get_default_feature_availability()
        )
        glossary.book_runtime_provider = _runtime_provider
        glossary.book_write_guard = lambda: MainWindow._ensure_term_storage_writable(self)
        glossary.book_rule_rows_provider = getattr(self, "_term_rule_rows", None)
        glossary.book_rules_changed = getattr(self, "_on_book_rules_changed", None)
        if automatic:
            glossary.automatic_request_provider = self._automatic_glossary_request_fn
            flow = self._automatic_term_flow()
            glossary.automatic_start = lambda: flow.start(force=True)
            glossary.automatic_stop = self.stop_term_sync
            glossary.automatic_maybe_start = lambda: (
                flow.refresh_details() if flow.ready() else flow.start()
            )
            flow.refresh_details()
            glossary.window.after_idle(glossary.maybe_generate_automatic_terms)

        def refresh_language_notice(event):
            if event.widget is glossary.window and not self._closed:
                self._apply_api_status(self._api_configured)

        glossary.window.bind("<Destroy>", refresh_language_notice, add="+")

    def open_concurrent(self):
        from ..core.concurrent_manager import ConcurrentTranslationManager
        from .concurrent_window import ConcurrentWindow

        # R2-BUG-013：只允许一个队列窗口，避免旧窗口管理器泄漏
        cw = getattr(self, "_concurrent_window", None)
        if cw is not None and not cw._closed:
            try:
                if cw.win.winfo_exists():
                    cw.win.lift()
                    cw.win.focus_force()
                    return
            except Exception:
                pass

        # P1-3：manager 归应用生命周期所有，窗口只订阅快照。
        # 首次打开时懒创建，后续打开复用同一 manager，任务在窗口关闭后继续运行。
        if getattr(self, "_queue_manager", None) is None:
            self._queue_manager = ConcurrentTranslationManager(
                self.config_manager,
                app_paths=self.app_paths,
                limiter_registry=self._provider_limiter_registry,
                # getattr 防御：兼容 __new__ 绕过 __init__ 的测试路径
                storage_paths=getattr(self, "storage_paths", None),
            )
        self._concurrent_window = ConcurrentWindow(
            self.root,
            self.config_manager,
            app_paths=self.app_paths,
            manager=self._queue_manager,
        )
        self._schedule_queue_background_status()

    def _schedule_queue_background_status(self) -> None:
        """Keep background queue work visible after its dedicated window closes."""
        if getattr(self, "_closed", False):
            return
        manager = getattr(self, "_queue_manager", None)
        label = getattr(self, "task_summary_label", None)
        if manager is not None and label is not None:
            try:
                snapshot = manager.get_snapshot()
                if snapshot is not None:
                    active = sum(
                        task.state.value
                        in {
                            "pending",
                            "preparing",
                            "ready",
                            "running",
                            "pause_requested",
                            "finalizing",
                        }
                        for task in snapshot.tasks
                    )
                    if active:
                        completed = sum(task.state.value == "completed" for task in snapshot.tasks)
                        label.config(text=f"后台队列 {active} 个进行中 · 已完成 {completed}")
                    elif not snapshot.tasks:
                        label.config(text="")
            except Exception as exc:
                logger.debug("读取后台队列状态失败: %s", exc)
        if hasattr(self.root, "after"):
            self._queue_status_after_id = self.root.after(
                500, self._schedule_queue_background_status
            )

    def open_support_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("支持作者")
        win.transient(self.root)
        win.resizable(False, False)
        container = ttk.Frame(win, padding=10)
        container.pack(fill=tk.BOTH, expand=True)
        email_frame = ttk.Frame(container)
        email_frame.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(email_frame, text="作者邮箱：", font=("微软雅黑", 10, "bold")).pack(side=tk.LEFT)
        ttk.Label(email_frame, text="996043050@qq.com", font=("微软雅黑", 10)).pack(
            side=tk.LEFT, padx=(5, 10)
        )

        def copy_email():
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append("996043050@qq.com")
                messagebox.showinfo("复制成功", "邮箱已复制到剪贴板")
            except Exception:
                messagebox.showwarning("提示", "复制失败，请手动复制")

        ttk.Button(email_frame, text="复制邮箱", command=copy_email).pack(side=tk.LEFT)
        ttk.Frame(container).pack(pady=(8, 0))
        ttk.Button(container, text="关闭", command=win.destroy).pack()

    # ── P1-UX-2：TXT 队列跨重启恢复 ────────────────────

    def _show_fingerprint_mismatch_dialog(self, info: dict) -> str:
        """P1-UX-2：源文件指纹变化时让用户选择恢复策略。

        回调在 ``ConcurrentTranslationManager.add_task`` 路径同步调用
        （Tk 主线程），可安全弹出对话框。

        Args:
            info: 包含 file_path / old_fingerprint / new_fingerprint /
                old_total_lines / new_total_lines 的字典。

        Returns:
            ``"new"`` / ``"map"`` / ``"discard"`` 之一。
        """
        from pathlib import Path
        from tkinter import messagebox as _msgbox

        file_name = Path(str(info.get("file_path", ""))).name
        old_lines = info.get("old_total_lines", "?")
        new_lines = info.get("new_total_lines", "?")
        message = (
            f"文件 {file_name} 的内容已变化：\n\n"
            f"- 旧版本行数：{old_lines}\n"
            f"- 新版本行数：{new_lines}\n\n"
            "选择恢复策略：\n"
            "- 是：尝试映射旧进度（行数相同时复用译文，行数不同会退化为新建）\n"
            "- 否：新建任务（不恢复任何旧进度）\n"
            "- 取消：放弃旧进度并删除旧项目文件"
        )
        choice = _msgbox.askyesnocancel(
            "源文件已变化",
            message,
            icon=_msgbox.WARNING,
            parent=self.root,
        )
        if choice is None:
            return "discard"
        if choice:
            return "map"
        return "new"

    # ── 状态更新 ──────────────────────────────────────

    def _on_settings_updated(self, refresh_engine=True):
        MainWindow._on_quality_rules_changed(self)
        self._refresh_shared_translation_policy()
        if not refresh_engine:
            self.api_status_label.config(text="API: 正在检查")
            self.model_label.config(text="正在读取配置")
            self.setup_table_styles()
            self.refresh_action_state()
            self._start_api_status_load()
            return

        # P2-2：设置保存后同步刷新 named font，让“界面字号”全局生效，
        # 不再只更新 Treeview。
        self.setup_table_styles()
        configured = self.config_manager.is_api_configured()
        self._apply_api_status(configured)
        self.translator.call_if_initialized("refresh_api")
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None:
            flow.cancel(user=False)
            flow.start()

    def _start_api_status_load(self):
        def _load_status():
            try:
                result = self.config_manager.is_api_configured()
            except Exception as exc:
                logger.warning("后台读取 API 配置失败: %s", exc)
                result = False
            self._api_status_queue.put(result)

        self._api_status_thread = threading.Thread(
            target=_load_status,
            name="api-config-loader",
            daemon=True,
        )
        self._api_status_thread.start()
        self._api_status_after_id = self.root.after(25, self._poll_api_status)

    def _poll_api_status(self):
        self._api_status_after_id = None
        if self._closed:
            return
        try:
            configured = self._api_status_queue.get_nowait()
        except queue.Empty:
            self._api_status_after_id = self.root.after(25, self._poll_api_status)
            return
        self._apply_api_status(configured)

    def _apply_api_status(self, configured):
        self._api_configured = bool(configured)
        if self._api_configured:
            api_config = self.config_manager.get_api_config(load_secret=False)
            model_name = api_config.get("model_name", "未知模型")
            self.api_status_label.config(text=f"API: 已配置 ({model_name})")
            self.model_label.config(
                text=f"{self.config_manager.get_app_config().get('target_language', '中文')} / {model_name}"
            )
        else:
            self.api_status_label.config(text="API: 未配置")
            self.model_label.config(text="请配置 API")
        notice_getter = getattr(type(self.config_manager), "get_glossary_language_notice", None)
        if callable(notice_getter):
            notice = notice_getter(self.config_manager)
            if notice:
                self.model_label.config(text=f"{self.model_label.cget('text')}；{notice}")
        self.setup_table_styles()
        if hasattr(self, "translate_btn"):
            self.refresh_action_state()

        # 新手指导：自动展示仅在首次 API 状态返回后评估一次，
        # 避免在 Tk 主线程启动阶段同步读取系统密钥环。
        onboarding = getattr(self, "onboarding", None)
        if onboarding is not None:
            if not self._onboarding_auto_evaluated:
                self._onboarding_auto_evaluated = True
                has_recent = bool(self.config_manager.get_app_config().get("recent_files"))
                onboarding.maybe_start(
                    api_configured=self._api_configured,
                    has_recent_files=has_recent,
                )
            onboarding.notify("api_status_changed", configured=self._api_configured)

    def update_image_progress(self, text):
        self.image_progress_label.config(text=text)

    def _set_image_translation_busy(self, busy: bool) -> None:
        self._image_translation_busy = bool(busy)
        self.refresh_action_state()

    def update_status(self, message):
        self.status_label.config(text=message)

    def close(self, decision: str = "proceed"):
        """BUG-005：主窗口关闭时停止翻译、关闭所有引擎，释放 API 资源。

        P0-1：``decision`` 来自关闭守卫的 Save/Discard/Cancel/Proceed 选择。
        - ``"save"`` / ``"proceed"``：等待后台保存完成（flush 语义）。
        - ``"discard"``：放弃未保存的更改，不启动新保存；若已有 SAVING 在执行，
          仍等待其完成（无法安全取消磁盘写入），完成后置 CLEAN 而不调度新保存。
        - ``"cancel"``：理论上不会到达此方法（调用方已 return），保留参数
          仅用于完整性，按 ``"proceed"`` 处理。
        """
        self._closed = True
        self._reset_quality_state_for_document_change()
        flow = getattr(self, "_automatic_flow", None)
        if flow is not None:
            flow.cancel()
        retry_id = getattr(self, "_book_lease_retry_after_id", None)
        if retry_id is not None:
            try:
                self.root.after_cancel(retry_id)
            except Exception:
                pass
            self._book_lease_retry_after_id = None
        # Keep the book lease until background bookkeeping and saving have finished.
        if self._api_status_after_id is not None:
            try:
                self.root.after_cancel(self._api_status_after_id)
            except Exception:
                pass
            self._api_status_after_id = None
        if self._queue_status_after_id is not None:
            try:
                self.root.after_cancel(self._queue_status_after_id)
            except Exception:
                pass
            self._queue_status_after_id = None

        if self._table_load_after_id is not None:
            try:
                self.root.after_cancel(self._table_load_after_id)
            except Exception:
                pass
            self._table_load_after_id = None
            self._table_load_generation += 1

        # 新手指导：关闭面板并解除快捷键绑定，避免残留 after 回调
        onboarding = getattr(self, "onboarding", None)
        if onboarding is not None:
            try:
                onboarding.close()
            except Exception as e:
                logger.warning("关闭新手指导失败: %s", e)

        # 1. 停止主翻译引擎
        try:
            self.translator.call_if_initialized("stop")
        except Exception as e:
            logger.warning("停止翻译引擎失败: %s", e)

        # PERF：关闭翻译控制器的事件泵并使当前 run_id 失效，
        # 避免残留 after 回调和迟到事件污染（见 §6.6 步骤 8）。
        try:
            self.translation_controller.close()
        except Exception as e:
            logger.warning("关闭翻译控制器失败: %s", e)

        # 2. 关闭队列翻译管理器（如有）
        # P1-3：manager 归应用生命周期所有，应用退出时真正停止任务。
        # 先关闭队列窗口（销毁 UI），再关闭 manager（停止任务、释放资源）。
        # R2-BUG-013：窗口可能已通过 WM_DELETE_WINDOW 关闭，需检查 _closed 标志
        cw = getattr(self, "_concurrent_window", None)
        if cw is not None and not cw._closed:
            try:
                cw._on_close()
            except Exception as e:
                logger.warning("关闭队列窗口失败: %s", e)
        # P1-3：关闭应用级 manager（真正停止后台任务）
        queue_manager = getattr(self, "_queue_manager", None)
        if queue_manager is not None:
            try:
                queue_manager.close()
            except Exception as e:
                logger.warning("关闭队列翻译管理器失败: %s", e)
            finally:
                self._queue_manager = None

        # 3. 关闭主翻译引擎的 API 资源
        try:
            self.translator.call_if_initialized("close")
        except Exception as e:
            logger.warning("关闭翻译引擎API失败: %s", e)
        try:
            self._provider_limiter_registry.close_all()
        except Exception as e:
            logger.warning("关闭共享翻译限流器失败: %s", e)

        # 4. 关闭图片翻译 Provider（包括本地模型运行时）
        try:
            self.image_handler.close()
        except Exception as e:
            logger.warning("关闭图片翻译 Provider 失败: %s", e)

        # P1-1：关闭文件导入控制器的 UI 回调事件泵
        try:
            self.file_importer.close()
        except Exception as e:
            logger.warning("关闭文件导入 UI 事件泵失败: %s", e)

        # PERF §8：等待后台保存完成（generation 状态机 flush），避免关闭时丢失数据。
        # P0-1：根据用户在关闭守卫中的选择分支：
        # - discard：放弃未保存的更改，不启动新保存；仅等待已在途的 SAVING 完成。
        # - save/proceed：等待后台保存完成（包括按需启动新一轮保存）。
        if decision == "discard":
            try:
                ok = self._autosave.discard_pending(timeout=5.0)
            except Exception as e:
                logger.warning("放弃未保存更改失败: %s", e)
                ok = False
            if not ok:
                logger.error("放弃更改时仍有未完成的保存，可能残留写入")
                self.update_status("⚠ 仍有保存未完成，部分更改可能已写入")
        else:
            try:
                self.flush_pending_save(timeout=5.0)
            except Exception as e:
                logger.warning("等待后台保存完成失败: %s", e)
        try:
            self._autosave.close()
        except Exception as e:
            logger.warning("关闭自动保存协调器失败: %s", e)
        coordinator = getattr(self, "_book_save_coordinator", None)
        if coordinator is not None:
            try:
                coordinator.close()
            except Exception as e:  # noqa: BLE001
                logger.warning("关闭书籍运行库失败: %s", e)
            self._book_save_coordinator = None
        # 保存/关闭协调器结束后才让出写占用，避免收尾写入与队列并发。
        self._release_book_write_lease()
