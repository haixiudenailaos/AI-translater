"""Review-token reuse, parent-language inheritance and safe legacy deduplication."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application import glossary_matching
from src.application.glossary_matching import PreparedTargetText, TargetMatchState, match_target
from src.application.quality_review import inspect_quality
from src.core.translator import TranslatorEngine
from src.domain.glossary import GlossaryRule, TargetMatchMode, select_glossary_rules
from src.domain.project import TranslationProject
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow


@pytest.mark.parametrize(
    ("language", "term", "text", "variants"),
    [
        ("ru", "Иван", "Он встретил Ивана.", ()),
        ("fi", "Helsinki", "Asun Helsingissä.", ()),
        ("ru", "Иван", "xxИвана", ()),
        ("ru", "Иван", "Ивановичпетров", ()),
        ("ru", "Иван", "Ивана", ("Ивана",)),
        ("hi", "राम", "रामायण", ()),
        ("th", "กรุง", "กรุงเทพมหานคร", ()),
        ("en", "José", "JOSE\u0301 arrived.", ()),
        ("de", "Straße", "STRASSE", ()),
    ],
)
def test_prepared_target_preserves_one_shot_unicode_and_morphological_results(
    language, term, text, variants
):
    expected = match_target(text, term, target_language=language, variants=variants)
    assert (
        match_target(PreparedTargetText(text), term, target_language=language, variants=variants)
        == expected
    )


def test_quality_tokenizes_each_relevant_line_once_instead_of_once_per_rule(monkeypatch):
    tokenizer = Mock(wraps=glossary_matching._word_spans)
    monkeypatch.setattr(glossary_matching, "_word_spans", tokenizer)
    rules = [GlossaryRule(f"Hero{i}", f"Иван{i}", "ru") for i in range(20)]
    source = " and ".join(rule.source for rule in rules)
    project = TranslationProject(
        "p", "book", "sha", "txt", "", [source] * 4, ["Совсем другое предложение."] * 4
    )
    report = inspect_quality(project, glossary_terms=rules, target_language="ru")
    assert tokenizer.call_count == 4
    assert report.glossary_review_lines == 4
    assert report.glossary_miss_lines == 0
    assert (
        len([issue for issue in report.issues if issue.issue_type.value == "glossary_review"]) == 80
    )


def test_prepared_target_index_is_lazy_and_local_to_each_line(monkeypatch):
    tokenizer = Mock(wraps=glossary_matching._word_spans)
    monkeypatch.setattr(glossary_matching, "_word_spans", tokenizer)
    first = PreparedTargetText("Иван встретил Ивана.")
    assert match_target(first, "Иван", target_language="ru").confirmed
    assert tokenizer.call_count == 0
    assert match_target(first, "Ивану", target_language="ru").state is TargetMatchState.POSSIBLE
    match_target(first, "Иваном", target_language="ru")
    assert tokenizer.call_count == 1
    assert (
        match_target(PreparedTargetText("Пётр ушёл."), "Иван", target_language="ru").state
        is TargetMatchState.MISSING
    )
    assert tokenizer.call_count == 2


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("简体中文", {"Alice": "艾丽斯", "Bob": "鲍勃"}),
        ("zh-CN", {"Alice": "艾丽斯", "Bob": "鲍勃"}),
        ("繁體中文", {"Alice": "愛麗絲", "Bob": "鲍勃"}),
        ("中文", {"Alice": "通用名", "Bob": "鲍勃"}),
        ("en-US", {}),
    ],
)
def test_parent_language_is_inherited_per_alias_and_specific_language_overrides(
    requested, expected
):
    rules = [
        GlossaryRule("Alice", "通用名", "中文"),
        GlossaryRule("Bob", "鲍勃", "zh"),
        GlossaryRule("Alice", "艾丽斯", "zh-hans"),
        GlossaryRule("Alice", "愛麗絲", "zh-hant"),
    ]
    assert {
        rule.source: rule.target for rule in select_glossary_rules(rules, requested)
    } == expected


def test_regional_siblings_and_script_siblings_do_not_inherit_each_other():
    rules = (GlossaryRule("Alice", "US name", "en-US"),)
    assert not select_glossary_rules(rules, "en-GB")
    assert not select_glossary_rules(rules, "en")
    assert not select_glossary_rules((GlossaryRule("Alice", "简体", "zh-hans"),), "zh-hant")


def test_specific_override_uses_normalized_alias_and_most_specific_ancestor():
    rules = [
        GlossaryRule("Jose\u0301", "Generic", "en"),
        GlossaryRule("José", "Script", "en-Latn"),
        GlossaryRule("José", "Local", "en-Latn-US"),
    ]
    assert select_glossary_rules(rules, "en-Latn-US") == (rules[-1],)
    assert select_glossary_rules(rules, "en-Latn-GB") == (rules[1],)


def test_migrated_chinese_rules_still_inject_and_check_after_switch_to_simplified(
    tmp_config_manager, tmp_app_paths
):
    manager = tmp_config_manager
    manager.glossary_file.write_text(
        json.dumps({"terms": [{"source": "Alice", "target": "艾丽斯"}]}), encoding="utf-8"
    )
    manager.glossary = manager.load_glossary()
    assert manager.save_app_config({"target_language": "简体中文"})
    manager = type(manager)(app_paths=tmp_app_paths, secret_store=manager._secret_store)
    assert manager.get_glossary_rules()[0].target_language == "zh"
    assert "艾丽斯" in manager.get_glossary_prompt()
    assert "通用中文（zh）规则 1 条" in manager.get_glossary_language_notice()
    project = TranslationProject("p", "book", "sha", "txt", "", ["Alice arrived."], ["某人来了。"])
    assert (
        inspect_quality(
            project, glossary_terms=manager.get_glossary_rules(), target_language="zh-CN"
        ).glossary_miss_lines
        == 1
    )
    assert manager.add_glossary_term("Alice", "爱丽丝", target_language="简体中文")
    assert manager.get_glossary_language_notice() == ""
    assert "艾丽斯" not in manager.get_glossary_prompt()
    assert "爱丽丝" in manager.get_glossary_prompt()


def test_quality_uses_same_inheritance_and_specific_override_as_injection():
    rules = [GlossaryRule("Hero", "通用", "zh"), GlossaryRule("Hero", "特定", "zh-hans")]
    project = TranslationProject("p", "f", "sha", "txt", "", ["Hero arrived."], ["特定来了。"])
    assert (
        inspect_quality(project, glossary_terms=rules, target_language="zh-CN").glossary_miss_lines
        == 0
    )
    project.translated_lines[0] = "通用来了。"
    report = inspect_quality(project, glossary_terms=rules, target_language="zh-CN")
    assert report.glossary_miss_lines == 1
    assert "特定" in report.issues[-1].message


def test_inherited_rule_change_updates_request_context_but_sibling_does_not(tmp_config_manager):
    manager = tmp_config_manager
    manager.save_app_config({"target_language": "简体中文"})
    manager.add_glossary_term("Alice", "艾丽斯", target_language="zh")
    engine = TranslatorEngine(manager)
    first = engine.build_run_context()
    manager.add_glossary_term("Alice", "愛麗絲", target_language="zh-hant")
    assert engine.build_run_context().glossary_version == first.glossary_version
    manager.add_glossary_term("Alice", "爱丽丝", target_language="zh")
    assert engine.build_run_context().glossary_version != first.glossary_version


def test_inherited_rule_ignores_do_not_cross_requested_languages():
    project = TranslationProject("p", "f", "sha", "txt", "", ["Hero arrived."], ["wrong"])
    rules = (GlossaryRule("Hero", "Alice", "en", TargetMatchMode.WORD),)
    first = inspect_quality(project, glossary_terms=rules, target_language="en-US")
    assert first.glossary_miss_lines == 1
    assert (
        inspect_quality(
            project,
            glossary_terms=rules,
            target_language="en-GB",
            ignored_issue_ids=[issue.issue_id for issue in first.issues],
        ).glossary_miss_lines
        == 1
    )


def test_legacy_duplicates_keep_last_valid_record_and_backup_original(tmp_config_manager):
    manager = tmp_config_manager
    old = {
        "terms": [
            {"source": "Jose\u0301", "target": "旧名"},
            {"source": "José", "target": "New", "target_language": "en"},
            {"source": "José", "target": "新名", "note": "keep this"},
        ]
    }
    manager.glossary_file.write_text(json.dumps(old), encoding="utf-8")
    manager.glossary = manager.load_glossary()
    assert not manager.glossary_load_error
    assert "1 条重复" in manager.glossary_load_warning
    assert manager.get_glossary_rules("zh")[0].target == "新名"
    assert manager.get_glossary_rules("en")[0].target == "New"
    assert manager.get_glossary()["terms"][0]["note"] == "keep this"
    backup = manager.glossary_file.with_name("glossary.before-language-scoping.json")
    assert json.loads(backup.read_text(encoding="utf-8")) == old
    manager.glossary = manager.load_glossary()
    assert not manager.glossary_load_warning
    assert len(manager.get_glossary()["terms"]) == 2
    assert json.loads(backup.read_text(encoding="utf-8")) == old


@pytest.mark.parametrize("case", ["modern_duplicate", "invalid_legacy_duplicate"])
def test_invalid_or_modern_conflicts_still_preserve_file_without_publishing(
    tmp_config_manager, case
):
    manager = tmp_config_manager
    data = {"terms": [{"source": "Hero", "target": "One"}, {"source": "Hero", "target": "Two"}]}
    if case == "modern_duplicate":
        data["schema_version"] = 2
    else:
        data["terms"][-1]["target"] = ""
    manager.glossary_file.write_text(json.dumps(data), encoding="utf-8")
    before = manager.glossary_file.read_bytes()
    manager.glossary = manager.load_glossary()
    assert manager.glossary_load_error
    assert not manager.glossary_load_warning
    assert not manager.save_config().glossary_saved
    assert manager.glossary_file.read_bytes() == before


def test_legacy_dedup_write_failure_keeps_original_and_reports_no_success(
    tmp_config_manager, monkeypatch
):
    manager = tmp_config_manager
    old = {"terms": [{"source": "Hero", "target": "One"}, {"source": "Hero", "target": "Two"}]}
    manager.glossary_file.write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setattr(
        "src.config.config_manager.write_json_atomic", Mock(side_effect=OSError("full"))
    )
    manager.glossary = manager.load_glossary()
    assert manager.glossary_load_error
    assert not manager.glossary_load_warning
    assert json.loads(manager.glossary_file.read_text(encoding="utf-8")) == old


def test_dedup_keeps_both_existing_backup_and_current_original(tmp_config_manager):
    manager = tmp_config_manager
    backup = manager.glossary_file.with_name("glossary.before-language-scoping.json")
    previous = {"terms": [{"source": "Earlier", "target": "Earlier"}]}
    backup.write_text(json.dumps(previous), encoding="utf-8")
    current = {
        "terms": [
            {"source": "Hero", "target": "One"},
            {"source": "Hero", "target": "Two"},
        ]
    }
    manager.glossary_file.write_text(json.dumps(current), encoding="utf-8")
    manager.glossary = manager.load_glossary()
    assert not manager.glossary_load_error
    assert manager.get_glossary_rules()[0].target == "Two"
    assert json.loads(backup.read_text(encoding="utf-8")) == previous
    additional = list(backup.parent.glob("glossary.before-language-scoping.*.json"))
    assert len(additional) == 1
    assert json.loads(additional[0].read_text(encoding="utf-8")) == current


def test_editor_displays_actual_parent_rule_count_and_specific_overrides():
    window = GlossaryWindow.__new__(GlossaryWindow)
    window._default_language = "zh-hans"
    window.glossary_data = {
        "terms": [
            {"source": "Alice", "target": "通用", "target_language": "zh"},
            {"source": "Alice", "target": "特定", "target_language": "zh-hans"},
            {"source": "Bob", "target": "鲍勃", "target_language": "zh"},
        ]
    }
    window.language_notice_label = Mock()
    window._render_terms = Mock()
    window.load_terms()
    assert "通用中文（zh）规则 1 条" in window.language_notice_label.config.call_args.kwargs["text"]


def test_main_window_exposes_inheritance_even_without_configured_api(tmp_config_manager):
    manager = tmp_config_manager
    manager.add_glossary_term("Alice", "艾丽斯", target_language="zh")
    manager.save_app_config({"target_language": "简体中文"})
    window = SimpleNamespace(
        config_manager=manager,
        api_status_label=Mock(),
        model_label=Mock(cget=Mock(return_value="请配置 API")),
        setup_table_styles=Mock(),
    )
    MainWindow._apply_api_status(window, False)
    assert "通用中文（zh）规则 1 条" in window.model_label.config.call_args.kwargs["text"]


def test_closing_glossary_refreshes_notice_only_for_its_top_level(monkeypatch):
    top = Mock()
    monkeypatch.setattr(
        "src.ui.glossary_window.GlossaryWindow",
        lambda *_args: SimpleNamespace(window=top),
    )
    window = SimpleNamespace(
        root=object(),
        config_manager=object(),
        _closed=False,
        _api_configured=False,
        _apply_api_status=Mock(),
    )
    MainWindow.open_glossary(window)
    refresh = top.bind.call_args.args[1]
    refresh(SimpleNamespace(widget=object()))
    window._apply_api_status.assert_not_called()
    refresh(SimpleNamespace(widget=top))
    window._apply_api_status.assert_called_once_with(False)
    window._closed = True
    refresh(SimpleNamespace(widget=top))
    window._apply_api_status.assert_called_once_with(False)
