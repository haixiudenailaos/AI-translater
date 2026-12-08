"""Whole-book restores retain publication evidence for untouched external projects."""

import json

import pytest

from src.application import format_receipts
from src.application.book_format_migration import BookFormatMigration
from src.application.document_state_store import DocumentStateStore
from tests.test_term_project_publication_2026_12_06 import project_book  # noqa: F401


def test_book_restore_preserves_newer_external_project_receipt(project_book):  # noqa: F811
    registry, repository, project, context = project_book
    service = BookFormatMigration(context)
    backup = service.create_upgrade_backup()
    project.translated_lines = ["New project"]
    repository.save(project)
    name = f"{project.project_id}.json"
    before = format_receipts.read_publication(context.directory, artifact=name)
    result = service.restore_backup(backup)
    assert result.restored, result.reason
    assert repository.load(project.project_id).translated_lines == ["New project"]
    assert format_receipts.read_publication(context.directory, artifact=name) == before
    assert (
        DocumentStateStore(context.state_path).load().published_digest == before["published_digest"]
    )
    record = json.loads(registry.registry_path.read_text(encoding="utf-8"))["books"][
        context.book_id
    ]
    assert record["published_digest"] == before["published_digest"]


def test_book_restore_does_not_legitimize_external_project_changes(project_book):  # noqa: F811
    _, repository, project, context = project_book
    service = BookFormatMigration(context)
    backup = service.create_upgrade_backup()
    project.translated_lines = ["Legitimate project"]
    repository.save(project)
    path = repository.projects_dir / f"{project.project_id}.json"
    before = format_receipts.read_publication(context.directory, artifact=path.name)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["translated_lines"] = ["External changes"]
    path.write_text(json.dumps(data), encoding="utf-8")
    result = service.restore_backup(backup)
    assert result.restored, result.reason
    assert format_receipts.read_publication(context.directory, artifact=path.name) == before
    with pytest.raises(format_receipts.FormatPublicationError):
        repository.load(project.project_id)


def test_receipt_merge_failure_compensates_book_and_registry(project_book, monkeypatch):  # noqa: F811
    registry, repository, project, context = project_book
    service = BookFormatMigration(context)
    backup = service.create_upgrade_backup()
    project.translated_lines = ["New project"]
    repository.save(project)
    receipt_before = (context.directory / "format_publication.json").read_bytes()
    state_before = context.state_path.read_bytes()
    sync = service._sync_publication_receipt
    calls = 0

    def fail_after_first_sync():
        nonlocal calls
        calls += 1
        sync()
        if calls == 1:
            raise OSError("receipt merge interrupted")

    monkeypatch.setattr(service, "_sync_publication_receipt", fail_after_first_sync)
    result = service.restore_backup(backup)
    assert not result.restored and "merge interrupted" in result.reason
    assert calls == 2
    assert (context.directory / "format_publication.json").read_bytes() == receipt_before
    assert context.state_path.read_bytes() == state_before
    assert repository.load(project.project_id).translated_lines == ["New project"]
    current = format_receipts.read_publication(context.directory)
    record = json.loads(registry.registry_path.read_text(encoding="utf-8"))["books"][
        context.book_id
    ]
    assert record["published_digest"] == current["published_digest"]
