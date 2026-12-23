#!/usr/bin/env python3
"""本书一致性状态对象（总体方案 §4.3）。

``consistency`` 只在 ``book_glossary.json``（schema 2）中持久化一次，是模式
选择、权限、同步待办与恢复状态的唯一权威。SQLite 不保存第二份
enabled/pending；增长性集合（规则快照、例外集合、撤除保护）都以带版本的
外部引用保存，JSON 只保留 ID/摘要/数量。

本模块只定义不可变值对象与容量常量，不做 I/O，也不访问 UI/API。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import cast

# ── 容量与预算（§4.3） ─────────────────────────────
#: 每书最多独立待办键数量；超出合并为 requires_full_check。
MAX_PENDING_SYNC_CHANGES = 1_000
#: 待办数据上限（4 MiB）。
MAX_PENDING_SYNC_BYTES = 4 * 1024 * 1024
#: 未确认候选采用回执上限。
MAX_ADOPTION_RECEIPTS = 1_000
MAX_ADOPTION_RECEIPT_BYTES = 4 * 1024 * 1024
#: consistency 小型清单目标上限（不含原有实体）。
MAX_CONSISTENCY_BYTES = 512 * 1024
MAX_OPEN_RUNS = 128
MAX_OPEN_RUN_BYTES = 128 * 1024
#: 每书活动例外上限。
MAX_ROW_TERM_EXCEPTIONS = 100_000
#: 单条规则快照重建后的规范 JSON 上限。
MAX_SNAPSHOT_CONTENT_BYTES = 4 * 1024 * 1024
#: 单行相关别名引用上限。大型自动术语表可能在一段中命中数百个规则。
MAX_ROW_ALIAS_REFERENCES = 4096
#: 书内文字数据软容量分级（§4.3）。
CAPACITY_WARNING_BYTES = 256 * 1024 * 1024
CAPACITY_CONSERVATIVE_BYTES = 384 * 1024 * 1024
CAPACITY_REJECT_BYTES = 512 * 1024 * 1024

PENDING_STATUS_PENDING = "pending"
PENDING_STATUS_PAUSED = "paused"
PENDING_STATUS_FAILED = "failed"
_VALID_PENDING_STATUSES = frozenset(
    {PENDING_STATUS_PENDING, PENDING_STATUS_PAUSED, PENDING_STATUS_FAILED}
)

RUN_STATUS_RUNNING = "running"
RUN_STATUS_PAUSED = "paused"

CAPACITY_LEVEL_OK = "ok"
CAPACITY_LEVEL_WARNING = "warning"
CAPACITY_LEVEL_CONSERVATIVE = "conservative"
CAPACITY_LEVEL_REJECT = "reject"

#: 用户显式关闭本书术语一致性时写入的暂停原因。
#: 用于区分“从未启用（默认开启后应恢复启用）”和“用户主动关闭（必须尊重）”。
USER_DISABLED_PAUSE_REASON = "用户关闭本书术语一致性"

# Only the synchronization workflow may replace these ordinary progress reasons.
# Capacity, billing and recovery diagnostics have separate explicit recovery paths.
_SYNC_PAUSE_REASONS = frozenset(
    {
        "interrupted",
        USER_DISABLED_PAUSE_REASON,
        "已启用，暂无可用规则",
        "术语复检部分完成，仍有待处理项",
        "已提交译文需要术语复检",
        "部分术语补修未完成，请复检并显式重试失败项。",
        "未完成运行标记达到容量上限，已合并为一次全量检查。",
        "同步待办达到容量上限，已保留历史并合并为全量检查。",
    }
)

#: 保存失败诊断是**可恢复**的工作流原因：一次成功的正文+元数据保存或
#: 一次完整免费检查即可证明故障已消除，不应让书籍永久停留在暂停状态。
_SYNC_PAUSE_REASON_PREFIXES = ("未写入正文：", "正文已保存，术语元数据未保存：")


def sync_pause_reason(current: str, proposed: str) -> str:
    """Update a workflow reason without clearing another operation's diagnostic."""
    if not current:
        return proposed
    replaceable = current in _SYNC_PAUSE_REASONS or current.startswith(_SYNC_PAUSE_REASON_PREFIXES)
    return proposed if replaceable else current


def classify_capacity(total_bytes: int) -> str:
    """把书内文字数据体积映射为三级容量策略（§4.3、§9.4）。

    * ``ok``：正常；
    * ``warning``（≥256MiB）：提示并优先维护；
    * ``conservative``（≥384MiB）：暂停新的增强自动写/付费派发，降为免费复检；
    * ``reject``（≥512MiB）：请求前准入拒绝，只能清理或导出。
    """
    if total_bytes >= CAPACITY_REJECT_BYTES:
        return CAPACITY_LEVEL_REJECT
    if total_bytes >= CAPACITY_CONSERVATIVE_BYTES:
        return CAPACITY_LEVEL_CONSERVATIVE
    if total_bytes >= CAPACITY_WARNING_BYTES:
        return CAPACITY_LEVEL_WARNING
    return CAPACITY_LEVEL_OK


def _as_mapping(value: object, *, field_name: str) -> dict[str, object]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{field_name} 必须是对象")
    result: dict[str, object] = {}
    for key, item in cast(Mapping[object, object], value).items():
        if not isinstance(key, str):
            raise ValueError(f"{field_name} 的键必须是字符串")
        result[key] = item
    return result


def _as_str(value: object, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError("字段必须是字符串")
    return value


def _as_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError("字段必须是布尔值")
    return value


def _as_int(value: object, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("字段必须是整数")
    return int(value)


def _string_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("字段必须是字符串列表")
    result: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str):
            raise ValueError("字段必须是字符串列表")
        result.append(item)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class PendingSyncChange:
    """一条“规则已变、正文待同步”的持久待办（不是第二份任务意图）。

    同一规则键只保留最新变更；A→B→C 合并为 C，旧译法集合累积用于定位。
    """

    rule_key: str
    language: str = ""
    execution_revision: int = 0
    retired_targets: tuple[str, ...] = ()
    change_group: str = ""
    log_ref: str = ""
    status: str = PENDING_STATUS_PENDING
    pause_reason: str = ""
    attempts: int = 0
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "rule_key": self.rule_key,
            "language": self.language,
            "execution_revision": self.execution_revision,
            "retired_targets": list(self.retired_targets),
            "change_group": self.change_group,
            "log_ref": self.log_ref,
            "status": self.status,
            "pause_reason": self.pause_reason,
            "attempts": self.attempts,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> PendingSyncChange:
        status = _as_str(data.get("status"), PENDING_STATUS_PENDING)
        if status not in _VALID_PENDING_STATUSES:
            raise ValueError(f"待办状态无效：{status!r}")
        rule_key = _as_str(data.get("rule_key"))
        if not rule_key:
            raise ValueError("待办缺少 rule_key")
        return cls(
            rule_key=rule_key,
            language=_as_str(data.get("language")),
            execution_revision=_as_int(data.get("execution_revision")),
            retired_targets=_string_tuple(data.get("retired_targets")),
            change_group=_as_str(data.get("change_group")),
            log_ref=_as_str(data.get("log_ref")),
            status=status,
            pause_reason=_as_str(data.get("pause_reason")),
            attempts=_as_int(data.get("attempts")),
            updated_at=_as_str(data.get("updated_at")),
        )

    @property
    def size_bytes(self) -> int:
        return len(json.dumps(self.to_dict(), ensure_ascii=False).encode("utf-8"))


@dataclass(frozen=True, slots=True)
class OpenRun:
    """一个尚未完成的增强运行标记；完成或转待办后才清除。"""

    run_id: str
    language: str = ""
    session_id: str = ""
    started_at: str = ""
    document_signature: str = ""
    status: str = RUN_STATUS_RUNNING

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "language": self.language,
            "session_id": self.session_id,
            "started_at": self.started_at,
            "document_signature": self.document_signature,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> OpenRun:
        run_id = _as_str(data.get("run_id"))
        if not run_id:
            raise ValueError("运行标记缺少 run_id")
        return cls(
            run_id=run_id,
            language=_as_str(data.get("language")),
            session_id=_as_str(data.get("session_id")),
            started_at=_as_str(data.get("started_at")),
            document_signature=_as_str(data.get("document_signature")),
            status=_as_str(data.get("status"), RUN_STATUS_RUNNING),
        )


@dataclass(frozen=True, slots=True)
class AdoptionReceiptRef:
    """书籍侧的候选采用回执；候选文件确认保存后才条件移除。"""

    operation_id: str
    candidate_id: str = ""
    language: str = ""
    candidate_revision: int = 0
    value_digest: str = ""
    rule_keys: tuple[str, ...] = ()
    rule_execution_revision: int = 0
    status: str = ""
    input_channel: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "candidate_id": self.candidate_id,
            "language": self.language,
            "candidate_revision": self.candidate_revision,
            "value_digest": self.value_digest,
            "rule_keys": list(self.rule_keys),
            "rule_execution_revision": self.rule_execution_revision,
            "status": self.status,
            "input_channel": self.input_channel,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AdoptionReceiptRef:
        operation_id = _as_str(data.get("operation_id"))
        if not operation_id:
            raise ValueError("采用回执缺少 operation_id")
        return cls(
            operation_id=operation_id,
            candidate_id=_as_str(data.get("candidate_id")),
            language=_as_str(data.get("language")),
            candidate_revision=_as_int(data.get("candidate_revision")),
            value_digest=_as_str(data.get("value_digest")),
            rule_keys=_string_tuple(data.get("rule_keys")),
            rule_execution_revision=_as_int(data.get("rule_execution_revision")),
            status=_as_str(data.get("status")),
            input_channel=_as_str(data.get("input_channel")),
        )


def _new_pending() -> dict[str, PendingSyncChange]:
    return {}


def _new_runs() -> dict[str, OpenRun]:
    return {}


def _new_summary() -> dict[str, int]:
    return {}


def _new_adoptions() -> dict[str, AdoptionReceiptRef]:
    return {}


@dataclass(frozen=True, slots=True)
class ConsistencyState:
    """本书一致性状态；所有字段都是可持久化的普通值。"""

    #: 默认开启：新导入的书籍自动启用术语一致性；用户显式关闭后按书保存。
    enabled: bool = True
    allow_manual_term_patches: bool = False
    state_revision: int = 0
    execution_revision: int = 0
    pending_sync_changes: Mapping[str, PendingSyncChange] = field(default_factory=_new_pending)
    pending_overflow_ref: str = ""
    requires_full_check: bool = False
    open_runs: Mapping[str, OpenRun] = field(default_factory=_new_runs)
    pause_reason: str = ""
    capacity_paused: bool = False
    last_checked_signature: str = ""
    last_check_summary: Mapping[str, int] = field(default_factory=_new_summary)
    review_index_ref: str = ""
    last_observed_global_digest: str = ""
    last_observed_effective_rules_ref: str = ""
    forward_only_policies_ref: str = ""
    forward_only_policy_revision: int = 0
    row_term_exceptions_ref: str = ""
    unacknowledged_candidate_adoptions: Mapping[str, AdoptionReceiptRef] = field(
        default_factory=_new_adoptions
    )

    # ── 序列化 ──────────────────────────────────

    @property
    def has_unfinished_sync(self) -> bool:
        return bool(
            self.pending_sync_changes
            or self.pending_overflow_ref
            or self.open_runs
            or self.requires_full_check
            or self.pause_reason
            or self.capacity_paused
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "allow_manual_term_patches": self.allow_manual_term_patches,
            "state_revision": self.state_revision,
            "execution_revision": self.execution_revision,
            "pending_sync_changes": {
                key: value.to_dict() for key, value in sorted(self.pending_sync_changes.items())
            },
            "pending_overflow_ref": self.pending_overflow_ref,
            "requires_full_check": self.requires_full_check,
            "open_runs": {key: value.to_dict() for key, value in sorted(self.open_runs.items())},
            "pause_reason": self.pause_reason,
            "capacity_paused": self.capacity_paused,
            "last_checked_signature": self.last_checked_signature,
            "last_check_summary": dict(sorted(self.last_check_summary.items())),
            "review_index_ref": self.review_index_ref,
            "last_observed_global_digest": self.last_observed_global_digest,
            "last_observed_effective_rules_ref": self.last_observed_effective_rules_ref,
            "forward_only_policies_ref": self.forward_only_policies_ref,
            "forward_only_policy_revision": self.forward_only_policy_revision,
            "row_term_exceptions_ref": self.row_term_exceptions_ref,
            "unacknowledged_candidate_adoptions": {
                key: value.to_dict()
                for key, value in sorted(self.unacknowledged_candidate_adoptions.items())
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | None) -> ConsistencyState:
        """解析状态；缺失字段按“关闭/空”处理，类型错误视为格式错误。"""
        if data is None:
            return cls()
        pending_raw = _as_mapping(
            data.get("pending_sync_changes"), field_name="pending_sync_changes"
        )
        pending: dict[str, PendingSyncChange] = {}
        for key, item in pending_raw.items():
            if not isinstance(item, Mapping):
                raise ValueError("待办条目必须是对象")
            change = PendingSyncChange.from_dict(cast(Mapping[str, object], item))
            pending[key] = change
        runs_raw = _as_mapping(data.get("open_runs"), field_name="open_runs")
        runs: dict[str, OpenRun] = {}
        for key, item in runs_raw.items():
            if not isinstance(item, Mapping):
                raise ValueError("运行标记必须是对象")
            runs[key] = OpenRun.from_dict(cast(Mapping[str, object], item))
        adoption_raw = _as_mapping(
            data.get("unacknowledged_candidate_adoptions"),
            field_name="unacknowledged_candidate_adoptions",
        )
        adoptions: dict[str, AdoptionReceiptRef] = {}
        for key, item in adoption_raw.items():
            if not isinstance(item, Mapping):
                raise ValueError("采用回执必须是对象")
            adoptions[key] = AdoptionReceiptRef.from_dict(cast(Mapping[str, object], item))
        summary_raw = _as_mapping(data.get("last_check_summary"), field_name="last_check_summary")
        summary: dict[str, int] = {}
        for key, item in summary_raw.items():
            summary[key] = _as_int(item)
        return cls(
            enabled=_as_bool(data.get("enabled")),
            allow_manual_term_patches=_as_bool(data.get("allow_manual_term_patches")),
            state_revision=_as_int(data.get("state_revision")),
            execution_revision=_as_int(data.get("execution_revision")),
            pending_sync_changes=pending,
            pending_overflow_ref=_as_str(data.get("pending_overflow_ref")),
            requires_full_check=_as_bool(data.get("requires_full_check")),
            open_runs=runs,
            pause_reason=_as_str(data.get("pause_reason")),
            capacity_paused=_as_bool(
                data.get(
                    "capacity_paused", _as_str(data.get("pause_reason")).startswith("存储容量：")
                )
            ),
            last_checked_signature=_as_str(data.get("last_checked_signature")),
            last_check_summary=summary,
            review_index_ref=_as_str(data.get("review_index_ref")),
            last_observed_global_digest=_as_str(data.get("last_observed_global_digest")),
            last_observed_effective_rules_ref=_as_str(
                data.get("last_observed_effective_rules_ref")
            ),
            forward_only_policies_ref=_as_str(data.get("forward_only_policies_ref")),
            forward_only_policy_revision=_as_int(data.get("forward_only_policy_revision")),
            row_term_exceptions_ref=_as_str(data.get("row_term_exceptions_ref")),
            unacknowledged_candidate_adoptions=adoptions,
        )

    # ── 变更辅助 ────────────────────────────────

    def with_change(self, **fields: object) -> ConsistencyState:
        """返回替换字段后的新状态；调用方负责提升修订号。"""
        return replace(self, **fields)

    def pending_bytes(self) -> int:
        return sum(change.size_bytes for change in self.pending_sync_changes.values())

    def compact_open_runs(self) -> ConsistencyState:
        """Fold excessive recovery markers into a full check, keeping recent runs."""
        runs = self.open_runs
        size = len(
            json.dumps(
                {key: run.to_dict() for key, run in runs.items()}, ensure_ascii=False
            ).encode("utf-8")
        )
        if len(runs) <= MAX_OPEN_RUNS and size <= MAX_OPEN_RUN_BYTES:
            return self
        retained: dict[str, OpenRun] = {}
        used = 2
        for key, run in sorted(
            reversed(list(runs.items())), key=lambda item: item[1].started_at, reverse=True
        ):
            cost = len(json.dumps({key: run.to_dict()}, ensure_ascii=False).encode("utf-8"))
            if len(retained) < MAX_OPEN_RUNS // 2 and used + cost <= MAX_OPEN_RUN_BYTES // 2:
                retained[key] = run
                used += cost
        return replace(
            self,
            open_runs=retained,
            requires_full_check=True,
            pause_reason=sync_pause_reason(
                self.pause_reason, "未完成运行标记达到容量上限，已合并为一次全量检查。"
            ),
        )

    def pending_capacity_exceeded(self) -> bool:
        return (
            len(self.pending_sync_changes) > MAX_PENDING_SYNC_CHANGES
            or self.pending_bytes() > MAX_PENDING_SYNC_BYTES
        )

    def adoption_capacity_exceeded(self) -> bool:
        size = sum(
            len(json.dumps(item.to_dict(), ensure_ascii=False).encode("utf-8"))
            for item in self.unacknowledged_candidate_adoptions.values()
        )
        return (
            len(self.unacknowledged_candidate_adoptions) > MAX_ADOPTION_RECEIPTS
            or size > MAX_ADOPTION_RECEIPT_BYTES
        )

    def merge_pending(self, change: PendingSyncChange) -> ConsistencyState:
        """合并同键待办：保留最新规则版本并累积旧译法。"""
        existing = self.pending_sync_changes.get(change.rule_key)
        if existing is not None and existing.execution_revision > change.execution_revision:
            # Delayed events must not restore an older group, status or retry budget.
            return self
        retired = set(existing.retired_targets if existing else ())
        retired.update(change.retired_targets)
        if existing is not None and existing.execution_revision == change.execution_revision:
            # 相同执行版本重复事件：只刷新时间，不重复累积。
            retired.update(existing.retired_targets)
        merged = replace(
            change,
            retired_targets=tuple(sorted(item for item in retired if item)),
            attempts=existing.attempts if existing is not None else change.attempts,
            change_group=change.change_group or (existing.change_group if existing else ""),
            log_ref=change.log_ref or (existing.log_ref if existing else ""),
        )
        updated = dict(self.pending_sync_changes)
        updated[change.rule_key] = merged
        return replace(self, pending_sync_changes=updated)


__all__ = [
    "CAPACITY_CONSERVATIVE_BYTES",
    "CAPACITY_LEVEL_CONSERVATIVE",
    "CAPACITY_LEVEL_OK",
    "CAPACITY_LEVEL_REJECT",
    "CAPACITY_LEVEL_WARNING",
    "CAPACITY_REJECT_BYTES",
    "CAPACITY_WARNING_BYTES",
    "MAX_ADOPTION_RECEIPT_BYTES",
    "MAX_ADOPTION_RECEIPTS",
    "MAX_CONSISTENCY_BYTES",
    "MAX_OPEN_RUNS",
    "MAX_OPEN_RUN_BYTES",
    "MAX_PENDING_SYNC_BYTES",
    "MAX_PENDING_SYNC_CHANGES",
    "MAX_ROW_ALIAS_REFERENCES",
    "MAX_ROW_TERM_EXCEPTIONS",
    "MAX_SNAPSHOT_CONTENT_BYTES",
    "PENDING_STATUS_FAILED",
    "PENDING_STATUS_PAUSED",
    "PENDING_STATUS_PENDING",
    "AdoptionReceiptRef",
    "ConsistencyState",
    "OpenRun",
    "PendingSyncChange",
    "classify_capacity",
]
