"""S1/S3 series glossary management window."""

from __future__ import annotations

import tkinter as tk
import uuid
from collections.abc import Callable
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from typing import Any

from ..application.series_service import SeriesService
from ..domain.book_glossary import BookGlossaryDocument
from ..domain.glossary import normalize_target_language
from ..utils.logger import get_logger
from .theme import COLORS

logger = get_logger(__name__)


class SeriesWindow:
    """Minimal series management UI; all writes go through SeriesService."""

    def __init__(
        self,
        parent: Any,
        *,
        books_dir_provider: Callable[[], Path | None],
        book_id_provider: Callable[[], str],
        book_document_provider: Callable[[str], BookGlossaryDocument | None],
        target_language_provider: Callable[[], str],
        on_changed: Callable[[], None] | None = None,
        scan_inputs: Callable[[], Any] | None = None,
    ) -> None:
        self._parent = parent
        self._scan_inputs = scan_inputs
        self._books_dir_provider = books_dir_provider
        self._book_id_provider = book_id_provider
        self._book_document_provider = book_document_provider
        self._target_language_provider = target_language_provider
        self._on_changed = on_changed
        self._closed = False
        self.service: SeriesService | None = None
        self._series_list: dict[str, Any] = {}

        self.window = tk.Toplevel(parent)
        self.window.title("系列术语库")
        self.window.geometry("900x600")
        self.window.minsize(700, 480)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        main = ttk.Frame(self.window, padding=10)
        main.pack(fill=tk.BOTH, expand=True)
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(1, weight=1)
        header = ttk.Frame(main)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.status_var = tk.StringVar(value="系列规则库")
        ttk.Label(header, textvariable=self.status_var, font=("TkDefaultFont", 10, "bold")).pack(
            side=tk.LEFT
        )
        ttk.Button(header, text="刷新", command=self.refresh).pack(side=tk.RIGHT)
        ttk.Button(header, text="新建系列", command=self._create_series).pack(
            side=tk.RIGHT, padx=(0, 6)
        )

        body = ttk.Panedwindow(main, orient=tk.HORIZONTAL)
        body.grid(row=1, column=0, sticky="nsew")
        left = ttk.Frame(body)
        right = ttk.Frame(body)
        body.add(left, weight=1)
        body.add(right, weight=2)
        left.grid_rowconfigure(0, weight=1)
        left.grid_columnconfigure(0, weight=1)
        self.table = ttk.Treeview(
            left, columns=("name", "revision", "members"), show="headings", height=14
        )
        for key, label, width in (
            ("name", "系列", 160),
            ("revision", "版本", 60),
            ("members", "卷数", 60),
        ):
            self.table.heading(key, text=label)
            self.table.column(key, width=width, anchor="w")
        self.table.grid(row=0, column=0, sticky="nsew")
        self.table.bind("<<TreeviewSelect>>", lambda _event: self._render_detail())
        scroll = ttk.Scrollbar(left, orient=tk.VERTICAL, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.grid(row=0, column=1, sticky="ns")

        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)
        self.detail_var = tk.StringVar(value="")
        ttk.Label(
            right,
            textvariable=self.detail_var,
            justify=tk.LEFT,
            wraplength=520,
            foreground=COLORS["muted"],
        ).grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.detail_text = tk.Text(right, height=14, wrap=tk.WORD, state=tk.DISABLED)
        self.detail_text.grid(row=1, column=0, sticky="nsew")

        actions = ttk.Frame(main)
        actions.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.rename_btn = ttk.Button(actions, text="重命名", command=self._rename_series)
        self.rename_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.archive_btn = ttk.Button(actions, text="归档/恢复", command=self._toggle_archive)
        self.archive_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.join_btn = ttk.Button(actions, text="加入当前书", command=self._join_current_book)
        self.join_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.leave_btn = ttk.Button(actions, text="移出当前书", command=self._leave_current_book)
        self.leave_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.promote_btn = ttk.Button(
            actions, text="提升当前书术语…", command=self._promote_current_book
        )
        self.promote_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(actions, text="变更与影响…", command=self._history).pack(side=tk.LEFT)
        self.notice_var = tk.StringVar(value="")
        ttk.Label(actions, textvariable=self.notice_var).pack(side=tk.LEFT, padx=(10, 0))

    def _ensure_service(self) -> SeriesService | None:
        books_dir = self._books_dir_provider()
        if books_dir is None:
            self.notice_var.set("当前没有可用的数据目录。")
            return None
        if self.service is None or self.service.store.directory != Path(books_dir) / "series":
            self.service = SeriesService(
                books_dir, book_document_provider=self._book_document_provider
            )
        return self.service

    def refresh(self) -> None:
        if self._closed:
            return
        service = self._ensure_service()
        if service is None:
            self._series_list = {}
            for item in self.table.get_children():
                self.table.delete(item)
            self._render_detail()
            return
        selected = self.table.selection()[0] if self.table.selection() else ""
        try:
            series = service.store.list_series()
        except Exception as exc:  # noqa: BLE001
            self.notice_var.set(f"读取系列失败：{exc}")
            series = []
        self._series_list = {item.series_id: item for item in series}
        for item in self.table.get_children():
            self.table.delete(item)
        for record in series:
            members = service.store.list_members(record.series_id)
            label = record.display_name + ("（已归档）" if record.archived_utc else "")
            self.table.insert(
                "",
                tk.END,
                iid=record.series_id,
                values=(label, record.revision, len(members)),
            )
        if selected in self._series_list:
            self.table.selection_set(selected)
        elif series:
            self.table.selection_set(series[0].series_id)
        self._render_detail()

    def _selected_series(self):
        selection = self.table.selection()
        if not selection:
            return None
        return self._series_list.get(selection[0])

    def _render_detail(self) -> None:
        service = self.service
        record = self._selected_series()
        widget = self.detail_text
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        if record is None or service is None:
            self.detail_var.set("请选择或新建一个系列。")
            widget.insert("1.0", "每个系列可包含多本书；系列规则只影响成员书的有效术语。\n")
            widget.configure(state=tk.DISABLED)
            return
        members = service.store.list_members(record.series_id)
        bindings = service.store.list_bindings(record.series_id)
        member_ids = {member.book_id for member in members}
        current_book = self._book_id_provider()
        self.join_btn.configure(
            state=tk.NORMAL
            if current_book and not record.archived_utc and current_book not in member_ids
            else tk.DISABLED
        )
        self.leave_btn.configure(state=tk.NORMAL if current_book in member_ids else tk.DISABLED)
        self.detail_var.set(
            f"{record.display_name} · 版本 {record.revision}"
            + (" · 已归档（规则失效）" if record.archived_utc else "")
            + f" · 成员 {len(members)} 卷 · 规则 {len(bindings)} 条"
        )
        lines = ["成员卷（按排序键）："]
        if not members:
            lines.append("  （无）")
        for member in members:
            label = f" · {member.sort_key} {member.volume_label}".rstrip()
            lines.append(f"  {member.book_id}{label} (版本 {member.membership_revision})")
        lines.append("")
        lines.append("已发布系列规则：")
        if not bindings:
            lines.append("  （无）")
        for binding in bindings:
            variants = (
                " / 允许：" + "、".join(binding.target_variants) if binding.target_variants else ""
            )
            lines.append(
                f"  [{binding.language}] {binding.source_raw or binding.source_key} → "
                f"{binding.target}{variants}（来源 {binding.origin_book_id or '系列'}）"
            )
        widget.insert("1.0", "\n".join(lines))
        widget.configure(state=tk.DISABLED)

    # ── Actions ──────────────────────────────────────────────────
    def _create_series(self) -> None:
        service = self._ensure_service()
        if service is None:
            return
        name = simpledialog.askstring("新建系列", "系列名称：", parent=self.window)
        if not name or not name.strip():
            return
        try:
            record = service.create(name.strip())
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("系列术语库", f"新建系列失败：{exc}", parent=self.window)
            return
        self.notice_var.set(f"已创建系列：{record.display_name}")
        self.refresh()
        if self.table.exists(record.series_id):
            self.table.selection_set(record.series_id)
            self._render_detail()

    def _rename_series(self) -> None:
        service = self.service
        record = self._selected_series()
        if service is None or record is None:
            return
        name = simpledialog.askstring(
            "重命名系列", "系列名称：", initialvalue=record.display_name, parent=self.window
        )
        if not name or not name.strip():
            return
        try:
            service.rename(record.series_id, name.strip(), expected_revision=record.revision)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("系列术语库", f"重命名失败：{exc}", parent=self.window)
            return
        self.notice_var.set("系列已重命名。")
        self.refresh()

    def _toggle_archive(self) -> None:
        service = self.service
        record = self._selected_series()
        if service is None or record is None:
            return
        if record.archived_utc:
            action = "恢复"
            confirm = messagebox.askyesno(
                "恢复系列", f"恢复系列“{record.display_name}”并重新启用其规则？", parent=self.window
            )
            if not confirm:
                return
            try:
                service.restore(record.series_id, expected_revision=record.revision)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("系列术语库", f"恢复失败：{exc}", parent=self.window)
                return
        else:
            action = "归档"
            members = service.store.list_members(record.series_id)
            confirm = messagebox.askyesno(
                "归档系列",
                f"归档系列“{record.display_name}”后，{len(members)} 卷将不再继承其规则；"
                "不会删除正文或术语历史。是否继续？",
                parent=self.window,
            )
            if not confirm:
                return
            try:
                service.archive(record.series_id, expected_revision=record.revision)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("系列术语库", f"归档失败：{exc}", parent=self.window)
                return
        self.notice_var.set(f"已{action}系列。")
        self._changed()
        self.refresh()

    def _join_current_book(self) -> None:
        service = self._ensure_service()
        record = self._selected_series()
        book_id = self._book_id_provider()
        if service is None or record is None:
            return
        if not book_id:
            self.notice_var.set("请先打开书籍。")
            return
        try:
            plan = service.preview_membership(book_id, record.series_id)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("系列术语库", f"无法预览加入影响：{exc}", parent=self.window)
            return
        if plan.from_series_id == record.series_id:
            self.notice_var.set("当前书已在该系列中。")
            return
        text = (
            f"将当前书加入“{record.display_name}”。\n"
            f"新增继承规则来源 {plan.added_rules} 条，移除 {plan.removed_rules} 条，"
            f"译法变化 {plan.changed_rules} 条。\n"
            "不会自动改写已有译文或触发付费重译。是否继续？"
        )
        if not messagebox.askyesno("加入系列", text, parent=self.window):
            return
        if self._book_id_provider() != book_id:
            self.notice_var.set("当前书已切换，请重新预览。")
            return
        try:
            service.apply_membership(
                plan, expected_membership_revision=plan.expected_membership_revision
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("系列术语库", f"加入系列失败：{exc}", parent=self.window)
            return
        self.notice_var.set("当前书已加入系列。")
        self._changed()
        self.refresh()

    def _leave_current_book(self) -> None:
        service = self._ensure_service()
        record = self._selected_series()
        book_id = self._book_id_provider()
        if service is None or record is None or not book_id:
            return
        try:
            plan = service.preview_membership(book_id, None)
        except Exception as exc:
            messagebox.showerror("移出系列", str(exc), parent=self.window)
            return
        if plan.from_series_id != record.series_id:
            self.notice_var.set("当前书不属于所选系列。")
            return
        if not messagebox.askyesno(
            "移出系列",
            f"将当前书移出“{record.display_name}”？本书规则保持不变，但不再继承系列规则。",
            parent=self.window,
        ):
            return
        if self._book_id_provider() != book_id:
            self.notice_var.set("当前书已切换，请重新预览。")
            return
        try:
            service.apply_membership(
                plan, expected_membership_revision=plan.expected_membership_revision
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("系列术语库", f"移出系列失败：{exc}", parent=self.window)
            return
        self.notice_var.set("当前书已移出系列。")
        self._changed()
        self.refresh()

    def _promote_current_book(self) -> None:
        service = self._ensure_service()
        record = self._selected_series()
        book_id = self._book_id_provider()
        if service is None or record is None or not book_id:
            return
        language = normalize_target_language(self._target_language_provider())
        try:
            member = service.store.get_member(book_id)
            if not member or member.series_id != record.series_id:
                self.notice_var.set("当前书不属于所选系列。")
                return
            document = self._book_document_provider(book_id)
        except Exception as exc:
            messagebox.showerror("提升到系列", str(exc), parent=self.window)
            return
        if document is None:
            self.notice_var.set("本书术语表不可读。")
            return
        entities = [
            (entity.id, entity.label or entity.id, len(entity.rules))
            for entity in document.entities
            if any(rule.confirmed for rule in entity.rules)
        ]
        if not entities:
            self.notice_var.set("本书没有已确认实体可提升到系列。")
            return
        chosen = self._choose_entities(entities)
        if not chosen:
            return
        try:
            proposal = service.propose_promotion(book_id, chosen, language)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("提升到系列", str(exc), parent=self.window)
            return
        if proposal.series_id != record.series_id or proposal.series_revision != record.revision:
            self.notice_var.set("系列已变化，请刷新后再试。")
            return
        addable = proposal.addable
        conflicts = proposal.conflicts
        same = [item for item in proposal.items if item.classification == "same"]
        lines = [
            f"目标系列：{record.display_name}（语言 {language}）",
            f"新增 {len(addable)} 条，同值 {len(same)} 条，冲突 {len(conflicts)} 条，"
            f"其他语言 {proposal.other_languages} 条。",
        ]
        for item in addable:
            lines.append(f"· 新增：{item.rule.source} → {item.rule.target}")
        decisions = {}
        for item in conflicts:
            answer = simpledialog.askstring(
                "逐项解决译名冲突",
                f"{item.rule.source} → {item.rule.target}，{item.detail}\n1 保留系列原译名\n2 使用新译名\n3 添加为允许变体\n4 仅保留本书例外\n取消将放弃本次发布。",
                initialvalue="1",
                parent=self.window,
            )
            if answer is None:
                return
            options = {
                "1": ("keep", "保留系列"),
                "2": ("replace", "替换系列译名"),
                "3": ("variant", "增加变体"),
                "4": ("local", "保留本书例外"),
            }
            if answer.strip() not in options:
                self.notice_var.set("未选择有效处理方式，未发布。")
                return
            choice, label = options[answer.strip()]
            decisions[item.rule.source] = choice
            lines.append(f"· {label}：{item.rule.source} → {item.rule.target}；{item.detail}")
        if not addable and not any(v in ("replace", "variant") for v in decisions.values()):
            messagebox.showinfo("提升到系列", "\n".join(lines), parent=self.window)
            return
        lines.append("")
        lines.append("本次只发布以上确认的变更；本书现有规则保持不变（仍为本书覆盖）。")
        if not messagebox.askyesno("确认提升到系列", "\n".join(lines), parent=self.window):
            return
        if (
            self._book_id_provider() != book_id
            or normalize_target_language(self._target_language_provider()) != language
        ):
            self.notice_var.set("当前书或语言已变化，请重新预览。")
            return
        try:
            change = service.publish(
                record.series_id,
                proposal,
                expected_revision=proposal.series_revision,
                decisions=decisions,
                operation_id=f"promote:{uuid.uuid4().hex[:16]}",
                actor="ui",
                reason=f"promote from {book_id}",
            )
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("提升到系列", f"发布失败：{exc}", parent=self.window)
            return
        self.notice_var.set(f"已发布系列规则版本 {change.new_revision}。")
        self._changed()
        self.refresh()

    def _history(self):
        from .series_history import show_history

        record = self._selected_series()
        if record and self.service:
            show_history(self, record)

    def _choose_entities(self, entities) -> list[str]:
        dialog = tk.Toplevel(self.window)
        dialog.title("选择要提升的实体")
        dialog.transient(self.window)
        dialog.geometry("460x320")
        frame = ttk.Frame(dialog, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)
        tree = ttk.Treeview(
            frame,
            columns=("id", "label", "rules"),
            show="headings",
            selectmode="extended",
            height=10,
        )
        for key, label, width in (
            ("id", "实体 ID", 120),
            ("label", "名称", 180),
            ("rules", "规则", 60),
        ):
            tree.heading(key, text=label)
            tree.column(key, width=width)
        tree.pack(fill=tk.BOTH, expand=True)
        for entity_id, label, rule_count in entities:
            tree.insert("", tk.END, iid=entity_id, values=(entity_id, label, rule_count))
        selected: list[str] = []

        def confirm() -> None:
            selected.extend(tree.selection())
            dialog.destroy()

        bar = ttk.Frame(frame)
        bar.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(bar, text="确定", command=confirm).pack(side=tk.RIGHT)
        ttk.Button(bar, text="取消", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 6))
        dialog.grab_set()
        self.window.wait_window(dialog)
        return selected

    def _changed(self) -> None:
        if self._on_changed is not None:
            try:
                self._on_changed()
            except Exception as exc:  # noqa: BLE001
                logger.debug("系列变更回调失败: %s", exc)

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
        try:
            self.window.destroy()
        except Exception:  # noqa: BLE001
            pass


__all__ = ["SeriesWindow"]
