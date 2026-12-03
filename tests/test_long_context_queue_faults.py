"""Queue long-context fault injection through real scheduling and mock HTTP/SSE."""

import json
import threading
from collections import Counter

import httpx
import pytest

from src.core.queue_scheduler import LongContextStartRequest, QueueTaskState
from src.domain.translation_policy import ContextMode, TranslationContextPolicy
from src.utils.file_handler import FileHandler
from tests import test_long_context_queue as queue_support
from tests.test_long_context_queue import FakeConfigManager, add_task, wait_for_state
from tests.test_translation_output_recovery import (
    LimitedAPI,
    _marked_rows,
    make_transport_api,
    sse_response,
)

coordinator_factory = queue_support.coordinator_factory
project_repository = queue_support.project_repository
TERMINAL = {QueueTaskState.COMPLETED, QueueTaskState.PARTIAL, QueueTaskState.ERROR}


def _start_long(coordinator, *task_ids):
    coordinator.submit_command(
        "start_all_long",
        payload=LongContextStartRequest(
            task_ids=task_ids,
            context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
        ),
    )


def _translation(rows):
    return "\n".join(marker + "]T:" + text for marker, text in map(lambda r: r.split("]", 1), rows))


@pytest.mark.parametrize(
    "fault",
    [
        "prefix_length",
        "all_markers_length",
        "sparse_stop",
        "duplicate",
        "missing_end",
        "empty_twice",
    ],
)
def test_queue_1001_rows_recovers_protocol_fault_and_persists_every_row(
    coordinator_factory, project_repository, fault
):
    requests = []
    lock = threading.Lock()

    def handler(request):
        rows = _marked_rows(json.loads(request.content))
        with lock:
            requests.append(rows)
            number = len(requests)
        if fault == "empty_twice" and number <= 2:
            return sse_response("")
        if number != 1:
            return sse_response(_translation(rows))
        if fault == "prefix_length":
            return sse_response(
                _translation(rows[:29]) + "\n[LINE_030]half sentence", reason="length"
            )
        if fault == "all_markers_length":
            return sse_response(
                _translation(rows[:-1]) + "\n[LINE_1001]half sentence", reason="length"
            )
        if fault == "sparse_stop":
            return sse_response(_translation([r for i, r in enumerate(rows) if i % 7 != 3]))
        if fault == "duplicate":
            return sse_response(_translation(rows) + "\n[LINE_018]duplicate")
        if fault == "missing_end":
            return sse_response(
                _translation(rows[:-1]) + "\n[LINE_1001]half sentence", reason=None, done=False
            )
        return sse_response(_translation(rows))

    api = make_transport_api(handler)
    task_id = "queue-fault-" + fault
    source = [f"row{i}:中文English😀" for i in range(1001)]
    coordinator = coordinator_factory(FakeConfigManager(), api)
    assert add_task(coordinator, task_id, source)
    _start_long(coordinator, task_id)
    task = wait_for_state(coordinator, task_id, TERMINAL)
    assert len(requests[0]) == 1001  # Exercise a genuinely oversized parent batch.
    assert task.state == QueueTaskState.COMPLETED
    assert task.completed_lines == 1001
    assert task.failed_indices == ()
    assert task.progress == 100
    expected = ["T:" + text for text in source]
    with coordinator._lock:
        slot = coordinator._tasks[task_id]
        assert slot.target_lines == expected
        assert slot.completed_indices == set(range(1001))
    project = project_repository.find_by_source_path(f"/tmp/{task_id}.txt")
    assert project is not None
    assert project.translated_lines == expected
    assert project.failed_indices == set()
    assert project.model_snapshot.context_mode == "long"
    sent = Counter(row.split("]", 1)[1] for rows in requests for row in rows)
    if fault == "prefix_length":
        assert all(sent[text] == 1 for text in source[:29])
        assert sent[source[29]] == 2
    elif fault in ("all_markers_length", "missing_end"):
        assert all(sent[text] == 1 for text in source[:-1])
        assert sent[source[-1]] == 2
    elif fault == "duplicate":
        assert sent[source[17]] == 2
        assert all(sent[text] == 1 for i, text in enumerate(source) if i != 17)


@pytest.mark.parametrize("status,temporary", [(503, True), (503, False), (401, False)])
def test_queue_recovery_transport_errors_never_report_missing_rows_as_complete(
    coordinator_factory, project_repository, status, temporary
):
    requests, failures = [], []

    def handler(request):
        rows = _marked_rows(json.loads(request.content))
        requests.append(rows)
        if len(rows) == 300:
            return sse_response(
                _translation(rows[:29]) + "\n[LINE_030]half sentence", reason="length"
            )
        if rows[0].endswith("]row29") and (not temporary or not failures):
            failures.append(rows)
            return httpx.Response(status, json={"error": "denied"})
        return sse_response(_translation(rows))

    api = make_transport_api(handler, api_max_attempts=2)
    api._retry_delay = lambda *_: 0
    source = [f"row{i}" for i in range(300)]
    coordinator = coordinator_factory(FakeConfigManager(), api, max_in_flight_requests=1)
    assert add_task(coordinator, "transport-fault", source)
    _start_long(coordinator, "transport-fault")
    task = wait_for_state(coordinator, "transport-fault", TERMINAL)
    with coordinator._lock:
        actual = list(coordinator._tasks["transport-fault"].target_lines)
    if temporary:
        assert len(failures) == 1
        assert task.state == QueueTaskState.COMPLETED
        assert task.failed_indices == ()
        assert task.progress == 100
        assert actual == ["T:" + text for text in source]
    else:
        assert len(failures) == (2 if status == 503 else 1)
        assert task.state == QueueTaskState.PARTIAL
        assert 0 < task.progress < 100
        missing = {i for i, text in enumerate(actual) if not text.strip()}
        assert set(task.failed_indices) == missing
        assert task.completed_lines + len(missing) == 300
        assert actual[:29] == ["T:" + text for text in source[:29]]
        assert all(text == "T:" + source[i] for i, text in enumerate(actual) if i not in missing)
        assert task.error_category == ("model_unavailable" if status == 503 else "authentication")
        project = project_repository.find_by_source_path("/tmp/transport-fault.txt")
        assert project is not None
        assert project.translated_lines == actual
        assert project.failed_indices == missing


def test_queue_permanently_missing_end_signal_keeps_only_tail_unfinished(coordinator_factory):
    requests = []

    def handler(request):
        rows = _marked_rows(json.loads(request.content))
        requests.append(rows)
        return sse_response(_translation(rows), reason=None, done=False)

    api = make_transport_api(handler)
    source = [f"row{i}" for i in range(300)]
    coordinator = coordinator_factory(FakeConfigManager(), api)
    assert add_task(coordinator, "missing-end", source)
    _start_long(coordinator, "missing-end")
    task = wait_for_state(coordinator, "missing-end", TERMINAL)
    assert task.state == QueueTaskState.PARTIAL
    assert task.failed_indices == (299,)
    assert task.completed_lines == 299
    assert task.progress < 100
    assert len(requests) == 3
    assert "finish_reason" in task.error_message and "[DONE]" in task.error_message
    with coordinator._lock:
        assert coordinator._tasks["missing-end"].target_lines == ["T:" + s for s in source[:-1]] + [
            ""
        ]


def test_queue_long_output_cap_is_obeyed_for_every_parent_and_recovery_request(coordinator_factory):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        rows = _marked_rows(payload)
        requests.append(payload)
        if len(requests) == 1:
            return sse_response(_translation(rows[:-1]), reason="stop")
        return sse_response(_translation(rows))

    api = make_transport_api(handler)
    config = FakeConfigManager()
    config._api_config["max_output_tokens"] = 256
    coordinator = coordinator_factory(config, api)
    source = [f"row{i}" for i in range(300)]
    assert add_task(coordinator, "capped", source)
    _start_long(coordinator, "capped")
    task = wait_for_state(coordinator, "capped", TERMINAL)
    assert task.state == QueueTaskState.COMPLETED
    assert task.completed_lines == 300
    assert not task.failed_indices
    assert len(requests) > 2
    assert all(0 < payload["max_tokens"] <= 256 for payload in requests)
    with coordinator._lock:
        assert coordinator._tasks["capped"].target_lines == ["T:" + s for s in source]


def test_queue_three_long_tasks_keep_sparse_existing_rows_and_do_not_block_each_other(
    coordinator_factory, project_repository
):
    bad_row = "task0-row301"
    api = LimitedAPI(limit=64, bad_row=bad_row)
    coordinator = coordinator_factory(FakeConfigManager(), api, max_active_tasks=1)
    sources, targets = {}, {}
    for number in range(3):
        task_id = f"multi{number}"
        source = [f"task{number}-row{i}" if i % 20 else "" for i in range(1001)]
        target = [
            f"existing:{text}" if text and i % 3 == 0 else "" for i, text in enumerate(source)
        ]
        sources[task_id], targets[task_id] = source, target
        assert add_task(coordinator, task_id, source, target)
    _start_long(coordinator, *sources)
    for task_id, source in sources.items():
        task = wait_for_state(coordinator, task_id, TERMINAL)
        expected = [
            old or ("T:" + text if text and text != bad_row else "")
            for text, old in zip(source, targets[task_id], strict=True)
        ]
        expected_failed = {i for i, text in enumerate(source) if text == bad_row}
        assert task.state == (
            QueueTaskState.PARTIAL if expected_failed else QueueTaskState.COMPLETED
        )
        assert set(task.failed_indices) == expected_failed
        assert (task.progress < 100) if expected_failed else (task.progress == 100)
        with coordinator._lock:
            assert coordinator._tasks[task_id].target_lines == expected
        project = project_repository.find_by_source_path(f"/tmp/{task_id}.txt")
        assert project is not None
        assert project.translated_lines == expected
        assert project.failed_indices == expected_failed


@pytest.mark.parametrize("restart_command", ["start", "start_all", "start_all_long"])
def test_queue_partial_restart_retries_only_remaining_rows(
    coordinator_factory, project_repository, monkeypatch, tmp_path, restart_command
):
    requests = []
    recovered = False
    restarted_request = threading.Event()

    def handler(request):
        rows = _marked_rows(json.loads(request.content))
        requests.append(rows)
        if recovered:
            restarted_request.set()
            return sse_response(_translation(rows))
        if len(rows) == 300:
            return sse_response(
                _translation(rows[:29]) + "\n[LINE_030]half sentence", reason="length"
            )
        return httpx.Response(503, json={"error": "temporary"})

    api = make_transport_api(handler)
    close_transport = api.close
    # The test factory injects one API into both attempts; production creates
    # a fresh API per attempt. Keep this mock transport available for restart.
    monkeypatch.setattr(api, "close", lambda: None)
    coordinator = coordinator_factory(FakeConfigManager(), api)
    coordinator._file_handler = FileHandler()
    source = [f"row{i}" for i in range(300)]
    source_path = tmp_path / "restart-partial.txt"
    source_path.write_text("\n".join(source), encoding="utf-8")
    try:
        assert coordinator.add_task(
            "restart-partial", str(source_path), source_path.name, "txt", None, source, [""] * 300
        )
        _start_long(coordinator, "restart-partial")
        first = wait_for_state(coordinator, "restart-partial", TERMINAL)
        assert first.state == QueueTaskState.PARTIAL
        assert first.completed_lines == 29
        before_restart = len(requests)
        recovered = True
        if restart_command == "start_all_long":
            _start_long(coordinator, "restart-partial")
        else:
            coordinator.submit_command(restart_command, "restart-partial")
        assert restarted_request.wait(10)
        final = wait_for_state(coordinator, "restart-partial", TERMINAL)
        assert final.state == QueueTaskState.COMPLETED
        assert final.failed_indices == ()
        resent = [row.split("]", 1)[1] for rows in requests[before_restart:] for row in rows]
        assert set(resent) == set(source[29:])
        assert len(resent) == 271
        with coordinator._lock:
            assert coordinator._tasks["restart-partial"].target_lines == ["T:" + s for s in source]
        # Closing must flush the second attempt too; this is not a debounce race.
        coordinator.close()
        project = project_repository.find_by_source_path(str(source_path))
        assert project is not None
        assert project.translated_lines == ["T:" + s for s in source], (
            "Queue completed 300 rows, but the saved project contains only "
            f"{sum(bool(line.strip()) for line in project.translated_lines)} translated rows"
        )
        assert project.failed_indices == set()
        assert project.completed_indices == set(range(300))
        assert project.model_snapshot.context_mode == "long"
        assert (tmp_path / "restart-partial_译文.txt").read_text(encoding="utf-8").splitlines() == [
            "T:" + s for s in source
        ]
    finally:
        close_transport()


def test_completed_queue_task_manual_edit_is_saved_after_terminal(
    coordinator_factory, project_repository, tmp_path, monkeypatch
):
    """A completed task still owns persistence for edits in its details page."""
    api = make_transport_api(
        lambda request: sse_response(_translation(_marked_rows(json.loads(request.content))))
    )
    coordinator = coordinator_factory(FakeConfigManager(), api)
    coordinator._file_handler = FileHandler()
    source = [f"row{i}" for i in range(300)]
    source_path = tmp_path / "edit-completed.txt"
    source_path.write_text("\n".join(source), encoding="utf-8")
    assert coordinator.add_task(
        "edit-completed", str(source_path), source_path.name, "txt", None, source, [""] * 300
    )
    _start_long(coordinator, "edit-completed")
    assert wait_for_state(coordinator, "edit-completed", TERMINAL).state == QueueTaskState.COMPLETED
    assert coordinator.update_task_line("edit-completed", 150, "手工修改的译文")
    assert coordinator.save_task_now("edit-completed")
    # Removing a terminal task must perform its final save, close the writer,
    # and retain long-context metadata as well as the edited text.
    with coordinator._lock:
        checkpoint = coordinator._tasks["edit-completed"].checkpoint
    assert checkpoint is not None
    close_checkpoint = checkpoint.close
    closed = threading.Event()

    def close_and_signal(*args, **kwargs):
        close_checkpoint(*args, **kwargs)
        closed.set()

    monkeypatch.setattr(checkpoint, "close", close_and_signal)
    assert coordinator.remove_task("edit-completed")
    assert closed.wait(10)
    coordinator.close()
    expected = ["T:" + s for s in source]
    expected[150] = "手工修改的译文"
    project = project_repository.find_by_source_path(str(source_path))
    assert project is not None
    assert project.translated_lines == expected
    assert project.manually_edited_indices == {150}
    assert project.failed_indices == set()
    assert project.model_snapshot.context_mode == "long"
    assert project.model_snapshot.context_window_tokens == 131072
    assert (tmp_path / "edit-completed_译文.txt").read_text(
        encoding="utf-8"
    ).splitlines() == expected


def test_queue_save_failure_can_restart_without_retranslating_complete_rows(
    coordinator_factory, project_repository, monkeypatch, tmp_path
):
    """A failed final save must remain ERROR, then recover without paid requests."""
    from src.core import queue_checkpoint

    monkeypatch.setattr(queue_checkpoint, "_MAX_SAVE_RETRIES", 1)
    requests = []

    def handler(request):
        rows = _marked_rows(json.loads(request.content))
        requests.append(rows)
        return sse_response(_translation(rows))

    api = make_transport_api(handler)
    coordinator = coordinator_factory(FakeConfigManager(), api)
    source = [f"row{i}" for i in range(300)]
    source_path = tmp_path / "save-failed.txt"
    source_path.write_text("\n".join(source), encoding="utf-8")
    file_handler = FileHandler()
    save_available = False

    def write_file(path, content):
        if not save_available:
            raise OSError("disk unavailable")
        return file_handler.write_file(path, content)

    monkeypatch.setattr(coordinator._file_handler, "write_file", write_file)
    assert coordinator.add_task(
        "save-failed", str(source_path), source_path.name, "txt", None, source, [""] * 300
    )
    _start_long(coordinator, "save-failed")
    first = wait_for_state(coordinator, "save-failed", TERMINAL)
    assert first.state == QueueTaskState.ERROR
    assert "保存失败" in first.error_message
    assert first.checkpoint_dirty
    assert "disk unavailable" in first.checkpoint_error
    assert len(requests) == 1

    save_available = True
    _start_long(coordinator, "save-failed")
    # Only accept COMPLETED, so the previous attempt's ERROR snapshot cannot
    # satisfy this wait. No further HTTP request is needed for complete rows.
    wait_for_state(coordinator, "save-failed", {QueueTaskState.COMPLETED})
    coordinator.close()
    assert len(requests) == 1
    expected = ["T:" + s for s in source]
    project = project_repository.find_by_source_path(str(source_path))
    assert project is not None
    assert project.translated_lines == expected
    assert project.completed_indices == set(range(300))
    assert project.failed_indices == set()
    assert (tmp_path / "save-failed_译文.txt").read_text(encoding="utf-8").splitlines() == expected
