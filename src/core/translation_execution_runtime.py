#!/usr/bin/env python3
"""Per-run/attempt mutable execution runtime (review §8.5, spec A2).

Only this runtime owns mutable thinking observations.  It is bound to one
editor run or one queue attempt and is never attached to an API instance or a
provider-global singleton that could be reused by another attempt.

The observation is an *absorption* state machine: once any valid evidence says
thinking is still active (``INEFFECTIVE``), later "no reasoning seen" results
from parallel requests cannot reset it to "off".
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import replace

from ..domain.translation_runtime import (
    ThinkingEvidence,
    ThinkingSnapshot,
    ThinkingState,
)

THINKING_SLOW_WARNING_MESSAGE = (
    "当前服务无法关闭或无法确认关闭思考模式，翻译可能会很慢；任务将继续执行。"
)

THINKING_INEFFECTIVE_WARNING_MESSAGE = (
    "已请求关闭思考模式，但服务仍返回了推理内容；翻译可能会很慢，任务将继续执行。"
)


def _merge_state(current: ThinkingState, incoming: ThinkingState) -> ThinkingState:
    """Merge observations with absorbing failure and explicit-off priority."""
    if current is ThinkingState.INEFFECTIVE:
        return current
    if incoming is ThinkingState.INEFFECTIVE:
        return incoming
    # Rejected disable support remains negative evidence for this attempt.
    if current is ThinkingState.UNSUPPORTED or incoming is ThinkingState.UNSUPPORTED:
        return ThinkingState.UNSUPPORTED
    if incoming is ThinkingState.OFF_VERIFIED:
        return incoming
    if current is ThinkingState.OFF_VERIFIED:
        return current
    if incoming is ThinkingState.OFF_REQUESTED:
        if current is ThinkingState.UNKNOWN:
            return incoming
        return current
    # UNKNOWN evidence never downgrades an existing observation.
    return current


class ThinkingObservation:
    """Thread-safe observation holder with a single warning claim per attempt."""

    def __init__(
        self,
        *,
        run_id: str,
        attempt_id: str,
        initial_state: ThinkingState = ThinkingState.UNKNOWN,
    ) -> None:
        self._lock = threading.Lock()
        self._snapshot = ThinkingSnapshot.initial(
            run_id=run_id,
            attempt_id=attempt_id,
            state=initial_state,
            observed_at_monotonic=time.monotonic(),
        )
        self._warning_claimed = False

    @property
    def run_id(self) -> str:
        return self._snapshot.run_id

    @property
    def attempt_id(self) -> str:
        return self._snapshot.attempt_id

    def snapshot(self) -> ThinkingSnapshot:
        """Return the current immutable snapshot for a budget decision."""
        with self._lock:
            return self._snapshot

    def record(self, evidence: ThinkingEvidence) -> ThinkingSnapshot:
        """Merge one observation; only a real state/evidence change bumps revision."""
        with self._lock:
            current = self._snapshot
            merged = _merge_state(current.state, evidence.state)
            if merged is current.state and evidence.state is not current.state:
                # Absorbing/verified states ignore contrary later evidence; the
                # provenance code must not be rewritten by a non-applied event.
                return current
            if merged is current.state and evidence.evidence_code == current.evidence_code:
                return current
            self._snapshot = replace(
                current,
                state=merged,
                revision=current.revision + 1,
                evidence_code=evidence.evidence_code,
                request_id=evidence.request_id,
                observed_at_monotonic=time.monotonic(),
            )
            return self._snapshot

    def claim_warning(self, *, run_id: str, attempt_id: str) -> bool:
        """Claim the single "thinking may be slow" notice for this attempt."""
        with self._lock:
            if run_id != self._snapshot.run_id or attempt_id != self._snapshot.attempt_id:
                return False
            if self._warning_claimed:
                return False
            self._warning_claimed = True
            return True


class TranslationExecutionRuntime:
    """Runtime wrapper verifying run/attempt identity before recording evidence."""

    def __init__(
        self,
        *,
        run_id: str,
        attempt_id: str,
        initial_state: ThinkingState = ThinkingState.UNKNOWN,
        notice_callback: Callable[[str], None] | None = None,
    ) -> None:
        self.run_id = run_id
        self.attempt_id = attempt_id
        self.observation = ThinkingObservation(
            run_id=run_id,
            attempt_id=attempt_id,
            initial_state=initial_state,
        )
        self._notice_lock = threading.Lock()
        self._notice: str | None = None
        self._notice_callback = notice_callback

    def snapshot(self) -> ThinkingSnapshot:
        return self.observation.snapshot()

    def record(
        self, evidence: ThinkingEvidence, *, run_id: str, attempt_id: str
    ) -> ThinkingSnapshot:
        """Record only evidence belonging to this runtime; late events are dropped."""
        if run_id != self.run_id or attempt_id != self.attempt_id:
            return self.observation.snapshot()
        return self.observation.record(evidence)

    def claim_warning(self) -> bool:
        return self.observation.claim_warning(run_id=self.run_id, attempt_id=self.attempt_id)

    def observe(
        self, evidence: ThinkingEvidence, *, run_id: str, attempt_id: str
    ) -> ThinkingSnapshot:
        """Record evidence and deliver one nonblocking notice outside locks."""
        snapshot = self.record(evidence, run_id=run_id, attempt_id=attempt_id)
        if run_id != self.run_id or attempt_id != self.attempt_id:
            return snapshot
        if (
            snapshot.state
            in (ThinkingState.UNKNOWN, ThinkingState.UNSUPPORTED, ThinkingState.INEFFECTIVE)
            or evidence.warning_message
        ):
            message = evidence.warning_message or (
                THINKING_INEFFECTIVE_WARNING_MESSAGE
                if snapshot.state is ThinkingState.INEFFECTIVE
                else THINKING_SLOW_WARNING_MESSAGE
            )
            self.note_slow_warning(message)
        return snapshot

    def note_slow_warning(self, message: str) -> None:
        """Store the single attempt-level notice for any worker to deliver."""
        if not self.claim_warning():
            return
        with self._notice_lock:
            if self._notice is None:
                self._notice = message
        if self._notice_callback is not None:
            self._notice_callback(message)

    def consume_notice(self) -> str | None:
        """Take the pending notice once; concurrent workers never duplicate it."""
        with self._notice_lock:
            notice = self._notice
            self._notice = None
            return notice


__all__ = [
    "THINKING_INEFFECTIVE_WARNING_MESSAGE",
    "THINKING_SLOW_WARNING_MESSAGE",
    "ThinkingObservation",
    "TranslationExecutionRuntime",
]
