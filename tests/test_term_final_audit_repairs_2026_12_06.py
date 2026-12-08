"""Production regressions from both December 6 audits."""

import hashlib
import json
import sqlite3
from dataclasses import replace
from threading import get_ident
from unittest.mock import Mock

import pytest

from src.application.book_format_migration import BookFormatMigration
from src.application.book_glossary_store import BookGlossaryStore, book_glossary_path
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.candidate_store import CandidateStore
from src.application.document_state_store import DocumentStateStore
from src.application.translation_document import TranslationDocument
from src.domain.book_consistency import ConsistencyState, PendingSyncChange
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.project import UnsupportedProjectVersion
from src.domain.term_candidate import CandidateDocument
from src.infrastructure.book_runtime_store import BookRuntimeStore, RuntimeStoreError
from src.infrastructure.project_repository import ProjectRepository
from tests.test_term_audit_regressions import saved_window as audit_saved_window


@pytest.fixture(name="saved_window")
def audit_window(tmp_path):
    yield from audit_saved_window.__wrapped__(tmp_path)


def commit_body(context, value, token):
    document = TranslationDocument()
    document.replace(["Alice"], [value])
    coordinator = BookSaveCoordinator(context)
    try:
        coordinator.prepare(token)
        (context.directory / "clipboard_target.txt").write_text(value, encoding="utf-8")
        coordinator.commit(
            save_token=token,
            generation=document.version,
            target_lines=(value,),
            row_payload=document.metadata_snapshot(),
        )
    finally:
        coordinator.close()


def test_restore_restores_body_and_passes_real_reopen(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    commit_body(context, "old", "first")
    service = BookFormatMigration(context)
    backup = service.create_upgrade_backup()
    commit_body(context, "new", "second")
    result = service.restore_backup(backup)
    assert result.restored, result.reason
    assert service.read_body_lines() == ["old"]
    coordinator = BookSaveCoordinator(context)
    try:
        assert coordinator.reconcile_reopen(("old",))
    finally:
        coordinator.close()
    assert "1 行" in service.recovery_details(
        next(p for p in service.inspect_recovery() if p.backup_id == result.recovery_snapshot)
    )


def test_metadata_only_old_backup_rejects_changed_body(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    commit_body(context, "old", "first")
    service = BookFormatMigration(context)
    backup = service.create_upgrade_backup(
        files={
            context.glossary_path.name: context.glossary_path,
            context.state_path.name: context.state_path,
            context.runtime_db_path.name: context.runtime_db_path,
        }
    )
    commit_body(context, "new", "second")
    before = context.state_path.read_bytes()
    result = service.restore_backup(backup)
    assert not result.restored and "正文" in result.reason
    assert service.read_body_lines() == ["new"] and context.state_path.read_bytes() == before


@pytest.mark.parametrize("kind", ["txt", "clipboard"])
def test_registration_retry_reuses_prepared_uuid(tmp_path, monkeypatch, kind):
    source = tmp_path / "source.txt"
    source.write_text("Alice", encoding="utf-8")
    registry = BookRegistry(tmp_path / "books")
    original = registry._save_data
    monkeypatch.setattr(registry, "_save_data", Mock(side_effect=OSError("disk full")))
    kwargs = {"source_path": source} if kind == "txt" else {"clipboard_source": "Alice"}
    with pytest.raises(OSError):
        registry.resolve_or_create(kind, **kwargs)
    ids = [p.name for p in registry.books_dir.iterdir() if p.is_dir() and len(p.name) == 32]
    monkeypatch.setattr(registry, "_save_data", original)
    context = registry.resolve_or_create(kind, **kwargs)
    assert ids == [context.book_id]
    assert not list((registry.books_dir / ".imports").glob("*.json"))


def test_migration_copy_failure_never_registers_partial_book(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    pid = "a" * 16
    legacy = BookGlossaryStore(book_glossary_path(projects, pid))
    legacy.save(
        BookGlossaryDocument(
            book_id="legacy",
            entities=(
                BookEntity(
                    id="alice", label="Alice", rules=(BookAliasRule("Alice", "爱丽丝", "zh"),)
                ),
            ),
        )
    )
    legacy.previous_path.write_bytes(legacy.path.read_bytes())
    registry = BookRegistry(tmp_path / "books")
    import src.application.book_registry as module

    copy = module.shutil.copyfile
    monkeypatch.setattr(module.shutil, "copyfile", Mock(side_effect=OSError("copy failed")))
    with pytest.raises(OSError):
        registry.migrate_legacy_project(pid, legacy.path)
    assert registry.find_by_project(pid) is None
    monkeypatch.setattr(module.shutil, "copyfile", copy)
    context = registry.migrate_legacy_project(pid, legacy.path)
    assert context.glossary_store().load().confirmed_rules()[0].target == "爱丽丝"
    assert BookGlossaryStore.for_project(projects, pid).path == context.glossary_path
    assert legacy.path.exists()


def test_future_project_and_database_are_byte_preserved(tmp_path):
    repository = ProjectRepository(tmp_path / "projects")
    project = repository.projects_dir / ("a" * 16 + ".json")
    project.write_text(json.dumps({"schema_version": 999}), encoding="utf-8")
    before = project.read_bytes()
    with pytest.raises(UnsupportedProjectVersion):
        repository.load("a" * 16)
    assert project.read_bytes() == before and not list(project.parent.glob("*.corrupt*"))
    database = tmp_path / "future.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute("PRAGMA user_version=999")
    before = database.read_bytes()
    with pytest.raises(RuntimeStoreError):
        BookRuntimeStore(database)
    assert database.read_bytes() == before
    assert not database.with_name(database.name + "-wal").exists()


def test_changed_source_choice_and_explicit_reuse(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("Alice", encoding="utf-8")
    registry = BookRegistry(tmp_path / "books")
    first = registry.resolve_or_create("txt", source_path=source)
    source.write_text("another book", encoding="utf-8")
    assert registry.source_changed(source)
    assert (
        registry.resolve_or_create("txt", source_path=source, conflict_policy="reuse").book_id
        == first.book_id
    )
    assert not registry.source_changed(source)
    assert (
        registry.resolve_or_create("txt", source_path=source, conflict_policy="new").book_id
        != first.book_id
    )


def test_corrupt_candidate_requires_confirmation_and_checks_concurrent_change(tmp_path):
    store = CandidateStore(tmp_path)
    store.candidates_path.write_bytes(b"broken")
    with pytest.raises(ValueError):
        store.save(CandidateDocument())
    digest = hashlib.sha256(b"broken").hexdigest()
    store.candidates_path.write_bytes(b"changed")
    with pytest.raises(ValueError):
        store.rebuild_corrupt(CandidateDocument(), expected_digest=digest)
    assert store.candidates_path.read_bytes() == b"changed"


def test_late_pending_event_does_not_regress_execution():
    latest = PendingSyncChange(rule_key="Alice|zh", language="zh", execution_revision=10)
    state = ConsistencyState().merge_pending(latest)
    assert state.merge_pending(replace(latest, execution_revision=2)) == state


# These fixtures create the historical rowid tables directly, including a
# different column order and v1's missing defaulted generation column. They do
# not mutate the version pragma on a newly-created current database.
@pytest.mark.parametrize("version", [1, 2])
def test_actual_old_rowid_ddl_upgrade_preserves_evidence(tmp_path, version):
    path = tmp_path / "old.sqlite3"
    generation = ", generation INTEGER NOT NULL DEFAULT 0" if version == 2 else ""
    with sqlite3.connect(path) as db:
        db.executescript(f"""
        CREATE TABLE document_rows(row_id TEXT PRIMARY KEY, row_index INTEGER NOT NULL, chapter_id TEXT NOT NULL DEFAULT '', source_sha TEXT NOT NULL DEFAULT '', target_sha TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT '', language_source TEXT NOT NULL DEFAULT '', manual INTEGER NOT NULL DEFAULT 0, edit_revision INTEGER NOT NULL DEFAULT 0, metadata_revision INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0);
        INSERT INTO document_rows(row_id,row_index) VALUES('row',0);
        CREATE TABLE row_rule_usage(language TEXT NOT NULL, rules_digest TEXT NOT NULL, row_id TEXT NOT NULL, batch_id TEXT NOT NULL, source_revision INTEGER NOT NULL DEFAULT 0 {generation}, PRIMARY KEY(row_id,language), FOREIGN KEY(row_id) REFERENCES document_rows(row_id) ON DELETE CASCADE);
        INSERT INTO row_rule_usage(language,rules_digest,row_id,batch_id,source_revision) VALUES('zh','digest','row','batch',7);
        CREATE TABLE row_rule_hits(source_key TEXT NOT NULL, language TEXT NOT NULL, row_id TEXT NOT NULL, PRIMARY KEY(row_id,language,source_key));
        INSERT INTO row_rule_hits VALUES('Alice','zh','row');
        CREATE TABLE usage_row_evidence(row_id TEXT NOT NULL, language TEXT NOT NULL, source_sha BLOB NOT NULL, target_sha BLOB NOT NULL, metadata_revision INTEGER NOT NULL, edit_revision INTEGER NOT NULL, PRIMARY KEY(row_id,language), FOREIGN KEY(row_id,language) REFERENCES row_rule_usage(row_id,language) ON DELETE CASCADE);
        INSERT INTO usage_row_evidence VALUES('row','zh',X'01',X'02',3,4);
        PRAGMA user_version={version};
        """)
    with BookRuntimeStore(path) as runtime:
        db = runtime._connection
        row = db.execute("SELECT * FROM row_rule_usage").fetchone()
        assert (row["row_id"], row["rules_digest"], row["source_revision"]) == ("row", "digest", 7)
        assert db.execute("SELECT source_key FROM row_rule_hits").fetchone()[0] == "Alice"
        assert db.execute("SELECT metadata_revision FROM usage_row_evidence").fetchone()[0] == 3
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert (
            "WITHOUT ROWID"
            in db.execute("SELECT sql FROM sqlite_master WHERE name='row_rule_usage'").fetchone()[0]
        )


def test_upgrade_failure_rolls_back_ddl_and_version(tmp_path, monkeypatch):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sentinel(value TEXT)")
        db.execute("PRAGMA user_version=1")
    monkeypatch.setattr(
        BookRuntimeStore, "_compact_usage_tables", Mock(side_effect=RuntimeError("injected"))
    )
    with pytest.raises(RuntimeError):
        BookRuntimeStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [
            ("sentinel",)
        ]


def test_usage_encoding_runs_on_worker(saved_window, tmp_path):
    window = saved_window
    main_thread = get_ident()
    encoded_threads = []

    def freeze():
        assert get_ident() == main_thread

        def encode():
            encoded_threads.append(get_ident())
            return (), (), ()

        return encode

    window._autosave.set_usage_provider(freeze)
    assert window._save_book_document(tmp_path / "worker.txt", True)
    assert len(encoded_threads) == 1 and encoded_threads[0] != main_thread


def test_old_prepare_tokens_remain_gc_roots(tmp_path):
    with BookRuntimeStore(tmp_path / "runtime.sqlite3") as runtime:
        runtime.put_prepare_token("unfinished", "rule_snapshot", {"digest": "keep"})
        runtime._connection.execute(
            "UPDATE prepare_tokens SET created_at='2000-01-01T00:00:00+00:00'"
        )
        runtime.gc()
        assert runtime.get_prepare_token("unfinished") is not None


def test_project_repository_migrates_schema2_and_queue_rules_follow_alias(tmp_path):
    from src.application.glossary_runtime import runtime_for_project
    from src.infrastructure.project_repository import compute_file_fingerprint, compute_project_id

    source = tmp_path / "novel.txt"
    source.write_text("Alice", encoding="utf-8")
    fingerprint = compute_file_fingerprint(source)
    pid = compute_project_id(str(source), fingerprint)
    projects = tmp_path / "projects"
    projects.mkdir()
    legacy = BookGlossaryStore(book_glossary_path(projects, pid))
    legacy.save(
        BookGlossaryDocument(
            entities=(
                BookEntity(id="e", label="Alice", rules=(BookAliasRule("Alice", "爱丽丝", "zh"),)),
            )
        )
    )
    path = projects / f"{pid}.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "project_id": pid,
                "source_path": str(source),
                "source_fingerprint": fingerprint,
                "file_type": "txt",
                "original_lines": ["Alice"],
                "translated_lines": ["旧译文"],
            }
        ),
        encoding="utf-8",
    )
    registry = BookRegistry(tmp_path / "books")
    project = ProjectRepository(projects, book_registry=registry).load(pid)
    context = registry.find_by_project(pid)
    assert context.book_id == project.book_id
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == 3
    assert context.glossary_store().load().confirmed_rules()[0].target == "爱丽丝"
    runtime = runtime_for_project(object(), projects, pid)
    assert runtime._book_provider.path == context.glossary_path
    state = DocumentStateStore(context.state_path).load()
    record = json.loads(registry.registry_path.read_text(encoding="utf-8"))["books"][
        context.book_id
    ]
    assert state.upgrade_id == record["upgrade_id"]
    assert (context.backups_dir / state.upgrade_id / "upgrade.json").exists()


def test_interrupted_upgrade_finishes_receipt_without_replacing_previous(tmp_path, monkeypatch):
    import src.application.format_receipts as receipts

    # A genuine unregistered schema-1 artifact, not an external rollback of
    # an already published schema-2 book (which must now be rejected).
    registry = BookRegistry(tmp_path / "books")
    context = registry.resolve_or_create("clipboard")
    store = context.glossary_store()
    raw = store.load().to_dict()
    raw["schema_version"] = 1
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    (context.directory / "format_publication.json").unlink()
    store.previous_path.write_bytes(b"older valid backup")
    publish = receipts.record_publication
    monkeypatch.setattr(receipts, "record_publication", Mock(side_effect=OSError("interrupted")))
    with pytest.raises(OSError):
        store.save(store.load())
    pending = json.loads(
        (context.directory / "format_upgrade_pending.json").read_text(encoding="utf-8")
    )
    upgrade = context.backups_dir / pending["upgrade_id"]
    assert (upgrade / store.previous_path.name).read_bytes() == b"older valid backup"
    monkeypatch.setattr(receipts, "record_publication", publish)
    receipts.resume_publication(context.directory)
    state = DocumentStateStore(context.state_path).load()
    record = json.loads(registry.registry_path.read_text(encoding="utf-8"))["books"][
        context.book_id
    ]
    assert state.upgrade_id == pending["upgrade_id"] == record["upgrade_id"]
    assert not (context.directory / "format_upgrade_pending.json").exists()
    assert any(
        p.backup_id == pending["upgrade_id"]
        for p in BookFormatMigration(context).inspect_recovery()
    )


def test_impact_accepts_single_pass_references_and_reuses_bounded_cache():
    from src.application.glossary_impact import analyze_book_rule_impact
    from src.domain.glossary import GlossaryRule
    from src.infrastructure.book_runtime_store import UsageRecord
    from tests.test_glossary_impact import make_project

    project = make_project(["Alice", "Bob", "Alice"], ["old", "old", "old"])
    old = (GlossaryRule("Alice", "old", "zh"), GlossaryRule("Bob", "old", "zh"))
    resolver = Mock(return_value=old)
    refs = (
        UsageRecord(str(i), "zh", "batch", "digest", row_index=i, hits=("Alice",)) for i in (0, 2)
    )
    report = analyze_book_rule_impact(
        project, (GlossaryRule("Alice", "new", "zh"),), usage_refs=refs, resolve_snapshot=resolver
    )
    assert report.historical_indices == (0, 2)
    assert report.affected_indices == (0, 2)
    resolver.assert_called_once_with("digest")


@pytest.mark.parametrize("accept", [False, True])
def test_failed_moved_epub_association_preserves_current_session(tmp_path, monkeypatch, accept):
    from src.application.book_registry import BookIdentityConflict
    from src.application.document_session import DocumentSession, SessionKind
    from tests.test_document_session import (
        _FakeEpubProcessor,
        _FakeFileHandler,
        _make_file_importer,
    )

    loaded = []
    importer = _make_file_importer(_FakeFileHandler(), _FakeEpubProcessor(), loaded=loaded)
    original = importer.session
    from types import SimpleNamespace

    def resolve(*args, **kwargs):
        if kwargs.get("conflict_policy") == "associate":
            raise OSError("disk full")
        raise BookIdentityConflict("id", str(tmp_path / "missing"), str(tmp_path / "moved"), "epub")

    importer.book_registry = SimpleNamespace(resolve_or_create=resolve)
    monkeypatch.setattr("src.ui.file_importer.messagebox.askyesno", Mock(return_value=accept))
    session = DocumentSession.create(
        SessionKind.EPUB, mapping_dir=tmp_path / "moved", source_lines=["Alice"]
    )
    assert not importer._commit_session(session)
    assert importer.session is original and not loaded


def test_restore_ui_uses_selected_version_and_never_reports_failed_reopen(
    saved_window, monkeypatch
):
    from types import SimpleNamespace

    window = saved_window
    window._document.clear_dirty()
    window._unsaved_edits = False
    window.file_importer.session.dirty = False
    migration = Mock()
    migration.verify_recovery.return_value = "已核验备份"
    monkeypatch.setattr(
        "src.ui.book_choice_dialog.run_book_worker",
        lambda _root, _status, work, **_kw: work(lambda: False),
    )
    context = window._book_context
    previews = [
        SimpleNamespace(
            restorable=True,
            backup_id=key,
            book_id=context.book_id,
            created_at="now",
            schema_version=2,
            glossary_digest="digest",
            files=(),
        )
        for key in ("older", "chosen")
    ]
    migration.inspect_recovery.return_value = previews
    migration.restore_backup.return_value = SimpleNamespace(restored=False, reason="reopen failed")
    monkeypatch.setattr(
        "src.application.book_format_migration.BookFormatMigration", Mock(return_value=migration)
    )
    monkeypatch.setattr("src.ui.book_choice_dialog.choose_book_item", Mock(return_value=1))
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", Mock(return_value=True))
    showinfo = Mock()
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", showinfo)
    monkeypatch.setattr("src.ui.main_window.messagebox.showerror", Mock())
    window._on_book_context_ready = Mock()
    window.restore_book_backup()
    migration.restore_backup.assert_called_once_with("chosen")
    showinfo.assert_not_called()


def test_txt_source_changed_after_backup_blocks_restore(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("Alice", encoding="utf-8")
    target = tmp_path / "target.txt"
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "txt", source_path=source, target_path=target
    )
    document = TranslationDocument()
    document.replace(["Alice"], ["old"])
    coordinator = BookSaveCoordinator(context)
    coordinator.prepare("saved")
    target.write_text("old", encoding="utf-8")
    coordinator.commit(
        save_token="saved",
        generation=document.version,
        target_lines=("old",),
        row_payload=document.metadata_snapshot(),
    )
    coordinator.close()
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    source.write_text("unrelated source", encoding="utf-8")
    result = migration.restore_backup(backup)
    assert not result.restored and "原文" in result.reason
    assert source.read_text(encoding="utf-8") == "unrelated source"


def test_epub_restore_pairs_exported_text_with_mapping(tmp_path):
    from src.infrastructure.mapping_repository import publish_mapping_file_update, save_translations

    mapping = tmp_path / "mapping"
    mapping.mkdir()
    publish_mapping_file_update(
        mapping,
        "content_mapping.json",
        {
            "project_info": {},
            "content_mappings": {
                "one": {"line_number": 1, "original_text": "Alice", "translated_text": "old"}
            },
        },
    )
    target = tmp_path / "epub_translation.txt"
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "epub", mapping_dir=mapping, target_path=target
    )

    def save(value, token):
        document = TranslationDocument()
        document.replace(["Alice"], [value])
        saver = BookSaveCoordinator(context)
        try:
            saver.prepare(token)
            target.write_text(value, encoding="utf-8")
            save_translations(str(mapping), [value])
            saver.commit(
                save_token=token,
                generation=document.version,
                target_lines=(value,),
                row_payload=document.metadata_snapshot(),
            )
        finally:
            saver.close()

    save("old", "first")
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    save("new", "second")
    result = migration.restore_backup(backup)
    assert result.restored, result.reason
    assert target.read_text(encoding="utf-8") == "old"
    assert migration.read_body_lines() == ["old"]
    assert migration.read_source_lines() == ["Alice"]


def test_clipboard_restore_after_save_as_restores_both_outputs(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    target = tmp_path / "saved_as.txt"
    context = context.with_target(target)
    commit_body(context, "old", "first")
    target.write_text("old", encoding="utf-8")
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    commit_body(context, "new", "second")
    target.write_text("new", encoding="utf-8")
    result = migration.restore_backup(backup)
    assert result.restored, result.reason
    assert target.read_text(encoding="utf-8") == "old"
    assert (context.directory / "clipboard_target.txt").read_text(encoding="utf-8") == "old"


def test_explicit_new_book_reopen_does_not_revert_to_old_project_alias(tmp_path):
    from src.application.document_session import DocumentSession, SessionKind
    from src.infrastructure.project_repository import compute_file_fingerprint, compute_project_id
    from tests.test_document_session import (
        _FakeEpubProcessor,
        _FakeFileHandler,
        _make_file_importer,
    )

    source = tmp_path / "source.txt"
    source.write_text("Alice", encoding="utf-8")
    projects = tmp_path / "projects"
    projects.mkdir()
    pid = compute_project_id(str(source), compute_file_fingerprint(source))
    legacy = BookGlossaryStore(book_glossary_path(projects, pid))
    legacy.save(BookGlossaryDocument())
    registry = BookRegistry(tmp_path / "books")
    old = registry.migrate_legacy_project(pid, legacy.path, source_path=source)
    chosen = registry.resolve_or_create("txt", source_path=source, conflict_policy="new")
    assert chosen.book_id != old.book_id
    importer = _make_file_importer(_FakeFileHandler(), _FakeEpubProcessor(), loaded=[])
    importer.book_registry = registry
    session = DocumentSession.create(SessionKind.TXT, source_path=source, source_lines=["Alice"])
    reopened = importer._resolve_book_context(session, interactive=False)
    assert reopened.book_id == chosen.book_id
    assert registry.find_by_project(pid).book_id == old.book_id
