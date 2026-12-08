#!/usr/bin/env python3
"""术语一致性协调器（总体方案 §8.1、§8.3）。

生产 UI 仅使用 ``TermWorkLifecycle`` 的取消令牌。主窗口执行链见
``prepare_term_patches`` / ``_apply_term_patches_with_history`` 与运行库持久费用凭证。
``TermConsistencyCoordinator`` 是隔离的内存计划执行工具，用于离线调用和
单元测试；它不具备生产保存/恢复/持久费用授权能力，禁止作为 UI 执行器。

离线工具职责集中在**执行顺序与内存幂等**，不含 UI：

* 同一个计划签名只执行一次；重复勾选/完成回调/菜单补检复用结果；
* 自动修补先再次核对行身份/元数据版本，再写回文档；
* API 重译按 ``(book, row, language, 规则摘要, 输出摘要)`` 去重；同一修订代
  只允许一次自动修正运行，用户显式重试才建立新的尝试；
* 停止/切书/关闭模式使工作令牌失效，迟到结果不得写回。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable, Sequence

from .term_consistency import (
    FragmentPatch,
    TermConsistencyPlan,
    apply_plan_patches,
)
from .translation_document import TranslationDocument


class ConsistencyStatus(str, Enum):
    DISABLED = "disabled"
    READY = "ready"
    PATCHING = "patching"
    RETRANSLATING = "retranslating"
    SYNCED = "synced"
    PARTIAL = "partial"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class CoordinatorResult:
    status: ConsistencyStatus
    signature: str = ""
    applied: int = 0
    skipped: int = 0
    conflicts: int = 0
    retranslation_indices: tuple[int, ...] = ()
    message: str = ""
    reused: bool = False


@dataclass(frozen=True, slots=True)
class AttemptKey:
    row_id: str
    language: str
    rules_digest: str
    output_digest: str


def _new_attempts() -> set[AttemptKey]:
    return set()


def _new_budget() -> dict[tuple[str, str], str]:
    return {}


@dataclass
class TermWorkLifecycle:
    """Production cancellation state only; no patch, cache or fee decisions."""

    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, init=False)
    _token: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)

    # ── 生命周期 ────────────────────────────────

    def stop(self) -> None:
        """使当前工作令牌失效；已完成修改与待办保留。"""
        with self._lock:
            self._token += 1
            self._closed = True

    def resume(self) -> None:
        with self._lock:
            self._closed = False

    @property
    def work_token(self) -> int:
        return self._token

    def is_current(self, token: int) -> bool:
        with self._lock:
            return not self._closed and token == self._token


@dataclass
class TermConsistencyCoordinator(TermWorkLifecycle):
    """Standalone in-memory runner; never owns production UI or persisted budgets."""

    document: TranslationDocument | None = None
    apply_patches: Callable[[TranslationDocument, Sequence[FragmentPatch]], dict[str, int]] = (
        apply_plan_patches
    )
    request_retranslation: Callable[[Sequence[int]], bool] | None = None
    _last_signature: str = ""
    _last_result: CoordinatorResult | None = None
    _attempts: set[AttemptKey] = field(default_factory=_new_attempts, repr=False)
    _auto_fix_budget: dict[tuple[str, str], str] = field(default_factory=_new_budget, repr=False)

    # ── 执行 ────────────────────────────────────

    def execute(
        self,
        plan: TermConsistencyPlan,
        *,
        allow_paid: bool = False,
        apply_local: bool = True,
    ) -> CoordinatorResult:
        """应用本地片段修补并按需请求稀疏重译；同签名复用结果。"""
        with self._lock:
            if self._closed:
                return CoordinatorResult(ConsistencyStatus.STOPPED, plan.signature)
            token = self._token
            if self._last_signature == plan.signature and self._last_result is not None:
                cached = self._last_result
                return CoordinatorResult(
                    status=cached.status,
                    signature=cached.signature,
                    applied=0,
                    skipped=0,
                    conflicts=0,
                    retranslation_indices=cached.retranslation_indices,
                    message="签名未变化，复用上次检查结果，不重复扫描或调用 API。",
                    reused=True,
                )
            applied = skipped = conflicts = 0
            status = ConsistencyStatus.READY
            if apply_local and plan.patches and self.document is not None:
                status = ConsistencyStatus.PATCHING
                counts = self.apply_patches(self.document, plan.patches)
                applied = counts.get("applied", 0)
                skipped = counts.get("skipped", 0)
                conflicts = counts.get("conflicts", 0)
            if not self.is_current(token):
                return CoordinatorResult(ConsistencyStatus.STOPPED, plan.signature)
            retranslation: tuple[int, ...] = ()
            if plan.retranslation_indices:
                if allow_paid and self.request_retranslation is not None:
                    status = ConsistencyStatus.RETRANSLATING
                    accepted = self.request_retranslation(plan.retranslation_indices)
                    if accepted:
                        retranslation = plan.retranslation_indices
                else:
                    status = ConsistencyStatus.PARTIAL
            elif plan.is_fully_synced and not conflicts:
                status = ConsistencyStatus.SYNCED
            else:
                status = ConsistencyStatus.PARTIAL
            result = CoordinatorResult(
                status=status,
                signature=plan.signature,
                applied=applied,
                skipped=skipped,
                conflicts=conflicts,
                retranslation_indices=retranslation,
                message=(
                    f"已修补 {applied} 行；跳过 {skipped} 个片段；冲突 {conflicts} 个片段；"
                    f"待重译 {len(plan.retranslation_indices)} 行。"
                ),
            )
            self._last_signature = plan.signature
            self._last_result = result
            return result

    # ── 费用/尝试去重 ────────────────────────────

    def should_dispatch(
        self,
        row_id: str,
        *,
        language: str,
        rules_digest: str,
        output_digest: str,
        revision_key: str,
    ) -> bool:
        """同一尝试键最多自动派发一次；同修订代不因新输出摘要循环请求。"""
        key = AttemptKey(row_id, language, rules_digest, output_digest)
        revision_slot = (row_id, language)
        with self._lock:
            if key in self._attempts:
                return False
            if self._auto_fix_budget.get(revision_slot) == revision_key:
                return False
            self._attempts.add(key)
            self._auto_fix_budget[revision_slot] = revision_key
            return True

    def allow_explicit_retry(self, indices: Iterable[int], *, row_ids: Sequence[str]) -> list[int]:
        """用户显式“重试失败项”：只清除选定行的尝试记录。"""
        allowed: list[int] = []
        with self._lock:
            selected = set(indices)
            for index, row_id in enumerate(row_ids):
                if index not in selected:
                    continue
                self._attempts = {key for key in self._attempts if key.row_id != row_id}
                self._auto_fix_budget = {
                    slot: value
                    for slot, value in self._auto_fix_budget.items()
                    if slot[0] != row_id
                }
                allowed.append(index)
            self._last_signature = ""
            self._last_result = None
        return allowed


__all__ = [
    "AttemptKey",
    "ConsistencyStatus",
    "CoordinatorResult",
    "TermConsistencyCoordinator",
    "TermWorkLifecycle",
]
