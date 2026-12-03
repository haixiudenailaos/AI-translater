"""Notices must arrive while HTTP is running, without changing translations."""

import threading

import httpx

from src.api.base_api import BaseAPI
from src.application.translation_events import TranslationEventKind, TranslationProgressEvent
from src.core.concurrent_manager import ConcurrentTranslationManager
from src.core.queue_scheduler import LongContextStartRequest, QueueTaskState
from src.domain.translation_policy import ContextMode, TranslationContextPolicy
from src.ui.task_detail_window import _task_thinking_notice
from src.ui.translation_controller import TranslationController
from src.ui.translation_event_mailbox import TranslationEventMailbox
from tests.test_long_context_queue import (
    FakeConfigManager,
    add_task,
    make_coordinator,
    wait_for_state,
)
from tests.test_thinking_response_evidence import sse


def test_notice_survives_stream_coalescing_without_committing_or_clearing_rows():
    mailbox = TranslationEventMailbox()
    controller = TranslationController.__new__(TranslationController)
    controller._current_run_id = "run"
    controller._retired_run_ids = set()
    controller._results_lock = threading.Lock()
    controller._mailbox = mailbox
    notices = []
    controller.status_updater = notices.append
    controller._dispatch_batch_completed_event = lambda _: (_ for _ in ()).throw(
        AssertionError("notice committed rows")
    )
    mailbox.publish(
        TranslationProgressEvent(
            "run", TranslationEventKind.STREAM, 0, 1, 0, 0, stream_lines=("preview",)
        )
    )
    controller._publish_progress_event(0, {"notice_only": True, "thinking_notice": "slow"}, "run")
    events, streams = mailbox.drain()
    assert len(streams) == 1
    assert events[0].kind is TranslationEventKind.NOTICE
    controller._render_event(events[0])
    assert notices == ["slow"]
    controller._current_run_id = "new"
    controller._render_event(events[0])
    assert notices == ["slow"]


def test_queue_notice_is_visible_in_snapshot_and_task_view_before_http_returns():
    started, release = threading.Event(), threading.Event()

    def handler(request):
        started.set()
        assert release.wait(10)
        return sse([{"choices": [{"delta": {"content": "[LINE_001]ok"}, "finish_reason": "stop"}]}])

    cfg = FakeConfigManager()
    cfg._api_config.update(
        provider="deepseek", model_name="deepseek-v4-pro", base_url="https://api.deepseek.com"
    )
    api = BaseAPI(dict(cfg._api_config, api_key="test", enable_cache=False, api_max_attempts=1))
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    runner = make_coordinator(cfg, api)
    coordinator = next(runner)
    try:
        add_task(coordinator, "notice", ["source"])
        coordinator.submit_command(
            "start_all_long",
            payload=LongContextStartRequest(
                task_ids=("notice",),
                context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
            ),
        )
        assert started.wait(10)
        coordinator._publish_snapshot()
        snapshot = next(t for t in coordinator.get_snapshot().tasks if t.task_id == "notice")
        assert snapshot.state is QueueTaskState.RUNNING
        assert "Pro" in snapshot.thinking_notice
        manager = ConcurrentTranslationManager.__new__(ConcurrentTranslationManager)
        manager._meta_lock = threading.Lock()
        manager._task_meta = {"notice": {}}
        manager._coordinator = coordinator
        view = manager.get_task("notice")
        assert _task_thinking_notice(view) == snapshot.thinking_notice
        release.set()
        task = wait_for_state(coordinator, "notice", {QueueTaskState.COMPLETED})
        assert task.thinking_notice == snapshot.thinking_notice
    finally:
        release.set()
        runner.close()
        api.close()
