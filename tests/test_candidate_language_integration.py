"""Regression coverage for language-scoped suggestions across service boundaries."""

from dataclasses import replace

import pytest

from src.application.candidate_ai_analysis import AnalysisSuggestion, apply_analysis_suggestions
from src.application.translation_evidence import EvidenceSummary, apply_evidence_suggestions
from src.domain.term_candidate import CandidateDocument, TermCandidate


def confirmed_document():
    return CandidateDocument(
        source_fingerprint="same",
        suggestion_language="zh",
        candidates=(
            TermCandidate(
                id="alice",
                source="Alice",
                status="confirmed",
                confirmed_languages=("zh",),
                suggested_target="艾丽斯",
                suggested_entity_id="entity_1",
                suggested_reading="AL-ice",
                category_hint="person",
                ai_confidence="high",
            ),
        ),
    )


@pytest.mark.parametrize("service", ["ai", "evidence"])
def test_other_language_confirmation_accepts_new_suggestion(service):
    document = confirmed_document()
    if service == "ai":
        updated = apply_analysis_suggestions(
            document,
            [AnalysisSuggestion("alice", "person", "Алиса", "entity_1", "", "high")],
            target_language="ru",
        )
    else:
        updated = apply_evidence_suggestions(
            document,
            EvidenceSummary({"alice": ("Алиса", 3)}, ("alice",)),
            target_language="ru",
        )
    candidate = updated.candidates[0]
    assert candidate.suggested_target == "Алиса"
    assert candidate.effective_status("ru") == "pending"
    assert candidate.effective_status("zh") == "confirmed"
    assert updated.suggestion_language == "ru"


def test_evidence_language_switch_does_not_relabel_old_suggestion():
    updated = apply_evidence_suggestions(
        confirmed_document(), EvidenceSummary({}, ()), target_language="ru"
    )
    assert updated.suggestion_language == "ru"
    assert updated.candidates[0].suggested_target == ""
    assert updated.candidates[0].suggested_entity_id == ""


@pytest.mark.parametrize("present", [True, False])
def test_rescan_does_not_publish_old_confirmed_target_as_new_language(present):
    stored = confirmed_document()
    fresh = CandidateDocument(
        source_fingerprint="same",
        suggestion_language="ru",
        candidates=(TermCandidate(id="new", source="Alice"),) if present else (),
    )
    rebuilt = stored.merge_rebuild(fresh)
    candidate = rebuilt.candidates[0]
    assert rebuilt.suggestion_language == "ru"
    assert candidate.suggested_target == ""
    assert candidate.confirmed_languages == ("zh",)
    assert candidate.effective_status("ru") == "pending"


def test_same_language_rescan_keeps_metadata_for_other_language_confirmed_candidate():
    stored = replace(confirmed_document(), suggestion_language="ru")
    stored = replace(stored, candidates=(replace(stored.candidates[0], suggested_target="Алиса"),))
    fresh = CandidateDocument(
        source_fingerprint="same",
        suggestion_language="ru",
        candidates=(TermCandidate(id="new", source="Alice", frequency=9),),
    )
    candidate = stored.merge_rebuild(fresh).candidates[0]
    assert candidate.frequency == 9
    assert candidate.suggested_target == "Алиса"
    assert candidate.suggested_entity_id == "entity_1"
    assert candidate.suggested_reading == "AL-ice"
    assert candidate.ai_confidence == "high"
