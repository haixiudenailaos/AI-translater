"""Main-window owned AI glossary workflow; detail windows only observe it."""

import logging
import threading
from queue import Empty, SimpleQueue
from types import SimpleNamespace

from ..application.automatic_glossary import generate_glossary, merge_generated_glossary
from ..application.book_state_mutation import BookStateMutation
from ..application.term_rule_changes import prepare_rule_transition
from ..domain.glossary import normalize_target_language

logger = logging.getLogger(__name__)


class AutomaticGlossaryFlow:
    def __init__(self, owner):
        self.owner = owner
        self.job = None
        self.after_id = None
        self.message = "勾选后自动识别、填充并同步；可在此查看结果。"
        self.phase = "idle"
        self.pending_action = None
        self.scan_summary = ""
        self.cancelled_by_user = False

    def language(self):
        return normalize_target_language(
            self.owner.config_manager.get_app_config().get("target_language", "")
        )

    def enabled_book(self):
        store = self.owner._book_glossary_store_for_state()
        book = store.load() if store else None
        return store, book if book is not None and book.consistency.enabled else None

    def ready(self):
        _, book = self.enabled_book()
        return book is None or dict(book.automatic_glossary_scans).get(self.language()) == (
            self.owner._book_scan_context().fingerprint
        )

    def show(self, message, phase=None):
        self.message = message
        if phase is not None:
            self.phase = phase
        self.owner.update_status(message)
        self.refresh_details()

    def refresh_details(self, *, reload=False):
        card = getattr(self.owner, "automatic_glossary_card", None)
        if card is not None:
            card.set_state(self.message, self.phase)
            if self.phase == "idle":
                card.grid_remove()
            else:
                card.grid()
        glossary = getattr(self.owner, "_auto_glossary", None)
        if (
            glossary is None
            or not glossary.window.winfo_exists()
            or not hasattr(glossary, "automatic_status")
        ):
            return
        glossary.automatic_status.set(self.message)
        card = getattr(glossary, "automatic_status_card", None)
        if card is not None:
            card.set_state(self.message, self.phase)
        glossary.automatic_generate_button.configure(state="disabled" if self.job else "normal")
        glossary.automatic_stop_button.configure(state="normal" if self.job else "disabled")
        glossary.scope_combo.configure(state="disabled" if self.job else "readonly")
        if reload:
            glossary._book_loaded = False
            glossary._book_document = None
            glossary.target_language_var.set(self.language())
            glossary.load_terms()

    def sync_state_changed(self, state):
        if self.phase == "ready" and self.scan_summary:
            self.message = f"{self.scan_summary} · {state.text}"
            self.refresh_details()

    def cancel(self, *, user=True):
        if user:
            self.cancelled_by_user = True
        if self.job is not None:
            self.job.cancel.set()
        self.job = None
        self.pending_action = None
        if self.after_id is not None:
            self.owner.root.after_cancel(self.after_id)
            self.after_id = None
        self.phase = "stopped"
        self.message = "已停止自动识别；已保存的术语保留。"
        if not getattr(self.owner, "_closed", False):
            self.refresh_details()

    def start(self, *, force=False):
        owner = self.owner
        if getattr(owner, "_closed", False):
            return
        if self.cancelled_by_user and not force:
            return
        if force:
            self.cancelled_by_user = False
            owner._term_sync_paused = False
            coordinator = getattr(owner, "_term_consistency_coordinator", None)
            if coordinator is not None:
                coordinator.resume()
        if getattr(owner, "_term_sync_paused", False):
            return
        store, book = self.enabled_book()
        if book is None or owner._document.row_count == 0:
            return
        if not owner.feature_availability.allows_manual_learning:
            self.show("当前发行版本未开放 AI 自动术语识别。", "error")
            return
        if self.job is not None:
            return
        if self.after_id is not None:
            owner.root.after_cancel(self.after_id)
            self.after_id = None
        controller = owner.translation_controller
        if (
            getattr(owner, "_table_loading", False)
            or getattr(controller, "is_translating", False)
            or getattr(controller, "is_cancelling", False)
            or getattr(owner, "_term_observation", None)
        ):
            context, document = owner._current_book_context(), owner._document

            def retry():
                self.after_id = None
                if context is owner._current_book_context() and document is owner._document:
                    self.start(force=force)

            self.after_id = owner.root.after(250, retry)
            self.show("自动术语同步等待当前任务完成，将自动继续。", "waiting")
            return
        try:
            scan = owner._book_scan_context()
            language = self.language()
            if not force and dict(book.automatic_glossary_scans).get(language) == scan.fingerprint:
                self.scan_summary = "本书术语已识别并保存"
                self.show("本书术语已识别并保存，正在自动检查一致性。", "ready")
                owner._on_book_rules_changed()
                return
            owner._ensure_term_storage_writable()
            if not owner.config_manager.is_api_configured():
                self.show("自动术语同步等待 API 配置；保存设置后会自动开始。", "waiting")
                return
            request = owner._automatic_glossary_request_fn()
            if request is None:
                raise ValueError("当前 API 不支持术语识别，请检查设置")
            inherited = owner._current_inherited_rules(language)
            existing = tuple((rule.source, rule.target) for rule in inherited) + tuple(
                (rule.source, rule.target)
                for entity in book.entities
                for rule in entity.rules
                if rule.target_language == language
            )
        except Exception as exc:
            self.show(f"自动术语同步未能开始：{exc}", "error")
            return
        events = SimpleQueue()
        cancel = threading.Event()
        self.job = SimpleNamespace(
            cancel=cancel,
            events=events,
            context=owner._current_book_context(),
            document=owner._document,
            fingerprint=scan.fingerprint,
            language=language,
            store=store,
        )
        self.show("步骤 1/3 · AI 正在识别本书主要语言与术语…", "running")

        # Capture plain inputs only: a worker must never retain or call Tk objects.
        def worker():
            try:
                result = generate_glossary(
                    scan.source_lines,
                    language,
                    request=request,
                    existing=existing,
                    cancel=cancel,
                    progress=lambda message: events.put(("progress", message)),
                )
                events.put(("done", result))
            except Exception as exc:
                events.put(("error", str(exc)))

        threading.Thread(target=worker, name="automatic-glossary-flow", daemon=True).start()
        self.after_id = owner.root.after(50, self.poll)

    def poll(self):
        self.after_id = None
        job, owner = self.job, self.owner
        if job is None or getattr(owner, "_closed", False):
            return
        if (
            job.context is not owner._current_book_context()
            or job.document is not owner._document
            or job.language != self.language()
        ):
            self.cancel(user=False)
            self.start()
            return
        while True:
            try:
                kind, payload = job.events.get_nowait()
            except Empty:
                break
            if kind == "progress":
                self.show(f"步骤 1/3 · {payload}")
                continue
            if kind == "error":
                self.job = None
                self.pending_action = None
                self.show(f"自动术语同步失败：{payload}；可取消后重新勾选以重试。", "error")
                return
            try:
                self.publish(job, payload)
            except Exception as exc:
                logger.exception("自动术语同步保存失败")
                self.job = None
                self.pending_action = None
                self.show(f"自动术语同步未保存：{exc}；可取消后重新勾选以重试。", "error")
            return
        self.after_id = owner.root.after(50, self.poll)

    def publish(self, job, result):
        owner = self.owner
        _, book = self.enabled_book()
        if (
            job is not self.job
            or job.cancel.is_set()
            or book is None
            or job.context is not owner._current_book_context()
            or job.document is not owner._document
            or job.language != self.language()
            or getattr(owner, "_term_sync_paused", False)
        ):
            self.cancel(user=False)
            return
        if job.fingerprint != owner._book_scan_context().fingerprint:
            self.cancel(user=False)
            self.start()
            return
        self.show("步骤 2/3 · 正在保存术语与目标语言译名…")
        owner._ensure_term_storage_writable()
        runtime = getattr(getattr(owner, "_book_save_coordinator", None), "runtime", None)
        rows = tuple(owner._term_rule_rows())
        global_rules = owner._current_inherited_rules(job.language)
        BookStateMutation(job.store, runtime).commit(
            lambda latest: prepare_rule_transition(
                latest,
                merge_generated_glossary(latest, result, source_fingerprint=job.fingerprint),
                global_rules=global_rules,
                runtime=runtime,
                rows=rows,
            )
        )
        self.job = None
        self.scan_summary = (
            f"原文 {result.source_language} → 译文 {result.target_language} · "
            f"已自动填充 {len(result.terms)} 条并保存"
        )
        self.show(
            f"步骤 3/3 · {self.scan_summary}，正在同步一致性。",
            "ready",
        )
        self.refresh_details(reload=True)
        owner._refresh_term_consistency_control()
        action = self.pending_action
        if action is not None:

            def resume():
                if (
                    self.pending_action is action
                    and job.context is owner._current_book_context()
                    and job.document is owner._document
                    and not getattr(owner, "_closed", False)
                    and not getattr(owner, "_term_sync_paused", False)
                    and self.ready()
                ):
                    self.pending_action = None
                    action()

            owner.root.after_idle(resume)
        else:
            owner._on_book_rules_changed()

    def defer_translation(self, action):
        """A translation click waits for glossary preparation and resumes once ready."""
        if action not in {"full", "long_context", "continue", "selected", "retranslate"}:
            return False
        if self.cancelled_by_user:
            return False
        if self.ready():
            return False
        controller = self.owner.translation_controller
        callbacks = {
            "full": controller.start_translation,
            "long_context": controller.start_long_context_translation,
            "continue": controller.continue_translation,
            "selected": controller.translate_selected_rows,
            "retranslate": controller.retranslate_all,
        }
        self.pending_action = callbacks[action]
        self.start()
        if self.phase in {"error", "stopped"} or (
            self.phase == "waiting" and self.after_id is None
        ):
            self.pending_action = None
        else:
            self.show("正在自动准备术语表，完成后会继续本次翻译。")
        return True
