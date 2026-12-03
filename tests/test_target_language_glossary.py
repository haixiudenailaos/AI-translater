"""Target-language scoping, uncertain morphology and glossary editor regressions."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.glossary_matching import (
    GlossaryMatcher,
    TargetMatchState,
    contains_target,
    match_target,
)
from src.application.quality_review import QualityIssueType, QualitySeverity, inspect_quality
from src.config.config_manager import ConfigManager
from src.core.translator import TranslatorEngine
from src.domain.glossary import GlossaryRule, TargetMatchMode, normalize_glossary_payload
from src.domain.project import ModelSnapshot, TranslationProject
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow


def report_for(language, target, *, variants=(), mode=TargetMatchMode.AUTO):
    project = TranslationProject(
        "test",
        "book.txt",
        "sha",
        "txt",
        "",
        ["Hero arrived."],
        [target],
        model_snapshot=ModelSnapshot(target_language=language),
    )
    return inspect_quality(
        project,
        glossary_terms=[
            GlossaryRule(
                "Hero",
                {
                    "ru": "Иван",
                    "fi": "Helsinki",
                    "tr": "Ankara",
                    "ar": "محمد",
                    "hi": "राम",
                    "ko": "민수",
                }.get(language, "Alice"),
                language,
                mode,
                variants,
            ),
        ],
    )


@pytest.mark.parametrize("target", ["ALICE arrived.", "alice arrived.", "Alice arrived."])
def test_target_case_is_insensitive_but_source_case_and_boundaries_are_preserved(target):
    assert contains_target(target, "Alice")
    assert not list(GlossaryMatcher(["Alice"]).find("alice arrived."))
    assert not contains_target("MALICE arrived.", "Alice")
    assert report_for("en", target).glossary_miss_lines == 0


def test_target_casefold_supports_canonical_accents_and_expansions():
    assert contains_target("JOSE\u0301", "José")
    assert contains_target("STRASSE", "Straße")


def test_german_target_lowercase_is_confirmed():
    assert report_for("de", "alice kam an.").glossary_review_lines == 0
    assert report_for("de", "alice kam an.").glossary_miss_lines == 0


@pytest.mark.parametrize(
    ("language", "term", "inflection"),
    [
        ("ru", "Иван", "Ивана"),
        ("fi", "Helsinki", "Helsingissä"),
        ("tr", "Ankara", "Ankarada"),
        ("ar", "محمد", "محمدون"),
        ("hi", "राम", "रामायण"),
        ("ko", "민수", "민수는"),
    ],
)
def test_inflected_targets_require_review_without_counting_as_glossary_misses(
    language, term, inflection
):
    result = match_target(inflection, term, target_language=language)
    assert not result.confirmed
    assert result.needs_review
    assert not contains_target(inflection, term, target_language=language)
    report = report_for(language, inflection)
    checks = [i for i in report.issues if i.issue_type is QualityIssueType.GLOSSARY_REVIEW]
    assert len(checks) == 1
    assert checks[0].severity is QualitySeverity.INFO
    assert report.glossary_miss_lines == 0
    assert report.glossary_review_lines == 1
    assert report.error_count == 0


@pytest.mark.parametrize(
    ("language", "term", "word"),
    [
        ("ru", "Иван", "Ивана"),
        ("fi", "Helsinki", "Helsingissä"),
        ("tr", "Ankara", "Ankarada"),
    ],
)
def test_prefix_is_only_a_weak_hint_at_token_start(language, term, word):
    assert match_target(word, term, target_language=language).state is TargetMatchState.POSSIBLE
    assert (
        match_target("xx" + word, term, target_language=language).state is TargetMatchState.MISSING
    )
    assert match_target(word, term, target_language=language, variants=[word]).confirmed


@pytest.mark.parametrize("language", ["ru", "fi", "tr", "ar", "hi", "zz"])
def test_absent_term_in_morphological_or_unknown_language_remains_info(language):
    report = report_for(language, "完全不同的译文")
    assert report.glossary_miss_lines == 0
    assert report.glossary_review_lines == 1


def test_explicit_variants_confirm_inflections_and_mode_can_be_overridden():
    assert report_for("fi", "Helsingissä", variants=("Helsingissä",)).glossary_review_lines == 0
    strict = report_for("ru", "Ивана", mode=TargetMatchMode.WORD)
    assert strict.glossary_miss_lines == 1
    assert strict.glossary_review_lines == 0
    assert report_for("en", "wrong").glossary_miss_lines == 1


@pytest.mark.parametrize(
    ("language", "term", "text"),
    [
        ("th", "กรุง", "กรุงเทพมหานคร"),
        ("my", "မြ", "မြန်မာ"),
        ("km", "កម", "កម្ពុជា"),
    ],
)
def test_unsegmented_target_substrings_are_not_confirmed(language, term, text):
    result = match_target(text, term, target_language=language)
    assert result.state is TargetMatchState.POSSIBLE
    assert result.needs_review
    assert not contains_target(text, term, target_language=language)
    assert contains_target(f" {term} ", term, target_language=language)


def test_very_short_continuous_source_alias_requires_isolation():
    assert not list(GlossaryMatcher(["မြ"]).find("မြန်မာ"))
    assert list(GlossaryMatcher(["မြ"]).find("「မြ」")) == ["မြ"]


@pytest.mark.parametrize(
    "source", ["老李来了。", "小王来了。", "阿张来了。", "李氏说。", "李씨는 왔다."]
)
def test_single_han_names_have_address_signals_beyond_japanese(source):
    assert list(GlossaryMatcher(["李", "王", "张"]).find(source))


def test_bare_single_surname_inside_full_name_stays_an_explicit_recall_limit():
    assert not list(GlossaryMatcher(["李"]).find("李明说。"))


def test_quality_filters_other_languages_and_counts_distinct_lines():
    project = TranslationProject(
        "test",
        "book",
        "sha",
        "txt",
        "",
        ["Hero and Other."],
        ["wrong"],
        model_snapshot=ModelSnapshot(target_language="英文"),
    )
    report = inspect_quality(
        project,
        glossary_terms=[
            GlossaryRule("Hero", "艾丽斯", "zh"),
            GlossaryRule("Hero", "Alice", "en"),
            GlossaryRule("Other", "Bob", "en"),
        ],
    )
    assert report.glossary_miss_lines == 1
    assert len([i for i in report.issues if i.issue_type is QualityIssueType.GLOSSARY_MISS]) == 2
    assert report.to_dict()["glossary_review_lines"] == 0
    assert all("艾丽斯" not in i.message for i in report.issues)


def test_ignore_ids_change_with_language_mode_and_approved_variants():
    first = report_for("ru", "wrong")
    project = TranslationProject("p", "f", "s", "txt", "", ["Hero arrived."], ["wrong"])
    for rule in [
        GlossaryRule("Hero", "Иван", "ru", TargetMatchMode.WORD),
        GlossaryRule("Hero", "Иван", "ru", target_variants=("Ивана",)),
    ]:
        report = inspect_quality(
            project,
            glossary_terms=[rule],
            target_language="ru",
            ignored_issue_ids=[i.issue_id for i in first.issues],
        )
        assert report.glossary_miss_lines + report.glossary_review_lines == 1


def test_same_source_coexists_per_language_and_survives_reload(tmp_config_manager):
    manager = tmp_config_manager
    assert manager.add_glossary_term("Alice", "艾丽斯", target_language="中文")
    assert manager.add_glossary_term("Alice", "Alice", target_language="English")
    assert len(manager.get_glossary()["terms"]) == 2
    assert "艾丽斯" in manager.get_glossary_prompt_for_language("zh")
    assert "艾丽斯" not in manager.get_glossary_prompt_for_language("en")
    manager.glossary = manager.load_glossary()
    assert {r.target for r in manager.get_glossary_rules("英文")} == {"Alice"}
    assert manager.remove_glossary_term("Alice", target_language="zh")
    assert len(manager.get_glossary()["terms"]) == 1
    assert manager.get_glossary_rules("en")[0].target == "Alice"


def test_legacy_glossary_is_bound_once_backed_up_and_not_retargeted_on_restart(
    tmp_config_manager, tmp_app_paths
):
    manager = tmp_config_manager
    old = {"terms": [{"source": "Alice", "target": "艾丽斯", "category": "通用"}]}
    manager.glossary_file.write_text(json.dumps(old), encoding="utf-8")
    manager.glossary = manager.load_glossary()
    backup = manager.glossary_file.with_name("glossary.before-language-scoping.json")
    assert json.loads(backup.read_text(encoding="utf-8")) == old
    assert manager.save_app_config({"target_language": "英文"})
    restarted = ConfigManager(app_paths=tmp_app_paths, secret_store=manager._secret_store)
    assert not restarted.get_glossary_rules()
    assert restarted.get_glossary_rules("zh")[0].target == "艾丽斯"
    assert json.loads(backup.read_text(encoding="utf-8")) == old


def test_conflict_or_invalid_mode_does_not_replace_valid_disk_or_memory(tmp_config_manager):
    manager = tmp_config_manager
    assert manager.add_glossary_term("Alice", "Alice", target_language="en")
    before = manager.glossary_file.read_bytes()
    for extra in [
        {"source": "Alice", "target": "wrong", "target_language": "English"},
        {
            "source": "Other",
            "target": "wrong",
            "target_language": "en",
            "target_match_mode": "bogus",
        },
    ]:
        candidate = manager.get_glossary()
        candidate["terms"].append(extra)
        assert not manager.save_glossary(candidate)
        assert manager.glossary_file.read_bytes() == before
        assert len(manager.get_glossary()["terms"]) == 1


def test_failed_legacy_migration_cannot_be_auto_saved_as_empty(tmp_config_manager, monkeypatch):
    manager = tmp_config_manager
    old = {"terms": [{"source": "Alice", "target": "艾丽斯"}]}
    manager.glossary_file.write_text(json.dumps(old), encoding="utf-8")

    def fail_write(*_args, **_kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr("src.config.config_manager.write_json_atomic", fail_write)
        manager.glossary = manager.load_glossary()
    assert manager.glossary_load_error
    saved = manager.save_config()
    assert not saved.glossary_saved
    assert json.loads(manager.glossary_file.read_text(encoding="utf-8")) == old


def test_runtime_context_uses_language_snapshot_and_ignores_unrelated_rules(tmp_config_manager):
    manager = tmp_config_manager
    assert manager.add_glossary_term("Alice", "艾丽斯", target_language="zh")
    assert manager.add_glossary_term("Alice", "Alice", target_language="en")
    engine = TranslatorEngine(manager)
    first = engine.build_run_context()
    assert "艾丽斯" in first.glossary_prompt
    assert manager.add_glossary_term("Bob", "Bob", target_language="en")
    assert engine.build_run_context().glossary_version == first.glossary_version
    assert manager.save_app_config({"target_language": "英文"})
    second = engine.build_run_context()
    assert "艾丽斯" not in second.glossary_prompt
    assert "艾丽斯" in first.glossary_prompt
    assert second.glossary_version != first.glossary_version


def test_import_header_language_and_region_variants_are_isolated():
    data = normalize_glossary_payload(
        {
            "target_language": "ru",
            "terms": [{"source": "Hero", "target": "Иван"}],
        },
        default_target_language="中文",
    )
    assert data["terms"][0]["target_language"] == "ru"
    assert GlossaryRule("Alice", "A", "en-US").key != GlossaryRule("Alice", "A", "en-GB").key


def test_canonical_source_updates_and_removal_use_the_same_binding_key(tmp_config_manager):
    manager = tmp_config_manager
    assert manager.add_glossary_term("Jose\u0301", "One", target_language="en")
    assert manager.add_glossary_term("José", "Two", target_language="en")
    assert len(manager.get_glossary_rules("en")) == 1
    assert manager.get_glossary_rules("en")[0].target == "Two"
    assert manager.remove_glossary_term("Jose\u0301", target_language="en")
    assert not manager.get_glossary_rules("en")


def test_info_only_quality_review_does_not_highlight_error_rows():
    project = TranslationProject("p", "f", "sha", "txt", "", ["Hero arrived."], ["Ивана"])
    status = Mock()
    window = SimpleNamespace(
        _build_runtime_project=lambda: project,
        config_manager=SimpleNamespace(
            get_app_config=lambda: {"target_language": "ru"},
            get_glossary_rules=lambda _lang: (GlossaryRule("Hero", "Иван", "ru"),),
        ),
        _table_adapter=SimpleNamespace(item_id=lambda _i: "row-0"),
        update_status=status,
    )
    MainWindow.run_quality_check(window)
    assert not window._quality_issue_items
    assert "人工复核 1 行" in status.call_args.args[0]


class Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def editor(terms, selected_language="en"):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.glossary_data = {"terms": copy.deepcopy(terms), "categories": ["通用"]}
    window._default_language = "en"
    window._dirty = False
    window.load_terms = Mock()
    window.source_var, window.target_var, window.edit_category_var = (
        Var("Alice"),
        Var("Changed"),
        Var("通用"),
    )
    window.target_language_var, window.target_mode_var, window.target_variants_var = (
        Var("en"),
        Var("自动"),
        Var(),
    )
    window.term_tree = SimpleNamespace(
        selection=lambda: ["selected"],
        item=lambda _id: {"values": ["Alice", "Alice", "通用", selected_language, "自动"]},
    )
    return window


@pytest.fixture
def language_terms():
    return [
        {"source": "Alice", "target": "艾丽斯", "target_language": "zh"},
        {"source": "Alice", "target": "Alice", "target_language": "en"},
    ]


def test_editor_update_delete_and_conflict_respect_language(language_terms, monkeypatch):
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showinfo", Mock())
    warning = Mock()
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showwarning", warning)
    monkeypatch.setattr("src.ui.glossary_window.messagebox.askyesno", lambda *_: True)
    window = editor(language_terms)
    window.update_term()
    assert [t["target"] for t in window.glossary_data["terms"]] == ["艾丽斯", "Changed"]
    window.target_language_var.set("zh")
    window.update_term()
    assert warning.called
    assert len(window.glossary_data["terms"]) == 2
    window.delete_term()
    assert window.glossary_data["terms"] == [language_terms[0]]


def test_editor_import_preserves_language_and_rejects_duplicate_batch_atomically(
    tmp_path, language_terms, monkeypatch
):
    path = tmp_path / "glossary.json"
    window = editor([language_terms[0]])
    monkeypatch.setattr("src.ui.glossary_window.filedialog.askopenfilename", lambda **_: str(path))
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showinfo", Mock())
    error = Mock()
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showerror", error)
    path.write_text(json.dumps({"terms": language_terms}), encoding="utf-8")
    window.import_terms()
    assert len(window.glossary_data["terms"]) == 2
    before = copy.deepcopy(window.glossary_data)
    path.write_text(json.dumps({"terms": [language_terms[1], language_terms[1]]}), encoding="utf-8")
    window.import_terms()
    assert error.called
    assert window.glossary_data == before
    path.write_text(
        json.dumps(
            {
                "terms": [{"source": "Bob", "target": "Bob", "target_language": "en"}],
                "categories": [None],
            }
        ),
        encoding="utf-8",
    )
    window.import_terms()
    assert window.glossary_data == before
