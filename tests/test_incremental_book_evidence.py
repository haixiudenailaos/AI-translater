"""Incremental book evidence must retain batch/restart semantics."""

from unittest.mock import patch

from src.application import translation_evidence
from src.application.candidate_store import CandidateStore
from src.application.glossary_activity import BookActivity
from src.application.translation_evidence import EvidenceSourceIndex, TranslationEvidenceAligner
from src.domain.term_candidate import TermCandidate, TermOccurrence


def test_background_source_index_keeps_literal_hits_and_reuses_cached_entries():
    from concurrent.futures import ThreadPoolExecutor

    lines = tuple(f"Alice{index} and Alice{index + 1}" for index in range(32))
    candidates = tuple(TermCandidate(f"c-{index}", f"Alice{index}") for index in range(32))
    expected = EvidenceSourceIndex(lines)
    expected.ensure(candidates)
    actual = EvidenceSourceIndex(lines)
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(actual.ensure, candidates).result(timeout=10)
        first_hits = dict(actual.hits)
        executor.submit(actual.ensure, candidates).result(timeout=10)
    assert actual.hits == expected.hits
    assert actual.by_line == expected.by_line
    assert all(actual.hits[key] is hits for key, hits in first_hits.items())


def test_source_index_can_seed_complete_scan_hits_without_rescanning_lines():
    lines = ("Alice arrived", "Bob arrived", "Alice left")
    candidates = (TermCandidate("alice", "Alice", frequency=2),)
    occurrences = [
        TermOccurrence("alice", 0, start=0, end=5),
        TermOccurrence("alice", 2, start=0, end=5),
    ]
    index = EvidenceSourceIndex(lines)
    index.seed_from_scan(candidates, occurrences)
    with patch.object(index, "source_lines", ("incorrect",)):
        index.ensure(candidates)
    assert index.hits["Alice"] == (0, 2)
    assert index.by_line[0] == ["Alice"]


def test_source_index_verifies_scanner_truncated_occurrences():
    lines = tuple("Alice arrived" for _ in range(3))
    candidate = TermCandidate("alice", "Alice", frequency=201)
    occurrences = [TermOccurrence("alice", 0, start=0, end=5)]
    index = EvidenceSourceIndex(lines)
    index.seed_from_scan((candidate,), occurrences)
    index.ensure((candidate,))
    assert index.hits["Alice"] == (0, 1, 2)


def test_incremental_alignment_matches_full_rebuild_and_tokenizes_only_changed_rows():
    source = ("Alice arrived", "Alice left", "Bob arrived", "Bob left", "Other")
    targets = ["OldName", "OldName", "Robert", "Robert", "Background"]
    candidates = (TermCandidate("alice", "Alice"), TermCandidate("bob", "Bob"))
    with patch.object(
        translation_evidence, "target_tokens", wraps=translation_evidence.target_tokens
    ) as tokenize:
        aligner = TranslationEvidenceAligner(source, targets)
        initial = aligner.summarize(candidates)
        assert tokenize.call_count == 5
        assert aligner.summarize(candidates) == initial
        assert tokenize.call_count == 5
        index_hits = aligner._source_index.hits
        aligner.update_translations({0: "NewName", 1: "NewName", 2: "Robert"})
        assert tokenize.call_count == 7
        changed = aligner.summarize(candidates)
        assert tokenize.call_count == 7
        assert aligner._source_index.hits is index_hits
    targets[:2] = ["NewName", "NewName"]
    assert changed == TranslationEvidenceAligner(source, targets).summarize(candidates)
    aligner.update_translations({0: "", 4: "Robert"})
    targets[0], targets[4] = "", "Robert"
    assert aligner.summarize(candidates) == TranslationEvidenceAligner(source, targets).summarize(
        candidates
    )


def test_source_index_is_shared_across_language_aligners():
    source = ("Alice arrived", "Alice left")
    candidates = (TermCandidate("alice", "Alice"),)
    index = EvidenceSourceIndex(source)
    english = TranslationEvidenceAligner(source, ["Alice", "Alice"], source_index=index)
    english.summarize(candidates)
    hits = index.hits["Alice"]
    chinese = TranslationEvidenceAligner(source, ["艾丽斯", "艾丽斯"], source_index=index)
    chinese.summarize(candidates)
    assert index.hits["Alice"] is hits
    english.update_translations({0: "Other"})
    assert chinese.summarize(candidates).suggestions == {"alice": ("艾丽斯", 2)}


def test_activity_reuses_alignment_across_commits_and_does_not_rewrite_same_evidence(tmp_path):
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice arrived."] * 4)
    with patch.object(
        translation_evidence, "target_tokens", wraps=translation_evidence.target_tokens
    ) as tokenize:
        activity.submit({0: "OldName", 1: "OldName"}, "en")
        activity.flush()
        assert tokenize.call_count == 2
        aligner = activity._aligners["en"]
        activity.submit({2: "NewName", 3: "NewName"}, "en")
        activity.flush()
        assert activity._aligners["en"] is aligner
        assert tokenize.call_count == 4
        evidence = tmp_path / "term_translation_evidence.json"
        stamp = evidence.stat().st_mtime_ns
        activity.submit({2: "NewName", 3: "NewName"}, "en")
        activity.flush()
        assert tokenize.call_count == 4
        assert evidence.stat().st_mtime_ns == stamp
        activity.submit(dict.fromkeys(range(4), "NewName"), "en")
        activity.flush()
        assert tokenize.call_count == 6
    document = CandidateStore(tmp_path).load()
    assert document.find_by_nfc("Alice").suggested_target == "NewName"


def test_activity_restart_and_other_runtime_updates_refresh_cached_statistics(tmp_path):
    path = tmp_path / "book_glossary.json"
    original = BookActivity(path, ["Alice arrived."] * 4)
    original.submit({0: "OldName", 1: "OldName"}, "en")
    original.flush()
    resumed = BookActivity(path, ["Alice arrived."] * 4)
    resumed.submit(dict.fromkeys(range(4), "NewName"), "en")
    resumed.flush()
    original.submit({0: "NewName"}, "en")
    original.flush()
    assert original._aligners["en"]._translated == ["NewName"] * 4
    assert original._aligners["en"]._background == {"NewName": 4}
    assert CandidateStore(tmp_path).load().find_by_nfc("Alice").suggested_target == "NewName"


def test_journal_appends_deltas_and_compacts_at_batch_limit(tmp_path, monkeypatch):
    import json

    from src.application import glossary_activity

    monkeypatch.setattr(glossary_activity, "EVIDENCE_COMPACT_BATCHES", 2)
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice"] * 4)
    checkpoint = tmp_path / "term_translation_evidence.json"
    journal = tmp_path / "term_translation_evidence.jsonl"
    activity._commit_evidence({(0, "en"): ("First", "", "")})
    original = checkpoint.read_bytes()
    activity._commit_evidence({(1, "en"): ("Second", "", "")})
    assert checkpoint.read_bytes() == original
    records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    assert records[0]["updates"] == {"en": {"1": "Second"}}
    activity._commit_evidence({(2, "en"): ("Third", "", "")})
    assert journal.read_bytes() == b""
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["targets"]["en"] == {
        "0": "First",
        "1": "Second",
        "2": "Third",
    }


def test_truncated_journal_preserves_original_and_valid_prefix(tmp_path):
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice"] * 4)
    activity._commit_evidence({(0, "en"): ("First", "", "")})
    activity._commit_evidence({(1, "en"): ("Second", "", "")})
    journal = tmp_path / "term_translation_evidence.jsonl"
    damaged = journal.read_bytes() + b'{"updates":'
    journal.write_bytes(damaged)
    activity._commit_evidence({(2, "en"): ("Third", "", "")})
    assert next(tmp_path.glob("term_translation_evidence.corrupt.*.jsonl")).read_bytes() == damaged
    assert activity._targets["en"] == {0: "First", 1: "Second", 2: "Third"}
    assert journal.read_bytes() == b""


def test_damaged_journal_backup_failure_blocks_publication(tmp_path, monkeypatch):
    import pytest

    from src.application import glossary_activity

    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice"] * 4)
    activity._commit_evidence({(0, "en"): ("First", "", "")})
    checkpoint = tmp_path / "term_translation_evidence.json"
    original = checkpoint.read_bytes()
    journal = tmp_path / "term_translation_evidence.jsonl"
    journal.write_bytes(b"broken")

    def fail_backup(*args, **kwargs):
        raise OSError("backup denied")

    monkeypatch.setattr(glossary_activity.shutil, "copyfile", fail_backup)
    with pytest.raises(OSError, match="backup denied"):
        activity._commit_evidence({(1, "en"): ("Second", "", "")})
    assert journal.read_bytes() == b"broken"
    assert checkpoint.read_bytes() == original
    assert activity._targets["en"] == {0: "First"}


def test_journal_append_is_fsynced_and_replays_across_runtime(tmp_path):
    from src.application import glossary_activity

    first = BookActivity(tmp_path / "book_glossary.json", ["Alice"] * 4)
    first._commit_evidence({(0, "en"): ("First", "", "")})
    with patch.object(glossary_activity.os, "fsync", wraps=glossary_activity.os.fsync) as sync:
        first._commit_evidence({(1, "en"): ("Second", "", "")})
        assert sync.call_count == 1
    second = BookActivity(tmp_path / "book_glossary.json", ["Alice"] * 4)
    second._commit_evidence({(2, "en"): ("Third", "", "")})
    first._commit_evidence({(3, "en"): ("Fourth", "", "")})
    assert first._targets["en"] == {0: "First", 1: "Second", 2: "Third", 3: "Fourth"}


def test_translation_occurrences_append_only_current_commit_rows(tmp_path):
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice arrived."] * 4)
    activity.submit({0: "First", 1: "First"}, "en")
    activity.flush()
    with patch.object(CandidateStore, "append_occurrences") as append:
        activity.submit({2: "Second"}, "en")
        activity.flush()
    assert append.call_count == 1
    assert {row.line_index for row in append.call_args.args[0]} == {2}


def test_compaction_clear_failure_cannot_replay_old_value_over_new_checkpoint(
    tmp_path, monkeypatch
):
    import json

    import pytest

    from src.application import glossary_activity

    path = tmp_path / "book_glossary.json"
    first = BookActivity(path, ["Alice"] * 2)
    first._commit_evidence({(0, "en"): ("Initial", "", "")})
    first._commit_evidence({(0, "en"): ("A", "", "")})
    monkeypatch.setattr(glossary_activity, "EVIDENCE_COMPACT_BATCHES", 1)
    second = BookActivity(path, ["Alice"] * 2)
    original_write = glossary_activity.write_text_atomic

    def fail_clear(path, content):
        if not content:
            raise OSError("clear interrupted")
        original_write(path, content)

    with patch.object(glossary_activity, "write_text_atomic", side_effect=fail_clear):
        with pytest.raises(OSError, match="clear interrupted"):
            second._commit_evidence({(0, "en"): ("B", "", "")})
    checkpoint = json.loads(
        (tmp_path / "term_translation_evidence.json").read_text(encoding="utf-8")
    )
    assert checkpoint["targets"]["en"]["0"] == "B"
    third = BookActivity(path, ["Alice"] * 2)
    third._commit_evidence({(1, "en"): ("Other", "", "")})
    assert third._targets["en"][0] == "B"


def test_compaction_checkpoint_failure_recovers_latest_pending_from_journal(tmp_path, monkeypatch):
    import json

    import pytest

    from src.application import glossary_activity

    path = tmp_path / "book_glossary.json"
    first = BookActivity(path, ["Alice"] * 2)
    first._commit_evidence({(0, "en"): ("Initial", "", "")})
    first._commit_evidence({(0, "en"): ("A", "", "")})
    monkeypatch.setattr(glossary_activity, "EVIDENCE_COMPACT_BATCHES", 1)
    second = BookActivity(path, ["Alice"] * 2)
    with patch.object(
        glossary_activity, "write_json_atomic", side_effect=OSError("checkpoint interrupted")
    ):
        with pytest.raises(OSError, match="checkpoint interrupted"):
            second._commit_evidence({(0, "en"): ("B", "", "")})
    checkpoint = json.loads(
        (tmp_path / "term_translation_evidence.json").read_text(encoding="utf-8")
    )
    assert checkpoint["targets"]["en"]["0"] == "Initial"
    third = BookActivity(path, ["Alice"] * 2)
    third._commit_evidence({(1, "en"): ("Other", "", "")})
    assert third._targets["en"][0] == "B"
