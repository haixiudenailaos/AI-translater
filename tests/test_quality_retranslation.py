"""Q3 targeted quality retranslation planning, dispatch and reporting tests."""

from __future__ import annotations

from types import SimpleNamespace

from src.application.quality_review import QualitySeverity
from src.application.quality_session import (
    DISPOSITION_IGNORED,
    MemoryDispositionStore,
    QualitySession,
    ReviewRow,
    ReviewSnapshot,
    retranslation_plan_text,
)
from src.application.translation_document import TranslationDocument
from src.domain.glossary import GlossaryRule
from src.ui.main_window import MainWindow


def _snapshot_with_rules(rows: list[ReviewRow], **kwargs) -> ReviewSnapshot:
    rules = (
        (
            "zh",
            (
                GlossaryRule("Hero", "英雄", "zh"),
                GlossaryRule("Magic Sword", "魔剑", "zh"),
            ),
        ),
        (
            "en",
            (GlossaryRule("Hero", "Erin", "en"),),
        ),
    )
    return ReviewSnapshot(
        book_id=kwargs.get("book_id", "book-1"),
        session_id=kwargs.get("session_id", "sess-1"),
        document_version=kwargs.get("document_version", 1),
        language=kwargs.get("language", "中文"),
        rows=tuple(rows),
        rules_by_language=kwargs.get("rules_by_language", rules),
    )


def _finding_keys(report, row_id: str) -> list[str]:
    return [finding.key for finding in report.findings if finding.row_id == row_id]


def test_plan_deduplicates_rows_groups_languages_and_skips_defaults():
    rows = [
        ReviewRow(
            "row-0", 0, "ch1", "Alice has 12 apples.", "Alice 有 10 个苹果。[LINE_001]", "zh"
        ),
        ReviewRow("row-1", 1, "ch1", "Manual line.", "Manual 10", "zh", manually_edited=True),
        ReviewRow("row-2", 2, "ch1", "Hero 10", "未知 10", ""),
        ReviewRow("row-3", 3, "ch1", "Hero arrived.", "Hero arrived.", "en"),
        ReviewRow("row-4", 4, "ch1", "Hero arrived.", "伊万", "zh"),
    ]
    snapshot = _snapshot_with_rules(rows)
    store = MemoryDispositionStore()
    session = QualitySession(store=store)
    report = session.inspect(snapshot)
    # row-1 gets a selected issue despite being manually edited.
    row0_keys = _finding_keys(report, "row-0")
    assert len(row0_keys) == 2  # number + marker
    row1_findings = [f for f in report.findings if f.row_id == "row-1"]
    assert row1_findings
    row2_findings = [f for f in report.findings if f.row_id == "row-2"]
    assert row2_findings
    row3_keys = _finding_keys(report, "row-3")
    assert row3_keys
    # Make row-4 only INFO by using glossary review? Use an ignored warning to test handled.
    row4_findings = [f for f in report.findings if f.row_id == "row-4"]
    assert row4_findings
    ignored_key = row4_findings[0].key
    session.set_disposition(ignored_key, DISPOSITION_IGNORED, expected_revision=0)
    report = session.report
    assert report is not None

    selected = [
        *row0_keys,
        row1_findings[0].key,
        row2_findings[0].key,
        *row3_keys,
        ignored_key,
        "stale-key",
    ]
    plan = session.plan_retranslation(snapshot, selected)
    assert plan.selected_item_count == len(selected)
    assert plan.effective_rows == 2  # row-0 once (deduped) + row-3
    assert plan.languages == ("en", "zh")
    assert [len(group.targets) for group in plan.groups] == [1, 1]
    assert len(plan.skipped_manual) == 1
    assert len(plan.skipped_unknown_language) == 1
    assert len(plan.skipped_handled) == 1
    assert plan.skipped_stale_keys == ("stale-key",)
    assert plan.skipped_empty == ()
    assert plan.skipped_info == ()
    assert plan.estimated_input_tokens > 0
    assert plan.estimated_output_tokens > 0
    text = retranslation_plan_text(plan)
    assert "Alice has 12 apples." not in text
    assert "有效 2 行" in text
    assert "英语 1 行" in text and "中文 1 行" in text


def test_plan_info_only_and_info_plus_actionable_behavior():
    rows = [
        ReviewRow("row-0", 0, "ch1", "Hero arrived.", "Ивана", "ru"),
        ReviewRow("row-1", 1, "ch1", "Hero arrived.", "Ивана", "ru"),
    ]
    rules = (("ru", (GlossaryRule("Hero", "Иван", "ru"),)),)
    snapshot = ReviewSnapshot(
        book_id="book-1",
        session_id="sess-1",
        document_version=1,
        language="ru",
        rows=tuple(rows),
        rules_by_language=rules,
    )
    session = QualitySession()
    report = session.inspect(snapshot)
    row0 = [f for f in report.findings if f.row_id == "row-0"]
    assert row0 and all(f.severity is QualitySeverity.INFO for f in row0)
    plan = session.plan_retranslation(snapshot, [row0[0].key])
    assert plan.effective_rows == 0
    assert len(plan.skipped_info) == 1
    assert "INFO" in retranslation_plan_text(plan)

    # Selecting an INFO item and an actionable item on the same row includes it once.
    rows2 = [ReviewRow("row-0", 0, "ch1", "Alice has 12 apples.", "Alice 有 10 个苹果。", "zh")]
    snapshot2 = _snapshot_with_rules(rows2, rules_by_language=())
    session2 = QualitySession()
    report2 = session2.inspect(snapshot2)
    keys = _finding_keys(report2, "row-0")
    assert len(keys) == 1
    plan2 = session2.plan_retranslation(snapshot2, [keys[0], "missing-key"])
    assert plan2.effective_rows == 1
    assert plan2.skipped_stale_keys == ("missing-key",)


class _FakeController:
    def __init__(self, document: TranslationDocument, *, commit_map=None, skipped=()):
        self.is_translating = False
        self.calls: list[dict[str, object]] = []
        self._document = document
        self._commit_map = commit_map or {}
        self._skipped_write_indices = set(skipped)

    def retranslate_indices(self, indices, run_label="term_recheck", *, target_language=None):
        indices = tuple(indices)
        self.calls.append(
            {
                "indices": indices,
                "run_label": run_label,
                "target_language": target_language,
            }
        )
        for index in indices:
            replacement = self._commit_map.get(index)
            if replacement is not None:
                self._document.update_target(index, replacement)
        return True


def _window_with_snapshot(monkeypatch, document, snapshot_factory, controller):
    window = MainWindow.__new__(MainWindow)
    window.root = SimpleNamespace(after=lambda _ms, fn, *args: fn(*args))
    window.config_manager = SimpleNamespace(
        is_api_configured=lambda: True,
        get_app_config=lambda: {"target_language": "中文"},
    )
    window._document = document
    window.translation_controller = controller
    window.translator = SimpleNamespace(call_if_initialized=lambda _name: None)
    window.update_status = lambda _message: None
    window._quality_checking = False
    window._quality_interruption = None
    window._quality_retranslation_busy = False
    window._quality_retranslation_plan = None
    window._quality_retranslation_queue = []
    window._quality_retranslation_active = None
    window._quality_retranslation_results = None
    window._quality_retranslation_identity = None
    window._last_quality_retranslation_report = None
    window._quality_memory_store = MemoryDispositionStore()
    current_snapshot = snapshot_factory()
    window._quality_last_result = (1, current_snapshot, QualitySession().inspect(current_snapshot))
    window._quality_context_state = lambda _snapshot=None: {
        "loading": False,
        "identity": snapshot_factory().identity,
    }
    monkeypatch.setattr(
        MainWindow,
        "_capture_quality_snapshot",
        lambda _self: snapshot_factory(),
        raising=False,
    )
    return window


def _set_row_identity(
    document: TranslationDocument, index: int, row_id: str, language: str = ""
) -> None:
    document._rows[index].row_id = row_id
    document._rows[index].target_language = language
    document._index_rows()


def test_main_window_serial_dispatch_and_recheck(monkeypatch):
    rows = [
        ReviewRow("row-0", 0, "ch1", "Alice has 12 apples.", "Alice 有 10 个苹果。", "zh"),
        ReviewRow("row-1", 1, "ch1", "Bob has 7 pears.", "Bob 有 8 个梨。", "en"),
    ]
    document = TranslationDocument()
    document.replace([r.source for r in rows], [r.target for r in rows])
    _set_row_identity(document, 0, "row-0", "zh")
    _set_row_identity(document, 1, "row-1", "en")

    def snapshot_factory():
        return _snapshot_with_rules(
            [
                ReviewRow(
                    "row-0",
                    0,
                    "ch1",
                    document.row(0).source,
                    document.row(0).target,
                    "zh",
                ),
                ReviewRow(
                    "row-1",
                    1,
                    "ch1",
                    document.row(1).source,
                    document.row(1).target,
                    "en",
                ),
            ],
            rules_by_language=(),
        )

    controller = _FakeController(
        document, commit_map={0: "Alice 有 12 个苹果。", 1: "Bob 有 7 个梨。"}
    )
    window = _window_with_snapshot(monkeypatch, document, snapshot_factory, controller)
    snapshot = snapshot_factory()
    report = QualitySession().inspect(snapshot)
    keys = [f.key for f in report.findings]
    assert len(keys) == 2
    confirmations: list[str] = []
    monkeypatch.setattr(
        "src.ui.main_window.messagebox.askyesno",
        lambda _title, text, **kwargs: confirmations.append(text) or True,
    )
    info: list[str] = []
    monkeypatch.setattr(
        "src.ui.main_window.messagebox.showinfo",
        lambda _title, text, **kwargs: info.append(text),
    )
    ok, message = window.plan_quality_retranslation(keys)
    assert ok, message
    assert confirmations and "定向重译预览" in confirmations[0]
    # First language group dispatched serially: en (sorted) then zh.
    assert len(controller.calls) == 1
    assert controller.calls[0]["run_label"] == "quality_recheck"
    assert controller.calls[0]["target_language"] == "en"
    first_result = SimpleNamespace(failed_indices=(), is_cancelled=False, is_failed=False)
    window._record_translation_usage(first_result, "quality_recheck")
    assert len(controller.calls) == 2
    assert controller.calls[1]["target_language"] == "zh"
    second_result = SimpleNamespace(failed_indices=(), is_cancelled=False, is_failed=False)
    window._record_translation_usage(second_result, "quality_recheck")
    report_data = window._last_quality_retranslation_report
    assert report_data is not None
    assert len(report_data["resolved"]) == 2
    assert report_data["still_issues"] == []
    assert report_data["failed"] == []
    assert report_data["conflict_skipped"] == []
    assert info and "已解决 2 行" in info[-1]


def test_main_window_cancel_stops_remaining_language_groups(monkeypatch):
    rows = [
        ReviewRow("row-0", 0, "ch1", "Alice has 12 apples.", "Alice 有 10 个苹果。", "zh"),
        ReviewRow("row-1", 1, "ch1", "Bob has 7 pears.", "Bob 有 8 个梨。", "en"),
    ]
    document = TranslationDocument()
    document.replace([r.source for r in rows], [r.target for r in rows])
    _set_row_identity(document, 0, "row-0", "zh")
    _set_row_identity(document, 1, "row-1", "en")

    def snapshot_factory():
        return _snapshot_with_rules(
            [
                ReviewRow("row-0", 0, "ch1", document.row(0).source, document.row(0).target, "zh"),
                ReviewRow("row-1", 1, "ch1", document.row(1).source, document.row(1).target, "en"),
            ],
            rules_by_language=(),
        )

    controller = _FakeController(document)
    window = _window_with_snapshot(monkeypatch, document, snapshot_factory, controller)
    report = QualitySession().inspect(snapshot_factory())
    keys = [f.key for f in report.findings]
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", lambda *a, **k: None)
    ok, _message = window.plan_quality_retranslation(keys)
    assert ok
    assert len(controller.calls) == 1
    cancelled = SimpleNamespace(failed_indices=(), is_cancelled=True, is_failed=False)
    window._record_translation_usage(cancelled, "quality_recheck")
    # Remaining language group was never dispatched.
    assert len(controller.calls) == 1
    report_data = window._last_quality_retranslation_report
    assert report_data is not None
    assert len(report_data["cancelled"]) == 2
    assert report_data["resolved"] == []


def test_controller_quality_recheck_deduplicates_and_passes_language():
    from unittest.mock import patch

    from src.ui.translation_controller import TranslationController

    controller = TranslationController.__new__(TranslationController)
    controller.is_translating = False
    controller.root = object()
    controller.config_manager = SimpleNamespace(is_api_configured=lambda: True)
    controller.open_settings = lambda: None
    controller._document = TranslationDocument()
    controller._document.replace(["one", "", "three"], ["old", "", "manual"])
    controller.get_table_data = lambda: (_ for _ in ()).throw(
        AssertionError("sparse retranslation must not copy every table row")
    )
    controller._confirm_preflight = lambda action: True
    controller.start_btn = SimpleNamespace(config=lambda **_kwargs: None)
    controller.translate_btn = controller.start_btn
    controller.retranslate_btn = controller.start_btn
    controller.continue_btn = controller.start_btn
    controller.stop_btn = controller.start_btn
    controller._continue_missing_indices = []
    controller._continue_start_line = 0
    controller._current_run_id = None
    controller._current_mode = None
    controller.status_updater = lambda _message: None
    controller._run_context_policies = {}
    begin_calls: list[tuple[str, dict[str, object]]] = []

    def begin(mode, **kwargs):
        begin_calls.append((mode, kwargs))
        controller._current_mode = mode
        return "run-1"

    controller._begin_run = begin
    controller._start_liveness_ticker = lambda _message: None
    controller._translate_worker = lambda _content, _run_id: None
    started: list[tuple[str, object]] = []

    class _Thread:
        daemon = False

        def __init__(self, *, target, args):
            started.append((target, args))

        def start(self):
            started.append(("started", None))

    with patch("src.ui.translation_controller.threading.Thread", _Thread):
        assert controller.retranslate_indices(
            [2, 0, 2], run_label="quality_recheck", target_language="en"
        )
    assert begin_calls == [("quality_recheck", {"target_language": "en", "write_indices": [2, 0]})]
    assert controller._continue_missing_indices == [2, 0]
    assert started and started[0][1] == ("three\none", "run-1")


def test_main_window_reports_still_issues_and_conflict_skips(monkeypatch):
    rows = [
        ReviewRow("row-0", 0, "ch1", "Alice has 12 apples.", "Alice 有 10 个苹果。", "zh"),
    ]
    document = TranslationDocument()
    document.replace([r.source for r in rows], [r.target for r in rows])
    _set_row_identity(document, 0, "row-0", "zh")

    def snapshot_factory():
        return _snapshot_with_rules(
            [ReviewRow("row-0", 0, "ch1", document.row(0).source, document.row(0).target, "zh")],
            rules_by_language=(),
        )

    # Commit still leaves a number mismatch -> must be reported as unresolved.
    controller = _FakeController(document, commit_map={0: "Alice 有 11 个苹果。"})
    window = _window_with_snapshot(monkeypatch, document, snapshot_factory, controller)
    report = QualitySession().inspect(snapshot_factory())
    key = report.findings[0].key
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    info: list[str] = []
    monkeypatch.setattr(
        "src.ui.main_window.messagebox.showinfo",
        lambda _t, text, **k: info.append(text),
    )
    ok, _ = window.plan_quality_retranslation([key])
    assert ok
    result = SimpleNamespace(failed_indices=(), is_cancelled=False, is_failed=False)
    # Simulate edit conflict: the row is skipped by write guard.
    controller._skipped_write_indices = {0}
    window._record_translation_usage(result, "quality_recheck")
    report_data = window._last_quality_retranslation_report
    assert report_data is not None
    assert len(report_data["conflict_skipped"]) == 1
    assert report_data["still_issues"] == []
    assert info and "冲突跳过 1 行" in info[-1]

    # New run without conflict: still mismatched output remains an issue.
    window._quality_retranslation_busy = False
    window._quality_retranslation_queue = []
    window._quality_retranslation_active = None
    window._quality_retranslation_results = None
    window._quality_last_result = (
        2,
        snapshot_factory(),
        QualitySession().inspect(snapshot_factory()),
    )
    controller._skipped_write_indices = set()
    controller._commit_map = {0: "Alice 有 11 个苹果。"}
    key2 = QualitySession().inspect(snapshot_factory()).findings[0].key
    ok, _ = window.plan_quality_retranslation([key2])
    assert ok
    window._record_translation_usage(result, "quality_recheck")
    report_data = window._last_quality_retranslation_report
    assert report_data is not None
    assert len(report_data["still_issues"]) == 1
    assert report_data["resolved"] == []
    assert "仍有问题 1 行" in info[-1]
