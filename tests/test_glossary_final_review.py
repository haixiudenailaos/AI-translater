"""Failure atomicity, precise impact and capacity bounds from the final audit."""

import sys
from dataclasses import replace
from unittest.mock import Mock

import pytest

from src.application import candidate_confirmation, candidate_store, glossary_activity
from src.application.book_glossary_store import BookGlossaryStore
from src.application.candidate_confirmation import confirm_candidate_rules
from src.application.candidate_store import CandidateStore
from src.application.glossary_activity import BookActivity, encode_rules
from src.application.glossary_impact import analyze_book_rule_impact
from src.domain.glossary import GlossaryRule
from src.domain.project import TranslationProject
from src.domain.term_candidate import CandidateDocument, TermCandidate, TermOccurrence
from tests.test_candidate_scan_cancellation import window as scan_window
from tests.test_entity_glossary_review_fixes_round2 import (
    _close_candidate_runtime_handles as _close_candidate_runtime_handles,
)
from tests.test_entity_glossary_review_fixes_round2 import book_document, confirm_window


def test_stale_window_cannot_publish_formal_rule(tmp_path, monkeypatch):
    w = confirm_window(
        tmp_path, monkeypatch, TermCandidate("c", "Alice", suggested_target="艾丽斯")
    )
    w._candidate_document = replace(w._candidate_document, source_fingerprint="old")
    w._candidate_store.save(replace(w._candidate_document, source_fingerprint="new"))
    w.confirm_selected_candidates()
    assert not w.book_store.path.exists()
    assert w._book_document.entities == ()
    assert w._candidate_store.load().source_fingerprint == "new"


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("after_replace", [False, True])
def test_confirmation_rolls_back_both_files_on_status_failure(
    tmp_path, monkeypatch, existing, after_replace
):
    books = BookGlossaryStore.for_directory(tmp_path)
    if existing:
        books.save(book_document(1))
    candidates = CandidateStore(tmp_path)
    expected = CandidateDocument(source_fingerprint="fp", candidates=(TermCandidate("c", "Alice"),))
    candidates.save(expected)
    before_book = books.path.read_bytes() if existing else None
    before_candidates = candidates.candidates_path.read_bytes()
    original_save = candidates.save

    def fail(document):
        if after_replace:
            original_save(document)
        raise OSError("status failed")

    monkeypatch.setattr(candidates, "save", fail)
    with pytest.raises(OSError, match="已回滚"):
        confirm_candidate_rules(
            candidates, expected, books, book_document(2), {"c": "confirmed"}, "zh"
        )
    assert (books.path.read_bytes() if books.path.exists() else None) == before_book
    assert candidates.candidates_path.read_bytes() == before_candidates


def test_confirmation_explicitly_reports_failed_rollback(tmp_path, monkeypatch):
    books = BookGlossaryStore.for_directory(tmp_path)
    books.save(book_document(1))
    candidates = CandidateStore(tmp_path)
    expected = CandidateDocument(candidates=(TermCandidate("c", "Alice"),))
    candidates.save(expected)
    monkeypatch.setattr(candidates, "save", Mock(side_effect=OSError("status failed")))
    monkeypatch.setattr(candidate_confirmation, "_restore", Mock(side_effect=OSError("read only")))
    with pytest.raises(OSError, match="回滚失败"):
        confirm_candidate_rules(
            candidates, expected, books, book_document(2), {"c": "confirmed"}, "zh"
        )
    assert books.previous_path.exists()


def test_confirmation_preserves_new_background_candidates(tmp_path):
    books = BookGlossaryStore.for_directory(tmp_path)
    store = CandidateStore(tmp_path)
    stale = CandidateDocument(source_fingerprint="fp", candidates=(TermCandidate("c", "Alice"),))
    latest = replace(stale, candidates=(*stale.candidates, TermCandidate("b", "Bob", frequency=5)))
    store.save(latest)
    result = confirm_candidate_rules(store, stale, books, book_document(), {"c": "confirmed"}, "zh")
    assert result.candidates[0].effective_status("zh") == "confirmed"
    assert result.candidates[1].frequency == 5


def test_scan_backup_failure_keeps_working_copy_and_reports_failure(tmp_path, monkeypatch):
    w = scan_window(tmp_path, monkeypatch)
    before = w._candidate_document
    w._candidate_store.candidates_path.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(
        candidate_store.shutil, "copyfile", Mock(side_effect=OSError("backup denied"))
    )
    fresh = CandidateDocument(source_fingerprint="new", candidates=(TermCandidate("b", "Bob"),))
    w._on_candidate_scan_done(0, fresh, [])
    assert w._candidate_document is before
    assert not w._render_candidates.called
    text = w.candidate_status_label.config.call_args.kwargs["text"]
    assert "失败" in text and "已另存" not in text and "扫描完成" not in text
    assert w._candidate_store.candidates_path.read_text(encoding="utf-8") == "{broken"


def test_scan_index_failure_is_partial_success(tmp_path, monkeypatch):
    w = scan_window(tmp_path, monkeypatch)
    fresh = replace(w._candidate_document, source_fingerprint="new")
    monkeypatch.setattr(w._candidate_store, "write_occurrences", Mock(side_effect=OSError("full")))
    w._on_candidate_scan_done(0, fresh, [])
    assert w._candidate_document.source_fingerprint == "new"
    assert w._candidate_store.load().source_fingerprint == "new"
    text = w.candidate_status_label.config.call_args.kwargs["text"]
    assert "索引保存失败" in text and "扫描完成" not in text


def test_backup_failure_preserves_primary_and_previous(tmp_path, monkeypatch):
    from src.application import book_glossary_store

    books = BookGlossaryStore.for_directory(tmp_path)
    books.save(book_document(1))
    books.save(book_document(2))
    before = books.path.read_bytes(), books.previous_path.read_bytes()
    monkeypatch.setattr(
        book_glossary_store, "write_bytes_atomic", Mock(side_effect=OSError("full"))
    )
    with pytest.raises(OSError):
        books.save(book_document(3))
    assert (books.path.read_bytes(), books.previous_path.read_bytes()) == before


@pytest.mark.parametrize("removed", [False, True])
def test_batch_history_does_not_retranslate_weather(tmp_path, removed):
    old = GlossaryRule("Alice", "OldAlice", "en")
    new = GlossaryRule("Alice", "NewAlice", "en")
    project = TranslationProject(
        "p",
        "book.txt",
        "fp",
        "txt",
        "",
        ["Alice arrived.", "The weather is fine."],
        ["NewAlice arrived.", "The weather is fine."],
    )
    captured: list[dict] = []

    class _Sink:
        def submit_usage(self, _fingerprint: str, rows: list[dict]) -> None:
            captured.extend(rows)

    activity = BookActivity(
        tmp_path / "book_glossary.json", project.original_lines, usage_sink=_Sink()
    )
    activity.submit(dict(enumerate(project.translated_lines)), "en", encode_rules((old,)), "run:1")
    activity.flush()
    rules = () if removed else (new,)
    report = analyze_book_rule_impact(
        project,
        rules,
        target_language="en",
        usage_rows=captured,
        current_execution_rules=rules,
    )
    assert report.affected_indices == (0,)
    assert report.retranslatable_indices == ((0,) if removed else ())
    assert report.historical_indices == (0, 1)
    assert report.historical_batch_ids == ("run:1",)


@pytest.fixture
def empty_caches():
    candidate_store._occurrence_cache.clear()
    glossary_activity._evidence_cache.clear()
    yield
    candidate_store._occurrence_cache.clear()
    glossary_activity._evidence_cache.clear()


def test_occurrence_capacity_evicts_lru_and_skips_oversized_book(
    tmp_path, monkeypatch, empty_caches
):
    monkeypatch.setattr(candidate_store, "_OCCURRENCE_CACHE_MAX_KEYS", 3)
    for name in ("a", "b"):
        CandidateStore(tmp_path / name).write_occurrences(
            [TermOccurrence(name, i) for i in range(2)]
        )
    assert len(candidate_store._occurrence_cache) == 1
    assert (
        next(iter(candidate_store._occurrence_cache))
        == str((tmp_path / "b" / "term_occurrences.jsonl").resolve()).casefold()
    )
    large = CandidateStore(tmp_path / "large")
    large.write_occurrences([TermOccurrence("c", i) for i in range(4)])
    assert len(candidate_store._occurrence_cache) == 1
    large.append_occurrences([TermOccurrence("c", 4)])
    assert len(large.read_occurrences()) == 5


def test_occurrence_byte_capacity_and_incremental_accounting(tmp_path, monkeypatch, empty_caches):
    store = CandidateStore(tmp_path)
    store.write_occurrences([TermOccurrence("a", 0)])
    store.append_occurrences([TermOccurrence("long-id" * 10, 1)])
    entry = next(iter(candidate_store._occurrence_cache.values()))
    assert entry.payload_bytes == sum(
        candidate_store._occurrence_key_bytes(key) for key in entry.keys
    )
    monkeypatch.setattr(candidate_store, "_OCCURRENCE_CACHE_MAX_BYTES", entry.size_bytes - 1)
    store.append_occurrences([TermOccurrence("a", 0)])
    assert not candidate_store._occurrence_cache


def test_evidence_row_capacity_and_oversized_book_restart(tmp_path, monkeypatch, empty_caches):
    monkeypatch.setattr(glossary_activity, "_EVIDENCE_CACHE_MAX_ROWS", 3)
    for name in ("a", "b"):
        activity = BookActivity(tmp_path / name / "book_glossary.json", ["Alice"] * 4)
        activity._commit_evidence({(i, "en"): (f"{name}{i}", "", "") for i in range(2)})
    assert len(glossary_activity._evidence_cache) == 1
    large = BookActivity(tmp_path / "large" / "book_glossary.json", ["Alice"] * 4)
    large._commit_evidence({(i, "en"): (f"value{i}", "", "") for i in range(4)})
    assert len(glossary_activity._evidence_cache) == 1
    restarted = BookActivity(tmp_path / "large" / "book_glossary.json", ["Alice"] * 4)
    restarted._commit_evidence({})
    assert restarted._targets == large._targets


def test_evidence_byte_growth_and_shrink_are_accounted(tmp_path, monkeypatch, empty_caches):
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice"] * 3)
    activity._commit_evidence({(0, "en"): ("short", "", "")})
    first = next(iter(glossary_activity._evidence_cache.values())).size_bytes
    activity._commit_evidence({(0, "en"): ("x" * 1000, "", ""), (1, "zh"): ("中文", "", "")})
    assert activity._target_payload_bytes == sum(
        sys.getsizeof(i) + sys.getsizeof(t)
        for rows in activity._targets.values()
        for i, t in rows.items()
    )
    assert next(iter(glossary_activity._evidence_cache.values())).size_bytes > first
    activity._commit_evidence({(0, "en"): ("tiny", "", "")})
    assert activity._target_payload_bytes == sum(
        sys.getsizeof(i) + sys.getsizeof(t)
        for rows in activity._targets.values()
        for i, t in rows.items()
    )
    monkeypatch.setattr(glossary_activity, "_EVIDENCE_CACHE_MAX_BYTES", first)
    activity._commit_evidence({(2, "en"): ("large" * 1000, "", "")})
    assert not glossary_activity._evidence_cache
