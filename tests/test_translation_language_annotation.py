"""Language commands must be reversible without writing text or starting repair."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.term_sync_history import TermSyncHistory
from src.application.translation_document import RowSeed, TranslationDocument
from src.application.translation_language_annotation import (
    annotate_language,
    finish_language_annotation,
    invert_language_annotation,
    parse_annotation_range,
    recover_language_annotations,
)
from src.infrastructure.book_runtime_store import RowMetadata
from src.ui.main_window import MainWindow


def _document():
    document = TranslationDocument()
    document.replace(["Alice", "Bob", "Empty"], ["Old", "Other", ""])
    return document


def test_explicit_annotation_range_uses_document_indices():
    assert parse_annotation_range("1-3,8，3", 10) == [0, 1, 2, 7]


@pytest.mark.parametrize("value", ["", "0", "11", "5-2", "1-2-3", "1,,2", "1--3", "text"])
def test_invalid_annotation_range_never_expands_scope(value):
    with pytest.raises(ValueError):
        parse_annotation_range(value, 10)


def _inverse(document, history, *, redo=False):
    entry = history.latest_redoable_annotation() if redo else history.latest_undoable_annotation()
    assert entry is not None
    return invert_language_annotation(
        document, history, entry, kind="metadata_redo" if redo else "metadata_undo"
    )


def test_annotation_undo_redo_can_repeat_and_preserves_text(tmp_path):
    document = _document()
    history = TermSyncHistory(tmp_path)
    original = document.snapshot_targets()[1]
    result = annotate_language(document, history, range(3), "en")
    assert len(result.rows) == 2 and result.skipped == 1
    assert document.row(0).metadata_revision == 1
    for cycle in range(3):
        assert len(_inverse(document, history).rows) == 2
        assert document.row(0).target_language == ""
        assert history.latest_undoable_annotation() is None
        assert len(_inverse(document, history, redo=True).rows) == 2
        assert document.row(0).target_language == "en"
        assert document.row(0).metadata_revision == 3 + cycle * 2
        assert history.latest_redoable_annotation() is None
    assert document.snapshot_targets()[1] == original
    assert not any(document.row(i).manually_edited for i in range(3))


def test_annotation_only_changes_requested_unknown_nonempty_rows(tmp_path):
    document = _document()
    document.annotate_target_language(1, "fr")
    result = annotate_language(document, TermSyncHistory(tmp_path), [0, 1, 2], "en")
    assert len(result.rows) == 1 and result.skipped == 2
    assert [document.row(i).target_language for i in range(3)] == ["en", "fr", ""]


def test_overwrite_undo_restores_exact_language_and_source(tmp_path):
    document = _document()
    document.update_target(0, "Old", target_language="fr", language_source="machine")
    history = TermSyncHistory(tmp_path)
    assert len(annotate_language(document, history, [0], "en", overwrite=True).rows) == 1
    assert len(_inverse(document, history).rows) == 1
    assert document.row(0).target_language == "fr"
    assert document.row(0).language_source == "machine"


@pytest.mark.parametrize("inverse", [False, True])
def test_intent_failure_never_changes_metadata(tmp_path, monkeypatch, inverse):
    document = _document()
    history = TermSyncHistory(tmp_path)
    if inverse:
        annotate_language(document, history, [0], "en")
    before = (document.version, document.row_seed(0))

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(TermSyncHistory, "append", fail)
    with pytest.raises(OSError, match="disk full"):
        _inverse(document, history) if inverse else annotate_language(document, history, [0], "en")
    assert (document.version, document.row_seed(0)) == before


def test_final_receipt_failure_retains_durable_inverse(tmp_path, monkeypatch):
    document = _document()
    history = TermSyncHistory(tmp_path)
    append = TermSyncHistory.append

    def fail_final(self, entry):
        if entry.get("status") == "effects":
            raise OSError("receipt failed")
        append(self, entry)

    monkeypatch.setattr(TermSyncHistory, "append", fail_final)
    result = annotate_language(document, history, [0], "en")
    assert result.journal_error == "receipt failed" and len(result.rows) == 1
    monkeypatch.setattr(TermSyncHistory, "append", append)
    reopened = TermSyncHistory(tmp_path)
    assert len(_inverse(document, reopened).rows) == 1
    assert document.row(0).target_language == ""


@pytest.mark.parametrize("change", ["source", "target", "edit_aba", "language"])
def test_inverse_refuses_later_changes_and_redo_only_restores_successes(tmp_path, change):
    document = _document()
    history = TermSyncHistory(tmp_path)
    annotate_language(document, history, [0, 1], "en")
    if change == "source":
        document.update_source(0, "Changed")
    elif change == "target":
        document.update_target(0, "Changed")
    elif change == "edit_aba":
        document.update_target(0, "Changed", manually_edited=True)
        document.update_target(0, "Old", manually_edited=True)
    else:
        document.annotate_target_language(0, "fr", overwrite=True)
    protected = document.row_seed(0)
    undone = _inverse(document, history)
    assert len(undone.rows) == 1 and undone.conflicts == 1
    assert document.row_seed(0) == protected
    redone = _inverse(document, history, redo=True)
    assert [row.index for row in redone.rows] == [1]
    assert document.row_seed(0) == protected


def test_annotation_receipt_survives_metadata_reload(tmp_path):
    document = _document()
    history = TermSyncHistory(tmp_path)
    annotate_language(document, history, [0], "en")
    seed = document.row_seed(0)
    reopened = TranslationDocument()
    reopened.replace(["Alice"], ["Old"], seeds=[seed])
    assert isinstance(seed, RowSeed)
    assert len(_inverse(reopened, TermSyncHistory(tmp_path)).rows) == 1


def _persisted(document):
    import hashlib

    return {
        index: RowMetadata(
            row_id=row.row_id,
            row_index=index,
            source_sha=hashlib.sha256(row.source.encode()).hexdigest(),
            target_sha=hashlib.sha256(row.target.encode()).hexdigest(),
            language=row.target_language,
            language_source=row.language_source,
            edit_revision=row.edit_revision,
            metadata_revision=row.metadata_revision,
        )
        for index in range(document.row_count)
        for row in [document.row(index)]
    }


@pytest.mark.parametrize("saved", [False, True])
def test_interrupted_inverse_reconciles_only_verified_persisted_effects(tmp_path, saved):
    document = _document()
    history = TermSyncHistory(tmp_path)
    annotation = annotate_language(document, history, [0], "en")
    finish_language_annotation(history, annotation.operation_id)
    prior = document.row_seed(0)
    _inverse(document, history)
    if not saved:
        document.replace(["Alice"], ["Old"], seeds=[prior])
    runtime = SimpleNamespace(rows_for_indices=lambda indices: _persisted(document))
    assert recover_language_annotations(document, TermSyncHistory(tmp_path), runtime) == 1
    reopened = TermSyncHistory(tmp_path)
    if saved:
        assert reopened.latest_redoable_annotation() is not None
        assert len(_inverse(document, reopened, redo=True).rows) == 1
    else:
        assert reopened.latest_redoable_annotation() is None
        assert len(_inverse(document, reopened).rows) == 1


def test_recovery_cannot_treat_missing_metadata_as_unapplied(tmp_path):
    document = _document()
    history = TermSyncHistory(tmp_path)
    result = annotate_language(document, history, [0], "en")
    runtime = SimpleNamespace(rows_for_indices=lambda indices: {})
    assert recover_language_annotations(document, history, runtime) == 0
    assert history.find(result.operation_id)["status"] == "effects"


def test_ui_completion_requires_matching_book_document_and_generation(tmp_path):
    window = _window(tmp_path)
    history = window._term_sync_history()
    result = annotate_language(window._document, history, [0], "en")
    version = window._document.version
    window._pending_metadata_operations = {
        result.operation_id: ("book", window._document, version),
    }
    window._commit_language_annotations(version - 1)
    assert TermSyncHistory(history.directory).find(result.operation_id)["status"] == "effects"
    window._pending_metadata_operations[result.operation_id] = ("other", window._document, version)
    window._commit_language_annotations(version)
    assert TermSyncHistory(history.directory).find(result.operation_id)["status"] == "effects"
    window._pending_metadata_operations[result.operation_id] = ("book", window._document, version)
    window._commit_language_annotations(version)
    assert TermSyncHistory(history.directory).find(result.operation_id)["status"] == "committed"
    assert not window._pending_metadata_operations


def _window(tmp_path):
    window = object.__new__(MainWindow)
    window._document = _document()
    context = SimpleNamespace(
        book_id="book", write_resources=lambda: [tmp_path / "runtime.sqlite3"]
    )
    window._current_book_context = lambda: context
    window._book_glossary_store_for_state = lambda: SimpleNamespace(load=lambda: object())
    window._book_save_coordinator = object()
    window.file_importer = SimpleNamespace(session=SimpleNamespace(session_id="session"))
    window.translation_controller = SimpleNamespace(is_translating=False)
    window.update_status = Mock()
    window._schedule_save_to_target = Mock()
    window._term_sync_history = lambda: TermSyncHistory(tmp_path / "history")
    return window


@pytest.mark.parametrize("busy", ["translation", "plan", "inverse", "save", "readonly"])
def test_ui_language_commands_refuse_busy_or_readonly_books(tmp_path, busy):
    window = _window(tmp_path)
    if busy == "translation":
        window.translation_controller.is_translating = True
    elif busy == "plan":
        window._term_plan_busy = True
    elif busy == "inverse":
        window._pending_term_inverse = object()
    elif busy == "save":
        window._autosave = SimpleNamespace(state="SAVING")
    else:
        window._read_only = True
    before = window._document.version
    window.annotate_translation_language()
    window.undo_language_annotation()
    window.redo_language_annotation()
    assert window._document.version == before
    window._schedule_save_to_target.assert_not_called()


def test_ui_rechecks_document_after_dialogs_and_saves_actual_effects(tmp_path):
    window = _window(tmp_path)
    identity = window._metadata_action_context()
    command = Mock()
    window._document.update_target(0, "Changed")
    window._run_metadata_command(identity, command, "标注")
    command.assert_not_called()
    identity = window._metadata_action_context()
    window._run_metadata_command(
        identity, lambda history: annotate_language(window._document, history, [0], "en"), "标注"
    )
    window._schedule_save_to_target.assert_called_once_with(0)
    assert window._metadata_check_only == (window._document, window._document.version)


def test_ui_automatic_check_after_annotation_is_preview_only(tmp_path):
    window = _window(tmp_path)
    window.feature_availability = SimpleNamespace(allows_translation_repair=True)
    book = SimpleNamespace(consistency=SimpleNamespace(enabled=True), automatic_glossary_scans=())
    window._book_glossary_store_for_state = lambda: SimpleNamespace(load=lambda: book)
    window._metadata_check_only = (window._document, window._document.version)
    window._start_term_consistency_repair = Mock()
    window._auto_term_local_sync()
    window._start_term_consistency_repair.assert_called_once_with(
        auto=True, allow_auto_paid=False, check_only=True
    )
