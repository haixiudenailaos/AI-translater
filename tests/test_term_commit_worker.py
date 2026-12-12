"""Post-commit work must not block Tk or outlive the owning book runtime."""

from dataclasses import replace
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.term_commit_worker import TermCommitBatch, TermCommitWorker
from src.application.translation_document import TranslationDocument, TranslationRow
from src.domain.book_consistency import PendingSyncChange
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.ui.main_window import MainWindow


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice arrived."
    )
    store = context.glossary_store()
    store.save(
        BookGlossaryDocument(
            book_id=context.book_id,
            entities=(BookEntity(id="alice", rules=(BookAliasRule("Alice", "New", "en"),)),),
        )
    )
    runtime = context.runtime_store()
    worker = TermCommitWorker(store, runtime)
    yield context, store, runtime, worker
    worker.close()
    runtime.close()


def batch(**kwargs):
    return TermCommitBatch(
        "durable-run",
        "controller-run",
        "en",
        (TranslationRow("Alice arrived.", "Wrong arrived.", row_id="row1"),),
        **kwargs,
    )


def test_submit_does_not_wait_for_book_io_and_owns_row_copies(book, monkeypatch):
    _, store, _, worker = book
    entered, release = Event(), Event()
    original_load = store.load
    main_thread = get_ident()
    threads = []

    def load():
        threads.append(get_ident())
        entered.set()
        assert release.wait(5)
        return original_load()

    monkeypatch.setattr(store, "load", load)
    value = batch()
    try:
        worker.submit(value, ())
        assert entered.wait(5)
        assert worker.has_pending(value.run_id)
        value.rows[0].target = "New arrived."
    finally:
        release.set()
        worker.close()
    # Even a completed job remains pending until errors have been delivered.
    assert worker.has_pending(value.run_id)
    results = worker.drain()
    assert len(results) == 1 and results[0][1] is None
    assert not worker.has_pending()
    assert main_thread not in threads
    assert "Alice\x1fen" in original_load().consistency.pending_sync_changes


def test_ordered_commits_preserve_existing_receipts_and_paid_budget(book):
    _, store, runtime, worker = book
    doc = store.load()
    receipt = PendingSyncChange("Alice\x1fen", language="en", change_group="existing", attempts=1)
    store.save(replace(doc, consistency=doc.consistency.merge_pending(receipt)))
    rules = (GlossaryRule("Alice", "New", "en"),)
    first = batch(mode="term_recheck", rule_objects=rules)
    with pytest.MonkeyPatch.context() as patcher:
        carry = Mock(wraps=runtime.carry_term_attempts)
        patcher.setattr(runtime, "carry_term_attempts", carry)
        worker.submit(first, ())
        worker.submit(batch(rules_json="[]"), ())
        worker.close()
        assert carry.call_count == 1
        assert carry.call_args.args[1] == "durable-run"
    results = worker.drain()
    assert all(error is None for _, error in results)
    assert [value.mode for value, _ in results] == ["term_recheck", ""]
    pending = store.load().consistency.pending_sync_changes["Alice\x1fen"]
    assert pending.change_group == "existing" and pending.attempts == 1


def test_background_failure_is_delivered_and_stops_matching_run(book, monkeypatch):
    _, store, _, worker = book

    def fail():
        raise OSError("disk unavailable")

    monkeypatch.setattr(store, "load", fail)
    worker.submit(batch(), ())
    worker.close()
    win = MainWindow.__new__(MainWindow)
    win._book_save_coordinator = SimpleNamespace(term_commit_worker=worker)
    win.translation_controller = SimpleNamespace(
        _current_run_id="controller-run", stop_translation=Mock()
    )
    win.update_status = Mock()
    win._release_book_write_if_idle = Mock()
    win._drain_term_commit_results()
    assert win._term_sync_paused
    assert "disk unavailable" in win.update_status.call_args.args[0]
    win.translation_controller.stop_translation.assert_called_once()
    assert not worker.has_pending()


def test_ui_enqueues_without_loading_effective_book_rules(book, monkeypatch):
    _, store, runtime, worker = book
    entered, release = Event(), Event()
    original_load = store.load

    def load():
        entered.set()
        assert release.wait(5)
        return original_load()

    monkeypatch.setattr(store, "load", load)
    win = MainWindow.__new__(MainWindow)
    win._document = TranslationDocument([TranslationRow("Alice", "Wrong")])
    win._book_glossary_store_for_state = lambda: store
    win._book_save_coordinator = SimpleNamespace(runtime=runtime, term_commit_worker=worker)
    win._term_controller_runs = {"controller-run": "durable-run"}
    win._effective_glossary_rules = Mock(side_effect=AssertionError("UI must not scan book rules"))
    win.config_manager = SimpleNamespace(get_glossary_rules=lambda language: ())
    win._ensure_global_glossary_readable = Mock()
    win.translation_controller = SimpleNamespace(_result_target_language="en")
    try:
        win._on_term_rows_committed("controller-run", (0,), 3)
        assert entered.wait(5)
        win._document.update_target(0, "New", manually_edited=True)
        assert win._term_committed_rows == {"durable-run": (3, {0})}
    finally:
        release.set()
        worker.close()
    assert worker.drain()[0][1] is None
    assert "Alice\x1fen" in original_load().consistency.pending_sync_changes


def test_pending_commit_holds_lease_and_delays_followup():
    win = MainWindow.__new__(MainWindow)
    worker = SimpleNamespace(has_pending=lambda run_id=None: True, drain=lambda: [])
    win._book_save_coordinator = SimpleNamespace(term_commit_worker=worker)
    win._release_book_write_lease = Mock()
    assert not win._release_book_write_if_idle()
    win._release_book_write_lease.assert_not_called()
    context, document = object(), object()
    win._current_book_context = lambda: context
    win._document = document
    win._term_run_bindings = {"durable-run": (context, document)}
    win.root = SimpleNamespace(after=Mock())
    win._finish_term_open_run = Mock()
    win._watch_term_open_run("durable-run")
    win._finish_term_open_run.assert_not_called()
    assert win.root.after.call_args.args[0] == 50


def test_coordinator_closes_worker_before_runtime(tmp_path, monkeypatch):
    context = BookRegistry(tmp_path / "books").resolve_or_create("clipboard", clipboard_source="A")
    coordinator = BookSaveCoordinator(context)
    order = []
    worker_close = coordinator.term_commit_worker.close
    runtime_close = coordinator.runtime.close

    def close_worker():
        order.append("worker")
        worker_close()

    def close_runtime():
        order.append("runtime")
        runtime_close()

    monkeypatch.setattr(coordinator.term_commit_worker, "close", close_worker)
    monkeypatch.setattr(coordinator.runtime, "close", close_runtime)
    coordinator.close()
    coordinator.close()
    assert order == ["worker", "runtime"]


def test_switch_finishes_old_book_writes_before_releasing_lease():
    win = MainWindow.__new__(MainWindow)
    order = []
    worker = SimpleNamespace(close=lambda: order.append("finished"))
    win._book_save_coordinator = SimpleNamespace(term_commit_worker=worker)
    win._release_book_write_lease = lambda: order.append("released")

    def stop_at_new_context():
        assert order == ["finished", "released"]
        raise RuntimeError("new context reached")

    win._book_output_paths = stop_at_new_context
    with pytest.raises(RuntimeError, match="new context reached"):
        win._on_book_context_ready(SimpleNamespace(target_path=None), object())
    assert order == ["finished", "released"]
