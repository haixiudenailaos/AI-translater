"""Cancelled scans preserve saved candidates and retire older AI work."""

import threading
import tkinter as tk
from types import SimpleNamespace
from unittest.mock import Mock

from src.application.candidate_scan_context import CandidateScanContext
from src.application.candidate_store import CandidateStore
from src.domain.term_candidate import CandidateDocument, TermCandidate, TermOccurrence
from src.ui.glossary_window import GlossaryWindow


class HeldThread:
    def __init__(self, target, **kwargs):
        self.target = target

    def start(self):
        pass


def window(tmp_path, monkeypatch):
    w = GlossaryWindow.__new__(GlossaryWindow)
    w._candidate_store = CandidateStore(tmp_path)
    w._candidate_document = CandidateDocument(
        source_fingerprint="fp",
        suggestion_language="en",
        candidates=(
            TermCandidate("alice", "Alice", suggested_target="Alice", ai_confidence="high"),
        ),
    )
    w._candidate_store.save(w._candidate_document)
    w._candidate_store.write_occurrences([TermOccurrence("alice", 0)])
    w._candidate_generation = 0
    w._candidate_scan_thread = None
    w._candidate_cancel = threading.Event()
    w._ai_generation = 0
    w._ai_analysis_thread = None
    w._ai_cancel = threading.Event()
    w.ai_enabled_var = Mock(get=lambda: True)
    for name in (
        "scan_button",
        "cancel_scan_button",
        "candidate_status_label",
        "analyze_button",
        "cancel_ai_button",
        "ai_status_label",
    ):
        setattr(w, name, Mock())
    w.book_context_provider = lambda: CandidateScanContext(("Alice arrived.",), ("",), "fp")
    w._current_target_language = lambda: "en"
    w._render_candidates = Mock()
    w.callbacks = []
    w._post_to_ui = w.callbacks.append
    monkeypatch.setattr("src.ui.glossary_window.threading.Thread", HeldThread)
    return w


def saved_bytes(w):
    store = w._candidate_store
    return store.candidates_path.read_bytes(), store.occurrences_path.read_bytes()


def test_cancel_during_recall_skips_alignment_and_keeps_files(tmp_path, monkeypatch):
    w = window(tmp_path, monkeypatch)
    original = saved_bytes(w)

    def recall(*args, **kwargs):
        w.cancel_candidate_scan()
        return CandidateDocument(), []

    monkeypatch.setattr("src.application.candidate_recall.recall_candidates", recall)
    align = Mock(side_effect=AssertionError("cancelled scan must skip alignment"))
    monkeypatch.setattr("src.application.translation_evidence.TranslationEvidenceAligner", align)
    w.start_candidate_scan()
    w._candidate_scan_thread.target()
    w.callbacks.pop()()
    assert saved_bytes(w) == original
    assert len(w._candidate_document.candidates) == 1
    assert "取消" in w.candidate_status_label.config.call_args.kwargs["text"]
    assert w._candidate_scan_thread is None


def test_cancel_after_worker_before_ui_publish_keeps_files(tmp_path, monkeypatch):
    w = window(tmp_path, monkeypatch)
    original = saved_bytes(w)
    w.start_candidate_scan()
    w._candidate_scan_thread.target()
    assert w.callbacks
    w.cancel_candidate_scan()
    w.callbacks.pop()()
    assert saved_bytes(w) == original
    w._render_candidates.assert_not_called()


def test_scan_retires_ai_results_but_keeps_handle_until_completion(tmp_path, monkeypatch):
    w = window(tmp_path, monkeypatch)
    old_thread = object()
    w._ai_analysis_thread = old_thread
    w._ai_generation = 7
    w._ai_thread_generation = 7
    original = saved_bytes(w)
    w.start_candidate_scan()
    assert w._ai_cancel.is_set()
    assert w._ai_generation == 8
    assert w._ai_analysis_thread is old_thread
    w._on_ai_batch(7, SimpleNamespace(suggestions=()), "en")
    assert saved_bytes(w) == original
    w.start_ai_analysis()
    assert w._ai_analysis_thread is old_thread
    w.cancel_candidate_scan()
    w._on_candidate_scan_done(w._candidate_generation, None, [])
    w.analyze_button.configure.assert_called_with(state=tk.DISABLED)
    w.start_ai_analysis()
    assert w._ai_analysis_thread is old_thread
    w._on_ai_done(7, None)
    assert w._ai_analysis_thread is None
    w.analyze_button.configure.assert_called_with(state=tk.NORMAL)


def test_ai_finishing_before_scan_keeps_analysis_disabled(tmp_path, monkeypatch):
    w = window(tmp_path, monkeypatch)
    w._ai_analysis_thread = object()
    w._ai_generation = 7
    w._ai_thread_generation = 7
    w.start_candidate_scan()
    w._on_ai_done(7, None)
    assert w._ai_analysis_thread is None
    w.analyze_button.configure.assert_called_with(state=tk.DISABLED)
    w.start_ai_analysis()
    assert w._ai_analysis_thread is None
    w.cancel_candidate_scan()
    w._on_candidate_scan_done(w._candidate_generation, None, [])
    w.analyze_button.configure.assert_called_with(state=tk.NORMAL)


def test_completed_scan_without_active_ai_invalidates_queued_ai_batches(tmp_path, monkeypatch):
    w = window(tmp_path, monkeypatch)
    w._ai_generation = 7
    w.start_candidate_scan()
    w._candidate_scan_thread.target()
    w.callbacks.pop()()
    w.analyze_button.configure.assert_called_with(state=tk.NORMAL)
    assert w._ai_generation == 8
    original = saved_bytes(w)
    w._on_ai_batch(7, SimpleNamespace(suggestions=()), "en")
    assert saved_bytes(w) == original
