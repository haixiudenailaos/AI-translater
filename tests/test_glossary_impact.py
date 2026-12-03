"""Glossary impact-analysis and selective retranslation (plan §10, iteration 4)."""

from src.application.glossary_impact import (
    analyze_book_rule_impact,
    select_retranslation_indices,
)
from src.domain.glossary import GlossaryRule
from src.domain.project import TranslationProject


def make_project(sources, targets, manually_edited=()):
    project = TranslationProject(
        "p",
        "book.epub",
        "sha",
        "epub",
        "",
        list(sources),
        list(targets),
        manually_edited_indices=set(manually_edited),
    )
    project.model_snapshot.target_language = "zh"
    return project


RULES = (
    GlossaryRule("Alice", "艾丽斯", "zh"),
    GlossaryRule("北境之王", "北境之王", "zh"),
)


def test_affected_lines_are_only_alias_lines():
    project = make_project(
        ["Alice 来了。", "普通句子。", "他自称北境之王。"],
        ["艾丽斯来了。", "翻译好了。", "北境之王登场。"],
    )
    report = analyze_book_rule_impact(project, RULES)
    assert report.affected_indices == (0, 2)
    assert report.nonconforming_indices == ()


def test_nonconforming_lines_found_by_local_recheck():
    project = make_project(
        ["Alice 来了。", "Alice 笑了。"],
        ["爱丽丝来了。", "艾丽斯笑了。"],
    )
    report = analyze_book_rule_impact(project, RULES)
    assert report.nonconforming_indices == (0,)
    assert report.details and report.details[0][1] == "Alice"


def test_inflected_match_counts_as_confirmed():
    project = make_project(["Иван пришёл."], ["Ивана встретили дома."])
    report = analyze_book_rule_impact(
        project,
        (GlossaryRule("Иван", "Иван", "ru"),),
        target_language="ru",
    )
    # Иван/Ивана 是词形复核提示，不算确认——进入非符合集合。
    assert report.nonconforming_indices == (0,)
    assert report.retranslatable_indices == (0,)


def test_manually_edited_lines_protected_from_retranslation():
    project = make_project(
        ["Alice 来了。", "Alice 走了。", "Alice 唱歌。"],
        ["爱丽丝来了。", "自定义译法。", "随便译的。"],
        manually_edited={1},
    )
    report = analyze_book_rule_impact(project, RULES)
    assert set(report.nonconforming_indices) == {0, 1, 2}
    assert report.manually_edited_indices == (1,)
    assert select_retranslation_indices(report) == (0, 2)
    # 显式 include 才包含人工行；默认绝不覆盖人工修改（§10）。
    assert select_retranslation_indices(report, include_manually_edited=True) == (0, 1, 2)


def test_language_filter_excludes_other_language_rules():
    project = make_project(["Alice came."], ["Alice 来了。"])
    report = analyze_book_rule_impact(project, (GlossaryRule("Alice", "Alice", "en"),))
    assert report.checked_rules == 0
    assert report.affected_indices == ()


def test_variant_targets_count_as_confirmed():
    project = make_project(["Alice 来了。"], ["爱丽丝来了。"])
    rules = (GlossaryRule("Alice", "艾丽斯", "zh", target_variants=("爱丽丝",)),)
    report = analyze_book_rule_impact(project, rules)
    assert report.nonconforming_indices == ()


def test_empty_and_blank_lines_skipped():
    project = make_project(["", "   ", "Alice 来了。"], ["", "  ", ""])
    report = analyze_book_rule_impact(project, RULES)
    assert report.affected_indices == (2,)
    assert report.nonconforming_indices == (2,)


def test_details_bounded():
    lines = [f"Alice 第{i}次出现。" for i in range(80)]
    project = make_project(lines, [""] * 80)
    report = analyze_book_rule_impact(project, RULES)
    assert len(report.details) == 50
    assert len(report.nonconforming_indices) == 80


def test_main_window_recheck_passes_explicit_target_language(monkeypatch):
    """运行时项目无 model_snapshot：复检必须显式传语言（审核发现 1）。"""
    from types import SimpleNamespace
    from unittest.mock import Mock

    import src.ui.main_window as main_window_module
    from src.application.glossary_impact import GlossaryImpactReport

    captured: dict = {}

    def fake_analyze(project, rules, *, target_language=None, max_details=50):
        captured["language"] = target_language
        captured["rule_count"] = len(rules)
        return GlossaryImpactReport(
            checked_rules=len(rules),
            target_language=target_language or "",
            affected_indices=(),
            nonconforming_indices=(),
            manually_edited_indices=(),
            details=(),
        )

    monkeypatch.setattr("src.application.glossary_impact.analyze_book_rule_impact", fake_analyze)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    store = SimpleNamespace(
        load=lambda: SimpleNamespace(
            confirmed_rules=lambda: (GlossaryRule("Alice", "艾丽斯", "zh"),)
        ),
        corrupt_error="",
    )
    window = SimpleNamespace(
        _current_book_glossary_store=lambda: store,
        config_manager=SimpleNamespace(get_app_config=lambda: {"target_language": "俄语"}),
        _build_runtime_project=lambda: SimpleNamespace(),
        update_status=Mock(),
        root=object(),
    )
    main_window_module.MainWindow.run_book_term_recheck(window)
    assert captured["language"] == "俄语"
    assert captured["rule_count"] == 1
