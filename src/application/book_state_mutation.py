#!/usr/bin/env python3
"""统一规则/状态提交用例（总体方案 §4.3.1、§7.1）。

所有本书规则与模式变更都走这里：

1. 短锁读取最新文档、检查 ``state_revision`` 与预期旧值；
2. 需要时先在 SQLite 登记不可变规则快照并写准备 token；
3. 在书籍写锁内 CAS 原子发布 **同一个** ``book_glossary.json``
   （规则 + pending + 观察引用 + 操作 ID）；
4. 操作发布或放弃后释放本操作准备 token；已发布引用继续保护块。

SQLite 失败时 JSON 不变；JSON 发布前失败保留旧规则并释放准备引用。
JSON 已发布但凭证未完成时返回已提交、凭证待补发。规则 JSON 是权威提交点，
SQLite 永远不是第二份可编辑规则。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import TypeAlias

from ..domain.book_consistency import (
    ConsistencyState,
    OpenRun,
    PendingSyncChange,
    sync_pause_reason,
)
from ..domain.book_glossary import (
    BOOK_GLOSSARY_SCHEMA_VERSION,
    RULE_STATUS_CONFIRMED,
    BookAliasRule,
    BookEntity,
    BookGlossaryDocument,
)
from ..domain.glossary import TargetMatchMode, normalize_target_language
from ..infrastructure.book_runtime_store import BookRuntimeStore, RuntimeStoreError
from ..infrastructure.term_snapshot_codec import (
    CanonicalRuleEncoder,
    EncodedRuleSet,
    SnapshotDecodeError,
    build_snapshot_node,
    restore_fragments,
)
from .book_glossary_store import (
    BookGlossaryCorruptError,
    BookGlossaryPublicationPending,
    BookGlossaryStore,
)

logger = logging.getLogger(__name__)

ORIGIN_LEGACY = "legacy"
ORIGIN_AI_SUGGESTION = "ai_suggestion"
ORIGIN_USER_CONFIRMED = "user_confirmed"
ORIGIN_USER_EDIT = "user_edit"
ORIGIN_CANDIDATE_ADOPTION = "candidate_adoption"

DocumentTransform: TypeAlias = Callable[[BookGlossaryDocument], BookGlossaryDocument]


class BookStateConflict(RuntimeError):
    """修订代/预期旧值冲突，或文档不可写。"""

    def __init__(self, message: str, *, current_revision: int | None = None) -> None:
        self.current_revision = current_revision
        super().__init__(message)


class BookStateCommitError(RuntimeError):
    """JSON 未发布；prepared_token 标识已放弃操作，供诊断追踪。"""

    def __init__(self, message: str, *, prepared_token: str = "") -> None:
        self.prepared_token = prepared_token
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class BookMutationResult:
    document: BookGlossaryDocument
    operation_id: str
    snapshot_digest: str = ""
    prepared_token: str = ""
    changed: bool = True
    execution_changed: bool = False
    publication_pending: str = ""


def encode_document_rules(document: BookGlossaryDocument) -> EncodedRuleSet:
    """本书确认规则的规范编码（消费记录的 ``rules_digest`` 来源）。"""
    encoder = CanonicalRuleEncoder()
    return encoder.encode(document.confirmed_rules())


def _rule_value_digest(target: str, variants: Sequence[str]) -> str:
    payload = "\x1f".join((target, *sorted(variants)))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def merge_alias_replacement(
    previous: BookAliasRule | None, replacement: BookAliasRule
) -> BookAliasRule:
    """Preserve provenance while recording replaced spellings and the new value digest."""
    retired = set(replacement.retired_targets)
    if previous is not None:
        retired.update(previous.retired_targets)
        retired.update(set(previous.target_variants) - set(replacement.target_variants))
        if previous.target != replacement.target:
            retired.add(previous.target)
    retired.difference_update((replacement.target, *replacement.target_variants))
    return replace(
        replacement,
        candidate_id=replacement.candidate_id or (previous.candidate_id if previous else ""),
        operation_id=replacement.operation_id or (previous.operation_id if previous else ""),
        retired_targets=tuple(sorted(retired)),
        value_digest=_rule_value_digest(replacement.target, replacement.target_variants),
    )


def find_alias_rule(
    entities: Sequence[BookEntity], source: str, language: str
) -> tuple[BookEntity, BookAliasRule] | None:
    key = (source, normalize_target_language(language))
    for entity in entities:
        for rule in entity.rules:
            if rule.key == key:
                return entity, rule
    return None


def _new_entity_for(source: str, language: str) -> BookEntity:
    digest = hashlib.sha256(f"{source}\x00{language}".encode()).hexdigest()[:16]
    return BookEntity(
        id=f"ent-{digest}",
        category="term",
        label=source,
        source_language="",
        execution_revision=1,
    )


def upsert_alias_rule(
    entities: Sequence[BookEntity],
    *,
    source: str,
    target: str,
    language: str,
    origin: str,
    match_mode: TargetMatchMode | None = None,
    variants: Sequence[str] | None = None,
    candidate_id: str = "",
    operation_id: str = "",
    retire_replaced: bool = True,
    status: str = RULE_STATUS_CONFIRMED,
    retired_targets: Sequence[str] = (),
) -> tuple[BookEntity, ...]:
    """新增/替换一条本书别名规则，保留同实体其他别名（§4.2）。

    * 主译法替换时，旧主译法和本次明确被替换的旧变体不再自动保留为允许译法；
    * 其他别名、批准变体、备注与一致性状态不受影响；
    * 只有实体执行版本提升，文档修订由 ``with_entities`` 负责。
    """
    normalized = normalize_target_language(language)
    new_variants = tuple(dict.fromkeys(str(item) for item in (variants or ())))
    located = find_alias_rule(entities, source, normalized)
    if located is not None:
        entity, rule = located
        retired = set(rule.retired_targets) | set(retired_targets)
        effective_variants = new_variants if variants is not None else rule.target_variants
        if retire_replaced and rule.target != target:
            retired.add(rule.target)
            effective_variants = tuple(
                item for item in effective_variants if item and item != rule.target
            )
        updated_rule = replace(
            rule,
            target=target,
            target_match_mode=match_mode or rule.target_match_mode,
            target_variants=tuple(item for item in effective_variants if item != target),
            status=status,
            origin=origin,
            candidate_id=candidate_id or rule.candidate_id,
            operation_id=operation_id or rule.operation_id,
            value_digest=_rule_value_digest(target, effective_variants),
            retired_targets=tuple(sorted(item for item in retired if item)),
        )
        updated_entity = replace(
            entity,
            rules=tuple(
                updated_rule if item.key == updated_rule.key else item for item in entity.rules
            ),
            execution_revision=entity.execution_revision + 1,
        )
        return tuple(updated_entity if item.id == entity.id else item for item in entities)
    new_rule = BookAliasRule(
        source=source,
        target=target,
        target_language=normalized,
        target_match_mode=match_mode or TargetMatchMode.AUTO,
        target_variants=tuple(item for item in new_variants if item != target),
        status=status,
        origin=origin,
        candidate_id=candidate_id,
        operation_id=operation_id,
        value_digest=_rule_value_digest(target, new_variants),
        retired_targets=tuple(sorted(set(retired_targets) - {target, *new_variants})),
    )
    result: list[BookEntity] = []
    attached = False
    for entity in entities:
        if (
            not attached
            and entity.label.strip()
            and (
                entity.label.strip() == source
                or any(rule.source == source for rule in entity.rules)
            )
        ):
            result.append(
                replace(
                    entity,
                    rules=(*entity.rules, new_rule),
                    execution_revision=entity.execution_revision + 1,
                )
            )
            attached = True
            continue
        result.append(entity)
    if not attached:
        result.append(replace(_new_entity_for(source, normalized), rules=(new_rule,)))
    return tuple(result)


def remove_alias_rule(
    entities: Sequence[BookEntity], *, source: str, language: str
) -> tuple[BookEntity, ...]:
    key = (source, normalize_target_language(language))
    result: list[BookEntity] = []
    for entity in entities:
        remaining = tuple(rule for rule in entity.rules if rule.key != key)
        if len(remaining) == len(entity.rules):
            result.append(entity)
        elif remaining:
            result.append(
                replace(
                    entity,
                    rules=remaining,
                    execution_revision=entity.execution_revision + 1,
                )
            )
        # 实体最后一个别名被删除时同时移除实体，避免空实体留在词表。
    return tuple(result)


def set_rule_status(
    entities: Sequence[BookEntity], *, source: str, language: str, status: str
) -> tuple[BookEntity, ...]:
    key = (source, normalize_target_language(language))
    result: list[BookEntity] = []
    for entity in entities:
        changed = False
        rules: list[BookAliasRule] = []
        for rule in entity.rules:
            if rule.key == key and rule.status != status:
                rules.append(replace(rule, status=status))
                changed = True
            else:
                rules.append(rule)
        result.append(
            replace(
                entity,
                rules=tuple(rules),
                execution_revision=entity.execution_revision + (1 if changed else 0),
            )
            if changed
            else entity
        )
    return tuple(result)


class BookStateMutation:
    """单书 mutation coordinator：串行、CAS、先 SQLite 后 JSON。"""

    def __init__(
        self,
        store: BookGlossaryStore,
        runtime: BookRuntimeStore | None = None,
    ) -> None:
        self._store = store
        self._runtime = runtime

    def commit(
        self,
        transform: DocumentTransform,
        *,
        expected_revision: int | None = None,
        operation_id: str = "",
        previous_snapshot_digest: str = "",
        snapshot_ref_field: str = "",
        require_runtime: bool = False,
        complete_pending_language: str | None = None,
    ) -> BookMutationResult:
        """Release this operation's preparations on success and on abandonment."""
        from .term_pending_overflow import PendingRecoveryError

        try:
            with self._runtime.preparation_scope() if self._runtime is not None else nullcontext():
                return self._commit(
                    transform,
                    expected_revision=expected_revision,
                    operation_id=operation_id,
                    previous_snapshot_digest=previous_snapshot_digest,
                    snapshot_ref_field=snapshot_ref_field,
                    require_runtime=require_runtime,
                    complete_pending_language=complete_pending_language,
                )
        except PendingRecoveryError as exc:
            if self._runtime is not None:
                self._runtime.enhancement_error = str(exc)
            raise BookStateConflict(str(exc)) from exc

    def _commit(
        self,
        transform: DocumentTransform,
        *,
        expected_revision: int | None = None,
        operation_id: str = "",
        previous_snapshot_digest: str = "",
        snapshot_ref_field: str = "",
        require_runtime: bool = False,
        complete_pending_language: str | None = None,
    ) -> BookMutationResult:
        from .glossary_activity import book_lock

        op_id = operation_id or uuid.uuid4().hex
        with book_lock(self._store.path):
            current = self._store.load()
            if current is None:
                if self._store.unsupported_error:
                    raise BookStateConflict("本书术语表由更新版本创建，只能只读；不能提交变更。")
                if self._store.corrupt_error:
                    raise BookStateConflict(
                        f"本书术语表损坏，已阻止保存：{self._store.corrupt_error}"
                    )
                raise BookStateConflict(
                    "本书术语表尚未初始化，不能提交状态；请先通过导入链登记书籍。"
                )
            if expected_revision is not None and current.revision != expected_revision:
                raise BookStateConflict(
                    "本书状态已被其他操作更新，请刷新后重试。",
                    current_revision=current.revision,
                )
        from .term_pending_overflow import read_pending

        # A missing spill is missing authoritative work, even for an otherwise
        # unrelated or apparently no-op mutation.
        read_pending(
            self._store.path.parent / "sync_history", current.consistency.pending_overflow_ref
        )
        transformed = transform(current)
        # State-only commits (including repair receipts) share the immutable
        # entity tuple. They cannot have changed any rule or its write token.
        if transformed.entities is not current.entities:
            # A binding's provenance is not a write version. Stamp actual rule writes
            # centrally, including inverse operations; unrelated bindings keep theirs.
            previous_rules = {
                rule.key: rule for entity in current.entities for rule in entity.rules
            }
            entities: list[BookEntity] = []
            for entity in transformed.entities:
                rules: list[BookAliasRule] = []
                for rule in entity.rules:
                    previous = previous_rules.get(rule.key)
                    unchanged = previous is not None and replace(rule, write_id="") == replace(
                        previous, write_id=""
                    )
                    rules.append(
                        replace(
                            rule,
                            write_id=previous.write_id
                            if unchanged and previous
                            else uuid.uuid4().hex,
                        )
                    )
                entities.append(replace(entity, rules=tuple(rules)))
            transformed = replace(transformed, entities=tuple(entities))
        transformed = replace(transformed, consistency=transformed.consistency.compact_open_runs())
        if complete_pending_language is None and (
            transformed == current or transformed.to_dict() == current.to_dict()
        ):
            return BookMutationResult(document=current, operation_id=op_id, changed=False)
        execution_changed = (
            transformed.entities is not current.entities
            and transformed.execution_digest() != current.execution_digest()
        )
        consistency = transformed.consistency
        if self._runtime is not None:
            before = current.consistency
            cleanup = (
                transformed.entities == current.entities
                and not (consistency.enabled and not before.enabled)
                and not (
                    consistency.allow_manual_term_patches and not before.allow_manual_term_patches
                )
                and all(
                    getattr(consistency, field) == getattr(before, field)
                    for field in (
                        "last_observed_effective_rules_ref",
                        "last_observed_global_digest",
                        "forward_only_policies_ref",
                        "row_term_exceptions_ref",
                        "review_index_ref",
                    )
                )
                and all(
                    all(old.get(key) == value for key, value in new.items())
                    for old, new in (
                        (before.pending_sync_changes, consistency.pending_sync_changes),
                        (before.open_runs, consistency.open_runs),
                        (
                            before.unacknowledged_candidate_adoptions,
                            consistency.unacknowledged_candidate_adoptions,
                        ),
                    )
                )
            )
            if not cleanup:
                self._runtime.ensure_enhancement_writable(16384)
        from .term_pending_overflow import encode_pending, publish_pending, read_pending

        history_dir = self._store.path.parent / "sync_history"
        spill_raw = ""
        ref = consistency.pending_overflow_ref
        if (
            consistency.pending_capacity_exceeded()
            or complete_pending_language is not None
            or (
                ref and consistency.pending_sync_changes != current.consistency.pending_sync_changes
            )
        ):
            overflow = read_pending(history_dir, ref)
            incoming = dict(consistency.pending_sync_changes)
            if complete_pending_language is not None:
                overflow = {
                    k: v for k, v in overflow.items() if v.language != complete_pending_language
                }
                incoming = {
                    k: v for k, v in incoming.items() if v.language != complete_pending_language
                }
            from ..domain.book_consistency import MAX_PENDING_SYNC_BYTES, MAX_PENDING_SYNC_CHANGES

            retained: dict[str, PendingSyncChange] = {}
            byte_count = 0
            # Keep surviving inline keys first; spilling never resurrects completed work.
            order = dict.fromkeys((*current.consistency.pending_sync_changes, *incoming))
            for key in order:
                if key not in incoming:
                    continue
                change = incoming[key]
                old_spill = overflow.pop(key, None)
                if old_spill is not None and old_spill != change:
                    change = (
                        replace(consistency, pending_sync_changes={key: old_spill})
                        .merge_pending(change)
                        .pending_sync_changes[key]
                    )
                size = change.size_bytes
                if (
                    len(retained) < MAX_PENDING_SYNC_CHANGES
                    and byte_count + size <= MAX_PENDING_SYNC_BYTES
                ):
                    retained[key] = change
                    byte_count += size
                else:
                    overflow[key] = change
            ref, spill_raw = encode_pending(overflow)
            consistency = replace(
                consistency, pending_sync_changes=retained, pending_overflow_ref=ref
            )
            if ref:
                consistency = replace(
                    consistency,
                    requires_full_check=True,
                    pause_reason=sync_pause_reason(
                        consistency.pause_reason,
                        "同步待办达到容量上限，已保留历史并合并为全量检查。",
                    ),
                )
        if consistency.adoption_capacity_exceeded():
            raise BookStateConflict("未确认候选采用回执达到容量上限，请先恢复候选状态后再采用。")
        snapshot_digest = ""
        prepared_token = ""
        if execution_changed:
            if self._runtime is None:
                if require_runtime:
                    raise BookStateConflict("缺少运行数据库，不能发布规则快照。")
            else:
                snapshot_digest, prepared_token = self._prepare_snapshot(
                    current, transformed, previous_snapshot_digest, op_id
                )
                if snapshot_ref_field:
                    consistency = replace(consistency, **{snapshot_ref_field: snapshot_digest})
        final_consistency = replace(
            consistency,
            state_revision=current.consistency.state_revision + 1,
            execution_revision=current.consistency.execution_revision
            + (1 if execution_changed else 0),
        )
        final_document = replace(
            transformed,
            schema_version=BOOK_GLOSSARY_SCHEMA_VERSION,
            revision=current.revision + 1,
            consistency=final_consistency,
            # 副本/升级提示是诊断事实：状态提交不得清除，transform 显式给出时以其为准。
            migration_warnings=transformed.migration_warnings or current.migration_warnings,
        )
        import json

        from ..domain.book_consistency import MAX_CONSISTENCY_BYTES

        compact = final_consistency.to_dict()
        for field in ("pending_sync_changes", "unacknowledged_candidate_adoptions"):
            compact.pop(field, None)  # Independently bounded by their 4 MiB budgets.
        if len(json.dumps(compact, ensure_ascii=False).encode("utf-8")) > MAX_CONSISTENCY_BYTES:
            raise BookStateConflict("一致性清单超过512KiB，请先完成或恢复未完成运行")
        publication_pending = ""
        with self._store.publication_lock():
            latest = self._store.load()
            if latest is None or (latest is not current and latest.to_dict() != current.to_dict()):
                raise BookStateConflict(
                    "本书状态在准备期间已更新，请刷新后重试。",
                    current_revision=latest.revision if latest else None,
                )
            try:
                if ref and spill_raw:
                    publish_pending(history_dir, ref, spill_raw)
                self._store.save(final_document)
            except BookGlossaryPublicationPending as exc:
                publication_pending = str(exc)
                logger.warning(publication_pending)
            except BookGlossaryCorruptError as exc:
                raise BookStateConflict(str(exc), current_revision=current.revision) from exc
            except Exception as exc:  # noqa: BLE001 - JSON 未发布，scope 释放本次准备
                raise BookStateCommitError(
                    f"规则状态未发布：{exc}",
                    prepared_token=prepared_token,
                ) from exc
        if prepared_token and self._runtime is not None:
            try:
                self._runtime.delete_prepare_token(prepared_token)
            except RuntimeStoreError:
                logger.warning("清理规则准备块失败: %s", prepared_token)
        if self._runtime is not None:
            for ref in (
                final_consistency.row_term_exceptions_ref,
                final_consistency.forward_only_policies_ref,
            ):
                if ref:
                    try:
                        self._runtime.delete_prepare_token(f"set-{ref}")
                    except RuntimeStoreError:
                        logger.warning("清理集合准备块失败: %s", ref)
        return BookMutationResult(
            document=final_document,
            operation_id=op_id,
            snapshot_digest=snapshot_digest,
            prepared_token="",
            changed=True,
            execution_changed=execution_changed,
            publication_pending=publication_pending,
        )

    def _prepare_snapshot(
        self,
        current: BookGlossaryDocument,
        transformed: BookGlossaryDocument,
        previous_digest: str,
        operation_id: str,
    ) -> tuple[str, str]:
        assert self._runtime is not None
        encoder = CanonicalRuleEncoder()
        encoded = encoder.encode(transformed.confirmed_rules())
        existing = self._runtime.resolve_node(encoded.digest)
        if existing is not None:
            self._runtime.resolve_snapshot(encoded.digest)
        previous_node = None
        previous_fragments: Mapping[tuple[str, str], bytes] | None = None
        previous_full_size: int | None = None
        if existing is None and previous_digest:
            previous_node = self._runtime.resolve_node(previous_digest)
            if previous_node is not None:
                try:
                    previous_fragments, _ = restore_fragments(previous_digest, self._runtime)
                    encoder.load_fragments(previous_fragments)
                    previous_full_size = self._runtime.full_compressed_size_for(previous_digest)
                except SnapshotDecodeError as exc:
                    logger.warning("上一快照无法重建，改为 full 检查点: %s", exc)
                    previous_node = None
                    previous_fragments = None
        node = existing or build_snapshot_node(
            encoded,
            previous=previous_node,
            previous_fragments=previous_fragments,
            previous_full_size=previous_full_size,
        )
        self._runtime.ensure_enhancement_writable(len(node.payload) * 2 + 32768)
        token = f"request-{operation_id}-{uuid.uuid4().hex}"
        self._runtime.put_prepare_token(
            token,
            "rule_snapshot",
            {
                "digest": node.digest,
                "kind": node.kind,
                "base_digest": node.base_digest,
                "depth": node.depth,
                "book_document_revision": current.revision,
            },
        )
        try:
            if existing is None:
                self._runtime.register_snapshot_node(node)
        except Exception:
            self._runtime.delete_prepare_token(token)
            raise
        return node.digest, token


def with_pending_change(
    document: BookGlossaryDocument, change: PendingSyncChange
) -> BookGlossaryDocument:
    """把待办合并进一致性状态（同键 A→B→C 收敛为最新）。"""
    consistency = document.consistency.merge_pending(change)
    return replace(document, consistency=consistency)


def with_open_run(document: BookGlossaryDocument, run: OpenRun) -> BookGlossaryDocument:
    runs = dict(document.consistency.open_runs)
    runs[run.run_id] = run
    return replace(document, consistency=replace(document.consistency, open_runs=runs))


def without_open_run(document: BookGlossaryDocument, run_id: str) -> BookGlossaryDocument:
    runs = {key: value for key, value in document.consistency.open_runs.items() if key != run_id}
    return replace(document, consistency=replace(document.consistency, open_runs=runs))


def merge_term_change(
    document: BookGlossaryDocument,
    *,
    source: str,
    target: str,
    language: str,
    origin: str,
    match_mode: TargetMatchMode | None = None,
    variants: Sequence[str] | None = None,
    pending: PendingSyncChange | None = None,
    consistency: ConsistencyState | None = None,
    candidate_id: str = "",
    operation_id: str = "",
    retired_targets: Sequence[str] = (),
) -> BookGlossaryDocument:
    """规则字段补丁 + 可选待办；供正文学习/词表保存/候选采用共用。"""
    entities = upsert_alias_rule(
        document.entities,
        source=source,
        target=target,
        language=language,
        origin=origin,
        match_mode=match_mode,
        variants=variants,
        candidate_id=candidate_id,
        operation_id=operation_id,
        retired_targets=retired_targets,
    )
    updated = document.with_entities(entities)
    if consistency is not None:
        updated = replace(updated, consistency=consistency)
    if pending is not None:
        updated = with_pending_change(updated, pending)
    return updated


__all__ = [
    "ORIGIN_AI_SUGGESTION",
    "ORIGIN_CANDIDATE_ADOPTION",
    "ORIGIN_LEGACY",
    "ORIGIN_USER_CONFIRMED",
    "ORIGIN_USER_EDIT",
    "BookMutationResult",
    "BookStateCommitError",
    "BookStateConflict",
    "BookStateMutation",
    "DocumentTransform",
    "encode_document_rules",
    "find_alias_rule",
    "merge_term_change",
    "remove_alias_rule",
    "set_rule_status",
    "upsert_alias_rule",
    "with_open_run",
    "with_pending_change",
    "without_open_run",
]
