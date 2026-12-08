"""Publication receipts stay authoritative through rollback and explicit recovery."""

import hashlib
import json
from dataclasses import replace

import pytest

from src.application import format_receipts
from src.application.book_format_migration import BookFormatMigration
from src.application.book_glossary_store import BookGlossaryStore
from src.application.book_registry import BookRegistry
from src.application.candidate_confirmation import confirm_candidate_rules
from src.application.candidate_store import CandidateStore
from src.domain.book_glossary import BookGlossaryDocument
from src.domain.term_candidate import CandidateDocument, TermCandidate


def candidates_document(revision=0):
    return CandidateDocument(document_revision=revision, candidates=(TermCandidate("c", "Alice"),))


@pytest.mark.parametrize("change", ["schema", "content", "missing"])
def test_candidate_publication_rejects_rollback_and_missing_file(tmp_path, change):
    store = CandidateStore(tmp_path)
    original = candidates_document(1)
    store.save(original)
    if change == "missing":
        store.candidates_path.unlink()
        before = None
    else:
        data = original.to_dict()
        data["schema_version" if change == "schema" else "document_revision"] = (
            1 if change == "schema" else 0
        )
        before = json.dumps(data).encode()
        store.candidates_path.write_bytes(before)
    assert store.load() is None
    assert store.corrupt_error
    with pytest.raises(ValueError):
        store.save(candidates_document(2))
    assert (
        store.candidates_path.read_bytes() if store.candidates_path.exists() else None
    ) == before


def test_candidate_load_finishes_exact_interrupted_publication(tmp_path, monkeypatch):
    store = CandidateStore(tmp_path)
    store.save(candidates_document(1))
    complete = format_receipts.record_publication
    monkeypatch.setattr(
        format_receipts,
        "record_publication",
        lambda *args: (_ for _ in ()).throw(OSError("receipt failed")),
    )
    with pytest.raises(OSError):
        store.save(candidates_document(2))
    monkeypatch.setattr(format_receipts, "record_publication", complete)
    assert store.load().document_revision == 2
    assert not list(tmp_path.glob("format_write_*.pending.json"))


def test_explicit_glossary_recovery_publishes_backup_receipt(tmp_path):
    store = BookGlossaryStore.for_directory(tmp_path)
    store.save(BookGlossaryDocument(book_id="book", revision=1))
    store.save(BookGlossaryDocument(book_id="book", revision=2))
    store.path.write_text("broken", encoding="utf-8")
    restored = store.recover_from_backup()
    assert restored.revision == 1 and not store.corrupt_error
    receipt = format_receipts.read_publication(tmp_path, artifact=store.path.name)
    assert receipt["published_digest"] == hashlib.sha256(store.path.read_bytes()).hexdigest()
    store.save(replace(restored, revision=3))
    assert store.load().revision == 3


def test_invalid_glossary_backup_never_replaces_current_file(tmp_path):
    store = BookGlossaryStore.for_directory(tmp_path)
    store.save(BookGlossaryDocument(book_id="book"))
    store.previous_path.write_text("broken backup", encoding="utf-8")
    before = store.path.read_bytes()
    with pytest.raises(ValueError):
        store.recover_from_backup()
    assert store.path.read_bytes() == before and store.load() is not None


@pytest.mark.parametrize("invalid", ["identity", "future_schema"])
def test_glossary_recovery_rejects_incompatible_backup(tmp_path, invalid):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    store = context.glossary_store()
    data = store.load().to_dict()
    if invalid == "identity":
        data["book_id"] = "other-book"
    else:
        data["schema_version"] = 1000
    store.previous_path.write_text(json.dumps(data), encoding="utf-8")
    before = store.path.read_bytes()
    with pytest.raises(ValueError):
        store.recover_from_backup()
    assert store.path.read_bytes() == before and store.load() is not None


@pytest.mark.parametrize("existing_book", [False, True])
def test_candidate_confirmation_compensation_restores_receipts(
    tmp_path, monkeypatch, existing_book
):
    books = BookGlossaryStore.for_directory(tmp_path)
    if existing_book:
        books.save(BookGlossaryDocument(book_id="book", revision=1))
    candidates = CandidateStore(tmp_path)
    expected = candidates_document()
    candidates.save(expected)
    save = candidates.save

    def fail_after_publication(document):
        save(document)
        raise OSError("candidate receipt interrupted")

    monkeypatch.setattr(candidates, "save", fail_after_publication)
    with pytest.raises(OSError, match="已回滚"):
        confirm_candidate_rules(
            candidates,
            expected,
            books,
            BookGlossaryDocument(book_id="book", revision=2),
            {"c": "confirmed"},
            "en",
        )
    assert candidates.load().to_dict() == expected.to_dict()
    restored = books.load()
    assert (restored.revision == 1) if existing_book else (restored is None)
    assert not books.corrupt_error and not candidates.corrupt_error
    assert not list(tmp_path.glob("format_write_*.pending.json"))


@pytest.mark.parametrize("fail_restore", [False, True])
def test_book_restore_clears_old_preparations_and_compensation_restores_them(
    tmp_path, monkeypatch, fail_restore
):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    store = context.glossary_store()
    store.save(replace(store.load(), revision=10))
    before = store.path.read_bytes()
    pending = context.directory / "format_write_interrupted.pending.json"
    pending_bytes = json.dumps(
        {
            "path": str(store.path),
            "before_digest": "external",
            "expected_digest": "prepared",
            "schema": 2,
            "upgrade_id": "",
        }
    ).encode()
    pending.write_bytes(pending_bytes)
    validate = migration._validate_backup

    def fail_canonical(*args, **kwargs):
        if fail_restore and kwargs.get("canonical"):
            raise OSError("canonical validation interrupted")
        return validate(*args, **kwargs)

    monkeypatch.setattr(migration, "_validate_backup", fail_canonical)
    result = migration.restore_backup(backup)
    assert result.restored is not fail_restore, result.reason
    if fail_restore:
        assert pending.read_bytes() == pending_bytes
        assert store.path.read_bytes() == before
    else:
        assert not pending.exists()
        assert store.load() is not None
