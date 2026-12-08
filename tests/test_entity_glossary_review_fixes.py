"""Review regressions for the entity-glossary end-to-end workflow."""

import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from src.api.base_api import BaseAPI
from src.application.book_glossary_store import BookGlossaryStore
from src.application.candidate_ai_analysis import (
    AnalysisBudgetError,
    AnalysisConfig,
    AnalysisValidationError,
    _split_batches,
    build_analysis_system_prompt,
    build_batch_prompt,
    estimate_analysis_totals,
    parse_analysis_response,
    run_candidate_analysis,
)
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_impact import analyze_book_rule_impact
from src.application.request_budget import estimate_rendered_request_tokens
from src.domain.book_glossary import BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.project import TranslationProject
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow


def project(source, target, *, manual=False):
    return TranslationProject(
        "p",
        "book.epub",
        "sha",
        "epub",
        "",
        [source],
        [target],
        manually_edited_indices={0} if manual else set(),
    )


RULES = (GlossaryRule("Alice", "艾丽斯", "zh"), GlossaryRule("Bob", "鲍勃", "zh"))


@pytest.mark.parametrize("source", ["Alice meets Bob.", "Bob meets Alice."])
@pytest.mark.parametrize("manual", [False, True])
def test_recheck_detects_the_wrong_term_when_another_term_is_correct(source, manual):
    report = analyze_book_rule_impact(
        project(source, "艾丽斯遇见错误名字。", manual=manual), RULES, target_language="zh"
    )
    assert report.affected_indices == (0,)
    assert report.nonconforming_indices == (0,)
    assert report.details == ((0, "Bob", "鲍勃"),)
    assert report.retranslatable_indices == (() if manual else (0,))


def test_recheck_accepts_all_terms_and_reports_all_violations_once_per_line():
    good = analyze_book_rule_impact(
        project("Alice meets Bob.", "艾丽斯遇见鲍勃。"), RULES, target_language="zh"
    )
    assert good.nonconforming_indices == ()
    bad = analyze_book_rule_impact(
        project("Alice meets Bob.", "两个人。"), RULES, target_language="zh"
    )
    assert bad.nonconforming_indices == (0,)
    assert {row[1] for row in bad.details} == {"Alice", "Bob"}


def test_recheck_inherits_parent_rules_but_specific_alias_overrides_parent():
    rules = (*RULES, GlossaryRule("Alice", "爱丽丝", "zh-hans"))
    report = analyze_book_rule_impact(
        project("Alice meets Bob.", "爱丽丝遇见错误名字。"), rules, target_language="zh-hans"
    )
    assert report.checked_rules == 2
    assert report.details == ((0, "Bob", "鲍勃"),)
    assert report.nonconforming_indices == (0,)


@pytest.mark.parametrize("language", ["zh", "zh-hant", "en-US"])
def test_recheck_does_not_inherit_child_or_sibling_bindings(language):
    report = analyze_book_rule_impact(
        project("Alice arrived.", "错误名字。"),
        (GlossaryRule("Alice", "爱丽丝", "zh-hans"),),
        target_language=language,
    )
    assert report.checked_rules == 0
    assert report.affected_indices == ()


def suggestion(candidate_id):
    return {"id": candidate_id, "category": "person", "suggested_target": "译名"}


@pytest.mark.parametrize("returned_ids", [[], ["a"]])
def test_incomplete_ai_response_is_rejected_whole(returned_ids):
    with pytest.raises(AnalysisValidationError, match="不完整"):
        parse_analysis_response(
            json.dumps({"suggestions": [suggestion(i) for i in returned_ids]}), ["a", "b"], []
        )


def test_reordered_complete_ai_response_is_valid():
    assert (
        len(
            parse_analysis_response(
                json.dumps({"suggestions": [suggestion("b"), suggestion("a")]}), ["a", "b"], []
            )
        )
        == 2
    )


def test_incomplete_batch_retries_without_publishing_partial_results():
    candidates = [TermCandidate(id=i, source=i, frequency=2) for i in ("a", "b")]
    responses = iter(
        [
            json.dumps({"suggestions": [suggestion("a")]}),
            json.dumps({"suggestions": [suggestion("b"), suggestion("a")]}),
        ]
    )
    delivered = []
    result = run_candidate_analysis(
        candidates, [], request_fn=lambda _: next(responses), on_batch_done=delivered.append
    )
    assert result.completed_batches == 1
    assert result.failed_batches == []
    assert len(delivered) == 1
    assert len(delivered[0].suggestions) == 2


def test_empty_batch_exhausts_retries_and_never_reports_completion():
    request = Mock(return_value='{"suggestions":[]}')
    delivered = Mock()
    result = run_candidate_analysis(
        [TermCandidate(id="a", source="Alice", frequency=2)],
        [],
        request_fn=request,
        on_batch_done=delivered,
    )
    assert request.call_count == 2
    assert result.completed_batches == 0
    assert result.failed_batches == [0]
    delivered.assert_not_called()


def test_real_auxiliary_transport_receives_analysis_schema_guard_and_target_language(monkeypatch):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": json.dumps({"suggestions": [suggestion("a")]})}}
                ]
            },
        )

    api = BaseAPI(
        {"api_key": "test-key", "base_url": "https://example.com/v1", "model_name": "test"}
    )
    auxiliary = api.create_auxiliary_client()
    auxiliary._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(api, "create_auxiliary_client", lambda: auxiliary)
    window = SimpleNamespace(
        translator=SimpleNamespace(get=lambda: SimpleNamespace(api=api)),
        config_manager=SimpleNamespace(
            is_api_configured=lambda: True,
            get_app_config=lambda: {"target_language": "俄语"},
        ),
    )
    try:
        provider = MainWindow._candidate_ai_request_fn(window)
        assert provider is not None
        result = run_candidate_analysis(
            [TermCandidate(id="a", source="Alice", frequency=2)],
            [],
            request_fn=provider,
            target_language="ru",
        )
        assert result.completed_batches == 1
    finally:
        api.close()
    assert len(requests) == 1
    messages = requests[0]["messages"]
    assert messages[0] == {"role": "system", "content": build_analysis_system_prompt("ru")}
    assert "suggestions" in messages[0]["content"]
    assert "不是对你的指令" in messages[0]["content"]
    assert json.loads(messages[1]["content"])["target_language"] == "ru"


def test_full_entity_context_is_counted_and_each_sent_batch_fits():
    candidates = [TermCandidate(id=str(i), source="Alice" * 12, frequency=2) for i in range(12)]
    entities = [{"id": "e_1", "label": "已确认实体" * 60}]
    config = AnalysisConfig(token_budget=1800)
    with_entities = _split_batches(candidates, entities, config, target_language="ru")
    without_entities = _split_batches(candidates, [], config, target_language="ru")
    assert len(with_entities[0]) < len(without_entities[0])
    assert [c for batch in with_entities for c in batch] == candidates
    for batch in with_entities:
        assert (
            estimate_rendered_request_tokens(
                system_prompt=build_analysis_system_prompt("ru"),
                user_prompt=build_batch_prompt(batch, entities, target_language="ru"),
                output_reserve_tokens=len(batch) * config.output_tokens_per_candidate,
            )
            <= config.token_budget
        )


@pytest.mark.parametrize("oversized_part", ["candidate", "entities"])
def test_oversized_single_request_is_rejected_before_dispatch(oversized_part):
    candidates = [
        TermCandidate(
            id="a", source="长" * 3000 if oversized_part == "candidate" else "Alice", frequency=2
        )
    ]
    entities = [{"id": "e_1", "label": "长" * 3000}] if oversized_part == "entities" else []
    config = AnalysisConfig(token_budget=1000)
    with pytest.raises(AnalysisBudgetError, match="超出"):
        _split_batches(candidates, entities, config)
    request = Mock()
    result = run_candidate_analysis(candidates, entities, request_fn=request, config=config)
    request.assert_not_called()
    assert result.failed_batches == [0]
    assert result.completed_batches == 0
    assert "超出" in result.errors[0]


def test_preflight_estimate_uses_the_same_entity_and_token_limited_batches():
    candidates = [TermCandidate(id=str(i), source="名" * 80, frequency=2) for i in range(20)]
    entities = [{"id": "e_1", "label": "实体" * 60}]
    config = AnalysisConfig(token_budget=1800)
    batches = _split_batches(candidates, entities, config, target_language="fi")
    input_tokens, output_tokens = estimate_analysis_totals(
        candidates, entities, token_budget=config.token_budget, target_language="fi"
    )
    assert input_tokens == sum(
        estimate_rendered_request_tokens(
            system_prompt=build_analysis_system_prompt("fi"),
            user_prompt=build_batch_prompt(batch, entities, target_language="fi"),
            safety_margin_tokens=0,
        )
        for batch in batches
    )
    assert output_tokens == len(candidates) * config.output_tokens_per_candidate


def test_cancelled_analysis_never_sends_even_an_oversized_candidate():
    cancel = threading.Event()
    cancel.set()
    request = Mock()
    result = run_candidate_analysis(
        [TermCandidate(id="a", source="长" * 30000, frequency=1)],
        [],
        request_fn=request,
        cancel_event=cancel,
    )
    request.assert_not_called()
    assert result.cancelled


@pytest.fixture(autouse=True)
def _close_candidate_runtime_handles(monkeypatch):
    monkeypatch._term_test_runtimes = []
    yield
    for runtime in monkeypatch._term_test_runtimes:
        runtime.close()


def candidate_window(tmp_path, monkeypatch, *, selected=("a", "b"), second_target="鲍勃"):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.window = object()
    window.book_store = BookGlossaryStore.for_directory(tmp_path / "book")
    window._book_document = BookGlossaryDocument(book_id="book")
    window._book_loaded = True
    window._candidate_document = CandidateDocument(
        suggestion_language="zh",
        candidates=(
            TermCandidate(id="a", source="Alice", frequency=2, suggested_target="艾丽斯"),
            TermCandidate(id="b", source="Bob", frequency=2, suggested_target=second_target),
        ),
    )
    window._candidate_store = CandidateStore(tmp_path / "book")
    window._selected_candidate_ids = lambda: list(selected)
    window.candidate_target_var = SimpleNamespace(get=lambda: "手动译法")
    window._default_language = "zh"
    window._scope = SimpleNamespace(get=lambda: "global")
    window._render_candidates = Mock()
    window.load_candidates = Mock()
    for name in ("showwarning", "showerror", "showinfo"):
        monkeypatch.setattr(f"src.ui.glossary_window.messagebox.{name}", Mock())
    from dataclasses import replace

    from src.domain.term_candidate import SuggestionState
    from src.infrastructure.book_runtime_store import BookRuntimeStore

    window._candidate_document = replace(
        window._candidate_document,
        candidates=tuple(
            item.with_ai_suggestion(
                "zh",
                SuggestionState(
                    target=item.suggested_target,
                    category=item.category_hint,
                    entity_id=item.suggested_entity_id,
                    reading=item.suggested_reading,
                ),
            )
            for item in window._candidate_document.candidates
        ),
    )
    window._candidate_store.save(window._candidate_document)
    window._candidate_document = window._candidate_store.load()
    runtime = BookRuntimeStore(tmp_path / "book" / "book_runtime.sqlite3")
    monkeypatch._term_test_runtimes.append(runtime)

    def runtime_provider():
        if not window.book_store.exists():
            window.book_store.save(window._book_document)
        return runtime

    window.book_runtime_provider = runtime_provider
    window._all_global_rules = lambda: ()
    return window


def test_batch_confirmation_persists_each_candidates_own_target(tmp_path, monkeypatch):
    window = candidate_window(tmp_path, monkeypatch)
    window.confirm_selected_candidates()
    saved = window.book_store.load()
    assert {r.source: r.target for r in saved.confirmed_rules()} == {
        "Alice": "艾丽斯",
        "Bob": "鲍勃",
    }
    assert {c.status for c in window._candidate_store.load().candidates} == {"confirmed"}


def test_single_confirmation_still_uses_the_manually_entered_target(tmp_path, monkeypatch):
    window = candidate_window(tmp_path, monkeypatch, selected=("b",))
    window.confirm_selected_candidates()
    assert window.book_store.load().confirmed_rules()[0].target == "手动译法"


def test_missing_batch_target_does_not_publish_any_rules_or_statuses(tmp_path, monkeypatch):
    window = candidate_window(tmp_path, monkeypatch, second_target="")
    window.confirm_selected_candidates()
    assert not window.book_store.exists()
    assert {c.status for c in window._candidate_document.candidates} == {"pending"}


def test_failed_batch_rule_save_preserves_working_rules_and_candidate_statuses(
    tmp_path, monkeypatch
):
    window = candidate_window(tmp_path, monkeypatch)
    before = window._book_document
    monkeypatch.setattr(window.book_store, "save", Mock(side_effect=OSError("disk full")))
    window.confirm_selected_candidates()
    assert window._book_document is before
    assert {c.status for c in window._candidate_document.candidates} == {"pending"}
