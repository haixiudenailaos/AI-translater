"""Candidate store and translation-evidence regressions (plan §4/§7)."""

from pathlib import Path

from src.application.candidate_store import CandidateStore
from src.application.translation_evidence import (
    TranslationEvidenceAligner,
    apply_evidence_suggestions,
    target_tokens,
)
from src.domain.term_candidate import (
    CANDIDATE_STATUS_CONFIRMED,
    CANDIDATE_STATUS_IGNORED,
    CandidateDocument,
    TermCandidate,
)


def make_document(fingerprint: str = "fp1") -> CandidateDocument:
    return CandidateDocument(
        source_fingerprint=fingerprint,
        candidates=(
            TermCandidate(id="c_1", source="Alice", frequency=5),
            TermCandidate(id="c_2", source="Bob", frequency=3),
            TermCandidate(id="c_3", source="Cyrus", frequency=2, status=CANDIDATE_STATUS_CONFIRMED),
        ),
    )


class TestCandidateStore:
    def test_identical_evidence_does_not_publish_or_invalidate_local_input(self, tmp_path):
        from dataclasses import replace
        from unittest.mock import patch

        from src.domain.term_candidate import CandidateLanguageState, SuggestionState

        store = CandidateStore(tmp_path)
        local = SuggestionState(target="艾丽斯", evidence_count=4, source="local", revision=17)
        candidate = TermCandidate(
            id="c_1",
            source="Alice",
            frequency=5,
            suggested_target="艾丽斯",
            suggestion_evidence_count=4,
            language_states={
                "zh": CandidateLanguageState(local_suggestion=local, draft_target="草稿")
            },
        )
        stored = CandidateDocument(
            source_fingerprint="fp1",
            suggestion_language="zh",
            candidates=(candidate,),
            document_revision=20,
        )
        store.save(stored)
        before = store.load()
        original_bytes = store.candidates_path.read_bytes()
        fresh_candidate = replace(
            candidate,
            language_states={
                "zh": CandidateLanguageState(local_suggestion=replace(local, revision=2))
            },
        )
        fresh = replace(stored, candidates=(fresh_candidate,), document_revision=2)
        with patch.object(store, "_publish_loaded", wraps=store._publish_loaded) as publish:
            result, stale = store.rebuild_with_staleness(fresh, refresh_local=True)
            assert not stale
            publish.assert_not_called()
        assert result == before
        assert store.candidates_path.read_bytes() == original_bytes
        changed = replace(
            fresh_candidate,
            suggestion_evidence_count=5,
            language_states={
                "zh": CandidateLanguageState(
                    local_suggestion=replace(local, evidence_count=5, revision=3)
                )
            },
        )
        store.rebuild_with_staleness(replace(fresh, candidates=(changed,)), refresh_local=True)
        new = store.load().candidates[0].state_for("zh")
        assert new.local_suggestion.evidence_count == 5
        assert new.draft_target == "草稿"
        assert store.candidates_path.read_bytes() != original_bytes

    def test_roundtrip_and_staleness(self, tmp_path: Path):
        store = CandidateStore(tmp_path)
        assert store.load() is None
        assert store.staleness(None, "fp1") == "missing"
        store.save(make_document())
        loaded = store.load()
        assert loaded is not None
        assert store.staleness(loaded, "fp1") == ""
        assert store.staleness(loaded, "fp2") == "stale"

    def test_rebuild_preserves_human_decisions(self, tmp_path: Path):
        store = CandidateStore(tmp_path)
        store.save(make_document())
        stored = store.load()
        updated = stored.with_candidate_statuses(
            {"c_1": CANDIDATE_STATUS_IGNORED, "c_2": CANDIDATE_STATUS_CONFIRMED}
        )
        store.save(updated)
        # 重建结果：c_1 仍被忽略（尽管新扫描也召回它），人工状态不被覆盖（§4）。
        fresh = make_document(fingerprint="fp2")
        merged = store.load_preserving_human_state(fresh)
        by_id = {candidate.id: candidate for candidate in merged.candidates}
        assert by_id["c_1"].status == CANDIDATE_STATUS_IGNORED
        assert by_id["c_2"].status == CANDIDATE_STATUS_CONFIRMED
        assert by_id["c_1"].frequency == 5  # 统计被新扫描刷新
        assert merged.source_fingerprint == "fp2"

    def test_rebuild_preserves_manual_candidates_not_recallable(self, tmp_path: Path):
        store = CandidateStore(tmp_path)
        manual = TermCandidate(
            id="c_manual",
            source="低频角色",
            frequency=1,
            status=CANDIDATE_STATUS_CONFIRMED,
        )
        store.save(CandidateDocument(source_fingerprint="fp1", candidates=(manual,)))
        fresh = CandidateDocument(
            source_fingerprint="fp2",
            candidates=(TermCandidate(id="c_9", source="Alice", frequency=7),),
        )
        merged = store.load_preserving_human_state(fresh)
        sources = {candidate.source for candidate in merged.candidates}
        assert "低频角色" in sources  # §6：已确认规则和手工添加优先保留
        assert "Alice" in sources

    def test_corrupt_file_reported_and_preserved(self, tmp_path: Path):
        store = CandidateStore(tmp_path)
        store.candidates_path.write_text("{bad json", encoding="utf-8")
        assert store.load() is None
        assert store.corrupt_error
        assert store.candidates_path.read_text(encoding="utf-8") == "{bad json"
        assert store.staleness(None, "fp") == "corrupt"

    def test_occurrences_rewrite_and_append(self, tmp_path: Path):
        from src.domain.term_candidate import TermOccurrence

        store = CandidateStore(tmp_path)
        store.write_occurrences([TermOccurrence(candidate_id="c_1", line_index=0, start=0, end=5)])
        assert len(store.read_occurrences()) == 1
        store.append_occurrences(
            [
                TermOccurrence(candidate_id="c_1", line_index=0, start=0, end=5),  # 重复跳过
                TermOccurrence(
                    candidate_id="c_1", line_index=3, start=2, end=7, origin="translated"
                ),
            ]
        )
        rows = store.read_occurrences()
        assert len(rows) == 2
        translated = [row for row in rows if row.origin == "translated"]
        assert len(translated) == 1 and translated[0].line_index == 3

    def test_bad_occurrence_rows_skipped(self, tmp_path: Path):
        store = CandidateStore(tmp_path)
        store.occurrences_path.write_text(
            '{"candidate_id":"c_1","line_index":3}\nnot json\n\n', encoding="utf-8"
        )
        rows = store.read_occurrences()
        assert len(rows) == 1
        assert rows[0].candidate_id == "c_1"


class TestEvidence:
    def test_target_tokens_include_words_and_cjk_ngrams(self):
        tokens = target_tokens("Alice 走进 北境城堡")
        assert "Alice" in tokens
        assert "北境" in tokens and "城堡" in tokens

    def test_suggestion_requires_repeated_cooccurrence(self):
        source = [
            "Alice 来了。北境之王在此。",
            "Alice 笑了。北境之王举杯。",
            "Bob 走了。今天天气好。",
            "Bob 唱歌。北境之王举杯。",
        ]
        translated = [
            "艾丽斯来了。北境之王在此。",
            "艾丽斯笑了。北境之王举杯。",
            "鲍勃走了。今天天气好。",
            "鲍勃唱歌。北境之王举杯。",
        ]
        candidates = (
            TermCandidate(id="c_1", source="Alice", frequency=2),
            TermCandidate(id="c_2", source="Bob", frequency=2),
        )
        aligner = TranslationEvidenceAligner(source, translated)
        summary = aligner.summarize(candidates)
        # Alice 的两行都含“艾丽斯”：成为建议；Bob 的译法同样可检出。
        assert summary.suggestions["c_1"][0] == "艾丽斯"
        assert summary.suggestions["c_2"][0] == "鲍勃"

    def test_background_common_words_not_suggested(self):
        source = [
            "Alice 来了。他们说。",
            "Alice 笑了。他们说。",
            "Bob 走了。他们说。",
            "Bob 唱歌。他们说。",
            "Cyrus 来。他们说。",
        ]
        translated = ["艾丽斯来了。他们说。", "艾丽斯笑了。他们说。"] + ["鲍勃走了。他们说。"] * 3
        candidates = (TermCandidate(id="c_1", source="Alice", frequency=2),)
        summary = TranslationEvidenceAligner(source, translated).summarize(candidates)
        # “他们”在几乎全部背景行出现：不是 Alice 专属译法。
        assert summary.suggestions.get("c_1", ("", 0))[0] != "他们说"

    def test_weak_alignment_backfills_nothing(self):
        source = ["Alice 来了。", "Bob 走了。"]
        translated = ["艾丽斯来了。", "鲍勃走了。"]
        candidates = (TermCandidate(id="c_1", source="Alice", frequency=1),)
        summary = TranslationEvidenceAligner(source, translated).summarize(candidates)
        # 对齐不足（只有一行）：不回填（§7）。
        assert summary.suggestions == {}

    def test_apply_preserves_human_status_and_existing_suggestion(self):
        document = CandidateDocument(
            candidates=(
                TermCandidate(id="c_1", source="Alice", frequency=2),
                TermCandidate(
                    id="c_2", source="Bob", frequency=2, status=CANDIDATE_STATUS_CONFIRMED
                ),
                TermCandidate(id="c_3", source="Cyrus", frequency=2, suggested_target="旧建议"),
            )
        )
        from src.application.translation_evidence import EvidenceSummary

        summary = EvidenceSummary(
            suggestions={"c_1": ("艾丽斯", 2), "c_2": ("鲍勃", 2), "c_3": ("新建议", 2)},
            evaluated=("c_1", "c_2", "c_3"),
        )
        updated = apply_evidence_suggestions(document, summary)
        by_id = {candidate.id: candidate for candidate in updated.candidates}
        assert by_id["c_1"].suggested_target == "艾丽斯"
        assert by_id["c_1"].status == "pending"  # 统计建议不改变状态（§7）
        assert by_id["c_2"].suggested_target == ""  # 人工确认行不被统计覆盖
        assert by_id["c_3"].suggested_target == "旧建议"
