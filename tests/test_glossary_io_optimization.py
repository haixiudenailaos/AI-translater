"""Regression checks for bounded glossary I/O caches."""

from pathlib import Path
from unittest.mock import patch

import pytest

from src.application import candidate_store, glossary_activity
from src.application.candidate_store import CandidateStore
from src.application.glossary_activity import BookActivity
from src.domain.term_candidate import CandidateDocument, TermCandidate, TermOccurrence


def test_occurrence_cache_reused_across_store_instances(tmp_path):
    first = CandidateStore(tmp_path)
    row = TermOccurrence("alice", 0)
    first.write_occurrences([row])
    with patch.object(CandidateStore, "read_occurrences", side_effect=AssertionError("full read")):
        first.append_occurrences([row, TermOccurrence("alice", 1)])
        CandidateStore(tmp_path).append_occurrences([row, TermOccurrence("alice", 2)])
    assert [r.line_index for r in first.read_occurrences()] == [0, 1, 2]


def test_external_occurrence_replacement_invalidates_keys(tmp_path):
    store = CandidateStore(tmp_path)
    store.write_occurrences([TermOccurrence("alice", 0)])
    store.occurrences_path.write_text(TermOccurrence("bob", 1).to_line() + "\n", encoding="utf-8")
    with patch.object(store, "read_occurrences", wraps=store.read_occurrences) as read:
        store.append_occurrences([TermOccurrence("alice", 0), TermOccurrence("bob", 1)])
        assert read.call_count == 1
    assert {r.candidate_id for r in store.read_occurrences()} == {"alice", "bob"}


def test_failed_occurrence_append_does_not_poison_deduplication(tmp_path):
    store = CandidateStore(tmp_path)
    store.write_occurrences([TermOccurrence("alice", 0)])
    with patch.object(Path, "open", side_effect=OSError("append denied")):
        with pytest.raises(OSError, match="append denied"):
            store.append_occurrences([TermOccurrence("alice", 1)])
    store.append_occurrences([TermOccurrence("alice", 1)])
    assert [r.line_index for r in store.read_occurrences()] == [0, 1]


def test_rebuild_loads_once_and_preserves_human_state(tmp_path):
    store = CandidateStore(tmp_path)
    original = CandidateDocument(
        source_fingerprint="old",
        candidates=(TermCandidate(id="alice", source="Alice", status="ignored"),),
    )
    store.save(original)
    fresh = CandidateDocument(source_fingerprint="new", candidates=original.candidates)
    with patch.object(store, "load", wraps=store.load) as load:
        merged, stale = store.rebuild_with_staleness(fresh, refresh_local=True)
        assert load.call_count == 1
    assert stale == "stale"
    assert merged.candidates[0].status == "ignored"
    with patch.object(store, "load", wraps=store.load) as load:
        store.update_latest(merged, lambda latest: latest)
        assert load.call_count == 1


@pytest.mark.parametrize("warm", [False, True])
def test_new_runtime_appends_without_rewriting_checkpoint(tmp_path, warm):
    path = tmp_path / "book_glossary.json"
    first = BookActivity(path, ["Alice"] * 3)
    first._commit_evidence({(0, "en"): ("First", "", "")})
    checkpoint = tmp_path / "term_translation_evidence.json"
    before = checkpoint.read_bytes(), checkpoint.stat().st_mtime_ns
    if not warm:
        glossary_activity._evidence_cache.clear()
    second = BookActivity(path, ["Alice"] * 3)
    if warm:
        with (
            patch.object(Path, "read_text", side_effect=AssertionError("snapshot read")),
            patch.object(Path, "read_bytes", side_effect=AssertionError("journal read")),
        ):
            second._commit_evidence({(1, "en"): ("Second", "", "")})
    else:
        second._commit_evidence({(1, "en"): ("Second", "", "")})
    assert (checkpoint.read_bytes(), checkpoint.stat().st_mtime_ns) == before
    assert second._targets == {"en": {0: "First", 1: "Second"}}


def test_external_journal_replacement_discards_removed_rows(tmp_path):
    path = tmp_path / "book_glossary.json"
    activity = BookActivity(path, ["Alice"] * 3)
    activity._commit_evidence({(0, "en"): ("First", "", "")})
    activity._commit_evidence({(1, "en"): ("Second", "", "")})
    (tmp_path / "term_translation_evidence.jsonl").write_bytes(b"")
    activity._commit_evidence({(2, "en"): ("Third", "", "")})
    assert activity._targets == {"en": {0: "First", 2: "Third"}}


def test_source_fingerprint_invalidates_evidence_cache(tmp_path):
    path = tmp_path / "book_glossary.json"
    first = BookActivity(path, ["Alice"] * 2)
    first._commit_evidence({(0, "en"): ("Old", "", "")})
    second = BookActivity(path, ["Bob"] * 2)
    second._commit_evidence({(1, "en"): ("New", "", "")})
    assert second._targets == {"en": {1: "New"}}


def test_process_caches_are_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(candidate_store, "_OCCURRENCE_CACHE_LIMIT", 2)
    monkeypatch.setattr(glossary_activity, "_EVIDENCE_CACHE_LIMIT", 2)
    for i in range(3):
        directory = tmp_path / str(i)
        CandidateStore(directory).write_occurrences([TermOccurrence("alice", 0)])
        BookActivity(directory / "book_glossary.json", ["Alice"])._commit_evidence(
            {(0, "en"): ("First", "", "")}
        )
    assert len(candidate_store._occurrence_cache) == 2
    assert len(glossary_activity._evidence_cache) == 2
