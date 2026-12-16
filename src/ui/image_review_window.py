"""I3 image result review window (real Tk when a display is available)."""

from __future__ import annotations

import io
import tkinter as tk
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from ..application.image_workflow import ImagePreviewItem, ImageWorkflowService, load_image_mappings
from ..infrastructure.image_asset_store import load_image_bytes
from ..infrastructure.image_result_store import ImageResultStore
from ..infrastructure.mapping_repository import resolve_mapping_file
from ..utils.logger import get_logger
from .theme import COLORS
from .usage_window import image_estimate

logger = get_logger(__name__)

STATE_LABELS = {
    "pending": "待翻译",
    "adopted": "已采用",
    "ready": "可复用",
    "pending_recovery": "待恢复下载",
    "pending_download": "待恢复下载",
    "generation_failed": "生成失败",
    "detection_failed": "检测失败",
    "no_text": "无需翻译",
    "sent_unknown": "待核费用",
    "generating": "生成中",
    "corrupt": "损坏/需修复",
    "stale": "已失效",
    "original": "保留原图",
    "cancelled_before_send": "待处理",
}

FILTER_LABELS = {
    "全部": None,
    "待翻译": {"pending"},
    "可复用/已采用": {"ready", "adopted"},
    "失败": {"generation_failed", "detection_failed", "corrupt"},
    "待核/待恢复": {"pending_recovery", "pending_download", "sent_unknown"},
    "无需翻译": {"no_text"},
    "保留原图": {"original", "stale"},
}


def fit_size(original: tuple[int, int], box: tuple[int, int], mode: str = "fit") -> tuple[int, int]:
    """Scale dimensions without upscaling in fit mode; actual mode keeps 1:1."""
    width, height = max(1, int(original[0])), max(1, int(original[1]))
    if mode == "actual":
        return width, height
    max_width, max_height = max(1, int(box[0])), max(1, int(box[1]))
    scale = min(1.0, max_width / width, max_height / height)
    return max(1, int(width * scale)), max(1, int(height * scale))


class ImageReviewWindow:
    """Non-destructive preview; adopt/restore never calls a paid API."""

    def __init__(
        self,
        parent: Any,
        *,
        mapping_dir_provider: Callable[[], Path | str | None],
        target_language_provider: Callable[[], str],
        price_config: Any = None,
        retry_detection: Callable[[str], str] | None = None,
        retry_failed: Callable[[], str] | None = None,
        regenerate: Callable[[str], str] | None = None,
        on_closed: Callable[[], None] | None = None,
        service_factory: Callable[[Path], ImageWorkflowService] = ImageWorkflowService,
    ) -> None:
        self._parent = parent
        self._price_config = price_config
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="image-preview")
        self._preview_job = None
        self._preview_generation = 0
        self._preview_poll = None
        self._thumbnail_job = None
        self._thumbnail_timer = None
        self._thumbnails: OrderedDict[str, Any] = OrderedDict()
        self._mappings = {}
        self._export_states = {}

        self._mapping_dir_provider = mapping_dir_provider
        self._target_language_provider = target_language_provider
        self._retry_detection = retry_detection
        self._retry_failed = retry_failed
        self._regenerate = regenerate
        self._on_closed = on_closed
        self._service_factory = service_factory
        self._closed = False
        self._items: list[ImagePreviewItem] = []
        self._filtered: list[ImagePreviewItem] = []
        self._items_by_path: dict[str, ImagePreviewItem] = {}
        self._version_by_label: dict[str, str] = {}
        self._current_attempts: dict[str, Any] = {}
        self._original_photo: Any = None
        self._translated_photo: Any = None
        self._preview_bytes: dict[str, bytes | None] = {"original": None, "translated": None}
        self._scale_mode = "fit"
        self._refresh_after_id: str | None = None
        self.service: ImageWorkflowService | None = None
        self.mapping_dir: Path | None = None

        self.window = tk.Toplevel(parent)
        self.window.title("图片结果")
        self.window.geometry("1040x700")
        self.window.minsize(760, 540)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self._build_ui()
        self.refresh()
        self._thumbnail_timer = self.window.after(90, self._thumbnail_tick)

    def _build_ui(self) -> None:
        main = ttk.Frame(self.window, padding=10)
        main.pack(fill=tk.BOTH, expand=True)
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(2, weight=1)
        header = ttk.Frame(main)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        self.title_var = tk.StringVar(value="图片结果")
        ttk.Label(header, textvariable=self.title_var, font=("TkDefaultFont", 11, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Button(header, text="刷新", command=self.refresh).grid(row=0, column=1, padx=(6, 0))
        filters = ttk.Frame(main)
        filters.grid(row=1, column=0, sticky="ew", pady=(6, 4))
        ttk.Label(filters, text="筛选").pack(side=tk.LEFT)
        self.filter_var = tk.StringVar(value="全部")
        self.filter_combo = ttk.Combobox(
            filters,
            textvariable=self.filter_var,
            values=tuple(FILTER_LABELS),
            state="readonly",
            width=18,
        )
        self.filter_combo.pack(side=tk.LEFT, padx=(4, 12))
        self.filter_combo.bind("<<ComboboxSelected>>", lambda _event: self._render_items())
        self.status_var = tk.StringVar(value="")
        ttk.Label(filters, textvariable=self.status_var).pack(side=tk.LEFT)

        body = ttk.Panedwindow(main, orient=tk.HORIZONTAL)
        body.grid(row=2, column=0, sticky="nsew")
        left = ttk.Frame(body)
        right = ttk.Frame(body)
        body.add(left, weight=1)
        body.add(right, weight=2)
        left.grid_rowconfigure(0, weight=1)
        left.grid_columnconfigure(0, weight=1)
        columns = ("state", "reason", "path")
        self.table = ttk.Treeview(
            left, columns=columns, show="tree headings", selectmode="browse", height=12
        )
        self.table.column("#0", width=42, stretch=False)
        self.table.heading("#0", text="预览")
        for key, label, width, stretch in (
            ("state", "状态", 90, False),
            ("reason", "原因", 140, True),
            ("path", "图片路径", 240, True),
        ):
            self.table.heading(key, text=label)
            self.table.column(key, width=width, minwidth=60, stretch=stretch)
        self.table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(left, orient=tk.VERTICAL, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.grid(row=0, column=1, sticky="ns")
        self.table.bind("<<TreeviewSelect>>", self._on_select)

        # Right panel: original / translated comparison and actions.
        right.grid_columnconfigure(0, weight=1)
        right.grid_columnconfigure(1, weight=1)
        right.grid_rowconfigure(1, weight=1)
        images = ttk.Frame(right)
        images.grid(row=0, column=0, columnspan=2, sticky="ew")
        images.grid_columnconfigure(0, weight=1)
        images.grid_columnconfigure(1, weight=1)
        self.original_label = ttk.Label(images, text="原图", anchor="center")
        self.original_label.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        self.translated_label = ttk.Label(images, text="译图", anchor="center")
        self.translated_label.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        self.preview_frame = ttk.Frame(right)
        self.preview_frame.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(4, 4))
        self.preview_frame.grid_columnconfigure(0, weight=1)
        self.preview_frame.grid_columnconfigure(1, weight=1)
        self.preview_frame.grid_rowconfigure(0, weight=1)
        self.original_canvas = tk.Canvas(
            self.preview_frame, background=COLORS["surface"], highlightthickness=1
        )
        self.original_canvas.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        self.translated_canvas = tk.Canvas(
            self.preview_frame, background=COLORS["surface"], highlightthickness=1
        )
        self.translated_canvas.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        for canvas in (self.original_canvas, self.translated_canvas):
            canvas.configure(cursor="fleur")
            canvas.bind("<ButtonPress-1>", self._pan_start)
            canvas.bind("<B1-Motion>", self._pan)
        self.original_info_var = tk.StringVar(value="")
        self.translated_info_var = tk.StringVar(value="")
        ttk.Label(right, textvariable=self.original_info_var).grid(row=2, column=0, sticky="w")
        ttk.Label(right, textvariable=self.translated_info_var).grid(row=2, column=1, sticky="w")
        nav = ttk.Frame(right)
        nav.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.prev_btn = ttk.Button(nav, text="上一张", command=lambda: self._step(-1))
        self.prev_btn.pack(side=tk.LEFT)
        self.next_btn = ttk.Button(nav, text="下一张", command=lambda: self._step(1))
        self.next_btn.pack(side=tk.LEFT, padx=(4, 8))
        self.fit_btn = ttk.Button(nav, text="适应窗口", command=lambda: self._set_scale("fit"))
        self.fit_btn.pack(side=tk.LEFT)
        self.actual_btn = ttk.Button(
            nav, text="实际像素", command=lambda: self._set_scale("actual")
        )
        self.actual_btn.pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(nav, text="版本").pack(side=tk.LEFT)
        self.version_var = tk.StringVar(value="")
        self.version_combo = ttk.Combobox(
            nav, textvariable=self.version_var, values=(), state="readonly", width=22
        )
        self.version_combo.pack(side=tk.LEFT, padx=(4, 8))
        self.version_combo.bind("<<ComboboxSelected>>", lambda _event: self._on_version_change())
        self.adopt_btn = ttk.Button(nav, text="采用此版本", command=self._adopt_version)
        self.adopt_btn.pack(side=tk.RIGHT)
        self.restore_btn = ttk.Button(nav, text="恢复原图", command=self._restore_original)
        self.restore_btn.pack(side=tk.RIGHT, padx=(0, 6))
        actions = ttk.Frame(right)
        actions.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        if self._retry_detection is not None:
            self.retry_detection_btn = ttk.Button(
                actions, text="重试检测", command=self._retry_detection_selected
            )
            self.retry_detection_btn.pack(side=tk.LEFT, padx=(0, 6))
        if self._retry_failed is not None:
            self.retry_failed_btn = ttk.Button(
                actions, text="仅重试明确失败", command=self._retry_failed_items
            )
            self.retry_failed_btn.pack(side=tk.LEFT, padx=(0, 6))
        if self._regenerate is not None:
            self.regenerate_btn = ttk.Button(
                actions, text="重新生成本张", command=self._regenerate_selected
            )
            self.regenerate_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.notice_var = tk.StringVar(value="")
        ttk.Label(actions, textvariable=self.notice_var).pack(side=tk.LEFT, padx=(8, 0))

    # ── Data ─────────────────────────────────────────────────────
    def refresh(self) -> None:
        if self._closed:
            return
        self._cancel_preview()
        self._thumbnails.clear()
        self._mappings = {}
        self._export_states = {}
        raw_dir = self._mapping_dir_provider()
        if not raw_dir:
            self.mapping_dir = None
            self.service = None
            self._items = []
            self._filtered = []
            self._items_by_path = {}
            self._render_items()
            self.title_var.set("图片结果 · 尚未导入 EPUB")
            self.notice_var.set("请先导入含图片的 EPUB。")
            return
        mapping_path = Path(raw_dir)
        images_file = resolve_mapping_file(mapping_path, "images.json")
        if not images_file.exists():
            self.mapping_dir = mapping_path
            self.service = None
            self._items = []
            self._filtered = []
            self._items_by_path = {}
            self._render_items()
            self.title_var.set("图片结果 · 当前 EPUB 没有图片")
            self.notice_var.set("images.json 不存在。")
            return
        try:
            service = self._service_factory(mapping_path)
            self.service = service
            language = self._target_language_provider()
            self._loaded_language = language
            self._mappings = load_image_mappings(mapping_path)
            self._items = service.list_items(language, verify=False)
            from ..infrastructure.image_export_report import read_report

            self._export_states = read_report(mapping_path, self._items)
        except Exception as exc:  # noqa: BLE001
            self._items = []
            self.notice_var.set(f"读取图片任务状态失败：{exc}")
            logger.warning("读取图片结果失败: %s", exc)
        self.mapping_dir = mapping_path
        self._items_by_path = {item.image_path: item for item in self._items}
        self.title_var.set(f"图片结果 · {mapping_path.name}")
        self._render_items()

    def _render_items(self) -> None:
        if self._closed:
            return
        selected = self._selected_path()
        self._thumbnails.clear()
        allowed = FILTER_LABELS.get(self.filter_var.get(), None)
        self._filtered = [item for item in self._items if allowed is None or item.state in allowed]
        existing = self.table.get_children()
        if existing:
            self.table.delete(*existing)
        for item in self._filtered:
            self.table.insert(
                "",
                tk.END,
                iid=item.image_path,
                values=(
                    STATE_LABELS.get(item.state, item.state),
                    " · ".join(
                        filter(
                            None, (item.reason_code, self._export_states.get(item.image_path, ""))
                        )
                    ),
                    item.image_path,
                ),
            )
        total = len(self._items)
        self.status_var.set(f"显示 {len(self._filtered)} / {total} 张")
        target = selected if any(i.image_path == selected for i in self._filtered) else ""
        if not target and self._filtered:
            target = self._filtered[0].image_path
        if target:
            self.table.selection_set(target)
            self.table.focus(target)
            self._on_select()
        else:
            self._clear_preview()
        self._update_buttons()

    def _selected_path(self) -> str:
        try:
            selection = self.table.selection()
        except Exception:  # noqa: BLE001
            return ""
        return selection[0] if selection else ""

    def _selected_item(self) -> ImagePreviewItem | None:
        return self._items_by_path.get(self._selected_path())

    def _step(self, delta: int) -> None:
        if not self._filtered:
            return
        current = self._selected_path()
        index = next((i for i, item in enumerate(self._filtered) if item.image_path == current), -1)
        next_index = max(0, min(len(self._filtered) - 1, index + delta))
        target = self._filtered[next_index].image_path
        self.table.selection_set(target)
        self.table.see(target)
        self._on_select()

    def _on_select(self, _event: Any = None) -> None:
        item = self._selected_item()
        if item is None or self.service is None:
            self._clear_preview()
            self._update_buttons()
            return
        self._load_versions(item)
        self._load_preview(item)
        self._update_buttons()

    def _load_versions(self, item: ImagePreviewItem) -> None:
        labels: dict[str, str] = {}
        self._current_attempts = {}
        if self.service is not None:
            try:
                attempts = self.service.store.list_attempts_for_reference(
                    item.source_version, item.image_path, item.target_language
                )
            except Exception:  # noqa: BLE001
                attempts = []
            for attempt in attempts:
                if attempt.status in {"ready", "adopted"} and attempt.relative_path:
                    label = f"尝试 #{attempt.attempt_no} · {Path(attempt.relative_path).name[:12]}"
                    labels[label] = attempt.attempt_id
                    self._current_attempts[label] = attempt
        self._version_by_label = labels
        self.version_combo.configure(values=tuple(labels))
        if not labels:
            self.version_var.set("")
            return
        selected_label = ""
        if item.attempt_id:
            selected_label = next(
                (label for label, aid in labels.items() if aid == item.attempt_id), ""
            )
        if not selected_label:
            selected_label = list(labels)[-1]
        self.version_var.set(selected_label)

    def _selected_version_attempt(self):
        return self._current_attempts.get(self.version_var.get())

    def _on_version_change(self) -> None:
        item = self._selected_item()
        attempt = self._selected_version_attempt()
        if item is None or attempt is None:
            return
        self._load_preview(item)
        self._update_buttons()

    def _pan_start(self, event):
        self._drag = (event.x, event.y, event.widget.xview()[0], event.widget.yview()[0])

    def _pan(self, event):
        if not hasattr(self, "_drag"):
            return
        x, y, fx, fy = self._drag
        box = event.widget.bbox("all")
        if not box:
            return
        for canvas in (self.original_canvas, self.translated_canvas):
            canvas.xview_moveto(fx + (x - event.x) / max(1, box[2] - box[0]))
            canvas.yview_moveto(fy + (y - event.y) / max(1, box[3] - box[1]))

    @staticmethod
    def _decode_preview(directory, info, relative, digest, mode, boxes):
        from PIL import Image

        def render(raw, box):
            if not raw:
                return None
            try:
                with Image.open(io.BytesIO(raw)) as image:
                    size = image.size
                    if size[0] * size[1] > 36_000_000:
                        raise ValueError("图片尺寸过大")
                    target = fit_size(size, box, mode)
                    image.draft("RGB", target)
                    return size, image.resize(target).convert("RGB")
            except (ValueError, OSError, Image.DecompressionBombError):
                return False

        original = render(load_image_bytes(directory, info) if info else None, boxes[0])
        translated = (
            render(ImageResultStore.verify_product(directory, relative, digest), boxes[1])
            if relative
            else None
        )
        return original, translated

    def _thumbnail_tick(self):
        if self._closed:
            return
        from PIL import ImageTk

        if self._thumbnail_job:
            future, source, path = self._thumbnail_job
            if not future.done():
                self._thumbnail_timer = self.window.after(40, self._thumbnail_tick)
                return
            self._thumbnail_job = None
            if source is self._mappings and self.table.exists(path):
                try:
                    image = future.result()[0]
                    photo = ImageTk.PhotoImage(image[1], master=self.window) if image else None
                    self._thumbnails[path] = photo
                    if photo:
                        self.table.item(path, image=photo)
                except Exception:
                    self._thumbnails[path] = None
                while len(self._thumbnails) > 96:
                    key, _ = self._thumbnails.popitem(last=False)
                    if self.table.exists(key):
                        self.table.item(key, image="")
        if self._filtered and self.mapping_dir is not None:
            first, last = self.table.yview()
            n = len(self._filtered)
            for item in self._filtered[int(first * n) : min(n, int(last * n) + 2)]:
                path = item.image_path
                if path in self._thumbnails:
                    self._thumbnails.move_to_end(path)
                    continue
                job = self._pool.submit(
                    self._decode_preview,
                    self.mapping_dir,
                    self._mappings.get(path),
                    None,
                    None,
                    "fit",
                    [(32, 18)],
                )
                self._thumbnail_job = job, self._mappings, path
                break
        self._thumbnail_timer = self.window.after(
            40 if self._thumbnail_job else 180, self._thumbnail_tick
        )

    def _cancel_preview(self) -> None:
        self._preview_generation += 1
        if self._preview_job:
            self._preview_job.cancel()
            self._preview_job = None
        if self._preview_poll:
            self.window.after_cancel(self._preview_poll)
            self._preview_poll = None
        self._original_photo = self._translated_photo = None

    def _load_preview(self, item: ImagePreviewItem) -> None:
        if self.mapping_dir is None or self._closed:
            return
        self._cancel_preview()
        generation = self._preview_generation
        canvases = (self.original_canvas, self.translated_canvas)
        boxes = [
            (
                c.winfo_width() if c.winfo_width() > 1 else 320,
                c.winfo_height() if c.winfo_height() > 1 else 320,
            )
            for c in canvases
        ]
        for c in canvases:
            c.delete("all")
            c.xview_moveto(0)
            c.yview_moveto(0)
        self.original_info_var.set("正在读取原图…")
        self.translated_info_var.set("正在读取译图…")
        attempt = self._selected_version_attempt()
        relative = attempt.relative_path if attempt else item.relative_path
        digest = attempt.output_sha256 if attempt else item.output_sha256
        job = self._pool.submit(
            self._decode_preview,
            self.mapping_dir,
            self._mappings.get(item.image_path),
            relative,
            digest,
            self._scale_mode,
            boxes,
        )
        self._preview_job = job

        def poll():
            self._preview_poll = None
            if self._closed or generation != self._preview_generation:
                return
            if not job.done():
                self._preview_poll = self.window.after(10, poll)
                return
            self._preview_job = None
            from PIL import ImageTk

            try:
                images = job.result()
            except Exception:
                images = (False, False)
            for name, canvas, var, attr, image in zip(
                ("原图", "译图"),
                canvases,
                (self.original_info_var, self.translated_info_var),
                ("_original_photo", "_translated_photo"),
                images,
                strict=False,
            ):
                if not image:
                    text = (
                        f"{name}无法预览"
                        if image is False or name == "原图" or relative
                        else "无译图，导出保留原图"
                    )
                    var.set(text)
                    canvas.create_text(12, 12, anchor="nw", text=text)
                    setattr(self, attr, None)
                    continue
                size, rendered = image
                photo = ImageTk.PhotoImage(rendered, master=self.window)
                setattr(self, attr, photo)
                canvas.create_image(0, 0, anchor="nw", image=photo)
                canvas.configure(scrollregion=(0, 0, *rendered.size))
                var.set(f"{name}：{size[0]}×{size[1]}")

        self._preview_poll = self.window.after_idle(poll)

    def _set_scale(self, mode: str) -> None:
        self._scale_mode = mode
        item = self._selected_item()
        if item is not None:
            self._load_preview(item)

    def _clear_preview(self) -> None:
        self._cancel_preview()
        for canvas in (self.original_canvas, self.translated_canvas):
            try:
                canvas.delete("all")
            except tk.TclError:
                pass
        self._preview_bytes = {"original": None, "translated": None}
        self.original_info_var.set("")
        self.translated_info_var.set("")
        self.version_combo.configure(values=())
        self.version_var.set("")
        self._version_by_label = {}
        self._current_attempts = {}

    def _update_buttons(self) -> None:
        item = self._selected_item()
        has_callback = self.service is not None
        adopt_state = tk.NORMAL
        if not has_callback or item is None or self._selected_version_attempt() is None:
            adopt_state = tk.DISABLED
        self.adopt_btn.configure(state=adopt_state)
        self.restore_btn.configure(
            state=tk.NORMAL if item is not None and item.state == "adopted" else tk.DISABLED
        )
        for attr in ("retry_detection_btn", "regenerate_btn"):
            button = getattr(self, attr, None)
            if button is not None:
                button.configure(
                    state=tk.NORMAL if item is not None and has_callback else tk.DISABLED
                )
        retry_failed_btn = getattr(self, "retry_failed_btn", None)
        if retry_failed_btn is not None:
            any_failed = any(
                item.state in {"detection_failed", "generation_failed", "pending_recovery"}
                for item in self._items
            )
            retry_failed_btn.configure(
                state=tk.NORMAL if has_callback and any_failed else tk.DISABLED
            )

    # ── Actions ──────────────────────────────────────────────────
    def _context_current(self) -> bool:
        raw = self._mapping_dir_provider()
        if (
            raw
            and self.mapping_dir == Path(raw)
            and self.service is not None
            and self._target_language_provider() == getattr(self, "_loaded_language", None)
            and self._items
            and self._items[0].source_version == self.service.source_version()
        ):
            return True
        self.refresh()
        self.notice_var.set("书籍、图片或目标语言已变化，请重新选择。")
        return False

    def _adopt_version(self) -> None:
        if not self._context_current():
            return
        item = self._selected_item()
        attempt = self._selected_version_attempt()
        if item is None or attempt is None or self.service is None:
            return
        try:
            ok = self.service.adopt_attempt(
                item.image_path, item.target_language, attempt.attempt_id
            )
        except Exception as exc:  # noqa: BLE001
            self.notice_var.set(f"采用失败：{exc}")
            return
        self.notice_var.set("已采用此版本，导出时将使用该译图。" if ok else "无法采用该版本。")
        self.refresh()

    def _restore_original(self) -> None:
        if not self._context_current():
            return
        item = self._selected_item()
        if item is None or self.service is None:
            return
        try:
            self.service.restore_original(item.image_path, item.target_language)
        except Exception as exc:  # noqa: BLE001
            self.notice_var.set(f"恢复原图失败：{exc}")
            return
        self.notice_var.set("已恢复原图（译图产物保留为历史）。")
        self.refresh()

    def _retry_detection_selected(self) -> None:
        item = self._selected_item()
        callback = self._retry_detection
        if item is None or callback is None:
            return
        self._run_callback(lambda: callback(item.image_path))

    def _retry_failed_items(self) -> None:
        callback = self._retry_failed
        if callback is None:
            return
        self._run_callback(callback)

    def _regenerate_selected(self) -> None:
        item = self._selected_item()
        callback = self._regenerate
        if item is None or callback is None:
            return
        confirmed = messagebox.askyesno(
            "重新生成本张",
            f"将重新调用图生图服务生成 {item.image_path}，可能产生费用。\n"
            + image_estimate(self._price_config, 0, 1)
            + "\n生成失败不会替换已采用的旧译图。是否继续？",
            parent=self.window,
        )
        if not confirmed:
            return
        self._run_callback(lambda: callback(item.image_path))

    def _run_callback(self, callback: Callable[[], str]) -> None:
        if not self._context_current():
            return
        try:
            message = callback()
        except Exception as exc:  # noqa: BLE001
            message = f"操作失败：{exc}"
        self.notice_var.set(str(message or "已提交"))
        try:
            if self._refresh_after_id is not None:
                self.window.after_cancel(self._refresh_after_id)
            self._refresh_after_id = self.window.after(1200, self.refresh)
        except tk.TclError:
            self._refresh_after_id = None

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
        self._cancel_preview()
        if self._thumbnail_timer:
            self.window.after_cancel(self._thumbnail_timer)
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._thumbnail_job = None
        self._thumbnails.clear()
        if self._refresh_after_id is not None:
            try:
                self.window.after_cancel(self._refresh_after_id)
            except Exception:  # noqa: BLE001
                pass
            self._refresh_after_id = None
        if self._on_closed is not None:
            try:
                self._on_closed()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.window.destroy()
        except Exception:  # noqa: BLE001
            pass


__all__ = ["FILTER_LABELS", "STATE_LABELS", "ImageReviewWindow", "fit_size"]
