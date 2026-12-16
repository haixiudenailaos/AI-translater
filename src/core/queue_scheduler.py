#!/usr/bin/env python3
"""队列翻译全局公平调度器（队列翻译并发优化阶段 2-4）。

职责（见 QUEUE_TRANSLATION_CONCURRENCY_OPTIMIZATION_PLAN.md §5-§10）：
- ``QueueTranslationCoordinator`` 是任务状态、批次状态和写回顺序的唯一修改者。
- Worker 只接收不可变 ``BatchJob``，返回不可变 ``BatchOutcome``，不修改任务、不调用 Tk。
- 全局只有一个 ``ThreadPoolExecutor(max_workers=hard_cap)``，不存在两层并发乘法。
- 调度策略：round-robin 第一轮（每任务最多 1 槽位）+ 空闲槽位借用（单大任务独享剩余）。
- ``attempt_id`` 隔离：取消/重启后旧 attempt 的 Outcome 一律丢弃。
- 429/``Retry-After``/RPM/TPM/AIMD 由共享 ``ProviderLimiter`` 统一决策（阶段 3）。
- 批次成功后 generation/debounce 单飞原子保存（阶段 4）。
- UI 只消费不可变 ``QueueSnapshot``，工作线程零 Tk 调用（阶段 4）。

线程模型（§5.1）：
- Tk 主线程：发送命令、渲染快照。
- Coordinator 线程：状态机、调度、结果应用、检查点调度。
- Executor 工作线程：执行 ``BatchJob``，返回 ``BatchOutcome``。
- Checkpoint 线程：串行写盘。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import threading
import time
import uuid
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Tuple

from ..application.batch_planner import (
    BatchPlanningError,
    compute_protocol_overhead,
)

# P1-UX-3：所有异常先转换为 ActionableError，UI 展示安全文案与建议动作
from ..application.batch_planner import (  # noqa: I001 - plan_batches 别名需与上方同源
    plan_batches as plan_shared_batches,
)
from ..application.context_budget import output_budget_for_batch
from ..application.error_handling import (
    ActionableError,
    ErrorCategory,
    classify_error,
    log_classified_error,
)
from ..application.translation_admission import (
    require_translation_admission,
    resolve_translation_admission,
    supports_thinking_disable,
)
from ..application.translation_recovery import plan_recovery
from ..application.usage_ledger import AccountingBlocked
from ..config.translation_profile import (
    MAX_QUEUE_CUSTOM_CONCURRENCY,
    SMALL_MODEL_MODE_CONFIG_KEY,
)
from ..domain.errors import (
    TranslationAdmissionError,
    TranslationCancelled,
    TranslationContextCapacityError,
    TranslationRequestError,
    TranslationResponseIncomplete,
)
from ..domain.project import TranslationProject
from ..domain.queue_policy import QueuePolicy as QueuePolicy
from ..domain.translation_policy import (
    ContextMode,
    ResolvedContextBudget,
    TranslationContextPolicy,
)
from ..domain.translation_runtime import (
    AdmissionDecision,
    RequestBudgetDecision,
    ThinkingState,
)

# P1-UX-2：TXT 队列跨重启续传所需的指纹 / 项目仓库支持
from ..infrastructure.project_repository import (
    ProjectCorruptError,
    compute_file_fingerprint,
    compute_project_id,
)
from ..utils.file_handler import write_json_atomic
from ..utils.logger import get_logger
from ..utils.token_estimator import estimate_tokens
from .queue_checkpoint import (
    CheckpointCoordinator,
    CheckpointSnapshot,
    ExclusiveWriteLockRegistry,
)
from .queue_provider import (
    ProviderLimiter,
    ProviderLimiterRegistry,
    provider_runtime_key_for,
)
from .translation_execution_runtime import (
    TranslationExecutionRuntime,
)
from .translation_result import BatchTranslationResult, TranslationStatus
from .translator import TranslationRunContext, TranslatorEngine, resolve_batch_glossary

logger = get_logger(__name__)

_QUEUE_CLOSE_TIMEOUT_SECONDS = 10.0


def _accepts_keyword(func, name: str) -> bool:
    """Return whether ``func`` accepts a keyword argument ``name``.

    Test doubles and legacy adapters may not implement the newest engine
    signals.  They are still supported for scheduling; the queue simply skips
    the optional signal instead of failing the whole attempt.
    """
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return True
    return name in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


# 小模型模式与超长上下文翻译互斥（实现指南 §3.2）。与
# ``src/core/translator.py`` 的同名消息保持一致，避免两条入口给出不同解释。
_SMALL_MODEL_LONG_CONTEXT_CONFLICT_MESSAGE = (
    "小模型模式与超长上下文翻译不能同时使用：小模型模式强制逐行翻译，"
    "与超长批次语义冲突。请先关闭小模型模式（设置 → 翻译设置），"
    "或改用普通翻译。"
)


def _unsatisfiable_tpm_error(estimated_input_tokens: int, tpm_limit: int) -> str:
    """单个请求的输入估算超过 TPM 上限时的可操作错误（§5.3）。"""
    return (
        f"本次请求估算输入约 {estimated_input_tokens:,} token，"
        f"超过当前每分钟 token 限额（TPM）{tpm_limit:,}。"
        "该请求永远无法取得发送许可。请调小“单次上下文大小”，"
        "或在队列设置中提高 TPM 限额。"
    )


def _restored_context_policy(project: TranslationProject | None) -> TranslationContextPolicy:
    """从持久化的项目快照恢复上下文策略。

    旧项目缺字段、类型损坏或标记为超长却没有合法预算时，一律按普通模式读取
    （``ModelSnapshot.from_dict`` 已完成该规范化），不猜预算也不阻止项目打开。
    """
    if project is None:
        return TranslationContextPolicy()
    snapshot = project.model_snapshot
    if not snapshot.is_long_context:
        return TranslationContextPolicy()
    tokens = snapshot.context_window_tokens
    assert tokens is not None  # is_long_context 已保证
    try:
        return TranslationContextPolicy(ContextMode.LONG, tokens)
    except ValueError:
        logger.warning("项目快照中的超长上下文预算无效（%r），按普通模式恢复", tokens)
        return TranslationContextPolicy()


# ── 数据结构（不可变） ─────────────────────────────────


class QueueTaskState(str, Enum):
    """队列任务状态机（§9.1）。

    状态转换：
        PENDING -> READY -> RUNNING -> FINALIZING -> COMPLETED
                       |    |
                       |    +-> PARTIAL / ERROR
                       |
                       +-> PAUSE_REQUESTED -> PAUSED -> READY
                       |
                       +-> CANCELLED
    """

    PENDING = "pending"
    PREPARING = "preparing"
    READY = "ready"
    RUNNING = "running"
    PAUSE_REQUESTED = "pause_requested"
    PAUSED = "paused"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    ERROR = "error"


# UI 友好的状态文案映射（保留与旧状态字符串兼容，便于 ConcurrentWindow 复用）
STATE_DISPLAY_MAP = {
    QueueTaskState.PENDING: "等待中",
    QueueTaskState.PREPARING: "准备中",
    QueueTaskState.READY: "准备中",
    QueueTaskState.RUNNING: "翻译中",
    QueueTaskState.PAUSE_REQUESTED: "暂停中",
    QueueTaskState.PAUSED: "已暂停",
    QueueTaskState.FINALIZING: "正在保存",
    QueueTaskState.COMPLETED: "已完成",
    QueueTaskState.PARTIAL: "部分完成",
    QueueTaskState.CANCELLED: "已取消",
    QueueTaskState.ERROR: "出错",
}

# 旧字符串状态到新枚举的兼容映射（ConcurrentWindow 仍用字符串）
_LEGACY_STATE_STRINGS = {
    "pending": QueueTaskState.PENDING,
    "running": QueueTaskState.RUNNING,
    "paused": QueueTaskState.PAUSED,
    "completed": QueueTaskState.COMPLETED,
    "partial": QueueTaskState.PARTIAL,
    "cancelled": QueueTaskState.CANCELLED,
    "error": QueueTaskState.ERROR,
}


@dataclass(frozen=True, slots=True)
class BatchJob:
    """不可变批次任务（§5.2）。

    Worker 只读取本对象，不修改任务状态、不调用 Tk。
    ``source_indices`` 是最终写回依据，不依赖 Future 完成顺序。
    API Key 不进入 Job/日志/指标/repr。
    """

    task_id: str
    attempt_id: str
    batch_id: int
    source_indices: Tuple[int, ...]
    source_lines: Tuple[str, ...]
    estimated_input_tokens: int
    run_context: TranslationRunContext
    #: 预估输出需求 ``E``（旧字段只读兼容别名，不是请求额度）。
    output_budget_tokens: int | None = None
    #: 派发时冻结的 final 预算决策；worker 直接消费其 output_token_limit。
    budget_decision: RequestBudgetDecision | None = None
    #: 派发时冻结的批次术语注入（实体术语方案 §8）；恢复子批次继承同一
    #: 对象，保证"重试沿用原批快照"。BatchGlossaryInjection 或 None。
    batch_glossary: Any = None
    recovery_depth: int = 0
    single_attempt: int = 0


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    """不可变批次结果（§5.2）。

    Worker 返回，Coordinator 校验 ``attempt_id`` 后应用。
    乱序完成不改变最终行顺序——Coordinator 按 ``source_indices`` 写回固定位置。

    P1-UX-3：``error_category`` / ``recommended_action`` / ``correlation_id``
    由 Worker 在 ``execute_batch_job`` 中通过 ``classify_error`` 转换得到，
    Coordinator 将其落到 ``_TaskSlot.actionable_error`` 供 UI 消费。
    """

    task_id: str
    attempt_id: str
    batch_id: int
    source_indices: Tuple[int, ...]
    translated_lines: Tuple[str, ...]
    failed_relative_indices: Tuple[int, ...]
    retry_count: int
    rate_limited: bool
    retry_after_seconds: float | None
    request_seconds: float
    error_message: str | None = None
    cancelled: bool = False
    # P1-UX-3：分类后的错误信息，供 UI 展示安全文案与建议动作。
    # error_message 是原始 str(exc)，error_safe_message 是脱敏后的用户可读文案。
    error_category: str | None = None
    error_safe_message: str | None = None
    recommended_action: str | None = None
    error_retryable: bool = False
    correlation_id: str | None = None
    recoverable_partial: bool = False
    output_truncated: bool = False
    finish_reason: str | None = None
    #: Typed capacity rejection: no verbatim retry, but bounded content split.
    capacity_recoverable: bool = False
    budget_blocked: bool = False
    #: One non-blocking "thinking may be slow" notice for this attempt.
    thinking_notice: str | None = None


@dataclass(frozen=True, slots=True)
class _InFlightBatch:
    """Future 的资源所有权记录。

    ``_active_limiter`` 仅用于当前 UI/默认视图，不能决定已经派发请求的
    资源回收。每个 Future 固定持有提交时获取槽位的 limiter，保证配置在
    运行中切换时仍能成对 acquire/release。
    """

    task_id: str
    batch_id: int
    limiter: ProviderLimiter
    consumer_id: str | None = None


@dataclass(frozen=True, slots=True)
class QueueTaskSnapshot:
    """任务级不可变快照（供 UI 轮询，§11.2）。

    P1-UX-3：``error_category`` / ``recommended_action`` / ``correlation_id``
    / ``failed_count`` 让 UI 无需解析 ``error_message`` 即可显示分类、
    建议动作和失败行数。
    """

    task_id: str
    file_name: str
    file_type: str
    state: QueueTaskState
    state_display: str
    progress: float
    completed_lines: int
    total_lines: int
    in_flight_batches: int
    pending_batches: int
    error_message: str | None
    failed_indices: Tuple[int, ...]
    # 兼容旧 UI：旧 status 字符串
    status: str
    # 检查点状态
    checkpoint_dirty: bool
    checkpoint_error: str | None
    # P1-UX-3：分类后的错误信息（UI 直接显示文案与动作，不解析 error_message）
    error_category: str | None = None
    error_safe_message: str | None = None
    recommended_action: str | None = None
    correlation_id: str | None = None
    failed_count: int = 0
    # 超长上下文翻译：任务详情展示"普通/超长"、配置预算与有效预算。
    context_mode: str = ContextMode.STANDARD.value
    requested_context_tokens: int | None = None
    effective_context_tokens: int | None = None
    budget_limited: bool = False
    #: 非阻塞“思考可能较慢”提醒；同一 attempt 不重复。
    thinking_notice: str | None = None
    #: S1-6：排队等待原因（如“等待空闲任务槽（上限 4）”），UI 直接显示。
    wait_reason: str = ""


@dataclass(frozen=True, slots=True)
class QueueMetricsSnapshot:
    """队列级聚合指标快照（§11.2）。"""

    active_requests: int
    current_limit: int
    hard_cap: int
    configured_max: int
    is_blocked: bool
    cooldown_remaining: float
    total_429: int
    total_timeouts: int
    total_success: int
    consecutive_successes: int
    # 吞吐（最近窗口）
    throughput_lines_per_minute: float
    # ETA（基于最近完成批次，样本不足为 None）
    eta_seconds: float | None


@dataclass(frozen=True, slots=True)
class QueueSnapshot:
    """完整队列快照：任务列表 + 聚合指标。"""

    tasks: Tuple[QueueTaskSnapshot, ...]
    metrics: QueueMetricsSnapshot


# ── BatchPlanner（纯函数，从 _build_batch_ranges 抽出） ──


def plan_batches(
    source_lines: List[str],
    missing_indices: List[int],
    policy: QueuePolicy,
    run_context: TranslationRunContext,
    input_token_budget: int,
    *,
    start_batch_id: int = 0,
) -> List[BatchJob]:
    """构造批次计划（§7）。

    纯函数：不读取配置、不修改任务状态、不调用 Tk。
    只为 ``missing_indices`` 中的行生成 BatchJob，``source_indices`` 指向绝对位置。

    分批算法来自 ``application.batch_planner``——主界面、队列和引擎共用同一份
    token 分批逻辑，避免出现第二套提示词开销算法。

    - ``policy.max_batch_lines`` 与 ``input_token_budget`` 共同约束批次大小。
    - 估算含 system prompt、术语表、行号标记协议开销。

    Raises:
        BatchPlanningError: 超长模式下单行无法满足预算（普通模式保持旧的
            "至少推进一行" 行为）。
    """
    if not missing_indices:
        return []

    budget = ResolvedContextBudget(
        mode=ContextMode.STANDARD,
        requested_context_tokens=input_token_budget,
        effective_context_tokens=input_token_budget,
        safety_margin_tokens=0,
        batch_budget_tokens=input_token_budget,
        max_batch_lines=policy.max_batch_lines,
        model_max_output_tokens=run_context.max_output_tokens,
        model_context_tokens=run_context.model_context_tokens,
    )
    protocol = compute_protocol_overhead(run_context.system_prompt or "")
    planned = plan_shared_batches(
        source_lines,
        missing_indices,
        budget=budget,
        protocol=protocol,
        start_batch_id=start_batch_id,
    )
    return [
        BatchJob(
            task_id="",  # 由 Coordinator 填充
            attempt_id="",  # 由 Coordinator 填充
            batch_id=batch.batch_id,
            source_indices=batch.source_indices,
            source_lines=batch.source_lines,
            estimated_input_tokens=batch.estimated_input_tokens,
            run_context=run_context,
            output_budget_tokens=batch.output_budget_tokens,
            budget_decision=batch.budget_decision,
        )
        for batch in planned
    ]


def plan_long_context_batches(
    source_lines: List[str],
    missing_indices: List[int],
    *,
    budget: ResolvedContextBudget,
    run_context: TranslationRunContext,
    start_batch_id: int = 0,
) -> List[BatchJob]:
    """超长上下文模式的任务批次规划（LC-04）。

    与普通模式共用 ``application.batch_planner``，但**不读取** ``QueuePolicy``
    的行数/输入 token 上限：超长模式取消的是应用固定的小批次限制，预算只来自
    用户设置、模型容量与输出预留。

    每个 BatchJob 带着同一个 ``run_context``（含预算快照），因此一个 attempt 的
    所有批次复用同一份策略与同一个引擎/会话实例。

    Raises:
        BatchPlanningError: 单行或协议开销本身无法满足预算。
    """
    if not missing_indices:
        return []
    protocol = compute_protocol_overhead(run_context.system_prompt or "")
    planned = plan_shared_batches(
        source_lines,
        missing_indices,
        budget=budget,
        protocol=protocol,
        start_batch_id=start_batch_id,
    )
    return [
        BatchJob(
            task_id="",  # 由 Coordinator 填充
            attempt_id="",  # 由 Coordinator 填充
            batch_id=batch.batch_id,
            source_indices=batch.source_indices,
            source_lines=batch.source_lines,
            estimated_input_tokens=batch.estimated_input_tokens,
            run_context=run_context,
            output_budget_tokens=batch.output_budget_tokens,
            budget_decision=batch.budget_decision,
        )
        for batch in planned
    ]


# ── BatchWorker（执行 BatchJob，返回 BatchOutcome） ─────


def execute_batch_job(
    job: BatchJob,
    engine: TranslatorEngine,
    cancel_event: threading.Event,
    limiter: ProviderLimiter,
    execution_runtime: TranslationExecutionRuntime | None = None,
) -> BatchOutcome:
    """执行一个 BatchJob，返回不可变 BatchOutcome（§5.1）。

    Worker 不修改任务状态、不调用 Tk、不持有任务锁。
    结果上报（成功/429/超时）交给 ``limiter``；槽位 acquire/release 由 Coordinator 负责。
    """
    started_at = time.monotonic()

    # 取消检查（等待槽位期间可零请求取消，§4.1）
    if cancel_event.is_set() or engine.is_stopped:
        return BatchOutcome(
            task_id=job.task_id,
            attempt_id=job.attempt_id,
            batch_id=job.batch_id,
            source_indices=job.source_indices,
            translated_lines=tuple(),
            failed_relative_indices=tuple(range(len(job.source_lines))),
            retry_count=0,
            rate_limited=False,
            retry_after_seconds=None,
            request_seconds=0.0,
            error_message="cancelled",
            cancelled=True,
        )

    batch_lines = list(job.source_lines)

    # Batch-D: track per-job retry attempts via on_retryable_response hook.
    # The hook fires before each retry delay in BaseAPI, giving the shared
    # ProviderLimiter an early signal on the first 429/timeout.
    _retry_count = 0

    def _on_retryable(status_code: int, retry_after: float | None) -> None:
        nonlocal _retry_count
        _retry_count += 1
        if status_code == 429:
            limiter.record_rate_limited(retry_after_seconds=retry_after)
        else:
            # network / timeout / other 5xx — treat like a timeout event
            limiter.record_timeout()

    _api = getattr(engine, "api", None)
    if _api is not None and hasattr(_api, "set_on_retryable_response"):
        _api.set_on_retryable_response(_on_retryable)

    # The attempt-level observation sink is installed once by the Coordinator.
    # Here we only take (at most once) the pending non-blocking notice.
    def _take_notice() -> str | None:
        return execution_runtime.consume_notice() if execution_runtime is not None else None

    try:
        # 复用 engine._translate_batch 的协议构造、行号标记解析和 Hunyuan 路径。
        # progress_callback 置空：Coordinator 从 Snapshot 驱动 UI，不接收逐 token 回调。
        translate_kwargs: dict[str, Any] = {}
        if _accepts_keyword(engine._translate_batch, "budget_decision"):
            translate_kwargs["budget_decision"] = job.budget_decision
        if _accepts_keyword(engine._translate_batch, "execution_runtime"):
            translate_kwargs["execution_runtime"] = execution_runtime
        # 实体术语方案 §8：批次派发时取一次不可变规则快照，预算按实际渲染
        # 的提示词重建；恢复子批次沿用 Job 携带的原批快照（§8/审核发现 4）。
        if _accepts_keyword(engine._translate_batch, "batch_glossary"):
            batch_glossary = getattr(job, "batch_glossary", None)
            if batch_glossary is None:
                batch_glossary = resolve_batch_glossary(job.run_context, batch_lines)
            if batch_glossary is not None:
                translate_kwargs["batch_glossary"] = batch_glossary
                if _accepts_keyword(engine.prepare_request_budget, "system_prompt"):
                    translate_kwargs["budget_decision"] = engine.prepare_request_budget(
                        batch_lines,
                        run_context=job.run_context,
                        execution_runtime=execution_runtime,
                        system_prompt=(job.run_context.system_prompt or "")
                        + batch_glossary.system_prompt,
                    )
        result: BatchTranslationResult = engine._translate_batch(
            batch_lines,
            lambda *_: None,
            0,
            len(batch_lines),
            emit_stream_progress=False,
            run_context=job.run_context,
            **translate_kwargs,
        )
        request_seconds = time.monotonic() - started_at

        metadata_getter = getattr(_api, "last_request_metadata", None)
        raw_metadata = metadata_getter() if callable(metadata_getter) else {}
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        decision = job.budget_decision
        logger.info(
            "queue_batch task=%s attempt=%s batch=%s depth=%s rows=%s first_index=%s last_index=%s "
            "input_est=%s output_est=%s output_need=%s output_limit=%s branch=%s thinking=%s "
            "revision=%s policy=%s input_digest=%s preview=%s local_tpm_scope=input_only "
            "finish=%s usage=%s missing=%s seconds=%.3f",
            job.task_id,
            job.attempt_id,
            job.batch_id,
            job.recovery_depth,
            len(job.source_indices),
            min(job.source_indices, default=-1),
            max(job.source_indices, default=-1),
            job.estimated_input_tokens,
            job.output_budget_tokens,
            decision.estimated_output_tokens if decision is not None else None,
            metadata.get("max_tokens"),
            decision.branch.value if decision is not None else None,
            decision.thinking_state.value if decision is not None else None,
            decision.observation_revision if decision is not None else None,
            decision.policy_version if decision is not None else None,
            decision.input_digest if decision is not None else None,
            decision.preview if decision is not None else None,
            result.finish_reason,
            metadata.get("usage"),
            len(result.failed_indices),
            request_seconds,
        )

        # 结果上报：成功（含 PARTIAL 也算请求成功，只是部分行缺失）
        limiter.record_success()

        # 转换为 BatchOutcome
        # result.failed_indices 是相对批次起始的 0-based 索引
        return BatchOutcome(
            task_id=job.task_id,
            attempt_id=job.attempt_id,
            batch_id=job.batch_id,
            source_indices=job.source_indices,
            translated_lines=tuple(result.lines),
            failed_relative_indices=tuple(result.failed_indices),
            retry_count=_retry_count,
            rate_limited=False,
            retry_after_seconds=None,
            request_seconds=request_seconds,
            error_message=result.error_message,
            cancelled=(result.status == TranslationStatus.CANCELLED),
            recoverable_partial=(result.status == TranslationStatus.PARTIAL),
            output_truncated=result.output_truncated,
            finish_reason=result.finish_reason,
            thinking_notice=_take_notice(),
        )

    except TranslationCancelled:
        request_seconds = time.monotonic() - started_at
        return BatchOutcome(
            task_id=job.task_id,
            attempt_id=job.attempt_id,
            batch_id=job.batch_id,
            source_indices=job.source_indices,
            translated_lines=tuple(),
            failed_relative_indices=tuple(range(len(batch_lines))),
            retry_count=_retry_count,
            rate_limited=False,
            retry_after_seconds=None,
            request_seconds=request_seconds,
            error_message="cancelled",
            cancelled=True,
            thinking_notice=_take_notice(),
        )
    except TranslationResponseIncomplete as exc:
        return BatchOutcome(
            task_id=job.task_id,
            attempt_id=job.attempt_id,
            batch_id=job.batch_id,
            source_indices=job.source_indices,
            translated_lines=tuple("" for _ in batch_lines),
            failed_relative_indices=tuple(range(len(batch_lines))),
            retry_count=_retry_count,
            rate_limited=False,
            retry_after_seconds=None,
            request_seconds=time.monotonic() - started_at,
            error_message=str(exc),
            recoverable_partial=True,
            thinking_notice=_take_notice(),
        )

    except TranslationContextCapacityError as exc:
        # Typed capacity failure: no verbatim retry, bounded content split.
        request_seconds = time.monotonic() - started_at
        actionable = classify_error(exc)
        log_classified_error(
            exc,
            actionable,
            context={
                "task_id": job.task_id,
                "batch_id": job.batch_id,
                "status_code": exc.status_code,
                "capacity_evidence": exc.capacity_evidence_code,
            },
        )
        return BatchOutcome(
            task_id=job.task_id,
            attempt_id=job.attempt_id,
            batch_id=job.batch_id,
            source_indices=job.source_indices,
            translated_lines=tuple(),
            failed_relative_indices=tuple(range(len(batch_lines))),
            retry_count=_retry_count,
            rate_limited=False,
            retry_after_seconds=None,
            request_seconds=request_seconds,
            error_message=str(exc),
            error_category=actionable.category.value,
            error_safe_message=actionable.safe_message,
            recommended_action=actionable.recommended_action,
            error_retryable=actionable.retryable,
            correlation_id=actionable.correlation_id,
            capacity_recoverable=True,
            thinking_notice=_take_notice(),
        )
    except (TranslationRequestError, AccountingBlocked) as exc:
        blocked = exc if isinstance(exc, AccountingBlocked) else exc.__cause__
        if isinstance(blocked, AccountingBlocked):
            return BatchOutcome(
                task_id=job.task_id,
                attempt_id=job.attempt_id,
                batch_id=job.batch_id,
                source_indices=job.source_indices,
                translated_lines=(),
                failed_relative_indices=(),
                retry_count=_retry_count,
                rate_limited=False,
                retry_after_seconds=None,
                request_seconds=time.monotonic() - started_at,
                budget_blocked=True,
                error_message=f"等待预算：{blocked} 调整本书预算或计价设置后继续。",
            )
        assert isinstance(exc, TranslationRequestError)
        request_seconds = time.monotonic() - started_at
        rate_limited = exc.status_code == 429
        # Hooks report intermediate attempts only. This exception represents
        # the separate final failure: renew cooldown from *this* response, even
        # if a previous response already caused a retry and its wait has ended.
        if rate_limited:
            limiter.record_rate_limited(retry_after_seconds=exc.retry_after_seconds)
        else:
            limiter.record_timeout()
        # P1-UX-3：转换为 ActionableError，记录原始异常到脱敏日志
        actionable = classify_error(exc)
        log_classified_error(
            exc,
            actionable,
            context={
                "task_id": job.task_id,
                "batch_id": job.batch_id,
                "status_code": exc.status_code,
            },
        )
        return BatchOutcome(
            task_id=job.task_id,
            attempt_id=job.attempt_id,
            batch_id=job.batch_id,
            source_indices=job.source_indices,
            translated_lines=tuple(),
            failed_relative_indices=tuple(range(len(batch_lines))),
            retry_count=_retry_count,
            rate_limited=rate_limited,
            retry_after_seconds=exc.retry_after_seconds,
            request_seconds=request_seconds,
            error_message=str(exc),
            error_category=actionable.category.value,
            error_safe_message=actionable.safe_message,
            recommended_action=actionable.recommended_action,
            error_retryable=actionable.retryable,
            correlation_id=actionable.correlation_id,
            thinking_notice=_take_notice(),
        )
    except Exception as exc:  # noqa: BLE001 - Worker 边界必须兜底
        request_seconds = time.monotonic() - started_at
        logger.exception("BatchJob 执行未预期异常: task=%s batch=%s", job.task_id, job.batch_id)
        limiter.record_timeout()
        # P1-UX-3：兜底分类，确保所有 Worker 异常都有 safe_message 与动作
        actionable = classify_error(exc)
        log_classified_error(
            exc,
            actionable,
            context={
                "task_id": job.task_id,
                "batch_id": job.batch_id,
            },
        )
        return BatchOutcome(
            task_id=job.task_id,
            attempt_id=job.attempt_id,
            batch_id=job.batch_id,
            source_indices=job.source_indices,
            translated_lines=tuple(),
            failed_relative_indices=tuple(range(len(batch_lines))),
            retry_count=_retry_count,
            rate_limited=False,
            retry_after_seconds=None,
            request_seconds=request_seconds,
            error_message=str(exc),
            error_category=actionable.category.value,
            error_safe_message=actionable.safe_message,
            recommended_action=actionable.recommended_action,
            error_retryable=actionable.retryable,
            correlation_id=actionable.correlation_id,
            thinking_notice=_take_notice(),
        )
    finally:
        # Batch-D: always clear hook to avoid cross-job interference
        if _api is not None and hasattr(_api, "set_on_retryable_response"):
            _api.set_on_retryable_response(None)
        # ── 内部任务槽（Coordinator 私有，受 _lock 保护） ──────


def _release_lease(lease: object) -> None:
    """释放跨进程写占用（BookWriteLease）；未知对象静默忽略。"""
    release = getattr(lease, "release", None)
    if callable(release):
        try:
            release()
        except Exception as exc:  # noqa: BLE001 - 释放失败不阻断任务收尾
            logger.debug("释放输出写占用失败: %s", exc)


@dataclass
class _TaskSlot:
    """单个任务在 Coordinator 内部的可变状态。"""

    task_id: str
    file_path: str
    file_name: str
    file_type: str  # "txt" / "epub"
    mapping_dir: str | None
    source_lines: List[str]
    target_lines: List[str]
    state: QueueTaskState = QueueTaskState.PENDING
    attempt_id: str = ""
    engine: TranslatorEngine | None = None
    # 一个 attempt 在准备完成时固定其 Provider limiter。后续设置切换只会
    # 影响新 attempt，不能改变旧批次的并发归属。
    limiter: ProviderLimiter | None = None
    limiter_consumer_id: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event)
    # 批次队列（未提交）
    pending_batches: deque = field(default_factory=deque)
    # 已提交批次：batch_id -> BatchJob
    in_flight_batches: Dict[int, BatchJob] = field(default_factory=dict)
    # 已完成的批次 ID 集合
    completed_batch_ids: set = field(default_factory=set)
    # 失败的原索引（绝对）
    failed_indices: List[int] = field(default_factory=list)
    error_message: str | None = None
    # 进度（0-100）
    progress: float = 0.0
    # 检查点协调器
    checkpoint: CheckpointCoordinator | None = None
    # 检查点 generation（单调递增）
    checkpoint_generation: int = 0
    budget_wait: str = ""
    billing_book_id: str = ""
    wait_path: Path | None = None
    # 统计
    completed_lines: int = 0
    total_to_translate: int = 0
    # 轮询公平性：上次派发时间戳
    last_dispatch_at: float = 0.0
    # P1-UX-2：TXT 跨重启续传状态
    source_fingerprint: str = ""
    project: TranslationProject | None = None
    # P1-UX-2：手工编辑行索引（不被自动任务覆盖，重启后保留）
    manually_edited_indices: set = field(default_factory=set)
    # P1-UX-2：显式完成行索引（译文非空 OR 手工标记完成 OR 翻译成功）
    # 用集合而不是"译文非空"推断，因为空字符串也可能是有效的译文结果。
    completed_indices: set = field(default_factory=set)
    # S1-6：实际输出文件的跨进程写占用（BookWriteLease，可为 None）。
    write_lease: object | None = None
    #: S1-6：当前排队等待原因；开始时清空，UI 直接展示。
    wait_reason: str = ""
    lease_retry_at: float = 0.0
    lease_retry_delay: float = 0.5
    refresh_after_lease: bool = False
    # P1-UX-3：分类后的用户可读错误（含 correlation_id）。
    # 每次 BatchOutcome 带回分类信息后刷新；任务恢复时清空。
    actionable_error: ActionableError | None = None
    # 用户已请求开始，但因活动窗口已满而尚未 prepare 的任务。
    start_requested: bool = False
    # FINALIZING 阶段由锁外 executor 处理，避免检查点和引擎 I/O 阻塞调度锁。
    finalization_scheduled: bool = False
    finalization_complete: bool = False
    final_state_hint: QueueTaskState | None = None
    # 超长上下文翻译：任务自己的不可变策略快照。attempt 继承它，直到用户显式
    # 用另一个模式重新开始才替换。绝不通过修改全局 QueuePolicy 切换模式。
    context_policy: TranslationContextPolicy = field(default_factory=TranslationContextPolicy)
    # 用户预算设置与该 attempt 的实际生效预算（供任务详情展示）。
    resolved_budget: ResolvedContextBudget | None = None
    # 本 attempt 专属引擎/API 会话归属：该 attempt 的全部 BatchJob 复用同一实例。
    # 不进入持久化快照、日志或跨 attempt 复用。
    session_owned: bool = False
    # 本 attempt 独有的思考观测运行时；新 attempt 创建全新实例，旧事件按身份丢弃。
    execution_runtime: TranslationExecutionRuntime | None = None
    # 非阻塞“思考可能较慢”提示；同一 attempt 只保留一条。
    thinking_notice: str | None = None


@dataclass(frozen=True, slots=True)
class LongContextStartRequest:
    """超长上下文模式的批量启动命令载荷（类型化，避免裸 dict）。

    ``task_ids`` 在**点击时冻结**：之后新加入队列的文件不会被这次操作意外纳入。
    ``context_policy`` 是该次运行的不可变策略，被复制到每个目标任务。
    """

    task_ids: Tuple[str, ...]
    context_policy: TranslationContextPolicy


# ── 命令（Tk 主线程 -> Coordinator） ────────────────────


@dataclass(frozen=True, slots=True)
class _Command:
    """Coordinator 命令（不可变）。

    ``payload`` 承载类型化命令载荷（如超长模式的上下文策略与目标任务集合）。
    点击时冻结目标集合，之后新加入的文件不被意外纳入该次操作。
    """

    kind: str  # "start" / "pause" / "resume" / "cancel" / "start_all" / "pause_all" / "cancel_all" / "remove" / "close" / "start_all_long"
    task_id: str | None = None
    payload: object | None = None


# ── QueueTranslationCoordinator ────────────────────────


class QueueTranslationCoordinator:
    """队列翻译全局公平调度器（§5-§10）。

    生命周期由 ``ConcurrentTranslationManager`` 管理：一个 Coordinator 实例对应应用内队列。
    关闭后不再接受命令，等待在途请求结束后退出调度线程。
    """

    def __init__(
        self,
        config_manager,
        policy: QueuePolicy,
        *,
        file_handler,
        epub_processor,
        app_paths=None,
        limiter_registry: ProviderLimiterRegistry | None = None,
        project_repository=None,
        fingerprint_mismatch_callback=None,
        cache_dir=None,
        usage_ledger=None,
    ) -> None:
        self._config_manager = config_manager
        self._policy = policy
        self._file_handler = file_handler
        self._epub_processor = epub_processor
        self._app_paths = app_paths
        # STORAGE-7：后台队列与主编辑器使用同一解析后的缓存目录。
        self._cache_dir = cache_dir
        # C2：可选逐请求账本；与主编辑器共享同一 books_dir 账本库。
        self._usage_ledger = usage_ledger

        # P1-UX-2：TXT 跨重启续传仓库。None 时降级为旧行为（仅写 _译文.txt）。
        self._project_repository = project_repository
        # P1-UX-2：指纹变化回调。回调返回 "new" / "map" / "discard"。
        # None 时默认 "new"（不尝试复用旧进度），避免阻塞 Coordinator 线程。
        self._fingerprint_mismatch_callback = fingerprint_mismatch_callback

        self._lock = threading.Lock()
        self._tasks: Dict[str, _TaskSlot] = {}
        self._task_order: List[str] = []  # 添加顺序（round-robin 基准）
        self._closed = False

        # 命令队列（Tk 主线程 -> Coordinator）
        self._commands: deque[_Command] = deque()
        # Commands and completed futures share one wake-up event.  The
        # scheduler must not wait for the next polling tick after a fast
        # batch completes.
        self._wake_event = threading.Event()

        # 待应用的 Outcome（从 future 收割后暂存，下一步统一应用）
        self._pending_outcomes: deque[BatchOutcome] = deque()

        # 全局执行池：max_workers = hard_cap，硬上限不可突破（§6.1）
        self._executor = ThreadPoolExecutor(
            max_workers=MAX_QUEUE_CUSTOM_CONCURRENCY,
            thread_name_prefix="queue-batch",
        )
        self._in_flight: Dict[Future, _InFlightBatch] = {}
        self._finalizer_executor = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="queue-finalizer",
        )
        self._finalizing: Dict[Future, str] = {}

        # 共享 ProviderLimiter 注册表（阶段 3）。应用注入时与主编辑器共同计数；
        # 独立构造 Coordinator（测试/工具）时仍由自身持有。
        self._owns_limiter_registry = limiter_registry is None
        self._limiter_registry = limiter_registry or ProviderLimiterRegistry()
        # 当前活跃 Limiter（单 Provider 场景；多 Provider 时按 key 查询）
        self._active_limiter: ProviderLimiter | None = None

        # 独占写锁注册表（§10.2）
        self._write_locks = ExclusiveWriteLockRegistry()
        #: 最近一次注册被跨进程输出占用阻止的原因（供 UI 显示准确提示）。
        self._last_write_conflict = ""

        # 最新快照（UI 轮询读取）
        self._latest_snapshot: QueueSnapshot | None = None
        self._snapshot_lock = threading.Lock()

        # 吞吐统计（最近窗口）
        self._throughput_window_start = time.monotonic()
        self._throughput_lines = 0

        # ETA 样本：最近完成批次的 request_seconds
        self._recent_batch_seconds: deque[float] = deque(maxlen=20)

        # 调度线程
        self._scheduler_thread: threading.Thread | None = None
        self._scheduler_started = False

    # ── 生命周期 ────────────────────────────────────────

    def start(self) -> None:
        """启动调度线程。幂等。"""
        with self._lock:
            if self._scheduler_started or self._closed:
                return
            self._scheduler_started = True
            self._scheduler_thread = threading.Thread(
                target=self._run,
                name="queue-coordinator",
                daemon=True,
            )
            self._scheduler_thread.start()

    def close(self) -> None:
        """关闭调度器：在单一 deadline 内停止派发并释放资源。

        幂等可安全多次调用。关闭后命令被忽略。
        """
        deadline = time.monotonic() + _QUEUE_CLOSE_TIMEOUT_SECONDS
        engines_to_stop: list[TranslatorEngine] = []
        with self._lock:
            if self._closed:
                return
            self._closed = True
            # 取消所有未提交的 pending 批次
            for slot in self._tasks.values():
                slot.pending_batches.clear()
                self._unregister_limiter_consumer_locked(slot)
                if slot.engine is not None:
                    engines_to_stop.append(slot.engine)
            self._wake_event.set()
        for engine in engines_to_stop:
            self._stop_engine(engine)
        # 等待调度线程退出（它会 drain 在途并关闭引擎）
        if self._scheduler_thread is not None:
            self._scheduler_thread.join(timeout=self._remaining_close_time(deadline))
        # 兜底关闭执行池
        self._executor.shutdown(wait=False, cancel_futures=True)
        scheduler_alive = self._scheduler_thread is not None and self._scheduler_thread.is_alive()
        if scheduler_alive:
            logger.warning("队列调度线程在关闭 deadline 后仍在清理资源")
        # 关闭所有检查点协调器（触发最后一次关键保存）
        for slot in list(self._tasks.values()):
            remaining = self._remaining_close_time(deadline)
            if remaining <= 0:
                logger.warning("队列关闭 deadline 已耗尽，跳过剩余检查点关闭")
                break
            if slot.checkpoint is not None:
                try:
                    slot.checkpoint.close(timeout=remaining)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("关闭任务 %s 的检查点失败: %s", slot.task_id, exc)

        # 在 finalizer executor 中关闭剩余引擎，并只等待全局 deadline 的剩余时间。
        engine_futures: list[Future] = []
        for slot in list(self._tasks.values()):
            with self._lock:
                engine = slot.engine
                slot.engine = None
            if engine is None:
                continue
            if self._remaining_close_time(deadline) <= 0:
                logger.warning("队列关闭 deadline 已耗尽，跳过剩余引擎关闭")
                break
            try:
                engine_futures.append(
                    self._finalizer_executor.submit(self._finalize_task_resources, None, engine)
                )
            except RuntimeError as exc:
                logger.warning("提交任务 %s 的引擎关闭失败: %s", slot.task_id, exc)
        for future in engine_futures:
            remaining = self._remaining_close_time(deadline)
            if remaining <= 0:
                logger.warning("队列关闭 deadline 已耗尽，仍有引擎在后台清理")
                break
            try:
                future.result(timeout=remaining)
            except Exception as exc:  # noqa: BLE001
                logger.warning("队列引擎关闭失败或超时: %s", exc)

        # 释放写锁
        for slot in list(self._tasks.values()):
            self._release_write_lock(slot)
        if not scheduler_alive:
            self._finalizer_executor.shutdown(wait=False, cancel_futures=True)
        if self._owns_limiter_registry:
            self._limiter_registry.close_all()

    @staticmethod
    def _remaining_close_time(deadline: float) -> float:
        return max(0.0, deadline - time.monotonic())

    # ── 命令接口（Tk 主线程调用） ────────────────────────

    def submit_command(
        self, kind: str, task_id: str | None = None, *, payload: object | None = None
    ) -> None:
        """提交命令到 Coordinator（非阻塞）。关闭后忽略。

        ``payload`` 承载类型化载荷（如 :class:`LongContextStartRequest`），
        普通命令保持 ``None`` 以兼容旧调用方。
        """
        with self._lock:
            if self._closed and kind != "close":
                return
            self._commands.append(_Command(kind=kind, task_id=task_id, payload=payload))
        self._wake_event.set()

    def update_policy(self, policy: QueuePolicy) -> None:
        """Apply settings changes without recreating or losing queued tasks.

        这是**全局并发/公平调度**策略：不得用它为某个任务切换上下文模式。
        任务级上下文策略存在 ``_TaskSlot.context_policy``。
        """
        self._limiter_registry.update_limits(
            configured_max=policy.max_in_flight_requests,
            hard_cap=policy.hard_request_cap,
        )
        with self._lock:
            self._policy = policy
            if policy.max_batch_lines == 1:
                self._split_pending_batches_to_single_lines_locked()
            self._activate_pending_tasks_locked()
        self._wake_event.set()

    def submit_long_context_start(self, task_ids, context_policy) -> None:
        """批量启动超长上下文翻译：冻结目标任务集合与预算快照（LC-04）。

        运行中、取消处理中、保存中的任务不由本方法切换模式——它们的状态在
        Coordinator 命令处理阶段重新校验，不符合启动条件的目标被忽略。
        """
        frozen_ids = tuple(task_ids)
        if not frozen_ids:
            return
        self.submit_command(
            "start_all_long",
            payload=LongContextStartRequest(task_ids=frozen_ids, context_policy=context_policy),
        )

    def _split_pending_batches_to_single_lines_locked(self) -> None:
        """Re-plan not-yet-dispatched work when small-model mode is enabled.

        只作用于普通模式任务：超长上下文任务的策略快照是运行时的明确选择，
        不能因为全局小模型开关被静默改写成逐行（两者本就互斥，见
        ``_prepare_attempt_locked``）。
        """
        for slot in self._tasks.values():
            if slot.context_policy.is_long:
                continue
            if not slot.pending_batches:
                continue
            used_ids = set(slot.completed_batch_ids)
            used_ids.update(slot.in_flight_batches)
            used_ids.update(job.batch_id for job in slot.pending_batches)
            next_batch_id = max(used_ids, default=-1) + 1
            rebuilt: deque[BatchJob] = deque()
            for job in slot.pending_batches:
                if len(job.source_lines) <= 1:
                    rebuilt.append(job)
                    continue
                fixed_tokens = estimate_tokens(job.run_context.system_prompt or "")
                for source_index, source_line in zip(
                    job.source_indices,
                    job.source_lines,
                    strict=True,
                ):
                    line_tokens = estimate_tokens(f"[LINE_001]{source_line}\n")
                    rebuilt.append(
                        BatchJob(
                            task_id=job.task_id,
                            attempt_id=job.attempt_id,
                            batch_id=next_batch_id,
                            source_indices=(source_index,),
                            source_lines=(source_line,),
                            estimated_input_tokens=fixed_tokens + line_tokens,
                            run_context=job.run_context,
                        )
                    )
                    next_batch_id += 1
            slot.pending_batches = rebuilt

    def add_task(
        self,
        task_id: str,
        file_path: str,
        file_name: str,
        file_type: str,
        mapping_dir: str | None,
        source_lines: List[str],
        target_lines: List[str],
    ) -> bool:
        """注册新任务到 Coordinator。返回是否成功（同路径独占锁失败返回 False）。

        P1-UX-2：TXT 任务接入 ProjectRepository，按路径 + SHA-256 指纹
        查找已有项目并恢复译文、手工编辑、失败行和完成索引。指纹变化时
        通过 ``fingerprint_mismatch_callback`` 询问用户。
        """
        write_key = self._write_key_for(file_path, file_type, mapping_dir)
        self._last_write_conflict = ""
        if not self._write_locks.try_acquire(write_key):
            self._last_write_conflict = "同一输出已有队列任务占用，请等待现有任务完成。"
            return False
        # S1-6：实际输出文件的跨进程写占用。进程内 write_key 是强制互斥；文件锁
        # 补充“另一个程序实例正在写同一输出”的阻止。只有持锁方身份可读时才拒绝，
        # 残留/不可读的旧锁文件不制造新的启动失败。
        lock_error = None
        try:
            output_lease, blocked_reason = self._acquire_output_lease(write_key, task_id)
        except OSError as exc:
            output_lease, blocked_reason = None, ""
            lock_error = exc
        self._last_write_conflict = blocked_reason

        # P1-UX-2：TXT 跨重启恢复。在持锁前完成 IO，避免与 Coordinator 主循环耦合。
        source_fingerprint = ""
        project: TranslationProject | None = None
        restored_target_lines = list(target_lines)
        restored_manually_edited: set = set()
        restored_failed_indices: List[int] = []
        restored_completed_indices: set = set()

        if file_type == "txt" and self._project_repository is not None and source_lines:
            try:
                source_fingerprint = compute_file_fingerprint(Path(file_path))
            except Exception as exc:  # noqa: BLE001
                logger.warning("计算源文件指纹失败 %s: %s", file_path, exc)
                source_fingerprint = ""

            if source_fingerprint:
                project_id = compute_project_id(file_path, source_fingerprint)
                try:
                    existing = self._project_repository.load(project_id)
                except ProjectCorruptError as exc:
                    logger.error("拒绝覆盖损坏项目 %s: %s", project_id, exc)
                    self._write_locks.release(write_key)
                    if output_lease is not None:
                        _release_lease(output_lease)
                    return False
                except Exception as exc:  # noqa: BLE001
                    logger.warning("加载项目 %s 失败: %s", project_id, exc)
                    existing = None

                if existing is not None and existing.source_fingerprint == source_fingerprint:
                    # 指纹匹配：恢复译文与行级标记
                    if len(existing.translated_lines) == len(source_lines):
                        restored_target_lines = list(existing.translated_lines)
                    restored_manually_edited = set(existing.manually_edited_indices)
                    restored_failed_indices = list(existing.failed_indices)
                    restored_completed_indices = set(existing.completed_indices)
                    project = existing
                    logger.info(
                        "TXT 任务 %s 恢复项目 %s：译文 %d 行，失败 %d 行，手工 %d 行",
                        task_id,
                        project_id,
                        sum(1 for t in restored_target_lines if t and t.strip()),
                        len(restored_failed_indices),
                        len(restored_manually_edited),
                    )
                else:
                    # 指纹不匹配或新建：检查同路径历史项目
                    self._handle_fingerprint_mismatch(
                        file_path=file_path,
                        new_fingerprint=source_fingerprint,
                        source_lines=source_lines,
                        existing=existing,
                        restored_target_lines=restored_target_lines,
                        restored_manually_edited=restored_manually_edited,
                        restored_failed_indices=restored_failed_indices,
                        restored_completed_indices=restored_completed_indices,
                    )
                    # 创建新项目记录恢复状态
                    project = self._create_new_project(
                        file_path=file_path,
                        source_fingerprint=source_fingerprint,
                        file_type=file_type,
                        mapping_dir=mapping_dir or "",
                        source_lines=source_lines,
                        target_lines=restored_target_lines,
                        manually_edited=restored_manually_edited,
                        failed_indices=restored_failed_indices,
                        completed_indices=restored_completed_indices,
                    )
            else:
                # 指纹计算失败：仍创建空项目记录，便于后续保存
                project = self._create_new_project(
                    file_path=file_path,
                    source_fingerprint="",
                    file_type=file_type,
                    mapping_dir=mapping_dir or "",
                    source_lines=source_lines,
                    target_lines=restored_target_lines,
                    manually_edited=restored_manually_edited,
                    failed_indices=restored_failed_indices,
                    completed_indices=restored_completed_indices,
                )

        if (
            file_type == "txt"
            and self._project_repository is not None
            and getattr(self._project_repository, "_book_registry", None) is not None
            and project is None
        ):
            logger.error("项目书籍身份未能完成登记，拒绝启动写入：%s", file_path)
            self._write_locks.release(write_key)
            if output_lease is not None:
                _release_lease(output_lease)
            return False

        with self._lock:
            if task_id in self._tasks:
                self._write_locks.release(write_key)
                if output_lease is not None:
                    _release_lease(output_lease)
                return False
            slot = _TaskSlot(
                task_id=task_id,
                file_path=file_path,
                file_name=file_name,
                file_type=file_type,
                mapping_dir=mapping_dir,
                source_lines=list(source_lines),
                target_lines=restored_target_lines,
                checkpoint=CheckpointCoordinator(task_id),
                source_fingerprint=source_fingerprint,
                project=project,
                manually_edited_indices=set(restored_manually_edited),
                completed_indices=set(restored_completed_indices),
                # §6.3：恢复已持久化的上下文模式与用户预算。旧项目缺字段时
                # 按普通模式读取，不触发全量重译。
                context_policy=_restored_context_policy(project),
            )
            slot.failed_indices = list(restored_failed_indices)
            slot.write_lease = output_lease
            slot.wait_reason = f"等待书籍写入权限：{blocked_reason}" if blocked_reason else ""
            slot.refresh_after_lease = bool(blocked_reason)
            directory = getattr(self._usage_ledger, "directory", None)
            if isinstance(directory, Path | str):
                key = hashlib.sha256(
                    json.dumps(
                        [
                            str(Path(file_path).resolve()),
                            str(mapping_dir),
                            source_fingerprint
                            or hashlib.sha256("\n".join(source_lines).encode()).hexdigest(),
                        ],
                        ensure_ascii=False,
                        default=str,
                    ).encode()
                ).hexdigest()
                slot.wait_path = Path(directory) / "queue_wait" / (key + ".json")
                if slot.wait_path.is_file() and not blocked_reason:
                    try:
                        saved = json.loads(slot.wait_path.read_text(encoding="utf8"))
                        if (
                            isinstance(saved, dict)
                            and saved.get("version") == 1
                            and saved.get("pending")
                            and self._compute_missing_indices_locked(slot)
                        ):
                            slot.billing_book_id = str(saved.get("book_id", ""))
                            slot.state = QueueTaskState.PAUSED
                            slot.wait_reason = slot.budget_wait = (
                                "等待预算：请核对预算和价格后继续未完成行。"
                            )
                    except (OSError, ValueError):
                        logger.warning("无法读取预算暂停记录，请核对预算后继续。")
            if lock_error is not None:
                self._mark_output_error_locked(slot, lock_error)
            self._tasks[task_id] = slot
            self._task_order.append(task_id)
        self._wake_event.set()
        return True

    # ── P1-UX-2：项目仓库辅助 ──────────────────────────

    def _handle_fingerprint_mismatch(
        self,
        *,
        file_path: str,
        new_fingerprint: str,
        source_lines: List[str],
        existing: TranslationProject | None,
        restored_target_lines: List[str],
        restored_manually_edited: set,
        restored_failed_indices: List[int],
        restored_completed_indices: set,
    ) -> None:
        """P1-UX-2：处理指纹不匹配场景（源文件内容已变化）。

        - 同路径历史项目存在时，询问用户：新任务 / 尝试映射 / 放弃旧进度。
        - "map"：若行数相同，复用旧译文与行级标记。
        - "discard"：删除旧项目。
        - "new" 或无回调：不恢复任何状态。

        所有修改直接写回传入的可变集合/列表，调用方据此创建新项目。
        """
        repository = getattr(self, "_project_repository", None)
        if repository is None:
            return

        if existing is not None:
            # existing 是同 ID 加载的：指纹不匹配说明 fingerprint 字段与当前不符，
            # 但 project_id 由 (path, fingerprint) 决定，所以 existing 的 fingerprint
            # 应当与 new_fingerprint 相同——此处分支理论上不可达。
            # 真正的"指纹变化"通过 find_by_source_path 检测。
            pass

        same_path_project = repository.find_by_source_path(file_path)
        if same_path_project is None:
            return
        if same_path_project.source_fingerprint == new_fingerprint:
            # 已被 find_by_project_id 覆盖，不会到这里
            return

        choice = "new"
        callback = self._fingerprint_mismatch_callback
        if callback is not None:
            try:
                result = callback(
                    {
                        "file_path": file_path,
                        "old_fingerprint": same_path_project.source_fingerprint,
                        "new_fingerprint": new_fingerprint,
                        "old_total_lines": len(same_path_project.original_lines),
                        "new_total_lines": len(source_lines),
                    }
                )
                if result in ("new", "map", "discard"):
                    choice = result
            except Exception as exc:  # noqa: BLE001
                logger.warning("指纹变化回调异常，默认按新建处理: %s", exc)

        if choice == "discard":
            try:
                repository.delete(same_path_project.project_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("删除旧项目失败: %s", exc)
            return

        if choice == "map":
            # 仅在行数相同时复用，避免错位
            if len(same_path_project.original_lines) != len(source_lines):
                logger.info(
                    "指纹变化且行数不同（旧 %d / 新 %d），不映射旧进度",
                    len(same_path_project.original_lines),
                    len(source_lines),
                )
                return
            if len(same_path_project.translated_lines) == len(source_lines):
                restored_target_lines[:] = list(same_path_project.translated_lines)
            restored_manually_edited.update(same_path_project.manually_edited_indices)
            restored_failed_indices.extend(same_path_project.failed_indices)
            restored_completed_indices.update(same_path_project.completed_indices)
            logger.info(
                "指纹变化但用户选择映射，复用旧译文 %d 行",
                sum(1 for t in restored_target_lines if t and t.strip()),
            )
        # choice == "new"：不恢复任何状态

    def _create_new_project(
        self,
        *,
        file_path: str,
        source_fingerprint: str,
        file_type: str,
        mapping_dir: str,
        source_lines: List[str],
        target_lines: List[str],
        manually_edited: set,
        failed_indices: List[int],
        completed_indices: set,
    ) -> TranslationProject | None:
        """P1-UX-2：创建新项目并保存初始状态。失败不阻塞任务添加。"""
        if self._project_repository is None:
            return None
        try:
            project = self._project_repository.create(
                source_path=file_path,
                source_fingerprint=source_fingerprint,
                file_type=file_type,
                mapping_dir=mapping_dir,
                original_lines=source_lines,
            )
            project.translated_lines = list(target_lines)
            project.manually_edited_indices = set(manually_edited)
            project.failed_indices = set(failed_indices)
            project.completed_indices = set(completed_indices)
            self._project_repository.save(project)
            return project
        except Exception as exc:  # noqa: BLE001
            logger.warning("创建新项目失败，任务仍会继续: %s", exc)
            return None

    def remove_task(self, task_id: str) -> bool:
        """请求移除任务。实际清理在 Coordinator 线程完成。"""
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                return False
            # running/pause_requested 不允许直接移除（需先取消）
            if slot.state in (
                QueueTaskState.RUNNING,
                QueueTaskState.PAUSE_REQUESTED,
                QueueTaskState.FINALIZING,
            ):
                return False
        self.submit_command("remove", task_id)
        return True

    # ── 快照接口（Tk 主线程轮询） ────────────────────────

    def get_snapshot(self) -> QueueSnapshot | None:
        """返回最新不可变快照。无任务时返回 None。"""
        with self._snapshot_lock:
            return self._latest_snapshot

    # ── 调度线程主循环 ──────────────────────────────────

    def _run(self) -> None:
        """Coordinator 主循环（§6.2 伪代码）。"""
        while True:
            try:
                # 1. 排空命令
                self._drain_commands()
                # 2. 收割完成的 Outcome
                self._drain_completed_outcomes()
                # 2.5 回填锁外 finalizer 的终态
                self._drain_finalizers()
                # 3. 应用结果 + 调度检查点
                self._apply_pending_outcomes()
                # 4. 派发新批次
                self._dispatch()
                # 5. 检查终态任务并触发检查点 flush
                self._handle_terminal_tasks()
                # 6. 发布快照
                self._publish_snapshot()
            except Exception:  # noqa: BLE001
                logger.exception("Coordinator 主循环异常")

            with self._lock:
                # 关闭中：drain 在途后退出
                if (
                    self._closed
                    and not self._in_flight
                    and not self._finalizing
                    and not any(s.pending_batches for s in self._tasks.values())
                ):
                    self._finalizer_executor.shutdown(wait=False, cancel_futures=True)
                    return
            # 等待下一个事件
            self._wait_for_events(timeout=0.5)

    def _wait_for_events(self, timeout: float) -> None:
        """等待命令、Future 完成或 limiter cooldown 到期。"""
        wait_timeout = timeout
        with self._lock:
            limiters = {slot.limiter for slot in self._tasks.values() if slot.limiter is not None}
        for limiter in limiters:
            if limiter.is_blocked():
                remaining = limiter.cooldown_remaining()
                if remaining > 0:
                    wait_timeout = min(wait_timeout, remaining)
        self._wake_event.wait(timeout=max(0.0, wait_timeout))
        self._wake_event.clear()

    # ── 命令处理 ────────────────────────────────────────

    def _drain_commands(self) -> None:
        with self._lock:
            commands = list(self._commands)
            self._commands.clear()
        for cmd in commands:
            try:
                self._apply_command(cmd)
            except Exception:  # noqa: BLE001
                logger.exception("应用命令失败: %s", cmd)

    def _apply_command(self, cmd: _Command) -> None:
        if cmd.kind == "start":
            self._cmd_start_task(cmd.task_id)
        elif cmd.kind == "start_all":
            self._cmd_start_all()
        elif cmd.kind == "pause":
            self._cmd_pause_task(cmd.task_id)
        elif cmd.kind == "pause_all":
            self._cmd_pause_all()
        elif cmd.kind == "resume":
            self._cmd_resume_task(cmd.task_id)
        elif cmd.kind == "cancel":
            self._cmd_cancel_task(cmd.task_id)
        elif cmd.kind == "cancel_all":
            self._cmd_cancel_all()
        elif cmd.kind == "start_all_long":
            request = cmd.payload if isinstance(cmd.payload, LongContextStartRequest) else None
            self._cmd_start_all_long(request)
        elif cmd.kind == "remove":
            self._cmd_remove_task(cmd.task_id)
        elif cmd.kind == "close":
            pass  # 由 close() 处理

    def _cmd_start_task(self, task_id: str | None) -> None:
        if task_id is None:
            return
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                return
            # 从 PENDING/PAUSED/CANCELLED/ERROR/PARTIAL 都可以开始/重启。
            # 任务会在活动窗口有空位时才真正 prepare，避免大队列一次性
            # 创建 O(任务数) 的连接池、心跳线程和批次计划。
            if slot.state in (
                QueueTaskState.RUNNING,
                QueueTaskState.PREPARING,
                QueueTaskState.READY,
                QueueTaskState.PAUSE_REQUESTED,
            ):
                return
            slot.start_requested = True
            slot.lease_retry_at = 0.0
            self._activate_pending_tasks_locked()

    def _cmd_start_all(self) -> None:
        with self._lock:
            for task_id in list(self._task_order):
                slot = self._tasks.get(task_id)
                if slot is None:
                    continue
                if slot.state in (
                    QueueTaskState.PENDING,
                    QueueTaskState.PAUSED,
                    QueueTaskState.CANCELLED,
                    QueueTaskState.ERROR,
                    QueueTaskState.PARTIAL,
                ):
                    slot.start_requested = True
            self._activate_pending_tasks_locked()

    def _cmd_start_all_long(self, request: LongContextStartRequest | None) -> None:
        """超长上下文模式的批量启动（LC-04）。

        只处理命令载荷中冻结的目标集合，且只对点击时符合原 ``start_all``
        启动条件的任务生效：运行中、取消处理中、保存中的任务不切换模式。

        重要：切换模式会为这些任务创建**新的 attempt**（新 attempt_id、新批次
        规划）。已经跑完的行不会重译，符合"只处理未完成行"的语义。
        """
        if request is None or not request.context_policy.is_long:
            return
        with self._lock:
            for task_id in request.task_ids:
                slot = self._tasks.get(task_id)
                if slot is None:
                    continue
                if slot.state not in (
                    QueueTaskState.PENDING,
                    QueueTaskState.PAUSED,
                    QueueTaskState.CANCELLED,
                    QueueTaskState.ERROR,
                    QueueTaskState.PARTIAL,
                ):
                    # 运行中 / 取消处理中（FINALIZING）/ 已完成：不切换模式。
                    continue
                slot.context_policy = request.context_policy
                slot.start_requested = True
            self._activate_pending_tasks_locked()

    def _active_task_count_locked(self) -> int:
        """Return the number of tasks which currently own runnable resources."""
        return sum(
            slot.state
            in (
                QueueTaskState.READY,
                QueueTaskState.PREPARING,
                QueueTaskState.RUNNING,
                QueueTaskState.PAUSE_REQUESTED,
            )
            for slot in self._tasks.values()
        )

    def _activate_pending_tasks_locked(self) -> None:
        """Prepare queued start requests up to ``max_active_tasks`` fairly.

        Callers hold ``_lock``.  Tasks retain insertion order so a terminal
        task releases its active window to the earliest waiting task.
        """
        max_active = max(1, self._policy.max_active_tasks)
        for task_id in self._task_order:
            slot = self._tasks.get(task_id)
            if slot is None or not slot.start_requested:
                continue
            if slot.state not in (
                QueueTaskState.PENDING,
                QueueTaskState.PAUSED,
                QueueTaskState.CANCELLED,
                QueueTaskState.ERROR,
                QueueTaskState.PARTIAL,
            ):
                continue
            if self._active_task_count_locked() >= max_active:
                # S1-6：把不可见的上限等待变成用户可读的排队原因。
                slot.wait_reason = f"等待空闲任务槽（上限 {max_active} 个并行任务）"
                continue
            if slot.write_lease is None:
                now = time.monotonic()
                if now < slot.lease_retry_at:
                    continue
                write_key = self._write_key_for(slot.file_path, slot.file_type, slot.mapping_dir)
                try:
                    lease, reason = self._acquire_output_lease(write_key, slot.task_id)
                except OSError as exc:
                    self._mark_output_error_locked(slot, exc)
                    continue
                if reason:
                    slot.wait_reason = f"等待书籍写入权限：{reason}"
                    slot.refresh_after_lease = True
                    slot.lease_retry_at = now + slot.lease_retry_delay
                    slot.lease_retry_delay = min(5.0, slot.lease_retry_delay * 2)
                    continue
                if slot.refresh_after_lease:
                    try:
                        self._reload_waiting_output_locked(slot)
                    except (OSError, ValueError, RuntimeError) as exc:
                        if lease is not None:
                            _release_lease(lease)
                        self._mark_output_error_locked(slot, exc)
                        continue
                    slot.refresh_after_lease = False
                slot.write_lease = lease
                slot.lease_retry_at = 0.0
                slot.lease_retry_delay = 0.5
            slot.wait_reason = ""
            self._prepare_attempt_locked(slot)
            # A failed preparation is terminal and should not be retried until
            # the user explicitly starts the task again.
            if slot.state == QueueTaskState.ERROR:
                slot.start_requested = False

    def _mark_output_error_locked(self, slot: _TaskSlot, error: Exception) -> None:
        slot.state = QueueTaskState.ERROR
        slot.start_requested = False
        slot.wait_reason = ""
        slot.error_message = f"无法打开或校验输出，请检查路径和权限后重试：{error}"
        slot.actionable_error = classify_error(error)

    def _reload_waiting_output_locked(self, slot: _TaskSlot) -> None:
        """A writer may have saved newer text while this task waited for its output."""
        project = None
        repository = self._project_repository
        if slot.file_type == "txt" and slot.project is not None and repository is not None:
            project = repository.load(slot.project.project_id)
            if (
                project is None
                or project.source_fingerprint != slot.source_fingerprint
                or project.original_lines != slot.source_lines
                or len(project.translated_lines) != len(slot.source_lines)
                or compute_file_fingerprint(Path(slot.file_path)) != slot.source_fingerprint
            ):
                raise ValueError("等待期间项目或原文已变化，请取消任务后重新导入")
        if slot.file_type == "epub" and slot.mapping_dir:
            sources, targets = self._epub_processor.load_content_mapping(slot.mapping_dir)
            if list(sources) != slot.source_lines:
                raise ValueError("等待期间原文已变化，请取消任务后重新导入")
            targets = list(targets)
        else:
            output = Path(
                self._write_key_for(slot.file_path, slot.file_type, slot.mapping_dir).split(":", 1)[
                    1
                ]
            )
            if not output.exists():
                if project is None:
                    return
                targets = list(project.translated_lines)
            else:
                content = self._file_handler.read_file(str(output))
                if not isinstance(content, str):
                    raise ValueError("无法读取最新输出")
                targets = content.splitlines()
        if len(targets) > len(slot.source_lines):
            raise ValueError("输出行数已变化，请先核对书籍")
        targets = targets + [""] * (len(slot.source_lines) - len(targets))
        if project is not None:
            if targets != project.translated_lines:
                raise ValueError("最新输出与项目记录不一致，请先核对书籍，未恢复自动翻译")
            slot.project = project
            slot.manually_edited_indices = set(project.manually_edited_indices)
            slot.completed_indices = set(project.completed_indices)
            slot.failed_indices = sorted(project.failed_indices)
        else:
            slot.completed_indices = {i for i, target in enumerate(targets) if target.strip()}
        slot.target_lines = targets
        slot.failed_indices = [i for i in slot.failed_indices if i not in slot.completed_indices]

    def _deliver_thinking_notice(self, task_id: str, attempt_id: str, message: str) -> None:
        """Publish worker diagnostics immediately; never call Tk from a worker."""
        with self._lock:
            slot = self._tasks.get(task_id)
            if self._closed or slot is None or slot.attempt_id != attempt_id:
                return
            if slot.thinking_notice is None:
                slot.thinking_notice = message
        self._wake_event.set()

    def _glossary_runtime_for_slot(self, slot: _TaskSlot):
        """Build the per-book glossary runtime for one task slot, or ``None``.

        EPUB 任务用映射目录作为书籍身份；TXT 任务复用项目 ID。构建失败只
        记录日志并退回全局规则，不得阻断任务启动。
        """
        from ..application.glossary_runtime import (
            runtime_for_mapping_dir,
            runtime_for_project,
        )

        try:
            project = slot.project
            series_books_dir = None
            if self._project_repository is not None:
                series_books_dir = getattr(self._project_repository, "books_dir", None)
            if series_books_dir is None and self._app_paths is not None:
                data_dir = getattr(self._app_paths, "data_dir", None)
                if data_dir is not None:
                    from pathlib import Path

                    series_books_dir = Path(str(data_dir)) / "books"

            def series_provider(book_id: str, language: str):
                if series_books_dir is None:
                    return ()
                from ..application.series_service import load_series_rules_for_book

                return load_series_rules_for_book(series_books_dir, book_id, language)

            if slot.file_type == "epub" and slot.mapping_dir:
                return runtime_for_mapping_dir(
                    self._config_manager,
                    slot.mapping_dir,
                    source_lines=slot.source_lines,
                    chapter_ids=getattr(slot.project, "line_chapter_ids", ()) or (),
                    series_rules_provider=series_provider,
                )
            if project is not None and self._project_repository is not None:
                return runtime_for_project(
                    self._config_manager,
                    self._project_repository.projects_dir,
                    project.project_id,
                    books_dir=getattr(self._project_repository, "books_dir", None),
                    source_lines=slot.source_lines,
                    chapter_ids=getattr(project, "line_chapter_ids", ()) or (),
                    series_rules_provider=series_provider,
                )
        except Exception as exc:  # noqa: BLE001 - 术语运行时失败不阻断任务
            logger.warning("任务 %s 的本书术语运行时构建失败: %s", slot.task_id, exc)
        return None

    def _prepare_attempt_locked(self, slot: _TaskSlot) -> None:
        """准备一次新的翻译尝试：生成 attempt_id、重建引擎、规划批次。

        在持有 ``self._lock`` 时调用。
        """
        # 关闭旧引擎（重启覆盖前必须 close，§3.5）
        self._close_engine_locked(slot)
        # 生成新 attempt_id
        slot.attempt_id = uuid.uuid4().hex[:12]
        slot.cancel_event = threading.Event()
        slot.error_message = None
        slot.failed_indices = []
        slot.progress = 0.0
        slot.completed_batch_ids = set()
        slot.in_flight_batches = {}
        slot.pending_batches = deque()
        self._unregister_limiter_consumer_locked(slot)
        slot.limiter = None
        slot.completed_lines = 0
        # P1-UX-3：任务恢复时清空旧错误（开始新一轮 attempt）
        slot.actionable_error = None
        slot.start_requested = False
        slot.finalization_scheduled = False
        slot.finalization_complete = False
        slot.final_state_hint = None
        slot.thinking_notice = None
        slot.budget_wait = ""
        slot.wait_reason = ""
        # Boundary 2: admission is resolved before planning and before any
        # cache/HTTP work.  A denied model becomes a terminal ERROR; other
        # tasks continue to be scheduled.
        api_config = self._config_manager.get_api_config()
        admission = resolve_translation_admission(api_config)
        try:
            require_translation_admission(admission)
        except TranslationAdmissionError as exc:
            slot.state = QueueTaskState.ERROR
            slot.error_message = str(exc)
            slot.actionable_error = classify_error(exc)
            log_classified_error(
                exc,
                slot.actionable_error,
                context={"task_id": slot.task_id, "phase": "admission"},
            )
            return
        thinking_supported = supports_thinking_disable(api_config)
        slot.execution_runtime = TranslationExecutionRuntime(
            run_id=f"queue:{slot.task_id}",
            attempt_id=slot.attempt_id,
            initial_state=(
                ThinkingState.OFF_REQUESTED if thinking_supported else ThinkingState.UNKNOWN
            ),
            notice_callback=lambda message, task_id=slot.task_id, attempt_id=slot.attempt_id: (
                self._deliver_thinking_notice(task_id, attempt_id, message)
            ),
        )
        # The slow-thinking notice is claimed only when a real request starts
        # (the transport sink), so pure cache replays do not emit it.
        # 超长上下文翻译的互斥校验必须在准备阶段拦住：小模型模式强制逐行，
        # 与超长批次语义冲突，不得静默覆盖任一方设置。
        if slot.context_policy.is_long:
            app_config = self._config_manager.get_app_config()
            if bool(app_config.get(SMALL_MODEL_MODE_CONFIG_KEY, False)):
                slot.state = QueueTaskState.ERROR
                slot.error_message = _SMALL_MODEL_LONG_CONTEXT_CONFLICT_MESSAGE
                slot.actionable_error = classify_error(
                    ValueError(_SMALL_MODEL_LONG_CONTEXT_CONFLICT_MESSAGE)
                )
                return
        slot.state = QueueTaskState.PREPARING

        # API client creation and context construction can allocate sockets or
        # initialize a provider runtime. Keep that work outside the coordinator
        # state lock, then validate the attempt before accepting its result.
        if self._cache_dir is None:
            engine = TranslatorEngine(self._config_manager)
        else:
            engine = TranslatorEngine(self._config_manager, cache_dir=self._cache_dir)
        # 实体术语方案 §5/§8：本书规则只作用于本书任务，绝不跨书污染。
        # TXT 任务挂在项目 ID 上，EPUB 任务挂在其映射目录（书籍身份）上。
        engine.glossary_runtime = self._glossary_runtime_for_slot(slot)
        engine.usage_ledger = self._usage_ledger
        engine.usage_origin = "queue"
        try:
            from ..application.usage_ledger import FEATURE_TEXT

            engine.usage_feature = FEATURE_TEXT
        except Exception:  # noqa: BLE001 - 旧兼容替身不阻断准备
            pass
        engine.consumption_run_id = f"queue:{slot.task_id}:{slot.attempt_id}"
        book_identity = getattr(engine.glossary_runtime, "book_id", "") or getattr(
            slot.project, "book_id", ""
        )
        if not book_identity:
            if slot.file_type == "txt" and slot.project is not None:
                book_identity = str(slot.project.project_id)
            elif slot.mapping_dir:
                from ..application.image_workflow import book_id_for_mapping

                book_identity = book_id_for_mapping(slot.mapping_dir)
            else:
                book_identity = (
                    f"queue:{slot.wait_path.stem}" if slot.wait_path else f"queue:{slot.task_id}"
                )
        slot.billing_book_id = str(book_identity)
        engine.term_book_id = book_identity
        engine.usage_session_scope = f"queue:{slot.task_id}"
        slot.engine = engine
        slot.session_owned = True
        preparation_error: Exception | None = None
        preparation_stage = "engine_init"
        run_context = None
        input_token_budget = 0
        resolved_budget = None
        self._lock.release()
        try:
            engine._ensure_api()
            # Prefer the actual transport instance's decision so the attempt
            # snapshot and its HTTP requests share one identity digest.
            api_admission = getattr(engine.api, "_admission", None)
            if isinstance(api_admission, AdmissionDecision):
                admission = api_admission
                require_translation_admission(admission)
            preparation_stage = "run_context"
            # 超长模式：预算由任务自己的策略解析（不受全局 QueuePolicy 的行数/
            # token 上限影响），并把预算快照放进 run_context 供全部批次复用。
            # 普通模式保持原有解析顺序与语义。
            context_kwargs: dict[str, Any] = {}
            if slot.context_policy.is_long:
                resolved_budget = engine.resolve_run_budget(slot.context_policy)
                input_token_budget = resolved_budget.batch_budget_tokens
                context_kwargs["budget"] = resolved_budget
            else:
                preparation_stage = "input_budget"
                input_token_budget = engine.compute_input_token_budget(
                    self._policy.target_batch_input_tokens
                )
            if admission is not None and _accepts_keyword(engine.build_run_context, "admission"):
                context_kwargs["admission"] = admission
            if not _accepts_keyword(engine.build_run_context, "budget"):
                context_kwargs.pop("budget", None)
            run_context = engine.build_run_context(**context_kwargs)
            if resolved_budget is not None:
                logger.info(
                    "queue_budget_context task=%s mode=%s U=%s C=%s S=%s K=%s policy=%s "
                    "admission=%s",
                    slot.task_id,
                    resolved_budget.mode.value,
                    resolved_budget.requested_context_tokens,
                    resolved_budget.effective_context_tokens,
                    resolved_budget.safety_margin_tokens,
                    resolved_budget.model_max_output_tokens,
                    resolved_budget.policy_version,
                    admission.source.value if admission is not None else None,
                )
            # One attempt-level sink shared by all concurrent BatchJobs of this
            # attempt.  It writes only to this attempt's runtime, so a later
            # attempt or a different task can never receive these events.
            api = getattr(engine, "api", None)
            sink_setter = getattr(api, "set_translation_observation_sink", None)
            if callable(sink_setter) and slot.execution_runtime is not None:
                runtime = slot.execution_runtime

                def _attempt_sink(evidence, *, _runtime=runtime):
                    _runtime.observe(
                        evidence,
                        run_id=_runtime.run_id,
                        attempt_id=_runtime.attempt_id,
                    )

                sink_setter(_attempt_sink)
        except Exception as exc:  # noqa: BLE001
            preparation_error = exc
        finally:
            self._lock.acquire()

        if self._closed or slot.cancel_event.is_set() or slot.state != QueueTaskState.PREPARING:
            self._close_engine_locked(slot)
            return

        if preparation_error is not None:
            logger.error("任务 %s 准备失败: %s", slot.task_id, preparation_error)
            slot.state = QueueTaskState.ERROR
            slot.error_message = f"准备任务失败：{preparation_error}"
            # P1-UX-3：引擎初始化失败大概率是认证/配置问题，归类后 UI 显示
            actionable = classify_error(preparation_error)
            slot.actionable_error = actionable
            log_classified_error(
                preparation_error,
                actionable,
                context={"task_id": slot.task_id, "phase": preparation_stage},
            )
            self._close_engine_locked(slot)
            return

        # 一个 attempt 固定使用准备完成时的 limiter。_active_limiter 只保留
        # 给当前 UI 指标和新任务的默认视图，不能替代 slot 的所有权。
        slot.limiter = self._get_or_create_limiter_locked()

        # 只翻译缺失行（R2-BUG-024）
        # P1-UX-2：跳过手工编辑行（不被自动任务覆盖）和显式完成行
        # （译文非空 OR 之前已成功的行）。空字符串可能是有效译文结果，
        # 所以显式 completed_indices 优先于"译文非空"判定。
        missing_indices = self._compute_missing_indices_locked(slot)
        slot.total_to_translate = len(missing_indices)

        # 空内容：直接标记完成并保存（R2-BUG-027）
        if not missing_indices:
            self._schedule_checkpoint_save_locked(slot)
            slot.state = QueueTaskState.COMPLETED
            slot.progress = 100.0
            return

        # 规划批次
        assert run_context is not None
        slot.resolved_budget = resolved_budget
        if slot.context_policy.is_long:
            assert resolved_budget is not None
            try:
                jobs = plan_long_context_batches(
                    slot.source_lines,
                    missing_indices,
                    budget=resolved_budget,
                    run_context=run_context,
                )
            except BatchPlanningError as exc:
                # 预算不足（单行过大 / 协议开销占满）必须成为可操作错误，
                # 不能空转，也不能绕过预算硬发。
                logger.error("任务 %s 超长上下文规划失败: %s", slot.task_id, exc)
                slot.state = QueueTaskState.ERROR
                slot.error_message = str(exc)
                slot.actionable_error = classify_error(exc)
                log_classified_error(
                    exc,
                    slot.actionable_error,
                    context={"task_id": slot.task_id, "phase": "long_context_planning"},
                )
                self._close_engine_locked(slot)
                return
        else:
            jobs = plan_batches(
                slot.source_lines,
                missing_indices,
                self._policy,
                run_context,
                input_token_budget,
            )
        # 填充 task_id 和 attempt_id
        filled_jobs = [
            BatchJob(
                task_id=slot.task_id,
                attempt_id=slot.attempt_id,
                batch_id=j.batch_id,
                source_indices=j.source_indices,
                source_lines=j.source_lines,
                estimated_input_tokens=j.estimated_input_tokens,
                run_context=j.run_context,
                output_budget_tokens=j.output_budget_tokens,
                budget_decision=j.budget_decision,
            )
            for j in jobs
        ]
        slot.pending_batches = deque(filled_jobs)
        self._ensure_limiter_consumer_locked(slot)
        slot.state = QueueTaskState.READY

    def _compute_missing_indices_locked(self, slot: _TaskSlot) -> List[int]:
        """P1-UX-2：计算待翻译行索引。

        跳过规则（按优先级）：
        1. 原文为空或纯空白：不翻译（保留空行）。
        2. 在 ``manually_edited_indices`` 中：用户已手工处理，不自动覆盖。
        3. 在 ``completed_indices`` 中：之前已成功翻译，不重译。

        兜底：译文非空且非空白视为完成，兼容未接入项目仓库的路径
        （如 EPUB 旧路径或外部修改过的 target_lines）。
        """
        missing: List[int] = []
        for i in range(len(slot.source_lines)):
            src = slot.source_lines[i]
            if not src or not src.strip():
                continue
            if i in slot.manually_edited_indices:
                continue
            if i in slot.completed_indices:
                continue
            if i < len(slot.target_lines):
                t = slot.target_lines[i]
                if t and t.strip():
                    # 兜底：未显式标记完成但译文非空（旧路径兼容）
                    continue
            missing.append(i)
        return missing

    def _cmd_pause_task(self, task_id: str | None) -> None:
        if task_id is None:
            return
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                return
            if slot.state == QueueTaskState.PENDING:
                slot.start_requested = False
                slot.state = QueueTaskState.PAUSED
            elif slot.state == QueueTaskState.READY and not slot.in_flight_batches:
                slot.state = QueueTaskState.PAUSED
                self._unregister_limiter_consumer_locked(slot)
            elif slot.state in (QueueTaskState.RUNNING, QueueTaskState.READY):
                slot.state = QueueTaskState.PAUSE_REQUESTED
                self._unregister_limiter_consumer_locked(slot)
            elif slot.state == QueueTaskState.PAUSE_REQUESTED:
                pass  # 已请求暂停

    def _cmd_pause_all(self) -> None:
        with self._lock:
            for slot in self._tasks.values():
                if slot.state == QueueTaskState.READY and not slot.in_flight_batches:
                    slot.state = QueueTaskState.PAUSED
                    self._unregister_limiter_consumer_locked(slot)
                elif slot.state in (QueueTaskState.RUNNING, QueueTaskState.READY):
                    slot.state = QueueTaskState.PAUSE_REQUESTED
                    self._unregister_limiter_consumer_locked(slot)

    def _cmd_resume_task(self, task_id: str | None) -> None:
        if task_id is None:
            return
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                return
            if slot.state == QueueTaskState.PAUSED:
                # Resume participates in the active window just like a new
                # start.  Paused tasks retain their existing batches.
                slot.start_requested = True
                slot.lease_retry_at = 0.0
                self._activate_pending_tasks_locked()

    def _cmd_cancel_task(self, task_id: str | None) -> None:
        if task_id is None:
            return
        engine: TranslatorEngine | None = None
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                return
            if slot.state in (QueueTaskState.COMPLETED, QueueTaskState.CANCELLED):
                return
            # 立即删除未提交 Job
            slot.pending_batches.clear()
            # 取消令牌：在途请求看到后中止
            slot.cancel_event.set()
            # bump attempt_id：旧 Outcome 一律丢弃（§9.3）
            slot.attempt_id = uuid.uuid4().hex[:12]
            # 停止引擎（关闭该任务的 API 客户端，不影响其他任务）
            engine = slot.engine
            slot.state = QueueTaskState.CANCELLED
            slot.start_requested = False
            self._unregister_limiter_consumer_locked(slot)
        if engine is not None:
            self._stop_engine(engine)

    def _cmd_cancel_all(self) -> None:
        engines: list[TranslatorEngine] = []
        with self._lock:
            for slot in self._tasks.values():
                if slot.state in (QueueTaskState.COMPLETED, QueueTaskState.CANCELLED):
                    continue
                slot.pending_batches.clear()
                slot.cancel_event.set()
                slot.attempt_id = uuid.uuid4().hex[:12]
                if slot.engine is not None:
                    engines.append(slot.engine)
                slot.state = QueueTaskState.CANCELLED
                slot.start_requested = False
                self._unregister_limiter_consumer_locked(slot)
        for engine in engines:
            self._stop_engine(engine)

    def _cmd_remove_task(self, task_id: str | None) -> None:
        if task_id is None:
            return
        checkpoint: CheckpointCoordinator | None = None
        engine: TranslatorEngine | None = None
        final_snapshot: CheckpointSnapshot | None = None
        slot: _TaskSlot | None = None
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                return
            # 清理 pending
            slot.pending_batches.clear()
            slot.cancel_event.set()
            checkpoint = slot.checkpoint
            # Removing a paused/terminal task needs one final consistent copy,
            # but the subsequent flush and close must happen outside this lock.
            if checkpoint is not None and slot.write_lease is not None:
                slot.checkpoint_generation += 1
                snapshot_data = {
                    "target_lines": list(slot.target_lines),
                    "failed_indices": list(slot.failed_indices),
                    "manually_edited_indices": set(slot.manually_edited_indices),
                    "completed_indices": set(slot.completed_indices),
                    "context_mode": slot.context_policy.mode.value,
                    "context_window_tokens": slot.context_policy.context_window_tokens,
                    "budget": slot.resolved_budget,
                }
                save_fn = self._make_save_fn(slot, snapshot_data)
                if save_fn is not None:
                    final_snapshot = CheckpointSnapshot(
                        task_id=slot.task_id,
                        generation=slot.checkpoint_generation,
                        save_fn=save_fn,
                    )
            engine = slot.engine
            slot.engine = None
            slot.checkpoint = None
            self._unregister_limiter_consumer_locked(slot)
            # 从注册表移除
            self._tasks.pop(task_id, None)
            if task_id in self._task_order:
                self._task_order.remove(task_id)
        if checkpoint is not None and final_snapshot is not None:
            checkpoint.mark_dirty(final_snapshot)

        def _release_after_finalization(_future: Future) -> None:
            if slot is not None:
                self._release_write_lock(slot)
            self._wake_event.set()

        finalizer = self._finalizer_executor.submit(
            self._finalize_task_resources,
            checkpoint,
            engine,
        )
        finalizer.add_done_callback(_release_after_finalization)

    # ── 结果收割与应用 ──────────────────────────────────

    def _drain_completed_outcomes(self) -> None:
        """收割已完成的 future，构造待应用 Outcome 列表。"""
        if not self._in_flight:
            return
        done, _ = wait(tuple(self._in_flight), timeout=0.0, return_when=FIRST_COMPLETED)
        for future in done:
            meta = self._in_flight.pop(future, None)
            if meta is None:
                continue
            task_id, batch_id = meta.task_id, meta.batch_id
            # 与派发时的 try_acquire 成对。不能释放“当前” limiter：设置切换
            # 后，当前 limiter 可能已经属于另一批任务。
            meta.limiter.release(consumer_id=meta.consumer_id)
            try:
                outcome: BatchOutcome = future.result()
            except Exception as exc:  # noqa: BLE001
                logger.exception("BatchJob future 异常: task=%s batch=%s", task_id, batch_id)
                # 合成失败 Outcome
                with self._lock:
                    slot = self._tasks.get(task_id)
                    attempt_id = slot.attempt_id if slot else ""
                    src_indices: Tuple[int, ...] = ()
                    src_len = 0
                    if slot is not None:
                        # Keep the in-flight entry so _apply_outcome can pop
                        # it and still run failure/completion bookkeeping.
                        job = slot.in_flight_batches.get(batch_id)
                        if job is not None:
                            src_indices = job.source_indices
                            src_len = len(job.source_lines)
                outcome = BatchOutcome(
                    task_id=task_id,
                    attempt_id=attempt_id,
                    batch_id=batch_id,
                    source_indices=src_indices,
                    translated_lines=tuple(),
                    failed_relative_indices=tuple(range(src_len)),
                    retry_count=0,
                    rate_limited=False,
                    retry_after_seconds=None,
                    request_seconds=0.0,
                    error_message=f"Worker 异常: {exc}",
                )
            self._pending_outcomes.append(outcome)

    def _apply_pending_outcomes(self) -> None:
        """应用 Outcome：attempt_id 校验 + 按 source_indices 写回 + 状态更新。"""
        if not self._pending_outcomes:
            return
        outcomes = list(self._pending_outcomes)
        self._pending_outcomes.clear()
        for outcome in outcomes:
            self._apply_outcome(outcome)

    def _apply_outcome(self, outcome: BatchOutcome) -> None:
        """应用单个 Outcome（§10.1）。

        步骤：
        1. 校验 attempt_id（不匹配丢弃，§9.3）
        2. 校验返回长度和相对失败索引
        3. 通过 source_indices 写回固定位置
        4. 成功译文非空时才覆盖
        5. 更新完成数、失败数和指标
        6. 标记 dirty 触发检查点保存
        7. 状态转换
        """
        with self._lock:
            slot = self._tasks.get(outcome.task_id)
            if slot is None:
                return
            # attempt_id 校验：取消/重启后旧 Outcome 一律丢弃
            if outcome.attempt_id != slot.attempt_id:
                # 只清理确实属于该旧 attempt 的批次。新 attempt 会从 0 重新
                # 编号 batch_id，直接 pop 会把新 attempt 正在执行的同号批次
                # 从跟踪表里误删，导致其译文被丢弃。
                stale_job = slot.in_flight_batches.get(outcome.batch_id)
                if stale_job is not None and stale_job.attempt_id == outcome.attempt_id:
                    slot.in_flight_batches.pop(outcome.batch_id, None)
                logger.debug(
                    "丢弃过期 Outcome: task=%s batch=%s (attempt %s != current %s)",
                    outcome.task_id,
                    outcome.batch_id,
                    outcome.attempt_id,
                    slot.attempt_id,
                )
                return
            # 取消的 Outcome：从 in_flight 移除，不写回
            if outcome.cancelled:
                slot.in_flight_batches.pop(outcome.batch_id, None)
                self._check_pause_completed_locked(slot)
                self._check_task_completion_locked(slot)
                return

            # 从 in_flight 移除
            job = slot.in_flight_batches.pop(outcome.batch_id, None)
            if job is None:
                return

            if outcome.budget_blocked:
                slot.budget_wait = slot.wait_reason = outcome.error_message or "等待预算"
                slot.start_requested = False
                slot.state = QueueTaskState.PAUSE_REQUESTED
                self._unregister_limiter_consumer_locked(slot)
                self._schedule_checkpoint_save_locked(slot)
                self._check_pause_completed_locked(slot)
                return
            # 写回：按 source_indices 写入固定位置
            written = 0
            committed: dict[int, str] = {}
            failed_relative = set(outcome.failed_relative_indices)
            for rel_idx, abs_idx in enumerate(outcome.source_indices):
                if rel_idx >= len(outcome.translated_lines):
                    break
                if rel_idx in failed_relative or abs_idx in slot.manually_edited_indices:
                    continue
                translated = outcome.translated_lines[rel_idx]
                # 成功译文非空时才覆盖（§10.1）
                if translated and translated.strip() and abs_idx < len(slot.target_lines):
                    slot.target_lines[abs_idx] = translated.strip()
                    committed[abs_idx] = translated.strip()
                    # P1-UX-2：显式标记完成（空字符串也可能是有效结果，
                    # 所以不依赖"译文非空"作为唯一完成信号）
                    if abs_idx not in slot.completed_indices:
                        written += 1
                    slot.completed_indices.add(abs_idx)
                    if abs_idx in slot.failed_indices:
                        slot.failed_indices.remove(abs_idx)

            runtime = getattr(slot.engine, "glossary_runtime", None)
            if committed and runtime is not None:
                injection = job.batch_glossary
                runtime.record_committed(
                    committed,
                    job.run_context.target_language,
                    injection.rules_json(list(job.source_lines)) if injection else "",
                    f"{job.attempt_id}:{job.batch_id}",
                )

            # 失败索引（相对 -> 绝对）
            for rel_idx in outcome.failed_relative_indices:
                if 0 <= rel_idx < len(outcome.source_indices):
                    abs_idx = outcome.source_indices[rel_idx]
                    if (
                        abs_idx not in slot.manually_edited_indices
                        and abs_idx not in slot.failed_indices
                    ):
                        slot.failed_indices.append(abs_idx)
                        slot.completed_indices.discard(abs_idx)

            # 非阻塞思考提醒：同一 attempt 只保留第一条，不等待人工确认。
            if outcome.thinking_notice and slot.thinking_notice is None:
                slot.thinking_notice = outcome.thinking_notice
                logger.info(
                    "queue_thinking_notice task=%s attempt=%s notice=%s",
                    slot.task_id,
                    slot.attempt_id,
                    outcome.thinking_notice,
                )

            # 错误消息（保留最后一次）
            if outcome.error_message and not outcome.cancelled:
                slot.error_message = outcome.error_message

            # P1-UX-3：分类错误落到 slot，供 UI 显示安全文案与建议动作。
            # 保留最后一次错误（与 error_message 行为一致）；取消不算错误。
            if outcome.cancelled:
                slot.actionable_error = None
            elif outcome.error_category is not None:
                slot.actionable_error = ActionableError(
                    category=ErrorCategory(outcome.error_category),
                    safe_message=outcome.error_safe_message or slot.error_message or "",
                    recommended_action=outcome.recommended_action or "",
                    retryable=outcome.error_retryable,
                    correlation_id=outcome.correlation_id or "",
                )

            # Content recovery is scheduled by the same coordinator, so every
            # child request obeys fairness, cancellation, RPM/TPM and checkpoints.
            # Typed capacity failures use the same bounded split without any
            # verbatim transport retry.
            if (
                outcome.recoverable_partial or outcome.capacity_recoverable
            ) and not slot.cancel_event.is_set():
                failed_absolute = [
                    outcome.source_indices[i]
                    for i in sorted(failed_relative)
                    if 0 <= i < len(outcome.source_indices)
                    and outcome.source_indices[i] not in slot.manually_edited_indices
                ]
                groups = (
                    ()
                    if outcome.capacity_recoverable and len(failed_absolute) <= 1
                    else plan_recovery(
                        failed_absolute,
                        depth=job.recovery_depth,
                        single_attempt=job.single_attempt,
                    )
                )
                used_ids = (
                    slot.completed_batch_ids
                    | set(slot.in_flight_batches)
                    | {j.batch_id for j in slot.pending_batches}
                    | {job.batch_id}
                )
                next_id = max(used_ids, default=-1) + 1
                for group in groups:
                    source = tuple(slot.source_lines[i] for i in group.indices)
                    # Rebuild the child preview through the same budget entry;
                    # the parent's final quota is never inherited.
                    child_decision: RequestBudgetDecision | None = None
                    prepare_budget = (
                        getattr(slot.engine, "prepare_request_budget", None)
                        if slot.engine is not None
                        else None
                    )
                    if callable(prepare_budget) and slot.execution_runtime is not None:
                        candidate_decision = prepare_budget(
                            list(source),
                            run_context=job.run_context,
                            execution_runtime=slot.execution_runtime,
                        )
                        if isinstance(candidate_decision, RequestBudgetDecision):
                            child_decision = replace(candidate_decision, preview=True)
                    if child_decision is not None:
                        child_input = child_decision.estimated_input_tokens
                        child_output = child_decision.estimated_output_tokens
                    else:
                        protocol_tokens = compute_protocol_overhead(
                            job.run_context.system_prompt or ""
                        ).fixed_tokens
                        basis = sum(
                            estimate_tokens(f"[LINE_{i + 1:03d}]{line}\n")
                            for i, line in enumerate(source)
                        )
                        child_input = protocol_tokens + basis
                        child_output = (
                            output_budget_for_batch(job.run_context.budget, basis)
                            if job.run_context.budget is not None
                            else None
                        )
                    slot.pending_batches.append(
                        replace(
                            job,
                            batch_id=next_id,
                            source_indices=group.indices,
                            source_lines=source,
                            estimated_input_tokens=child_input,
                            recovery_depth=group.depth,
                            output_budget_tokens=child_output,
                            budget_decision=child_decision,
                            single_attempt=group.single_attempt,
                        )
                    )
                    next_id += 1
                logger.info(
                    "queue_recovery task=%s attempt=%s batch=%s depth=%s missing=%s children=%s finish=%s",
                    slot.task_id,
                    slot.attempt_id,
                    job.batch_id,
                    job.recovery_depth,
                    len(failed_absolute),
                    len(groups),
                    outcome.finish_reason,
                )

            # 标记批次完成
            slot.completed_batch_ids.add(outcome.batch_id)
            slot.completed_lines += written
            self._throughput_lines += written
            self._recent_batch_seconds.append(outcome.request_seconds)

            # 更新进度
            if slot.total_to_translate > 0:
                slot.progress = min(
                    100.0,
                    (slot.completed_lines / slot.total_to_translate) * 100.0,
                )

            # 触发检查点保存（每个成功 Batch 都标记 dirty，§10.2）
            self._schedule_checkpoint_save_locked(slot)

            # 检查暂停完成 / 任务完成
            self._check_pause_completed_locked(slot)
            self._check_task_completion_locked(slot)

    def _check_pause_completed_locked(self, slot: _TaskSlot) -> None:
        """PAUSE_REQUESTED 且 in_flight==0 时转为 PAUSED（§9.1）。"""
        if slot.state == QueueTaskState.PAUSE_REQUESTED and not slot.in_flight_batches:
            if slot.budget_wait:
                slot.pending_batches.clear()
                slot.final_state_hint = QueueTaskState.PAUSED
                slot.state = QueueTaskState.FINALIZING
                self._schedule_checkpoint_save_locked(slot)
            else:
                slot.state = QueueTaskState.PAUSED
            self._unregister_limiter_consumer_locked(slot)

    def _check_task_completion_locked(self, slot: _TaskSlot) -> None:
        """所有批次完成时转换到终态（COMPLETED/PARTIAL/ERROR）。"""
        if slot.state in (
            QueueTaskState.COMPLETED,
            QueueTaskState.PARTIAL,
            QueueTaskState.ERROR,
            QueueTaskState.CANCELLED,
            QueueTaskState.PAUSED,
            QueueTaskState.PAUSE_REQUESTED,
        ):
            return
        if slot.pending_batches or slot.in_flight_batches:
            return
        # 检查点 flush 与引擎 close 可能等待磁盘、网络或线程；锁内只切换
        # 内存状态。_handle_terminal_tasks 会将资源交给独立 finalizer。
        if not slot.failed_indices:
            slot.error_message = None
            slot.actionable_error = None
        slot.final_state_hint = (
            QueueTaskState.PARTIAL if slot.failed_indices else QueueTaskState.COMPLETED
        )
        slot.state = QueueTaskState.FINALIZING

    def _handle_terminal_tasks(self) -> None:
        """Detach terminal resources and finalize them outside the state lock."""
        work: list[tuple[str, CheckpointCoordinator | None, TranslatorEngine | None]] = []
        with self._lock:
            for slot in self._tasks.values():
                terminal = slot.state in (
                    QueueTaskState.COMPLETED,
                    QueueTaskState.PARTIAL,
                    QueueTaskState.ERROR,
                    QueueTaskState.CANCELLED,
                    QueueTaskState.FINALIZING,
                )
                if (
                    not terminal
                    or slot.finalization_scheduled
                    or slot.finalization_complete
                    or slot.in_flight_batches
                ):
                    continue
                if slot.state != QueueTaskState.FINALIZING:
                    slot.final_state_hint = slot.state
                    slot.state = QueueTaskState.FINALIZING
                slot.finalization_scheduled = True
                self._unregister_limiter_consumer_locked(slot)
                engine = slot.engine
                slot.engine = None
                work.append((slot.task_id, slot.checkpoint, engine))
            # Detached finalizers no longer consume an active-task slot.
            self._activate_pending_tasks_locked()

        for task_id, checkpoint, engine in work:
            future = self._finalizer_executor.submit(
                self._finalize_task_resources,
                checkpoint,
                engine,
                close_checkpoint=False,
            )
            future.add_done_callback(lambda _future: self._wake_event.set())
            self._finalizing[future] = task_id

    @staticmethod
    def _finalize_task_resources(
        checkpoint: CheckpointCoordinator | None,
        engine: TranslatorEngine | None,
        *,
        close_checkpoint: bool = True,
    ) -> tuple[bool, str | None]:
        """Flush persistence and close runtime resources without coordinator lock.

        A terminal attempt retains the task's checkpoint for restart and manual
        edits. Only task removal or queue shutdown closes that coordinator, so
        all attempts share the same single-flight writer and generation order.
        """
        checkpoint_ok = True
        checkpoint_error: str | None = None
        if checkpoint is not None:
            try:
                checkpoint_ok = checkpoint.flush_blocking(timeout=5.0)
                checkpoint_error = checkpoint.last_error
            except Exception as exc:  # noqa: BLE001
                checkpoint_ok = False
                checkpoint_error = str(exc)
            if close_checkpoint:
                try:
                    checkpoint.close()
                except Exception as exc:  # noqa: BLE001
                    checkpoint_ok = False
                    checkpoint_error = checkpoint_error or str(exc)
        if engine is not None:
            api = getattr(engine, "api", None)
            sink_setter = getattr(api, "set_translation_observation_sink", None)
            if callable(sink_setter):
                sink_setter(None)
            try:
                engine.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("队列任务引擎关闭失败: %s", exc)
        return checkpoint_ok, checkpoint_error

    def _drain_finalizers(self) -> None:
        """Apply completed finalizer results as a short in-memory transition."""
        done = [future for future in self._finalizing if future.done()]
        for future in done:
            task_id = self._finalizing.pop(future)
            try:
                checkpoint_ok, checkpoint_error = future.result()
            except Exception as exc:  # noqa: BLE001
                checkpoint_ok, checkpoint_error = False, str(exc)
            with self._lock:
                slot = self._tasks.get(task_id)
                if slot is None:
                    continue
                slot.finalization_scheduled = False
                slot.finalization_complete = True
                hint = slot.final_state_hint or QueueTaskState.COMPLETED
                if not checkpoint_ok:
                    slot.state = QueueTaskState.ERROR
                    slot.error_message = f"翻译完成但保存失败：{checkpoint_error or '未知保存错误'}"
                    checkpoint_exc = OSError(checkpoint_error or "checkpoint save failed")
                    slot.actionable_error = classify_error(checkpoint_exc)
                    log_classified_error(
                        checkpoint_exc,
                        slot.actionable_error,
                        context={"task_id": slot.task_id, "phase": "checkpoint_flush"},
                    )
                elif hint == QueueTaskState.PAUSED:
                    slot.state = QueueTaskState.PAUSED
                    slot.wait_reason = slot.budget_wait
                elif hint == QueueTaskState.CANCELLED:
                    slot.state = QueueTaskState.CANCELLED
                elif hint == QueueTaskState.ERROR:
                    slot.state = QueueTaskState.ERROR
                elif slot.failed_indices:
                    slot.state = QueueTaskState.PARTIAL
                    if not slot.error_message:
                        slot.error_message = f"{len(slot.failed_indices)} 行翻译失败"
                else:
                    slot.state = QueueTaskState.COMPLETED
                    slot.progress = 100.0
                slot.final_state_hint = None

    # ── 调度（round-robin + 空闲槽位借用） ──────────────

    def _dispatch(self) -> None:
        """派发新批次（§6.2 调度伪代码）。

        第一轮：每个 READY/RUNNING 任务最多取得 1 个槽位（per_task_soft_limit）。
        第二轮：没有其他竞争者时，把空闲槽位借给仍有工作的任务。
        """
        with self._lock:
            if self._closed:
                return
            self._activate_pending_tasks_locked()
            # 收集可派发任务（READY/RUNNING 且未暂停/取消）
            dispatchable: List[_TaskSlot] = []
            for task_id in self._task_order:
                slot = self._tasks.get(task_id)
                if slot is None:
                    continue
                if (
                    slot.state in (QueueTaskState.READY, QueueTaskState.RUNNING)
                    and slot.pending_batches
                    and not slot.cancel_event.is_set()
                ):
                    dispatchable.append(slot)

            if not dispatchable:
                return

            # 多 Provider 时每个 task 使用自己 attempt 固定的 limiter；执行池
            # 仍是全局硬上限，避免 Provider 数量增加后在途 Future 无界增长。
            hard_cap = max(1, self._policy.hard_request_cap)

            def can_dispatch(slot: _TaskSlot) -> bool:
                limiter = slot.limiter
                consumer_id = self._ensure_limiter_consumer_locked(slot)
                return (
                    limiter is not None
                    and consumer_id is not None
                    and not limiter.is_blocked()
                    and limiter.available_capacity_for(consumer_id) > 0
                )

            # 第一轮：round-robin，每任务最多 per_task_soft_limit 个
            soft_limit = max(1, self._policy.per_task_soft_limit)
            dispatched_any = True
            while dispatched_any and len(self._in_flight) < hard_cap:
                dispatched_any = False
                for slot in dispatchable:
                    if len(self._in_flight) >= hard_cap:
                        return
                    in_flight_count = len(slot.in_flight_batches)
                    if in_flight_count >= soft_limit:
                        continue
                    if not slot.pending_batches or not can_dispatch(slot):
                        continue
                    assert slot.limiter is not None
                    if self._try_dispatch_one_locked(slot, slot.limiter):
                        dispatched_any = True
                        # 第一轮每个任务只派一个，然后轮到下一个
                        break
                else:
                    # 第一轮所有任务都已达到 soft_limit 或无批次
                    break

            # 第二轮：空闲槽位借用给仍有工作的任务（无其他竞争者）
            # 简化策略：若仍有容量，且只有少数任务还有 pending，借给它们
            failed_borrowers: set[str] = set()
            while len(self._in_flight) < hard_cap:
                # 找到还有 pending 且 in_flight < hard_cap 的任务
                borrower = None
                for slot in dispatchable:
                    if (
                        slot.task_id not in failed_borrowers
                        and slot.pending_batches
                        and len(slot.in_flight_batches) < self._policy.hard_request_cap
                        and can_dispatch(slot)
                    ):
                        borrower = slot
                        break
                if borrower is None:
                    break
                assert borrower.limiter is not None
                if not self._try_dispatch_one_locked(borrower, borrower.limiter):
                    # try_acquire may lose a race with an external consumer. Try
                    # another Provider/task before ending this dispatch pass.
                    failed_borrowers.add(borrower.task_id)

    def _try_dispatch_one_locked(self, slot: _TaskSlot, limiter: ProviderLimiter) -> bool:
        """尝试派发一个批次。在持有 ``self._lock`` 时调用。

        先获取 limiter 槽位，再提交到执行池。失败（无容量）时不派发。
        """
        if not slot.pending_batches:
            return False
        job = slot.pending_batches.popleft()
        consumer_id = self._ensure_limiter_consumer_locked(slot)
        if consumer_id is None:
            slot.pending_batches.appendleft(job)
            return False
        # §5.3：单个请求的输入估算若超过非零 TPM 上限，``try_acquire`` 永远
        # 返回 False（TPM 检查在窗口重置后仍然成立）。此处直接给出可操作错误，
        # 而不是让任务无限空转。区分"本分钟额度暂时用尽"（下面正常等待）与
        # "这个请求永远不可能取得额度"。
        tpm_limit = max(0, int(self._policy.tpm_limit))
        if tpm_limit > 0 and job.estimated_input_tokens > tpm_limit:
            slot.in_flight_batches.pop(job.batch_id, None)
            slot.pending_batches.clear()
            slot.state = QueueTaskState.ERROR
            message = _unsatisfiable_tpm_error(job.estimated_input_tokens, tpm_limit)
            slot.error_message = message
            slot.actionable_error = classify_error(ValueError(message))
            logger.error("任务 %s 的批次超过 TPM 上限: %s", slot.task_id, message)
            return False
        # 获取 limiter 槽位（带预估 token）
        if not limiter.try_acquire(
            estimated_tokens=job.estimated_input_tokens,
            consumer_id=consumer_id,
        ):
            # 无容量：放回队首，下次再试
            slot.pending_batches.appendleft(job)
            return False
        # 首个 Job 提交后才进入 RUNNING（§9.1）
        if slot.state == QueueTaskState.READY:
            slot.state = QueueTaskState.RUNNING
        engine = slot.engine
        # 实体术语方案 §8：派发边界冻结本批规则快照并随 Job 携带；恢复子
        # 批次经 replace(job, ...) 继承同一对象，重试不重取（审核发现 4）。
        if (
            engine is not None
            and getattr(job, "batch_glossary", None) is None
            and _accepts_keyword(engine._translate_batch, "batch_glossary")
        ):
            injection = resolve_batch_glossary(job.run_context, list(job.source_lines))
            if injection is not None:
                job = replace(job, batch_glossary=injection)
        prepare_budget = getattr(engine, "prepare_request_budget", None) if engine else None
        if callable(prepare_budget) and slot.execution_runtime is not None:
            # Freeze the final decision at the dispatch boundary.  Pending jobs
            # may be re-decided on a later pass; submitted jobs are never
            # retroactively changed.
            final_decision: RequestBudgetDecision | None = None
            try:
                candidate_decision = prepare_budget(
                    list(job.source_lines),
                    run_context=job.run_context,
                    execution_runtime=slot.execution_runtime,
                )
            except Exception as exc:  # noqa: BLE001 - adapter boundary
                slot.pending_batches.appendleft(job)
                limiter.release(consumer_id=consumer_id)
                slot.state = QueueTaskState.ERROR
                slot.error_message = f"准备请求预算失败：{exc}"
                slot.actionable_error = classify_error(exc)
                log_classified_error(
                    exc,
                    slot.actionable_error,
                    context={"task_id": slot.task_id, "phase": "request_budget"},
                )
                return False
            if isinstance(candidate_decision, RequestBudgetDecision):
                final_decision = candidate_decision
            if final_decision is not None:
                job = replace(job, budget_decision=final_decision)
            if final_decision is not None and final_decision.disposition.value in (
                "split_required",
                "unsatisfiable",
            ):
                logger.info(
                    "queue_budget_preflight task=%s batch=%s disposition=%s reason=%s",
                    slot.task_id,
                    job.batch_id,
                    final_decision.disposition.value,
                    final_decision.limit_reason,
                )
        slot.in_flight_batches[job.batch_id] = job
        # 提交到执行池（锁外执行 Worker）
        if engine is None:
            slot.pending_batches.appendleft(job)
            slot.in_flight_batches.pop(job.batch_id, None)
            limiter.release(consumer_id=consumer_id)
            return False
        cancel_event = slot.cancel_event
        # 释放锁后提交？为简化，在锁内 submit（submit 不阻塞，只入队）
        try:
            future = self._executor.submit(
                execute_batch_job,
                job,
                engine,
                cancel_event,
                limiter,
                slot.execution_runtime,
            )
        except Exception as exc:  # noqa: BLE001
            # 提交失败时尚没有 Future 可以在收割阶段释放槽位，因此必须在
            # 此处完成回滚。任务进入 ERROR，用户重新开始时会重建批次。
            slot.in_flight_batches.pop(job.batch_id, None)
            slot.pending_batches.clear()
            limiter.release(consumer_id=consumer_id)
            slot.state = QueueTaskState.ERROR
            slot.error_message = f"提交翻译批次失败：{exc}"
            slot.actionable_error = classify_error(exc)
            log_classified_error(
                exc,
                slot.actionable_error,
                context={"task_id": slot.task_id, "phase": "executor_submit"},
            )
            return False
        future.add_done_callback(lambda _future: self._wake_event.set())
        self._in_flight[future] = _InFlightBatch(
            task_id=slot.task_id,
            batch_id=job.batch_id,
            limiter=limiter,
            consumer_id=consumer_id,
        )
        if not slot.pending_batches:
            limiter.set_consumer_demand(consumer_id, False)
        slot.last_dispatch_at = time.monotonic()
        return True

    # ── 检查点 ──────────────────────────────────────────

    def _schedule_checkpoint_save_locked(self, slot: _TaskSlot) -> None:
        """Mark dirty without copying document state for every completed batch.

        The checkpoint coordinator debounces generations and calls
        ``_build_checkpoint_snapshot`` only once when it is ready to save.
        """
        if slot.checkpoint is None or (slot.write_lease is None and slot.refresh_after_lease):
            return
        slot.checkpoint_generation += 1
        gen = slot.checkpoint_generation
        task_id = slot.task_id
        slot.checkpoint.mark_dirty_lazy(
            gen,
            lambda generation, task_id=task_id: self._build_checkpoint_snapshot(
                task_id,
                generation,
            ),
        )

    def _build_checkpoint_snapshot(self, task_id: str, generation: int) -> CheckpointSnapshot:
        """Copy a task's persistence state once, after checkpoint debounce expires."""
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                # The task was removed after a queued save was superseded. Its
                # explicit removal finalizer owns persistence, so this request
                # is safely a no-op.
                return CheckpointSnapshot(
                    task_id=task_id,
                    generation=generation,
                    save_fn=lambda _generation: None,
                )
            # Construct the immutable payload only when it will actually be
            # saved. This keeps hot batch completion O(changed rows).
            snapshot_data = {
                "target_lines": list(slot.target_lines),
                "failed_indices": list(slot.failed_indices),
                "manually_edited_indices": set(slot.manually_edited_indices),
                "completed_indices": set(slot.completed_indices),
                # §6.3：把本次 attempt 的上下文模式与用户预算写进项目快照，
                # 使暂停/重启后继承原模式与预算。有效模型容量只作诊断记录，
                # 恢复时会用**当前**配置重新校验。
                "context_mode": slot.context_policy.mode.value,
                "context_window_tokens": slot.context_policy.context_window_tokens,
                "budget": slot.resolved_budget,
            }
            save_fn = self._make_save_fn(slot, snapshot_data)
        if save_fn is None:

            def save_fn(generation: int) -> None:
                return None

        return CheckpointSnapshot(
            task_id=task_id,
            generation=generation,
            save_fn=save_fn,
        )

    def _make_save_fn(self, slot: _TaskSlot, snapshot_data: dict):
        save_body = self._body_save_fn(slot, snapshot_data)
        marker = slot.wait_path
        if marker is None or save_body is None:
            return save_body
        book_id = slot.billing_book_id
        pending = self._compute_missing_indices_locked(slot) if slot.budget_wait else []

        def save(generation: int) -> None:
            save_body(generation)
            if pending:
                marker.parent.mkdir(exist_ok=True, parents=True)
                write_json_atomic(
                    marker,
                    {"version": 1, "pending": pending, "reason": "budget", "book_id": book_id},
                )
            elif marker.is_file():
                marker.unlink(missing_ok=True)

        return save

    def _body_save_fn(self, slot: _TaskSlot, snapshot_data: dict):
        """Construct a save function from a single immutable checkpoint payload.

        Called after debounce while the coordinator takes a short consistency
        snapshot; the returned function performs all disk I/O in the checkpoint
        worker.
        """
        if slot.file_type == "epub" and slot.mapping_dir:
            mapping_dir = slot.mapping_dir
            epub_proc = self._epub_processor
            lines_copy = list(snapshot_data["target_lines"])

            def _save_epub(generation: int) -> None:
                epub_proc.save_translations(mapping_dir, lines_copy)

            return _save_epub

        # TXT 路径：保持 make_txt_save_fn 的旧行为以复用其原子写入逻辑，
        # 再叠加项目仓库保存。
        tgt_path = Path(slot.file_path).with_name(f"{Path(slot.file_path).stem}_译文.txt")
        file_handler = self._file_handler
        target_lines_copy = list(snapshot_data["target_lines"])
        # P1-UX-2：项目状态快照
        project = slot.project
        project_repo = self._project_repository
        failed_indices_snapshot = list(snapshot_data["failed_indices"])
        manually_edited_snapshot = set(snapshot_data["manually_edited_indices"])
        completed_snapshot = set(snapshot_data["completed_indices"])

        context_mode_snapshot = str(snapshot_data.get("context_mode") or "standard")
        context_window_snapshot = snapshot_data.get("context_window_tokens")
        resolved_budget = snapshot_data.get("budget")

        def _save_txt_with_project(generation: int) -> None:
            # 1. 写 _译文.txt（导出/向后兼容格式）
            content = "\n".join(target_lines_copy)
            file_handler.write_file(str(tgt_path), content)
            # 2. 持久化项目状态（主恢复源）
            if project is not None and project_repo is not None:
                project.translated_lines = list(target_lines_copy)
                project.failed_indices = set(failed_indices_snapshot)
                project.manually_edited_indices = set(manually_edited_snapshot)
                project.completed_indices = set(completed_snapshot)
                # §6.3：上下文模式随项目快照持久化，恢复时继承。
                project.model_snapshot.context_mode = context_mode_snapshot
                project.model_snapshot.context_window_tokens = (
                    context_window_snapshot if context_mode_snapshot == "long" else None
                )
                if resolved_budget is not None:
                    project.model_snapshot.context_policy_version = resolved_budget.policy_version
                    project.model_snapshot.max_output_tokens = (
                        resolved_budget.model_max_output_tokens
                    )
                project_repo.save(project)

        return _save_txt_with_project

    # ── 快照发布 ────────────────────────────────────────

    def _publish_snapshot(self) -> None:
        """构造并存储最新不可变快照。UI 轮询读取。"""
        with self._lock:
            task_snapshots: List[QueueTaskSnapshot] = []
            for task_id in self._task_order:
                slot = self._tasks.get(task_id)
                if slot is None:
                    continue
                task_snapshots.append(self._build_task_snapshot_locked(slot))
            # 聚合指标
            limiter = self._active_limiter
            if limiter is not None:
                m = limiter.metrics()
                # 吞吐：最近窗口行/分钟
                now = time.monotonic()
                window = max(0.001, now - self._throughput_window_start)
                throughput = (self._throughput_lines / window) * 60.0
                # ETA：基于最近完成批次的平均耗时
                eta: float | None = None
                remaining = sum(
                    len(s.pending_batches) + len(s.in_flight_batches)
                    for s in self._tasks.values()
                    if s.state
                    in (
                        QueueTaskState.READY,
                        QueueTaskState.RUNNING,
                        QueueTaskState.PAUSE_REQUESTED,
                    )
                )
                if remaining > 0 and self._recent_batch_seconds:
                    avg_batch = sum(self._recent_batch_seconds) / len(self._recent_batch_seconds)
                    current_cap = max(1, m["current_limit"])
                    eta = (remaining / current_cap) * avg_batch
                metrics = QueueMetricsSnapshot(
                    active_requests=m["in_flight"],
                    current_limit=m["current_limit"],
                    hard_cap=m["hard_cap"],
                    configured_max=m["configured_max"],
                    is_blocked=m["blocked"],
                    cooldown_remaining=m["cooldown_remaining"],
                    total_429=m["total_429"],
                    total_timeouts=m["total_timeouts"],
                    total_success=m["total_success"],
                    consecutive_successes=m["consecutive_successes"],
                    throughput_lines_per_minute=throughput,
                    eta_seconds=eta,
                )
            else:
                metrics = QueueMetricsSnapshot(
                    active_requests=0,
                    current_limit=self._policy.max_in_flight_requests,
                    hard_cap=self._policy.hard_request_cap,
                    configured_max=self._policy.max_in_flight_requests,
                    is_blocked=False,
                    cooldown_remaining=0.0,
                    total_429=0,
                    total_timeouts=0,
                    total_success=0,
                    consecutive_successes=0,
                    throughput_lines_per_minute=0.0,
                    eta_seconds=None,
                )
            snapshot = QueueSnapshot(
                tasks=tuple(task_snapshots),
                metrics=metrics,
            )
        with self._snapshot_lock:
            self._latest_snapshot = snapshot

    def _build_task_snapshot_locked(self, slot: _TaskSlot) -> QueueTaskSnapshot:
        state = slot.state
        ae = slot.actionable_error
        return QueueTaskSnapshot(
            task_id=slot.task_id,
            file_name=slot.file_name,
            file_type=slot.file_type,
            state=state,
            state_display=STATE_DISPLAY_MAP.get(state, state.value),
            progress=slot.progress,
            completed_lines=slot.completed_lines,
            total_lines=slot.total_to_translate,
            in_flight_batches=len(slot.in_flight_batches),
            pending_batches=len(slot.pending_batches),
            error_message=slot.error_message,
            failed_indices=tuple(slot.failed_indices),
            status=state.value,  # 兼容旧 UI
            checkpoint_dirty=(slot.checkpoint.is_dirty if slot.checkpoint else False),
            checkpoint_error=(slot.checkpoint.last_error if slot.checkpoint else None),
            # P1-UX-3：分类错误字段（None 表示无错误或未分类）
            error_category=(ae.category.value if ae else None),
            error_safe_message=(ae.safe_message if ae else None),
            recommended_action=(ae.recommended_action if ae else None),
            correlation_id=(ae.correlation_id if ae else None),
            failed_count=len(slot.failed_indices),
            context_mode=slot.context_policy.mode.value,
            requested_context_tokens=(
                slot.context_policy.context_window_tokens if slot.context_policy.is_long else None
            ),
            effective_context_tokens=(
                slot.resolved_budget.effective_context_tokens
                if slot.resolved_budget is not None
                else None
            ),
            budget_limited=bool(slot.resolved_budget and slot.resolved_budget.is_limited),
            thinking_notice=slot.thinking_notice,
            wait_reason=slot.wait_reason,
        )

    # ── Limiter / 引擎 / 写锁 辅助 ──────────────────────

    def _get_or_create_limiter_locked(self) -> ProviderLimiter:
        """获取或创建共享 ProviderLimiter（§8.1）。在持有 ``self._lock`` 时调用。"""
        api_config = self._config_manager.get_api_config()
        key = provider_runtime_key_for(api_config)
        limiter = self._limiter_registry.get_or_create(
            key,
            configured_max=self._policy.max_in_flight_requests,
            hard_cap=self._policy.hard_request_cap,
            rpm_limit=self._policy.rpm_limit,
            tpm_limit=self._policy.tpm_limit,
        )
        self._active_limiter = limiter
        return limiter

    def _ensure_limiter_consumer_locked(self, slot: _TaskSlot) -> str | None:
        limiter = slot.limiter
        if limiter is None:
            return None
        if not slot.limiter_consumer_id:
            attempt_id = slot.attempt_id or "legacy"
            slot.limiter_consumer_id = f"queue:{slot.task_id}:{attempt_id}"
        limiter.register_consumer(slot.limiter_consumer_id, priority=10)
        return slot.limiter_consumer_id

    @staticmethod
    def _unregister_limiter_consumer_locked(slot: _TaskSlot) -> None:
        if slot.limiter is not None and slot.limiter_consumer_id:
            slot.limiter.unregister_consumer(slot.limiter_consumer_id)
        slot.limiter_consumer_id = ""

    def _close_engine_locked(self, slot: _TaskSlot) -> None:
        """Detach an engine under lock and close it in the finalizer executor."""
        engine = slot.engine
        slot.engine = None
        if engine is None:
            return
        future = self._finalizer_executor.submit(
            self._finalize_task_resources,
            None,
            engine,
        )
        future.add_done_callback(lambda _future: self._wake_event.set())

    def _close_engine(self, slot: _TaskSlot) -> None:
        with self._lock:
            engine = slot.engine
            slot.engine = None
        if engine is not None:
            self._finalize_task_resources(None, engine)

    @staticmethod
    def _stop_engine(engine: TranslatorEngine) -> None:
        """Stop request activity outside the coordinator state lock."""
        try:
            engine.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("队列任务引擎停止失败: %s", exc)

    def _write_key_for(self, file_path: str, file_type: str, mapping_dir: str | None) -> str:
        if file_type == "epub" and mapping_dir:
            return f"epub:{mapping_dir}"
        return f"txt:{Path(file_path).with_name(f'{Path(file_path).stem}_译文.txt')}"

    def _acquire_output_lease(self, write_key: str, task_id: str) -> tuple[object | None, str]:
        """Return a wait reason only for another writer holding the lock."""
        from ..application.book_write_lease import BookWriteLeaseService, WriteLeaseConflict

        resource = write_key.split(":", 1)[-1]
        try:
            return BookWriteLeaseService().acquire(resource, f"队列任务 {task_id}"), ""
        except WriteLeaseConflict as exc:
            return None, f"输出文件正在由{exc.holder}写入：{resource}"

    def _release_write_lock(self, slot: _TaskSlot) -> None:
        key = self._write_key_for(slot.file_path, slot.file_type, slot.mapping_dir)
        self._write_locks.release(key)
        lease = getattr(slot, "write_lease", None)
        if lease is not None:
            _release_lease(lease)
            slot.write_lease = None

    # ── 公开查询（供 Manager 兼容层） ───────────────────

    def get_task_data(self, task_id: str) -> dict | None:
        """返回任务数据的不可变拷贝（供旧 API 兼容）。"""
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None:
                return None
            data = self._task_data_from_slot_locked(slot)
            data["billing_book_id"] = slot.billing_book_id
            return data

    def get_all_task_data(self) -> List[dict]:
        with self._lock:
            return [
                self._task_data_from_slot_locked(self._tasks[task_id])
                for task_id in self._task_order
                if task_id in self._tasks
            ]

    @staticmethod
    def _task_data_from_slot_locked(slot: _TaskSlot) -> dict:
        """在已持有 coordinator 锁时构造旧 API 兼容视图。"""
        actionable_error = slot.actionable_error
        return {
            "task_id": slot.task_id,
            "file_path": slot.file_path,
            "file_name": slot.file_name,
            "file_type": slot.file_type,
            "mapping_dir": slot.mapping_dir,
            "status": slot.state.value,
            "progress": slot.progress,
            "source_lines": list(slot.source_lines),
            "target_lines": list(slot.target_lines),
            "error_message": slot.error_message,
            "failed_indices": list(slot.failed_indices),
            "error_category": actionable_error.category.value if actionable_error else None,
            "error_safe_message": actionable_error.safe_message if actionable_error else None,
            "recommended_action": actionable_error.recommended_action if actionable_error else None,
            "error_retryable": actionable_error.retryable if actionable_error else False,
            "correlation_id": actionable_error.correlation_id if actionable_error else None,
            "failed_count": len(slot.failed_indices),
            "thinking_notice": slot.thinking_notice,
            "wait_reason": slot.wait_reason,
        }

    def save_task_now(self, task_id: str) -> bool:
        """同步保存任务（详情页编辑后落盘）。"""
        with self._lock:
            slot = self._tasks.get(task_id)
            if (
                slot is None
                or slot.checkpoint is None
                or (slot.write_lease is None and slot.refresh_after_lease)
            ):
                return False
            self._schedule_checkpoint_save_locked(slot)
        # 在锁外等待 flush
        with self._lock:
            checkpoint = slot.checkpoint if slot else None
        if checkpoint is None:
            return False
        return checkpoint.flush_blocking(timeout=5.0)

    def update_task_line(self, task_id: str, row_idx: int, new_value: str) -> bool:
        """P0-2：更新任务内部 target_lines 并标记检查点为脏。

        详情页编辑不再修改 get_task 返回的快照副本，而是通过此方法
        直接更新 Coordinator 内部 _TaskSlot.target_lines，确保后续
        save_task_now 持久化的是用户编辑后的新值。

        P1-UX-2：用户编辑过的行加入 ``manually_edited_indices``，
        防止后续"重新翻译全部"或"重试失败行"自动覆盖用户译文。
        非空译文同时加入 ``completed_indices``，空译文仅标记手工编辑
        （用户可能想清空让它重新翻译，但默认不自动重译以避免覆盖意图）。
        """
        with self._lock:
            slot = self._tasks.get(task_id)
            if slot is None or (slot.write_lease is None and slot.refresh_after_lease):
                return False
            if row_idx < 0 or row_idx >= len(slot.target_lines):
                return False
            if slot.target_lines[row_idx] == new_value and row_idx in slot.manually_edited_indices:
                return True
            slot.target_lines[row_idx] = new_value
            slot.manually_edited_indices.add(row_idx)
            if row_idx in slot.failed_indices:
                slot.failed_indices.remove(row_idx)
            if new_value and new_value.strip():
                slot.completed_indices.add(row_idx)
            else:
                # 用户清空译文：移除完成标记但保留手工编辑，
                # 下次 _compute_missing_indices_locked 会把它视为待翻译。
                slot.completed_indices.discard(row_idx)
            # 标记检查点为脏，使下次保存写入新值
            if slot.checkpoint is not None:
                slot.checkpoint_generation += 1
                self._schedule_checkpoint_save_locked(slot)
            return True
