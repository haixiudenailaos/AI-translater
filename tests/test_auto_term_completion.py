"""Translation terminal -> automatic consistency check. No model calls."""

import json
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_glossary_store import BookGlossaryStore
from src.application.book_state_mutation import BookStateMutation
from src.application.glossary_matching import GlossaryMatcher
from src.application.glossary_runtime import GlossaryRuntime
from src.application.term_run_guard import (
    BatchRuleGuard,
    relevant_rules_digest,
    repair_attempt_entries,
    repair_attempt_entry,
)
from src.application.term_sync_history import TermChangeGroupEntry, TermSyncHistory
from src.domain.glossary import GlossaryRule
from src.ui.translation_controller import TranslationController
from tests.test_term_reaudit_fixes_2026_12_06 import book as book_fixture
from tests.test_term_reaudit_fixes_2026_12_06 import check_window

book = book_fixture


def test_repair_keeps_evidence_current_and_refreshes_candidates_once_on_retirement(book):
    win = check_window(book, count=3, target="Other")
    c = TranslationController.__new__(TranslationController)
    c._document = win._document
    c.config_manager = win.config_manager
    c._current_run_id = None
    c._mailbox = Mock()
    c.get_book_context = lambda: book[0]
    c.usage_sink = Mock()
    c._new_run_id("full")
    prior = c._run_glossary_runtime
    prior.record_committed({0: "First"}, "en")
    prior.flush_activity()
    c.usage_sink.reset_mock()
    run = c._new_run_id("term_recheck")
    runtime = c._run_glossary_runtime
    assert runtime is not prior and runtime._activity is prior._activity
    activity = runtime._activity
    activity._refresh_candidates = Mock(wraps=activity._refresh_candidates)
    for i in (0, 2):
        runtime.record_committed({i: "New"}, "en", batch_id=str(i))
        runtime.flush_activity()
        assert activity._targets["en"][i] == "New"
    assert c.usage_sink.submit_usage.call_count == 2
    activity._refresh_candidates.assert_not_called()
    c._retire_run(run)
    runtime.flush_activity()
    activity._refresh_candidates.assert_called_once_with({(0, "en"), (2, "en")})
    assert activity._aligners["en"]._translated == ["New", "", "New"]


def test_repair_never_reuses_index_across_source_chapter_or_session_changes(book):
    context, store, _ = book
    options = dict(source_lines=("Alice",), chapter_ids=("1",), usage_sink=Mock())
    previous = GlossaryRuntime(None, store, **options)
    for key, value in (("source_lines", ("Bob",)), ("chapter_ids", ("2",)), ("usage_sink", Mock())):
        runtime = GlossaryRuntime(None, store, previous=previous, **{**options, key: value})
        assert runtime._activity is not previous._activity
    other = replace(context).glossary_store()
    runtime = GlossaryRuntime(None, other, previous=previous, **options)
    assert runtime._activity is not previous._activity


def test_repair_group_batch_loads_book_once_and_rejects_foreign_group(book, monkeypatch):
    context, store, _ = book
    history = TermSyncHistory(context.history_dir, glossary_store=store)
    groups = tuple(TermChangeGroupEntry(str(i), "", "prepared") for i in range(100))
    load = BookGlossaryStore.load
    reads = []

    def counted(instance):
        reads.append(instance)
        return load(instance)

    monkeypatch.setattr(BookGlossaryStore, "load", counted)
    history.record_groups(groups)
    assert reads == [store]
    recovered = TermSyncHistory(context.history_dir).groups(limit=100)
    assert len(recovered) == 100 and all(g.book_id == context.book_id for g in recovered)
    original = history.path.read_bytes()
    with pytest.raises(OSError, match="不属于当前书籍"):
        history.record_groups((groups[0], replace(groups[1], book_id="other")))
    assert history.path.read_bytes() == original


def test_multiple_repair_batches_reuse_journal_and_keep_all_effects(book, monkeypatch):
    win = check_window(book, count=3, target="Other")
    win.translation_controller = SimpleNamespace(_result_target_language="en")
    create = Mock(wraps=win._term_sync_history)
    monkeypatch.setattr(win, "_term_sync_history", create)
    for i in range(3):
        attach = win._prepare_term_translation_writes("repair", {i: "New"})
        assert win._document.update_term_translation(i, "New", target_language="en")
        attach()
    create.assert_called_once()
    assert win._commit_saved_term_groups(win._document.version)
    history = TermSyncHistory(book[0].history_dir)
    group = history.latest_undoable_group()
    assert [row.index for row in group.propagated_rows] == [0, 1, 2]
    assert all(row.before_target == "Other" for row in group.propagated_rows)


def test_cached_repair_journal_does_not_overwrite_external_changes(book):
    context, store, _ = book
    history = TermSyncHistory(context.history_dir, glossary_store=store)
    first = TermChangeGroupEntry("a", "", "prepared")
    history.record_group(first)
    second = TermSyncHistory(context.history_dir)
    second.record_group(replace(first, status="committed"))
    assert history.find_group("a").status == "committed"
    history.path.write_bytes(b"broken")
    with pytest.raises(OSError, match="同步历史不可读"):
        history.record_group(first)
    assert history.path.read_bytes() == b"broken"


def test_batch_guard_indexes_once_and_rejects_only_affected_sources(monkeypatch):
    from src.application import term_run_guard

    index = Mock(wraps=term_run_guard.RelevantRules)
    monkeypatch.setattr(term_run_guard, "RelevantRules", index)
    before = (GlossaryRule("Alice", "A", "en"), GlossaryRule("Bob", "B", "en"))
    after = (before[0], replace(before[1], target="Changed"))
    guard = BatchRuleGuard(before, after)
    for i in range(20):
        assert not guard.changed_rule_keys(f"Alice arrived {i}")
        assert guard.changed_rule_keys(f"Bob arrived {i}") == {("Bob", "en")}
    assert index.call_count == 2


def test_grouped_literals_keep_longest_overlap_and_original_spelling():
    matcher = GlossaryMatcher(["กขค", "กขคง", "ขคง", "ก", "é", "e\u0301", "+", "++"])
    assert tuple(matcher.find("กขคง ก e\u0301 ++")) == ("กขคง", "ก", "e\u0301", "é", "++")
    # A rejected short match must not hide the following valid match.
    assert tuple(GlossaryMatcher(["กข", "ขคง"]).find("กขคง")) == ("ขคง",)


def test_book_parse_shared_but_external_changes_and_receipts_checked(book):
    context, store, _ = book
    original = store.load()
    assert context.glossary_store().load() is original
    assert replace(context).glossary_store() is not store
    other = BookGlossaryStore.for_directory(context.directory)
    other.save(replace(original, revision=original.revision + 1))
    assert store.load().revision == original.revision + 1
    path = context.directory / "format_publication.json"
    receipt = json.loads(path.read_text(encoding="utf-8"))
    receipt["published_digest"] = "0" * 64
    path.write_text(json.dumps(receipt), encoding="utf-8")
    assert store.load() is None and store.corrupt_error


def test_attempt_batch_keeps_each_row_identity(book):
    win = check_window(book, count=3, target="Other")
    rows = tuple(win._document.row(i) for i in (2, 0, 1))
    rules = win._effective_glossary_rules()
    assert repair_attempt_entries(rows, "en", rules) == tuple(
        repair_attempt_entry(row, "en", relevant_rules_digest(row.source, rules)) for row in rows
    )


@pytest.mark.parametrize("save_first", [True, False])
def test_terminal_and_save_share_one_automatic_check(book, save_first):
    win = check_window(book, count=3, target="Other")
    doc = win._document
    win._term_finished_runs = {"run": True}
    win._term_run_bindings = {"run": (book[0], doc, doc.version)}
    win._term_committed_rows = {"run": (doc.version, {0, 1, 2})}
    win._start_term_consistency_repair = Mock()
    if save_first:
        win._auto_term_local_sync()
    win._watch_term_open_run("run")
    win._auto_term_local_sync()
    win._start_term_consistency_repair.assert_called_once_with(auto=True, allow_auto_paid=True)
    doc.update_target(0, "Edited", manually_edited=True)
    win._auto_term_local_sync()
    assert win._start_term_consistency_repair.call_count == 2


@pytest.mark.parametrize("interruption", ["none", "edit", "stop", "language", "failure"])
def test_background_check_revalidates_before_reserving_or_dispatching(
    book, monkeypatch, interruption
):
    win = check_window(book, count=4, target="Other")
    runtime = book[2].runtime
    ui = threading.get_ident()
    writes = []
    lookups = []
    sent = []
    commit = BookStateMutation.commit
    lookup = runtime.available_term_attempts
    reserve = Mock(wraps=runtime.reserve_term_attempts)
    marker = threading.Event()

    def write(mutation, *args, **kwargs):
        writes.append(threading.get_ident())
        if interruption == "failure":
            raise OSError("test publication failure")
        result = commit(mutation, *args, **kwargs)
        if result.document.consistency.open_runs:
            marker.set()
        return result

    def available(entries):
        lookups.append(threading.get_ident())
        return lookup(entries)

    def dispatch(indices, **kwargs):
        sent.append((threading.get_ident(), tuple(indices)))
        win.translation_controller.is_translating = True
        return True

    monkeypatch.setattr(BookStateMutation, "commit", write)
    monkeypatch.setattr(runtime, "available_term_attempts", available)
    monkeypatch.setattr(runtime, "reserve_term_attempts", reserve)
    win.translation_controller.retranslate_indices = Mock(side_effect=dispatch)
    win._watch_term_open_run = Mock()
    win._start_term_consistency_repair(auto=True, allow_auto_paid=True)
    if interruption in ("stop", "edit", "language"):
        win.root.pump_until(marker.is_set)
        if interruption == "stop":
            win.stop_term_sync()
        elif interruption == "language":
            win.config_manager.get_app_config = lambda: {"target_language": "fr"}
        else:
            win._document.update_target(0, "Edited", manually_edited=True)
    win.root.pump_until(lambda: not win._term_plan_busy and not win.root.pending)
    worker = getattr(win, "_term_cache_worker", None)
    if worker is not None:
        worker.join(5)
    assert lookups and writes and ui not in lookups + writes
    if interruption == "none":
        assert sent == [(ui, (0, 1, 2, 3))]
        reserve.assert_called_once()
    else:
        assert not sent
        reserve.assert_not_called()
        win.root.pump_until(lambda: not book[1].load().consistency.open_runs)
