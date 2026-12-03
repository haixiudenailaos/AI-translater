"""Admission at the four logical boundaries and the transport digest guard."""

import httpx
import pytest

from src.api.base_api import BaseAPI
from src.api.deepseek_api import DeepseekAPI
from src.core.queue_scheduler import LongContextStartRequest, QueueTaskState
from src.core.translator import TranslatorEngine
from src.domain.errors import TranslationAdmissionError
from src.domain.translation_policy import ContextMode, TranslationContextPolicy
from tests.test_long_context_queue import (  # noqa: F401 - registers fixtures
    FakeConfigManager,
    RecordingAPI,
    add_task,
    coordinator_factory,
    project_repository,
    wait_for_state,
)


@pytest.fixture(name="queue_coordinator_factory")
def _queue_coordinator_factory(request):
    """Expose the shared coordinator factory under a non-shadowing name."""
    yield request.getfixturevalue("coordinator_factory")


class ProConfigManager:
    """Minimal config that selects the verified official Pro identity."""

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
            "model_name": "deepseek-v4-pro",
            "base_url": "https://api.deepseek.com",
            "context_window_tokens": 1_048_576,
        }

    def get_app_config(self):
        return dict(self._app_config)

    def get_api_config(self):
        return dict(self._api_config)

    def get_glossary_prompt(self):
        return ""


def official_pro_api_config():
    return {
        "provider": "deepseek",
        "model_name": "deepseek-v4-pro",
        "base_url": "https://api.deepseek.com",
        "api_key": "test-key",
        "enable_cache": True,
        "enable_stream": True,
        "api_max_attempts": 1,
    }


def test_engine_boundary_allows_pro():
    api = RecordingAPI()
    engine = TranslatorEngine(ProConfigManager())
    engine.api = api
    completed = []
    engine.translate_long_context_mode(
        "first\nsecond",
        lambda *_: None,
        completed.append,
        wallet=TranslationContextPolicy(ContextMode.LONG, 131072),
    )
    assert api.requests
    assert completed[0].is_success


@pytest.mark.parametrize("streaming", [True, False])
def test_pro_transport_warns_before_http_and_continues(streaming):
    import json

    notices = []
    requests = []

    def handler(request):
        assert notices and "可能会很慢" in notices[0]
        requests.append(json.loads(request.content))
        if streaming:
            from tests.test_thinking_response_evidence import sse

            return sse([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}])
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    api = BaseAPI(dict(official_pro_api_config(), enable_cache=False, enable_stream=streaming))
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    from src.core.translation_execution_runtime import TranslationExecutionRuntime

    runtime = TranslationExecutionRuntime(
        run_id="run", attempt_id="attempt", notice_callback=notices.append
    )
    api.set_translation_observation_sink(
        lambda evidence: runtime.observe(evidence, run_id="run", attempt_id="attempt")
    )
    try:
        assert api.translate_document_stream("source", None, {}) == "ok"
        assert requests[0]["model"] == "deepseek-v4-pro"
        assert "Pro" in notices[0]
        assert len(notices) == 1
    finally:
        api.close()


def test_subclass_default_endpoint_keeps_pro_allowed():
    api = DeepseekAPI({"provider": "deepseek", "model_name": "deepseek-v4-pro", "api_key": "test"})
    try:
        assert api._admission.allowed
        assert api._admission.warning_message
    finally:
        api.close()


def test_pro_cache_replay_is_allowed_without_fake_request_warning():
    class SpyCache:
        gets = 0

        def get(self, text, context):
            self.gets += 1
            return "cached"

    api = BaseAPI(official_pro_api_config())
    cache = SpyCache()
    api.cache = cache
    events = []
    api.set_translation_observation_sink(events.append)
    try:
        assert api.translate_stream_enhanced("source", None, {}) == "cached"
        assert cache.gets == 1
        assert events == []
    finally:
        api.close()


@pytest.mark.parametrize("cache_hit", [True, False])
def test_nonstream_model_override_requires_new_run_before_cache_or_http(cache_hit):
    requests = []
    api = BaseAPI(dict(official_pro_api_config(), model_name="deepseek-flash", enable_stream=False))
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(lambda r: requests.append(r)))

    class SpyCache:
        gets = 0

        def get(self, text, context):
            self.gets += 1
            return "cached" if cache_hit else None

    cache = SpyCache()
    api.cache = cache
    try:
        with pytest.raises(TranslationAdmissionError, match="身份"):
            api.translate_document_stream("source", None, {"model": "deepseek-v4-pro"})
        assert cache.gets == 0
        assert requests == []
    finally:
        api.close()


def test_transport_rejects_identity_digest_change():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text="")

    api = BaseAPI(
        {
            "provider": "openai_compatible",
            "model_name": "test-model",
            "base_url": "https://example.com/v1",
            "api_key": "test",
            "api_max_attempts": 1,
        }
    )
    api._current_client.close()
    api._current_client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(TranslationAdmissionError) as excinfo:
            api.translate_document_stream(
                "原文",
                None,
                {"provider": "openai_compatible"},
                expected_identity_digest="different-digest",
            )
        assert excinfo.value.reason_code == "identity_changed"
        assert requests == []
    finally:
        api.close()


class ProQueueConfigManager(FakeConfigManager):
    def __init__(self):
        super().__init__()
        self._api_config.update(
            {
                "provider": "deepseek",
                "model_name": "deepseek-v4-pro",
                "base_url": "https://api.deepseek.com",
            }
        )


def test_queue_attempt_boundary_allows_pro(
    queue_coordinator_factory,
):
    api = RecordingAPI()
    coordinator = queue_coordinator_factory(ProQueueConfigManager(), api)
    add_task(coordinator, "pro-task", ["第一行", "第二行"])
    coordinator.submit_command(
        "start_all_long",
        payload=LongContextStartRequest(
            task_ids=("pro-task",),
            context_policy=TranslationContextPolicy(ContextMode.LONG, 131072),
        ),
    )
    task = wait_for_state(coordinator, "pro-task", {QueueTaskState.COMPLETED})
    assert task.state is QueueTaskState.COMPLETED
    assert task.error_category is None
    assert api.requests
