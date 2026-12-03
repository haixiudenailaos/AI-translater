"""Import compatibility and real translation-path cache regressions."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.document_session import DocumentSession, SessionKind
from src.core.epub_processor import EPUBProcessor
from src.domain.project import TranslationProject
from src.infrastructure.mapping_repository import (
    MappingGenerationError,
    load_line_chapter_ids,
    publish_mapping_file_update,
    read_content_mapping_snapshot,
)
from src.infrastructure.ruby_evidence import RUBY_EVIDENCE_VERSION
from src.infrastructure.segment_extractor import compute_source_checksum
from src.ui.main_window import MainWindow
from tests.test_document_session import _FakeFileHandler, _make_file_importer
from tests.test_long_context_translation import make_engine
from tests.test_translation_output_recovery import make_transport_api, sse_response


def test_legacy_ruby_reimport_preserves_source_translation_and_time(
    tmp_app_paths, make_epub, monkeypatch
):
    path = make_epub(chapters=[("Chapter", ["<ruby>北京<rt>Běijīng</rt></ruby> welcomes Alice."])])
    processor = EPUBProcessor(app_paths=tmp_app_paths)
    result = processor.import_epub(str(path))
    root = Path(result["mapping_dir"])
    legacy = read_content_mapping_snapshot(root)
    expected = {}
    for key, entry in legacy["content_mappings"].items():
        if entry.get("ruby_evidence"):
            # Simulate a historic parser that included annotation in source text.
            entry["original_text"] = "北京Běijīng welcomes Alice."
            entry["source_checksum"] = compute_source_checksum(entry["original_text"])
        entry.pop("ruby_evidence", None)
        entry["translated_text"] = f"译文 {key}"
        entry["translated_at"] = "2026-11-01T10:20:30"
        expected[key] = (
            entry["original_text"],
            entry["source_checksum"],
            entry["translated_text"],
            entry["translated_at"],
        )
    publish_mapping_file_update(root, "content_mapping.json", legacy)
    manifest_path = root / "import_cache_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("ruby_evidence_version", None)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    from ebooklib import epub

    read = Mock(wraps=epub.read_epub)
    monkeypatch.setattr(epub, "read_epub", read)
    processor.import_epub(str(path))
    assert read.call_count == 1  # legacy cache refreshed once
    records = read_content_mapping_snapshot(root)["content_mappings"]
    assert set(records) == set(expected)
    for key, entry in records.items():
        assert (
            entry["original_text"],
            entry["source_checksum"],
            entry["translated_text"],
            entry["translated_at"],
        ) == expected[key]
    assert any(entry["ruby_evidence"] for entry in records.values())
    assert (
        json.loads(manifest_path.read_text(encoding="utf-8"))["ruby_evidence_version"]
        == RUBY_EVIDENCE_VERSION
    )
    processor.import_epub(str(path))
    assert read.call_count == 1  # updated import cache is reusable


def test_epub_chapter_metadata_survives_import_runtime_and_project_json(tmp_app_paths, make_epub):
    path = make_epub(chapters=[("One", ["Alice arrived."]), ("Two", ["Ира пришла."])])
    processor = EPUBProcessor(app_paths=tmp_app_paths)
    importer = _make_file_importer(_FakeFileHandler(), processor)
    result = importer._build_epub_import_result(path)
    assert result.succeeded, result.user_message
    session = result.session
    assert session is not None
    assert len(session.line_chapter_ids) == session.document.row_count
    assert len(set(session.line_chapter_ids)) == 2
    importer._session = session
    runtime = MainWindow._build_runtime_project(
        SimpleNamespace(_document=session.document, file_importer=importer)
    )
    restored = TranslationProject.from_dict(json.loads(json.dumps(runtime.to_dict())))
    assert restored.original_lines == session.document.source_lines()
    assert restored.line_chapter_ids == list(session.line_chapter_ids)


@pytest.mark.parametrize("old_hash", [None, "different-source-hash"])
def test_legacy_ruby_positions_are_not_reused_without_source_hash_proof(
    tmp_app_paths, make_epub, old_hash
):
    path = make_epub(chapters=[("Chapter", ["<ruby>北京<rt>Běijīng</rt></ruby>"])])
    processor = EPUBProcessor(app_paths=tmp_app_paths)
    result = processor.import_epub(str(path))
    root = Path(result["mapping_dir"])
    legacy = read_content_mapping_snapshot(root)
    legacy["project_info"]["source_content_hash"] = old_hash
    for entry in legacy["content_mappings"].values():
        if entry.pop("ruby_evidence", []):
            entry["original_text"] = "Unrelated old source"
            entry["source_checksum"] = compute_source_checksum(entry["original_text"])
            entry["translated_text"] = "不得复用"
            entry["translated_at"] = "2026-01-01T00:00:00"
    publish_mapping_file_update(root, "content_mapping.json", legacy)
    (root / "import_cache_manifest.json").unlink()
    processor.import_epub(str(path))
    ruby_entries = [
        entry
        for entry in read_content_mapping_snapshot(root)["content_mappings"].values()
        if entry["ruby_evidence"]
    ]
    assert ruby_entries
    assert all(entry["original_text"] != "Unrelated old source" for entry in ruby_entries)
    assert all(not entry["translated_text"] for entry in ruby_entries)


@pytest.mark.parametrize("invalid", [None, ["only-one"], "not-a-list"])
def test_old_or_unaligned_project_metadata_is_optional(invalid):
    data = {"original_lines": ["Alice", "Ира"], "line_chapter_ids": invalid}
    assert TranslationProject.from_dict(data).line_chapter_ids == []
    assert not DocumentSession.create(
        SessionKind.TXT, source_lines=["a", "b"], line_chapter_ids=["one"]
    ).line_chapter_ids


@pytest.mark.parametrize(
    "entries",
    [
        [{"line_number": 1, "original_text": "stale", "chapter_id": "x"}],
        [{"line_number": 2, "original_text": "Alice", "chapter_id": "x"}],
        [{"line_number": "bad", "original_text": "Alice", "chapter_id": "x"}],
        [None],
    ],
)
def test_invalid_optional_chapter_metadata_does_not_bind_to_wrong_source(tmp_path, entries):
    (tmp_path / "content_mapping.json").write_text(
        json.dumps({"content_mappings": {str(i): v for i, v in enumerate(entries)}}),
        encoding="utf-8",
    )
    assert load_line_chapter_ids(tmp_path, ["Alice"]) == [""]


def test_missing_chapter_metadata_degrades_but_corrupt_generation_stays_explicit(tmp_path):
    assert load_line_chapter_ids(tmp_path, ["Alice"]) == [""]
    (tmp_path / "mapping_manifest.json").write_text("not-json", encoding="utf-8")
    with pytest.raises(MappingGenerationError):
        load_line_chapter_ids(tmp_path, ["Alice"])


@pytest.mark.parametrize(("enabled", "expected_requests"), [(False, 2), (True, 1)])
def test_main_translation_path_uses_cache_only_when_enabled(enabled, expected_requests):
    calls = []

    def handler(request):
        calls.append(request)
        return sse_response("[LINE_001]译文")

    api = make_transport_api(handler, enable_cache=enabled)
    try:
        engine = make_engine(api)
        for _ in range(2):
            result = engine._translate_batch(["Ира arrived."], lambda *_: None, 0)
            assert result.is_success
            assert result.lines == ["译文"]
        assert len(calls) == expected_requests
    finally:
        api.close()
