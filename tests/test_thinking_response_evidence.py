"""Response-side thinking evidence and non-blocking warnings (spec A2/O2)."""

import json

import httpx
import pytest

from src.api.base_api import BaseAPI
from src.core.translation_execution_runtime import TranslationExecutionRuntime
from src.core.translator import TranslatorEngine
from src.domain.translation_policy import ContextMode, TranslationContextPolicy
from src.domain.translation_runtime import ThinkingState

BIG_CONTEXT = 1_048_576


class OfficialFlashConfigManager:
    def __init__(self):
        self._app_config = {
            "target_language": "中文",
            "translation_prompt": "请翻译",
            "batch_lines": 20,
            "batch_max_input_tokens": 6000,
            "small_model_mode": False,
            "long_context": {"schema_version": 1, "context_window_tokens": 131072},
        }
        self._api_config = {
            "provider": "deepseek",
            "model_name": "deepseek-flash",
            "base_url": "https://api.deepseek.com",
            "context_window_tokens": BIG_CONTEXT,
            "max_output_tokens": 393216,
        }

    def get_app_config(self):
        return dict(self._app_config)

    def get_api_config(self):
        return dict(self._api_config)

    def get_glossary_prompt(self):
        return ""


def make_api(handler, *, enable_stream=True, max_attempts=1):
    api = BaseAPI(
        {
            "provider": "deepseek",
            "model_name": "deepseek-flash",
            "base_url": "https://api.deepseek.com",
            "api_key": "test",
            "enable_stream": enable_stream,
            "enable_cache": False,
            "api_max_attempts": max_attempts,
        }
    )
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    return api


def sse(payloads):
    body = "".join(f"data: {json.dumps(p)}\n\n" for p in payloads)
    body += "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def reasoning_then_answer():
    return sse(
        [
            {
                "choices": [
                    {
                        "delta": {"reasoning_content": "hidden chain of thought"},
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"delta": {"content": "[LINE_001]译"}, "finish_reason": None}]},
            {
                "choices": [{"delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 20,
                    "completion_tokens_details": {"reasoning_tokens": 12},
                },
            },
        ]
    )


def test_streaming_reasoning_marks_thinking_ineffective_but_translation_continues():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return reasoning_then_answer()

    api = make_api(handler)
    try:
        engine = TranslatorEngine(OfficialFlashConfigManager())
        engine.api = api
        run_context = engine.build_run_context()
        runtime = TranslationExecutionRuntime(run_id="run", attempt_id="attempt")
        result = engine._translate_batch(
            ["原文"],
            lambda *_: None,
            0,
            run_context=run_context,
            execution_runtime=runtime,
        )
        assert result.is_success
        assert result.lines == ["译"]
        assert runtime.snapshot().state is ThinkingState.INEFFECTIVE
        assert runtime.snapshot().revision >= 1
        assert requests[0]["thinking"] == {"type": "disabled"}
        assert api.last_request_metadata()["reasoning_observed"] is True
        # Reasoning text is never stored in the observation.
        assert "hidden chain of thought" not in repr(runtime.snapshot())
    finally:
        api.close()


def test_missing_reasoning_with_zero_count_verifies_off():
    def handler(request):
        return sse(
            [
                {
                    "choices": [
                        {
                            "delta": {"content": "[LINE_001]译"},
                            "finish_reason": None,
                        }
                    ]
                },
                {
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "completion_tokens_details": {"reasoning_tokens": 0},
                    },
                },
            ]
        )

    api = make_api(handler)
    try:
        engine = TranslatorEngine(OfficialFlashConfigManager())
        engine.api = api
        run_context = engine.build_run_context()
        runtime = TranslationExecutionRuntime(run_id="run", attempt_id="attempt")
        result = engine._translate_batch(
            ["原文"],
            lambda *_: None,
            0,
            run_context=run_context,
            execution_runtime=runtime,
        )
        assert result.is_success
        assert runtime.snapshot().state is ThinkingState.OFF_VERIFIED
        assert runtime.snapshot().evidence_code == "reasoning_tokens_zero"
    finally:
        api.close()


def test_nonstream_reasoning_is_also_observed():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "[LINE_001]译",
                            "reasoning_content": "hidden",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 20,
                    "completion_tokens_details": {"reasoning_tokens": 9},
                },
            },
        )

    api = make_api(handler, enable_stream=False)
    try:
        engine = TranslatorEngine(OfficialFlashConfigManager())
        engine.api = api
        run_context = engine.build_run_context()
        runtime = TranslationExecutionRuntime(run_id="run", attempt_id="attempt")
        result = engine._translate_batch(
            ["原文"],
            lambda *_: None,
            0,
            run_context=run_context,
            execution_runtime=runtime,
        )
        assert result.is_success
        assert runtime.snapshot().state is ThinkingState.INEFFECTIVE
    finally:
        api.close()


def test_explicit_thinking_parameter_rejection_downgrades_once():
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "unknown parameter: thinking"}},
            )
        return sse(
            [
                {"choices": [{"delta": {"content": "[LINE_001]译"}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
        )

    api = make_api(handler, max_attempts=3)
    try:
        result = api.translate_document_stream("[LINE_001]原文", None, {"provider": "deepseek"})
        assert result is not None
        assert payloads[0]["thinking"] == {"type": "disabled"}
        assert "thinking" not in payloads[1]
        assert len(payloads) == 2
    finally:
        api.close()


def test_thinking_downgrade_retries_even_with_single_attempt():
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(400, json={"error": {"message": "unknown parameter: thinking"}})
        return sse(
            [
                {"choices": [{"delta": {"content": "[LINE_001]译"}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
        )

    api = make_api(handler, max_attempts=1)
    try:
        result = api.translate_document_stream("[LINE_001]原文", None, {"provider": "deepseek"})
        assert result is not None
        assert len(payloads) == 2
        assert "thinking" not in payloads[1]
    finally:
        api.close()


def test_generic_400_is_not_treated_as_thinking_parameter_downgrade():
    payloads = []

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(400, json={"error": {"message": "invalid request"}})

    api = make_api(handler)
    try:
        import pytest

        with pytest.raises(Exception):
            api.translate_document_stream("[LINE_001]原文", None, {"provider": "deepseek"})
        assert len(payloads) == 1
        assert payloads[0]["thinking"] == {"type": "disabled"}
    finally:
        api.close()


def test_unknown_service_warns_when_a_real_request_starts():
    runtime = TranslationExecutionRuntime(run_id="run", attempt_id="attempt")
    notices = []

    def sink(evidence):
        snapshot = runtime.record(evidence, run_id="run", attempt_id="attempt")
        if snapshot.state is ThinkingState.UNSUPPORTED and runtime.claim_warning():
            notices.append("slow")

    def handler(request):
        return sse(
            [
                {"choices": [{"delta": {"content": "译"}, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
        )

    api = BaseAPI(
        {
            "provider": "openai_compatible",
            "model_name": "unknown-model",
            "base_url": "https://example.com/v1",
            "api_key": "test",
            "api_max_attempts": 1,
        }
    )
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    api.set_translation_observation_sink(sink)
    try:
        assert api.translate_stream("原文") == "译"
        assert runtime.snapshot().state is ThinkingState.UNSUPPORTED
        assert len(notices) == 1
    finally:
        api.close()


def test_cache_replay_does_not_emit_slow_warning():
    runtime = TranslationExecutionRuntime(run_id="run", attempt_id="attempt")
    notices = []

    def sink(evidence):
        snapshot = runtime.record(evidence, run_id="run", attempt_id="attempt")
        if snapshot.state is ThinkingState.UNSUPPORTED and runtime.claim_warning():
            notices.append("slow")

    api = BaseAPI(
        {
            "provider": "openai_compatible",
            "model_name": "unknown-model",
            "base_url": "https://example.com/v1",
            "api_key": "test",
            "api_max_attempts": 1,
        }
    )
    api.cache = type(
        "FakeCache",
        (),
        {"get": lambda self, text, context: "[LINE_001]cached"},
    )()
    api.set_translation_observation_sink(sink)
    try:
        result = api.translate_stream_enhanced(
            "[LINE_001]原文", None, {"provider": "openai_compatible"}
        )
        assert result == "[LINE_001]cached"
        assert notices == []
        assert runtime.snapshot().state is ThinkingState.UNKNOWN
    finally:
        api.close()


def test_slow_warning_is_emitted_once_and_never_blocks_the_run():
    def handler(request):
        return reasoning_then_answer()

    api = make_api(handler)
    try:
        engine = TranslatorEngine(OfficialFlashConfigManager())
        engine.api = api
        notices = []
        results = []

        def progress(_progress, data):
            if "thinking_notice" in data:
                notices.append(data["thinking_notice"])

        engine.translate_long_context_mode(
            "第一行",
            progress,
            results.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        assert len(results) == 1
        assert results[0].is_success
        assert len(notices) == 1
        assert "可能会很慢" in notices[0]
    finally:
        api.close()


@pytest.mark.parametrize("streaming", [True, False])
def test_rejected_disable_parameter_cannot_verify_off_or_shrink_next_budget(streaming):
    payloads = []
    notices = []

    def handler(request):
        payloads.append(json.loads(request.content))
        if len(payloads) == 1:
            return httpx.Response(400, json={"error": {"message": "unknown parameter: thinking"}})
        assert notices  # fallback continues only after publishing the notice
        usage = {"completion_tokens": 5, "completion_tokens_details": {"reasoning_tokens": 0}}
        if streaming:
            return sse(
                [
                    {
                        "choices": [
                            {"delta": {"content": "[LINE_001]ok"}, "finish_reason": "stop"}
                        ],
                        "usage": usage,
                    }
                ]
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "[LINE_001]ok"}, "finish_reason": "stop"}],
                "usage": usage,
            },
        )

    api = make_api(handler, enable_stream=streaming)
    runtime = TranslationExecutionRuntime(
        run_id="run", attempt_id="attempt", notice_callback=notices.append
    )
    api.set_translation_observation_sink(
        lambda e: runtime.observe(e, run_id="run", attempt_id="attempt")
    )
    try:
        engine = TranslatorEngine(OfficialFlashConfigManager())
        engine.api = api
        ctx = engine.build_run_context(
            budget=engine.resolve_run_budget(TranslationContextPolicy(ContextMode.LONG, 131072))
        )
        result = engine._translate_batch(
            ["source"], lambda *_: None, 0, run_context=ctx, execution_runtime=runtime
        )
        assert result.is_success
        assert payloads[0]["thinking"] == {"type": "disabled"}
        assert "thinking" not in payloads[1]
        assert api.last_request_metadata()["thinking_disable_sent"] is False
        assert runtime.snapshot().state is ThinkingState.UNSUPPORTED
        next_budget = engine.prepare_request_budget(
            ["source"], run_context=ctx, execution_runtime=runtime
        )
        assert next_budget.branch.value == "thinking_temporary"
        assert next_budget.output_token_limit == next_budget.available_output_tokens
        assert len(notices) == 1
    finally:
        api.close()


@pytest.mark.parametrize("streaming", [True, False])
def test_usage_only_reasoning_delivers_once_and_keeps_translation_successful(streaming):
    def handler(request):
        usage = {"completion_tokens": 10, "completion_tokens_details": {"reasoning_tokens": 7}}
        if streaming:
            return sse(
                [
                    {
                        "choices": [
                            {"delta": {"content": "[LINE_001]ok"}, "finish_reason": "stop"}
                        ],
                        "usage": usage,
                    }
                ]
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "[LINE_001]ok"}, "finish_reason": "stop"}],
                "usage": usage,
            },
        )

    api = make_api(handler, enable_stream=streaming)
    try:
        engine = TranslatorEngine(OfficialFlashConfigManager())
        engine.api = api
        notices, results = [], []
        engine.translate_long_context_mode(
            "source",
            lambda _, d: notices.append(d["thinking_notice"]) if d.get("notice_only") else None,
            results.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        assert results[0].is_success
        assert len(notices) == 1
        assert "可能会很慢" in notices[0]
    finally:
        api.close()


def test_editor_notice_arrives_before_waiting_for_first_response():
    notices = []

    def handler(request):
        assert len(notices) == 1  # handler has not returned a byte yet
        return sse([{"choices": [{"delta": {"content": "[LINE_001]ok"}, "finish_reason": "stop"}]}])

    api = make_api(handler)
    api.model_name = "deepseek-v4-pro"
    from src.application.translation_admission import resolve_translation_admission

    api._admission = resolve_translation_admission(api._identity_config())
    cfg = OfficialFlashConfigManager()
    cfg._api_config["model_name"] = "deepseek-v4-pro"
    try:
        engine = TranslatorEngine(cfg)
        engine.api = api
        results = []
        engine.translate_long_context_mode(
            "source",
            lambda _, d: notices.append(d["thinking_notice"]) if d.get("notice_only") else None,
            results.append,
            wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
        )
        assert results[0].is_success
        assert "Pro" in notices[0]
    finally:
        api.close()


@pytest.mark.parametrize("completion", [None, True, 0, -1, "5", 1.5])
def test_zero_reasoning_without_valid_completion_cannot_verify_off(completion):
    engine = TranslatorEngine(OfficialFlashConfigManager())
    runtime = TranslationExecutionRuntime(
        run_id="run", attempt_id="attempt", initial_state=ThinkingState.OFF_REQUESTED
    )
    snapshot = engine._record_thinking_evidence(
        run_context=engine.build_run_context(),
        execution_runtime=runtime,
        metadata={
            "thinking_disable_sent": True,
            "stream_complete": True,
            "usage": {
                "completion_tokens": completion,
                "completion_tokens_details": {"reasoning_tokens": 0},
            },
        },
    )
    assert snapshot.state is ThinkingState.OFF_REQUESTED


@pytest.mark.parametrize("streaming", [True, False])
def test_later_disable_rejection_rebuilds_fallback_quota_with_current_observation(streaming):
    payloads, notices = [], []

    def handler(request):
        payloads.append(json.loads(request.content))
        if len(payloads) == 2:
            return httpx.Response(400, json={"error": {"message": "unknown parameter: thinking"}})
        if len(payloads) == 3:
            assert len(notices) == 1
        usage = {"completion_tokens": 5, "completion_tokens_details": {"reasoning_tokens": 0}}
        choice = {"finish_reason": "stop"}
        choice["delta" if streaming else "message"] = {"content": "[LINE_001]ok"}
        if streaming:
            return sse([{"choices": [choice], "usage": usage}])
        return httpx.Response(200, json={"choices": [choice], "usage": usage})

    api = make_api(handler, enable_stream=streaming)
    runtime = TranslationExecutionRuntime(
        run_id="run", attempt_id="attempt", notice_callback=notices.append
    )
    api.set_translation_observation_sink(
        lambda e: runtime.observe(e, run_id="run", attempt_id="attempt")
    )
    try:
        engine = TranslatorEngine(OfficialFlashConfigManager())
        engine.api = api
        ctx = engine.build_run_context(
            budget=engine.resolve_run_budget(TranslationContextPolicy(ContextMode.LONG, 131072))
        )
        for _ in range(2):
            result = engine._translate_batch(
                ["source"], lambda *_: None, 0, run_context=ctx, execution_runtime=runtime
            )
            assert result.is_success
        assert len(payloads) == 3
        assert payloads[0]["max_tokens"] > payloads[1]["max_tokens"]
        assert payloads[2]["max_tokens"] == payloads[0]["max_tokens"]
        assert "thinking" not in payloads[2]
        assert runtime.snapshot().state is ThinkingState.UNSUPPORTED
        assert len(notices) == 1
    finally:
        api.close()
