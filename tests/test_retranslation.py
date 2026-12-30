from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.application.translation_document import TranslationDocument
from src.ui.translation_controller import TranslationController


class _Button:
    def config(self, **_kwargs):
        pass


def _controller() -> TranslationController:
    controller = TranslationController.__new__(TranslationController)
    controller.is_translating = False
    controller.root = object()
    controller.config_manager = SimpleNamespace(is_api_configured=lambda: True)
    controller.open_settings = lambda: None
    controller.get_table_data = lambda: (["one", "", "three"], ["old", "", "manual"])
    controller._confirm_preflight = lambda action: action == "retranslate"
    controller.start_btn = _Button()
    controller.translate_btn = controller.start_btn
    controller.retranslate_btn = _Button()
    controller.continue_btn = _Button()
    controller.stop_btn = _Button()
    controller._continue_missing_indices = []
    controller._continue_start_line = 0
    controller._current_run_id = None
    controller._current_mode = None
    controller.status_updater = lambda _message: None
    controller._new_run_id = lambda mode: setattr(controller, "_current_mode", mode) or "run"
    controller._translate_worker = lambda _content, _run_id: None
    return controller


def test_retranslate_all_maps_every_non_empty_source_without_clearing_old_targets():
    controller = _controller()
    started = []

    class _Thread:
        daemon = False

        def __init__(self, *, target, args):
            started.append((target, args))

        def start(self):
            started.append("started")

    with (
        patch("src.ui.translation_controller.messagebox.askyesno", return_value=True),
        patch("src.ui.translation_controller.threading.Thread", _Thread),
    ):
        controller.retranslate_all()

    assert controller._continue_missing_indices == [0, 2]
    assert started[0][1] == ("one\nthree", "run")
    assert started[1] == "started"
    assert controller._current_mode == "retranslate"


def test_successful_retranslation_can_replace_manually_edited_row():
    controller = TranslationController.__new__(TranslationController)
    controller._document = TranslationDocument()
    controller._document.replace(["source"], ["old"])
    controller._document.update_target(0, "manual", manually_edited=True)
    controller._current_mode = "retranslate"
    controller._current_run_id = None
    controller._new_run_id("retranslate")
    retranslated = []
    controller._on_retranslated = lambda indices: retranslated.append(indices)

    accepted = controller._apply_to_document({0: "new"})

    assert accepted == {0: "new"}
    assert controller._document.target_lines() == ["new"]
    assert controller._document.is_manually_edited(0) is False
    assert retranslated == [{0}]


def test_equal_retranslation_still_clears_manual_marker():
    controller = TranslationController.__new__(TranslationController)
    controller._document = TranslationDocument()
    controller._document.replace(["source"], [""])
    controller._document.update_target(0, "same", manually_edited=True)
    controller._current_mode = "retranslate"
    controller._current_run_id = None
    controller._new_run_id("retranslate")
    retranslated = []
    controller._on_retranslated = lambda indices: retranslated.append(indices)

    accepted = controller._apply_to_document({0: "same"})

    # 相同文本的成功提交仍需更新语言/消费元数据，因此计为已接受的元数据变更；
    # 人工标记清除后重译结果可正常写回。
    assert accepted == {0: "same"}
    assert controller._document.is_manually_edited(0) is False
    assert retranslated == [{0}]


@pytest.mark.parametrize("mode", ["term_recheck", "retranslate", "quality_recheck"])
def test_retranslation_glossary_snapshot_is_built_on_worker_not_at_run_start(mode):
    controller = TranslationController.__new__(TranslationController)
    controller._document = TranslationDocument()
    controller._document.replace(["source"], ["old"])
    controller._current_run_id = None
    controller.config_manager = SimpleNamespace(get_app_config=lambda: {})
    snapshot = SimpleNamespace(
        execution_digest=lambda: "frozen-digest",
        rules=("frozen-rule",),
    )
    runtime = SimpleNamespace(snapshot=Mock(return_value=snapshot))
    controller._create_glossary_runtime = lambda: runtime

    controller._new_run_id(mode)

    runtime.snapshot.assert_not_called()
    assert controller._write_glossary_runtime is runtime

    controller.translator = SimpleNamespace()
    controller._prepare_glossary_runtime()

    runtime.snapshot.assert_called_once_with(controller._result_target_language)
    assert controller._write_glossary_digest == "frozen-digest"
    assert controller._write_initial_rules == ("frozen-rule",)


@pytest.mark.parametrize("replace_session", [False, True])
def test_stop_during_repair_snapshot_never_starts_request(replace_session):
    controller = TranslationController.__new__(TranslationController)
    controller._current_run_id = None
    controller.config_manager = SimpleNamespace(get_app_config=lambda: {})
    controller.translator = SimpleNamespace(translate_fast_mode=Mock())
    controller._publish_terminal_event = Mock()

    def snapshot(_language):
        if replace_session:
            controller._current_run_id = "new"
        else:
            controller._discard_progress_for_run = controller._current_run_id
        return SimpleNamespace(execution_digest=lambda: "old", rules=())

    controller._create_glossary_runtime = lambda: SimpleNamespace(snapshot=snapshot)
    run_id = controller._new_run_id("term_recheck")
    controller._translate_worker("source", run_id)
    controller.translator.translate_fast_mode.assert_not_called()
    if replace_session:
        controller._publish_terminal_event.assert_not_called()
        assert controller._write_glossary_digest == ""
    else:
        controller._publish_terminal_event.assert_called_once()
        result, stopped_run = controller._publish_terminal_event.call_args.args
        assert result.is_cancelled and stopped_run == run_id
