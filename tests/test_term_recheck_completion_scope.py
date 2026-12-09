"""Sparse term repair must never authorize full-book missing translation."""

from unittest.mock import Mock

import pytest

from src.core.translation_result import BatchTranslationResult, TranslationStatus
from src.ui.translation_controller import TranslationController


@pytest.mark.parametrize("status", list(TranslationStatus))
def test_term_recheck_completion_never_starts_missing_translation(status):
    controller = TranslationController.__new__(TranslationController)
    controller._current_mode = "term_recheck"
    controller.is_translating = True
    controller.root = Mock()
    controller.progress_var = Mock()
    controller.progress_var.get.return_value = 50.0
    controller._stop_liveness_ticker = Mock()
    controller._set_control_states = Mock()
    controller._revert_streaming_preview = Mock()
    controller._handle_translation_failed = Mock()
    controller.status_updater = Mock()
    controller.get_table_data = Mock(return_value=(["Alice", "untranslated"], ["艾丽斯", ""]))
    controller._start_missing_translation_check = Mock()
    result = BatchTranslationResult(
        status=status,
        lines=["艾丽斯"],
        failed_indices=[0] if status == TranslationStatus.PARTIAL else [],
    )

    controller._handle_full_translation_complete(result)

    assert not controller.is_translating
    controller.root.after.assert_not_called()
    controller._start_missing_translation_check.assert_not_called()
    if status == TranslationStatus.PARTIAL:
        assert controller.progress_var.set.call_args.args[0] < 100
    elif status == TranslationStatus.SUCCEEDED:
        controller.progress_var.set.assert_called_once_with(100)
