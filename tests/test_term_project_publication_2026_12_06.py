"""Project publication and exact recovery preserve the registered format boundary."""

import hashlib
import json

import pytest

from src.application import format_receipts
from src.application.book_registry import BookRegistry
from src.application.document_state_store import DocumentStateStore
from src.infrastructure.project_repository import ProjectRepository


@pytest.fixture
def project_book(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("Alice", encoding="utf-8")
    registry = BookRegistry(tmp_path / "books")
    repository = ProjectRepository(tmp_path / "projects", book_registry=registry)
    project = repository.create(
        source_path=str(source),
        source_fingerprint="fingerprint",
        file_type="txt",
        mapping_dir="",
        original_lines=["Alice"],
    )
    repository.save(project)
    return registry, repository, project, registry.book(project.book_id)


@pytest.mark.parametrize("change", ["schema", "content", "missing"])
def test_project_rejects_published_rollback(project_book, change):
    _, repository, project, context = project_book
    path = repository.projects_dir / f"{project.project_id}.json"
    glossary_receipt = format_receipts.read_publication(
        context.directory, artifact=context.glossary_path.name
    )
    if change == "missing":
        path.unlink()
        changed = None
    else:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if change == "schema":
            payload["schema_version"] = 2
            payload.pop("book_id", None)
        else:
            payload["translated_lines"] = ["external"]
        changed = json.dumps(payload).encode()
        path.write_bytes(changed)
    with pytest.raises(format_receipts.FormatPublicationError):
        repository.load(project.project_id)
    with pytest.raises(format_receipts.FormatPublicationError):
        repository.save(project)
    assert (path.read_bytes() if path.exists() else None) == changed
    assert (
        format_receipts.read_publication(context.directory, artifact=context.glossary_path.name)
        == glossary_receipt
    )


def test_daily_project_receipt_and_interrupted_publish(project_book, monkeypatch):
    _, repository, project, context = project_book
    path = repository.projects_dir / f"{project.project_id}.json"
    project.translated_lines = ["New"]
    complete = format_receipts.record_publication
    monkeypatch.setattr(
        format_receipts,
        "record_publication",
        lambda *a: (_ for _ in ()).throw(OSError("receipt interrupted")),
    )
    with pytest.raises(OSError):
        repository.save(project)
    monkeypatch.setattr(format_receipts, "record_publication", complete)
    loaded = repository.load(project.project_id)
    assert loaded.translated_lines == ["New"]
    assert (
        format_receipts.read_publication(context.directory, artifact=path.name)["published_digest"]
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )
    assert not list(context.directory.glob("format_write_*.pending.json"))


def test_explicit_delete_recovery_resumes_and_preserves_other_receipts(project_book, monkeypatch):
    registry, _, project, context = project_book
    path = context.directory / "temporary.json"
    payload = {"schema_version": 1, "value": "temporary"}
    format_receipts.prepare_publication(context.directory, path, payload)
    from src.infrastructure.atomic_file import write_json_atomic

    write_json_atomic(path, payload)
    format_receipts.record_publication(context.directory, "", path, 1)
    remove = format_receipts._remove_publication
    monkeypatch.setattr(
        format_receipts,
        "_remove_publication",
        lambda *a: (_ for _ in ()).throw(OSError("delete receipt interrupted")),
    )
    with pytest.raises(OSError):
        format_receipts.restore_publication(context.directory, path, None)
    monkeypatch.setattr(format_receipts, "_remove_publication", remove)
    format_receipts.resume_publication(context.directory)
    assert not path.exists()
    assert not format_receipts.read_publication(context.directory, artifact=path.name)
    remaining = format_receipts.read_publication(context.directory)
    assert remaining["published_format"] == f"{project.project_id}.json"
    assert context.glossary_store().load() is not None
    assert (
        DocumentStateStore(context.state_path).load().published_digest
        == remaining["published_digest"]
    )
    assert (
        json.loads(registry.registry_path.read_text(encoding="utf-8"))["books"][context.book_id][
            "published_digest"
        ]
        == remaining["published_digest"]
    )
