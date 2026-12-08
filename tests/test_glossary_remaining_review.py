"""Regression boundaries from the final glossary implementation review."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.application.candidate_ai_analysis import (
    AnalysisBatchResult,
    AnalysisSuggestion,
    apply_analysis_suggestions,
    build_batch_prompt,
)
from src.application.candidate_store import CandidateStore
from src.application.glossary_activity import BookActivity
from src.application.glossary_runtime import GlossaryRuntime
from src.application.translation_document import TranslationDocument
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import (
    CandidateDocument,
    CandidateLanguageState,
    SuggestionState,
    TermCandidate,
)
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow
from src.ui.table_editor import TableCellEditor
from tests.test_glossary_runtime import FakeConfigManager


def test_analysis_sends_context_once_with_evidence_ids():
    candidate = TermCandidate("c", "Alice", snippets=("unique context one", "unique context two"))
    prompt = build_batch_prompt((candidate,), (), target_language="en")
    payload = json.loads(prompt)["candidates"][0]
    assert "snippets" not in payload
    assert [row["id"] for row in payload["evidence"]] == list(candidate.evidence_ids)
    assert all(prompt.count(snippet) == 1 for snippet in candidate.snippets)


def test_ai_response_merges_after_background_local_suggestion():
    candidate = TermCandidate(
        "c", "Alice", suggested_target="LocalName", suggestion_evidence_count=2
    )
    doc = CandidateDocument(candidates=(candidate,), suggestion_language="en")
    suggestion = AnalysisSuggestion(
        "c", "person", "AIName", "NEW", "reading", "high", evidence_ids=("evidence-1",)
    )
    result = apply_analysis_suggestions(doc, (suggestion,), target_language="en").candidates[0]
    assert result.suggested_target == "AIName"
    assert result.category_hint == "person"
    assert result.suggested_entity_id == "NEW"
    assert result.suggested_reading == "reading"
    assert result.ai_confidence == "high"
    assert result.suggested_evidence_ids == ("evidence-1",)
    assert result.suggestion_evidence_count == 0
    assert result.status == "pending"
    again = apply_analysis_suggestions(
        replace(doc, candidates=(result,)),
        (replace(suggestion, suggested_target="OtherName"),),
        target_language="en",
    )
    assert again.candidates[0] == result


def test_local_refresh_uses_current_language_status(tmp_path):
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice arrived."] * 4)
    activity.submit({0: "OldName", 1: "OldName"}, "en")
    activity.flush()
    store = CandidateStore(tmp_path)
    doc = store.load()
    store.save(
        replace(
            doc,
            candidates=tuple(
                replace(c, status="confirmed", confirmed_languages=("zh",))
                if c.source == "Alice"
                else c
                for c in doc.candidates
            ),
        )
    )
    activity.submit(dict.fromkeys(range(4), "NewName"), "en")
    activity.flush()
    alice = store.load().find_by_nfc("Alice")
    assert alice.suggested_target == "NewName"
    assert alice.confirmed_languages == ("zh",)
    assert alice.effective_status("en") == "pending"


def test_ui_merges_ai_into_newer_persisted_local_evidence(tmp_path):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window._ai_generation = 1
    window._candidate_document = CandidateDocument(
        source_fingerprint="fp", suggestion_language="en", candidates=(TermCandidate("c", "Alice"),)
    )
    window._candidate_store = CandidateStore(tmp_path)
    background = replace(
        window._candidate_document,
        candidates=(
            TermCandidate(
                "c",
                "Alice",
                suggested_target="LocalName",
                suggestion_evidence_count=2,
                frequency=8,
                language_states={
                    "en": CandidateLanguageState(
                        local_suggestion=SuggestionState(
                            target="LocalName", evidence_count=2, source="local"
                        )
                    )
                },
            ),
        ),
    )
    window._candidate_store.save(background)
    window._render_candidates = Mock()
    suggestion = AnalysisSuggestion(
        "c", "person", "AIName", "NEW", "reading", "high", evidence_ids=("evidence-1",)
    )
    window._on_ai_batch(1, AnalysisBatchResult(0, (suggestion,)), "en")
    saved = window._candidate_store.load().candidates[0]
    assert saved.suggested_target == "AIName"
    assert saved.category_hint == "person"
    assert saved.suggested_entity_id == "NEW"
    assert saved.suggested_reading == "reading"
    assert saved.ai_confidence == "high"
    assert saved.suggested_evidence_ids == ("evidence-1",)
    assert saved.frequency == 8


@pytest.mark.parametrize("limit", [0, 1, 100])
def test_no_full_book_frequency_scan_without_core_trimming(limit):
    rule = GlossaryRule("Alice", "艾丽斯", "zh")
    runtime = GlossaryRuntime(FakeConfigManager((rule,)), core_limit=limit, source_lines=("Alice",))
    with patch("src.application.glossary_runtime.GlossaryMatcher.find", side_effect=AssertionError):
        assert runtime.snapshot("zh").rules == (rule,)


def test_ui_same_value_commit_registers_manual_protection():
    window = MainWindow.__new__(MainWindow)
    window.translation_table = Mock()
    window.translation_table.item.return_value = (1, "Alice", "old")
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["old"])
    window._all_items = ["row"]
    window._row_values_cache = {"row": ("Alice", "old")}
    window._undo_stack = []
    window._redo_stack = []
    window._manually_edited_items = set()
    window.file_importer = SimpleNamespace(session=Mock())
    window._schedule_save_to_target = Mock()
    window.refresh_action_state = Mock()
    window._schedule_word_count_refresh = Mock()
    window._on_cell_edited("row", 2, "old", "old")
    assert window._document.row(0).edit_revision == 1
    assert window._document.row(0).manually_edited
    assert window._undo_stack == []
    assert "row" in window._manually_edited_items
    assert window._unsaved_edits


@pytest.mark.parametrize("notify,expected", [(set(), 0), ({2}, 1)])
def test_cell_editor_delivers_opted_in_same_value_commits(notify, expected):
    tree = Mock()
    tree.item.return_value = {"values": (1, "Alice", "old")}
    callback = Mock()
    editor = TableCellEditor(tree, on_save=callback, notify_unchanged_columns=notify)
    editor.edit_entry = Mock()
    editor.edit_entry.get.return_value = "old"
    editor.editing_item = "row"
    editor.editing_column = 2
    editor.save()
    assert callback.call_count == expected
