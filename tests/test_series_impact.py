"""S1/S3 series membership, promotion, impact scan and reversion tests."""

from __future__ import annotations

import tkinter as tk

import pytest

from src.application.series_service import SeriesService
from src.domain.book_glossary import (
    BookAliasRule,
    BookEntity,
    BookGlossaryDocument,
)
from src.domain.glossary import GlossaryRule, TargetMatchMode
from src.domain.series import SeriesRuleConflict
from src.infrastructure.series_store import SeriesConflict


def _tk_display_available() -> bool:
    try:
        root = tk.Tk()
    except tk.TclError:
        return False
    root.destroy()
    return True


requires_display = pytest.mark.skipif(not _tk_display_available(), reason="需要可用的 Tk 显示环境")


def _document(book_id="book-1", entities=()):
    return BookGlossaryDocument(book_id=book_id, entities=tuple(entities))


def _entity(entity_id, source, target, language="zh"):
    return BookEntity(
        id=entity_id,
        label=source,
        rules=(
            BookAliasRule(
                source=source,
                target=target,
                target_language=language,
                target_match_mode=TargetMatchMode.AUTO,
            ),
        ),
    )


def test_membership_preview_apply_move_and_leave(tmp_path):
    service = SeriesService(tmp_path / "books")
    series_a = service.create("Series A")
    series_b = service.create("Series B")
    service.store.publish(
        series_a.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "爱琳",
                "match_mode": "auto",
            }
        ],
        expected_revision=series_a.revision,
        operation_id="seed-a",
        canonical_rules=(GlossaryRule("Hero", "爱琳", "zh"),),
    )
    service.store.publish(
        series_b.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "艾琳",
                "match_mode": "auto",
            },
            {
                "source_key": "Magic",
                "source_raw": "Magic",
                "language": "zh",
                "target": "魔法",
                "match_mode": "auto",
            },
        ],
        expected_revision=series_b.revision,
        operation_id="seed-b",
        canonical_rules=(
            GlossaryRule("Hero", "艾琳", "zh"),
            GlossaryRule("Magic", "魔法", "zh"),
        ),
    )

    plan = service.preview_membership("book-1", series_a.series_id)
    assert plan.from_series_id == ""
    assert plan.expected_membership_revision == 0
    member = service.apply_membership(plan, expected_membership_revision=0)
    assert member is not None
    assert member.membership_revision == 1
    # Moving to B changes Hero and adds Magic.
    move_plan = service.preview_membership("book-1", series_b.series_id)
    assert move_plan.from_series_id == series_a.series_id
    assert move_plan.changed_rules == 1
    assert move_plan.added_rules == 1
    with pytest.raises(SeriesConflict):
        service.apply_membership(move_plan, expected_membership_revision=0)
    moved = service.apply_membership(move_plan, expected_membership_revision=1)
    assert moved is not None and moved.series_id == series_b.series_id
    assert moved.membership_revision == 2

    leave_plan = service.preview_membership("book-1", None)
    assert leave_plan.removed_rules == 2
    removed = service.apply_membership(leave_plan, expected_membership_revision=2)
    assert removed is not None and removed.series_id == series_b.series_id
    assert service.store.get_member("book-1") is None


def test_promotion_conflicts_do_not_overwrite_and_publish_additions(tmp_path):
    series_service = SeriesService(tmp_path / "books")
    series = series_service.create("Series A")
    series_service.store.set_member(series.series_id, "book-1")
    first = series_service.publish(
        series.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "英雄",
                "match_mode": "auto",
            }
        ],
        expected_revision=series.revision,
        operation_id="seed",
        canonical_rules=(GlossaryRule("Hero", "英雄", "zh"),),
        reason="seed",
    )
    document = _document(
        "book-1",
        (
            _entity("e1", "Hero", "爱琳"),
            _entity("e2", "Magic", "魔法"),
            _entity("e3", "Hero", "Erin", "en"),
        ),
    )
    service = SeriesService(
        series_service.store,
        book_document_provider=lambda _book_id: document,
    )
    proposal = service.propose_promotion("book-1", ["e1", "e2", "e3"], "zh")
    classifications = {item.rule.source: item.classification for item in proposal.items}
    assert classifications == {"Hero": "conflict", "Magic": "add"}
    assert proposal.other_languages == 1
    current = service.store.get_series(series.series_id)
    assert current is not None and current.revision == first.new_revision
    change = service.publish(
        series.series_id,
        proposal,
        expected_revision=current.revision,
        operation_id="promote-1",
        canonical_rules=(GlossaryRule("Hero", "英雄", "zh"), GlossaryRule("Magic", "魔法", "zh")),
    )
    bindings = {
        (item.source_key, item.language): item.target
        for item in service.store.list_bindings(series.series_id)
    }
    assert bindings[("Hero", "zh")] == "英雄"  # conflict preserved
    assert bindings[("Magic", "zh")] == "魔法"  # addition accepted
    assert change.new_revision == current.revision + 1

    # Reject promotion when the book is not a series member.
    with pytest.raises(SeriesConflict):
        service.propose_promotion("book-2", ["e1"], "zh")


def test_scan_impact_counts_and_unscanned_books(tmp_path):
    rows = {
        "book-1": [
            {
                "row_id": "r1",
                "index": 0,
                "source": "Hero appears",
                "target": "英雄出现",
                "language": "zh",
                "manually_edited": False,
            },
            {
                "row_id": "r2",
                "index": 1,
                "source": "Hero manual",
                "target": "旧",
                "language": "zh",
                "manually_edited": True,
            },
            {
                "row_id": "r3",
                "index": 2,
                "source": "Hero unknown",
                "target": "未知",
                "language": "",
                "manually_edited": False,
            },
            {
                "row_id": "r4",
                "index": 3,
                "source": "Other line",
                "target": "其他",
                "language": "zh",
                "manually_edited": False,
            },
        ]
    }

    def rows_provider(book_id):
        if book_id not in rows:
            raise OSError("offline volume")
        return rows[book_id]

    service = SeriesService(tmp_path / "books", rows_provider=rows_provider)
    series = service.create("Series A")
    service.store.set_member(series.series_id, "book-1", sort_key="1")
    service.store.set_member(series.series_id, "book-2", sort_key="2")
    change = service.publish(
        series.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "英雄",
                "match_mode": "auto",
            }
        ],
        expected_revision=series.revision,
        operation_id="op-1",
        canonical_rules=(GlossaryRule("Hero", "英雄", "zh"),),
    )
    impacts = service.store.list_pending_impacts(change.change_id)
    assert {item["book_id"] for item in impacts} == {"book-1", "book-2"}

    summary = service.scan_impact(change.change_id)
    assert summary.affected_machine_rows == 1
    assert summary.manual_rows == 1
    assert summary.unknown_language_rows == 1
    assert summary.unaffected_rows == 1
    assert summary.scanned_books == 1
    assert summary.unscanned_books == ("book-2",)
    states = {
        item["book_id"]: item["state"]
        for item in service.store.list_pending_impacts(change.change_id)
    }
    assert states["book-1"] == "done"
    assert states["book-2"] == "unscanned"

    # Cancellation stops scanning without pretending remaining books are clean.
    cancelled = service.scan_impact(change.change_id, cancelled=lambda: True)
    assert cancelled.scanned_books == 0
    assert cancelled.unscanned_books == ("book-1", "book-2")


def test_revert_creates_new_reverse_snapshot_and_detects_later_conflict(tmp_path):
    service = SeriesService(tmp_path / "books")
    series = service.create("Series A")
    service.store.set_member(series.series_id, "book-1")
    change1 = service.publish(
        series.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "英雄",
                "match_mode": "auto",
            }
        ],
        expected_revision=1,
        operation_id="op-1",
        canonical_rules=(GlossaryRule("Hero", "英雄", "zh"),),
    )
    change2 = service.publish(
        series.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "勇士",
                "match_mode": "auto",
            }
        ],
        expected_revision=2,
        operation_id="op-2",
        canonical_rules=(GlossaryRule("Hero", "勇士", "zh"),),
    )
    # Reverting the latest change returns to the previous snapshot as a new version.
    reverted = service.revert(change2.change_id, expected_revision=3, operation_id="revert-1")
    assert reverted.new_revision == 4
    snapshot = service.store.get_active_snapshot(series.series_id)
    assert snapshot is not None
    assert [rule.target for rule in snapshot.canonical_rules] == ["英雄"]
    assert service.store.list_pending_impacts(reverted.change_id)

    # A change after the target makes that target's revert conflict.
    service.publish(
        series.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "勇者",
                "match_mode": "auto",
            }
        ],
        expected_revision=4,
        operation_id="op-3",
        canonical_rules=(GlossaryRule("Hero", "勇者", "zh"),),
    )
    with pytest.raises(SeriesConflict):
        service.revert(change1.change_id, expected_revision=5, operation_id="revert-2")
    with pytest.raises(SeriesConflict):
        service.revert(change1.change_id, expected_revision=4, operation_id="revert-3")


def test_effective_snapshot_archived_and_conflict_status(tmp_path):
    service = SeriesService(tmp_path / "books")
    series = service.create("Series A")
    service.store.set_member(series.series_id, "book-1")
    service.publish(
        series.series_id,
        [
            {
                "source_key": "Hero",
                "source_raw": "Hero",
                "language": "zh",
                "target": "系列",
                "match_mode": "auto",
            }
        ],
        expected_revision=1,
        operation_id="op-1",
        canonical_rules=(GlossaryRule("Hero", "系列", "zh"),),
    )
    effective = service.effective_snapshot(
        "book-1",
        "zh",
        global_rules=(GlossaryRule("Hero", "全局", "zh"),),
        book_rules=(GlossaryRule("Hero", "本书", "zh"),),
    )
    assert [rule.target for rule in effective.rules] == ["本书"]
    scopes = {item.scope for item in effective.resolutions}
    assert scopes == {"book"}
    assert effective.execution_digest

    current = service.store.get_series(series.series_id)
    service.archive(series.series_id, expected_revision=current.revision)
    archived = service.effective_snapshot("book-1", "zh")
    assert archived.rules == ()
    assert "归档" in archived.unavailable_reason

    with pytest.raises(SeriesRuleConflict):
        # Same-layer conflict is surfaced by the pure resolver; service reports it.
        from src.domain.series import resolve_series_rules

        resolve_series_rules(
            [], [GlossaryRule("Hero", "A", "zh"), GlossaryRule("Hero", "B", "zh")], [], "zh"
        )


@pytest.mark.parametrize("mutation", ["wrong_series", "publish", "rejoin", "edit"])
def test_promotion_cannot_outlive_evidence(tmp_path, mutation):
    document = _document(entities=(_entity("e", "Hero", "英雄"),))
    svc = SeriesService(tmp_path, book_document_provider=lambda _: document)
    sid = svc.create("A").series_id
    svc.store.set_member(sid, "book-1")
    proposal = svc.propose_promotion("book-1", ["e"], "zh")
    if mutation == "wrong_series":
        sid = svc.create("B").series_id
    if mutation == "publish":
        svc.publish(
            sid,
            [{"source_key": "Hero", "language": "zh", "target": "其他"}],
            expected_revision=1,
            operation_id="other",
        )
    if mutation == "rejoin":
        svc.store.remove_member("book-1")
        svc.store.set_member(sid, "book-1")
    if mutation == "edit":
        document = _document(entities=(_entity("e", "Hero", "新版"),))
    before = svc.store.get_series(sid)
    with pytest.raises(SeriesConflict):
        svc.publish(sid, proposal, expected_revision=before.revision, operation_id="late")
    assert svc.store.get_series(sid) == before


def test_revert_after_rename_and_partial_scan(tmp_path):
    rows = [dict(source="Hero", target="ok", language=lang) for lang in ("en", "zh-Hans", "zh")]
    svc = SeriesService(tmp_path, rows_provider=lambda _: rows)
    sid = svc.create("A").series_id
    svc.store.set_member(sid, "book-1")
    svc.rename(sid, "B", expected_revision=1)
    change = svc.publish(
        sid,
        [{"source_key": "Hero", "language": "zh", "target": "英雄"}],
        expected_revision=2,
        operation_id="first",
    )
    scan = svc.scan_impact(change.change_id)
    assert (scan.affected_machine_rows, scan.unaffected_rows) == (2, 1)
    calls = iter([False, False, False, True])
    partial = svc.scan_impact(change.change_id, cancelled=lambda: next(calls, True))
    assert partial.scanned_books == 0 and not partial.details
    assert svc.store.list_pending_impacts(change.change_id)[0]["state"] == "unscanned"
    assert svc.scan_impact(change.change_id, resume=True) == scan
    rows[1]["target"] = ""
    assert svc.scan_impact(change.change_id, resume=True).affected_machine_rows == 1
    svc.revert(change.change_id, expected_revision=3)
    assert svc.store.get_active_snapshot(sid).canonical_rules == ()


@requires_display
def test_series_history_offline_pagination_resume_and_revert(tmp_path, monkeypatch):
    import gc
    import time
    from tkinter import ttk
    from types import SimpleNamespace

    from src.ui.series_history import show_history

    def read(bid):
        if bid == "offline":
            raise OSError("offline")
        return [dict(index=i, source="Hero", target="ok", language="zh") for i in range(102)]

    gc.collect()
    svc = SeriesService(tmp_path, rows_provider=read)
    sid = svc.create("A").series_id
    for book in ("offline", "online"):
        svc.store.set_member(sid, book)
    svc.publish(
        sid,
        [{"source_key": "Hero", "language": "zh", "target": "英雄"}],
        expected_revision=1,
        operation_id="first",
    )
    root = tk.Tk()
    root.withdraw()
    try:
        owner = SimpleNamespace(
            service=svc,
            window=root,
            _scan_inputs=lambda: (svc, (), lambda: True),
            _changed=lambda: None,
            refresh=lambda: None,
            notice_var=tk.StringVar(root),
        )
        win = show_history(owner, svc.store.get_series(sid))
        table = next(c for c in win.winfo_children() if isinstance(c, ttk.Treeview))
        buttons = {
            b.cget("text"): b
            for panel in win.winfo_children()
            for b in panel.winfo_children()
            if isinstance(b, ttk.Button)
        }
        for action in ("扫描", "继续扫描"):
            buttons[action].invoke()
            end = time.monotonic() + 5
            while not table.get_children() and time.monotonic() < end:
                root.update()
                time.sleep(0.01)
            assert len(table.get_children()) == 100
            assert table.item(table.get_children()[0], "values")[3] == "未扫描"
            buttons["下一页"].invoke()
            assert len(table.get_children()) == 3
        monkeypatch.setattr("tkinter.messagebox.askyesno", lambda *a, **kw: True)
        buttons["撤销此版本"].invoke()
        assert svc.store.get_active_snapshot(sid).canonical_rules == ()
    finally:
        root.destroy()
        gc.collect()


@requires_display
def test_series_window_membership_promotion_archive(tmp_path, monkeypatch):
    from src.ui.series_window import SeriesWindow

    root = tk.Tk()
    root.withdraw()
    names = iter(["A", "B"])
    monkeypatch.setattr("src.ui.series_window.simpledialog.askstring", lambda *a, **kw: next(names))
    monkeypatch.setattr("src.ui.series_window.messagebox.askyesno", lambda *a, **kw: True)
    monkeypatch.setattr(
        "src.ui.series_window.messagebox.showerror", lambda *a, **kw: pytest.fail(str(a))
    )
    doc = _document(entities=(_entity("e", "Hero", "英雄"),))
    try:
        w = SeriesWindow(
            root,
            books_dir_provider=lambda: tmp_path,
            book_id_provider=lambda: "book-1",
            book_document_provider=lambda _: doc,
            target_language_provider=lambda: "zh",
        )
        w._create_series()
        w._join_current_book()
        w._choose_entities = lambda _entities: ["e"]
        w._promote_current_book()
        root.update()
        assert "英雄" in w.detail_text.get("1.0", "end")
        w._toggle_archive()
        assert not w.service.series_rules("book-1", "zh")
        w._toggle_archive()
        assert w.service.series_rules("book-1", "zh")[0].target == "英雄"
        w._create_series()
        w._promote_current_book()
        w._leave_current_book()
        assert not w.service.store.list_bindings(w._selected_series().series_id)
        assert w.service.store.get_member("book-1").series_id != w._selected_series().series_id
        w.close()
    finally:
        root.destroy()
