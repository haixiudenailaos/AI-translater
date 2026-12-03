import json
import threading
import time

import pytest

from src.api.base_api import BaseAPI
from src.api.deepseek_api import DeepseekAPI
from src.config.translation_profile import (
    DEEPSEEK_V4_FLASH_MODEL,
    MAX_STABLE_TRANSLATION_BATCH_LINES,
    apply_text_translation_profile,
)
from src.core.translator import TranslatorEngine
from src.domain.errors import TranslationRequestError
from src.domain.translation import OperationStatus
from src.utils.token_estimator import estimate_tokens


class PerformanceConfig:
    def __init__(self, *, concurrency=2, batch_lines=2, input_budget=12000):
        self.app = {
            "target_language": "中文",
            "translation_prompt": "只翻译，不解释。",
            "batch_lines": batch_lines,
            "batch_max_input_tokens": input_budget,
            "translation_concurrency": concurrency,
        }
        self.api = {
            "provider": "test",
            "model_name": "test-model",
            "temperature": 0.0,
            "max_tokens": 2000,
            "context_window_tokens": 16000,
        }

    def get_app_config(self):
        return dict(self.app)

    def get_api_config(self):
        return dict(self.api)

    def get_glossary_prompt(self):
        return "术语：A -> 甲"


class ConcurrentApi:
    def __init__(self, recommended=None):
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.system_prompts = []
        self.recommended = recommended

    def recommended_concurrency(self, configured):
        return self.recommended or configured

    def translate_stream_enhanced(
        self, text, callback, context, stream_id=None, system_prompt=None
    ):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.system_prompts.append(system_prompt)
        try:
            # Let a second worker enter, then finish batches out of order.
            time.sleep(0.03 if "line-0" in text else 0.01)
            translated = []
            for line in text.splitlines():
                marker, source = line[:10], line[10:]
                translated.append(f"{marker}译:{source}")
            result = "\n".join(translated)
            callback(result)
            return result
        finally:
            with self.lock:
                self.active -= 1

    def reset_cancel(self):
        pass

    def cancel_requests(self):
        pass


class HyphenMarkerConcurrentApi(ConcurrentApi):
    """并发返回被模型改写为连字符形式的行号标记。"""

    def translate_stream_enhanced(
        self, text, callback, context, stream_id=None, system_prompt=None
    ):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.system_prompts.append(system_prompt)
        try:
            time.sleep(0.02)
            translated = []
            for line in text.splitlines():
                marker, source = line[:10], line[10:]
                translated.append(f"{marker.replace('_', '-')}Translation:{source}")
            result = "\n".join(translated)
            callback(result)
            return result
        finally:
            with self.lock:
                self.active -= 1


def test_token_budget_builds_smaller_batches():
    """PERF §9.6：_build_batch_ranges 返回 TranslationBatchPlan 列表。

    token 预算受限时每批只放 1 行，且每个 plan 携带正确的 start/end/batch_id。
    """
    from src.core.translator import TranslationBatchPlan
    from src.domain.translation_policy import ContextMode, ResolvedContextBudget

    config = PerformanceConfig(batch_lines=20)
    engine = TranslatorEngine(config)
    fixed = estimate_tokens(
        engine._translation_system_prompt(
            "中文", config.app["translation_prompt"], config.get_glossary_prompt()
        )
    )
    lines = ["中" * 50] * 4

    # 直接构造预算，绕过 resolve_standard_budget 的 512 下限——
    # 本用例验证的是分批算法本身，而不是配置层的最小预算语义。
    input_token_budget = fixed + 65
    budget = ResolvedContextBudget(
        mode=ContextMode.STANDARD,
        requested_context_tokens=input_token_budget,
        effective_context_tokens=input_token_budget,
        safety_margin_tokens=0,
        batch_budget_tokens=input_token_budget,
        max_batch_lines=20,
    )
    plans = engine._build_batch_ranges(lines, 20, input_token_budget, resolved_budget=budget)

    # §9.6：返回 TranslationBatchPlan 而非裸 tuple
    assert all(isinstance(p, TranslationBatchPlan) for p in plans)
    # 区间语义不变：每批 1 行
    assert [(p.start, p.end) for p in plans] == [(0, 1), (1, 2), (2, 3), (3, 4)]
    # batch_id 从 0 单调递增
    assert [p.batch_id for p in plans] == [0, 1, 2, 3]
    # estimated_input_tokens 含协议开销，必然大于 fixed_tokens
    assert all(p.estimated_input_tokens >= fixed for p in plans)


@pytest.mark.parametrize(
    "model",
    [
        "stepfun-ai/Step-3.5-Flash",
        "Qwen/Qwen3.5-397B-A17B",
        "deepseek-ai/DeepSeek-V3.2",
    ],
)
def test_translation_profile_preserves_model_and_forces_streaming(model):
    config = apply_text_translation_profile(
        {
            "provider": "siliconflow",
            "model_name": model,
            "enable_stream": False,
        }
    )

    assert config["model_name"] == model
    assert config["enable_stream"] is True


def test_deepseek_official_default_is_v4_flash():
    assert DeepseekAPI.DEFAULT_MODEL == DEEPSEEK_V4_FLASH_MODEL


def test_legacy_deepseek_official_model_is_migrated_to_v4_flash():
    config = apply_text_translation_profile(
        {
            "provider": "deepseek",
            "model_name": "deepseek-ai/DeepSeek-V3.2-Exp",
        }
    )

    assert config["model_name"] == DEEPSEEK_V4_FLASH_MODEL
    assert config["enable_stream"] is True


def test_large_configured_batches_are_split_into_stable_stream_requests():
    config = PerformanceConfig(concurrency=1, batch_lines=200, input_budget=64000)
    api = ConcurrentApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []
    lines = [f"line-{index}" for index in range(45)]

    engine._translate("\n".join(lines), lambda *_: None, completed.append)

    assert completed[0].status == OperationStatus.SUCCEEDED
    assert len(api.system_prompts) == 3
    assert MAX_STABLE_TRANSLATION_BATCH_LINES == 20


def test_queue_bulk_mode_uses_one_large_batch_without_stream_progress():
    config = PerformanceConfig(concurrency=1, batch_lines=10, input_budget=6000)
    api = ConcurrentApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []
    progress_events = []
    lines = [f"line-{index}" for index in range(45)]

    engine.translate_bulk_mode(
        "\n".join(lines),
        lambda progress, data: progress_events.append((progress, data)),
        completed.append,
    )

    assert completed[0].status == OperationStatus.SUCCEEDED
    assert completed[0].lines == [f"译:line-{index}" for index in range(45)]
    assert len(api.system_prompts) == 1
    assert progress_events
    assert all(not data.get("streaming") for _, data in progress_events)


def test_progress_callback_runs_outside_progress_lock():
    """PERF：外部 progress_callback 必须在 progress_lock 释放后调用。

    行为验证：让 batch 0 的完成 callback 阻塞，同时让 batch 1 在工作线程中
    产生流式进度。若 progress_lock 在 callback 期间被持有，batch 1 的
    batch_progress 会阻塞等锁，其流式进度无法在 batch 0 阻塞期间到达。
    修复后 batch 1 的流式进度应能及时到达，证明 callback 在锁外执行。
    """
    config = PerformanceConfig(concurrency=2, batch_lines=1)

    class OrderedApi(ConcurrentApi):
        """让包含 'line-0' 的批次先完成，其他批次延迟完成。"""

        def translate_stream_enhanced(
            self, text, callback, context, stream_id=None, system_prompt=None
        ):
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                self.system_prompts.append(system_prompt)
            try:
                # batch 0 快速完成；batch 1 慢一点，保证 batch 0 先进入 callback
                time.sleep(0.01 if "line-0" in text else 0.05)
                translated = []
                for line in text.splitlines():
                    marker, source = line[:10], line[10:]
                    translated.append(f"{marker}译:{source}")
                result = "\n".join(translated)
                callback(result)
                return result
            finally:
                with self.lock:
                    self.active -= 1

    api = OrderedApi()
    engine = TranslatorEngine(config)
    engine.api = api

    batch0_completion_started = threading.Event()
    batch0_can_finish = threading.Event()
    batch1_stream_seen_during_block = threading.Event()

    def progress_cb(progress, data):
        if not data:
            return
        if data.get("batch_start") == 0 and not data.get("streaming"):
            # batch 0 完成事件：阻塞，等待 batch 1 的流式进度到达
            batch0_completion_started.set()
            batch1_stream_seen_during_block.wait(timeout=2.0)
            batch0_can_finish.set()
        elif data.get("batch_start") == 1 and data.get("streaming"):
            # batch 1 的流式进度：若在 batch 0 callback 阻塞期间到达，证明锁已释放
            if batch0_completion_started.is_set() and not batch0_can_finish.is_set():
                batch1_stream_seen_during_block.set()

    engine._translate(
        "\n".join(f"line-{i}" for i in range(2)),
        progress_cb,
        lambda *_: None,
    )

    assert batch1_stream_seen_during_block.is_set(), (
        "batch 1 的流式进度未能在 batch 0 callback 阻塞期间到达，"
        "说明 progress_lock 在 callback 期间被持有，阻塞了其他批次"
    )


def test_concurrent_batches_write_back_in_source_order():
    config = PerformanceConfig(concurrency=2, batch_lines=2)
    api = ConcurrentApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []
    progress_events = []

    engine._translate(
        "\n".join(f"line-{index}" for index in range(6)),
        lambda progress, data: progress_events.append((progress, data)),
        completed.append,
    )

    assert api.max_active == 2
    assert completed[0].status == OperationStatus.SUCCEEDED
    assert completed[0].lines == [f"译:line-{index}" for index in range(6)]
    assert all("只翻译，不解释" in prompt for prompt in api.system_prompts)
    later_batch_streams = [
        data
        for _, data in progress_events
        if data.get("streaming") and data.get("batch_start") == 2
    ]
    assert later_batch_streams
    assert all(data["display_batch_start"] == 0 for data in later_batch_streams)


def test_hyphen_markers_are_cleaned_under_high_concurrency():
    config = PerformanceConfig(concurrency=8, batch_lines=1)
    config.app["target_language"] = "English"
    api = HyphenMarkerConcurrentApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []
    progress_events = []

    engine._translate(
        "\n".join(f"line-{index}" for index in range(32)),
        lambda _, data: progress_events.append(data),
        completed.append,
    )

    assert api.max_active == 8
    assert completed[0].status == OperationStatus.SUCCEEDED
    assert completed[0].lines == [f"Translation:line-{index}" for index in range(32)]
    visible_lines = [
        line
        for data in progress_events
        for key in ("preview_lines", "translated_lines")
        for line in data.get(key, [])
    ]
    assert visible_lines
    assert all("[LINE" not in line.upper() for line in visible_lines)


def test_main_translation_uses_only_capacity_left_by_background_queue():
    """主编辑器和一个后台队列公平平分全局 4 个请求槽。"""
    from src.core.queue_provider import ProviderLimiterRegistry

    config = PerformanceConfig(concurrency=4, batch_lines=1)
    config.app.update(
        {
            "queue_max_in_flight_requests": 4,
            "queue_hard_request_cap": 4,
        }
    )
    registry = ProviderLimiterRegistry()
    api = ConcurrentApi()
    engine = TranslatorEngine(config, limiter_registry=registry)
    engine.api = api

    # 模拟一个后台队列占用其两个公平份额；主界面只能同时使用自己的
    # 两个全局份额。
    limiter = engine._get_shared_limiter(config.get_api_config())
    assert limiter is not None
    limiter.register_consumer("queue:test", priority=10)
    assert limiter.try_acquire(estimated_tokens=100, consumer_id="queue:test")
    assert limiter.try_acquire(estimated_tokens=100, consumer_id="queue:test")
    completed = []
    try:
        engine._translate(
            "line-0\nline-1\nline-2",
            lambda *_: None,
            completed.append,
        )

        assert completed[0].status == OperationStatus.SUCCEEDED
        assert api.max_active == 2
        assert limiter.in_flight == 2
    finally:
        limiter.release(consumer_id="queue:test")
        limiter.release(consumer_id="queue:test")
        limiter.unregister_consumer("queue:test")


def test_small_model_mode_limits_effective_concurrency_to_one():
    """逐行模式始终串行发送，即使保存的全局设置更高。"""
    config = PerformanceConfig(concurrency=1, batch_lines=20)
    config.app.update(
        {
            "small_model_mode": True,
            "queue_max_in_flight_requests": 3,
            "queue_hard_request_cap": 3,
        }
    )
    api = ConcurrentApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []

    engine._translate(
        "\n".join(f"line-{index}" for index in range(12)),
        lambda *_: None,
        completed.append,
    )

    assert completed[0].status == OperationStatus.SUCCEEDED
    assert api.max_active == 1
    assert len(api.system_prompts) == 12


def test_main_translation_releases_fair_share_after_last_request_is_sent():
    from src.core.queue_provider import ProviderLimiterRegistry

    config = PerformanceConfig(concurrency=4, batch_lines=1)
    config.app.update(
        {
            "queue_max_in_flight_requests": 4,
            "queue_hard_request_cap": 4,
        }
    )
    registry = ProviderLimiterRegistry()
    engine = TranslatorEngine(config, limiter_registry=registry)
    engine.api = ConcurrentApi()
    limiter = engine._get_shared_limiter(config.get_api_config())
    assert limiter is not None
    demand_changes = []
    original_set_demand = limiter.set_consumer_demand

    def record_demand(consumer_id, demanding):
        demand_changes.append((consumer_id, demanding))
        original_set_demand(consumer_id, demanding)

    limiter.set_consumer_demand = record_demand

    engine._translate("line-0\nline-1\nline-2", lambda *_: None, lambda *_: None)

    assert any(
        consumer_id.startswith("main:") and demanding is False
        for consumer_id, demanding in demand_changes
    )


def test_provider_recommendation_can_reduce_concurrency():
    config = PerformanceConfig(concurrency=4, batch_lines=1)
    api = ConcurrentApi(recommended=1)
    engine = TranslatorEngine(config)
    engine.api = api

    engine._translate("a\nb\nc", lambda *_: None, lambda *_: None)

    assert api.max_active == 1


class FakeResponse:
    def __init__(self, status_code=200, chunks=(), headers=None, body=""):
        self.status_code = status_code
        self._chunks = list(chunks)
        self.headers = headers or {}
        self._body = body
        self.text = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self._body.encode()

    def iter_lines(self):
        return iter(self._chunks)


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        self.is_closed = False

    def stream(self, method, url, headers, json):
        self.requests.append(json)
        return self.responses.pop(0)

    def close(self):
        self.is_closed = True


def make_api(responses, **overrides):
    config = {
        "base_url": "https://example.invalid/v1",
        "api_key": "test-key",
        "model_name": "test-model",
        "enable_cache": False,
        "enable_batch": False,
        "api_max_attempts": 3,
        "retry_base_delay": 0,
        **overrides,
    }
    api = BaseAPI(config)
    api._current_client.close()
    fake_client = FakeClient(responses)
    api._current_client = fake_client
    return api, fake_client


def sse(content):
    payload = json.dumps({"choices": [{"delta": {"content": content}}]})
    return f"data: {payload}"


def test_official_deepseek_flash_always_disables_thinking():
    """Legacy disable_thinking=false must not bypass the mandatory switch."""
    api, client = make_api(
        [FakeResponse(chunks=[sse("译文"), "data: [DONE]"])],
        model_name="deepseek-flash",
        base_url="https://api.deepseek.com",
        provider="deepseek",
        disable_thinking=False,
    )
    try:
        api.translate_stream("原文")
        assert client.requests[0]["thinking"] == {"type": "disabled"}
    finally:
        api.close()


def test_third_party_endpoint_does_not_inherit_thinking_disable():
    api, client = make_api(
        [FakeResponse(chunks=[sse("译文"), "data: [DONE]"])], model_name="deepseek-flash"
    )
    try:
        api.translate_stream("原文")
        assert "thinking" not in client.requests[0]
    finally:
        api.close()


def test_api_retries_429_once_and_sends_system_message():
    api, client = make_api(
        [
            FakeResponse(429, headers={"retry-after": "0"}, body="busy"),
            FakeResponse(chunks=[sse("译文"), "data: [DONE]"]),
        ]
    )
    try:
        result = api.translate_stream("原文", system_prompt="翻译规则")
        metrics = api.get_performance_metrics()

        assert result == "译文"
        assert len(client.requests) == 2
        assert client.requests[0]["messages"][0] == {"role": "system", "content": "翻译规则"}
        assert client.requests[0]["stream"] is True
        assert "max_tokens" not in client.requests[0]
        assert metrics["retries"] == 1
        assert metrics["rate_limit_errors"] == 1
        assert metrics["successful_requests"] == 1
        assert api.recommended_concurrency(4) == 1
    finally:
        api.close()


def test_api_retries_empty_stream_exception_before_receiving_content(monkeypatch):
    class EmptyStreamError(Exception):
        def __str__(self):
            return ""

    class FailedStreamResponse(FakeResponse):
        def iter_lines(self):
            raise EmptyStreamError()

    api, client = make_api(
        [
            FailedStreamResponse(),
            FakeResponse(chunks=[sse("译文"), "data: [DONE]"]),
        ]
    )
    monkeypatch.setattr(api, "_recreate_client_if_safe", lambda: None)
    try:
        result = api.translate_stream("原文")
        metrics = api.get_performance_metrics()

        assert result == "译文"
        assert len(client.requests) == 2
        assert metrics["retries"] == 1
        assert metrics["successful_requests"] == 1
    finally:
        api.close()


def test_retry_after_winerror_cleans_hyphen_line_marker(monkeypatch):
    class FailedStreamResponse(FakeResponse):
        def iter_lines(self):
            raise OSError(10038, "在一个非套接字上尝试了一个操作。")

    api, client = make_api(
        [
            FailedStreamResponse(),
            FakeResponse(
                chunks=[
                    sse("[LINE-001]I gave up on indulging in sentimentality."),
                    "data: [DONE]",
                ]
            ),
        ]
    )
    monkeypatch.setattr(api, "_recreate_client_if_safe", lambda: None)
    config = PerformanceConfig(concurrency=1, batch_lines=1)
    config.app["target_language"] = "English"
    engine = TranslatorEngine(config)
    engine.api = api
    try:
        result = engine._translate_batch(["原文"], lambda *_: None, 0, 1)

        assert len(client.requests) == 2
        assert result.status == OperationStatus.SUCCEEDED
        assert result.lines == ["I gave up on indulging in sentimentality."]
    finally:
        api.close()


def test_api_names_empty_stream_exception_after_retries_are_exhausted(monkeypatch):
    class EmptyStreamError(Exception):
        def __str__(self):
            return ""

    class FailedStreamResponse(FakeResponse):
        def iter_lines(self):
            raise EmptyStreamError()

    api, _ = make_api([FailedStreamResponse(), FailedStreamResponse(), FailedStreamResponse()])
    monkeypatch.setattr(api, "_recreate_client_if_safe", lambda: None)
    try:
        with pytest.raises(TranslationRequestError, match="EmptyStreamError"):
            api.translate_stream("原文")
    finally:
        api.close()


def test_api_does_not_retry_non_retryable_http_error():
    api, client = make_api([FakeResponse(401, body="unauthorized")])
    try:
        with pytest.raises(TranslationRequestError) as exc_info:
            api.translate_stream("原文")
        assert exc_info.value.status_code == 401
        assert len(client.requests) == 1
    finally:
        api.close()


def test_split_http_timeouts_are_applied():
    api, _ = make_api([], http_connect_timeout=7, http_read_timeout=181)
    try:
        assert api._http_timeout.connect == 7
        assert api._http_timeout.read == 181
    finally:
        api.close()


# ── PERF §9.7：移除固定批次等待后的性能测试 ──────────────


class InstantApi:
    """即时完成的 Fake API：用于验证批次间不再有固定 sleep。

    每次 ``translate_stream_enhanced`` 同步完成，无延迟。
    """

    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()
        self.system_prompts = []

    def recommended_concurrency(self, configured):
        return configured

    def translate_stream_enhanced(
        self, text, callback, context, stream_id=None, system_prompt=None
    ):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.system_prompts.append(system_prompt)
        try:
            translated = []
            for line in text.splitlines():
                marker, source = line[:10], line[10:]
                translated.append(f"{marker}译:{source}")
            result = "\n".join(translated)
            callback(result)
            return result
        finally:
            with self.lock:
                self.active -= 1

    def reset_cancel(self):
        pass

    def cancel_requests(self):
        pass


def test_instant_batches_no_longer_incur_fixed_sleep():
    """§9.7：100 个即时完成 Fake 批次不再产生约 10 秒固定等待。

    旧实现 ``batch_delay=0.1`` 会让 100 批累计约 10 秒。移除后应在秒级内
    完成，耗时主要来自线程调度本身。
    """
    # 100 行，batch_lines=1 → 100 批。旧实现每批 sleep 0.1s = 10s。
    config = PerformanceConfig(concurrency=1, batch_lines=1, input_budget=12000)
    api = InstantApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []

    start = time.time()
    engine._translate(
        "\n".join(f"line-{i}" for i in range(100)),
        lambda *_: None,
        completed.append,
    )
    elapsed = time.time() - start

    assert completed[0].status == OperationStatus.SUCCEEDED
    # 100 批固定等待本应累计 ~10 秒；移除后应远低于此阈值。
    # 留出线程调度余量，5 秒已足够区分"是否仍有固定 sleep"。
    assert elapsed < 5.0, f"100 批耗时 {elapsed:.2f}s，疑似仍存在固定 sleep"


def test_run_context_constructed_once_not_per_batch():
    """§9.7：运行上下文只构造一次，glossary prompt 不按批次数重复构造。

    验证方式：``_translate_batch`` 收到的 ``system_prompt`` 在所有批次中
    为同一字符串实例（``run_context.system_prompt`` 复用），而非每批重新
    构造的新字符串。
    """
    config = PerformanceConfig(concurrency=1, batch_lines=2, input_budget=12000)
    api = InstantApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []

    engine._translate(
        "\n".join(f"line-{i}" for i in range(6)),  # 3 批
        lambda *_: None,
        completed.append,
    )

    assert completed[0].status == OperationStatus.SUCCEEDED
    # 3 批均收到 system_prompt
    assert len(api.system_prompts) == 3
    # 运行上下文复用：所有批次的 system_prompt 应为同一对象
    first_prompt = api.system_prompts[0]
    assert all(
        p is first_prompt for p in api.system_prompts
    ), "system_prompt 在批次间未复用同一实例，说明运行上下文未被共享"


def test_run_context_temperature_and_versions_reused_across_batches():
    """PERF §9.5 D2/D3：temperature / prompt_version / glossary_version 一次构造并复用。

    验证 ``_translate_batch`` 的 cache_context 中这三项在所有批次中值一致，
    且 prompt_version / glossary_version 为预期的 SHA256[:16] 哈希，
    证明它们来自 ``_translate`` 一次构造的 ``TranslationRunContext``，而非
    每批重读 api_config 和重算哈希。
    """
    import hashlib

    class ContextRecordingApi(ConcurrentApi):
        def __init__(self):
            super().__init__()
            self.contexts = []

        def translate_stream_enhanced(
            self, text, callback, context, stream_id=None, system_prompt=None
        ):
            self.contexts.append(dict(context))
            return super().translate_stream_enhanced(
                text,
                callback,
                context,
                stream_id=stream_id,
                system_prompt=system_prompt,
            )

    config = PerformanceConfig(concurrency=1, batch_lines=2, input_budget=12000)
    api = ContextRecordingApi()
    engine = TranslatorEngine(config)
    engine.api = api
    completed = []

    engine._translate(
        "\n".join(f"line-{i}" for i in range(6)),  # 3 批
        lambda *_: None,
        completed.append,
    )

    assert completed[0].status == OperationStatus.SUCCEEDED
    assert len(api.contexts) == 3

    expected_temp = config.api["temperature"]
    expected_prompt_version = hashlib.sha256(
        f"schema:{config.app.get('prompt_schema_version', 1)}\n"
        f"{config.app['translation_prompt']}".encode()
    ).hexdigest()[:16]
    expected_glossary_version = hashlib.sha256(
        config.get_glossary_prompt().encode("utf-8")
    ).hexdigest()[:16]

    for ctx in api.contexts:
        assert ctx["temperature"] == expected_temp
        assert ctx["prompt_version"] == expected_prompt_version
        assert ctx["prompt_schema_version"] == config.app.get("prompt_schema_version", 1)
        assert ctx["glossary_version"] == expected_glossary_version


def test_prompt_schema_version_changes_cache_context_even_when_prompt_is_same():
    class ContextRecordingApi(ConcurrentApi):
        def __init__(self):
            super().__init__()
            self.contexts = []

        def translate_stream_enhanced(
            self, text, callback, context, stream_id=None, system_prompt=None
        ):
            self.contexts.append(dict(context))
            return super().translate_stream_enhanced(
                text,
                callback,
                context,
                stream_id=stream_id,
                system_prompt=system_prompt,
            )

    config = PerformanceConfig(concurrency=1, batch_lines=20, input_budget=12000)
    config.app["prompt_schema_version"] = 1
    api = ContextRecordingApi()
    engine = TranslatorEngine(config)
    engine.api = api
    engine._translate("line", lambda *_: None, lambda *_: None)
    first_context = api.contexts[-1]

    config.app["prompt_schema_version"] = 2
    engine._translate("line", lambda *_: None, lambda *_: None)
    second_context = api.contexts[-1]

    assert first_context["prompt_schema_version"] == 1
    assert second_context["prompt_schema_version"] == 2
    assert first_context["prompt_version"] != second_context["prompt_version"]


def test_run_context_is_frozen_dataclass():
    """§9.5：TranslationRunContext 是不可变 dataclass。"""
    from src.core.translator import TranslationRunContext

    ctx = TranslationRunContext(
        provider="test",
        model_name="test-model",
        target_language="中文",
        base_prompt="",
        glossary_prompt="",
        system_prompt=None,
        is_hunyuan=False,
    )
    with pytest.raises(Exception):
        ctx.target_language = "English"  # type: ignore[misc]


def test_batch_plan_is_frozen_dataclass():
    """§9.6：TranslationBatchPlan 是不可变 dataclass。"""
    from src.core.translator import TranslationBatchPlan

    plan = TranslationBatchPlan(batch_id=0, start=0, end=10, estimated_input_tokens=500)
    with pytest.raises(Exception):
        plan.end = 20  # type: ignore[misc]
