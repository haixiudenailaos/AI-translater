"""End-to-end regression cases for output limits, recovery and validated cache."""

import json
import re
import threading
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from src.api.base_api import BaseAPI
from src.application.batch_planner import plan_batches
from src.application.context_budget import resolve_long_budget, resolve_model_max_output_tokens
from src.application.error_handling import RetryPolicy
from src.core.queue_scheduler import LongContextStartRequest, QueueTaskState
from src.core.translation_result import BatchTranslationResult, TranslationStatus
from src.domain.translation_policy import ContextMode, TranslationContextPolicy
from src.ui.translation_controller import TranslationController
from tests import test_long_context_queue as queue_support
from tests.test_long_context_queue import (
    FakeConfigManager,
    add_task,
    wait_for_state,
)
from tests.test_long_context_translation import RecordingAPI, make_engine, run_translation

coordinator_factory = queue_support.coordinator_factory
project_repository = queue_support.project_repository


class LimitedAPI(RecordingAPI):
    def __init__(self, limit=30, bad_row=None):
        super().__init__()
        self.limit = limit
        self.bad_row = bad_row
        self.local = threading.local()
        self.sent = Counter()
        self.lock = threading.Lock()

    def last_finish_reason(self):
        return getattr(self.local, "reason", None)

    def close(self):
        pass

    def translate_stream(self, prompt, callback, system_prompt=None):
        rows = [
            (m.group(1), m.group(2))
            for line in prompt.splitlines()
            if (m := re.match(r"(\[LINE_\d+\])(.*)", line))
        ]
        with self.lock:
            self.requests.append(prompt)
            self.sent.update(text for _, text in rows)
        truncated = len(rows) > self.limit
        self.local.reason = "length" if truncated else "stop"
        output = [
            f"{marker}T:{text}" for marker, text in rows[: self.limit] if text != self.bad_row
        ]
        if truncated and output:
            output[-1] = output[-1].split("]")[0] + "]half sentence"
        response = "\n".join(output)
        if callback:
            callback(response)
        return response


@pytest.mark.parametrize("cap", [256, 4096, 8192])
def test_output_limit_is_an_independent_constraint(cap):
    budget = resolve_long_budget(
        requested_context_tokens=1_048_576,
        model_context_tokens=1_048_576,
        model_max_output_tokens=cap,
    )
    rows = ["x" * 400] * 300
    plans = plan_batches(rows, range(len(rows)), budget=budget)
    assert all(plan.output_budget_tokens <= cap for plan in plans)
    assert all(
        plan.estimated_input_tokens + plan.output_budget_tokens <= budget.batch_budget_tokens
        for plan in plans
    )
    assert [i for plan in plans for i in plan.source_indices] == list(range(len(rows)))


def test_small_cap_does_not_reject_short_text_due_to_reserve_floor():
    budget = resolve_long_budget(
        requested_context_tokens=32768, model_context_tokens=32768, model_max_output_tokens=256
    )
    assert len(plan_batches(["hello"], [0], budget=budget)) == 1


def test_engine_recovers_300_rows_and_retries_truncated_nonempty_tail():
    api = LimitedAPI()
    result, _, _ = run_translation(make_engine(api), "\n".join(f"row{i}" for i in range(300)))
    assert result.is_success
    assert result.lines == [f"T:row{i}" for i in range(300)]
    assert not result.output_truncated
    assert all(api.sent[f"row{i}"] == 1 for i in range(29))
    assert api.sent["row29"] > 1  # nonempty but untrusted tail was recovered


def test_permanently_empty_row_does_not_block_other_rows():
    api = LimitedAPI(limit=5, bad_row="row0")
    result, _, _ = run_translation(make_engine(api), "\n".join(f"row{i}" for i in range(100)))
    assert result.status == TranslationStatus.PARTIAL
    assert result.recovery_exhausted
    assert result.failed_indices == [0]
    assert result.lines[1:] == [f"T:row{i}" for i in range(1, 100)]
    assert len(api.requests) < 400


def test_queue_recovers_before_terminal_and_clears_failed_state(coordinator_factory):
    api = LimitedAPI()
    coordinator = coordinator_factory(FakeConfigManager(), api)
    source = [f"row{i}" for i in range(300)]
    add_task(coordinator, "recovery", source)
    coordinator.submit_command(
        "start_all_long",
        payload=LongContextStartRequest(
            task_ids=("recovery",),
            context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
        ),
    )
    task = wait_for_state(
        coordinator, "recovery", {QueueTaskState.COMPLETED, QueueTaskState.PARTIAL}
    )
    assert task.state == QueueTaskState.COMPLETED
    assert not task.failed_indices
    assert task.completed_lines == 300
    assert task.progress == 100
    with coordinator._lock:
        slot = coordinator._tasks["recovery"]
        assert slot.target_lines == [f"T:{s}" for s in source]
        assert slot.completed_indices == set(range(300))


def test_queue_permanent_failure_is_bounded_and_preserves_other_rows(coordinator_factory):
    api = LimitedAPI(limit=5, bad_row="row0")
    coordinator = coordinator_factory(FakeConfigManager(), api)
    add_task(coordinator, "permanent", [f"row{i}" for i in range(100)])
    coordinator.submit_command(
        "start_all_long",
        payload=LongContextStartRequest(
            task_ids=("permanent",),
            context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
        ),
    )
    task = wait_for_state(
        coordinator, "permanent", {QueueTaskState.COMPLETED, QueueTaskState.PARTIAL}
    )
    assert task.state == QueueTaskState.PARTIAL
    assert task.failed_indices == (0,)
    assert task.completed_lines == 99
    assert len(api.requests) < 400


def make_transport_api(handler, **overrides):
    config = dict(
        provider="openai_compatible",
        model_name="test-model",
        base_url="https://example.com/v1",
        api_key="test",
        enable_cache=True,
        enable_stream=True,
        api_max_attempts=1,
    )
    config.update(overrides)
    api = BaseAPI(config)
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    return api


def sse_response(text, reason="stop", usage=None, usage_only=False, done=True):
    payloads = [
        {"choices": [{"delta": {"content": text}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": reason}]},
    ]
    if usage is not None:
        if usage_only:
            payloads.append({"choices": [], "usage": usage})
        else:
            payloads[-1]["usage"] = usage
    body = "".join(f"data: {json.dumps(p)}\n\n" for p in payloads)
    if done:
        body += "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize("usage_only", [True, False])
def test_real_http_output_limit_usage_and_validation_gated_cache(usage_only):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return sse_response(
            "[LINE_001]translated",
            usage={"prompt_tokens": 80, "completion_tokens": 256},
            usage_only=usage_only,
        )

    api = make_transport_api(handler, stream_include_usage=True)
    try:
        engine = make_engine(api)
        context = replace(engine.build_run_context(), max_output_tokens=256)
        result = engine._translate_batch(["hello"], lambda *_: None, 0, run_context=context)
        assert result.is_success  # exactly using the limit does not imply truncation
        assert requests[0]["max_tokens"] == 256
        assert requests[0]["stream_options"] == {"include_usage": True}
        assert api.last_request_metadata()["usage"]["completion_tokens"] == 256
        result = engine._translate_batch(["hello"], lambda *_: None, 0, run_context=context)
        assert result.is_success
        assert len(requests) == 1
        assert api.last_request_metadata()["from_cache"]
        assert api.last_request_metadata()["usage"] is None
    finally:
        api.close()


def test_partial_is_not_cached_and_nonempty_tail_is_failed():
    requests = []

    def handler(request):
        requests.append(request)
        return sse_response("[LINE_001]full\n[LINE_002]half", reason="length")

    api = make_transport_api(handler)
    try:
        engine = make_engine(api)
        for _ in range(2):
            result = engine._translate_batch(["a", "b", "c"], lambda *_: None, 0)
            assert result.failed_indices == [1, 2]
            assert result.lines == ["full", "", ""]
        assert len(requests) == 2
    finally:
        api.close()


def test_out_of_order_truncated_tail_is_retried_at_its_actual_index():
    api = make_transport_api(
        lambda _: sse_response("[LINE_003]full third\n[LINE_001]half first", reason="length")
    )
    try:
        result = make_engine(api)._translate_batch(["a", "b", "c"], lambda *_: None, 0)
        assert result.lines == ["", "", "full third"]
        assert result.failed_indices == [0, 1]
    finally:
        api.close()


def test_invalid_markers_do_not_promote_unmarked_explanations_to_success():
    api = make_transport_api(lambda _: sse_response("[LINE_999]wrong row\nexplanation"))
    try:
        result = make_engine(api)._translate_batch(["a"], lambda *_: None, 0)
        assert result.failed_indices == [0]
        assert api.cache.get_stats()["items"] == 0
    finally:
        api.close()


def test_nonstream_auth_failure_does_not_split_into_content_retries():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(401, json={"error": "invalid key"})

    api = make_transport_api(handler, enable_stream=False)
    try:
        completed = []
        make_engine(api).translate_long_context_mode(
            "\n".join(f"row{i}" for i in range(100)),
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        result = completed[0]
        assert result.is_failed
        assert len(requests) == 1
        assert api.cache.get_stats()["items"] == 0
    finally:
        api.close()


@pytest.mark.parametrize("streaming", [True, False])
def test_provider_content_refusal_does_not_split_into_content_retries(streaming):
    requests = []

    def handler(request):
        requests.append(request)
        if streaming:
            return sse_response("", reason="content_filter")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": None}, "finish_reason": "content_filter"}]},
        )

    api = make_transport_api(handler, enable_stream=streaming)
    try:
        completed = []
        make_engine(api).translate_long_context_mode(
            "\n".join(f"row{i}" for i in range(100)),
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        assert completed[0].is_failed
        assert "content_filter" in completed[0].error_message
        assert len(requests) == 1
        assert api.cache.get_stats()["items"] == 0
    finally:
        api.close()


def test_cache_metadata_does_not_inherit_previous_length():
    api = make_transport_api(lambda _: sse_response("[LINE_001]full"))
    try:
        engine = make_engine(api)
        assert engine._translate_batch(["a"], lambda *_: None, 0).is_success
        api._request_local.last_finish_reason = "length"
        api._request_local.metadata = {"usage": {"completion_tokens": 99}}
        assert engine._translate_batch(["a"], lambda *_: None, 0).is_success
        assert api.last_finish_reason() == "stop"
        assert api.last_request_metadata()["usage"] is None
    finally:
        api.close()


def test_unterminated_stream_does_not_commit_partial_tail():
    api = make_transport_api(lambda _: sse_response("[LINE_001]half", reason=None, done=False))
    try:
        result = make_engine(api)._translate_batch(["hello"], lambda *_: None, 0)
        assert result.failed_indices == [0]
        assert result.lines == [""]
        assert api.cache.get_stats()["items"] == 0
    finally:
        api.close()


def test_nonstream_output_limit_and_finish_reason():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "[LINE_001]ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            },
        )

    api = make_transport_api(
        handler, enable_stream=False, output_token_parameter="max_completion_tokens"
    )
    try:
        engine = make_engine(api)
        context = replace(engine.build_run_context(), max_output_tokens=256)
        assert engine._translate_batch(["a"], lambda *_: None, 0, run_context=context).is_success
        assert requests[0]["max_completion_tokens"] == 256
        assert "max_tokens" not in requests[0]
        assert api.last_finish_reason() == "stop"
        assert api.last_request_metadata()["usage"]["completion_tokens"] == 4
    finally:
        api.close()


def test_output_cap_roundtrips_and_does_not_follow_model_switch(tmp_config_manager):
    manager = tmp_config_manager
    assert manager.save_api_and_model_preset("output", "test", "test-model", max_output_tokens=256)
    assert manager.load_api_presets()["output"]["max_output_tokens"] == 256
    assert manager.save_api_config(
        dict(
            provider="openai_compatible",
            model_name="test-model",
            base_url="https://example.com/v1",
            api_key="test",
            max_output_tokens=256,
        )
    )
    assert manager.load_api_config(load_secret=False)["max_output_tokens"] == 256
    assert manager.save_api_config(
        dict(
            provider="openai_compatible",
            model_name="other-model",
            base_url="https://example.com/v1",
            api_key="test",
        )
    )
    assert manager.get_api_config()["max_output_tokens"] is None


@pytest.mark.parametrize("value", [True, 0, -1, 1.5, "1.5"])
def test_invalid_output_cap_is_rejected(tmp_config_manager, value):
    manager = tmp_config_manager
    assert not manager.save_api_config(
        dict(
            provider="openai_compatible",
            model_name="m",
            base_url="https://example.com/v1",
            api_key="test",
            max_output_tokens=value,
        )
    )


def test_invalid_preset_output_cap_does_not_write_configuration(tmp_config_manager):
    manager = tmp_config_manager
    assert not manager.save_api_and_model_preset("invalid", "test", "model", max_output_tokens=1.5)
    assert "invalid" not in manager.load_api_presets()


@pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash"])
def test_capability_fallback_is_scoped_to_official_endpoint_and_model(model):
    config = dict(provider="deepseek", model_name=model, base_url="https://api.deepseek.com/v1")
    assert resolve_model_max_output_tokens(config) == 393216  # 384 * 1024, not a default
    assert (
        resolve_model_max_output_tokens({**config, "base_url": "https://proxy.example.com/v1"})
        is None
    )
    assert resolve_model_max_output_tokens({**config, "model_name": "unknown"}) is None
    assert resolve_model_max_output_tokens({**config, "provider": "openai_compatible"}) is None


@pytest.mark.parametrize("configured, expected", [(8192, 8192), (393216, 393216), (524288, 393216)])
def test_official_output_cap_honors_smaller_config_and_clamps_larger_config(configured, expected):
    config = dict(
        provider="deepseek",
        model_name="deepseek-flash",
        base_url="https://api.deepseek.com/v1",
        max_output_tokens=configured,
    )
    assert resolve_model_max_output_tokens(config) == expected


def test_default_provider_has_unknown_output_cap_and_omits_output_limit(tmp_config_manager):
    config = tmp_config_manager.default_api_config
    assert config["provider"] == "siliconflow"
    assert config["base_url"] == "https://api.siliconflow.cn/v1"
    assert resolve_model_max_output_tokens(config) is None
    assert resolve_model_max_output_tokens({**config, "max_output_tokens": 8192}) == 8192
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return sse_response("[LINE_001]complete")

    api = make_transport_api(handler, **config)
    try:
        engine = make_engine(api)
        context = engine.build_run_context()
        assert context.max_output_tokens is None
        assert engine._translate_batch(
            ["hello"], lambda *_: None, 0, run_context=context
        ).is_success
        assert "max_tokens" not in requests[0]
        assert "max_completion_tokens" not in requests[0]
        assert "stream_options" not in requests[0]
    finally:
        api.close()


def test_proxy_without_either_end_signal_stops_with_explicit_partial_error():
    requests = []

    def handler(request):
        requests.append(request)
        content = json.loads(request.content)["messages"][-1]["content"]
        response = "\n".join(line.split("]")[0] + "]translated" for line in content.splitlines())
        return sse_response(response, reason=None, done=False)

    api = make_transport_api(handler)
    try:
        completed = []
        make_engine(api).translate_long_context_mode(
            "first\nsecond\nthird",
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        result = completed[0]
        assert result.status == TranslationStatus.PARTIAL
        assert result.lines == ["translated", "translated", ""]
        assert result.failed_indices == [2]
        assert result.recovery_exhausted
        assert "finish_reason" in result.error_message and "[DONE]" in result.error_message
        assert len(requests) == 3  # initial request + two single-row recovery attempts
        assert api.cache.get_stats()["items"] == 0
    finally:
        api.close()


@pytest.mark.parametrize("reason, done", [("stop", False), (None, True)])
def test_proxy_with_either_end_signal_accepts_complete_rows(reason, done):
    api = make_transport_api(lambda _: sse_response("[LINE_001]complete", reason=reason, done=done))
    try:
        result = make_engine(api)._translate_batch(["hello"], lambda *_: None, 0)
        assert result.is_success
        assert result.lines == ["complete"]
        assert api.last_request_metadata()["stream_complete"]
    finally:
        api.close()


def test_cancel_during_recovery_keeps_trusted_results_and_stops_requests():
    api = LimitedAPI()
    engine = make_engine(api)
    original_stream = api.translate_stream

    def stop_after_response(prompt, callback, system_prompt=None):
        result = original_stream(prompt, callback, system_prompt)
        engine.is_stopped = True
        return result

    api.translate_stream = stop_after_response
    result, _, _ = run_translation(engine, "\n".join(f"row{i}" for i in range(300)))
    assert result.is_cancelled
    assert len(api.requests) == 1
    assert result.lines[:29] == [f"T:row{i}" for i in range(29)]
    assert result.lines[29] == ""


def test_queue_actual_http_receives_planned_output_limit(coordinator_factory):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        response = "\n".join(
            line.split("]")[0] + "]translated"
            for line in payload["messages"][-1]["content"].splitlines()
        )
        return sse_response(response)

    api = make_transport_api(handler)
    manager = FakeConfigManager()
    manager._api_config["max_output_tokens"] = 256
    coordinator = coordinator_factory(manager, api)
    add_task(coordinator, "http-cap", [f"row{i}" for i in range(100)])
    coordinator.submit_command(
        "start_all_long",
        payload=LongContextStartRequest(
            task_ids=("http-cap",),
            context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
        ),
    )
    task = wait_for_state(
        coordinator, "http-cap", {QueueTaskState.COMPLETED, QueueTaskState.PARTIAL}
    )
    assert task.state == QueueTaskState.COMPLETED
    assert len(requests) > 1
    assert all(0 < payload["max_tokens"] <= 256 for payload in requests)


def test_old_unvalidated_partial_cache_is_ignored():
    requests = []

    def handler(request):
        requests.append(request)
        return sse_response("[LINE_001]complete")

    api = make_transport_api(handler)
    engine = make_engine(api)
    context = engine.build_run_context()
    old_context = {
        "provider": context.provider,
        "target_language": context.target_language,
        "model_name": context.model_name,
        "temperature": context.temperature,
        "prompt_version": context.prompt_version,
        "prompt_schema_version": context.prompt_schema_version,
        "glossary_version": context.glossary_version,
        "normalization_version": "line-marker-v2",
    }
    try:
        api.cache.set("[LINE_001]hello", "[LINE_001]half", old_context)
        result = engine._translate_batch(["hello"], lambda *_: None, 0, run_context=context)
        assert result.lines == ["complete"]
        assert len(requests) == 1
    finally:
        api.close()


def test_main_fallback_submits_all_missing_rows_and_preserves_long_policy(monkeypatch):
    from unittest.mock import MagicMock

    from src.ui.translation_controller import TranslationController

    controller = TranslationController.__new__(TranslationController)
    controller.is_translating = False
    controller._missing_check_rounds = 0
    controller.get_table_data = lambda: ([f"row{i}" for i in range(100)], [""] * 100)
    controller.status_updater = lambda *_: None
    controller._set_control_states = lambda *_: None
    controller._new_run_id = lambda *_: "test"
    controller._start_liveness_ticker = lambda *_: None
    controller._missing_context_policy = TranslationContextPolicy(ContextMode.LONG, 131072)
    controller.translator = MagicMock()
    controller._publish_progress_event = lambda *_: None
    controller._publish_terminal_event = lambda *_: None

    class ImmediateThread:
        def __init__(self, target, args):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr("src.ui.translation_controller.threading.Thread", ImmediateThread)
    controller._start_missing_translation_check()
    call = controller.translator.translate_long_context_mode.call_args
    assert len(call.args[0].splitlines()) == 100
    assert call.kwargs["wallet"] == controller._missing_context_policy
    assert controller._missing_check_rounds == 0


def test_settings_output_cap_validation_without_real_tk():
    from types import SimpleNamespace

    from src.ui.settings_window import SettingsWindow

    window = SettingsWindow.__new__(SettingsWindow)

    def variable(value):
        return SimpleNamespace(get=lambda: value)

    window.model_var = variable("test-model")
    window.display_to_model_map = {}
    window.provider_var = variable("siliconflow")
    window.base_url_var = variable("https://example.com/v1")
    window.api_key_var = variable("test")
    window.temperature_var = variable(0.3)
    window.model_max_output_var = variable("256")
    assert window._current_api_form_config()["max_output_tokens"] == 256
    window.model_max_output_var = variable("")
    assert window._current_api_form_config()["max_output_tokens"] is None
    window.model_max_output_var = variable("1.5")
    with pytest.raises(ValueError, match="正整数"):
        window._current_api_form_config()


def _marked_rows(payload):
    return [
        line
        for line in payload["messages"][-1]["content"].splitlines()
        if line.startswith("[LINE_")
    ]


def test_sparse_stop_missing_rows_are_recovered_without_length_signal():
    """``stop`` 但稀疏漏行也必须补译，不能只依赖 finish_reason=length。"""
    requests = []
    lock = threading.Lock()

    def handler(request):
        lines = _marked_rows(json.loads(request.content))
        with lock:
            requests.append(lines)
            first = len(requests) == 1
        if first:
            lines = [line for position, line in enumerate(lines) if position % 3 != 2]
        return sse_response("\n".join(line.split("]")[0] + "]translated" for line in lines))

    api = make_transport_api(handler)
    try:
        completed = []
        make_engine(api).translate_long_context_mode(
            "\n".join(f"row{i}" for i in range(60)),
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        result = completed[0]
        assert result.is_success
        assert result.lines == ["translated"] * 60
        assert len(requests) > 1
        assert api.cache.get_stats()["items"] >= 1
    finally:
        api.close()


def test_truncated_tail_with_all_markers_present_is_retried():
    """全部行号都有内容且 length：最后半句仍不可信，只补译该行。"""
    requests = []
    lock = threading.Lock()

    def handler(request):
        lines = _marked_rows(json.loads(request.content))
        with lock:
            requests.append(lines)
            first = len(requests) == 1
        output = []
        for position, line in enumerate(lines):
            marker, _, text = line.partition("]")
            if first and position == len(lines) - 1:
                output.append(f"{marker}]half sentence")
            else:
                output.append(f"{marker}]T{text}")
        return sse_response("\n".join(output), reason="length" if first else "stop")

    api = make_transport_api(handler)
    try:
        completed = []
        make_engine(api).translate_long_context_mode(
            "a\nb\nc\nd\ne",
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        result = completed[0]
        assert result.is_success
        assert result.lines == ["Ta", "Tb", "Tc", "Td", "Te"]
        assert len(requests) == 2
        assert requests[1] == ["[LINE_001]e"]
    finally:
        api.close()


def test_duplicate_marker_response_is_not_cached_and_only_that_row_is_retried():
    """重复标记：该行失败重译，整批响应不写入成功缓存，其他可信行保留。"""
    requests = []
    lock = threading.Lock()

    def handler(request):
        lines = _marked_rows(json.loads(request.content))
        with lock:
            requests.append(lines)
            first = len(requests) == 1
        output = []
        for line in lines:
            marker, _, text = line.partition("]")
            output.append(f"{marker}]T{text}")
            if first and marker == "[LINE_002":
                output.append(f"{marker}]duplicate")
        return sse_response("\n".join(output))

    api = make_transport_api(handler)
    try:
        completed = []
        make_engine(api).translate_long_context_mode(
            "a\nb\nc",
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        result = completed[0]
        assert result.is_success
        assert result.lines == ["Ta", "Tb", "Tc"]
        assert len(requests) == 2
        assert requests[1] == ["[LINE_001]b"]
        # Only the recovered single-row request may be cached; the response
        # containing an unresolved duplicate marker must not be.
        assert api.cache.get_stats()["items"] == 1
    finally:
        api.close()


def test_engine_long_run_sends_planned_output_limit_end_to_end():
    """主界面引擎完整路径：每批真实 HTTP 请求携带不超过能力的输出额度。"""
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return sse_response("\n".join(line.split("]")[0] + "]T" for line in _marked_rows(payload)))

    api = make_transport_api(handler)
    engine = make_engine(api)
    engine.config_manager._api_config["max_output_tokens"] = 256
    try:
        completed = []
        engine.translate_long_context_mode(
            "\n".join(f"row{i}" for i in range(20)),
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        assert completed[0].is_success
        assert requests
        assert all(0 < payload["max_tokens"] <= 256 for payload in requests)
    finally:
        api.close()


def test_deepseek_endpoint_enables_usage_stream_option_by_default():
    """只有已核实的官方端点默认请求 usage；其他端点默认不发送可选参数。"""
    official_requests = []

    def official_handler(request):
        official_requests.append(json.loads(request.content))
        return sse_response("[LINE_001]ok")

    api = make_transport_api(
        official_handler,
        provider="deepseek",
        model_name="deepseek-flash",
        base_url="https://api.deepseek.com/v1",
    )
    try:
        assert make_engine(api)._translate_batch(["hello"], lambda *_: None, 0).is_success
        assert official_requests[0]["stream_options"] == {"include_usage": True}
    finally:
        api.close()

    proxy_requests = []

    def proxy_handler(request):
        proxy_requests.append(json.loads(request.content))
        return sse_response("[LINE_001]ok")

    api = make_transport_api(proxy_handler)
    try:
        assert make_engine(api)._translate_batch(["hello"], lambda *_: None, 0).is_success
        assert "stream_options" not in proxy_requests[0]
    finally:
        api.close()


def test_missing_usage_is_tolerated_and_stream_still_completes():
    api = make_transport_api(lambda _: sse_response("[LINE_001]ok"))
    try:
        result = make_engine(api)._translate_batch(["hello"], lambda *_: None, 0)
        assert result.is_success
        metadata = api.last_request_metadata()
        assert metadata["usage"] is None
        assert metadata["stream_complete"]
    finally:
        api.close()


def test_invalid_cached_whitespace_is_invalidated_and_refetched():
    """校验失败的缓存命中必须失效，后续真实请求补齐而非永远回放。"""
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        return sse_response(
            "\n".join(
                line.split("]")[0] + "]T" + line.split("]", 1)[1] for line in _marked_rows(payload)
            )
        )

    api = make_transport_api(handler)
    try:
        engine = make_engine(api)
        content = "a\nb\nc"
        assert engine._translate_batch(content.split("\n"), lambda *_: None, 0).is_success
        assert len(requests) == 1
        for entry in api.cache._store.values():
            entry["value"] = "   "
        completed = []
        engine.translate_long_context_mode(
            content,
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        result = completed[0]
        assert result.is_success
        assert result.lines == ["Ta", "Tb", "Tc"]
        assert len(requests) > 1
        assert all(item["value"].strip() for item in api.cache._store.values())
    finally:
        api.close()


def test_transport_error_during_recovery_is_not_marked_exhausted():
    """恢复期间的 5xx/网络错误应可被上层按可重试类别再次安排，而不是终止。"""
    state = {"count": 0}
    lock = threading.Lock()

    def handler(request):
        lines = _marked_rows(json.loads(request.content))
        with lock:
            state["count"] += 1
            first = state["count"] == 1
        if first:
            return sse_response(
                "\n".join(line.split("]")[0] + "]T" for line in lines[:3]),
                reason="length",
            )
        return httpx.Response(503, json={"error": "temporary"})

    api = make_transport_api(handler)
    try:
        completed = []
        make_engine(api).translate_long_context_mode(
            "\n".join(f"row{i}" for i in range(6)),
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        result = completed[0]
        assert result.status == TranslationStatus.PARTIAL
        assert result.failed_indices == [2, 3, 4, 5]
        assert not result.recovery_exhausted
        assert "503" in (result.error_message or "")
    finally:
        api.close()


def test_worker_refreshes_missing_context_policy_from_current_run():
    """补译必须继承本次运行；继续/重译运行不得沿用上一次超长策略。"""
    from unittest.mock import MagicMock

    from src.ui.translation_controller import TranslationController

    controller = TranslationController.__new__(TranslationController)
    controller._missing_context_policy = TranslationContextPolicy(ContextMode.LONG, 131072)
    controller._take_run_context_policy = lambda _run_id: None
    controller.translator = MagicMock()

    controller._translate_worker("hello", "run-id")

    assert controller._missing_context_policy is None
    controller.translator.translate_fast_mode.assert_called_once()


def test_partial_exhaustion_does_not_show_final_100_percent_progress(monkeypatch):
    """存在未完成行时不得显示 100%，提示中应带失败原因。"""
    from types import SimpleNamespace

    from src.ui import translation_controller as controller_module
    from src.ui.translation_controller import TranslationController

    warnings = []
    monkeypatch.setattr(
        controller_module,
        "messagebox",
        SimpleNamespace(showwarning=lambda title, message: warnings.append(message)),
    )
    statuses = []

    class Progress:
        value = 0

        def set(self, value):
            self.value = value

    controller = TranslationController.__new__(TranslationController)
    controller._current_mode = "full"
    controller.is_translating = True
    controller._stop_liveness_ticker = lambda: None
    controller._set_control_states = lambda *_: None
    controller._continuing_mode = False
    controller._continuing_first_insert = False
    controller._continue_missing_indices = []
    controller._revert_streaming_preview = lambda: None
    controller.get_table_data = lambda: (["a", "b", "c", "d"], ["ta", "", "", "td"])
    controller.progress_var = Progress()
    controller.status_updater = statuses.append
    controller._classify_translation_error = lambda *_: None
    controller._last_missing_failed_indices = []

    controller._handle_full_translation_complete(
        BatchTranslationResult(
            status=TranslationStatus.PARTIAL,
            lines=["ta", "", "", "td"],
            failed_indices=[1, 2],
            error_message="API 请求失败：HTTP 503",
            recovery_exhausted=True,
        )
    )

    assert controller.progress_var.value < 100
    assert statuses and "自动补译已结束" in statuses[-1] and "503" in statuses[-1]
    assert warnings and "503" in warnings[-1]


def test_queue_recovers_sparse_stop_rows_to_absolute_positions(coordinator_factory):
    """队列补译保持绝对索引：已有译文不覆盖，稀疏漏行按原位置写回。"""
    requests = []
    lock = threading.Lock()

    def handler(request):
        payload = json.loads(request.content)
        lines = _marked_rows(payload)
        with lock:
            requests.append(lines)
            first = len(requests) == 1
        if first:
            lines = [line for position, line in enumerate(lines) if position % 4 != 3]
        return sse_response("\n".join(line.split("]")[0] + "]translated" for line in lines))

    api = make_transport_api(handler)
    coordinator = coordinator_factory(FakeConfigManager(), api)
    source = [f"row{i}" for i in range(30)]
    target = [f"existing{index}" if index % 3 == 0 else "" for index in range(30)]
    add_task(coordinator, "sparse-rec", source, target)
    coordinator.submit_command(
        "start_all_long",
        payload=LongContextStartRequest(
            task_ids=("sparse-rec",),
            context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
        ),
    )
    task = wait_for_state(
        coordinator, "sparse-rec", {QueueTaskState.COMPLETED, QueueTaskState.PARTIAL}
    )
    assert task.state == QueueTaskState.COMPLETED
    assert not task.failed_indices
    assert len(requests) > 1
    with coordinator._lock:
        slot = coordinator._tasks["sparse-rec"]
        for index in range(30):
            if index % 3 == 0:
                assert slot.target_lines[index] == f"existing{index}"
            else:
                assert slot.target_lines[index] == "translated"
        assert slot.completed_indices == {index for index in range(30) if index % 3 != 0}
    # Sparse rows are planned by absolute index; translations must not shift.
    assert task.completed_lines == 20  # only the initially missing rows
    api.close()


def _completion_controller(monkeypatch, source, target):
    """Minimal UI boundary with document data and observable retry scheduling."""
    monkeypatch.setattr("src.ui.translation_controller.messagebox", MagicMock())
    controller = TranslationController.__new__(TranslationController)
    controller._stop_liveness_ticker = lambda: None
    controller._set_control_states = lambda *_: None
    controller._revert_streaming_preview = lambda: None
    controller.get_table_data = lambda: (source, target)
    controller.progress_var = SimpleNamespace(value=0)
    controller.progress_var.set = lambda value: setattr(controller.progress_var, "value", value)
    controller.status_updater = MagicMock()
    controller.schedule_save = MagicMock()
    controller.root = MagicMock()
    controller._show_actionable_error = MagicMock()
    controller._missing_check_rounds = 0
    controller._missing_before_count = len(source)
    controller._missing_retry_policy = RetryPolicy(max_attempts=2)
    return controller


@pytest.mark.parametrize(
    ("status_code", "retryable"),
    [
        (400, False),
        (401, False),
        (402, False),
        (403, False),
        (404, False),
        (422, False),
        (408, True),
        (425, True),
        (429, True),
        (503, True),
        (None, False),  # content_filter has no HTTP error status
    ],
)
def test_recovery_error_preserves_retry_decision_at_both_ui_boundaries(
    monkeypatch, status_code, retryable
):
    requests = []

    def handler(request):
        rows = _marked_rows(json.loads(request.content))
        requests.append(rows)
        if len(requests) == 1:
            return sse_response(
                "\n".join(row.split("]")[0] + "]T" for row in rows[:3]), reason="length"
            )
        if status_code is None:
            return sse_response("[LINE_001]blocked", reason="content_filter")
        # No provider-specific authentication/quota keywords to mask lost status.
        return httpx.Response(status_code, json={"error": "denied"})

    source = [f"row{i}" for i in range(6)]
    completed = []
    api = make_transport_api(handler)
    try:
        make_engine(api).translate_long_context_mode(
            "\n".join(source),
            lambda *_: None,
            completed.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
    finally:
        api.close()
    result = completed[0]
    assert len(requests) == 2
    assert result.status == TranslationStatus.PARTIAL
    assert result.lines[:2] == ["T", "T"]
    assert result.failed_indices == [2, 3, 4, 5]
    assert not result.recovery_exhausted
    assert result.error_status_code == status_code

    for method in ("_handle_full_translation_complete", "_handle_missing_translation_complete"):
        controller = _completion_controller(monkeypatch, source, result.lines)
        getattr(controller, method)(result)
        if retryable:
            controller.root.after.assert_called_once()
            controller._show_actionable_error.assert_not_called()
        else:
            controller.root.after.assert_not_called()
            controller._show_actionable_error.assert_called_once()
        assert controller.progress_var.value == pytest.approx(100 / 3)


def test_missing_partial_checks_non_retryable_message_without_http_status(monkeypatch):
    controller = _completion_controller(monkeypatch, ["a", "b"], ["Ta", ""])
    controller._handle_missing_translation_complete(
        BatchTranslationResult(
            TranslationStatus.PARTIAL, ["Ta", ""], [1], error_message="unauthorized"
        )
    )
    controller.root.after.assert_not_called()
    controller._show_actionable_error.assert_called_once()


def test_permanent_recovery_error_survives_other_batch_transport_failures():
    requests = []
    lock = threading.Lock()

    def handler(request):
        rows = _marked_rows(json.loads(request.content))
        with lock:
            requests.append(rows)
        first_source = rows[0].split("]", 1)[1]
        if first_source == "row0":
            return sse_response("[LINE_001]T\n[LINE_002]half", reason="length")
        status = 503 if first_source in ("row20", "row40") else 401
        return httpx.Response(status, json={"error": "denied"})

    api = make_transport_api(handler)
    completed = []
    try:
        make_engine(api).translate_fast_mode(
            "\n".join(f"row{i}" for i in range(41)), lambda *_: None, completed.append
        )
    finally:
        api.close()
    result = completed[0]
    assert result.status == TranslationStatus.PARTIAL
    assert result.lines[0] == "T"
    assert result.failed_indices == list(range(1, 41))
    assert result.error_status_code == 401
    assert "401" in result.error_message
    assert any(rows[0].endswith("row20") for rows in requests)


@pytest.mark.parametrize("status_code", [401, 503])
def test_request_error_before_any_trusted_rows_keeps_status(monkeypatch, status_code):
    api = make_transport_api(lambda _: httpx.Response(status_code, json={"error": "denied"}))
    completed = []
    try:
        make_engine(api).translate_fast_mode("hello", lambda *_: None, completed.append)
    finally:
        api.close()
    result = completed[0]
    assert result.is_failed
    assert result.error_status_code == status_code
    controller = _completion_controller(monkeypatch, ["hello"], result.lines)
    controller._handle_full_translation_complete(result)
    actionable = controller._show_actionable_error.call_args.args[0]
    assert actionable.retryable == (status_code == 503)


@pytest.mark.parametrize("bad_row", ["row1", None])
def test_missing_completion_progress_uses_whole_document_and_reports_reason(monkeypatch, bad_row):
    api = LimitedAPI(limit=5, bad_row=bad_row)
    completed, progress = [], []
    make_engine(api).translate_long_context_mode(
        "row0\nrow1",
        lambda value, _data: progress.append(value),
        completed.append,
        wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
    )
    result = completed[0]
    assert progress[-1] == 100
    # Six rows from the original run are already translated; this run fills two.
    source = ["existing"] * 6 + ["row0", "row1"]
    target = ["translated"] * 6 + result.lines
    controller = _completion_controller(monkeypatch, source, target)
    controller._render_missing_progress(progress[-1], {})
    assert controller.progress_var.value < 100  # wait for trusted terminal data
    controller._handle_missing_translation_complete(result)
    if bad_row:
        assert result.recovery_exhausted
        assert controller.progress_var.value == 87.5
        assert result.error_message in controller.status_updater.call_args.args[0]
        controller.root.after.assert_not_called()
    else:
        assert result.is_success
        assert controller.progress_var.value == 100
