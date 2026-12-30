"""Serial post-commit terminology bookkeeping, with no access to Tk or live rows."""

from __future__ import annotations

import queue
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace

from ..domain.book_consistency import PendingSyncChange
from ..domain.book_glossary import BookGlossaryDocument
from ..domain.glossary import GlossaryRule
from ..infrastructure.book_runtime_store import BookRuntimeStore
from .book_glossary_store import BookGlossaryStore
from .book_state_mutation import BookStateMutation
from .glossary_activity import book_lock, decode_rules
from .glossary_matching import match_target
from .term_consistency import rule_execution_digest
from .term_run_guard import RelevantRules, repair_attempt_entry
from .translation_document import TranslationRow


@dataclass(frozen=True, slots=True)
class TermCommitBatch:
    run_id: str
    controller_run: str
    language: str
    rows: tuple[TranslationRow, ...]
    mode: str = ""
    rules_json: str = ""
    rule_objects: tuple[GlossaryRule, ...] = ()


def record_term_commit(
    batch: TermCommitBatch,
    store: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    current: tuple[GlossaryRule, ...],
) -> None:
    """Record checks against the committed values, preserving existing group receipts."""
    consumed = batch.rule_objects or (decode_rules(batch.rules_json) if batch.rules_json else None)
    pending: dict[str, PendingSyncChange] = {}
    carry: list[tuple[str, str, str]] = []
    current_index = RelevantRules(current)
    consumed_index = RelevantRules(consumed) if consumed else current_index
    for row in batch.rows:
        applicable = current_index.for_source(row.source)
        if batch.mode == "term_recheck":
            used = (
                applicable
                if consumed_index is current_index
                else consumed_index.for_source(row.source)
            )
            carry.append(repair_attempt_entry(row, batch.language, rule_execution_digest(used)))
        for rule in applicable:
            check = match_target(
                row.target,
                rule.target,
                target_language=batch.language,
                mode=rule.target_match_mode,
                variants=rule.target_variants,
            )
            if not check.confirmed:
                key = f"{rule.key[0]}\x1f{rule.key[1]}"
                pending[key] = PendingSyncChange(
                    rule_key=key,
                    language=batch.language,
                    status="pending",
                    pause_reason="已提交译文需要术语复检",
                )
    if carry and runtime is not None:
        runtime.carry_term_attempts(carry, batch.run_id)

    def transform(book: BookGlossaryDocument) -> BookGlossaryDocument:
        consistency = book.consistency
        for key, change in pending.items():
            if key not in consistency.pending_sync_changes:
                consistency = consistency.merge_pending(change)
        if pending or consumed is None:
            consistency = replace(consistency, requires_full_check=True)
        return replace(book, consistency=consistency)

    BookStateMutation(store, runtime).commit(transform)


class TermCommitWorker:
    """One worker per book; pending includes results not yet acknowledged by the UI."""

    def __init__(self, store: BookGlossaryStore, runtime: BookRuntimeStore) -> None:
        self._store = store
        self._runtime = runtime
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="term-commit")
        self._lock = threading.Lock()
        self._pending: Counter[str] = Counter()
        self._results: queue.SimpleQueue[tuple[TermCommitBatch, Exception | None]] = (
            queue.SimpleQueue()
        )
        self._closed = False
        self._staging = 0

    def submit(
        self, batch: TermCommitBatch, global_rules: tuple[GlossaryRule, ...]
    ) -> Future[None]:
        # Own row copies even when a caller reuses or edits its batch after submission.
        batch = replace(batch, rows=tuple(replace(row) for row in batch.rows))
        with self._lock:
            if self._closed:
                raise RuntimeError("术语提交队列已关闭")
            self._pending[batch.run_id] += 1
            try:
                return self._executor.submit(self._record, batch, global_rules)
            except Exception:
                self._pending[batch.run_id] -= 1
                raise

    def stage_journal(self, job: Callable[[], object]) -> Future[object]:
        """Order journal preparation after earlier batches and before runtime close."""

        def finished(_future: Future[object]) -> None:
            with self._lock:
                self._staging -= 1

        with self._lock:
            if self._closed:
                raise RuntimeError("术语提交队列已关闭")
            future = self._executor.submit(job)
            self._staging += 1
        future.add_done_callback(finished)
        return future

    def _record(self, batch: TermCommitBatch, global_rules: tuple[GlossaryRule, ...]) -> None:
        from ..domain.book_glossary import merge_effective_rules

        error = None
        try:
            # Match and mutate against one book state, including concurrent UI edits.
            with book_lock(self._store.path):
                book = self._store.load()
                if book is None:
                    raise RuntimeError("本书术语状态不可用")
                rules = merge_effective_rules(global_rules, book.confirmed_rules(), batch.language)
                record_term_commit(batch, self._store, self._runtime, rules)
        except Exception as exc:
            error = exc
        self._results.put((batch, error))

    def has_pending(self, run_id: str | None = None) -> bool:
        with self._lock:
            return (
                self._pending[run_id] > 0
                if run_id
                else bool(self._staging or any(self._pending.values()))
            )

    def drain(self) -> list[tuple[TermCommitBatch, Exception | None]]:
        results: list[tuple[TermCommitBatch, Exception | None]] = []
        while True:
            try:
                result = self._results.get_nowait()
            except queue.Empty:
                return results
            with self._lock:
                self._pending[result[0].run_id] -= 1
                if not self._pending[result[0].run_id]:
                    del self._pending[result[0].run_id]
            results.append(result)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=True)
