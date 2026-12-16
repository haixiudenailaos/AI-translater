"""Q1 quality center window tests (real Tk when a display is available)."""

from __future__ import annotations

import json
import time
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.quality_review import QualityIssueType
from src.application.quality_session import QualitySession, ReviewRow, ReviewSnapshot
from src.domain.glossary import GlossaryRule
from src.ui.main_window import MainWindow


def _tk_display_available() -> bool:
    try:
        root = tk.Tk()
    except tk.TclError:
        return False
    root.destroy()
    return True


requires_display = pytest.mark.skipif(not _tk_display_available(), reason="需要可用的 Tk 显示环境")


class _Context:
    def __init__(self, *, identity=None, has_book=True, loading=False, book_label="第 2 卷"):
        self.data = {
            "book_label": book_label,
            "language": "中文",
            "language_label": "中文",
            "has_book": has_book,
            "loading": loading,
            "identity": identity,
        }

    def __call__(self):
        return dict(self.data)


def _snapshot(rows, *, rules=(), session_id="sess-1", document_version=1):
    return ReviewSnapshot(
        book_id="book-1",
        session_id=session_id,
        document_version=document_version,
        language="中文",
        rows=tuple(rows),
        rules_by_language=rules,
    )


def _rows(*pairs, languages=None, chapters=None):
    rows = []
    for index, (source, target) in enumerate(pairs):
        rows.append(
            ReviewRow(
                row_id=f"row-{index}",
                line_index=index,
                chapter_id=(chapters[index] if chapters else ("ch1" if index < 2 else "ch2")),
                source=source,
                target=target,
                language=languages[index] if languages else "zh",
            )
        )
    return rows


def _report_for(snapshot):
    return QualitySession(clock=lambda: "2026-12-15T00:00:00Z").inspect(snapshot)


@pytest.fixture(scope="module")
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    try:
        window.destroy()
    except Exception:
        pass


def _make_window(
    root,
    context,
    *,
    initial_result=None,
    locate=None,
    edit=None,
    on_closed=None,
    set_disposition=None,
    plan_retranslation=None,
):
    from src.ui.quality_window import QualityWindow

    calls = {"check": 0, "cancel": 0}

    def request_check():
        calls["check"] += 1

    def cancel_check():
        calls["cancel"] += 1

    window = QualityWindow(
        root,
        context_provider=context,
        request_check=request_check,
        cancel_check=cancel_check,
        locate_row=locate or (lambda _row_id: ("ok", "已定位")),
        edit_row=edit or (lambda _row_id: ("ok", "已打开")),
        on_closed=on_closed,
        initial_result=initial_result,
        set_disposition=set_disposition,
        plan_retranslation=plan_retranslation,
    )
    window.window.withdraw()
    return window, calls


def _pump(root, predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.01)
    root.update()
    return bool(predicate())


@requires_display
def test_states_no_book_idle_loading(root):
    from src.ui import quality_window as qw

    context = _Context(has_book=False)
    window, _calls = _make_window(root, context)
    assert window.state == qw.STATE_NO_BOOK
    assert "尚未打开书籍" in window.state_var.get()
    assert str(window.recheck_btn.cget("state")) == "disabled"

    context.data["has_book"] = True
    window.refresh_context_state()
    assert window.state == qw.STATE_IDLE
    assert "尚未运行质检" in window.state_var.get()
    assert window.title_var.get().startswith("质检中心")
    assert "第 2 卷" in window.title_var.get()
    assert str(window.recheck_btn.cget("state")) == "normal"
    assert str(window.export_btn.cget("state")) == "disabled"

    context.data["loading"] = True
    window.refresh_context_state()
    assert window.state == qw.STATE_LOADING
    assert "正在加载" in window.state_var.get()
    assert str(window.recheck_btn.cget("state")) == "disabled"
    window.close()


@requires_display
def test_show_result_renders_rows_detail_and_filters(root):
    from src.ui import quality_window as qw

    rules = (("zh", (GlossaryRule("Magic Sword", "魔剑", "zh"),)),)
    snapshot = _snapshot(
        _rows(
            ("Alice has 12 apples.", "Alice 有 10 个苹果。[LINE_001]"),
            ("Missing translation.", ""),
            ("Magic Sword appears.", "魔法武器出现。"),
            ("Repeated line.", "重复的译文内容测试"),
            ("Another repeated.", "重复的译文内容测试"),
        ),
        rules=rules,
    )
    report = _report_for(snapshot)
    assert report.error_count == 2
    assert report.warning_count == 3
    assert report.affected_rows == 4
    context = _Context(identity=report.identity)
    window, _calls = _make_window(root, context)
    window.show_result(1, snapshot, report)

    assert window.state == qw.STATE_READY
    stats = window.stats_var.get()
    assert "错误 2 项" in stats and "警告 3 项" in stats and "涉及 4 行" in stats
    assert len(window.table.get_children()) == 5
    # First selected finding follows severity/line order: line 1 marker error.
    assert "第 1 行" in window.detail_header_var.get()
    assert "错误" in window.detail_header_var.get()
    assert window.source_text.get("1.0", "end").strip() == "Alice has 12 apples."
    evidence = window.evidence_text.get("1.0", "end")
    assert "残留标记" in evidence and "[LINE_001]" in evidence
    assert str(window.locate_btn.cget("state")) == "normal"
    assert str(window.edit_btn.cget("state")) == "normal"

    glossary = next(
        finding for finding in report.findings if finding.kind is QualityIssueType.GLOSSARY_MISS
    )
    window.table.selection_set(glossary.key)
    window._on_select()
    assert "术语未命中" in window.detail_header_var.get()
    assert "Magic Sword" in window.evidence_text.get("1.0", "end")
    assert "魔剑" in window.evidence_text.get("1.0", "end")
    assert window.source_text.get("1.0", "end").strip() == "Magic Sword appears."
    assert "前一句" in window.prev_text.get("1.0", "end") or "第 2 行" in window.prev_text.get(
        "1.0", "end"
    )
    assert window.next_text.get("1.0", "end").strip() != "（无）"

    window.chapter_var.set("ch2")
    window._on_filter_change()
    assert len(window.table.get_children()) == 2
    window.type_var.set("译文重复")
    window._on_filter_change()
    assert len(window.table.get_children()) == 1
    window.search_var.set("Another")
    window._on_filter_change()
    assert len(window.table.get_children()) == 1
    window.search_var.set("不存在的关键词")
    window._on_filter_change()
    assert window.table.get_children() == ()
    assert "选择一条问题" in window.detail_header_var.get()
    assert str(window.locate_btn.cget("state")) == "disabled"

    window.chapter_var.set("全部章节")
    window.type_var.set("全部类型")
    window.search_var.set("")
    window._on_filter_change()
    assert len(window.table.get_children()) == 5
    window.close()


@requires_display
def test_unknown_language_is_shown_as_unconfirmed(root):
    snapshot = _snapshot([ReviewRow("row-0", 0, "ch1", "Untranslated line.", "", language="")])
    report = _report_for(snapshot)
    window, _calls = _make_window(root, _Context(identity=report.identity))
    window.show_result(1, snapshot, report)
    assert "语言待确认" in window.detail_header_var.get()
    window.close()


@requires_display
def test_reverse_order_callbacks_only_show_latest_generation(root):
    from src.ui import quality_window as qw

    snap_a = _snapshot(_rows(("Source A line.", "")), session_id="a")
    snap_b = _snapshot(_rows(("Source B line.", "")), session_id="b")
    report_a = _report_for(snap_a)
    report_b = _report_for(snap_b)
    context = _Context(identity=report_b.identity)
    window, _calls = _make_window(root, context)

    window.show_result(2, snap_b, report_b)
    assert window.source_text.get("1.0", "end").strip() == "Source B line."
    # Older generation arriving late is ignored.
    window.show_result(1, snap_a, report_a)
    assert window.source_text.get("1.0", "end").strip() == "Source B line."

    window.show_checking(3)
    assert window.state == qw.STATE_CHECKING
    assert str(window.cancel_btn.cget("state")) == "normal"
    window.show_result(2, snap_b, report_b)
    assert window.state == qw.STATE_CHECKING
    context.data["identity"] = report_a.identity
    window.show_result(3, snap_a, report_a)
    assert window.state == qw.STATE_READY
    assert window.source_text.get("1.0", "end").strip() == "Source A line."

    window.close()
    # Late callbacks after close must be harmless (no Tk errors).
    window.show_checking(4)
    window.show_result(4, snap_b, report_b)
    window.show_cancelled(5)
    window.show_error(6, "boom")


@requires_display
def test_cancel_error_and_stale_states_keep_report_view_only(root):
    from src.ui import quality_window as qw

    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")))
    report = _report_for(snapshot)
    context = _Context(identity=report.identity)
    window, _calls = _make_window(root, context)
    window.show_result(1, snapshot, report)

    window.show_cancelled(2)
    assert window.state == qw.STATE_CANCELLED
    assert "已取消" in window.state_var.get()
    assert len(window.table.get_children()) == 1
    assert str(window.locate_btn.cget("state")) == "disabled"

    window.show_result(3, snapshot, report)
    window.show_error(4, "disk error")
    assert window.state == qw.STATE_ERROR
    assert "disk error" in window.state_var.get()
    assert len(window.table.get_children()) == 1

    window.show_result(5, snapshot, report)
    context.data["identity"] = report.identity[:2] + (report.identity[2] + 1,) + report.identity[3:]
    window.refresh_context_state()
    assert window.state == qw.STATE_STALE
    assert "正文已编辑" in window.state_var.get()
    assert len(window.table.get_children()) == 1
    assert str(window.locate_btn.cget("state")) == "disabled"
    assert str(window.edit_btn.cget("state")) == "disabled"

    context.data["identity"] = report.identity[:4] + ("changed-rules",)
    window.refresh_context_state()
    assert window.state == qw.STATE_STALE
    assert "术语规则已变化" in window.state_var.get()
    window.close()


@requires_display
def test_locate_edit_and_notices(root):
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")))
    report = _report_for(snapshot)
    events = []
    locate_result = {"value": ("ok", "已定位到第 1 行")}

    def locate(row_id):
        events.append(("locate", row_id))
        return locate_result["value"]

    def edit(row_id):
        events.append(("edit", row_id))
        return ("ok", "已打开译文编辑器；保存后请重新检查。")

    window, _calls = _make_window(
        root, _Context(identity=report.identity), locate=locate, edit=edit
    )
    window.show_result(1, snapshot, report)
    window._locate_selected()
    assert events[-1] == ("locate", "row-0")
    assert "已定位" in window.notice_var.get()

    locate_result["value"] = ("missing", "正文已变化，请复检")
    window._locate_selected()
    assert "正文已变化，请复检" in window.notice_var.get()

    window._edit_selected()
    assert events[-1] == ("edit", "row-0")
    assert "已打开译文编辑器" in window.notice_var.get()
    window.close()


@requires_display
def test_export_runs_in_background_and_respects_privacy_flags(root, tmp_path):
    rules = (("zh", (GlossaryRule("Magic Sword", "魔剑", "zh"),)),)
    snapshot = _snapshot(
        _rows(
            ("Alice has 12 apples.", "Alice 有 10 个苹果。"),
            ("Magic Sword appears.", "魔法武器出现。"),
        ),
        rules=rules,
    )
    report = _report_for(snapshot)
    window, _calls = _make_window(root, _Context(identity=report.identity))
    window.show_result(1, snapshot, report)

    private_path = tmp_path / "private.json"
    window._start_export(str(private_path))
    assert _pump(root, lambda: private_path.exists() and "已导出" in window.notice_var.get())
    private_text = private_path.read_text(encoding="utf-8")
    assert "Alice has 12 apples." not in private_text
    assert "Magic Sword" not in private_text
    assert json.loads(private_text)["findings"]

    detailed_path = tmp_path / "detailed.json"
    window._start_export(str(detailed_path), include_content=True, include_rules=True)
    assert _pump(root, lambda: detailed_path.exists() and "已导出" in window.notice_var.get())
    detailed_text = detailed_path.read_text(encoding="utf-8")
    assert "Alice has 12 apples." in detailed_text
    assert "Magic Sword" in detailed_text
    assert "魔剑" in detailed_text
    window.close()


@requires_display
def test_export_cancel_leaves_no_file(root, tmp_path, monkeypatch):
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")))
    report = _report_for(snapshot)
    window, _calls = _make_window(root, _Context(identity=report.identity))
    window.show_result(1, snapshot, report)
    monkeypatch.setattr("src.ui.quality_window.filedialog.asksaveasfilename", lambda **kwargs: "")
    window._on_export()
    assert list(tmp_path.iterdir()) == []
    window.close()


@requires_display
def test_window_close_invokes_callback_and_returns_focus(root):
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")))
    report = _report_for(snapshot)
    closed = []
    focus_target = tk.Frame(root)
    focus_target.pack()
    window, _calls = _make_window(
        root, _Context(identity=report.identity), on_closed=lambda: closed.append(True)
    )
    window._focus_target = focus_target
    window.show_result(1, snapshot, report)
    window.close()
    root.update()
    assert closed == [True]
    assert not window.is_alive()


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _LocateTable:
    def __init__(self, values):
        self.values = values
        self.visible = list(values)
        self.selected = None
        self.focused = None
        self.seen = None
        self.scrolled = None

    def item(self, item, option=None):
        if option == "values":
            source, target = self.values[item]
            return ("", source, target, "", "")
        return None

    def reattach(self, item, parent, index):
        if item in self.visible:
            self.visible.remove(item)
        if index == "end":
            self.visible.append(item)
        else:
            self.visible.insert(int(index), item)

    def detach(self, item):
        if item in self.visible:
            self.visible.remove(item)

    def get_children(self):
        return tuple(self.visible)

    def selection_set(self, item):
        self.selected = item

    def focus(self, item):
        self.focused = item

    def see(self, item):
        self.seen = item

    def yview(self):
        return (0.25, 0.5)

    def yview_moveto(self, fraction):
        self.scrolled = fraction


def test_locate_row_switches_filter_temporarily_and_restores_order():
    window = MainWindow.__new__(MainWindow)
    window._all_items = ["i0", "i1"]
    window._hidden_items = set()
    window._manually_edited_items = set()
    window._row_values_cache = {"i0": ("src0", ""), "i1": ("src1", "已有译文")}
    window._review_filter_var = _Var("未翻译")
    window.translation_table = _LocateTable({"i0": ("src0", ""), "i1": ("src1", "已有译文")})
    window._document = SimpleNamespace(
        find_row_index=lambda row_id: {"row-0": 0, "row-1": 1}.get(row_id, -1)
    )
    window._table_adapter = SimpleNamespace(item_id=lambda index: ["i0", "i1"][index])
    statuses = []
    window.update_status = statuses.append
    window._quality_locate_restore = None

    MainWindow.apply_review_filter(window)
    assert window.translation_table.get_children() == ("i0",)
    assert "i1" in window._hidden_items

    code, message = MainWindow.locate_quality_row(window, "row-1")
    assert code == "switched"
    assert "定位到第 2 行" in message
    assert window._review_filter_var.get() == "全部"
    assert window._hidden_items == set()
    assert window.translation_table.selected == "i1"
    assert window.translation_table.seen == "i1"

    MainWindow._restore_quality_locate_filter(window)
    assert window._review_filter_var.get() == "未翻译"
    assert window.translation_table.get_children() == ("i0",)
    assert window.translation_table.scrolled == 0.25
    assert window._quality_locate_restore is None

    code, message = MainWindow.locate_quality_row(window, "missing-row")
    assert code == "missing"
    assert message == "正文已变化，请复检"


def test_sync_main_window_quality_entry_keeps_two_findings_for_one_row():
    from src.domain.project import TranslationProject

    project = TranslationProject(
        "p",
        "book.txt",
        "sha",
        "txt",
        "",
        ["Alice has 12 apples."],
        ["Alice 有 10 个苹果。[LINE_001]"],
    )
    table = Mock()
    onboarding = Mock()
    status = Mock()
    window = SimpleNamespace(
        _build_runtime_project=lambda: project,
        config_manager=SimpleNamespace(
            get_app_config=lambda: {"target_language": "中文"},
            get_glossary_rules=lambda _lang: (),
        ),
        _table_adapter=SimpleNamespace(item_id=lambda _index: "item-0"),
        translation_table=table,
        _review_filter_var=_Var("全部"),
        apply_review_filter=lambda: None,
        update_status=status,
        onboarding=onboarding,
    )
    report = MainWindow.run_quality_check(window)
    kinds = {finding.kind for finding in report.findings}
    assert kinds == {
        QualityIssueType.NUMBER_MISMATCH,
        QualityIssueType.INTERNAL_MARKER,
    }
    assert len(report.findings) == 2
    assert window._quality_issue_items == {"item-0"}
    assert window._quality_last_result is not None
    onboarding.notify.assert_called_once_with("quality_check_run", issue_count=1)
    assert "质检发现 1 行问题" in status.call_args.args[0]
    table.selection_set.assert_called_once_with("item-0")


@requires_display
def test_disposition_buttons_update_state_and_recover(root):
    from src.application.quality_session import (
        DISPOSITION_ACKNOWLEDGED,
        DISPOSITION_IGNORED,
        DISPOSITION_OPEN,
        MemoryDispositionStore,
    )

    clock = lambda: "2026-12-15T00:00:00Z"  # noqa: E731
    store = MemoryDispositionStore(clock=clock)
    session = QualitySession(clock=clock, store=store)
    snapshot = _snapshot(
        _rows(
            ("Alice has 12 apples.", "Alice 有 10 个苹果。"),
            ("Missing translation.", ""),
        )
    )
    report = session.inspect(snapshot)
    current = {"report": report}

    window_ref = {}

    def apply_disposition(key, disposition, expected_revision):
        try:
            session.set_disposition(
                key,
                disposition,
                expected_revision=expected_revision,
                snapshot=snapshot,
                report=current["report"],
            )
        except Exception as exc:  # noqa: BLE001
            return (False, str(exc))
        updated = session.report or current["report"]
        current["report"] = updated
        window_ref["window"].show_result(1, snapshot, updated, preserve_selection=True)
        return (
            True,
            {
                DISPOSITION_IGNORED: "已忽略此项",
                DISPOSITION_ACKNOWLEDGED: "已标记为已确认",
                DISPOSITION_OPEN: "已恢复为待处理",
            }[disposition],
        )

    window, _calls = _make_window(
        root,
        _Context(identity=report.identity),
        set_disposition=apply_disposition,
    )
    window_ref["window"] = window
    window.show_result(1, snapshot, report)
    first_key = window.table.selection()[0]
    assert str(window.ignore_btn.cget("state")) == "normal"
    assert str(window.ack_btn.cget("state")) == "normal"

    window._toggle_ignore()
    assert window.table.selection() == (first_key,)
    updated = current["report"]
    finding = next(item for item in updated.findings if item.key == first_key)
    assert finding.state == DISPOSITION_IGNORED
    assert "已忽略 1 项" in window.stats_var.get()
    assert window.ignore_btn.cget("text") == "撤销忽略"
    assert "已忽略此项" in window.notice_var.get()

    window._toggle_ignore()
    updated = current["report"]
    finding = next(item for item in updated.findings if item.key == first_key)
    assert finding.state == DISPOSITION_OPEN
    assert "已忽略 0 项" in window.stats_var.get()
    assert window.ignore_btn.cget("text") == "忽略此项"
    assert "已恢复为待处理" in window.notice_var.get()

    window._toggle_acknowledge()
    updated = current["report"]
    finding = next(item for item in updated.findings if item.key == first_key)
    assert finding.state == DISPOSITION_ACKNOWLEDGED
    assert "已确认 1 项" in window.stats_var.get()
    assert window.ack_btn.cget("text") == "恢复待处理"
    window.close()


@requires_display
def test_unresolved_filter_selects_next_then_clears_when_all_ignored(root):
    from src.application.quality_session import MemoryDispositionStore

    clock = lambda: "2026-12-15T00:00:00Z"  # noqa: E731
    store = MemoryDispositionStore(clock=clock)
    session = QualitySession(clock=clock, store=store)
    snapshot = _snapshot(
        _rows(
            ("First missing line.", ""),
            ("Second missing line.", ""),
        )
    )
    report = session.inspect(snapshot)
    current = {"report": report}
    window_ref = {}

    def apply_disposition(key, disposition, expected_revision):
        session.set_disposition(
            key,
            disposition,
            expected_revision=expected_revision,
            snapshot=snapshot,
            report=current["report"],
        )
        updated = session.report or current["report"]
        current["report"] = updated
        window_ref["window"].show_result(1, snapshot, updated, preserve_selection=True)
        return (True, "")

    window, _calls = _make_window(
        root,
        _Context(identity=report.identity),
        set_disposition=apply_disposition,
    )
    window_ref["window"] = window
    window.unresolved_only_var.set(True)
    window.show_result(1, snapshot, report)
    assert len(window.table.get_children()) == 2
    first_key = window.table.selection()[0]
    second_key = next(finding.key for finding in report.findings if finding.key != first_key)

    window._toggle_ignore()
    assert len(window.table.get_children()) == 1
    assert window.table.selection() == (second_key,)
    assert "第 2 行" in window.detail_header_var.get()

    window._toggle_ignore()
    assert window.table.get_children() == ()
    assert "选择一条问题" in window.detail_header_var.get()
    assert window.state == "empty"
    assert "未发现问题" in window.state_var.get()
    assert "已忽略 2 项" in window.state_var.get()
    window.close()


@requires_display
def test_session_only_disposition_note_is_shown(root):
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")))
    report = _report_for(snapshot)
    context = _Context(identity=report.identity)
    context.data["disposition_persistent"] = False
    window, _calls = _make_window(root, context)
    window.show_result(1, snapshot, report)
    assert "仅在本次会话有效" in window.state_var.get()
    window.close()


def test_main_window_set_disposition_persists_to_review_sqlite(tmp_path):
    from src.application.quality_session import QualitySession, ReviewRow, ReviewSnapshot
    from src.infrastructure.review_store import SqliteReviewDispositionStore

    book_id = "c" * 32
    snapshot = ReviewSnapshot(
        book_id=book_id,
        session_id="sess-1",
        document_version=1,
        language="中文",
        rows=(
            ReviewRow(
                "row-0",
                0,
                "ch1",
                "Alice has 12 apples.",
                "Alice 有 10 个苹果。",
                "zh",
            ),
        ),
    )
    report = QualitySession(clock=lambda: "2026-12-15T00:00:00Z").inspect(snapshot)
    finding = report.findings[0]
    window = MainWindow.__new__(MainWindow)
    window._quality_last_result = (3, snapshot, report)
    window._quality_window = None
    window._quality_memory_store = None
    window._quality_persistent_store = None
    window.storage_paths = SimpleNamespace(books_dir=tmp_path / "books")
    window._document = SimpleNamespace(
        find_row_index=lambda row_id: 0 if row_id == "row-0" else -1,
        row_count=1,
    )
    window._table_adapter = SimpleNamespace(item_id=lambda _index: "item-0")
    window.translation_table = Mock()
    window._review_filter_var = _Var("质检问题")
    window._quality_issue_items = None
    window.apply_review_filter = lambda: None
    window.update_status = Mock()
    window.root = object()

    ok, message = MainWindow.set_quality_disposition(
        window, finding.key, "ignored", finding.disposition_revision
    )
    assert ok, message
    assert "已忽略" in message
    stored = SqliteReviewDispositionStore(tmp_path / "books" / "review")
    records = stored.list_for_book(book_id)
    assert len(records) == 1
    assert records[0].disposition == "ignored"
    assert window._quality_last_result[2].findings[0].state == "ignored"

    ok, message = MainWindow.set_quality_disposition(window, finding.key, "open", 1)
    assert ok
    assert stored.list_for_book(book_id) == []
    assert window._quality_last_result[2].findings[0].state == "open"


@requires_display
@pytest.mark.parametrize("action", ["ignore_btn", "ack_btn"])
def test_last_processed_finding_can_be_restored_after_filter_change(root, action):
    snapshot = _snapshot(_rows(("one", "")))
    session = QualitySession()
    report = session.inspect(snapshot)

    def change(key, state, revision):
        session.set_disposition(key, state, expected_revision=revision)
        window.show_result(1, snapshot, session.report, preserve_selection=True)
        return True, ""

    window, _ = _make_window(root, _Context(identity=report.identity), set_disposition=change)
    try:
        window.unresolved_only_var.set(True)
        window.show_result(1, snapshot, report)
        button = getattr(window, action)
        button.invoke()
        assert window.table.get_children() == ()
        window.unresolved_only_var.set(False)
        window._on_filter_change()
        assert str(button.cget("state")) == "normal"
        button.invoke()
        assert session.report.issue_count == 1
    finally:
        window.close()


@requires_display
def test_stale_context_rechecked_at_action_time(root):
    snapshot = _snapshot(_rows(("one", "")))
    report = _report_for(snapshot)
    context = _Context(identity=report.identity)
    edit, write = Mock(return_value=None), Mock(return_value=(True, ""))
    window, _ = _make_window(root, context, edit=edit, set_disposition=write)
    try:
        window.show_result(1, snapshot, report)
        context.data["identity"] = ("other", *report.identity[1:])
        window.edit_btn.invoke()
        window.ignore_btn.invoke()
        edit.assert_not_called()
        write.assert_not_called()
        assert window.state == "stale"
    finally:
        window.close()


def test_export_content_and_rule_choices_are_independent():
    snapshot = _snapshot(
        _rows(("Magic Sword 12345", "译文 67890")),
        rules=(("zh", (GlossaryRule("Magic Sword", "独有词条", "zh"),)),),
    )
    report = _report_for(snapshot)
    content = json.dumps(report.to_export_dict(include_content=True), ensure_ascii=False)
    rules = json.dumps(report.to_export_dict(include_rules=True), ensure_ascii=False)
    assert "12345" in content and "独有词条" not in content
    assert "独有词条" in rules and "12345" not in rules and "67890" not in rules


def _acceptance_window():
    from src.application.translation_document import TranslationDocument

    window = MainWindow.__new__(MainWindow)
    window._document = TranslationDocument()
    window._document.replace(["first", "second"], ["", ""])
    window.config_manager = SimpleNamespace(
        get_app_config=lambda: {"target_language": "中文"}, get_glossary_rules=lambda lang: ()
    )
    window.file_importer = SimpleNamespace(session=SimpleNamespace(session_id="first"))
    window._table_adapter = SimpleNamespace(item_id=lambda i: f"i{i}")
    window.translation_table = Mock()
    window._review_filter_var = _Var("全部")
    window._quality_pending_changed_rows = set()
    window.apply_review_filter = Mock()
    window.update_status = Mock()
    window.root = object()
    return window


def test_quality_refresh_respects_user_filter_and_position():
    window = _acceptance_window()
    window.run_quality_check()
    window._review_filter_var.set("全部")
    window.translation_table.reset_mock()
    window._document.update_target(0, "译文")
    window._on_quality_row_indices_changed([0])
    assert window._quality_issue_items == {"i1"}
    assert window._review_filter_var.get() == "全部"
    window.translation_table.selection_set.assert_not_called()
    window.translation_table.see.assert_not_called()


@pytest.mark.parametrize("change", ["document", "session", "rules", "language"])
def test_quality_outcome_does_not_apply_to_changed_context(change):
    window = _acceptance_window()
    snapshot = window._capture_quality_snapshot()
    report = _report_for(snapshot)
    window._quality_last_result = None
    window._quality_check_generation = 1
    window._quality_checking = True
    window._quality_check_runner = SimpleNamespace(
        latest_pending=False,
        take_latest=lambda: SimpleNamespace(
            generation=1, snapshot=snapshot, report=report, cancelled=False
        ),
    )
    if change == "document":
        window._document.update_target(0, "已编辑")
    if change == "session":
        window.file_importer.session.session_id = "new"
    if change == "language":
        window.config_manager.get_app_config = lambda: {"target_language": "ru"}
    if change == "rules":
        window.config_manager.get_glossary_rules = lambda lang: (
            GlossaryRule("first", "第一", "zh"),
        )
    window._poll_quality_check()
    assert window._quality_last_result is None
    window.apply_review_filter.assert_not_called()
    assert not window._quality_checking


def test_invalid_glossary_does_not_silently_clear_checks():
    window = _acceptance_window()
    window._effective_glossary_rules = Mock(side_effect=OSError("read error"))
    assert window.run_quality_check() is None
    assert "失败" in window.update_status.call_args.args[0]
    window.apply_review_filter.assert_not_called()


def test_quality_first_run_and_incremental_only_scan_findings_once(monkeypatch):
    from src.application.quality_session import ReviewReport

    window = _acceptance_window()
    counter = Mock(wraps=ReviewReport.highlight_row_ids.fget)
    monkeypatch.setattr(ReviewReport, "highlight_row_ids", property(counter))
    window.run_quality_check()
    assert counter.call_count <= 1


def test_quality_incremental_rule_add_remove_and_language_annotation():
    window = _acceptance_window()
    window._document.update_target(0, "一种译文", target_language="zh")
    window.run_quality_check()

    def misses():
        return [
            f.line_index
            for f in window._quality_last_result[2].findings
            if f.kind == QualityIssueType.GLOSSARY_MISS
        ]

    assert not misses()
    window.config_manager.get_glossary_rules = (
        lambda lang: (GlossaryRule("first", "第一", "zh"),) if lang == "zh" else ()
    )
    window._on_quality_rules_changed()
    assert misses() == [0]
    window.config_manager.get_glossary_rules = lambda lang: ()
    window._on_quality_rules_changed()
    assert not misses()
    window.config_manager.get_glossary_rules = (
        lambda lang: (GlossaryRule("first", "первый", "ru"),) if lang == "ru" else ()
    )
    assert window._document.annotate_target_language(0, "ru", overwrite=True)
    window._schedule_save_to_target = Mock()
    window._accept_metadata_result(
        SimpleNamespace(book_id="test"),
        SimpleNamespace(
            operation_id="annotate",
            rows=(SimpleNamespace(index=0),),
            row_indices=(0,),
            skipped=0,
            conflicts=0,
            journal_error=None,
        ),
        "标注",
    )
    # Russian auto matching is deliberately a manual review, not a hard miss.
    assert [
        (f.line_index, f.language)
        for f in window._quality_last_result[2].findings
        if f.kind == QualityIssueType.GLOSSARY_REVIEW
    ] == [(0, "ru")]


def test_stale_report_refuses_disposition_after_edit():
    window = _acceptance_window()
    finding = window.run_quality_check().findings[0]
    window._document.update_target(0, "已编辑")
    ok, message = window.set_quality_disposition(finding.key, "ignored", 0)
    assert not ok and "过期" in message
    assert not window._quality_memory_store.list_for_book("")


@requires_display
def test_live_check_retry_and_cancel_survives_panel_reopen(root):
    window = _acceptance_window()
    window.root = root
    window._effective_glossary_rules = Mock(side_effect=OSError("read error"))
    panel = window.open_quality_window()
    try:
        assert panel.state == "error"
        assert str(panel.recheck_btn.cget("state")) == "normal"
        window._effective_glossary_rules = lambda lang: ()
        panel.recheck_btn.invoke()
        assert _pump(root, lambda: panel.state == "ready")
        assert len(panel.table.get_children()) == 2
        panel.recheck_btn.invoke()
        panel.cancel_btn.invoke()
        panel.close()
        panel = window.open_quality_window()
        assert panel.state == "cancelled"
        assert str(panel.ignore_btn.cget("state")) == "disabled"
        panel.recheck_btn.invoke()
        assert _pump(root, lambda: panel.state == "ready")
        window._document.update_target(0, "已编辑")
        window._on_quality_row_indices_changed([0])
        assert _pump(root, lambda: len(panel.table.get_children()) == 1 and panel.state == "ready")
    finally:
        window._reset_quality_state_for_document_change()


@requires_display
def test_long_book_name_keeps_quality_actions_visible(root):
    panel, _ = _make_window(root, _Context(book_label="很长的书名" * 25))
    try:
        panel.window.wm_transient("")
        panel.window.geometry("720x520")
        panel.window.deiconify()
        root.update()
        for control in (
            panel.recheck_btn,
            panel.export_btn,
            panel.search_entry,
            panel.table,
            panel.ack_btn,
        ):
            assert control.winfo_ismapped()
            assert (
                control.winfo_rooty() + control.winfo_height()
                <= panel.window.winfo_rooty() + panel.window.winfo_height()
            )
    finally:
        panel.close()


@requires_display
@pytest.mark.parametrize("switch_book", [False, True])
def test_live_disposition_runs_off_tk_and_never_replaces_another_book(
    root, tmp_path, monkeypatch, switch_book
):
    import threading

    from src.infrastructure.review_store import SqliteReviewDispositionStore

    window = _acceptance_window()
    window.file_importer.session.book_id = "book1"
    window.storage_paths = SimpleNamespace(books_dir=tmp_path)
    window.root = root
    panel = window.open_quality_window()
    saved = threading.Event()
    release = threading.Event()
    ui_thread = threading.get_ident()
    write = SqliteReviewDispositionStore.set

    def delayed_write(*args, **kwargs):
        assert threading.get_ident() != ui_thread
        assert release.wait(3)
        result = write(*args, **kwargs)
        saved.set()
        return result

    monkeypatch.setattr(SqliteReviewDispositionStore, "set", delayed_write)
    try:
        panel.recheck_btn.invoke()
        assert _pump(root, lambda: panel.state == "ready")
        panel.ignore_btn.invoke()
        assert str(panel.ignore_btn.cget("state")) == "disabled"
        assert str(panel.recheck_btn.cget("state")) == "disabled"
        if switch_book:
            window._reset_quality_state_for_document_change()
            window.file_importer.session.book_id = "book2"
            panel = window.open_quality_window()
            panel.recheck_btn.invoke()
            assert _pump(root, lambda: panel.state == "ready")
        release.set()
        assert _pump(
            root, lambda: saved.is_set() and not getattr(window, "_quality_write_pending", None)
        )
        store = SqliteReviewDispositionStore(tmp_path / "review")
        assert len(store.list_for_book("book1")) == 1
        assert store.list_for_book("book2") == []
        assert window._quality_last_result[2].ignored_count == int(not switch_book)
        assert str(panel.recheck_btn.cget("state")) == "normal"
        if not switch_book:
            r = store.list_for_book("book1")[0]
            write(
                store,
                "book1",
                r.row_id,
                r.kind,
                r.evidence_hash,
                "acknowledged",
                expected_revision=1,
            )
            panel.ignore_btn.invoke()
            assert _pump(root, lambda: "其他窗口" in panel.notice_var.get())
            assert window._quality_last_result[2].acknowledged_count == 1
    finally:
        release.set()
        window._reset_quality_state_for_document_change()


@requires_display
def test_chunked_report_respects_selection_made_during_render(root):
    snapshot = _snapshot(_rows(*[(f"line {i}", "") for i in range(450)]))
    report = _report_for(snapshot)
    panel, _ = _make_window(root, _Context(identity=report.identity))
    try:
        panel.show_result(1, snapshot, report)
        assert 2 < len(panel.table.get_children()) < len(report.findings)
        choice = panel.table.get_children()[2]
        panel.table.selection_set(choice)
        assert _pump(root, lambda: panel._render_after_id is None)
        assert panel.table.selection() == (choice,)
    finally:
        panel.close()


def test_batch_only_rechecks_rows_accepted_into_the_document():
    from tests.test_glossary_audit_completion import controller

    window = _acceptance_window()
    batch = controller("full")
    window._document = batch._document
    window._document.update_target(0, "人工译文", manually_edited=True)
    window.run_quality_check()
    batch._on_document_rows_changed = Mock(wraps=window._on_quality_row_indices_changed)
    assert batch._apply_to_document({0: "machine"}) == {}
    batch._on_document_rows_changed.assert_not_called()
    assert batch._apply_to_document({1: "译文 12"}) == {1: "译文 12"}
    batch._on_document_rows_changed.assert_called_once_with((1,))
    assert window._document.row(0).target == "人工译文"
    assert window._quality_issue_items == {"i1"}


@requires_display
def test_retranslate_selected_rows_forwards_all_selected_keys(root):
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。[LINE_001]")))
    report = _report_for(snapshot)
    captured: list[tuple[str, ...]] = []

    def plan(keys):
        captured.append(tuple(keys))
        return True, "已开始定向重译：1 行"

    panel, _ = _make_window(
        root,
        _Context(identity=report.identity),
        initial_result=(1, snapshot, report),
        plan_retranslation=plan,
    )
    try:
        keys = tuple(panel.table.get_children())
        assert len(keys) == 2
        panel.table.selection_set(keys)
        assert str(panel.retranslate_btn.cget("state")) == "normal"
        panel.retranslate_btn.invoke()
        assert len(captured) == 1
        assert set(captured[0]) == set(keys)
        assert "已开始定向重译" in panel.notice_var.get()
    finally:
        panel.close()
