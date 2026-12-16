#!/usr/bin/env python3
"""
API 抽象基类
提取 SiliconFlowAPI 和 DeepseekAPI 的公共逻辑：
- HTTP 客户端管理（连接池、重建、关闭）
- 请求头构建
- 缓存和批处理初始化
- test_connection / cancel_requests / reset_cancel
- translate / translate_stream / vision_query（含重试）
- 缓存/批处理辅助方法
"""

import json
import random
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable, Dict, Generator, List
from urllib.parse import urlsplit

import httpx

from ..application.translation_admission import (
    ADMISSION_DENIAL_MARKER,
    require_translation_admission,
    resolve_translation_admission,
    supports_thinking_disable,
)
from ..application.usage_ledger import AccountingBlocked, UsageAccountingContext
from ..config.translation_profile import normalize_openai_base_url
from ..core.smart_cache import SmartCache
from ..domain.errors import (
    CONTEXT_CAPACITY_MARKER,
    TranslationAdmissionError,
    TranslationContextCapacityError,
    TranslationRequestError,
    TranslationResponseIncomplete,
)
from ..domain.translation_policy import coerce_context_window_tokens
from ..domain.translation_runtime import (
    AdmissionDecision,
    ThinkingEvidence,
    ThinkingState,
)
from ..utils.log_sanitizer import sanitize_for_log
from ..utils.logger import get_logger
from ..utils.token_estimator import estimate_tokens
from .capacity import classify_context_capacity_failure

logger = get_logger(__name__)

# P1-5：响应正文日志的最大长度（截断后附加 ...truncated 标记）
_RESPONSE_LOG_MAX_LENGTH = 500


#: Negative markers shared with the thinking-parameter downgrade check.
_CAPACITY_NEGATIVE_MARKERS = (
    "invalid_api_key",
    "unauthorized",
    "api key",
    "content_filter",
    "insufficient_quota",
    "insufficient balance",
)


_THINKING_PARAMETER_REJECTION_MARKERS = (
    "unknown parameter",
    "unrecognized parameter",
    "unsupported parameter",
    "invalid parameter",
    "not supported",
    "unknown field",
    "extra fields not permitted",
)


def _is_thinking_parameter_rejection(status_code: int, body: str, *, sent: bool) -> bool:
    """Only an explicit 400 saying the thinking parameter is unsupported qualifies."""
    if status_code != 400 or not sent or not body:
        return False
    lowered = body.lower()
    if "thinking" not in lowered:
        return False
    if any(marker in lowered for marker in _CAPACITY_NEGATIVE_MARKERS):
        return False
    return any(marker in lowered for marker in _THINKING_PARAMETER_REJECTION_MARKERS)


def _summarize_response_body(body: str) -> str:
    """P1-5：对 HTTP 响应正文做有界摘要，避免超长 JSON 主体占满日志。

    截断到 ``_RESPONSE_LOG_MAX_LENGTH`` 字符并脱敏（API Key 等），
    超长时附加 ``...(truncated)`` 标记。
    """
    if not body:
        return ""
    if len(body) > _RESPONSE_LOG_MAX_LENGTH:
        body = body[:_RESPONSE_LOG_MAX_LENGTH] + "...(truncated)"
    return str(sanitize_for_log(body))


class BaseAPI:
    """OpenAI 兼容 API 的公共基类"""

    # 子类可覆盖的默认值
    DEFAULT_BASE_URL: str = ""
    DEFAULT_MODEL: str = ""
    DEFAULT_MAX_KEEPALIVE: int = 10
    DEFAULT_MAX_CONNECTIONS: int = 20
    DEFAULT_TIMEOUT: float = 60.0
    DEFAULT_CONNECTION_TEST_TIMEOUT: float = 30.0
    # 只有明确验证过 HTTP/2 的 provider 才开启（见 SiliconFlowAPI）。
    SUPPORTS_HTTP2: bool = False
    #: 实际请求格式能力；子类显式声明，未声明时保守为 unknown。
    TRANSLATION_CAPABILITIES: Any = None

    @property
    def translation_capabilities(self):
        """返回实际请求格式的不可变能力值（§5.2）。"""
        from src.application.translation_protocol_capabilities import (
            UNKNOWN_CAPABILITIES,
            capabilities_for_protocol,
        )

        declared = type(self).TRANSLATION_CAPABILITIES
        if declared is None:
            return UNKNOWN_CAPABILITIES
        if isinstance(declared, str):
            return capabilities_for_protocol(declared)
        return declared

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        raw_base_url = config.get("base_url", self.DEFAULT_BASE_URL)
        # Validate at the transport boundary too.  Callers can construct an
        # API directly from a file, queue task, or migration and must not be
        # able to send a Bearer token to a remote plain-HTTP endpoint.
        self.base_url = normalize_openai_base_url(raw_base_url) if raw_base_url else ""
        self.api_key = config.get("api_key", "").strip()
        self.model_name = config.get("model_name", self.DEFAULT_MODEL)
        self.temperature = config.get("temperature", 0.3)
        # Transport-level admission fallback: every public document entry has
        # the same decision even when no run snapshot was supplied.  The
        # effective (defaulted/normalized) endpoint and model are used so a
        # subclass default endpoint cannot bypass the official-host rule.
        self._admission: AdmissionDecision = resolve_translation_admission(self._identity_config())
        # Optional per-run sink; installed by the engine/queue runtime and
        # cleared at run end.  It receives safe metadata, never reasoning text.
        self._observation_sink: Callable[[ThinkingEvidence], None] | None = None
        self._cancel_event = threading.Event()
        self._current_client: httpx.Client | None = None
        # 退役实例（``retire()``）不再重建，而是拒绝后续请求。
        self._retired = False
        # 逐行/单并发模式下切到 HTTP/1.1：小模型逐行翻译会在一条连接上连续
        # 开关大量短流，打包后的 Windows exe 里 h2 在这种模式下会以
        # ConnectionTerminated / WinError 10038 中断整个连接。
        self._http2_enabled = self.SUPPORTS_HTTP2

        # R2-BUG-023：活动请求计数器和客户端锁
        # 心跳线程通过检查 _active_requests 判断是否有翻译请求正在进行，
        # 避免在流式翻译过程中关闭客户端导致连接中断。
        self._client_lock = threading.Lock()
        self._active_requests = 0

        # 每次请求的局部结果（当前只有流式 ``finish_reason``）。
        # 必须按线程隔离：同一实例被多个批次线程并发使用，放在实例上会让
        # 并发请求读到彼此的状态。
        self._request_local = threading.local()

        self._max_attempts = max(1, min(5, int(config.get("api_max_attempts", 3))))
        self._retry_base_delay = max(0.0, float(config.get("retry_base_delay", 1.0)))
        self._metrics_lock = threading.Lock()
        self._metrics = {
            "request_attempts": 0,
            "successful_requests": 0,
            "retries": 0,
            "rate_limit_errors": 0,
            "input_tokens_estimated": 0,
            "output_tokens_estimated": 0,
            "ttft_seconds": 0.0,
            "generation_seconds": 0.0,
            "request_seconds": 0.0,
        }
        self._rate_limit_pressure = 0.0
        # Batch-D: hook fired on every retryable HTTP response, before retry delay.
        # Installed by queue_scheduler to notify the shared ProviderLimiter early.
        self._on_retryable_response: Callable[[int, float | None], None] | None = None

        # HTTP 连接池配置
        http_limits = config.get("http_limits", {})
        self._max_keepalive = http_limits.get(
            "max_keepalive_connections", self.DEFAULT_MAX_KEEPALIVE
        )
        self._max_connections = http_limits.get("max_connections", self.DEFAULT_MAX_CONNECTIONS)
        legacy_timeout = float(config.get("http_timeout", self.DEFAULT_TIMEOUT))
        self._connect_timeout = float(config.get("http_connect_timeout", 10.0))
        self._read_timeout = float(config.get("http_read_timeout", legacy_timeout))
        self._write_timeout = float(config.get("http_write_timeout", 60.0))
        self._pool_timeout = float(config.get("http_pool_timeout", 10.0))
        self._timeout = self._read_timeout
        connection_test_timeout = float(
            config.get("connection_test_timeout", self.DEFAULT_CONNECTION_TEST_TIMEOUT)
        )
        self._connection_test_timeout = httpx.Timeout(
            connect=min(self._connect_timeout, connection_test_timeout),
            read=min(self._read_timeout, connection_test_timeout),
            write=min(self._write_timeout, connection_test_timeout),
            pool=min(self._pool_timeout, connection_test_timeout),
        )
        self._http_timeout = httpx.Timeout(
            connect=self._connect_timeout,
            read=self._read_timeout,
            write=self._write_timeout,
            pool=self._pool_timeout,
        )

        # 初始化持久客户端
        self._recreate_client()

        # 请求头
        self.headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self.api_key:
            self.headers["Authorization"] = f"Bearer {self.api_key}"

        # 默认关闭。主路径经 translate_document_stream / enhanced 读取缓存，
        # 翻译器完成结构、截断和取消校验后显式提交；裸 translate_stream 不缓存。
        self.enable_cache = config.get("enable_cache", False)
        if self.enable_cache:
            cc = config.get("cache_config", {})
            if not isinstance(cc, dict):
                cc = {}
            self.cache = SmartCache(
                max_entries=cc.get("max_entries", cc.get("max_memory_size", 1000)),
                ttl_hours=cc.get("ttl_hours", 24),
                cache_dir=cc.get("cache_dir"),
                namespace=f"{config.get('provider', '')}:{config.get('model_name', '')}",
            )
        else:
            self.cache = None

        self.enable_stream = config.get("enable_stream", True)
        self.stream_callbacks: Dict[str, Callable] = {}

    # ── HTTP 客户端管理 ─────────────────────────────────

    def _build_client(self) -> httpx.Client:
        """Build a fresh HTTP client without publishing it to other threads."""
        try:
            limits = httpx.Limits(
                max_keepalive_connections=self._max_keepalive,
                max_connections=self._max_connections,
            )
            return httpx.Client(timeout=self._http_timeout, limits=limits)
        except Exception as e:
            logger.error("重建HTTP客户端失败: %s", e)
            return httpx.Client(timeout=self._http_timeout)

    @staticmethod
    def _close_client(client: httpx.Client | None) -> None:
        if client is None:
            return
        try:
            client.close()
        except Exception as exc:
            logger.warning("关闭 HTTP 客户端失败: %s", exc)

    def _replace_client_locked(self) -> httpx.Client | None:
        """Atomically publish a fresh client while holding ``_client_lock``."""
        old_client = self._current_client
        self._current_client = self._build_client()
        return old_client

    def _recreate_client(self) -> None:
        """Replace the shared client atomically, then close the detached client."""
        with self._client_lock:
            if self._retired:
                return
            old_client = self._replace_client_locked()
        self._close_client(old_client)

    def _get_client(self) -> httpx.Client:
        """获取当前 HTTP 客户端。

        R2-BUG-008：不仅判断是否为 None，还要判断 is_closed。
        取消操作会关闭并置空客户端，下次请求必须重建，否则复用已关闭客户端
        会导致连续失败。

        退役实例（``retire()``）不再重建，而是抛出 ``TranslationRequestError``：
        它的运行已被 UI 丢弃，继续发请求只会消耗额度。
        """
        old_client: httpx.Client | None = None
        with self._client_lock:
            if self._retired:
                raise TranslationRequestError("API 客户端已因配置变更退役，本次请求不再发送")
            client = self._current_client
            if client is None or getattr(client, "is_closed", False):
                old_client = self._replace_client_locked()
                client = self._current_client
        self._close_client(old_client)
        assert client is not None
        return client

    @contextmanager
    def _using_client(self) -> Generator[httpx.Client, None, None]:
        """上下文管理器：跟踪活动请求，防止心跳线程关闭活动客户端。

        R2-BUG-023：翻译线程在使用客户端期间增加 _active_requests 计数，
        心跳线程通过 _recreate_client_if_safe() 检查此计数，仅在无活动请求时
        才重建客户端。这样流式翻译持续超过多个心跳周期也不会被中断。
        """
        old_client: httpx.Client | None = None
        with self._client_lock:
            if self._retired:
                raise TranslationRequestError("API 客户端已因配置变更退役，本次请求不再发送")
            client = self._current_client
            if client is None or getattr(client, "is_closed", False):
                old_client = self._replace_client_locked()
                client = self._current_client
            self._active_requests += 1
        self._close_client(old_client)
        try:
            assert client is not None
            yield client
        finally:
            with self._client_lock:
                if self._active_requests > 0:
                    self._active_requests -= 1

    def _recreate_client_if_safe(self):
        """仅在无活动请求时重建客户端（供心跳线程使用）。

        R2-BUG-023：心跳失败时如果直接关闭活动客户端，会中断正在进行的
        流式翻译。此方法检查活动请求计数，仅在没有活动请求时才重建。
        有活动请求时跳过并记录日志，等下一个心跳周期再尝试。
        """
        with self._client_lock:
            if self._retired:
                return
            if self._active_requests > 0:
                logger.debug("心跳检测到 %d 个活动请求，跳过客户端重建", self._active_requests)
                return
            old_client = self._replace_client_locked()
        self._close_client(old_client)

    def cancel_requests(self):
        """取消所有进行中的请求。

        R2-BUG-008：关闭客户端后立即置空，确保下次 _get_client() 会重建。
        旧实现只关闭不置空，_get_client() 仅判断 None，导致复用已关闭客户端。
        """
        with self._client_lock:
            self._cancel_event.set()
            client = self._current_client
            self._current_client = None
        self._close_client(client)

    def reset_cancel(self):
        """BUG-005：只重置取消标记，不承担客户端重建/丢弃职责。

        R2-BUG-008：取消时客户端已被置空，下次 _get_client() 会自动重建，
        因此此处无需重建客户端。
        """
        self._cancel_event.clear()

    def close(self):
        """BUG-005：释放 HTTP 客户端，幂等可安全多次调用。"""
        with self._client_lock:
            client = self._current_client
            self._current_client = None
        self._close_client(client)

    def retire(self) -> None:
        """永久停用此实例：关闭客户端并拒绝后续请求。幂等。

        配置变更会让引擎构造一个新的 API 实例，但此前启动的批次线程仍持有
        旧实例。旧实例若能继续重建连接，它会跑完整个运行——而 UI 早已按新
        ``run_id`` 丢弃它的进度事件，于是进度条永久静止、额度被白白消耗。
        与 ``close()`` 的区别：``close()`` 之后允许惰性重建，``retire()`` 之后
        不允许。
        """
        with self._client_lock:
            self._retired = True
            client = self._current_client
            self._current_client = None
        self._cancel_event.set()
        self._close_client(client)

    def configure_serial_transport(self, serial: bool) -> None:
        """逐行单并发运行时改用 HTTP/1.1；恢复批量并发时切回默认协议。

        小模型逐行模式会在同一条连接上连续开关成百上千条很短的流。打包后的
        Windows exe 中，h2 在这种模式下会以 ``ConnectionTerminated`` /
        ``WinError 10038`` 掉整条连接，表现为翻译中途长时间停顿后失败。
        HTTP/1.1 每个请求独立成流，不受此影响。

        不支持 HTTP/2 的 provider 上是纯 no-op。切换必然重建客户端，
        因此值未变化时不做任何事（保持幂等，避免拔掉在途连接）。
        """
        if not self.SUPPORTS_HTTP2:
            return
        target = self.SUPPORTS_HTTP2 and not serial
        with self._client_lock:
            if self._retired or self._http2_enabled == target:
                return
            self._http2_enabled = target
            old_client = self._replace_client_locked()
        self._close_client(old_client)
        logger.info(
            "HTTP 传输已切换为 %s（逐行单并发=%s）", "HTTP/2" if target else "HTTP/1.1", serial
        )

    # ── 连接测试 ────────────────────────────────────────

    def test_connection(self) -> bool:
        if not self.api_key:
            logger.warning("API密钥为空")
            return False

        def _check_once(client: httpx.Client) -> bool | None:
            try:
                # Only the response status is needed to prove that the endpoint,
                # credentials, and model are accepted.  ``Client.post`` eagerly
                # reads the generated body; some providers send HTTP 200 headers
                # first and then take more than a few seconds to finish that body.
                # This made a healthy connection look like a read timeout,
                # especially during a packaged application's cold start.
                with client.stream(
                    "POST",
                    f"{normalize_openai_base_url(self.base_url)}/chat/completions",
                    headers=self.headers,
                    json={
                        "model": self.model_name,
                        "messages": [{"role": "user", "content": "ping"}],
                        "temperature": 0.0,
                        "stream": False,
                    },
                    timeout=self._connection_test_timeout,
                ) as resp:
                    if resp.status_code == 200:
                        return True
                    if resp.status_code in (401, 403):
                        logger.error("连接失败：鉴权错误（API Key 可能无效或权限不足）")
                        return False
                    if resp.status_code == 429:
                        logger.info("已连接：触发速率限制（429）")
                        return True
                    if resp.status_code in (400, 404):
                        try:
                            resp.read()
                            body = resp.json()
                            raw = str(body.get("error") or body.get("message") or resp.text)
                        except Exception:
                            raw = resp.text
                        kw = [
                            "model",
                            "not found",
                            "unknown",
                            "invalid",
                            "unsupported",
                            "模型",
                            "不存在",
                            "未知",
                            "无效",
                            "不支持",
                            "未找到",
                        ]
                        if any(k in raw.lower() for k in kw):
                            logger.error("连接失败：模型不可用或不存在")
                            return False
                    return None
            except Exception as exc:
                logger.warning("连接测试异常: %s", exc)
                return None

        for attempt in range(2):
            # R2-BUG-023：跟踪活动请求
            with self._using_client() as client:
                result = _check_once(client)
            if result is True:
                return True
            if result is False:
                return False
            if attempt == 0:
                self._recreate_client()

        logger.error("连接测试失败：服务不可达或接口异常")
        return False

    # ── 翻译核心 ────────────────────────────────────────

    def translate(self, text: str) -> str | None:
        if not self.api_key:
            logger.warning("API密钥为空")
            return None
        return self._direct_translate(text)

    def create_auxiliary_client(self) -> "BaseAPI":
        """Independent cancellation and connection lifecycle for analysis tasks."""
        return type(self)(dict(self.config))

    def complete_auxiliary(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
        usage_context: UsageAccountingContext | None = None,
    ) -> str | None:
        client = self.create_auxiliary_client()
        try:
            return client.complete(
                prompt,
                system_prompt=system_prompt,
                temperature=temperature,
                usage_context=usage_context,
            )
        finally:
            client.close()

    def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
        usage_context: UsageAccountingContext | None = None,
    ) -> str | None:
        """One plain (non-stream) chat completion for auxiliary tasks.

        实体术语方案 §7：候选分析等辅助任务复用同一传输栈（重试、取消、
        身份校验、用量记录），但不是翻译：不写缓存、不带行号协议。
        """
        if not self.api_key:
            logger.warning("API密钥为空")
            return None
        context: Dict[str, Any] = {"temperature": temperature if temperature is not None else 0.2}
        if system_prompt:
            context["system_prompt"] = system_prompt
        return self._direct_translate(prompt, context, usage_context=usage_context)

    def _direct_translate(
        self,
        text: str,
        context: Dict[str, Any] | None = None,
        *,
        raise_errors: bool = False,
        usage_context: UsageAccountingContext | None = None,
    ) -> str | None:
        if not self.api_key:
            logger.warning("API密钥为空")
            return None
        if self._cancel_event.is_set():
            return None
        self._require_request_identity(context)

        # Bind once for this logical request, including all transport retries.
        # A cancelled request may outlive its run and the API's next sink.
        self._request_local.observation_sink = self._observation_sink
        self._reset_response_metadata()
        self._request_local.thinking_downgraded = False
        context = context or {}
        messages = []
        if context.get("system_prompt"):
            messages.append({"role": "system", "content": context["system_prompt"]})
        messages.append({"role": "user", "content": text})
        base_request_data = {
            "model": context.get("model", self.model_name),
            "messages": messages,
            "temperature": context.get("temperature", self.temperature),
            "stream": False,
        }
        input_tokens = estimate_tokens((context.get("system_prompt") or "") + "\n" + text)
        physical_attempt_no = 0

        for attempt in range(self._max_attempts + 1):
            if self._cancel_event.is_set():
                return None
            # The extra iteration exists only for the one-time thinking
            # parameter downgrade; ordinary retries obey max_attempts.
            if attempt >= self._max_attempts and not getattr(
                self._request_local, "thinking_downgraded", False
            ):
                break
            self._reset_response_metadata()
            self._record_attempt(input_tokens)
            thinking_fields = (
                {}
                if getattr(self._request_local, "thinking_downgraded", False)
                else self._thinking_request_fields()
            )
            self._notify_request_started(thinking_fields)
            output_fields = self._output_request_fields()
            if usage_context and usage_context.budget_mode == "strict" and not output_fields:
                cap = self.config.get("max_output_tokens")
                parameter = self.config.get("output_token_parameter", "max_tokens")
                if (
                    type(cap) is int
                    and cap > 0
                    and parameter in ("max_tokens", "max_completion_tokens")
                ):
                    output_fields = {parameter: cap}
            request_data = {**base_request_data, **output_fields, **thinking_fields}
            usage_attempt = None
            try:
                self._require_request_identity(context)
                output_cap = request_data.get(
                    "max_tokens", request_data.get("max_completion_tokens")
                )
                if usage_context is not None:
                    physical_attempt_no += 1
                    usage_attempt = usage_context.begin_physical_attempt(
                        physical_attempt_no,
                        input_tokens=input_tokens,
                        max_output_tokens=self._reservation_cap(
                            usage_context, output_cap, input_tokens
                        ),
                    )
                    if self._cancel_event.is_set():
                        usage_context.release(usage_attempt)
                        return None
                    usage_context.mark_sent(usage_attempt)

                def settle(usage_value: object, output_text: str) -> None:
                    nonlocal usage_attempt
                    if usage_context is not None and usage_attempt is not None:
                        usage_context.complete_with_usage(
                            usage_attempt,
                            usage_value,
                            estimated_input_tokens=input_tokens,
                            estimated_output_tokens=estimate_tokens(output_text or ""),
                        )
                        usage_attempt = None

                # R2-BUG-023：跟踪活动请求
                with self._using_client() as client:
                    resp = client.post(
                        f"{normalize_openai_base_url(self.base_url)}/chat/completions",
                        headers=self.headers,
                        json=request_data,
                    )
                    if resp.status_code == 200:
                        result = resp.json()
                        self._capture_response_metadata(result)
                        self._request_local.metadata["stream_complete"] = True
                        if result.get("choices"):
                            message = result["choices"][0].get("message") or {}
                            self._record_reasoning_presence(message.get("reasoning_content"))
                            content = message.get("content")
                            settle(self._request_local.metadata.get("usage"), str(content or ""))
                            return content
                        settle(self._request_local.metadata.get("usage"), "")
                    else:
                        # P1-5：响应正文走有界摘要，避免超长 JSON 占满日志
                        logger.error(
                            "API请求失败: %s - %s",
                            resp.status_code,
                            _summarize_response_body(resp.text),
                        )
                        capacity = classify_context_capacity_failure(
                            resp.status_code, resp.text, request_profile=self._identity_config()
                        )
                        if capacity is not None:
                            settle(None, "")
                            raise TranslationContextCapacityError(
                                f"{CONTEXT_CAPACITY_MARKER}API 请求超出模型上下文容量 "
                                f"(HTTP {resp.status_code})",
                                status_code=resp.status_code,
                                capacity_evidence_code=capacity.code,
                            )
                        if not getattr(
                            self._request_local, "thinking_downgraded", False
                        ) and _is_thinking_parameter_rejection(
                            resp.status_code,
                            resp.text,
                            sent=bool(thinking_fields),
                        ):
                            self._request_local.thinking_downgraded = True
                            request_id = str(self._request_local.metadata.get("request_id") or "")
                            self._notify_thinking_evidence(
                                ThinkingEvidence(
                                    state=ThinkingState.UNSUPPORTED,
                                    evidence_code="thinking_parameter_rejected",
                                    request_id=request_id,
                                )
                            )
                            self._refresh_output_after_thinking_rejection()
                            logger.warning("服务不支持关闭思考参数，移除该参数后兼容重试一次")
                            settle(None, "")
                            continue
                        retryable = self._is_retryable_status(resp.status_code)
                        retry_after = self._response_retry_after(resp)
                        if retryable and attempt < self._max_attempts - 1:
                            settle(None, "")
                            self._record_retry(rate_limited=resp.status_code == 429)
                            self._notify_retryable_response(resp.status_code, retry_after)
                            self._cancel_event.wait(self._retry_delay(attempt, resp))
                            continue
                        if resp.status_code == 429:
                            self._record_rate_limit()
                        settle(None, "")
                        if raise_errors:
                            raise TranslationRequestError(
                                f"API 请求失败：HTTP {resp.status_code}",
                                status_code=resp.status_code,
                                retry_after_seconds=(
                                    retry_after if resp.status_code == 429 else None
                                ),
                            )
                        return None
            except AccountingBlocked as exc:
                if usage_context is not None:
                    usage_context.release(usage_attempt)
                raise TranslationRequestError(str(exc)) from exc
            except TranslationRequestError:
                raise
            except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
                if usage_context is not None and usage_attempt is not None:
                    usage_context.complete_unknown(usage_attempt, meter_source="transport_failure")
                    usage_attempt = None
                if self._cancel_event.is_set():
                    return None
                if attempt < self._max_attempts - 1:
                    self._record_retry()
                    self._notify_retryable_response(0, None)
                    self._recreate_client_if_safe()
                    self._cancel_event.wait(self._retry_delay(attempt))
                    continue
                if raise_errors:
                    raise TranslationRequestError("API 连接失败") from exc
                return None
            except Exception as e:
                if usage_context is not None and usage_attempt is not None:
                    usage_context.complete_unknown(usage_attempt, meter_source="request_failure")
                    usage_attempt = None
                if not self._cancel_event.is_set():
                    logger.error("翻译请求失败: %s", e)
                    if raise_errors:
                        raise TranslationRequestError(f"API 请求失败：{e}") from e
                return None
        return None

    # ── 流式翻译 ────────────────────────────────────────

    @staticmethod
    def _is_retryable_status(status_code: int) -> bool:
        return status_code in (408, 425, 429) or 500 <= status_code <= 599

    @staticmethod
    def _response_retry_after(response) -> float | None:
        raw = response.headers.get("retry-after")
        if raw:
            try:
                return max(0.0, min(60.0, float(raw)))
            except ValueError:
                pass
        return None

    def _notify_retryable_response(self, status_code: int, retry_after: float | None) -> None:
        hook = self._on_retryable_response
        if hook is not None:
            try:
                hook(status_code, retry_after)
            except Exception:  # noqa: BLE001 - limiter diagnostics cannot break requests
                pass

    def _retry_delay(self, attempt: int, response=None) -> float:
        if response is not None:
            retry_after = response.headers.get("retry-after")
            if retry_after:
                try:
                    return min(30.0, max(0.0, float(retry_after)))
                except ValueError:
                    pass
        base = min(20.0, self._retry_base_delay * (2**attempt))
        # Batch-D: ±10% jitter prevents thundering-herd retry synchronisation
        jitter = random.uniform(-0.1, 0.1) * base
        return max(0.0, base + jitter)

    def _record_attempt(self, input_tokens: int) -> None:
        with self._metrics_lock:
            self._metrics["request_attempts"] += 1
            self._metrics["input_tokens_estimated"] += input_tokens

    def _record_retry(self, *, rate_limited: bool = False) -> None:
        with self._metrics_lock:
            self._metrics["retries"] += 1
            if rate_limited:
                self._metrics["rate_limit_errors"] += 1
                self._rate_limit_pressure = min(8.0, self._rate_limit_pressure + 1.0)

    def _record_rate_limit(self) -> None:
        with self._metrics_lock:
            self._metrics["rate_limit_errors"] += 1
            self._rate_limit_pressure = min(8.0, self._rate_limit_pressure + 1.0)

    def _record_success(
        self, *, started_at: float, first_token_at: float, output_text: str
    ) -> None:
        finished_at = time.perf_counter()
        output_tokens = estimate_tokens(output_text)
        with self._metrics_lock:
            self._metrics["successful_requests"] += 1
            self._metrics["output_tokens_estimated"] += output_tokens
            self._metrics["ttft_seconds"] += max(0.0, first_token_at - started_at)
            self._metrics["generation_seconds"] += max(0.0, finished_at - first_token_at)
            self._metrics["request_seconds"] += max(0.0, finished_at - started_at)
            self._rate_limit_pressure = max(0.0, self._rate_limit_pressure - 0.25)

    def recommended_concurrency(self, configured: int) -> int:
        """Reduce new request fan-out while the provider is returning 429s."""
        with self._metrics_lock:
            pressure = self._rate_limit_pressure
        if pressure >= 0.5:
            return 1
        return max(1, configured)

    def recommended_input_budget(self, configured: int) -> int:
        """Use a smaller next-run batch budget after token/rate pressure."""
        with self._metrics_lock:
            pressure = self._rate_limit_pressure
        return max(512, int(configured * 0.75)) if pressure >= 0.5 else configured

    def set_on_retryable_response(self, hook: Callable[[int, float | None], None] | None) -> None:
        """Batch-D: Set a hook called before every internal transport retry.

        Called BEFORE the internal retry delay with
        ``(status_code: int, retry_after_seconds: float | None)``.
        ``status_code == 0`` means a network/timeout exception (no HTTP status).
        Final failures are raised with status/Retry-After for the caller to
        report separately; they do not increment the internal retry count.
        Pass ``None`` to clear.
        """
        self._on_retryable_response = hook

    def last_request_metadata(self) -> Dict[str, Any]:
        """Return a copy of this thread's request metadata (never another stream's)."""
        return dict(getattr(self._request_local, "metadata", {}))

    def _reset_response_metadata(self) -> None:
        self._request_local.last_finish_reason = None
        self._request_local.metadata = {
            "usage": None,
            "from_cache": False,
            "stream_complete": False,
            "max_tokens": getattr(self._request_local, "output_token_limit", None),
            "request_id": uuid.uuid4().hex[:12],
            "reasoning_observed": False,
            "reasoning_tokens": None,
            "thinking_disable_sent": False,
        }

    def _capture_response_metadata(self, data: Dict[str, Any]) -> None:
        usage = data.get("usage")
        if isinstance(usage, dict):
            self._request_local.metadata["usage"] = usage
            details = usage.get("completion_tokens_details")
            if isinstance(details, dict):
                raw_tokens = details.get("reasoning_tokens")
                if (
                    isinstance(raw_tokens, int)
                    and not isinstance(raw_tokens, bool)
                    and raw_tokens >= 0
                ):
                    self._request_local.metadata["reasoning_tokens"] = raw_tokens
                    if raw_tokens > 0:
                        self._notify_thinking_evidence(
                            ThinkingEvidence(
                                state=(
                                    ThinkingState.INEFFECTIVE
                                    if supports_thinking_disable(self._identity_config())
                                    else ThinkingState.UNKNOWN
                                ),
                                evidence_code="reasoning_tokens_positive",
                                request_id=str(self._request_local.metadata["request_id"]),
                            )
                        )
        choices = data.get("choices") or []
        if choices:
            reason = choices[0].get("finish_reason")
            if isinstance(reason, str) and reason:
                self._request_local.last_finish_reason = reason
                self._request_local.metadata["finish_reason"] = reason
                self._request_local.metadata["stream_complete"] = True

    def set_translation_observation_sink(
        self, sink: Callable[[ThinkingEvidence], None] | None
    ) -> None:
        """Install/clear the per-run thinking observation sink.

        Each request captures this sink before sending and retains its owner
        through retries. Replacing it cannot redirect late response evidence.
        """
        self._observation_sink = sink

    def _notify_thinking_evidence(self, evidence: ThinkingEvidence) -> None:
        sink = getattr(self._request_local, "observation_sink", None)
        if sink is None:
            return
        try:
            sink(evidence)
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break translation
            logger.debug("思考状态观测回调失败: %s", exc)

    def _identity_config(self) -> Dict[str, Any]:
        """Effective identity fields for admission/capability decisions."""
        identity = dict(self.config)
        identity["base_url"] = self.base_url
        identity["model_name"] = self.model_name
        return identity

    def _require_request_identity(
        self, context: Dict[str, Any] | None = None, *, expected_digest: str | None = None
    ) -> AdmissionDecision:
        """Guard the effective request identity before cache and every send.

        Model overrides require a new transport/run, so request formatting,
        thinking capabilities and cache identity cannot disagree. Pro itself
        is allowed; only a changed run identity is rejected.
        """
        identity = self._identity_config()
        if not self.enable_stream and context is not None and "model" in context:
            identity["model_name"] = context["model"]
        actual = resolve_translation_admission(identity)
        require_translation_admission(actual)
        if actual.identity_digest != self._admission.identity_digest or (
            expected_digest is not None and actual.identity_digest != expected_digest
        ):
            raise TranslationAdmissionError(
                f"{ADMISSION_DENIAL_MARKER}端点或模型身份在运行期间发生变化，请重新开始翻译任务。",
                reason_code="identity_changed",
                source=actual.source.value,
                policy_version=actual.version,
            )
        return actual

    def _notify_request_started(self, thinking_fields: Dict[str, Any]) -> None:
        """Announce a real HTTP request (never a cache replay) to the sink.

        Review §1.1 requires a non-blocking "may be slow" reminder whenever a
        service cannot confirm that thinking is disabled, even if the model
        may not reason at all.  The reminder is emitted once per run/attempt,
        never blocks, and is not emitted for cache replays.
        """
        sent = thinking_fields.get("thinking") == {"type": "disabled"}
        self._request_local.metadata["thinking_disable_sent"] = sent
        state = ThinkingState.OFF_REQUESTED if sent else ThinkingState.UNSUPPORTED
        self._notify_thinking_evidence(
            ThinkingEvidence(
                state=state,
                evidence_code="request_started",
                request_id=str(self._request_local.metadata.get("request_id") or ""),
                warning_message=self._admission.warning_message,
            )
        )

    def _refresh_output_after_thinking_rejection(self) -> None:
        """Rebuild the next request quota after recording negative evidence."""
        refresh = getattr(self._request_local, "refresh_output_token_limit", None)
        if refresh is not None:
            self._request_local.output_token_limit = coerce_context_window_tokens(refresh())

    def _record_reasoning_presence(self, reasoning_content: object) -> None:
        """Detect reasoning presence without storing or logging any text."""
        if not isinstance(reasoning_content, str) or not reasoning_content.strip():
            return
        self._request_local.metadata["reasoning_observed"] = True
        request_id = str(self._request_local.metadata.get("request_id") or "")
        state = (
            ThinkingState.INEFFECTIVE
            if supports_thinking_disable(self._identity_config())
            else ThinkingState.UNKNOWN
        )
        self._notify_thinking_evidence(
            ThinkingEvidence(
                state=state,
                evidence_code="reasoning_content_nonempty",
                request_id=request_id,
            )
        )

    def _thinking_request_fields(self) -> Dict[str, Any]:
        """Send the verified disable switch; legacy config cannot bypass it."""
        if supports_thinking_disable(self._identity_config()):
            return {"thinking": {"type": "disabled"}}
        return {}

    @staticmethod
    def _reservation_cap(
        usage_context: UsageAccountingContext, output_cap: object, input_tokens: int
    ) -> int:
        if isinstance(output_cap, int) and output_cap > 0:
            return output_cap
        if usage_context.budget_mode == "strict":
            raise AccountingBlocked(
                "no_output_limit", "严格预算模式需要明确的输出上限，请求未发送。"
            )
        return max(512, input_tokens * 2)

    def _output_request_fields(self) -> Dict[str, Any]:
        limit = getattr(self._request_local, "output_token_limit", None)
        if limit is None:
            return {}
        field = self.config.get("output_token_parameter", "max_tokens")
        if field not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("不支持的输出额度参数")
        return {field: limit}

    def translate_document_stream(
        self,
        text: str,
        callback: Callable[[str], None] | None,
        context: Dict[str, Any],
        *,
        system_prompt: str | None = None,
        output_token_limit: int | None = None,
        expected_identity_digest: str | None = None,
        refresh_output_token_limit: Callable[[], int | None] | None = None,
        usage_context: UsageAccountingContext | None = None,
    ) -> str | None:
        """Document transport; only the translator may approve cache writes.

        Admission is checked before *any* cache query.  When a run snapshot is
        supplied, a different endpoint/model digest terminates the stale run
        instead of reusing an old ``allow`` for a new identity.
        """
        self._require_request_identity(context, expected_digest=expected_identity_digest)
        self._request_local.output_token_limit = coerce_context_window_tokens(output_token_limit)
        self._request_local.refresh_output_token_limit = refresh_output_token_limit
        self._request_local.document_request = True
        try:
            return self.translate_stream_enhanced(
                text,
                callback,
                context,
                system_prompt=system_prompt,
                usage_context=usage_context,
            )
        finally:
            self._request_local.output_token_limit = None
            self._request_local.refresh_output_token_limit = None
            self._request_local.document_request = False

    def commit_translation_cache(self, text: str, result: str, context: Dict[str, Any]) -> None:
        if self.cache and result and not self._cancel_event.is_set():
            self.cache.set(text, result, context)

    def invalidate_translation_cache(self, text: str, context: Dict[str, Any]) -> None:
        if self.cache:
            self.cache.delete(text, context)

    def last_finish_reason(self) -> str | None:
        """返回**本线程上次**流式请求的 ``finish_reason``。

        实现指南 §5.1/§6.1：超长请求的截断（``finish_reason == "length"``）必须
        作为结构化信息传给结果判断，不能仅凭 HTTP 成功宣告整批成功。

        该值按线程保存：同一 API 实例会被多个批次线程并发使用，把
        ``last_finish_reason`` 放在实例上会让并发请求互相读取对方的状态。
        """
        return getattr(self._request_local, "last_finish_reason", None)

    def translate_stream_enhanced(
        self,
        text: str,
        callback: Callable[[str], None] | None = None,
        context: Dict[str, Any] | None = None,
        stream_id: str | None = None,
        system_prompt: str | None = None,
        usage_context: UsageAccountingContext | None = None,
    ) -> str | None:
        # Admission precedes every cache lookup/replay, including hit paths.
        self._require_request_identity(context)
        self._reset_response_metadata()
        if self.cache:
            cached = self.cache.get(text, context)
            if cached:
                if usage_context is not None:
                    usage_context.record_cache_hit()
                self._request_local.metadata.update(
                    from_cache=True, stream_complete=True, finish_reason="stop"
                )
                self._request_local.last_finish_reason = "stop"
                if callback:
                    # 缓存命中应在返回前同步回放，避免后台回调在任务已经
                    # 完成后继续修改 UI。
                    callback(cached)
                return cached
        if not self.enable_stream:
            direct_context = dict(context or {})
            direct_context["system_prompt"] = system_prompt
            result = self._direct_translate(
                text,
                direct_context,
                raise_errors=getattr(self._request_local, "document_request", False),
                usage_context=usage_context,
            )
            if callback and result:
                callback(result)
            return result
        if stream_id and callback:
            self.stream_callbacks[stream_id] = callback
        try:
            result = self.translate_stream(
                text,
                callback,
                system_prompt=system_prompt,
                usage_context=usage_context,
            )
            # The caller validates alignment and truncation before committing.
            return result
        finally:
            if stream_id:
                self.stream_callbacks.pop(stream_id, None)

    def translate_stream(
        self,
        text: str,
        callback: Callable[[str], None] | None = None,
        system_prompt: str | None = None,
        *,
        usage_context: UsageAccountingContext | None = None,
    ) -> str | None:
        if self._cancel_event.is_set():
            return None
        self._require_request_identity()

        self._request_local.observation_sink = self._observation_sink
        # 每次请求开始清空本线程的截断标记，避免上一次请求的状态泄漏到本次。
        self._reset_response_metadata()
        self._request_local.thinking_downgraded = False
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": text})
        input_tokens = estimate_tokens((system_prompt or "") + "\n" + text)
        physical_attempt_no = 0
        usage_attempt = None

        def settle(usage_value: object, output_text: str) -> None:
            nonlocal usage_attempt
            if usage_context is not None and usage_attempt is not None:
                usage_context.complete_with_usage(
                    usage_attempt,
                    usage_value,
                    estimated_input_tokens=input_tokens,
                    estimated_output_tokens=estimate_tokens(output_text or ""),
                )
                usage_attempt = None

        def settle_unknown(meter_source: str) -> None:
            nonlocal usage_attempt
            if usage_context is not None and usage_attempt is not None:
                usage_context.complete_unknown(usage_attempt, meter_source=meter_source)
                usage_attempt = None

        for attempt in range(self._max_attempts + 1):
            # The extra iteration exists only for the one-time thinking
            # parameter downgrade; ordinary retries still obey max_attempts.
            if attempt >= self._max_attempts and not getattr(
                self._request_local, "thinking_downgraded", False
            ):
                break
            started_at = time.perf_counter()
            first_token_at = None
            content_parts: List[str] = []
            usage_attempt = None
            self._reset_response_metadata()
            self._record_attempt(input_tokens)
            try:
                # R2-BUG-023：使用 _using_client 跟踪活动请求，
                # 防止心跳线程在流式翻译期间关闭客户端
                with self._using_client() as client:
                    if self._cancel_event.is_set():
                        return None

                    thinking_fields = (
                        {}
                        if getattr(self._request_local, "thinking_downgraded", False)
                        else self._thinking_request_fields()
                    )
                    self._require_request_identity()
                    self._notify_request_started(thinking_fields)
                    output_fields = self._output_request_fields()
                    output_cap = output_fields.get(
                        "max_tokens", output_fields.get("max_completion_tokens")
                    )
                    if usage_context is not None:
                        physical_attempt_no += 1
                        usage_attempt = usage_context.begin_physical_attempt(
                            physical_attempt_no,
                            input_tokens=input_tokens,
                            max_output_tokens=self._reservation_cap(
                                usage_context, output_cap, input_tokens
                            ),
                        )
                        if self._cancel_event.is_set():
                            usage_context.release(usage_attempt)
                            return None
                        usage_context.mark_sent(usage_attempt)
                    with client.stream(
                        "POST",
                        f"{normalize_openai_base_url(self.base_url)}/chat/completions",
                        headers=self.headers,
                        json={
                            "model": self.model_name,
                            "messages": messages,
                            "temperature": self.temperature,
                            "stream": True,
                            **output_fields,
                            **(
                                {"stream_options": {"include_usage": True}}
                                if self.config.get(
                                    "stream_include_usage",
                                    urlsplit(self.base_url).hostname == "api.deepseek.com",
                                )
                                else {}
                            ),
                            **thinking_fields,
                        },
                    ) as response:
                        if response.status_code != 200:
                            response.read()
                            status_code = response.status_code
                            capacity = classify_context_capacity_failure(
                                status_code, response.text, request_profile=self._identity_config()
                            )
                            if capacity is not None:
                                settle(None, "")
                                raise TranslationContextCapacityError(
                                    f"{CONTEXT_CAPACITY_MARKER}API 请求超出模型上下文容量 "
                                    f"(HTTP {status_code})",
                                    status_code=status_code,
                                    capacity_evidence_code=capacity.code,
                                )
                            if not getattr(
                                self._request_local, "thinking_downgraded", False
                            ) and _is_thinking_parameter_rejection(
                                status_code,
                                response.text,
                                sent=bool(thinking_fields),
                            ):
                                # Bounded compatibility downgrade: only an
                                # explicit "thinking parameter unsupported"
                                # rejection, never a generic 400/auth/quota.
                                self._request_local.thinking_downgraded = True
                                request_id = str(
                                    self._request_local.metadata.get("request_id") or ""
                                )
                                self._notify_thinking_evidence(
                                    ThinkingEvidence(
                                        state=ThinkingState.UNSUPPORTED,
                                        evidence_code="thinking_parameter_rejected",
                                        request_id=request_id,
                                    )
                                )
                                self._refresh_output_after_thinking_rejection()
                                logger.warning("服务不支持关闭思考参数，移除该参数后兼容重试一次")
                                settle(None, "")
                                continue
                            rate_limited = status_code == 429
                            retry_after_seconds = self._response_retry_after(response)
                            if (
                                self._is_retryable_status(status_code)
                                and attempt < self._max_attempts - 1
                            ):
                                settle(None, "")
                                self._record_retry(rate_limited=rate_limited)
                                self._notify_retryable_response(status_code, retry_after_seconds)
                                delay = self._retry_delay(attempt, response)
                                logger.warning(
                                    "流式请求失败 (HTTP %s)，%.1f 秒后重试 (%s/%s)",
                                    status_code,
                                    delay,
                                    attempt + 1,
                                    self._max_attempts,
                                )
                                self._cancel_event.wait(delay)
                                continue
                            if rate_limited:
                                self._record_rate_limit()
                            # P1-5：响应正文走有界摘要 + 脱敏，用于异常消息
                            body = _summarize_response_body(response.text)
                            settle(None, "")
                            # 队列并发优化（§8.2）：把 Retry-After 透传给上层
                            # 共享 ProviderLimiter，使其在 Provider 范围统一 cooldown。
                            raise TranslationRequestError(
                                f"API 请求失败 (HTTP {status_code}): {body}",
                                status_code=status_code,
                                retry_after_seconds=(retry_after_seconds if rate_limited else None),
                            )

                        # PERF-001：用列表累积避免字符串拼接 O(n²)
                        for line in response.iter_lines():
                            if self._cancel_event.is_set():
                                settle_unknown("cancelled_after_send")
                                return None
                            if line.startswith("data: "):
                                data_str = line[6:]
                                if data_str.strip() == "[DONE]":
                                    self._request_local.metadata["stream_complete"] = True
                                    break
                                try:
                                    data = json.loads(data_str)
                                    self._capture_response_metadata(data)
                                    choices = data.get("choices", [])
                                    if choices:
                                        choice = choices[0]
                                        # 只在本次请求内记录，供上层（translator）
                                        # 判断是否被输出容量截断。
                                        finish_reason = choice.get("finish_reason")
                                        if isinstance(finish_reason, str) and finish_reason:
                                            self._request_local.last_finish_reason = finish_reason
                                        delta = choice.get("delta", {})
                                        self._record_reasoning_presence(
                                            delta.get("reasoning_content")
                                        )
                                        content = delta.get("content", "")
                                        if content:
                                            if first_token_at is None:
                                                first_token_at = time.perf_counter()
                                            content_parts.append(content)
                                            if callback:
                                                callback(content)
                                except json.JSONDecodeError:
                                    continue
                        result = "".join(content_parts)
                        if self.last_finish_reason() == "content_filter":
                            settle(self._request_local.metadata.get("usage"), result)
                            raise TranslationRequestError(
                                "服务商拒绝输出译文（content_filter），请检查内容或更换模型"
                            )
                        if not result:
                            settle(self._request_local.metadata.get("usage"), "")
                            if attempt < self._max_attempts - 1:
                                self._record_retry()
                                self._cancel_event.wait(self._retry_delay(attempt))
                                continue
                            raise TranslationResponseIncomplete("API 未返回任何翻译内容")
                        self._record_success(
                            started_at=started_at,
                            first_token_at=first_token_at or time.perf_counter(),
                            output_text=result,
                        )
                        settle(self._request_local.metadata.get("usage"), result)
                        return result

            except AccountingBlocked as exc:
                if usage_context is not None and usage_attempt is not None:
                    usage_context.release(usage_attempt)
                    usage_attempt = None
                raise TranslationRequestError(str(exc)) from exc
            except TranslationRequestError:
                if usage_context is not None and usage_attempt is not None:
                    usage_context.complete_unknown(usage_attempt, meter_source="request_error")
                    usage_attempt = None
                raise
            except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as e:
                settle_unknown("transport_failure")
                if self._cancel_event.is_set():
                    return None
                # 已产生内容时不重试，避免把同一批译文重复回放到 UI。
                if not content_parts and attempt < self._max_attempts - 1:
                    self._record_retry()
                    # Batch-D: notify shared limiter (status_code=0 means timeout/network)
                    _net_hook = self._on_retryable_response
                    if _net_hook is not None:
                        try:
                            _net_hook(0, None)
                        except Exception:
                            pass
                    self._recreate_client_if_safe()
                    delay = self._retry_delay(attempt)
                    logger.warning(
                        "网络请求失败: %s，%.1f 秒后重试 (%s/%s)",
                        e,
                        delay,
                        attempt + 1,
                        self._max_attempts,
                    )
                    self._cancel_event.wait(delay)
                    continue
                raise TranslationRequestError(f"网络请求失败: {e}") from e
            except Exception as e:
                settle_unknown("stream_failure")
                if self._cancel_event.is_set():
                    return None
                detail = str(e).strip() or e.__class__.__name__
                # 部分 HTTP/2/代理异常不会被 httpx 归类为 NetworkError，
                # 甚至没有错误文本。尚未收到内容时可安全重放整个请求。
                if not content_parts and attempt < self._max_attempts - 1:
                    self._record_retry()
                    self._recreate_client_if_safe()
                    delay = self._retry_delay(attempt)
                    logger.warning(
                        "流式读取失败: %s，%.1f 秒后重试 (%s/%s)",
                        detail,
                        delay,
                        attempt + 1,
                        self._max_attempts,
                    )
                    self._cancel_event.wait(delay)
                    continue
                raise TranslationRequestError(f"流式翻译异常: {detail}") from e
        raise TranslationRequestError("API 重试耗尽")

    # ── 视觉查询 ────────────────────────────────────────

    def vision_query(
        self,
        image_base64: str,
        mime_type: str,
        prompt: str,
        model_override: str | None = None,
    ) -> str | None:
        if not self.api_key:
            logger.warning("API密钥为空")
            return None
        if self._cancel_event.is_set():
            return None
        try:
            # R2-BUG-023：跟踪活动请求
            with self._using_client() as client:
                if self._cancel_event.is_set():
                    return None
                messages = [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime_type};base64,{image_base64}"},
                            },
                        ],
                    }
                ]
                request_data = {
                    "model": model_override or self.model_name,
                    "messages": messages,
                    "temperature": 0.3,
                    "stream": False,
                }
                resp = client.post(
                    f"{normalize_openai_base_url(self.base_url)}/chat/completions",
                    headers=self.headers,
                    json=request_data,
                )
                if resp.status_code == 200:
                    result = resp.json()
                    if result.get("choices"):
                        return result["choices"][0]["message"]["content"]
                else:
                    # P1-5：响应正文走有界摘要
                    logger.error(
                        "视觉查询失败: %s - %s",
                        resp.status_code,
                        _summarize_response_body(resp.text),
                    )
        except Exception as e:
            if not self._cancel_event.is_set():
                logger.error("视觉查询请求失败: %s", e)
        return None

    # ── 缓存辅助 ──────────────────────────────────────

    def translate_with_cache(self, text: str, context: Dict[str, Any] | None = None) -> str | None:
        self._require_request_identity(context)
        if self.cache:
            cached = self.cache.get(text, context)
            if cached:
                return cached
        result = self.translate(text)
        if result and self.cache:
            self.cache.set(text, result, context)
        return result

    def _simulate_stream_output(
        self, text: str, callback: Callable[[str], None], chunk_size: int = 3, delay: float = 0.05
    ):
        def worker():
            for i in range(0, len(text), chunk_size):
                if self._cancel_event.is_set():
                    break
                callback(text[i : i + chunk_size])
                time.sleep(delay)

        threading.Thread(target=worker, daemon=True).start()

    def cancel_stream(self, stream_id: str):
        self.stream_callbacks.pop(stream_id, None)

    def get_cache_stats(self) -> Dict[str, Any]:
        return self.cache.get_stats() if self.cache else {}

    def clear_cache(self):
        if self.cache:
            self.cache.clear_all()

    def optimize_cache(self):
        if self.cache:
            self.cache.optimize_cache()

    def get_enhanced_stats(self) -> Dict[str, Any]:
        stats = {
            "cache_enabled": self.enable_cache,
            "stream_enabled": self.enable_stream,
            "active_streams": len(self.stream_callbacks),
        }
        if self.cache:
            stats["cache_stats"] = self.get_cache_stats()
        stats["performance"] = self.get_performance_metrics()
        return stats

    def get_performance_metrics(self) -> Dict[str, Any]:
        with self._metrics_lock:
            metrics = dict(self._metrics)
            pressure = self._rate_limit_pressure
        successes = metrics["successful_requests"]
        generation_seconds = metrics["generation_seconds"]
        metrics["average_ttft_seconds"] = metrics["ttft_seconds"] / successes if successes else 0.0
        metrics["average_request_seconds"] = (
            metrics["request_seconds"] / successes if successes else 0.0
        )
        metrics["output_tokens_per_second"] = (
            metrics["output_tokens_estimated"] / generation_seconds
            if generation_seconds > 0
            else 0.0
        )
        metrics["rate_limit_pressure"] = pressure
        return metrics
