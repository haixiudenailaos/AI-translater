"""Typed capacity rejection: no verbatim retry, bounded content split (R1)."""

import json

import httpx
import pytest

from src.api.base_api import BaseAPI
from src.api.capacity import classify_context_capacity_failure
from src.core.translation_execution_runtime import TranslationExecutionRuntime
from src.domain.errors import TranslationContextCapacityError, TranslationRequestError
from src.domain.translation_runtime import ThinkingState
from tests.test_long_context_translation import (
    make_engine,
)

_LIVE_LINE = "[LINE_001]translated"


def sse_response(text: str) -> httpx.Response:
    payloads = [
        {"choices": [{"delta": {"content": text}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    body = "".join(f"data: {json.dumps(payload)}\n\n" for payload in payloads)
    body += "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def make_api(handler, **overrides):
    config = {
        "provider": "deepseek",
        "model_name": "deepseek-flash",
        "base_url": "https://api.deepseek.com",
        "api_key": "test",
        "enable_stream": True,
        "api_max_attempts": 1,
    }
    config.update(overrides)
    api = BaseAPI(config)
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    return api


def test_main_ui_classifies_capacity_message_as_context_capacity():
    from src.application.error_handling import ErrorCategory
    from src.ui.translation_controller import TranslationController

    actionable = TranslationController._classify_translation_error(
        "上下文容量不足：API 请求超出模型上下文容量 (HTTP 400)"
    )
    assert actionable is not None
    assert actionable.category is ErrorCategory.CONTEXT_CAPACITY
    assert actionable.retryable is False
    assert actionable.capacity_recoverable is True


OFFICIAL_PROFILE = {"base_url": "https://api.deepseek.com", "model_name": "deepseek-flash"}


def test_capacity_classifier_requires_scoped_structured_code():
    payload = '{"error":{"code":"context_length_exceeded"}}'
    evidence = classify_context_capacity_failure(400, payload, request_profile=OFFICIAL_PROFILE)
    assert evidence.code == "context_length_exceeded"
    assert classify_context_capacity_failure(400, payload) is None
    assert (
        classify_context_capacity_failure(
            400, payload, request_profile=dict(OFFICIAL_PROFILE, base_url="https://proxy.example")
        )
        is None
    )
    assert classify_context_capacity_failure(429, payload, request_profile=OFFICIAL_PROFILE) is None


@pytest.mark.parametrize(
    "error",
    [
        {"message": "maximum context length must be an integer", "code": "invalid_parameter"},
        {
            "message": "unsupported parameter",
            "documentation_url": "https://example/context_length_exceeded",
        },
        {"message": "invalid request", "param": "context_length_exceeded"},
        {"code": "content_filter", "message": "context_length_exceeded"},
        {"code": "invalid_api_key", "message": "maximum context length"},
    ],
)
def test_capacity_classifier_ignores_messages_urls_and_parameter_names(error):
    assert (
        classify_context_capacity_failure(
            400, json.dumps({"error": error}), request_profile=OFFICIAL_PROFILE
        )
        is None
    )


def line_count(request: httpx.Request) -> int:
    payload = json.loads(request.content)
    text = payload["messages"][-1]["content"]
    return text.count("[LINE_")


def test_capacity_rejection_splits_without_replaying_the_same_group():
    observed_sizes = []

    def handler(request):
        size = line_count(request)
        observed_sizes.append(size)
        if size > 1:
            return httpx.Response(
                400,
                json={"error": {"code": "context_length_exceeded"}},
            )
        return sse_response(_LIVE_LINE)

    api = make_api(handler)
    try:
        engine = make_engine(api)
        run_context = engine.build_run_context()
        lines = ["一", "二", "三", "四"]

        def execute(source, depth):
            return engine._translate_batch(
                list(source), lambda *_: None, 0, run_context=run_context
            )

        result = engine._recover_batch(lines, execute, lambda *_: None)
        assert result.status.value == "succeeded"
        assert result.lines == ["translated"] * 4
        assert max(observed_sizes) == 4
        assert observed_sizes.count(4) == 1  # no verbatim replay of the parent
        assert observed_sizes[-1] == 1
    finally:
        api.close()


def test_capacity_rejected_singleton_is_not_replayed():
    sizes = []

    def handler(request):
        sizes.append(line_count(request))
        return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})

    api = make_api(handler)
    try:
        engine = make_engine(api)
        run_context = engine.build_run_context()

        def execute(source, depth):
            return engine._translate_batch(
                list(source), lambda *_: None, 0, run_context=run_context
            )

        result = engine._recover_batch(["一", "二"], execute, lambda *_: None)
        assert result.status.value == "partial"
        assert result.failed_indices == [0, 1]
        # One rejected 2-line parent + exactly one request per singleton.
        assert sizes.count(2) == 1
        assert sizes.count(1) == 2
    finally:
        api.close()


def test_unknown_400_is_not_misclassified_as_capacity():
    def handler(request):
        return httpx.Response(400, json={"error": {"message": "invalid request"}})

    api = make_api(handler)
    try:
        engine = make_engine(api)
        run_context = engine.build_run_context()
        with pytest.raises(TranslationRequestError) as excinfo:
            engine._translate_batch(["一"], lambda *_: None, 0, run_context=run_context)
        assert not isinstance(excinfo.value, TranslationContextCapacityError)
    finally:
        api.close()


def test_nonstream_capacity_rejection_is_typed():
    def handler(request):
        return httpx.Response(
            400,
            json={"error": {"code": "context_length_exceeded", "message": "too long"}},
        )

    api = make_api(handler, enable_stream=False)
    try:
        with pytest.raises(TranslationContextCapacityError) as excinfo:
            api.translate_document_stream("原文", None, {"provider": "openai_compatible"})
        assert excinfo.value.capacity_evidence_code == "context_length_exceeded"
        assert excinfo.value.status_code == 400
    finally:
        api.close()


def test_capacity_recovery_does_not_touch_the_thinking_absorbing_state():
    def handler(request):
        return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})

    api = make_api(handler)
    try:
        engine = make_engine(api)
        run_context = engine.build_run_context(budget=None)
        runtime = TranslationExecutionRuntime(run_id="run", attempt_id="attempt")
        with pytest.raises(TranslationContextCapacityError):
            engine._translate_batch(
                ["一"],
                lambda *_: None,
                0,
                run_context=run_context,
                execution_runtime=runtime,
            )
        assert runtime.snapshot().state is ThinkingState.UNKNOWN
    finally:
        api.close()


@pytest.mark.parametrize("streaming", [True, False])
def test_unknown_proxy_400_with_capacity_words_is_not_split_or_cached(streaming):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})

    api = make_api(handler, base_url="https://proxy.example/v1", enable_stream=streaming)
    try:
        engine = make_engine(api)
        ctx = engine.build_run_context()
        with pytest.raises(TranslationRequestError) as caught:
            engine._recover_batch(
                ["a", "b"],
                lambda rows, depth: engine._translate_batch(
                    list(rows), lambda *_: None, 0, run_context=ctx
                ),
                lambda *_: None,
            )
        assert not isinstance(caught.value, TranslationContextCapacityError)
        assert len(requests) == 1
    finally:
        api.close()
