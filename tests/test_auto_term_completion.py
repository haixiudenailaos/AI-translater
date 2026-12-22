"""Translation terminal -> automatic consistency check. No model calls."""

import json
import threading
from dataclasses import replace
from unittest.mock import Mock

import pytest

from src.application.book_glossary_store import BookGlossaryStore
from src.application.book_state_mutation import BookStateMutation
from src.application.glossary_matching import GlossaryMatcher
from src.application.term_run_guard import (
    relevant_rules_digest,
    repair_attempt_entries,
    repair_attempt_entry,
)
from tests.test_term_reaudit_fixes_2026_12_06 import book as book_fixture
from tests.test_term_reaudit_fixes_2026_12_06 import check_window

book = book_fixture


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
