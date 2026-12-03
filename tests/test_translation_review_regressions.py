"""December 2 audit: termination, stale evidence, cooldown and preset atomicity.

All HTTP is mocked; all secrets and configuration live in temporary storage.
"""

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from src.core.queue_provider import ProviderLimiter, provider_runtime_key_for
from src.core.queue_scheduler import (
    BatchJob,
    LongContextStartRequest,
    QueueTaskState,
    execute_batch_job,
)
from src.core.translation_execution_runtime import TranslationExecutionRuntime
from src.core.translation_result import TranslationStatus
from src.core.translator import TranslatorEngine
from src.domain.errors import TranslationRequestError
from src.domain.translation_policy import ContextMode, TranslationContextPolicy
from src.domain.translation_runtime import ThinkingState
from tests import test_long_context_queue as queue_support
from tests.test_preset_save_tri_state import FakeSecretStore
from tests.test_thinking_response_evidence import OfficialFlashConfigManager, make_api, sse

coordinator_factory = queue_support.coordinator_factory
project_repository = queue_support.project_repository


class MemoryCache:
    def __init__(self):
        self.values = {}
        self.writes = []

    def get(self, text, context):
        return self.values.get(text)

    def set(self, text, result, context):
        self.values[text] = result
        self.writes.append(result)

    def delete(self, text, context):
        self.values.pop(text, None)


def answer_response(content, reason, streaming, *, done=True, reasoning=None):
    if streaming:
        delta = {"content": content}
        if reasoning:
            delta["reasoning_content"] = reasoning
        response = sse([{"choices": [{"delta": delta, "finish_reason": reason}]}])
        if not done:
            return httpx.Response(200, text=response.text.replace("data: [DONE]\n\n", ""))
        return response
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": content, "reasoning_content": reasoning},
                    "finish_reason": reason,
                }
            ],
            "usage": {
                "completion_tokens": 5,
                "completion_tokens_details": {"reasoning_tokens": 1 if reasoning else 0},
            },
        },
    )


@pytest.mark.parametrize(
    "reason", ["aborted", "insufficient_system_resource", "tool_calls", "unknown_end"]
)
@pytest.mark.parametrize("streaming,done", [(True, True), (True, False), (False, True)])
def test_abnormal_finish_preserves_trusted_rows_but_never_caches_tail(reason, streaming, done):
    requests = []

    def handler(request):
        requests.append(request)
        return answer_response(
            "[LINE_001]complete\n[LINE_002]unfinished", reason, streaming, done=done
        )

    api = make_api(handler, enable_stream=streaming)
    cache = MemoryCache()
    api.cache = cache
    engine = TranslatorEngine(OfficialFlashConfigManager())
    engine.api = api
    try:
        for _ in range(2):
            result = engine._translate_batch(["one", "two"], lambda *_: None, 0)
            assert result.status is TranslationStatus.PARTIAL
            assert result.lines == ["complete", ""]
            assert result.failed_indices == [1]
            assert reason in result.error_message
        assert len(requests) == 2  # second invocation cannot replay the partial
        assert cache.writes == []
    finally:
        api.close()


@pytest.mark.parametrize("reason", ["aborted", "insufficient_system_resource"])
def test_abnormal_finish_recovers_only_untrusted_tail(reason):
    requested_rows = []

    def handler(request):
        prompt = json.loads(request.content)["messages"][-1]["content"]
        rows = re.findall(r"\[LINE_\d+\]([^\n]+)", prompt)
        requested_rows.append(rows)
        content = "\n".join(f"[LINE_{i:03d}]T:{text}" for i, text in enumerate(rows, 1))
        return answer_response(content, reason if len(requested_rows) == 1 else "stop", True)

    api = make_api(handler)
    cache = MemoryCache()
    api.cache = cache
    engine = TranslatorEngine(OfficialFlashConfigManager())
    engine.api = api
    completed = []
    try:
        engine.translate_long_context_mode(
            "one\ntwo\nthree",
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        assert completed[0].is_success
        assert completed[0].lines == ["T:one", "T:two", "T:three"]
        assert requested_rows == [["one", "two", "three"], ["three"]]
        assert cache.writes == ["[LINE_001]T:three"]
    finally:
        api.close()


@pytest.mark.parametrize("reason", ["aborted", "insufficient_system_resource"])
def test_queue_abnormal_finish_recovers_sparse_tail_before_success(coordinator_factory, reason):
    requests = []

    def handler(request):
        prompt = json.loads(request.content)["messages"][-1]["content"]
        rows = re.findall(r"\[LINE_\d+\]([^\n]+)", prompt)
        requests.append(rows)
        content = "\n".join(f"[LINE_{i:03d}]T:{text}" for i, text in enumerate(rows, 1))
        return answer_response(content, reason if len(requests) == 1 else "stop", True)

    cfg = queue_support.FakeConfigManager()
    cfg._api_config.update(OfficialFlashConfigManager().get_api_config())
    api = make_api(handler)
    cache = MemoryCache()
    api.cache = cache
    coordinator = coordinator_factory(cfg, api)
    source = [f"row{i}" for i in range(6)]
    targets = ["", "existing1", "", "existing3", "existing4", ""]
    queue_support.add_task(coordinator, "abnormal", source, targets)
    coordinator.submit_command(
        "start_all_long",
        payload=LongContextStartRequest(
            task_ids=("abnormal",),
            context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
        ),
    )
    task = queue_support.wait_for_state(
        coordinator,
        "abnormal",
        {QueueTaskState.COMPLETED, QueueTaskState.PARTIAL, QueueTaskState.ERROR},
    )
    assert task.state is QueueTaskState.COMPLETED
    assert task.completed_lines == 3  # rows missing when this attempt began
    assert not task.failed_indices
    assert requests == [["row0", "row2", "row5"], ["row5"]]
    with coordinator._lock:
        assert coordinator._tasks["abnormal"].target_lines == [
            "T:row0",
            "existing1",
            "T:row2",
            "existing3",
            "existing4",
            "T:row5",
        ]
    assert cache.writes == ["[LINE_001]T:row5"]


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("old_sink_present", [True, False])
def test_late_response_after_cancel_and_restart_cannot_mutate_new_runtime(
    streaming, old_sink_present
):
    entered = threading.Event()
    release = threading.Event()
    old_evidence = []
    notices = []

    def handler(request):
        prompt = json.loads(request.content)["messages"][-1]["content"]
        if prompt == "old":
            entered.set()
            assert release.wait(10), "old response was never released"
            return answer_response("old answer", "stop", streaming, reasoning="private reasoning")
        return answer_response("[LINE_001]new answer", "stop", streaming)

    api = make_api(handler, enable_stream=streaming)
    api.set_translation_observation_sink(old_evidence.append if old_sink_present else None)
    engine = TranslatorEngine(OfficialFlashConfigManager())
    engine.api = api
    runtime = TranslationExecutionRuntime(
        run_id="new", attempt_id="new", notice_callback=notices.append
    )
    context = engine.build_run_context()
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(api.translate_document_stream, "old", None, {})
    try:
        assert entered.wait(10)
        api.cancel_requests()
        api.set_translation_observation_sink(None)
        api.reset_cancel()
        api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
        api.set_translation_observation_sink(
            lambda evidence: runtime.observe(evidence, run_id="new", attempt_id="new")
        )
        new_result = engine._translate_batch(
            ["new"], lambda *_: None, 0, run_context=context, execution_runtime=runtime
        )
        assert new_result.is_success
        before = runtime.snapshot()
        budget = engine.prepare_request_budget(
            ["next"], run_context=context, execution_runtime=runtime
        )
        release.set()
        future.result(timeout=10)
        assert runtime.snapshot() == before
        assert notices == []
        assert (
            engine.prepare_request_budget(["next"], run_context=context, execution_runtime=runtime)
            == budget
        )
        if old_sink_present:
            assert any(e.state is ThinkingState.INEFFECTIVE for e in old_evidence)
    finally:
        release.set()
        pool.shutdown(wait=True)
        api.close()


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("attempts", [1, 3])
def test_429_honors_attempt_limit_delay_and_shared_provider_cooldown(
    monkeypatch, streaming, attempts
):
    requests = []
    waits = []
    hooks = []
    clock = [100.0]

    def handler(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "slow down"})

    api = make_api(handler, enable_stream=streaming, max_attempts=attempts)
    limiter = ProviderLimiter(
        provider_runtime_key_for(api.config), configured_max=4, hard_cap=4, clock=lambda: clock[0]
    )

    def hook(status, retry_after):
        hooks.append((status, retry_after))
        limiter.record_rate_limited(retry_after_seconds=retry_after)
        # A second task on the provider must wait as soon as the response arrives.
        assert not limiter.try_acquire(consumer_id="second-task")

    api.set_on_retryable_response(hook)
    monkeypatch.setattr(api._cancel_event, "wait", waits.append)
    try:
        with pytest.raises(TranslationRequestError) as caught:
            api.translate_document_stream("source", None, {})
        assert len(requests) == attempts
        assert hooks == [(429, 30.0)] * (attempts - 1)
        assert waits == [30.0] * (attempts - 1)
        assert caught.value.status_code == 429
        assert caught.value.retry_after_seconds == 30
        assert limiter.cooldown_remaining() == (30 if attempts > 1 else 0)
        clock[0] += 30
        assert limiter.try_acquire(consumer_id="second-task")
        limiter.release(consumer_id="second-task")
    finally:
        api.close()


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("attempts", [1, 3])
def test_final_429_in_queue_worker_blocks_same_provider_without_fake_retry(
    monkeypatch, streaming, attempts
):
    api = make_api(
        lambda _: httpx.Response(429, headers={"Retry-After": "30"}),
        enable_stream=streaming,
        max_attempts=attempts,
    )
    engine = TranslatorEngine(OfficialFlashConfigManager())
    engine.api = api
    now = [100.0]
    # Time actually moves across retries; prior cooldown expires before the
    # final 429. The worker must establish a new cooldown for that response.
    monkeypatch.setattr(api._cancel_event, "wait", lambda delay: now.__setitem__(0, now[0] + delay))
    limiter = ProviderLimiter(
        provider_runtime_key_for(api.config), configured_max=4, hard_cap=4, clock=lambda: now[0]
    )
    job = BatchJob(
        task_id="first",
        attempt_id="attempt",
        batch_id=0,
        source_indices=(0,),
        source_lines=("source",),
        estimated_input_tokens=100,
        run_context=engine.build_run_context(),
    )
    try:
        outcome = execute_batch_job(job, engine, threading.Event(), limiter)
        assert outcome.rate_limited
        assert outcome.retry_count == attempts - 1
        assert outcome.retry_after_seconds == 30
        assert limiter.metrics()["total_429"] == attempts
        assert limiter.cooldown_remaining() == 30
        assert not limiter.try_acquire(consumer_id="second")
        now[0] += 30
        assert limiter.try_acquire(consumer_id="second")
        limiter.release(consumer_id="second")
    finally:
        api.close()


def test_nonstream_retry_backoff_can_be_cancelled(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "30"})

    api = make_api(handler, enable_stream=False, max_attempts=3)
    monkeypatch.setattr(api._cancel_event, "wait", lambda _: api._cancel_event.set())
    try:
        assert api.translate_document_stream("source", None, {}) is None
        assert len(requests) == 1
    finally:
        api.close()


def test_nonstream_network_failure_obeys_retry_limit_and_notifies_limiter(monkeypatch):
    requests = []
    hooks = []
    waits = []

    def handler(request):
        requests.append(request)
        raise httpx.ConnectError("mock connection failure")

    api = make_api(handler, enable_stream=False, max_attempts=2)
    monkeypatch.setattr(api, "_recreate_client_if_safe", lambda: None)
    monkeypatch.setattr(api._cancel_event, "wait", waits.append)
    api.set_on_retryable_response(lambda status, delay: hooks.append((status, delay)))
    try:
        with pytest.raises(TranslationRequestError):
            api.translate_document_stream("source", None, {})
        assert len(requests) == 2
        assert hooks == [(0, None)]
        assert len(waits) == 1
    finally:
        api.close()


@pytest.mark.parametrize("failure", ["backup", "write"])
@pytest.mark.parametrize("legacy", [True, False])
def test_failed_preset_save_preserves_old_pair_and_removes_unpublished_secret(
    tmp_config_manager, monkeypatch, failure, legacy
):
    from src.config import config_manager as cm_module

    manager = tmp_config_manager
    store = FakeSecretStore()
    manager._secret_store = store
    path = manager.config_dir / "api_presets.json"
    if legacy:
        path.write_text(
            json.dumps({"audit": {"model_name": "old", "base_url": "https://old.invalid"}})
        )
        store.store("preset:audit", "old-key")
    else:
        assert manager.save_api_and_model_preset(
            "audit", "old-key", "old", base_url="https://old.invalid"
        )
        # Force a migration backup on the next overwrite as well.
        disk = json.loads(path.read_text())
        disk["audit"].pop("translation_runtime_migration_version")
        path.write_text(json.dumps(disk))
    original_bytes = path.read_bytes()
    original_secrets = dict(store.stored)

    def fail(*args, **kwargs):
        raise OSError(f"{failure} unavailable")

    monkeypatch.setattr(
        cm_module,
        "create_config_migration_backup" if failure == "backup" else "write_json_atomic",
        fail,
    )
    result = manager.save_api_and_model_preset(
        "audit", "new-key", "new", base_url="https://new.invalid"
    )
    assert not result.config_saved
    assert path.read_bytes() == original_bytes
    assert store.stored == original_secrets
    loaded = manager.load_api_presets()["audit"]
    assert (loaded["model_name"], loaded["base_url"], loaded["api_key"]) == (
        "old",
        "https://old.invalid",
        "old-key",
    )


def test_preset_generation_roundtrip_overwrite_and_delete(tmp_config_manager):
    manager = tmp_config_manager
    store = FakeSecretStore()
    manager._secret_store = store
    assert manager.save_api_and_model_preset("audit", "old-key", "old")
    old_ref = manager.load_api_presets()["audit"]["active_secret_ref"]
    assert manager.save_api_and_model_preset("audit", "new-key", "new")
    loaded = manager.load_api_presets()["audit"]
    assert loaded["active_secret_ref"] != old_ref
    assert old_ref not in store.stored
    assert loaded["api_key"] == "new-key"
    assert manager.delete_api_preset("audit")
    assert store.stored == {}
    assert manager.load_api_presets() == {}


def test_failed_preset_delete_keeps_published_secret(tmp_config_manager, monkeypatch):
    from src.config import config_manager as cm_module

    manager = tmp_config_manager
    store = FakeSecretStore()
    manager._secret_store = store
    assert manager.save_api_and_model_preset("audit", "old-key", "old")
    original = dict(store.stored)

    def fail(*args, **kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(cm_module, "write_json_atomic", fail)
    assert not manager.delete_api_preset("audit")
    assert store.stored == original
    assert manager.load_api_presets()["audit"]["api_key"] == "old-key"
