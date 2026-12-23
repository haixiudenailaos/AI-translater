#!/usr/bin/env python3
"""消费索引门面与“本代消费”缓冲（总体方案 §8.2）。

* 生产读取走 :meth:`GlossaryUsageStore.iter_usage` / ``resolve_snapshot``，
  不再返回“每行携带完整规则 JSON”的旧 ``load`` 形状；
* 翻译提交只把**批次描述符**放进内存缓冲，由下一次同代保存一次性写入
  ``row_rule_usage`` / ``row_rule_hits`` / ``translation_batches`` / 快照节点；
* 快照节点按内容摘要复用，变化时优先构造 delta，避免每个派发写完整负载。
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from ..domain.glossary import GlossaryRule, normalize_target_language
from ..infrastructure.book_runtime_store import (
    BookRuntimeStore,
    RuntimeStoreError,
    UsageRecord,
)
from ..infrastructure.term_snapshot_codec import (
    CanonicalRuleEncoder,
    SnapshotDecodeError,
    SnapshotNode,
    build_snapshot_node,
    restore_fragments,
)

UsagePayload = (
    tuple[str, str, str, str, int, tuple[str, ...]]
    | tuple[str, str, str, str, int, tuple[str, ...], str, str, int, int]
)
BatchPayload = (
    tuple[str, str, int, int, str, str, str, str]
    | tuple[str, str, int, int, str, str, str, str, int, bool]
)


class GlossaryUsageStore:
    """只读门面：分页消费引用 + 有界快照重建。"""

    def __init__(self, runtime: BookRuntimeStore) -> None:
        self._runtime = runtime

    def iter_usage(
        self, language: str | None = None, *, page_size: int = 512
    ) -> Iterator[UsageRecord]:
        return self._runtime.iter_usage(language, page_size=page_size)

    def resolve_snapshot(self, digest: str) -> tuple[GlossaryRule, ...]:
        return self._runtime.resolve_snapshot(digest)

    def get_batch(self, batch_id: str):
        return self._runtime.get_batch(batch_id)


@dataclass(frozen=True, slots=True)
class PendingUsage:
    """一次真实提交的消费描述符；不携带完整规则负载。"""

    sequence: int
    row_index: int
    row_id: str
    language: str
    batch_id: str
    rules_json: str
    rules_digest: str
    hits: tuple[str, ...]
    run_id: str = ""
    dispatch_seq: int = 0
    dispatch_revision: int = 0
    protocol_id: str = ""
    execution_digest: str = ""
    rule_objects: tuple[GlossaryRule, ...] = ()
    source_sha: str = ""
    target_sha: str = ""
    metadata_revision: int = -1
    edit_revision: int = -1
    book_revision: int = -1
    normal_translation: bool = False


class PendingUsageBuffer:
    """线程安全的“待同代保存”消费增量。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[tuple[int, str], PendingUsage] = {}
        self._sequence = 0

    def submit(
        self,
        rows: Sequence[Mapping[str, object]],
        *,
        row_ids: Mapping[int, str],
        run_id: str = "",
        dispatch_seq: int = 0,
        dispatch_revision: int = 0,
        protocol_id: str = "",
        execution_digest: str = "",
        book_revision: int = -1,
        normal_translation: bool = False,
    ) -> int:
        with self._lock:
            for row in rows:
                index = row.get("index")
                if isinstance(index, bool) or not isinstance(index, int):
                    continue
                row_id = row_ids.get(index)
                if not row_id:
                    continue
                language = normalize_target_language(str(row.get("language", "")))
                batch_id = str(row.get("batch_id", ""))
                self._sequence += 1
                item = PendingUsage(
                    sequence=self._sequence,
                    row_index=index,
                    row_id=row_id,
                    language=language,
                    batch_id=batch_id,
                    rules_json=str(row.get("rules", "")),
                    rule_objects=tuple(
                        r
                        for r in cast(Sequence[object], row.get("rule_objects", ()))
                        if isinstance(r, GlossaryRule)
                    ),
                    rules_digest=str(row.get("rules_digest", "")),
                    hits=tuple(str(key) for key in row.get("hits", ())),  # type: ignore[arg-type]
                    run_id=run_id,
                    dispatch_seq=dispatch_seq,
                    dispatch_revision=dispatch_revision,
                    protocol_id=protocol_id,
                    execution_digest=execution_digest,
                    book_revision=book_revision,
                    normal_translation=normal_translation,
                    source_sha=str(row.get("source_sha", "")),
                    target_sha=str(row.get("target_sha", "")),
                    metadata_revision=int(cast(int, row.get("metadata_revision", -1))),
                    edit_revision=int(cast(int, row.get("edit_revision", -1))),
                )
                self._items[(index, language)] = item
            return self._sequence

    def peek(self) -> tuple[int, tuple[PendingUsage, ...]]:
        with self._lock:
            return self._sequence, tuple(self._items.values())

    def acknowledge(self, sequence: int) -> None:
        """保存成功后才移除已落盘增量；失败时保留以便重试。"""
        with self._lock:
            self._items = {
                key: item for key, item in self._items.items() if item.sequence > sequence
            }

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._sequence = 0


class UsageSnapshotBuilder:
    """把规则 JSON 转成 full/delta 节点并复用内容摘要。"""

    def __init__(self, runtime: BookRuntimeStore | None = None) -> None:
        self._runtime = runtime
        self._gc_revision = runtime.snapshot_gc_revision if runtime is not None else 0
        self._encoder = CanonicalRuleEncoder()
        self._cached: OrderedDict[str, tuple[str, SnapshotNode | None]] = OrderedDict()
        self._cache_bytes = 0
        self._structured_cache: OrderedDict[str, tuple[str, SnapshotNode]] = OrderedDict()
        self._structured_bytes = 0
        self._last_rules: tuple[GlossaryRule, ...] = ()
        self._have_structured = False
        self._head: SnapshotNode | None = None
        self._head_fragments: Mapping[tuple[str, str], bytes] | None = None
        self._head_full_size: int | None = None
        if runtime is not None:
            head_digest = runtime.latest_committed_digest()
            if head_digest:
                try:
                    node = runtime.resolve_node(head_digest)
                    if node is not None:
                        fragments, _ = restore_fragments(head_digest, runtime)
                        self._encoder.load_fragments(fragments)
                        self._head = node
                        self._head_fragments = fragments
                        self._head_full_size = runtime.full_compressed_size_for(head_digest)
                except (SnapshotDecodeError, RuntimeStoreError):
                    self._head = None
                    self._head_fragments = None

    def reset_after_failure(self) -> None:
        """Discard uncommitted ancestry before retry; never create a digest cycle."""
        runtime = self._runtime
        self.__init__(runtime)

    def _stored_node(self, digest: str) -> SnapshotNode | None:
        if self._head is not None and self._head.digest == digest:
            return self._head
        cached = self._structured_cache.get(digest)
        if cached is not None:
            return cached[1]
        for cached_digest, node in self._cached.values():
            if cached_digest == digest and node is not None:
                return node
        if self._runtime is None:
            return None
        node = self._runtime.resolve_node(digest)
        if node is not None:
            self._runtime.resolve_snapshot(digest)
        return node

    def _trim_caches(self) -> None:
        while self._cache_bytes + self._structured_bytes > 8 * 1024 * 1024:
            if self._structured_cache and (
                self._structured_bytes >= self._cache_bytes or not self._cached
            ):
                _, (_, node) = self._structured_cache.popitem(last=False)
                self._structured_bytes -= len(node.payload)
            elif self._cached:
                _, (_, node) = self._cached.popitem(last=False)
                self._cache_bytes -= len(node.payload) if node else 0
            else:
                break

    def _refresh_after_gc(self) -> None:
        runtime = self._runtime
        if runtime is None or self._gc_revision == runtime.snapshot_gc_revision:
            return
        self._gc_revision = runtime.snapshot_gc_revision
        self._cached.clear()
        self._structured_cache.clear()
        self._cache_bytes = self._structured_bytes = 0
        # A persisted head pins its base closure. A collected or uncommitted
        # head can depend on reclaimed nodes; rebuild it as full from the rules.
        if self._head is not None and runtime.resolve_node(self._head.digest) is None:
            self._head = None
            self._head_fragments = None
            self._head_full_size = None
            self._have_structured = False

    def node_for_rules(self, rules: Sequence[GlossaryRule]) -> tuple[str, SnapshotNode]:
        self._refresh_after_gc()
        immutable = tuple(rules)
        if self._have_structured and self._head is not None and self._last_rules == immutable:
            return self._head.digest, self._head
        if self._last_rules and len(immutable) == len(self._last_rules):
            pairs = [
                (old, new)
                for old, new in zip(self._last_rules, immutable, strict=True)
                if old is not new and old != new
            ]
            changed = [new for _, new in pairs]
            if all(old.key == new.key for old, new in pairs):
                encoded = self._encoder.update_rules(changed)
            else:
                encoded = self._encoder.encode(immutable)
        else:
            encoded = self._encoder.encode(immutable)
        cached = self._structured_cache.get(encoded.digest)
        stored = self._stored_node(encoded.digest)
        node = (
            stored
            if stored is not None
            else build_snapshot_node(
                encoded,
                previous=self._head,
                previous_fragments=self._head_fragments,
                previous_full_size=self._head_full_size,
            )
        )
        self._head = node
        self._head_fragments = encoded.fragments
        self._last_rules = immutable
        self._have_structured = True
        if node.is_full:
            self._head_full_size = node.payload_size
        if cached is None:
            self._structured_cache[encoded.digest] = (encoded.digest, node)
            self._structured_bytes += len(node.payload)
        self._structured_cache.move_to_end(encoded.digest)
        while len(self._structured_cache) > 8 or self._structured_bytes > 8 * 1024 * 1024:
            _, (_, evicted) = self._structured_cache.popitem(last=False)
            self._structured_bytes -= len(evicted.payload)
        self._trim_caches()
        return encoded.digest, node

    def node_for(self, rules_json: str) -> tuple[str, SnapshotNode | None]:
        """返回 ``(rules_digest, node)``；相同规则复用已有摘要。"""
        self._refresh_after_gc()
        self._last_rules = ()
        self._have_structured = False
        cache_key = hashlib.sha256(rules_json.encode("utf-8")).hexdigest()
        cached = self._cached.get(cache_key)
        if cached is not None:
            self._cached.move_to_end(cache_key)
            # JSON 缓存命中也恢复编码器头，后续结构化增量仍基于同一快照。
            if cached[1] is not None and self._head != cached[1]:
                self._have_structured = False
            return cached
        try:
            encoded = self._encoder.encode_json(rules_json)
        except ValueError:
            return "", None
        stored = self._stored_node(encoded.digest)
        node = stored or build_snapshot_node(
            encoded,
            previous=self._head,
            previous_fragments=self._head_fragments,
            previous_full_size=self._head_full_size,
        )
        self._head = node
        self._head_fragments = encoded.fragments
        if node.is_full:
            self._head_full_size = node.payload_size
        self._cached[cache_key] = (encoded.digest, node)
        self._cache_bytes += len(node.payload)
        while len(self._cached) > 8 or self._cache_bytes > 8 * 1024 * 1024:
            _, (_, evicted) = self._cached.popitem(last=False)
            self._cache_bytes -= len(evicted.payload) if evicted else 0
        self._trim_caches()
        return encoded.digest, node


def usage_payload(
    pending: Sequence[PendingUsage],
) -> tuple[
    tuple[UsagePayload, ...],
    tuple[BatchPayload, ...],
]:
    """拆分为 ``(usage_rows, batch_rows)`` 供保存协调器使用。"""
    usage: list[UsagePayload] = []
    batches: dict[str, BatchPayload] = {}
    for item in pending:
        from ..domain.book_consistency import MAX_ROW_ALIAS_REFERENCES

        if len(item.hits) > MAX_ROW_ALIAS_REFERENCES:
            raise ValueError(
                f"单行相关别名超过{MAX_ROW_ALIAS_REFERENCES}项，拒绝不完整消费记录"
            )
        usage.append(
            (
                item.row_id,
                item.language,
                item.batch_id,
                item.rules_digest,
                item.dispatch_revision,
                item.hits,
                item.source_sha,
                item.target_sha,
                item.metadata_revision,
                item.edit_revision,
            )
        )
        if item.batch_id:
            batch = (
                item.batch_id,
                item.run_id,
                item.dispatch_seq,
                item.dispatch_revision,
                item.rules_digest,
                item.language,
                item.protocol_id,
                item.execution_digest,
                item.book_revision,
                item.normal_translation,
            )
            if item.batch_id in batches and batches[item.batch_id] != batch:
                raise RuntimeStoreError(f"批次 {item.batch_id} 的派发身份冲突，拒绝保存消费")
            batches[item.batch_id] = batch
    return tuple(usage), tuple(batches.values())


__all__ = [
    "GlossaryUsageStore",
    "PendingUsage",
    "PendingUsageBuffer",
    "UsageSnapshotBuilder",
    "usage_payload",
]
