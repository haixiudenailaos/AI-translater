"""Production scan and auxiliary-request regressions for the third review."""

import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from src.api.base_api import BaseAPI
from src.application.candidate_scan_context import CandidateScanContext
from src.application.candidate_store import CandidateStore
from src.application.document_session import DocumentSession, SessionKind
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.translation_document import TranslationDocument
from src.domain.term_candidate import CandidateDocument
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow
from src.ui.translation_controller import TranslationController


class InlineThread:
    def __init__(self, target, **_kwargs):
        self.target = target

    def start(self):
        self.target()


def scan(monkeypatch, context, language="ru"):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.book_context_provider = lambda: context
    window._candidate_scan_thread = None
    window._candidate_generation = 0
    window._candidate_cancel = threading.Event()
    window._current_target_language = lambda: language
    window.scan_button = Mock()
    window.cancel_scan_button = Mock()
    window.candidate_status_label = Mock()
    window._post_to_ui = lambda callback: callback()
    delivered = []
    window._on_candidate_scan_done = lambda generation, document, occurrences: delivered.append(
        (document, occurrences)
    )
    monkeypatch.setattr("src.ui.glossary_window.threading.Thread", InlineThread)
    window.start_candidate_scan()
    return delivered[0]


def book_context(languages=("zh", "zh", "zh")):
    return CandidateScanContext(
        ("Alice 来了", "Alice 走了", "普通天气"),
        ("艾丽丝来了", "艾丽丝走了", "天气晴朗"),
        "fp",
        ("chapter1", "chapter2", "chapter2"),
        languages,
    )


@pytest.mark.parametrize("languages", [("zh", "zh", "zh"), (), ("zh", "ru", "ru")])
def test_scan_never_relabels_old_or_unknown_translation_language(monkeypatch, languages):
    document, _ = scan(monkeypatch, book_context(languages))
    alice = next(candidate for candidate in document.candidates if candidate.source == "Alice")
    assert alice.suggested_target == ""
    assert document.suggestion_language == "ru"


def test_same_language_scan_uses_evidence_and_real_chapters(monkeypatch):
    document, occurrences = scan(monkeypatch, book_context(), language="zh")
    alice = next(candidate for candidate in document.candidates if candidate.source == "Alice")
    assert alice.suggested_target == "艾丽丝"
    assert alice.chapter_counts == {"chapter1": 1, "chapter2": 1}
    assert {row.chapter_id for row in occurrences if row.candidate_id == alice.id} == {
        "chapter1",
        "chapter2",
    }


def test_legacy_scan_context_has_unknown_translation_language(monkeypatch):
    context = book_context()
    document, _ = scan(
        monkeypatch, (context.source_lines, context.translated_lines, context.fingerprint), "zh"
    )
    assert all(not candidate.suggested_target for candidate in document.candidates)


def test_main_window_captures_language_provenance_and_chapters():
    session = DocumentSession.create(
        SessionKind.EPUB,
        source_lines=["Alice arrived", "Alice left"],
        target_lines=["导入旧译文", ""],
        line_chapter_ids=["one", "two"],
    )
    session.document.update_target(1, "Алиса ушла", target_language="俄语")
    window = SimpleNamespace(
        _document=session.document, file_importer=SimpleNamespace(session=session)
    )
    context = MainWindow._book_scan_context(window)
    assert context.chapter_ids == ("one", "two")
    assert context.evidence_lines("ru") == ("", "Алиса ушла")
    session.document.update_target(1, "人工新译文", manually_edited=True)
    # 人工修改保留该行已知语言（§4.4）；证据仍按语言筛选，未知才被排除。
    assert MainWindow._book_scan_context(window).evidence_lines("ru") == ("", "人工新译文")
    assert context.evidence_lines("ru") == ("", "Алиса ушла")


def test_committed_results_keep_run_language_after_settings_change():
    document = TranslationDocument()
    document.replace(["Alice"], [""])
    config = {"target_language": "中文"}
    controller = TranslationController.__new__(TranslationController)
    controller.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    controller._current_run_id = None
    controller.config_manager = SimpleNamespace(get_app_config=lambda: config)
    controller._document = document
    controller._new_run_id("term_recheck")
    config["target_language"] = "俄语"
    controller._apply_to_document({0: "艾丽丝"})
    assert document.row(0).target_language == "zh"


def test_same_text_new_translation_can_update_language_provenance():
    document = TranslationDocument()
    document.replace(["Alice"], ["Alice"])
    assert document.update_target(0, "Alice", target_language="en")
    assert document.row(0).target_language == "en"
    document.update_source(0, "Bob")
    assert document.row(0).target_language == ""


def test_auxiliary_analysis_after_stop_uses_independent_client(monkeypatch):
    config = {"api_key": "test", "base_url": "https://example.com/v1", "model_name": "test"}
    api = BaseAPI(config)
    api.cancel_requests()
    auxiliary = api.create_auxiliary_client()
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    auxiliary._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    close = Mock(wraps=auxiliary.close)
    monkeypatch.setattr(auxiliary, "close", close)
    monkeypatch.setattr(api, "create_auxiliary_client", lambda: auxiliary)
    window = SimpleNamespace(
        translator=SimpleNamespace(get=lambda: SimpleNamespace(api=api)),
        config_manager=SimpleNamespace(
            is_api_configured=lambda: True, get_app_config=lambda: {"target_language": "ru"}
        ),
    )
    provider = MainWindow._candidate_ai_request_fn(window)
    assert provider("{}") == "ok"
    assert len(requests) == 1
    assert api._cancel_event.is_set()
    assert not auxiliary._cancel_event.is_set()
    close.assert_called_once()
    api.close()


def test_auxiliary_client_is_closed_when_request_fails(monkeypatch):
    api = BaseAPI({"api_key": "test", "base_url": "https://example.com/v1", "model_name": "test"})
    auxiliary = Mock()
    auxiliary.complete.side_effect = RuntimeError("failed")
    monkeypatch.setattr(api, "create_auxiliary_client", lambda: auxiliary)
    with pytest.raises(RuntimeError, match="failed"):
        api.complete_auxiliary("{}")
    auxiliary.close.assert_called_once()
    api.close()


def test_corrupt_candidate_rebuild_preserves_each_original(tmp_path):
    store = CandidateStore(tmp_path)
    for original in (b'{"ignored":', b'{"confirmed":'):
        store.candidates_path.write_bytes(original)
        import hashlib

        with pytest.raises(ValueError):
            store.load_preserving_human_state(CandidateDocument(source_fingerprint="fp"))
        assert store.candidates_path.read_bytes() == original
        store.rebuild_corrupt(
            CandidateDocument(source_fingerprint="fp"),
            expected_digest=hashlib.sha256(original).hexdigest(),
        )
    assert (tmp_path / "term_candidates.corrupt.json").read_bytes() == b'{"ignored":'
    assert (tmp_path / "term_candidates.corrupt.1.json").read_bytes() == b'{"confirmed":'
    assert store.load().source_fingerprint == "fp"


def test_backup_failure_blocks_candidate_publication(tmp_path, monkeypatch):
    store = CandidateStore(tmp_path)
    original = b'{"manual":'
    store.candidates_path.write_bytes(original)
    monkeypatch.setattr(
        "src.application.candidate_store.shutil.copyfile", Mock(side_effect=OSError("full"))
    )
    with pytest.raises(OSError, match="full"):
        import hashlib

        store.rebuild_corrupt(
            CandidateDocument(), expected_digest=hashlib.sha256(original).hexdigest()
        )
    assert store.candidates_path.read_bytes() == original
