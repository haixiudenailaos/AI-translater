"""End-to-end boundaries for the eleven implementation-audit fixes."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_glossary_store import BookGlossaryStore
from src.application.candidate_ai_analysis import (
    AnalysisResult,
    AnalysisValidationError,
    apply_analysis_suggestions,
    build_batch_prompt,
    parse_analysis_response,
    run_candidate_analysis,
)
from src.application.candidate_store import CandidateStore
from src.application.glossary_activity import BookActivity, decode_rules, encode_rules
from src.application.glossary_impact import analyze_book_rule_impact
from src.application.glossary_runtime import GlossaryRuntime, runtime_for_mapping_dir
from src.application.translation_document import TranslationDocument
from src.application.translation_events import TranslationEventKind, TranslationProgressEvent
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.project import TranslationProject
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.ui.glossary_window import GlossaryWindow
from src.ui.settings_window import SettingsWindow
from src.ui.translation_controller import TranslationController
from tests.test_dynamic_glossary_translation import GlossaryConfigManager, make_engine

RULE = GlossaryRule("Alice", "艾丽斯", "zh")


def controller(mode="term_recheck", config=None):
    c = TranslationController.__new__(TranslationController)
    c._document = TranslationDocument()
    c._document.replace(["Alice arrived.", "Alice left."], ["old", "old"])
    c._current_run_id = None
    c.config_manager = config or GlossaryConfigManager((RULE,))
    c._on_retranslated = Mock()
    c.status_updater = Mock()
    c._new_run_id(mode)
    # Production initializes the frozen result-guard snapshot on the worker
    # before issuing the first request.
    c.translator = SimpleNamespace()
    c._prepare_glossary_runtime()
    return c


@pytest.mark.parametrize("mode", ["term_recheck", "retranslate", "full"])
def test_new_manual_translation_is_never_overwritten(mode):
    c = controller(mode)
    c._document.update_target(0, "human", manually_edited=True)
    accepted = c._apply_to_document({0: "machine", 1: "other"})
    assert accepted == {1: "other"}
    assert c._document.row(0).target == "human"
    assert c._document.row(0).manually_edited
    assert c._skipped_write_indices == {0}


@pytest.mark.parametrize("mode", ["term_recheck", "retranslate", "full"])
@pytest.mark.parametrize("undo", [False, True])
def test_source_edits_and_undo_invalidate_only_the_edited_row(mode, undo):
    c = controller(mode)
    before = c._document.row(0).source
    c._document.update_source(0, "Bob arrived.")
    if undo:
        c._document.update_source(0, before)
    assert c._apply_to_document({0: "Alice result", 1: "valid"}) == {1: "valid"}
    assert c._document.row(0).target == "old"


def test_old_manual_translation_can_be_explicitly_retranslated():
    c = controller()
    c._document.update_target(0, "old human", manually_edited=True)
    c._current_run_id = None
    c._new_run_id("retranslate")
    c._prepare_glossary_runtime()
    assert c._apply_to_document({0: "authorized"}) == {0: "authorized"}
    assert not c._document.row(0).manually_edited


@pytest.mark.parametrize("change", ["replace", "session", "rule"])
def test_retranslation_rejects_changed_identity_or_rules(change):
    c = controller()
    if change == "replace":
        c._document.replace(c._document.source_lines(), ["replacement", "replacement"])
    elif change == "session":
        c._get_session_id = lambda: "new session"
    else:
        c.config_manager._rules = (GlossaryRule("Alice", "新名字", "zh"),)
        c.config_manager.version += 1
    assert c._apply_to_document({0: "obsolete"}) == {}


def test_same_value_human_edit_still_invalidates_write():
    c = controller("retranslate")
    c._document.update_target(0, "old", manually_edited=True)
    assert c._apply_to_document({0: "new"}) == {}


def test_controller_commit_accumulates_candidates_without_opening_glossary(tmp_path):
    c = controller("full")
    captured: list[dict] = []

    class _Sink:
        def submit_usage(self, _fingerprint: str, rows: list[dict]) -> None:
            captured.extend(rows)

    runtime = runtime_for_mapping_dir(
        c.config_manager,
        tmp_path,
        source_lines=c._document.source_lines(),
        chapter_ids=("one", "two"),
        usage_sink=_Sink(),
    )
    c._active_glossary_runtime = runtime
    c._committing_rules_json = encode_rules((RULE,))
    c._apply_to_document({0: "艾丽斯来了", 1: "艾丽斯走了"})
    runtime.flush_activity()
    store = CandidateStore(tmp_path)
    document = store.load()
    candidate = document.find_by_nfc("Alice")
    assert candidate.suggested_target == "艾丽斯"
    assert candidate.chapter_counts == {"one": 1, "two": 1}
    assert {r.line_index for r in store.read_occurrences() if r.origin == "translated"} == {0, 1}
    assert len(captured) == 2
    assert decode_rules(captured[0]["rules"]) == (RULE,)


def test_rejected_result_does_not_contribute_evidence(tmp_path):
    c = controller("full")
    runtime = runtime_for_mapping_dir(
        c.config_manager, tmp_path, source_lines=c._document.source_lines()
    )
    c._active_glossary_runtime = runtime
    c._document.update_target(0, "human", manually_edited=True)
    assert c._apply_to_document({0: "machine"}) == {}
    runtime.flush_activity()
    assert not CandidateStore(tmp_path).candidates_path.exists()


def test_successful_equal_value_is_recorded_without_dirty_change(tmp_path):
    c = controller("full")
    c._document.update_target(0, "same", target_language="zh")
    # This is the value at dispatch, not an external metadata edit during the request.
    c._current_run_id = None
    c._new_run_id("full")
    runtime = runtime_for_mapping_dir(
        c.config_manager, tmp_path, source_lines=c._document.source_lines()
    )
    c._active_glossary_runtime = runtime
    assert c._apply_to_document({0: "same"}) == {}
    runtime.flush_activity()
    assert any(row.origin == "translated" for row in CandidateStore(tmp_path).read_occurrences())


def test_accumulation_survives_restart_and_preserves_human_state(tmp_path):
    sources = ("Alice arrived.", "Alice left.")
    first = BookActivity(tmp_path / "book_glossary.json", sources)
    first.submit({0: "艾丽斯来了"}, "zh")
    first.flush()
    store = CandidateStore(tmp_path)
    document = store.load()
    alice = document.find_by_nfc("Alice")
    store.save(document.with_candidate_statuses({alice.id: "ignored"}))
    second = BookActivity(tmp_path / "book_glossary.json", sources)
    second.submit({1: "艾丽斯走了"}, "zh")
    second.flush()
    assert store.load().find_by_nfc("Alice").status == "ignored"
    evidence = json.loads((tmp_path / "term_translation_evidence.json").read_text(encoding="utf-8"))
    assert set(evidence["targets"]["zh"]) == {"0"}
    # A restart replays the checkpoint plus deltas without rewriting the checkpoint.
    from src.application import glossary_activity

    glossary_activity._evidence_cache.clear()
    restored = BookActivity(tmp_path / "book_glossary.json", sources)
    restored._commit_evidence({})
    assert restored._targets["zh"] == {0: "艾丽斯来了", 1: "艾丽斯走了"}


def test_activity_isolates_projects_and_languages(tmp_path):
    a = BookActivity(
        tmp_path / "aaaaaaaaaaaaaaaa.book_glossary.json", ("Alice arrived.", "Alice left.")
    )
    b = BookActivity(tmp_path / "bbbbbbbbbbbbbbbb.book_glossary.json", ("Bob arrived.",))
    a.submit({0: "Алиса пришла"}, "ru")
    a.submit({1: "艾丽斯走了"}, "zh")
    b.submit({0: "Боб пришёл"}, "ru")
    a.flush()
    b.flush()
    assert a.directory != b.directory
    doc = CandidateStore(a.directory).load()
    # One line per language cannot supply the minimum two-line alignment.
    assert not doc.find_by_nfc("Alice").suggested_target
    assert CandidateStore(b.directory).load().find_by_nfc("Alice") is None


def test_runtime_core_uses_real_occurrence_frequency_and_refreshes_rules():
    rules = tuple(GlossaryRule(f"Term{i:03}", f"词{i}", "zh") for i in range(110))
    config = GlossaryConfigManager(rules)
    runtime = GlossaryRuntime(
        config, source_lines=("Term109 Term109 Term109", "Term108"), core_limit=1
    )
    snapshot = runtime.snapshot("zh")
    assert snapshot.core_rules[0].source == "Term109"
    assert runtime.snapshot("zh") is snapshot
    config._rules = (*rules, GlossaryRule("Extra", "更多", "zh"))
    config.version += 1
    assert runtime.snapshot("zh").core_rules[0].source == "Term109"


@pytest.mark.parametrize("dynamic", [True, False])
def test_disable_injection_excludes_both_static_and_dynamic_rules(dynamic):
    engine, api = make_engine((RULE,))
    engine.config_manager._app_config["glossary_injection_enabled"] = False
    engine.config_manager.get_glossary_prompt = lambda: "STATIC Alice RULE"
    if dynamic:
        engine.glossary_runtime = GlossaryRuntime(engine.config_manager)
    context = engine.build_run_context()
    assert context.glossary_runtime is None
    assert context.glossary_prompt == ""
    completed = []
    engine.translate_fast_mode("Alice arrived.", lambda *_: None, completed.append)
    assert completed[0].is_success
    assert all(
        "艾丽斯" not in (prompt or "") and "STATIC" not in (prompt or "")
        for prompt in api.system_prompts
    )


def test_term_consistency_mode_overrides_disabled_global_injection():
    """§5.2：勾选术语一致性时，任务级覆盖不能被全局关闭开关抵消。"""
    engine, api = make_engine((RULE,))
    engine.config_manager._app_config["glossary_injection_enabled"] = False
    engine.glossary_runtime = GlossaryRuntime(engine.config_manager)
    engine.force_glossary_injection = True
    context = engine.build_run_context()
    assert context.glossary_runtime is not None
    completed = []
    engine.translate_fast_mode("Alice arrived.", lambda *_: None, completed.append)
    assert completed[0].is_success
    assert any("艾丽斯" in (prompt or "") for prompt in api.system_prompts)


def test_engine_events_carry_actual_dispatched_rule_payload():
    engine, _ = make_engine((RULE,))
    engine.glossary_runtime = GlossaryRuntime(engine.config_manager)
    events = []
    engine.translate_fast_mode(
        "Alice arrived.", lambda _, data: events.append(data), lambda _: None
    )
    final = [
        event for event in events if not event.get("streaming") and event.get("translated_lines")
    ]
    assert final
    assert decode_rules(final[-1]["glossary_rules_json"]) == (RULE,)


def test_event_reducer_uses_payload_during_commit_only():
    c = controller("full")
    observed = []
    c._route_progress_render = lambda *_: observed.append(c._committing_rules_json)
    c._dispatch_batch_completed_event(
        TranslationProgressEvent(
            "run",
            TranslationEventKind.BATCH_COMPLETED,
            0,
            1,
            1,
            100,
            translated_lines=("done",),
            glossary_rules_json="actual",
        )
    )
    assert observed == ["actual"]
    assert c._committing_rules_json == ""


def test_same_entity_duplicate_binding_rejected_before_disk_mutation(tmp_path):
    store = BookGlossaryStore.for_directory(tmp_path)
    valid = BookGlossaryDocument(
        entities=(BookEntity("e1", rules=(BookAliasRule("Alice", "甲", "zh"),)),)
    )
    store.save(valid)
    before = store.path.read_bytes()
    invalid = BookGlossaryDocument(
        entities=(
            BookEntity(
                "e1",
                rules=(BookAliasRule("Alice", "甲", "zh"), BookAliasRule("Alice", "乙", "Chinese")),
            ),
        )
    )
    with pytest.raises(ValueError, match="重复绑定"):
        store.save(invalid)
    assert store.path.read_bytes() == before


def test_evidence_references_roundtrip_and_unknown_references_fail():
    candidate = TermCandidate("c", "Alice", snippets=("Alice arrived.", "Alice left."))
    payload = json.loads(build_batch_prompt((candidate,), ()))
    assert payload["candidates"][0]["evidence"][0]["id"] == candidate.evidence_ids[0]

    def response(prompt):
        return json.dumps(
            {
                "suggestions": [
                    {
                        "id": "c",
                        "suggested_target": "艾丽斯",
                        "evidence_ids": [candidate.evidence_ids[0]],
                    }
                ]
            }
        )

    result = run_candidate_analysis((candidate,), (), request_fn=response)
    merged = apply_analysis_suggestions(
        CandidateDocument(candidates=(candidate,)), result.suggestions, target_language="zh"
    )
    restored = CandidateDocument.from_dict(merged.to_dict())
    assert restored.candidates[0].suggested_evidence_ids == (candidate.evidence_ids[0],)
    assert restored.without_suggestions().candidates[0].suggested_evidence_ids == ()
    invalid = json.dumps(
        {"suggestions": [{"id": "c", "suggested_target": "艾丽斯", "evidence_ids": ["invented"]}]}
    )
    with pytest.raises(AnalysisValidationError, match="证据"):
        parse_analysis_response(invalid, ["c"], [], {"c": candidate.evidence_ids})


def test_usage_missing_keeps_estimate_label_and_cost_range():
    w = GlossaryWindow.__new__(GlossaryWindow)
    w._ai_generation = 1
    w.analyze_button = Mock()
    w.cancel_ai_button = Mock()
    w.ai_status_label = Mock()
    w._ai_estimate = (1000, 500)
    w._on_ai_done(1, AnalysisResult(completed_batches=1, total_batches=1))
    assert "非实测" in w.ai_status_label.config.call_args.kwargs["text"]
    w.config_manager = SimpleNamespace(
        get_api_config=lambda **_: {
            "input_price_per_million": 1,
            "output_price_per_million": 2,
            "price_currency": "USD",
        }
    )
    assert "区间" in w._estimate_cost_note(1000, 500)
    assert "USD" in w._estimate_cost_note(1000, 500)


@pytest.mark.parametrize("price", ["-1", "nan", "inf", "abc"])
def test_invalid_price_input_is_rejected(price):
    def var(value):
        return SimpleNamespace(get=lambda: value)

    w = SimpleNamespace(
        model_var=var("test"),
        display_to_model_map={},
        provider_var=var("siliconflow"),
        base_url_var=var(""),
        api_key_var=var("key"),
        temperature_var=var(0.3),
    )
    w.input_price_per_million_var = SimpleNamespace(get=lambda: price)
    w.output_price_per_million_var = SimpleNamespace(get=lambda: "1")
    with pytest.raises(ValueError, match="单价"):
        SettingsWindow._current_api_form_config(w)


def test_removed_alias_and_historical_batches_are_included_in_impact():
    project = TranslationProject(
        "p", "book.txt", "fp", "txt", "", ["Alice arrived.", "Weather."], ["旧名字", "天气"]
    )
    report = analyze_book_rule_impact(
        project,
        (),
        target_language="zh",
        usage_rows=[
            {"index": 0, "language": "zh", "batch_id": "run:1", "rules": encode_rules((RULE,))},
            {"index": 1, "language": "en", "batch_id": "other", "rules": encode_rules((RULE,))},
        ],
    )
    assert report.affected_indices == (0,)
    assert report.retranslatable_indices == (0,)
    assert report.historical_batch_ids == ("run:1",)


def test_current_compliant_translation_is_not_forced_to_retranslate_by_history():
    project = TranslationProject("p", "book.txt", "fp", "txt", "", ["Alice arrived."], ["艾丽斯"])
    report = analyze_book_rule_impact(
        project,
        (RULE,),
        target_language="zh",
        usage_rows=[
            {
                "index": 0,
                "language": "zh",
                "batch_id": "run:1",
                "rules": encode_rules((GlossaryRule("Alice", "旧名字", "zh"),)),
            },
        ],
    )
    assert report.historical_indices == (0,)
    assert report.retranslatable_indices == ()


def test_removed_alias_is_not_hidden_by_another_compliant_term():
    bob = GlossaryRule("Bob", "鲍勃", "zh")
    project = TranslationProject(
        "p", "book.txt", "fp", "txt", "", ["Alice met Bob."], ["旧名字遇见鲍勃"]
    )
    report = analyze_book_rule_impact(
        project,
        (bob,),
        target_language="zh",
        usage_rows=[
            {"index": 0, "language": "zh", "batch_id": "old", "rules": encode_rules((RULE, bob))},
        ],
    )
    assert report.nonconforming_indices == (0,)


def test_stale_ui_delta_preserves_new_background_evidence(tmp_path):
    from dataclasses import replace

    store = CandidateStore(tmp_path)
    stale = CandidateDocument(source_fingerprint="fp", candidates=(TermCandidate("c", "Alice"),))
    store.save(stale)
    latest = replace(
        stale,
        candidates=(
            replace(stale.candidates[0], suggested_target="艾丽斯", frequency=7),
            TermCandidate("new", "Bob"),
        ),
    )
    store.save(latest)
    result = store.update_latest(stale, lambda doc: doc.with_candidate_statuses({"c": "ignored"}))
    assert result.candidates[0].legacy_unscoped_suggestion == "艾丽斯"
    assert result.candidates[0].state_for("").draft_target == "艾丽斯"
    assert result.candidates[0].frequency == 7
    assert result.candidates[0].status == "ignored"
    assert len(result.candidates) == 2
    with pytest.raises(ValueError, match="更新"):
        store.update_latest(replace(stale, source_fingerprint="other"), lambda doc: doc)


def test_automatic_local_evidence_refreshes_after_retranslation(tmp_path):
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice arrived."] * 4)
    activity.submit({0: "OldName", 1: "OldName"}, "en")
    activity.flush()
    activity.submit(dict.fromkeys(range(4), "NewName"), "en")
    activity.flush()
    doc = CandidateStore(tmp_path).load()
    assert doc is not None
    alice = next(c for c in doc.candidates if c.source == "Alice")
    assert alice.suggested_target == "NewName"
    assert alice.suggestion_evidence_count == 4


def test_corrupt_translation_evidence_is_preserved_then_rebuilt(tmp_path):
    path = tmp_path / "term_translation_evidence.json"
    path.write_text("broken", encoding="utf-8")
    activity = BookActivity(tmp_path / "book_glossary.json", ["Alice arrived."] * 2)
    activity.submit({0: "艾丽斯来了", 1: "艾丽斯来了"}, "zh")
    activity.flush()
    assert json.loads(path.read_text(encoding="utf-8"))["targets"]["zh"]
    assert (
        next(tmp_path.glob("term_translation_evidence.corrupt.*.json")).read_text(encoding="utf-8")
        == "broken"
    )


def test_new_batch_uses_updated_rules_in_same_retranslation_run():
    c = controller()
    updated = GlossaryRule("Alice", "新名字", "zh")
    c.config_manager._rules = (updated,)
    c.config_manager.version += 1
    c._committing_rules_json = encode_rules((updated,))
    assert c._apply_to_document({0: "新名字"}) == {0: "新名字"}


def test_ui_ai_batch_accepts_authorized_language_switch(tmp_path):
    from src.application.candidate_ai_analysis import AnalysisSuggestion

    w = GlossaryWindow.__new__(GlossaryWindow)
    w._ai_generation = 1
    w._candidate_document = CandidateDocument(
        source_fingerprint="fp",
        suggestion_language="zh",
        candidates=(TermCandidate("c", "Alice", suggested_target="艾丽斯"),),
    )
    w._candidate_store = CandidateStore(tmp_path)
    w._candidate_store.save(w._candidate_document)
    w._render_candidates = Mock()
    suggestion = AnalysisSuggestion(
        candidate_id="c",
        suggested_target="Алиса",
        category="person",
        entity_id="",
        reading="",
        confidence="high",
    )
    w._on_ai_batch(1, SimpleNamespace(suggestions=(suggestion,)), "ru")
    assert w._candidate_document.suggestion_language == "ru"
    assert w._candidate_document.candidates[0].suggested_target == "Алиса"
