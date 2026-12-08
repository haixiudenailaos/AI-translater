from __future__ import annotations

from src.core.queue_scheduler import QueueTaskState, QueueTranslationCoordinator, _TaskSlot


def test_get_all_task_data_does_not_reacquire_coordinator_lock():
    coordinator = QueueTranslationCoordinator.__new__(QueueTranslationCoordinator)
    coordinator._lock = __import__("threading").Lock()
    coordinator._task_order = ["first"]
    coordinator._tasks = {
        "first": _TaskSlot(
            task_id="first",
            file_path="source.txt",
            file_name="source.txt",
            file_type="txt",
            mapping_dir=None,
            source_lines=["source"],
            target_lines=["target"],
            state=QueueTaskState.READY,
        )
    }

    assert coordinator.get_all_task_data() == [
        {
            "task_id": "first",
            "file_path": "source.txt",
            "file_name": "source.txt",
            "file_type": "txt",
            "mapping_dir": None,
            "status": "ready",
            "progress": 0.0,
            "source_lines": ["source"],
            "target_lines": ["target"],
            "error_message": None,
            "failed_indices": [],
            "error_category": None,
            "error_safe_message": None,
            "recommended_action": None,
            "error_retryable": False,
            "correlation_id": None,
            "failed_count": 0,
            "thinking_notice": None,
            "wait_reason": "",
        }
    ]


def test_output_permission_failure_is_terminal_and_explicitly_retryable(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    coordinator = QueueTranslationCoordinator.__new__(QueueTranslationCoordinator)
    slot = _TaskSlot(
        task_id="first",
        file_path=str(tmp_path / "source.txt"),
        file_name="source.txt",
        file_type="txt",
        mapping_dir=None,
        source_lines=["source"],
        target_lines=[""],
    )
    slot.start_requested = True
    coordinator._task_order = ["first"]
    coordinator._tasks = {"first": slot}
    coordinator._policy = SimpleNamespace(max_active_tasks=1)
    acquire = Mock(side_effect=PermissionError("read-only folder"))
    monkeypatch.setattr(coordinator, "_acquire_output_lease", acquire)
    coordinator._activate_pending_tasks_locked()
    assert slot.state == QueueTaskState.ERROR
    assert not slot.start_requested and not slot.wait_reason
    assert "read-only folder" in slot.error_message
    coordinator._activate_pending_tasks_locked()
    acquire.assert_called_once()
    slot.start_requested = True
    coordinator._activate_pending_tasks_locked()
    assert acquire.call_count == 2


def test_queue_reloads_blank_manual_and_completed_rows_after_write_lease(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from src.domain.project import TranslationProject
    from src.infrastructure.project_repository import compute_file_fingerprint

    source = tmp_path / "source.txt"
    source.write_text("one\ntwo\nthree", encoding="utf8")
    source_lines = ["one", "two", "three"]
    fingerprint = compute_file_fingerprint(source)
    stale = TranslationProject(
        "project", str(source), fingerprint, "txt", "", source_lines, ["", "", ""]
    )
    latest = replace(stale, manually_edited_indices={0}, completed_indices={1})
    slot = _TaskSlot(
        task_id="first",
        file_path=str(source),
        file_name=source.name,
        file_type="txt",
        mapping_dir=None,
        source_lines=source_lines,
        target_lines=["", "", ""],
        source_fingerprint=fingerprint,
        project=stale,
    )
    output = tmp_path / "source_译文.txt"
    output.write_text("\n\n", encoding="utf8")
    coordinator = QueueTranslationCoordinator.__new__(QueueTranslationCoordinator)
    coordinator._project_repository = SimpleNamespace(load=lambda _: latest)
    coordinator._file_handler = SimpleNamespace(read_file=lambda path: output.read_text())
    coordinator._reload_waiting_output_locked(slot)
    assert slot.project is latest
    assert coordinator._compute_missing_indices_locked(slot) == [2]
