"""Q2 quality center tests: dispositions, conflicts and incremental refresh."""

from __future__ import annotations

import random

import pytest

from src.application.quality_review import QualityIssueType
from src.application.quality_session import (
    DISPOSITION_ACKNOWLEDGED,
    DISPOSITION_IGNORED,
    DISPOSITION_OPEN,
    DispositionConflict,
    MemoryDispositionStore,
    QualitySession,
    ReviewRow,
    ReviewSnapshot,
)
from src.domain.glossary import GlossaryRule


def _snapshot(
    rows,
    *,
    rules_by_language=(),
    language="中文",
    book_id="book-1",
    session_id="sess-1",
    document_version=1,
):
    return ReviewSnapshot(
        book_id=book_id,
        session_id=session_id,
        document_version=document_version,
        language=language,
        rows=tuple(rows),
        rules_by_language=rules_by_language,
    )


def _rows(*pairs, language="中文"):
    return [
        ReviewRow(
            row_id=f"row-{index}",
            line_index=index,
            chapter_id="ch1",
            source=source,
            target=target,
            language=language,
        )
        for index, (source, target) in enumerate(pairs)
    ]


def test_ignore_number_does_not_hide_marker_on_same_row():
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。[LINE_001]")))
    session = QualitySession(clock=lambda: "2026-12-15T00:00:00Z")
    report = session.inspect(snapshot)
    number = next(
        finding for finding in report.findings if finding.kind is QualityIssueType.NUMBER_MISMATCH
    )
    marker = next(
        finding for finding in report.findings if finding.kind is QualityIssueType.INTERNAL_MARKER
    )
    assert number.disposition_revision == 0
    session.set_disposition(
        number.key, DISPOSITION_IGNORED, expected_revision=number.disposition_revision
    )
    updated = session.report
    assert updated is not None
    number_after = next(f for f in updated.findings if f.key == number.key)
    marker_after = next(f for f in updated.findings if f.key == marker.key)
    assert number_after.state == DISPOSITION_IGNORED
    assert number_after.disposition_revision == 1
    assert marker_after.state == DISPOSITION_OPEN
    assert updated.error_count == 1
    assert updated.warning_count == 0
    assert updated.ignored_count == 1
    assert updated.highlight_row_ids == frozenset({"row-0"})

    session.set_disposition(
        number_after.key,
        DISPOSITION_OPEN,
        expected_revision=number_after.disposition_revision,
    )
    restored = session.report
    assert restored is not None
    restored_number = next(f for f in restored.findings if f.key == number.key)
    assert restored_number.state == DISPOSITION_OPEN
    assert restored_number.disposition_revision == 0
    assert restored.ignored_count == 0


def test_q04_repeated_first_reference_and_ignore_recover_after_edit_and_undo():
    clock = lambda: "2026-12-15T00:00:00Z"  # noqa: E731
    store = MemoryDispositionStore(clock=clock)
    session = QualitySession(clock=clock, store=store)
    full_session = QualitySession(clock=clock, store=store)
    repeated_target = "Repeated long translation content."

    def make_snapshot(version, targets, edit_revisions):
        rows = [
            ReviewRow(
                row_id=f"row-{index}",
                line_index=index,
                chapter_id="ch1",
                source=f"Source line number {index}.",
                target=targets[index],
                language="zh",
                edit_revision=edit_revisions[index],
            )
            for index in range(3)
        ]
        return _snapshot(rows, document_version=version)

    snap0 = make_snapshot(1, [repeated_target, repeated_target, repeated_target], [0, 0, 0])
    report0 = session.inspect(snap0)
    repeated0 = [
        finding
        for finding in report0.findings
        if finding.kind is QualityIssueType.REPEATED_TRANSLATION
    ]
    assert len(repeated0) == 2
    first_ignore = next(f for f in repeated0 if f.row_id == "row-1")
    assert first_ignore.evidence["first_row_id"] == "row-0"
    session.set_disposition(
        first_ignore.key,
        DISPOSITION_IGNORED,
        expected_revision=first_ignore.disposition_revision,
        snapshot=snap0,
        report=report0,
    )
    report0_ignored = session.report
    assert report0_ignored is not None

    snap1 = make_snapshot(
        2,
        ["Changed first translation.", repeated_target, repeated_target],
        [1, 0, 0],
    )
    incremental1 = session.refresh(report0_ignored, snap1, ["row-0"], previous_snapshot=snap0)
    full1 = full_session.inspect(snap1)
    assert incremental1.findings == full1.findings
    repeated1 = [
        finding
        for finding in incremental1.findings
        if finding.kind is QualityIssueType.REPEATED_TRANSLATION
    ]
    assert len(repeated1) == 1
    assert repeated1[0].row_id == "row-2"
    assert repeated1[0].evidence["first_row_id"] == "row-1"
    assert repeated1[0].state == DISPOSITION_OPEN

    snap2 = make_snapshot(3, [repeated_target, repeated_target, repeated_target], [2, 0, 0])
    incremental2 = session.refresh(incremental1, snap2, ["row-0"], previous_snapshot=snap1)
    full2 = full_session.inspect(snap2)
    assert incremental2.findings == full2.findings
    restored_first = next(
        finding
        for finding in incremental2.findings
        if finding.row_id == "row-1" and finding.kind is QualityIssueType.REPEATED_TRANSLATION
    )
    assert restored_first.key == first_ignore.key
    assert restored_first.evidence["first_row_id"] == "row-0"
    assert restored_first.state == DISPOSITION_IGNORED
    assert restored_first.disposition_revision == 1


def test_incremental_and_full_checks_match_across_random_edits_and_rule_change():
    rng = random.Random(20261215)
    clock = lambda: "2026-12-15T00:00:00Z"  # noqa: E731
    store = MemoryDispositionStore(clock=clock)
    session = QualitySession(clock=clock, store=store)
    full_session = QualitySession(clock=clock, store=store)

    def rule(target):
        return (("zh", (GlossaryRule("Hero", target, "zh"),)),)

    sources = [
        "Hero meets 12 friends.",
        "Hero walks home.",
        "A quiet street.",
        "Hero has 3 swords.",
        "A long enough source sentence for length checks.",
        "Short source.",
        "Hero returns.",
        "Another quiet street.",
    ]
    target_pool = [
        "英雄遇见了 10 个朋友。",
        "英雄回家了。",
        "Hero walks home.",
        "重复的长译文内容测试。",
        "重复的长译文内容测试。",
        "",
        "英雄带着 3 把剑。[LINE_002]",
        "安静的街道。",
    ]
    rows_state = [
        ReviewRow(
            row_id=f"row-{index}",
            line_index=index,
            chapter_id="ch1" if index < 4 else "ch2",
            source=sources[index],
            target=target_pool[index],
            language="zh",
            edit_revision=0,
        )
        for index in range(len(sources))
    ]
    rules = rule("英雄")
    snapshot = _snapshot(rows_state, rules_by_language=rules, document_version=1)
    incremental = session.inspect(snapshot)
    full = full_session.inspect(snapshot)
    assert incremental.findings == full.findings
    previous_snapshot = snapshot

    for step in range(1, 26):
        changed = []
        row_values = list(rows_state)
        index = rng.randrange(len(row_values))
        row = row_values[index]
        new_target = rng.choice(target_pool)
        if rng.random() < 0.15:
            new_target = row.target
        row_values[index] = ReviewRow(
            row_id=row.row_id,
            line_index=row.line_index,
            chapter_id=row.chapter_id,
            source=row.source,
            target=new_target,
            language=row.language,
            edit_revision=row.edit_revision + 1,
        )
        changed.append(row.row_id)
        rows_state = row_values
        if step == 12:
            rules = rule("勇者")
        snapshot = _snapshot(
            rows_state,
            rules_by_language=rules,
            document_version=step + 1,
        )
        incremental = session.refresh(
            incremental,
            snapshot,
            changed if step % 3 else (),
            previous_snapshot=previous_snapshot,
        )
        full = full_session.inspect(snapshot)
        assert incremental.findings == full.findings, f"step {step}"
        assert incremental.stats_dict() == full.stats_dict(), f"step {step}"
        if step in (4, 10, 18) and incremental.findings:
            finding = incremental.findings[0]
            disposition = DISPOSITION_IGNORED if step % 2 else DISPOSITION_ACKNOWLEDGED
            session.set_disposition(
                finding.key,
                disposition,
                expected_revision=finding.disposition_revision,
                snapshot=snapshot,
                report=incremental,
            )
            incremental = session.report
            assert incremental is not None
            full = full_session.inspect(snapshot)
            assert incremental.findings == full.findings
        previous_snapshot = snapshot


def test_refresh_falls_back_to_full_on_reorder_row_change_and_language_change():
    session = QualitySession(clock=lambda: "2026-12-15T00:00:00Z")
    rows = _rows(
        ("Alice has 12 apples.", "Alice 有 10 个苹果。"),
        ("Bob says hello.", ""),
        ("Repeated target content here.", "重复重复的目标内容测试"),
        ("Fourth line.", "重复重复的目标内容测试"),
    )
    first = _snapshot(rows, document_version=1)
    first_report = session.inspect(first)

    reordered_rows = [
        ReviewRow(
            row_id=row.row_id,
            line_index=new_index,
            chapter_id=row.chapter_id,
            source=row.source,
            target=row.target,
            language=row.language,
            edit_revision=row.edit_revision,
        )
        for new_index, row in enumerate((rows[1], rows[0], rows[2], rows[3]))
    ]
    reordered = _snapshot(reordered_rows, document_version=2)
    reordered_report = session.refresh(first_report, reordered, (), previous_snapshot=first)
    assert reordered_report.findings == QualitySession().inspect(reordered).findings

    removed = _snapshot(rows[:3], document_version=3)
    removed_report = session.refresh(reordered_report, removed, (), previous_snapshot=reordered)
    assert removed_report.findings == QualitySession().inspect(removed).findings

    language_changed = _snapshot(rows, language="en", document_version=4)
    language_report = session.refresh(
        removed_report, language_changed, (), previous_snapshot=removed
    )
    assert language_report.findings == QualitySession().inspect(language_changed).findings


def test_disposition_conflict_between_two_sessions_refreshes_without_overwrite():
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")))
    first = QualitySession()
    second = QualitySession(store=first.store)
    first_report = first.inspect(snapshot)
    second.inspect(snapshot)
    finding = first_report.findings[0]
    assert finding.disposition_revision == 0

    first.set_disposition(finding.key, DISPOSITION_IGNORED, expected_revision=0)
    with pytest.raises(DispositionConflict) as error:
        second.set_disposition(finding.key, DISPOSITION_ACKNOWLEDGED, expected_revision=0)
    assert error.value.current is not None
    assert error.value.current.disposition == DISPOSITION_IGNORED
    assert error.value.current.revision == 1
    refreshed = second.reload_dispositions(snapshot, second.report or first_report)
    assert refreshed.findings[0].state == DISPOSITION_IGNORED


def test_main_window_edit_notifies_and_refreshes_report_incrementally():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src.application.translation_document import TranslationDocument
    from src.ui.main_window import MainWindow

    class Var:
        def __init__(self, value=""):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    repeated = "Repeated long translation content."
    document = TranslationDocument()
    document.replace(
        ["First source line.", "Second source line.", "Third source line."],
        [repeated, repeated, repeated],
    )
    window = MainWindow.__new__(MainWindow)
    window._document = document
    window.config_manager = SimpleNamespace(
        get_app_config=lambda: {"target_language": "中文"},
        get_glossary_rules=lambda _lang: (),
    )
    window.file_importer = SimpleNamespace(
        session=SimpleNamespace(session_id="sess-1", book_id="", line_chapter_ids=()),
        current_source_path=None,
    )
    window._table_adapter = SimpleNamespace(item_id=lambda index: f"item-{index}")
    window.translation_table = Mock()
    window._review_filter_var = Var("全部")
    window._hidden_items = set()
    window._manually_edited_items = set()
    window._all_items = ["item-0", "item-1", "item-2"]
    window._row_values_cache = {}
    window.apply_review_filter = lambda: None
    window.update_status = Mock()
    window.root = object()
    window.storage_paths = None
    window.app_paths = None
    window._quality_issue_items = None
    window._quality_check_generation = 0
    window._quality_checking = False
    window._quality_check_runner = None
    window._quality_check_poll_id = None
    window._quality_last_result = None
    window._quality_window = None
    window._quality_locate_restore = None
    window._quality_memory_store = None
    window._quality_persistent_store = None
    window._quality_pending_changed_rows = set()
    window._quality_refresh_after_id = None
    window._quality_preserve_selection = False
    window._closed = False

    report = MainWindow.run_quality_check(window)
    assert report is not None
    row1_id = document.row(1).row_id
    row2_id = document.row(2).row_id
    repeated = [
        finding
        for finding in report.findings
        if finding.kind is QualityIssueType.REPEATED_TRANSLATION
    ]
    assert [finding.row_id for finding in repeated] == [row1_id, row2_id]
    assert window._quality_issue_items == {"item-1", "item-2"}

    assert document.update_target(0, "Changed first translation.")
    MainWindow._on_quality_row_indices_changed(window, (0,))
    updated = window._quality_last_result[2]
    repeated_after = [
        finding
        for finding in updated.findings
        if finding.kind is QualityIssueType.REPEATED_TRANSLATION
    ]
    assert len(repeated_after) == 1
    assert repeated_after[0].row_id == row2_id
    assert repeated_after[0].evidence["first_row_id"] == row1_id
    assert window._quality_issue_items == {"item-2"}


def test_main_window_coalesces_incremental_refresh_notifications():
    from src.application.translation_document import TranslationDocument
    from src.ui.main_window import MainWindow

    class FakeRoot:
        def __init__(self):
            self.scheduled = []
            self.cancelled = []

        def after(self, delay, callback):
            handle = f"after-{len(self.scheduled)}"
            self.scheduled.append((handle, delay, callback))
            return handle

        def after_cancel(self, handle):
            self.cancelled.append(handle)

    document = TranslationDocument()
    document.replace(["Source one.", "Source two."], ["译一", "译二"])
    root = FakeRoot()
    window = MainWindow.__new__(MainWindow)
    window._document = document
    window.root = root
    window._quality_last_result = (1, object(), object())
    window._quality_pending_changed_rows = set()
    window._quality_refresh_after_id = None
    window._closed = False

    MainWindow._on_quality_row_indices_changed(window, (0,))
    first_scheduled = root.scheduled[-1]
    assert first_scheduled[1] == 250
    assert document.row(0).row_id in window._quality_pending_changed_rows
    MainWindow._on_quality_row_indices_changed(window, (1,))
    assert root.cancelled == [first_scheduled[0]]
    assert root.scheduled[-1][1] == 250
    assert window._quality_pending_changed_rows == {
        document.row(0).row_id,
        document.row(1).row_id,
    }
