"""Q1 quality center session tests: structured evidence, privacy and ordering."""

from __future__ import annotations

import json
import threading
import time

import pytest

from src.application.quality_review import (
    QualityCheckCancelled,
    QualityIssueType,
    QualitySeverity,
    unchanged_similarity,
)
from src.application.quality_session import (
    QualityCheckRunner,
    QualitySession,
    ReviewRow,
    ReviewSnapshot,
    write_report_file,
)
from src.domain.glossary import GlossaryRule, TargetMatchMode


def test_unchanged_similarity_shortcuts_exact_and_clearly_different_text():
    assert unchanged_similarity("This sentence is unchanged.", "This sentence is unchanged.") == (
        True,
        1.0,
    )
    unchanged, similarity = unchanged_similarity("Hello world", "你好世界")
    assert not unchanged
    assert similarity < 0.92


def _snapshot(
    rows: list[ReviewRow],
    *,
    rules_by_language: tuple[tuple[str, tuple[GlossaryRule, ...]], ...] = (),
    language: str = "中文",
    book_id: str = "book-1",
    session_id: str = "sess-1",
    document_version: int = 1,
) -> ReviewSnapshot:
    return ReviewSnapshot(
        book_id=book_id,
        session_id=session_id,
        document_version=document_version,
        language=language,
        rows=tuple(rows),
        rules_by_language=rules_by_language,
    )


def _rows(*pairs: tuple[str, str], language: str = "中文") -> list[ReviewRow]:
    return [
        ReviewRow(
            row_id=f"row-{index}",
            line_index=index,
            chapter_id="ch1" if index < 2 else "ch2",
            source=source,
            target=target,
            language=language,
        )
        for index, (source, target) in enumerate(pairs)
    ]


def test_q01_number_and_marker_are_two_structured_findings_for_one_row():
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。[LINE_001]")))
    report = QualitySession(clock=lambda: "2026-12-15T00:00:00Z").inspect(snapshot)

    kinds = {finding.kind for finding in report.findings}
    assert kinds == {QualityIssueType.NUMBER_MISMATCH, QualityIssueType.INTERNAL_MARKER}
    assert report.error_count == 1
    assert report.warning_count == 1
    assert report.affected_rows == 1
    assert report.highlight_row_ids == frozenset({"row-0"})
    assert len({finding.key for finding in report.findings}) == 2
    assert all(finding.row_id == "row-0" for finding in report.findings)
    # Errors sort before warnings, and default order follows document line/type.
    assert report.findings[0].kind is QualityIssueType.INTERNAL_MARKER

    number = next(
        finding for finding in report.findings if finding.kind is QualityIssueType.NUMBER_MISMATCH
    )
    assert number.evidence["source_numbers"] == ["12"]
    assert number.evidence["target_numbers"] == ["10", "001"]
    assert number.evidence["missing"] == ["12"]
    assert number.evidence["added"] == ["001", "10"]
    assert number.evidence["language_known"] is True
    marker = next(
        finding for finding in report.findings if finding.kind is QualityIssueType.INTERNAL_MARKER
    )
    assert marker.evidence["markers"] == ["[LINE_001]"]
    assert marker.evidence["source"] == "Alice has 12 apples."


def test_q02_info_only_review_is_separate_and_highlights_no_issue_rows():
    rule = GlossaryRule("Hero", "Иван", "ru")
    snapshot = _snapshot(
        _rows(("Hero arrived.", "Ивана"), language="ru"),
        rules_by_language=(("ru", (rule,)),),
        language="ru",
    )
    report = QualitySession().inspect(snapshot)

    assert report.error_count == 0
    assert report.warning_count == 0
    assert report.issue_count == 0
    assert report.review_count == 1
    assert report.review_rows == 1
    assert report.affected_rows == 1
    assert report.highlight_row_ids == frozenset()
    finding = report.findings[0]
    assert finding.severity is QualitySeverity.INFO
    assert finding.kind is QualityIssueType.GLOSSARY_REVIEW
    assert finding.evidence["needs_review"] is True
    assert finding.evidence["source_term"] == "Hero"
    assert finding.evidence["expected_target"] == "Иван"
    assert finding.evidence["rule_language"] == "ru"
    assert finding.evidence["target_language"] == "ru"


def test_all_eight_detectors_expose_structured_evidence():
    rules = (
        (
            "zh",
            (
                GlossaryRule(
                    "Magic Sword",
                    "魔剑",
                    "zh",
                    TargetMatchMode.WORD,
                    ("魔剑士",),
                ),
            ),
        ),
        ("ru", (GlossaryRule("Hero", "Иван", "ru"),)),
    )
    rows = [
        ReviewRow("row-0", 0, "ch1", "This line has no translation.", ""),
        ReviewRow(
            "row-1",
            1,
            "ch1",
            "This sentence is unchanged.",
            "This sentence is unchanged.",
        ),
        ReviewRow(
            "row-2",
            2,
            "ch2",
            "Alice has 12 apples.",
            "爱丽丝有 10 个苹果。[LINE_001]",
        ),
        ReviewRow("row-3", 3, "ch2", "This is a long enough source sentence for anomaly.", "短"),
        ReviewRow("row-4", 4, "ch2", "First hello.", "重复的译文内容测试"),
        ReviewRow("row-5", 5, "ch2", "Second line.", "重复的译文内容测试"),
        ReviewRow("row-6", 6, "ch2", "Magic Sword appears.", "魔法武器出现。", "zh"),
        ReviewRow("row-7", 7, "ch2", "Hero arrived.", "Ивана", "ru"),
    ]
    report = QualitySession(clock=lambda: "2026-12-15T00:00:00Z").inspect(
        _snapshot(rows, rules_by_language=rules)
    )

    by_kind: dict[QualityIssueType, list] = {}
    for finding in report.findings:
        by_kind.setdefault(finding.kind, []).append(finding)

    missing = by_kind[QualityIssueType.MISSING_TRANSLATION][0]
    assert missing.severity is QualitySeverity.ERROR
    assert missing.evidence["source"] == "This line has no translation."
    assert missing.evidence["target"] == ""

    unchanged = by_kind[QualityIssueType.UNCHANGED_TRANSLATION][0]
    assert unchanged.evidence["similarity"] >= 0.92

    marker = by_kind[QualityIssueType.INTERNAL_MARKER][0]
    assert marker.evidence["markers"] == ["[LINE_001]"]

    number = by_kind[QualityIssueType.NUMBER_MISMATCH][0]
    assert number.evidence["source_numbers"] == ["12"]
    assert number.evidence["target_numbers"] == ["10", "001"]

    length = by_kind[QualityIssueType.LENGTH_ANOMALY][0]
    assert length.evidence["source_length"] == len(
        "This is a long enough source sentence for anomaly."
    )
    assert length.evidence["target_length"] == 1
    assert length.evidence["ratio"] < 0.15

    repeated = by_kind[QualityIssueType.REPEATED_TRANSLATION][0]
    assert repeated.evidence["first_line_index"] == 4
    assert repeated.evidence["first_line_number"] == 5
    assert repeated.evidence["first_row_id"] == "row-4"
    assert repeated.evidence["first_target"] == "重复的译文内容测试"

    glossary_miss = by_kind[QualityIssueType.GLOSSARY_MISS][0]
    assert glossary_miss.severity is QualitySeverity.WARNING
    assert glossary_miss.evidence["source_term"] == "Magic Sword"
    assert glossary_miss.evidence["expected_target"] == "魔剑"
    assert glossary_miss.evidence["expected_variants"] == ["魔剑士"]
    assert glossary_miss.evidence["match_mode"] == "word"
    assert glossary_miss.evidence["policy_version"] == "target-policy-v3"

    glossary_review = by_kind[QualityIssueType.GLOSSARY_REVIEW][0]
    assert glossary_review.severity is QualitySeverity.INFO
    assert glossary_review.evidence["needs_review"] is True

    # Default order: severity, then document line, then detector order.
    ranks = [(QualitySeverity.ERROR, QualitySeverity.WARNING, QualitySeverity.INFO)]
    order = {severity: index for index, severity in enumerate(ranks[0])}
    sort_keys = [
        (
            order[finding.severity],
            finding.line_index,
        )
        for finding in report.findings
    ]
    assert sort_keys == sorted(sort_keys)


def test_mixed_languages_use_each_row_language_and_unknown_is_unconfirmed():
    rules = (
        ("zh", (GlossaryRule("Hero", "艾琳", "zh"),)),
        ("en", (GlossaryRule("Hero", "Erin", "en"),)),
    )
    rows = [
        ReviewRow("row-0", 0, "ch1", "Hero arrived.", "Erin arrived.", "zh"),
        ReviewRow("row-1", 1, "ch1", "Hero arrived.", "艾琳来了。", "en"),
        ReviewRow("row-2", 2, "ch1", "Hero arrived.", "未知译文。", ""),
    ]
    snapshot = _snapshot(rows, rules_by_language=rules, language="中文")
    report = QualitySession().inspect(snapshot)

    misses = [
        finding for finding in report.findings if finding.kind is QualityIssueType.GLOSSARY_MISS
    ]
    assert len(misses) == 3
    by_row = {finding.row_id: finding for finding in misses}
    assert by_row["row-0"].evidence["expected_target"] == "艾琳"
    assert by_row["row-0"].evidence["target_language"] == "zh"
    assert by_row["row-0"].language_known is True
    assert by_row["row-1"].evidence["expected_target"] == "Erin"
    assert by_row["row-1"].evidence["target_language"] == "en"
    assert by_row["row-2"].evidence["expected_target"] == "艾琳"
    assert by_row["row-2"].evidence["target_language"] == "zh"
    assert by_row["row-2"].language_known is False
    assert by_row["row-2"].language_label == "语言待确认"
    # Snapshot rows stay immutable and metadata is not silently rewritten.
    assert snapshot.rows[2].language == ""


def test_snapshot_identity_rules_digest_and_keys_are_deterministic():
    snapshot = _snapshot(
        _rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")),
        rules_by_language=(
            ("zh", (GlossaryRule("Alice", "爱丽丝", "zh"), GlossaryRule("Bob", "鲍勃", "zh"))),
        ),
        book_id="book-9",
        session_id="session-9",
        document_version=7,
    )
    reordered = _snapshot(
        _rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")),
        rules_by_language=(
            ("zh", (GlossaryRule("Bob", "鲍勃", "zh"), GlossaryRule("Alice", "爱丽丝", "zh"))),
        ),
        book_id="book-9",
        session_id="session-9",
        document_version=7,
    )
    assert snapshot.rules_digest == reordered.rules_digest
    assert snapshot.identity == ("book-9", "session-9", 7, "zh", snapshot.rules_digest)

    session = QualitySession(clock=lambda: "2026-12-15T00:00:00Z")
    first = session.inspect(snapshot)
    second = session.inspect(reordered)
    assert first == second
    assert first.identity == snapshot.identity

    changed_rule = _snapshot(
        _rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")),
        rules_by_language=(("zh", (GlossaryRule("Alice", "艾莉丝", "zh"),)),),
        book_id="book-9",
        session_id="session-9",
        document_version=7,
    )
    assert changed_rule.rules_digest != snapshot.rules_digest
    changed_report = session.inspect(changed_rule)
    assert changed_report.identity != first.identity

    changed_text = _snapshot(
        _rows(("Alice has 12 apples.", "Alice 有 11 个苹果。")),
        book_id="book-9",
        session_id="session-9",
        document_version=7,
    )
    changed_text_report = session.inspect(changed_text)
    assert {f.key for f in changed_text_report.findings}.isdisjoint(
        {
            f.key
            for f in session.inspect(
                _snapshot(
                    _rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")),
                    book_id="book-9",
                    session_id="session-9",
                    document_version=7,
                )
            ).findings
        }
    )


def test_q08_blank_manuscript_and_cancellation_stay_local():
    session = QualitySession(clock=lambda: "2026-12-15T00:00:00Z")
    blank = _snapshot(
        [
            ReviewRow("row-0", 0, "ch1", "", ""),
            ReviewRow("row-1", 1, "ch1", "   ", ""),
        ]
    )
    report = session.inspect(blank)
    assert report.total_lines == 2
    assert report.checked_lines == 0
    assert report.findings == ()
    assert report.error_count == 0
    assert report.affected_rows == 0

    empty = session.inspect(_snapshot([]))
    assert empty.total_lines == 0
    assert empty.findings == ()

    with pytest.raises(QualityCheckCancelled):
        session.inspect(blank, cancelled=lambda: True)


def test_export_default_is_private_and_opt_in_fields_are_explicit():
    rules = (("zh", (GlossaryRule("Magic Sword", "魔剑", "zh"),)),)
    snapshot = _snapshot(
        _rows(("Magic Sword appears with 12 gems.", "魔法武器出现，带走 10 颗宝石。[LINE_1]")),
        rules_by_language=rules,
    )
    report = QualitySession(clock=lambda: "2026-12-15T00:00:00Z").inspect(snapshot)

    default_payload = report.to_export_dict()
    default_json = json.dumps(default_payload, ensure_ascii=False)
    assert "Magic Sword appears" not in default_json
    assert "魔法武器出现" not in default_json
    assert "魔剑" not in default_json
    assert default_payload["report_version"] == 1
    assert default_payload["generated_at"] == "2026-12-15T00:00:00Z"
    assert default_payload["language"] == "中文"
    assert default_payload["stats"]["total_lines"] == 1
    assert set(default_payload["findings"][0]) == {
        "line_number",
        "severity",
        "type",
        "reason_code",
        "disposition",
    }

    content_payload = report.to_export_dict(include_content=True)
    content_json = json.dumps(content_payload, ensure_ascii=False)
    assert "Magic Sword appears with 12 gems." in content_json
    assert "魔法武器出现，带走 10 颗宝石。[LINE_1]" in content_json

    rules_payload = report.to_export_dict(include_rules=True)
    rules_json = json.dumps(rules_payload, ensure_ascii=False)
    assert "魔剑" in rules_json
    assert "Magic Sword" in rules_json
    assert "Magic Sword appears with 12 gems." not in rules_json


def test_write_report_file_writes_utf8_atomically(tmp_path):
    snapshot = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")))
    report = QualitySession(clock=lambda: "2026-12-15T00:00:00Z").inspect(snapshot)
    target = tmp_path / "quality-report.json"
    write_report_file(report, target)
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["generated_at"] == "2026-12-15T00:00:00Z"
    assert payload["findings"][0]["reason_code"] == "number_mismatch"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["quality-report.json"]

    write_report_file(report, target, include_content=True, include_rules=True)
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["findings"][0]["source"] == "Alice has 12 apples."
    assert payload["findings"][0]["target"] == "Alice 有 10 个苹果。"


class _GateSession:
    def __init__(self, gates, reports):
        self.gates = gates
        self.reports = reports
        self.calls: list[str] = []
        self.workers: dict[str, threading.Thread] = {}

    def inspect(self, snapshot, *, cancelled=None):
        self.workers[snapshot.session_id] = threading.current_thread()
        self.calls.append(snapshot.session_id)
        self.gates[snapshot.session_id].wait(2)
        if cancelled is not None and cancelled():
            raise QualityCheckCancelled()
        return self.reports[snapshot.session_id]


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value is not None:
            return value
        time.sleep(0.01)
    raise AssertionError("timed out waiting for runner result")


def test_runner_returns_only_latest_generation_when_workers_finish_out_of_order():
    session = QualitySession(clock=lambda: "2026-12-15T00:00:00Z")
    snap_a = _snapshot(
        _rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")),
        session_id="a",
    )
    snap_b = _snapshot(
        _rows(("Bob has 7 pears.", "Bob 有 8 个梨。")),
        session_id="b",
    )
    reports = {"a": session.inspect(snap_a), "b": session.inspect(snap_b)}
    gates = {"a": threading.Event(), "b": threading.Event()}
    gate_session = _GateSession(gates, reports)
    runner = QualityCheckRunner(session_factory=lambda: gate_session)

    first = runner.start(snap_a)
    second = runner.start(snap_b)
    assert second > first
    gates["b"].set()
    outcome = _wait_for(lambda: runner.take_latest() if runner._queue.qsize() else None)
    assert outcome is not None
    assert outcome.generation == second
    assert outcome.report == reports["b"]
    assert runner.latest_pending is False

    gates["a"].set()
    worker = _wait_for(lambda: gate_session.workers.get("a"))
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert runner._queue.empty()
    assert runner.take_latest() is None


def test_runner_cancel_invalidates_active_and_late_results():
    session = QualitySession(clock=lambda: "2026-12-15T00:00:00Z")
    snap = _snapshot(_rows(("Alice has 12 apples.", "Alice 有 10 个苹果。")), session_id="c")
    gates = {"c": threading.Event()}
    gate_session = _GateSession(gates, {"c": session.inspect(snap)})
    runner = QualityCheckRunner(session_factory=lambda: gate_session)
    runner.start(snap)
    cancelled_generation = runner.cancel()
    gates["c"].set()
    worker = _wait_for(lambda: gate_session.workers.get("c"))
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert runner._queue.empty()
    assert runner.take_latest() is None
    assert cancelled_generation > 0
    assert runner.latest_pending is False
