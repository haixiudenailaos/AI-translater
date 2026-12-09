"""Regressions for recovery, save preparation and terminology audit fixes."""

import gc
import json
import sqlite3
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_format_migration import BookFormatMigration
from src.application.book_glossary_store import BookGlossaryStore, book_glossary_path
from src.application.book_registry import BookRecoveryRequired, BookRegistry
from src.application.book_state_mutation import BookStateMutation, merge_term_change
from src.application.document_session import DocumentSession, SessionKind
from src.application.term_pending_overflow import all_pending
from src.bootstrap import _migrate_legacy_books_directory
from src.domain.book_consistency import PendingSyncChange
from src.domain.book_glossary import BookGlossaryDocument
from src.infrastructure.project_repository import compute_file_fingerprint, compute_project_id
from src.infrastructure.storage_paths import StoragePathResolver
from src.ui.file_importer import FileImporter
from src.ui.main_window import MainWindow
from tests.test_term_audit_regressions import saved_window as _saved_window


@pytest.fixture
def saved_window(tmp_path):
    yield from _saved_window.__wrapped__(tmp_path)


@pytest.mark.parametrize("broken_file", ["glossary_path", "state_path", "runtime_db_path"])
def test_registered_epub_reopens_with_recovery_only_context(tmp_path, monkeypatch, broken_file):
    registry = BookRegistry(tmp_path / "books")
    mapping = tmp_path / "mapping"
    original = registry.resolve_or_create("epub", mapping_dir=mapping)
    migration = BookFormatMigration(original)
    backup_id = migration.create_upgrade_backup()
    broken = getattr(original, broken_file)
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(BookRecoveryRequired) as failure:
        registry.resolve_or_create("epub", mapping_dir=mapping)
    assert failure.value.context.book_id == original.book_id

    importer = FileImporter(SimpleNamespace(), None, Mock(), Mock(), Mock(), Mock(), Mock())
    importer.book_registry = registry
    importer.background_book_loading = True
    importer.book_context_callback = Mock()
    monkeypatch.setattr(
        "src.ui.file_importer.threading.Thread", lambda **kw: SimpleNamespace(start=kw["target"])
    )
    monkeypatch.setattr(importer._ui_mailbox, "submit", lambda callback: callback())
    importer._open_book_in_background(
        DocumentSession.create(
            SessionKind.EPUB,
            mapping_dir=mapping,
            source_lines=["Alice"],
            target_lines=[""],
        )
    )
    assert importer.session.book_id == original.book_id
    assert importer.book_recovery_only and importer.prepared_book_coordinator is None
    if broken_file == "runtime_db_path":
        # SQLite 只读打开无效文件时可能重写文件头；只要求原文件仍在，恢复仍可用。
        assert broken.exists()
    else:
        assert broken.read_text(encoding="utf-8") == "{"
    assert migration.restore_backup(backup_id).restored
    assert registry.resolve_or_create("epub", mapping_dir=mapping).book_id == original.book_id


@pytest.mark.parametrize("missing", [False, True])
def test_restore_publication_failure_preserves_broken_current_files(tmp_path, monkeypatch, missing):
    context = BookRegistry(tmp_path / "books").resolve_or_create("clipboard")
    migration = BookFormatMigration(context)
    backup_id = migration.create_upgrade_backup()
    context.state_path.unlink()
    if missing:
        context.runtime_db_path.unlink()
    else:
        context.runtime_db_path.write_bytes(b"damaged database")
    validate = migration._validate_backup

    def fail_after_publish(directory, manifest, **kwargs):
        if kwargs.get("canonical"):
            raise OSError("injected post-publication verification failure")
        return validate(directory, manifest, **kwargs)

    monkeypatch.setattr(migration, "_validate_backup", fail_after_publish)
    result = migration.restore_backup(backup_id)
    assert not result.restored and result.recovery_snapshot
    assert "injected" in result.reason
    assert not context.state_path.exists()
    if missing:
        assert not context.runtime_db_path.exists()
    else:
        assert context.runtime_db_path.read_bytes() == b"damaged database"


def test_recovery_keeps_future_database_read_only(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create("clipboard")
    migration = BookFormatMigration(context)
    backup_id = migration.create_upgrade_backup()
    with sqlite3.connect(context.runtime_db_path) as connection:
        connection.execute("PRAGMA user_version=999")
    original = context.runtime_db_path.read_bytes()
    result = migration.restore_backup(backup_id)
    assert not result.restored and "过新" in result.reason
    assert context.runtime_db_path.read_bytes() == original


def test_recovery_rejects_changed_selection_and_lists_corrupt_receipt(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create("clipboard")
    migration = BookFormatMigration(context)
    backup_id = migration.create_upgrade_backup()
    wrong = migration.backups_dir / "malformed"
    wrong.mkdir()
    (wrong / "upgrade.json").write_text("[]", encoding="utf-8")
    previews = {item.backup_id: item for item in migration.inspect_recovery(verify=False)}
    assert not previews["malformed"].restorable
    selected = previews[backup_id]
    migration.verify_recovery(selected, cancelled=lambda: False)
    receipt = migration.backups_dir / backup_id / "upgrade.json"
    updated = json.loads(receipt.read_text(encoding="utf-8"))
    updated["created_at"] = "changed"
    receipt.write_text(json.dumps(updated), encoding="utf-8")
    result = migration.restore_backup(backup_id, manifest_digest=selected.manifest_digest)
    assert not result.restored and "重新核验" in result.reason


def test_only_selected_backup_is_fully_validated(tmp_path, monkeypatch):
    context = BookRegistry(tmp_path / "books").resolve_or_create("clipboard")
    migration = BookFormatMigration(context)
    first, selected = (migration.create_upgrade_backup() for _ in range(2))
    validate = Mock(wraps=migration._validate_backup)
    monkeypatch.setattr(migration, "_validate_backup", validate)
    previews = migration.inspect_recovery(verify=False)
    assert {item.backup_id for item in previews} == {first, selected}
    validate.assert_not_called()
    preview = next(item for item in previews if item.backup_id == selected)
    assert "正文差异" in migration.verify_recovery(preview, cancelled=lambda: False)
    assert validate.call_args.args[0].name == selected
    with pytest.raises(InterruptedError):
        migration.verify_recovery(preview, cancelled=lambda: True)
    assert context.glossary_path.is_file()


def test_recovery_worker_keeps_tk_events_running():
    import tkinter as tk

    from src.ui.book_choice_dialog import run_book_worker

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(str(exc))
    try:
        owner = threading.get_ident()
        heartbeat = threading.Event()
        root.after(30, heartbeat.set)

        def verify(_cancelled):
            assert threading.get_ident() != owner
            assert heartbeat.wait(2)
            return "checked"

        assert run_book_worker(root, "核验备份", verify) == "checked"

        observed_cancel = threading.Event()

        def verify_until_cancelled(cancelled):
            for _ in range(100):
                if cancelled():
                    observed_cancel.set()
                    break
                observed_cancel.wait(0.02)

        def cancel_from_tk():
            dialog = next(item for item in root.winfo_children() if isinstance(item, tk.Toplevel))
            root.tk.call(dialog.protocol("WM_DELETE_WINDOW"))

        root.after(30, cancel_from_tk)
        assert run_book_worker(root, "取消核验备份", verify_until_cancelled) is None
        assert observed_cancel.wait(2)
    finally:
        root.destroy()
        # Destroying widgets does not break the Python callback cycles retaining
        # their Tcl interpreter. Finalize it here, on its owning thread, before
        # a later autosave worker can trigger cyclic GC.
        root = None
        gc.collect()


def test_recovery_worker_cleanup_survives_background_gc():
    script = """
import faulthandler
import gc
import threading
import tkinter as tk
import weakref

import pytest

from tests.test_term_review_all_fixes import test_recovery_worker_keeps_tk_events_running

faulthandler.enable()
# Keep cyclic Tk objects alive until explicit cleanup, regardless of allocations.
gc.disable()
roots = []
original_init = tk.Tk.__init__
def track_root(self, *args, **kwargs):
    original_init(self, *args, **kwargs)
    roots.append(weakref.ref(self))
tk.Tk.__init__ = track_root
try:
    test_recovery_worker_keeps_tk_events_running()
except pytest.skip.Exception as exc:
    print(exc)
    raise SystemExit(77)
worker = threading.Thread(target=gc.collect)
worker.start()
worker.join(5)
assert not worker.is_alive()
assert roots and all(ref() is None for ref in roots)
"""
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode == 77:
        pytest.skip(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_save_prepare_keeps_existing_body_and_dirty_edit(saved_window, tmp_path):
    window = saved_window
    output = tmp_path / "output.txt"
    output.write_text("old", encoding="utf-8")
    context = window._book_context
    manifest = context.state_path.read_bytes()
    context.state_path.unlink()
    assert not window._save_book_document(output, synchronous=True)
    assert output.read_text(encoding="utf-8") == "old"
    assert not context.state_path.exists()
    assert window.has_unsaved_changes
    context.state_path.write_bytes(manifest)
    assert window._save_book_document(output, synchronous=True)
    assert output.read_text(encoding="utf-8") == "new"


def test_retry_without_dispatch_preserves_previous_slots(saved_window, monkeypatch):
    window = saved_window
    row_id = window._document.row(0).row_id
    entries = [("slot-a", row_id, "a"), ("slot-b", row_id, "b")]
    runtime = window._book_save_coordinator.runtime
    assert runtime.reserve_term_attempts(entries, "paid")
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **k: True)
    window._ensure_term_storage_writable = Mock()
    window._start_term_consistency_repair = Mock()
    window.retry_selected_term_repairs([0])
    window._start_term_consistency_repair.assert_called_once_with(
        auto=False, selected_row_ids=frozenset({row_id}), explicit_retry=True
    )
    assert runtime.available_term_attempts(entries) == (False, False)
    assert runtime.reserve_term_attempts(entries[:1], "explicit", retry=True)
    runtime.release_unstarted_term_attempts("explicit")
    assert runtime.available_term_attempts(entries) == (False, False)


def test_overflow_preserves_paid_and_undo_references_and_clears_after_language_check(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("src.domain.book_consistency.MAX_PENDING_SYNC_CHANGES", 1)
    context = BookRegistry(tmp_path / "books").resolve_or_create("clipboard")
    store = context.glossary_store()
    with context.runtime_store() as runtime:
        mutation = BookStateMutation(store, runtime)
        for source in ("Alice", "Bob"):
            mutation.commit(
                lambda doc, source=source: merge_term_change(
                    doc,
                    source=source,
                    target="New",
                    language="en",
                    origin="user_edit",
                    pending=PendingSyncChange(
                        f"{source}\x1fen",
                        language="en",
                        retired_targets=("Old",),
                        change_group=f"group-{source}",
                        log_ref=f"{source}.jsonl",
                        attempts=1,
                    ),
                )
            )
        state = store.load().consistency
        assert len(state.pending_sync_changes) == 1 and state.requires_full_check
        spilled = all_pending(state, context.history_dir)["Bob\x1fen"]
        assert (spilled.change_group, spilled.log_ref, spilled.attempts) == (
            "group-Bob",
            "Bob.jsonl",
            1,
        )
        assert spilled.retired_targets == ("Old",)
        mutation.commit(
            lambda doc: replace(
                doc, consistency=replace(doc.consistency, requires_full_check=False)
            ),
            complete_pending_language="en",
        )
        state = store.load().consistency
        assert not state.pending_sync_changes and not state.pending_overflow_ref


@pytest.mark.parametrize("enabled, stop", [(True, False), (False, False), (True, True)])
def test_only_enabled_redo_schedules_a_fresh_plan(saved_window, enabled, stop):
    window = saved_window
    store = window._book_context.glossary_store()
    book = store.load()
    store.save(replace(book, consistency=replace(book.consistency, enabled=enabled)))
    window._start_term_consistency_repair = Mock()
    window._term_sync_epoch = 1
    window._term_sync_paused = True
    MainWindow._schedule_term_redo_check(window)
    if stop:
        window._term_sync_epoch += 1
    assert window.root.trigger_by_delay(0)
    assert window._start_term_consistency_repair.call_count == int(enabled and not stop)


def test_custom_book_root_migrates_existing_registry_and_resolves_custom_projects(
    tmp_path, tmp_app_paths
):
    records = tmp_path / "records"
    data = tmp_path / "data"
    paths = StoragePathResolver(tmp_app_paths).resolve(
        {"data_root": str(data), "translation_records_dir": str(records)}
    )
    assert paths.books_dir == data / "books"
    source = tmp_path / "source.txt"
    source.write_text("Alice", encoding="utf-8")
    old = BookRegistry(records / "books")
    original = old.resolve_or_create("txt", source_path=source)
    project_id = compute_project_id(str(source), compute_file_fingerprint(source))
    old.associate_project(project_id, original.book_id)
    database_uuid = original.state_store().load().database_uuid
    assert _migrate_legacy_books_directory(paths) == paths
    registry = BookRegistry(paths.books_dir, projects_dir=paths.projects_dir)
    moved = registry.find_by_project(project_id)
    assert moved.book_id == original.book_id and moved.directory.parent == paths.books_dir
    with moved.runtime_store() as runtime:
        assert runtime.database_uuid() == database_uuid
    assert original.glossary_path.exists()
    flat = book_glossary_path(paths.projects_dir, project_id)
    flat.parent.mkdir(parents=True, exist_ok=True)
    BookGlossaryStore(flat).save(BookGlossaryDocument())
    assert FileImporter._legacy_project_id(registry, source) == project_id
    assert (
        BookGlossaryStore.for_project(
            paths.projects_dir, project_id, books_dir=paths.books_dir
        ).path
        == moved.glossary_path
    )
    assert source in moved.write_resources(write_source=True)
    assert source not in moved.write_resources()
