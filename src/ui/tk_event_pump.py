#!/usr/bin/env python3
"""PERF：Tk 主线程事件泵。

按固定间隔（默认 50ms，对应 20 次/秒）在 Tk 主线程排空事件邮箱并驱动渲染。

约束（见 TEXT_TRANSLATION_STARTUP_PERFORMANCE_REPAIR_PLAN.md §6.4）：
- ``start`` / ``_poll`` / ``close`` 只由 Tk 主线程调用。
- 工作线程只能调用 ``mailbox.publish()``。
- 终结事件先于本轮残留流式事件处理；终结事件发布时已经移除同批次流式状态。
- ``close`` 必须由 ``TranslationController.close()`` 在窗口关闭时调用，
  并确保 ``run_id`` 已失效。

事件泵取代了旧的 ``TkUpdateCoalescer``：
- 旧方案在工作线程中调用 ``root.after()``（跨线程 Tk 调用）。
- 新方案工作线程只调用 ``mailbox.publish()``，只有事件泵在主线程调用 ``after``。
"""

from __future__ import annotations

import time
from typing import Callable

from ..application.translation_events import TranslationProgressEvent
from .translation_event_mailbox import TranslationEventMailbox


class TkTranslationEventPump:
    """Tk 主线程事件泵：周期性排空邮箱并调用渲染回调。"""

    def __init__(
        self,
        root,
        mailbox: TranslationEventMailbox,
        render: Callable[[TranslationProgressEvent], None],
        interval_ms: int = 50,
        *,
        max_frame_ms: float = 8.0,
        max_events_per_poll: int = 64,
    ) -> None:
        self._root = root
        self._mailbox = mailbox
        self._render = render
        # 默认 50ms 对应 20 次/秒，满足"不超过 25 次/秒"的验收标准。
        self._interval_ms = interval_ms
        self._after_id = None
        self._closed = False
        self._max_frame_seconds = max(0.001, max_frame_ms / 1000)
        self._max_events_per_poll = max(1, max_events_per_poll)
        self._pending: Callable[[], bool] | None = None

    def defer(self, resume: Callable[[], bool]) -> None:
        """Keep later events in the mailbox until this batch is ready to finish."""
        self._pending = resume

    def cancel_deferred(self) -> None:
        self._pending = None

    def start(self) -> None:
        """启动事件泵。幂等：已启动或已关闭时不再调度。"""
        if self._closed or self._after_id is not None:
            return
        delay = 5 if self._pending else 1 if self._mailbox.has_pending() else self._interval_ms
        self._after_id = self._root.after(delay, self._poll)

    def _poll(self) -> None:
        """排空邮箱并渲染。只在 Tk 主线程执行。"""
        self._after_id = None
        if self._closed:
            return
        deadline = time.monotonic() + self._max_frame_seconds
        try:
            if self._pending is not None:
                resume, self._pending = self._pending, None
                if not resume() and not self._closed:
                    self._pending = resume
                if self._pending is not None or time.monotonic() >= deadline:
                    return
            for _ in range(self._max_events_per_poll):
                if self._closed:
                    break
                event = self._mailbox.pop_next()
                if event is None:
                    break
                self._render(event)
                if self._pending is not None or time.monotonic() >= deadline:
                    break
        finally:
            # Leave deferred work in the mailbox: later completion/cancellation
            # can still invalidate previews and discard_run can remove it.
            self.start()

    def close(self) -> None:
        """关闭事件泵，取消待执行的 after 回调。幂等。"""
        self._closed = True
        self.cancel_deferred()
        if self._after_id is not None:
            try:
                self._root.after_cancel(self._after_id)
            except Exception:
                # Tk 可能已被销毁，忽略取消失败。
                pass
            self._after_id = None

    @property
    def is_closed(self) -> bool:
        """事件泵是否已关闭。"""
        return self._closed
