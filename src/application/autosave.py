#!/usr/bin/env python3
"""PERF：自动保存协调器。

基于 generation 的保存状态机，取代旧的 ``_save_in_progress`` +
``_save_dirty_again`` 跨线程布尔标志。

详见 ``TEXT_TRANSLATION_STARTUP_PERFORMANCE_REPAIR_PLAN.md`` §8。

设计要点：
- 保存状态只在 Tk 主线程修改（CLEAN/DIRTY/SAVE_SCHEDULED/SAVING/SAVE_FAILED）。
- 后台 worker 只做文件 I/O，通过 ``queue.SimpleQueue`` 返回 ``SaveResult``。
- worker 不调用 ``root.after()`` 或任何 Tk API。
- generation 等于 ``TranslationDocument.version``，用于判断保存是否覆盖最新版本。
- 单飞：同一时刻最多一个保存线程，期间的新编辑只增加 version，不启动并行写入。
- 保存结果回主线程后按 generation 校验决定 CLEAN/DIRTY/SAVE_FAILED。
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Callable, Protocol, cast

from ..utils.logger import get_logger
from .book_output_revision import OutputRevision, read_output_revision
from .book_registry import BookContext
from .glossary_usage_store import BatchPayload, UsagePayload
from .translation_document import RowSnapshot, TranslationDocument

logger = get_logger(__name__)


ScheduledCallback = Callable[[], None]
ScheduleCallback = Callable[[int, ScheduledCallback], str]
CancelCallback = Callable[[str], None]
UsageDelta = tuple[
    tuple[UsagePayload, ...],
    tuple[BatchPayload, ...],
    tuple[object, ...],
]
UsageJob = Callable[[], UsageDelta]
ReceiptPublisher = Callable[[], bool]
ReceiptJob = Callable[[], ReceiptPublisher]


class TextFileWriter(Protocol):
    """The persistence surface required by the autosave worker."""

    def write_file(self, file_path: str, content: str) -> object:
        """Persist text or raise an exception when the write fails."""


class EpubTranslationWriter(Protocol):
    """The EPUB mapping persistence surface required by the autosave worker."""

    def save_translations(self, mapping_dir: str, translated_lines: list[str]) -> None:
        """Persist the translated mapping or raise an exception."""


# ── 不可变数据结构 ──────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SaveSnapshot:
    """保存快照：主线程构造，后台线程消费。

    - ``generation``：发起保存时的 ``document.version``，用于结果校验。
    - ``target_lines``：不可变 tuple，后台线程遍历期间主线程编辑不影响快照。
    - ``row_payload``：同代逐行元数据（row_id/双摘要/语言/版本），由文档
      模型在主线程冻结；后台 worker 只编码摘要，不访问 Tk。
    - ``usage_payload`` / ``batch_payload`` / ``snapshot_nodes``：同代消费
      引用与规则快照，与正文/元数据在同一 SQLite 事务落盘。
    """

    generation: int
    target_path: Path
    mapping_dir: Path | None
    target_lines: tuple[str, ...]
    save_token: str = ""
    book_id: str = ""
    row_payload: tuple[RowSnapshot, ...] = ()
    usage_payload: tuple[UsagePayload, ...] = ()
    batch_payload: tuple[BatchPayload, ...] = ()
    snapshot_nodes: tuple[object, ...] = ()
    usage_job: UsageJob | None = None
    metadata_error: str = ""
    recovery_directory: Path | None = None
    source_lines: tuple[str, ...] = ()
    expected_output: OutputRevision | None = None
    receipt_job: ReceiptJob | None = None


@dataclass(frozen=True, slots=True)
class SaveResult:
    """保存结果：后台线程构造，主线程消费。

    - ``generation``：对应发起保存时的版本号。
    - ``succeeded``：正文是否写入成功。
    - ``metadata_succeeded``：术语元数据/消费索引是否同代落盘；正文成功而
      元数据失败时界面必须分别报告，不能宣称整体已保存。
    """

    generation: int
    succeeded: bool
    elapsed_seconds: float
    bytes_written: int
    error_message: str | None = None
    metadata_succeeded: bool = True
    metadata_error: str = ""
    maintenance_error: str = ""
    output_revision: OutputRevision | None = None
    forward_release_error: str = ""
    publish_receipts: ReceiptPublisher | None = None


# ── 状态机 ──────────────────────────────────────────────

# 状态常量
CLEAN = "CLEAN"
DIRTY = "DIRTY"
SAVE_SCHEDULED = "SAVE_SCHEDULED"
SAVING = "SAVING"
SAVE_FAILED = "SAVE_FAILED"


class AutosaveCoordinator:
    """自动保存协调器。

    状态转换（只在主线程修改）::

        CLEAN
          -> DIRTY                  编辑发生
          -> SAVE_SCHEDULED         debounce 到期
          -> SAVING(generation=N)  worker 启动
          -> CLEAN                  persisted_generation == document.version
          -> DIRTY                 保存期间产生新版本
          -> SAVE_FAILED           写入失败

    用法::

        coordinator = AutosaveCoordinator(
            document=doc,
            file_handler=file_handler,
            epub_processor=epub_proc,
            schedule_callback=root.after,
            result_callback=on_save_result,
        )
        coordinator.mark_dirty(source="edit")       # 编辑后调用
        coordinator.flush()                          # 关闭时同步等待
    """

    def __init__(
        self,
        document: TranslationDocument,
        file_handler: TextFileWriter,
        epub_processor: EpubTranslationWriter,
        schedule_callback: ScheduleCallback,
        result_callback: Callable[[SaveResult], None],
        cancel_callback: CancelCallback | None = None,
        metadata_hook: object | None = None,
    ) -> None:
        self._document = document
        self._file_handler = file_handler
        self._epub_processor = epub_processor
        self._schedule = schedule_callback
        self._cancel = cancel_callback
        self._on_result = result_callback
        # ``BookSaveCoordinator``（duck-typed）：prepare/commit 元数据与消费。
        self._metadata_hook = metadata_hook
        self._usage_provider: Callable[[], UsageDelta | UsageJob] | None = None
        self.receipt_provider: Callable[[int], ReceiptJob | None] | None = None
        self.output_guard: Callable[[Path, Path | None], OutputRevision | None] | None = None
        self._full_metadata_pending = False
        self._full_metadata_in_flight = False

        self._state = CLEAN
        self._save_generation: int = 0
        self._save_thread: threading.Thread | None = None
        self._result_queue: SimpleQueue[SaveResult] = SimpleQueue()
        # 主线程轮询结果队列的 after_id
        self._poll_after_id: str | None = None
        # debounce 的 after_id
        self._debounce_after_id: str | None = None
        # 最大延迟的 after_id（避免普通 debounce 永远被推迟）
        self._max_delay_after_id: str | None = None
        # flush 等待事件
        self._flush_event = threading.Event()
        self._flush_event.set()  # 初始无保存，无需等待
        self._closed = False
        # P0-1：discard_pending 等待 SAVING 完成时置 True，
        # 让 _handle_result / _drain_result_inline 完成后强制置 CLEAN
        # 而非 DIRTY（即使 generation 落后），不再调度新保存
        self._discard_after_save: bool = False
        self._target_path: Path | None = None
        self._mapping_dir: Path | None = None

    @property
    def state(self) -> str:
        """当前保存状态。"""
        return self._state

    @property
    def is_saving(self) -> bool:
        """是否正在保存。"""
        return self._state == SAVING

    # ── 主线程：标记 dirty 并调度 ────────────────────────

    def mark_dirty(
        self,
        *,
        source: str = "edit",
        debounce_ms: int = 1000,
        max_delay_ms: int = 5000,
    ) -> None:
        """标记文档为脏，按来源调度保存。

        - ``source="edit"``：人工编辑，debounce 1000ms，最大延迟 5000ms。
        - ``source="batch"``：批次完成，debounce 3000ms，最大延迟 10000ms。
        - ``source="flush"``：立即保存（暂停/停止/完成/显式保存/关闭）。
        """
        if self._closed:
            return

        if source == "flush":
            # 立即保存：取消 debounce，直接启动
            self._cancel_debounce()
            self._start_save()
            return

        # 非立即保存：状态至少为 DIRTY
        if self._state in (CLEAN, SAVE_FAILED):
            self._state = DIRTY
        # SAVING 期间也允许 mark_dirty（只增加 version，不启动并行保存）
        # SAVE_SCHEDULED 期间保持原状态

        # 取消旧的 debounce，重新计时
        self._cancel_debounce()
        self._debounce_after_id = self._schedule(debounce_ms, self._on_debounce_expired)

        # 设置最大延迟（避免持续编辑导致 debounce 永远推迟）
        if self._max_delay_after_id is None and max_delay_ms > 0:
            self._max_delay_after_id = self._schedule(max_delay_ms, self._on_max_delay_expired)

    def flush(self, timeout: float = 5.0) -> bool:
        """同步等待当前保存完成（关闭窗口时调用）。

        返回是否在超时前完成。超时必须记录并显示明确失败，
        不可假装已保存。

        PERF §8 D-3 修正：原实现仅 ``_flush_event.wait()``，但
        ``_flush_event`` 由 ``_handle_result`` 设置，而后者通过 Tk 调度的
        ``_poll_result`` 触发。当 ``flush`` 在主线程被调用时（典型关闭路径），
        Tk 主循环被阻塞，``_poll_result`` 无法触发，导致正在进行的保存必然
        超时。改为内联轮询结果队列（不依赖 Tk 调度）。
        """
        if self._closed:
            return self._state == CLEAN
        # 若正在保存且无 pending dirty，直接进入轮询循环
        # 若有 pending dirty / SAVE_FAILED，立即启动一轮保存（不调度 Tk 轮询，
        # 由本方法内联接管）
        if self._state in (DIRTY, SAVE_FAILED):
            self._cancel_debounce()
            self._start_save(begin_polling=False)

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._state == CLEAN:
                return True
            if self._drain_result_inline():
                if self._state == CLEAN:
                    return True
                if self._state == SAVE_FAILED:
                    return False
                # 保存完成但保存期间产生了新版本（state=DIRTY）：再启动一轮
                if self._state == DIRTY and not self.is_saving:
                    self._start_save(begin_polling=False)
            else:
                # 队列空：短暂让出 CPU，等待 worker 产出结果
                time.sleep(0.02)

        # 超时返回前，若仍有保存进行中且协调器未关闭，重启 Tk 轮询
        # 以便主循环接管结果处理（避免结果滞留队列）
        if self.is_saving and self._poll_after_id is None and not self._closed:
            self._poll_result()
        return self._state == CLEAN

    def mark_save_failed(self, reason: str) -> None:
        """主线程发布保存路径等收尾失败时保留可重试状态。"""
        self._state = SAVE_FAILED
        self._full_metadata_pending = True
        logger.error("保存收尾失败：%s", reason)

    def discard_pending(self, timeout: float = 5.0) -> bool:
        """P0-1：放弃未保存的更改，不启动新保存。

        用户在关闭守卫中选择"放弃更改"时调用。与 ``flush`` 相反，
        本方法不触发任何新保存；但若已有磁盘写入正在执行，
        仍会等待其完成（无法安全取消磁盘 I/O），完成后即使
        generation 落后也置为 CLEAN，不再调度新保存。

        返回是否在超时前进入 CLEAN 状态。超时返回 False，
        调用方应明确告知用户保存未完成。
        """
        if self._closed:
            return self._state == CLEAN

        self._cancel_debounce()

        # SAVING 中：等待当前保存完成，结果到达后强制置 CLEAN
        if self._state == SAVING:
            self._discard_after_save = True
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self._state != SAVING:
                    # _drain_result_inline 已根据 _discard_after_save 置 CLEAN
                    return self._state == CLEAN
                if self._drain_result_inline():
                    if self._state != SAVING:
                        return self._state == CLEAN
                else:
                    time.sleep(0.02)
            # 超时：清除标记，保留 SAVING 状态由调用方处理
            self._discard_after_save = False
            logger.error("discard_pending 等待保存完成超时（%.1fs）", timeout)
            return False

        # 非 SAVING（DIRTY / SAVE_SCHEDULED / SAVE_FAILED / CLEAN）：
        # 直接置 CLEAN，flush 不会再启动保存
        self._state = CLEAN
        self._flush_event.set()
        return True

    def close(self) -> None:
        """关闭协调器，不再接受新的保存请求。"""
        self._closed = True
        self._cancel_debounce()
        # 唤醒任何等待 flush 的线程，避免 close 后死锁
        self._flush_event.set()

    def mark_clean(self) -> None:
        """P0-3：手动保存成功后标记为 CLEAN。

        取消 debounce；若不在 SAVING 状态则置 state=CLEAN。
        SAVING 中不修改状态，由 ``_handle_result`` 在保存完成时处理。
        """
        if self._closed:
            return
        self._cancel_debounce()
        if self._state != SAVING:
            self._state = CLEAN
            # 唤醒可能等待 flush 的线程
            self._flush_event.set()

    # ── 主线程：debounce 回调 ────────────────────────────

    def _on_debounce_expired(self) -> None:
        if self._closed:
            return
        self._debounce_after_id = None
        if self._state in (DIRTY, SAVE_FAILED):
            self._start_save()

    def _on_max_delay_expired(self) -> None:
        if self._closed:
            return
        self._max_delay_after_id = None
        # 最大延迟到期：无论 debounce 是否完成，都启动保存
        if self._state in (DIRTY, SAVE_FAILED):
            self._cancel_debounce()
            self._start_save()

    def _cancel_debounce(self) -> None:
        # PERF §8 D-1 修正：必须实际调用 after_cancel 取消已调度回调，
        # 否则旧回调仍会在 Tk 队列中触发（即使状态检查会跳过，也会造成
        # 无谓的调度与潜在的状态紊乱）。
        if self._cancel is not None:
            if self._debounce_after_id is not None:
                try:
                    self._cancel(self._debounce_after_id)
                except Exception as exc:
                    logger.warning("取消 debounce after_id 失败: %s", exc)
            if self._max_delay_after_id is not None:
                try:
                    self._cancel(self._max_delay_after_id)
                except Exception as exc:
                    logger.warning("取消 max_delay after_id 失败: %s", exc)
        self._debounce_after_id = None
        self._max_delay_after_id = None

    # ── 主线程：启动保存 ─────────────────────────────────

    def _start_save(self, begin_polling: bool = True) -> None:
        """在主线程捕获快照，启动后台保存线程。

        :param begin_polling: 是否启动 Tk 调度的结果轮询。
            - ``True``（默认）：常规 mark_dirty / debounce 路径，由 Tk 主循环
              驱动 ``_poll_result``。
            - ``False``：``flush`` 路径，主线程被阻塞无法驱动 Tk 调度，由
              ``flush`` 内联调用 ``_drain_result_inline`` 接管结果处理。
        """
        if self._closed:
            return
        if self._state == SAVING:
            # 单飞：已有保存进行中，新编辑只增加 version
            return

        # 获取目标路径和映射目录
        # 这些由调用方通过 callable 提供，这里通过 file_handler 获取
        # 实际路径由 MainWindow 在 mark_dirty 前确保 file_importer.current_target_path 有效
        target_path = self._target_path
        mapping_dir = self._mapping_dir
        if target_path is None:
            return

        # 在主线程捕获不可变快照
        generation, target_lines = self._document.snapshot_targets()
        try:
            expected_output = (
                self.output_guard(target_path, mapping_dir) if self.output_guard else None
            )
        except (OSError, ValueError, RuntimeError) as exc:
            self._handle_result(SaveResult(generation, False, 0.0, 0, error_message=str(exc)))
            return
        row_payload: tuple[RowSnapshot, ...] = ()
        usage_payload: tuple[UsagePayload, ...] = ()
        batch_payload: tuple[BatchPayload, ...] = ()
        snapshot_nodes: tuple[object, ...] = ()
        usage_job = None
        use_full_metadata = self._full_metadata_pending
        metadata_error = ""
        if self._metadata_hook is not None:
            indices = None if use_full_metadata else self._document.dirty_indices
            row_payload = self._document.metadata_snapshot(indices)
            if self._usage_provider is not None:
                try:
                    frozen = self._usage_provider()
                    if callable(frozen):
                        usage_job = frozen
                    else:
                        usage_payload, batch_payload, snapshot_nodes = frozen
                except Exception as exc:  # noqa: BLE001 - 消费快照失败不阻断正文
                    logger.warning("冻结消费增量失败: %s", exc)
                    metadata_error = f"消费快照失败，术语元数据未保存：{exc}"
        context = getattr(self._metadata_hook, "context", None)
        recovery_directory = (
            context.directory
            if isinstance(context, BookContext) and context.kind == "clipboard"
            else None
        )
        snapshot = SaveSnapshot(
            generation=generation,
            target_path=target_path,
            mapping_dir=mapping_dir,
            target_lines=target_lines,
            save_token=uuid.uuid4().hex,
            row_payload=row_payload,
            usage_job=usage_job,
            usage_payload=usage_payload,
            batch_payload=batch_payload,
            snapshot_nodes=snapshot_nodes,
            metadata_error=metadata_error,
            recovery_directory=recovery_directory,
            expected_output=expected_output,
            receipt_job=self.receipt_provider(generation)
            if self._metadata_hook is not None and self.receipt_provider is not None
            else None,
            source_lines=tuple(self._document.source_lines())
            if recovery_directory is not None
            else (),
        )
        if use_full_metadata:
            self._full_metadata_pending = False
            self._full_metadata_in_flight = True

        self._state = SAVING
        self._save_generation = generation
        self._flush_event.clear()

        # 启动后台线程
        self._save_thread = threading.Thread(
            target=self._save_worker, args=(snapshot,), daemon=True
        )
        self._save_thread.start()

        # 开始轮询结果队列（flush 路径由其自身内联轮询，无需 Tk 调度）
        if begin_polling:
            self._poll_result()

    def set_save_paths(self, target_path: Path | str, mapping_dir: Path | str | None) -> None:
        """设置保存路径（MainWindow 在导入文件后调用）。"""
        self._target_path = Path(target_path)
        self._mapping_dir = Path(mapping_dir) if mapping_dir is not None else None

    def set_metadata_hook(self, hook: object | None) -> None:
        """注入单书保存协调器（``prepare`` / ``commit``）。"""
        self._metadata_hook = hook

    def set_usage_provider(self, provider: object | None) -> None:
        """注入同代消费快照提供者；返回 ``(usage, batch, nodes)``。"""
        self._usage_provider = provider  # type: ignore[assignment]

    def mark_full_metadata_pending(self) -> None:
        """首次导入/外部变更：下一次保存写入全部行的逐行元数据。"""
        self._full_metadata_pending = True

    # ── 主线程：轮询结果 ─────────────────────────────────

    def _poll_result(self) -> None:
        """在主线程轮询结果队列。"""
        if self._closed:
            return
        try:
            result = self._result_queue.get_nowait()
        except Empty:
            # 队列为空，继续轮询
            self._poll_after_id = self._schedule(50, self._poll_result)
            return

        self._handle_result(result)

    def _handle_result(self, result: SaveResult) -> None:
        """在主线程处理保存结果。"""
        self._poll_after_id = None
        self._flush_event.set()

        # P0-1：discard_pending 等待的保存完成：强制置 CLEAN，不调度新保存
        if self._discard_after_save:
            self._discard_after_save = False
            self._state = CLEAN
            logger.debug(
                "discard_pending：保存完成 (generation=%d)，状态置为 CLEAN",
                result.generation,
            )
            try:
                self._on_result(result)
            except Exception as exc:
                logger.warning("保存结果回调异常: %s", exc)
            return

        current_version = self._document.version

        if not result.succeeded or not result.metadata_succeeded:
            # 保存失败或元数据失败：保留 dirty，状态为 SAVE_FAILED
            self._state = SAVE_FAILED
            logger.error(
                "自动保存失败 (generation=%d): %s%s",
                result.generation,
                result.error_message,
                f"；{result.metadata_error}" if result.metadata_error else "",
            )
        elif result.generation < current_version:
            # 保存期间产生了新版本：状态保持 DIRTY，调度下一次保存
            self._state = DIRTY
            # 调度下一次保存（较短 debounce，因为已有积压）
            self._schedule(100, self._on_debounce_expired)
        else:
            # 保存成功且覆盖最新版本：状态变为 CLEAN
            self._state = CLEAN
            self._full_metadata_in_flight = False
            logger.debug(
                "自动保存成功 (generation=%d, %.0fms, %d bytes)",
                result.generation,
                result.elapsed_seconds * 1000,
                result.bytes_written,
            )

        # 通知主线程
        if (not result.succeeded or not result.metadata_succeeded) and (
            self._full_metadata_in_flight
        ):
            # 全量元数据未落盘：下一次保存必须重新写入全部行。
            self._full_metadata_pending = True
            self._full_metadata_in_flight = False
        try:
            self._on_result(result)
        except Exception as exc:
            logger.warning("保存结果回调异常: %s", exc)

    def _drain_result_inline(self) -> bool:
        """同步等待也处理同一份提交回执，包括消费确认和另存路径发布。"""
        try:
            result = self._result_queue.get_nowait()
        except Empty:
            return False
        if self._poll_after_id is not None and self._cancel is not None:
            self._cancel(self._poll_after_id)
        self._handle_result(result)
        return True

    # ── 后台线程：文件 I/O ───────────────────────────────

    def _save_worker(self, snapshot: SaveSnapshot) -> None:
        scope = getattr(self._metadata_hook, "snapshot_build_scope", None)
        with cast(AbstractContextManager[None], scope()) if callable(scope) else nullcontext():
            self._save_worker_with_snapshots(snapshot)

    def _save_worker_with_snapshots(self, snapshot: SaveSnapshot) -> None:
        """后台保存线程：只做文件 I/O，不调用 Tk API。

        结果通过 ``_result_queue`` 返回主线程。注入元数据 hook 时，顺序为
        清单 pending → 正文 → SQLite 事务 → 清单完成凭证。
        """
        start = time.monotonic()
        succeeded = False
        bytes_written = 0
        error_message: str | None = None
        metadata_error = snapshot.metadata_error
        if snapshot.usage_job is not None:
            try:
                usage, batches, nodes = snapshot.usage_job()
                snapshot = replace(
                    snapshot, usage_payload=usage, batch_payload=batches, snapshot_nodes=nodes
                )
            except Exception as exc:
                metadata_error = f"消费快照失败，术语元数据未保存：{exc}"
        maintenance_error = ""
        forward_release_error = ""
        output_revision = None
        prepared_output_revision = None
        publish_receipts = None

        if snapshot.expected_output is not None:
            try:
                if (
                    read_output_revision(snapshot.target_path, snapshot.mapping_dir)
                    != snapshot.expected_output
                ):
                    raise OSError("输出已被其他程序更新，保留未保存更改，请另存或重新打开。")
            except (OSError, ValueError, RuntimeError) as exc:
                self._result_queue.put(
                    SaveResult(snapshot.generation, False, 0.0, 0, error_message=str(exc))
                )
                return

        if self._metadata_hook is not None:
            try:
                prepared_output_revision = read_output_revision(
                    snapshot.target_path, snapshot.mapping_dir
                )
                prepare_snapshot = getattr(self._metadata_hook, "prepare_snapshot", None)
                prepare = getattr(self._metadata_hook, "prepare", None)
                if callable(prepare_snapshot):
                    prepare_snapshot(
                        snapshot.save_token,
                        target_lines=snapshot.target_lines,
                        row_payload=snapshot.row_payload,
                    )
                elif callable(prepare):
                    prepare(snapshot.save_token)
            except Exception as exc:  # noqa: BLE001
                logger.error("术语元数据准备失败: %s", exc)
                message = f"未写入正文：无法登记术语保存凭证，请修复后重试：{exc}"
                self._result_queue.put(
                    SaveResult(
                        snapshot.generation,
                        False,
                        time.monotonic() - start,
                        0,
                        error_message=message,
                        metadata_succeeded=False,
                        metadata_error=message,
                    )
                )
                return

        try:
            content = "\n".join(snapshot.target_lines)
            self._file_handler.write_file(str(snapshot.target_path), content)
            if snapshot.expected_output is not None:
                output_revision = (
                    *read_output_revision(snapshot.target_path),
                    *snapshot.expected_output[1:],
                )
            if snapshot.recovery_directory is not None:
                from ..infrastructure.atomic_file import write_text_atomic

                write_text_atomic(
                    snapshot.recovery_directory / "clipboard_source.txt",
                    "\n".join(snapshot.source_lines),
                )
                write_text_atomic(snapshot.recovery_directory / "clipboard_target.txt", content)
            bytes_written = len(content.encode("utf-8"))

            # P0-5：EPUB 映射保存——只有主文件和映射都成功才算成功。
            # 映射失败时保持 succeeded=False，状态机将进入 SAVE_FAILED，
            # 用户可看到保存失败提示并重试。
            if snapshot.mapping_dir:
                try:
                    self._epub_processor.save_translations(
                        str(snapshot.mapping_dir),
                        list(snapshot.target_lines),
                    )
                except Exception as exc:
                    logger.error("自动保存EPUB映射失败: %s", exc)
                    error_message = f"EPUB 映射保存失败: {exc}"
                    # P0-5：映射失败不算整体成功，保持 SAVE_FAILED 状态
                    elapsed = time.monotonic() - start
                    result = SaveResult(
                        generation=snapshot.generation,
                        succeeded=False,
                        elapsed_seconds=elapsed,
                        bytes_written=bytes_written,
                        error_message=error_message,
                        metadata_succeeded=False,
                        metadata_error=metadata_error,
                        output_revision=output_revision,
                    )
                    self._result_queue.put(result)
                    return

            succeeded = True
            if self.output_guard is not None:
                output_revision = read_output_revision(snapshot.target_path, snapshot.mapping_dir)
            if self._metadata_hook is not None and not metadata_error:
                try:
                    commit = getattr(self._metadata_hook, "commit", None)
                    if callable(commit):
                        outcome = commit(
                            save_token=snapshot.save_token,
                            generation=snapshot.generation,
                            target_lines=snapshot.target_lines,
                            row_payload=snapshot.row_payload,
                            usage_payload=snapshot.usage_payload,
                            batch_payload=snapshot.batch_payload,
                            snapshot_nodes=snapshot.snapshot_nodes,
                        )
                        if getattr(outcome, "manifest_published", True) is False:
                            raise RuntimeError("保存清单完成凭证未发布")
                        maintenance_error = str(getattr(outcome, "maintenance_error", ""))
                        forward_release_error = str(getattr(outcome, "forward_release_error", ""))
                        if snapshot.receipt_job is not None:
                            publish_receipts = snapshot.receipt_job()
                except Exception as exc:  # noqa: BLE001 - 正文已保存，元数据失败
                    logger.error("正文已保存，术语元数据未保存: %s", exc)
                    metadata_error = f"正文已保存，术语元数据未保存: {exc}"
        except Exception as exc:
            error_message = str(exc)
            logger.error("自动保存失败: %s", exc)
            if self._metadata_hook is not None and not succeeded:
                try:
                    if (
                        prepared_output_revision is not None
                        and read_output_revision(snapshot.target_path, snapshot.mapping_dir)
                        == prepared_output_revision
                    ):
                        cancel = getattr(self._metadata_hook, "cancel_prepared_save", None)
                        if callable(cancel):
                            cancel(snapshot.save_token)
                except Exception as cancel_error:
                    logger.warning("保存准备凭证待重开核验: %s", cancel_error)

        elapsed = time.monotonic() - start
        result = SaveResult(
            generation=snapshot.generation,
            succeeded=succeeded,
            elapsed_seconds=elapsed,
            bytes_written=bytes_written,
            error_message=error_message,
            metadata_succeeded=not metadata_error,
            metadata_error=metadata_error,
            maintenance_error=maintenance_error,
            output_revision=output_revision,
            forward_release_error=forward_release_error,
            publish_receipts=publish_receipts,
        )
        self._result_queue.put(result)
