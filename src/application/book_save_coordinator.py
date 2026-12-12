#!/usr/bin/env python3
"""单书保存协调器：正文/元数据/消费/清单的同代落盘（总体方案 §4.4）。

保存顺序固定：

1. 正文写入前，清单先写 ``pending_save_token``（跨文件中断依据）；
2. worker 写目标 TXT/EPUB（由 autosave 负责）；
3. 一个 SQLite 事务 UPSERT 变更行、消费引用、分块摘要与 ``save_commits``；
4. 事务成功后原子发布清单完成凭证，返回正文/数据库/清单分别成功结果。

正文、SQLite 与 JSON 不是跨文件事务：正文成功而数据库失败时保留待办并
明确报告“正文已保存，术语元数据未保存”。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, cast

from ..infrastructure.book_runtime_store import (
    BatchRecord,
    BookRuntimeStore,
    ChunkDigest,
    RowMetadata,
    SaveCommit,
    UsageRecord,
)
from ..infrastructure.term_snapshot_codec import SnapshotNode
from .book_registry import BookContext
from .document_state_store import DocumentStateManifest, DocumentStateStore, ManifestTooLargeError
from .glossary_usage_store import BatchPayload, UsagePayload
from .translation_document import RowSeed, RowSnapshot, derive_row_id

logger = logging.getLogger(__name__)

#: 分块摘要粒度；重开核验与增量保存共用。
CHUNK_SIZE = 500


@dataclass(frozen=True, slots=True)
class BookSaveOutcome:
    save_token: str
    generation: int
    output_digest: str
    rows_written: int
    usage_written: int
    manifest_published: bool
    elapsed_seconds: float
    database_digest_root: str = ""
    maintenance_error: str = ""
    forward_release_error: str = ""


class BookRecoveryError(RuntimeError):
    """既有清单/数据库无法核验：保留文件并禁止增强写入。"""


class BlockedBookSave:
    """阻止在缺少保存凭证时覆盖已登记书籍；独立导出不使用此钩子。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def prepare(self, save_token: str) -> None:
        raise BookRecoveryError(self.reason)


def _text_sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _row_metadata(item: RowSnapshot, generation: int) -> RowMetadata:
    return RowMetadata(
        row_id=str(item[0]),
        row_index=int(item[1]),
        source_sha=_text_sha(str(item[2])),
        target_sha=_text_sha(str(item[3])),
        language=str(item[4]),
        language_source=str(item[5]),
        manual=bool(item[6]),
        metadata_revision=int(item[7]),
        edit_revision=int(item[8]),
        generation=generation,
        term_metadata_revision=int(item[9]) if len(item) == 11 else -1,
        term_edit_revision=int(item[10]) if len(item) == 11 else -1,
    )


def _pending_row_intent(
    runtime: BookRuntimeStore,
    manifest: DocumentStateManifest | None,
    target_lines: Sequence[str],
) -> tuple[dict[int, RowMetadata] | None, bool] | None:
    if manifest is None or not manifest.pending_save_token:
        return None
    if runtime.save_commit_row(manifest.pending_save_token) is not None:
        return None
    intent = runtime.get_prepare_token(f"save-intent-{manifest.pending_save_token}")
    if intent is None or not intent.get("rows_known"):
        return None, False
    raw = intent.get("rows")
    if not isinstance(raw, list):
        raise BookRecoveryError("保存准备意图损坏，请恢复配套备份。")
    staged: dict[int, RowMetadata] = {}
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            raise BookRecoveryError("保存准备行损坏，请恢复配套备份。")
        data = cast(dict[str, Any], item)
        if any(
            type(data.get(key)) is not kind
            for kind, keys in (
                (
                    str,
                    (
                        "row_id",
                        "source_sha",
                        "target_sha",
                        "language",
                        "language_source",
                        "chapter_id",
                    ),
                ),
                (bool, ("manual",)),
                (
                    int,
                    (
                        "row_index",
                        "metadata_revision",
                        "edit_revision",
                        "generation",
                        "term_metadata_revision",
                        "term_edit_revision",
                    ),
                ),
            )
            for key in keys
        ):
            raise BookRecoveryError("保存准备行字段损坏，请恢复配套备份。")
        try:
            row = RowMetadata(**data)
        except TypeError as exc:
            raise BookRecoveryError("保存准备行结构损坏，请恢复配套备份。") from exc
        if row.row_index < 0 or row.row_index in staged:
            raise BookRecoveryError("保存准备行位置损坏，请恢复配套备份。")
        staged[row.row_index] = row
    return staged, intent.get("output_digest") == _text_sha("\n".join(target_lines))


def load_row_seeds(
    context: BookContext,
    source_lines: list[str],
    target_lines: list[str],
    chapter_ids: list[str] | tuple[str, ...] = (),
    *,
    dirty_indices: list[int] | None = None,
) -> tuple[RowSeed, ...]:
    """按双摘要核验恢复逐行元数据；无法核验的行保持未知、不猜语言。

    返回 ``RowSeed`` 元组（导入链在 ``replace`` 前调用）。运行库缺失或
    身份无法核验时抛出诊断，由调用方保留原文件并暂停增强写入。
    """
    manifest = DocumentStateStore(context.state_path).load()
    if not context.runtime_db_path.exists():
        raise BookRecoveryError(
            f"运行数据库缺失，已保留清单，请恢复备份：{context.runtime_db_path}"
        )
    runtime = BookRuntimeStore(context.runtime_db_path)
    try:
        # §4.4：清单与运行库必须绑定同一 UUID；不符说明数据库被替换/复制，
        # 逐行元数据不可信，按未知处理而不是搬用另一本库的语言。
        if (
            manifest is not None
            and manifest.database_uuid
            and manifest.database_uuid != runtime.database_uuid()
        ):
            raise BookRecoveryError("清单与运行库 UUID 不符，已保留原文件；请恢复配套备份。")
        metadata = iter(runtime.iter_rows(page_size=512))
        meta = next(metadata, None)
        pending = _pending_row_intent(runtime, manifest, target_lines)
        seeds: list[RowSeed] = []
        for index, source in enumerate(source_lines):
            target = target_lines[index] if index < len(target_lines) else ""
            chapter = chapter_ids[index] if index < len(chapter_ids) else ""
            while meta is not None and meta.row_index < index:
                meta = next(metadata, None)
            candidate = meta
            uncertain = False
            if pending is not None:
                staged, matches_output = pending
                uncertain = staged is None or index in staged
                if matches_output and staged is not None and index in staged:
                    candidate = staged[index]
                    uncertain = False
                if (staged is None or index in staged) and dirty_indices is not None:
                    dirty_indices.append(index)
            if (
                not uncertain
                and candidate is not None
                and candidate.row_index == index
                and candidate.source_sha == _text_sha(source)
                and candidate.target_sha == _text_sha(target)
            ):
                saved = candidate
                seeds.append(
                    RowSeed(
                        row_id=saved.row_id,
                        language=saved.language,
                        language_source=saved.language_source,
                        manually_edited=saved.manual,
                        metadata_revision=saved.metadata_revision,
                        edit_revision=saved.edit_revision,
                        term_metadata_revision=saved.term_metadata_revision,
                        term_edit_revision=saved.term_edit_revision,
                    )
                )
            else:
                seeds.append(
                    RowSeed(
                        row_id=derive_row_id(index, source, chapter),
                        manually_edited=pending is not None,
                    )
                )
                if dirty_indices is not None:
                    dirty_indices.append(index)
        return tuple(seeds)
    finally:
        runtime.close()


class BookSaveCoordinator:
    """持有单书运行库与清单，供 autosave worker 调用。"""

    def __init__(self, context: BookContext) -> None:
        self.context = context
        self.state_store = DocumentStateStore(context.state_path)
        self._manifest = self.state_store.load()
        if self._manifest is None:
            raise BookRecoveryError(
                self.state_store.unsupported_error
                or self.state_store.corrupt_error
                or "书籍清单缺失，请恢复备份。"
            )
        if not context.runtime_db_path.exists():
            raise BookRecoveryError(f"运行数据库缺失，未创建替代库：{context.runtime_db_path}")
        self.runtime = BookRuntimeStore(context.runtime_db_path)
        if (
            self._manifest.book_id != context.book_id
            or self._manifest.database_uuid != self.runtime.database_uuid()
        ):
            self.runtime.close()
            raise BookRecoveryError(
                "清单与数据库身份不符，保留原文件并暂停增强功能；请恢复配套备份。"
            )
        self._closed = False
        from .term_commit_worker import TermCommitWorker

        self.term_commit_worker = TermCommitWorker(context.glossary_store(), self.runtime)
        self.recovery_error = ""
        self.recovery_warning = ""
        self.verified_reopen = False
        self.dirty_metadata_indices: list[int] = []
        self.maintenance_error = ""
        self.forward_release_error = ""
        self._maintenance_lock = threading.Lock()
        self._last_gc = time.monotonic()
        self._batches_since_gc = 0
        self._saved_targets: tuple[str, ...] | None = None
        self._saved_output_digest = ""
        self._saved_root = ""
        self._saved_chunk_count = 0

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.term_commit_worker.close()
            self.runtime.close()
        finally:
            self._closed = True

    def snapshot_build_scope(self):
        return self.runtime.snapshot_build_scope()

    def prepare_snapshot(
        self,
        save_token: str,
        *,
        target_lines: tuple[str, ...],
        row_payload: tuple[RowSnapshot, ...],
    ) -> None:
        self.prepare(save_token, target_lines=target_lines, row_payload=row_payload)

    def prepare(
        self,
        save_token: str,
        *,
        target_lines: tuple[str, ...] | None = None,
        row_payload: tuple[RowSnapshot, ...] = (),
    ) -> None:
        """正文写入前登记 pending 凭证；失败阻止本次增强保存。"""
        if self.recovery_error:
            raise BookRecoveryError(self.recovery_error)
        # 读取、比较与写回必须是同一临界区：术语/格式发布会并发更新同一个
        # document_state.json 的发布字段，若读取旧清单后整体写回，会覆盖
        # 刚登记的 pending_save_token，导致后续保存被误判为“外部变化”。
        with self.state_store.lock():
            published = self.state_store.load()
            if published is None:
                raise BookRecoveryError(
                    self.state_store.unsupported_error
                    or self.state_store.corrupt_error
                    or "书籍清单缺失，无法登记保存凭证"
                )
            previous = self._manifest
            if previous is None or any(
                getattr(previous, field) != getattr(published, field)
                for field in (
                    "book_id",
                    "database_uuid",
                    "save_token",
                    "pending_save_token",
                    "digest_root",
                    "generation",
                )
            ):
                raise BookRecoveryError("书籍清单已在外部变化，请重新打开核验后保存")
            # The small JSON only names this durable SQLite intent. Hashes bind staged
            # metadata to the body without duplicating long source/target strings.
            self.runtime.put_prepare_token(
                f"save-intent-{save_token}",
                "save_intent",
                {
                    "output_digest": _text_sha("\n".join(target_lines))
                    if target_lines is not None
                    else "",
                    "rows": [asdict(_row_metadata(item, 0)) for item in row_payload],
                    "rows_known": target_lines is not None,
                },
            )
            try:
                self._manifest = self.state_store.mark_pending(published, save_token)
            except Exception:
                latest = self.state_store.load()
                if latest is not None and latest.pending_save_token != save_token:
                    self.runtime.delete_prepare_token(f"save-intent-{save_token}")
                raise
        if published.pending_save_token and published.pending_save_token != save_token:
            self.runtime.delete_prepare_token(f"save-intent-{published.pending_save_token}")

    def cancel_prepared_save(self, save_token: str) -> bool:
        """Cancel only an unchanged-output failure, before any database commit."""
        from dataclasses import replace

        if self.recovery_warning:
            return False
        with self.state_store.lock():
            latest = self.state_store.load()
            if (
                latest is None
                or latest != self._manifest
                or latest.pending_save_token != save_token
                or self.runtime.save_commit_row(save_token) is not None
            ):
                return False
            self._manifest = self.state_store.publish_manifest(
                replace(latest, pending_save_token="")
            )
        self.runtime.delete_prepare_token(f"save-intent-{save_token}")
        return True

    def commit(
        self,
        *,
        save_token: str,
        generation: int,
        target_lines: tuple[str, ...],
        row_payload: tuple[RowSnapshot, ...] = (),
        usage_payload: tuple[UsagePayload, ...] = (),
        batch_payload: tuple[BatchPayload, ...] = (),
        snapshot_nodes: tuple[object, ...] = (),
    ) -> BookSaveOutcome:
        started = time.perf_counter()
        # Persistent save generations are independent of the process-local
        # document.version used by autosave to acknowledge dirty edits.
        generation = max(generation, self._manifest.generation + 1 if self._manifest else 1)
        same_output = self._saved_targets is not None and self._saved_targets == target_lines
        output_digest = (
            self._saved_output_digest if same_output else _text_sha("\n".join(target_lines))
        )
        rows = tuple(_row_metadata(item, generation) for item in row_payload)
        usage = tuple(
            UsageRecord(
                row_id=str(item[0]),
                language=str(item[1]),
                batch_id=str(item[2]),
                rules_digest=str(item[3]),
                source_revision=int(item[4]),
                generation=generation,
                hits=tuple(item[5]),
                source_sha=item[6] if len(item) == 10 else "",
                target_sha=item[7] if len(item) == 10 else "",
                metadata_revision=item[8] if len(item) == 10 else -1,
                edit_revision=item[9] if len(item) == 10 else -1,
            )
            for item in usage_payload
        )

        nodes = tuple(item for item in snapshot_nodes if isinstance(item, SnapshotNode))
        supplied_digests = {node.digest for node in nodes}
        payload_available = {
            digest: bool(digest)
            and (digest in supplied_digests or self.runtime.resolve_node(digest) is not None)
            for digest in {str(item[4]) for item in batch_payload}
        }
        batches = tuple(
            BatchRecord(
                batch_id=str(item[0]),
                run_id=str(item[1]),
                dispatch_seq=int(item[2]),
                dispatch_revision=int(item[3]),
                snapshot_digest=str(item[4]),
                language=str(item[5]),
                protocol_id=str(item[6]),
                execution_digest=str(item[7]),
                payload_available=payload_available[str(item[4])],
                book_revision=int(item[8]) if len(item) == 10 else -1,
                normal_translation=bool(item[9]) if len(item) == 10 else False,
            )
            for item in batch_payload
        )
        if same_output:
            chunks = ()
            digest_root = self._saved_root
            chunk_count = self._saved_chunk_count
        else:
            chunks, digest_root = self._chunk_digests(target_lines, rows)
            chunk_count = len(chunks)
        self._prepare_forward_release(save_token, usage, batches, nodes, rows)
        commit: SaveCommit = self.runtime.save_commit(
            save_token=save_token,
            generation=generation,
            output_digest=output_digest,
            rows=rows,
            usage=usage,
            batches=batches,
            snapshot_nodes=nodes,
            chunk_digests=chunks,
            row_count=len(target_lines),
            chunk_count=chunk_count,
        )
        self.runtime.complete_snapshot_build()
        self._try_complete_forward_release(save_token)
        self._saved_targets = target_lines
        self._saved_output_digest = output_digest
        self._saved_root = digest_root
        self._saved_chunk_count = chunk_count
        published = False
        if self._manifest is None:
            self._manifest = self.state_store.load()
        if self._manifest is not None:
            try:
                self._manifest = self.state_store.complete(
                    self._manifest,
                    save_token=save_token,
                    generation=generation,
                    digest_root=digest_root,
                    row_count=len(target_lines),
                    chunk_count=chunk_count,
                )
                self.runtime.mark_manifest_published(save_token)
                self.runtime.delete_prepare_token(f"save-intent-{save_token}")
                if self.recovery_warning:
                    self.recovery_warning = ""
                    self.runtime.enhancement_error = self.runtime.term_attempts_recovery_error
                published = True
            except ManifestTooLargeError:
                logger.error("清单超过 64 KiB，未发布完成凭证")
        self._batches_since_gc += len(batches)
        self.run_maintenance()
        return BookSaveOutcome(
            save_token=commit.save_token,
            generation=commit.generation,
            output_digest=output_digest,
            rows_written=commit.rows_written,
            usage_written=commit.usage_written,
            manifest_published=published,
            elapsed_seconds=time.perf_counter() - started,
            database_digest_root=digest_root,
            maintenance_error=self.maintenance_error,
            forward_release_error=self.forward_release_error,
        )

    def _chunk_digests(
        self,
        target_lines: tuple[str, ...],
        rows: tuple[RowMetadata, ...],
    ) -> tuple[tuple[ChunkDigest, ...], str]:
        """只重算受影响分块；行数变化时全量重算并重建根摘要。"""
        total_chunks = (len(target_lines) + CHUNK_SIZE - 1) // CHUNK_SIZE
        existing = self.runtime.chunk_digests()
        prior_count = (
            len(self._saved_targets)
            if self._saved_targets is not None
            else self._manifest.row_count
            if self._manifest
            else -1
        )
        if len(existing) != total_chunks or prior_count != len(target_lines):
            dirty_chunks = set(range(total_chunks))
        else:
            dirty_chunks = {row.row_index // CHUNK_SIZE for row in rows}
        for index in sorted(dirty_chunks):
            if index >= total_chunks:
                continue
            first = index * CHUNK_SIZE
            last = min(first + CHUNK_SIZE, len(target_lines))
            digest = _text_sha("\n".join(target_lines[first:last]))
            existing[index] = ChunkDigest(
                chunk_index=index, digest=digest, first_row=first, last_row=last
            )
        if total_chunks == 0:
            return (), _text_sha("[]")
        digests = tuple(existing[index] for index in sorted(existing) if index < total_chunks)
        root = _text_sha(
            json.dumps(
                [[item.chunk_index, item.digest] for item in digests],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return digests, root

    def pending_manifest_token(self) -> str:
        return self._manifest.pending_save_token if self._manifest is not None else ""

    def _prepare_forward_release(
        self,
        save_token: str,
        usage: tuple[UsageRecord, ...],
        batches: tuple[BatchRecord, ...],
        nodes: tuple[SnapshotNode, ...],
        rows: tuple[RowMetadata, ...],
    ) -> None:
        """Freeze policy removal before the consumption receipt, for crash recovery."""
        token = f"forward-release-{save_token}"
        if not usage or self.runtime.get_prepare_token(token) is not None:
            return
        document = self.context.glossary_store().load()
        if document is None or not document.consistency.forward_only_policies_ref:
            return
        old_ref = document.consistency.forward_only_policies_ref
        policy_revision = document.consistency.forward_only_policy_revision
        # A new-format dispatch at the current book revision also proves it
        # observed a legacy policy. Old batches default to -1 and never qualify.
        boundary = policy_revision or max(1, document.revision)
        from types import SimpleNamespace

        from ..infrastructure.term_snapshot_codec import fragments_to_rules, restore_fragments
        from .term_consistency import forward_policy_identity, forward_policy_key

        by_batch = {batch.batch_id: batch for batch in batches}
        supplied_nodes = {node.digest: node for node in nodes}
        saved_rows = {row.row_id: row for row in rows}
        eligible: set[str] = set()
        cached_digest = ""
        cached_rules = ()
        for item in usage:
            row = saved_rows.get(item.row_id)
            batch = by_batch.get(item.batch_id)
            if batch is None:
                batch = self.runtime.get_batch(item.batch_id)
            if (
                batch is None
                or not batch.normal_translation
                or batch.book_revision < boundary
                or batch.snapshot_digest != item.rules_digest
                or batch.language != item.language
                or not item.source_sha
                or not item.target_sha
                or item.metadata_revision < 0
                or item.edit_revision < 0
                or row is None
                or row.manual
                or (
                    row.source_sha,
                    row.target_sha,
                    row.language,
                    row.metadata_revision,
                    row.edit_revision,
                )
                != (
                    item.source_sha,
                    item.target_sha,
                    item.language,
                    item.metadata_revision,
                    item.edit_revision,
                )
            ):
                continue
            if item.rules_digest != cached_digest:
                # New snapshot nodes have not entered the save transaction yet.
                def resolve(digest: str) -> SnapshotNode | None:
                    return supplied_nodes.get(digest) or self.runtime.resolve_node(digest)

                fragments, _ = restore_fragments(
                    item.rules_digest, SimpleNamespace(resolve_node=resolve)
                )
                cached_rules = fragments_to_rules(fragments)
                cached_digest = item.rules_digest
            eligible.update(
                forward_policy_key(item.row_id, rule)
                for rule in cached_rules
                if rule.source in item.hits
            )
        removed = tuple(
            key
            for key in self.runtime.iter_immutable_set(old_ref)
            if forward_policy_identity(key) in eligible
        )
        if not removed:
            return
        new_ref = self.runtime.update_immutable_set(old_ref, removals=removed)
        if not self.runtime.immutable_set_count(new_ref):
            self.runtime.delete_prepare_token(f"set-{new_ref}")
            new_ref = ""
        self.runtime.put_prepare_token(
            token,
            "forward_release",
            {"old_ref": old_ref, "new_ref": new_ref, "policy_revision": policy_revision},
        )
        # Transfer ownership to the save-specific preparation. Once abandoned,
        # deleting that token makes its otherwise unreferenced sets collectable.
        if new_ref:
            self.runtime.delete_prepare_token(f"set-{new_ref}")

    def _complete_forward_release(self, save_token: str) -> None:
        from dataclasses import replace

        from ..domain.book_glossary import BookGlossaryDocument
        from .book_state_mutation import BookStateMutation

        token = f"forward-release-{save_token}"
        prepared = self.runtime.get_prepare_token(token)
        if prepared is None:
            return
        if self.runtime.save_commit_row(save_token) is None:
            return
        old_ref = str(prepared["old_ref"])
        new_ref = str(prepared["new_ref"])

        def transform(document: BookGlossaryDocument) -> BookGlossaryDocument:
            current_ref = document.consistency.forward_only_policies_ref
            if current_ref == new_ref:
                return document
            if (
                current_ref != old_ref
                or document.consistency.forward_only_policy_revision
                != prepared.get("policy_revision", -1)
            ):
                # A later policy edit supersedes this saved release. Never
                # overwrite it or keep the old preparation pinned forever.
                logger.info("保存 %s 的策略释放已被后续策略替代，保留较新保护", save_token)
                return document
            return replace(
                document,
                consistency=replace(document.consistency, forward_only_policies_ref=new_ref),
            )

        BookStateMutation(self.context.glossary_store(), self.runtime).commit(
            transform, require_runtime=True
        )
        self.runtime.delete_prepare_token(token)

    def _try_complete_forward_release(self, save_token: str) -> None:
        try:
            self._complete_forward_release(save_token)
        except Exception as exc:  # noqa: BLE001 - the database save already succeeded
            self.forward_release_error = f"正文与术语元数据已保存，策略释放待恢复：{exc}"
            logger.warning(self.forward_release_error)

    def _recover_forward_releases(self) -> None:
        """Bounded recovery independent of the manifest's most recent pending token."""
        manifest = self.state_store.load()
        if manifest is None:
            return
        self.forward_release_error = ""
        for token in self.runtime.list_prepare_tokens(kind="forward_release", limit=64):
            save_token = token.removeprefix("forward-release-")
            if self.runtime.save_commit_row(save_token) is not None:
                self._try_complete_forward_release(save_token)
            elif save_token != manifest.pending_save_token:
                # No commit and no pending publisher: no text/consumption
                # evidence authorises changing protection for this operation.
                prepared = self.runtime.get_prepare_token(token)
                if prepared and prepared.get("new_ref"):
                    self.runtime.delete_prepare_token(f"set-{prepared['new_ref']}")
                self.runtime.delete_prepare_token(token)

    def reconcile_reopen(self, target_lines: tuple[str, ...]) -> bool:
        """后台核验实际正文和数据库凭证；清单发布中断时按凭证补发布。"""
        self.verified_reopen = False
        glossary = self.context.glossary_store()
        if glossary.load() is None:
            self.recovery_error = (
                glossary.unsupported_error or glossary.corrupt_error or "词表缺失，请恢复新版备份。"
            )
            self.runtime.enhancement_error = self.recovery_error
            return False
        manifest = self._manifest
        if manifest is None:
            raise BookRecoveryError("书籍清单不可读")
        token = manifest.pending_save_token
        if token:
            receipt = self.runtime.save_commit_row(token)
            if receipt is None:
                # The pending token explains an interrupted write only when the
                # previous completed database still agrees with its manifest.
                # Body equality says nothing about metadata-only edits.
                if not self._previous_database_valid():
                    self.recovery_error = "上次完成的保存凭证或数据库摘要损坏，请恢复配套备份。"
                    self.runtime.enhancement_error = self.recovery_error
                    return False
                pending = _pending_row_intent(self.runtime, manifest, target_lines)
                assert pending is not None
                staged, matches_output = pending
                intent = self.runtime.get_prepare_token(f"save-intent-{token}")
                if (
                    intent
                    and intent.get("output_digest")
                    and not matches_output
                    and not self._verify_completed_save(target_lines)
                ):
                    self.recovery_error = (
                        "正文既不符合保存准备意图也不符合上次完成保存，请恢复配套备份。"
                    )
                    self.runtime.enhancement_error = self.recovery_error
                    return False
                indices = tuple(staged) if staged is not None else tuple(range(len(target_lines)))
                affected = self.runtime.rows_for_indices(indices)
                self.runtime.invalidate_usage_evidence(row.row_id for row in affected.values())
                self.dirty_metadata_indices = list(indices)
                self.recovery_error = ""
                self.recovery_warning = (
                    "上次正文或术语元数据保存中断，准备凭证已保留；"
                    "受影响消费已标为未知，请保存当前正文和元数据后再核验术语。"
                )
                self.runtime.enhancement_error = self.recovery_warning
                return True
            chunks = self.runtime.chunk_digests()
            actual = tuple(
                ChunkDigest(
                    i,
                    _text_sha("\n".join(target_lines[first : first + CHUNK_SIZE])),
                    first,
                    min(first + CHUNK_SIZE, len(target_lines)),
                )
                for i, first in enumerate(range(0, len(target_lines), CHUNK_SIZE))
            )
            root = _text_sha(
                json.dumps(
                    [[c.chunk_index, c.digest] for c in actual],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            valid = (
                receipt["output_digest"] == _text_sha("\n".join(target_lines))
                and len(chunks) == len(actual)
                and all(
                    chunks.get(c.chunk_index) is not None
                    and chunks[c.chunk_index].digest == c.digest
                    for c in actual
                )
                and self.runtime.row_count() == len(target_lines)
            )
            if not valid:
                self.recovery_error = (
                    "遗留保存凭证与实际正文不一致，术语元数据待核验；请恢复配套备份后重试核验。"
                )
                self.runtime.enhancement_error = self.recovery_error
                return False
            self._try_complete_forward_release(token)
            self._manifest = self.state_store.complete(
                manifest,
                save_token=token,
                generation=int(receipt["generation"]),
                digest_root=root,
                row_count=len(target_lines),
                chunk_count=len(actual),
            )
            self.runtime.mark_manifest_published(token)
            self.runtime.delete_prepare_token(f"save-intent-{token}")
        elif manifest.save_token and not self._verify_completed_save(target_lines):
            self.recovery_error = (
                "正文与完成清单不一致，术语元数据待核验；请恢复配套备份后重试核验。"
            )
            self.runtime.enhancement_error = self.recovery_error
            return False
        self.recovery_error = ""
        self.recovery_warning = ""
        self.runtime.enhancement_error = self.runtime.term_attempts_recovery_error
        self._recover_forward_releases()
        self.verified_reopen = bool(self._manifest and self._manifest.save_token)
        return True

    def _previous_database_valid(self) -> bool:
        manifest = self._manifest
        if manifest is None:
            return False
        if not manifest.save_token:
            return not manifest.digest_root and self.runtime.row_count() == 0
        receipt = self.runtime.save_commit_row(manifest.save_token)
        chunks = self.runtime.chunk_digests()
        root = _text_sha(
            json.dumps(
                [[i, chunks[i].digest] for i in sorted(chunks)],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return bool(
            receipt is not None
            and 0 <= int(receipt["generation"]) <= manifest.generation
            and root == manifest.digest_root
            and len(chunks) == manifest.chunk_count
            and self.runtime.row_count() == manifest.row_count
        )

    def _verify_completed_save(self, target_lines: tuple[str, ...]) -> bool:
        manifest = self._manifest
        if manifest is None or not self.verify_reopen(target_lines):
            return False
        receipt = self.runtime.save_commit_row(manifest.save_token)
        if (
            receipt is None
            or not 0 <= int(receipt["generation"]) <= manifest.generation
            or receipt["output_digest"] != _text_sha("\n".join(target_lines))
            or self.runtime.row_count() != len(target_lines)
            or manifest.row_count != len(target_lines)
        ):
            return False
        stored = self.runtime.chunk_digests()
        if len(stored) != manifest.chunk_count:
            return False
        for index, first in enumerate(range(0, len(target_lines), CHUNK_SIZE)):
            chunk = stored.get(index)
            if chunk is None or chunk.digest != _text_sha(
                "\n".join(target_lines[first : first + CHUNK_SIZE])
            ):
                return False
        # Repair manifests published by the old max(session_version) writer,
        # only after body, rows, chunks and the exact save token all verify.
        if int(receipt["generation"]) != manifest.generation and not manifest.pending_save_token:
            self._manifest = self.state_store.complete(
                manifest,
                save_token=manifest.save_token,
                generation=int(receipt["generation"]),
                digest_root=manifest.digest_root,
                row_count=manifest.row_count,
                chunk_count=manifest.chunk_count,
            )
        self.runtime.mark_manifest_published(manifest.save_token)
        return True

    def run_maintenance(self, *, idle: bool = False) -> None:
        """单飞后台维护：100 个派发批次或空闲五分钟执行有界 GC。"""
        if self._closed or not self._maintenance_lock.acquire(blocking=False):
            return
        try:
            self._recover_forward_releases()
            self.runtime.maintenance(idle=idle)
            if self._batches_since_gc >= 100 or (idle and time.monotonic() - self._last_gc >= 300):
                from .term_pending_overflow import gc_pending

                protected: set[str] = set()
                protected_runs: set[str] = set()

                def collect(value: object) -> None:
                    if isinstance(value, dict):
                        for key, item in cast(dict[str, object], value).items():
                            if key == "open_runs" and isinstance(item, dict):
                                runs = cast(dict[str, object], item)
                                protected_runs.update(runs)
                                collect(runs)
                            elif isinstance(item, str) and (
                                key.endswith("_ref") or key.endswith("digest")
                            ):
                                protected.add(item)
                            else:
                                collect(item)
                    elif isinstance(value, list):
                        for item in cast(list[object], value):
                            collect(item)

                # 备份中的基线也不能被日常维护删除。
                for pattern in ("**/book_glossary.json", "**/book_glossary.previous.json"):
                    for path in self.context.backups_dir.glob(pattern):
                        from .book_format_migration import BookFormatMigration

                        receipt = BookFormatMigration.backup_manifest(path.parent)
                        raw = path.read_bytes()
                        if (
                            receipt.get("book_id") != self.context.book_id
                            or cast(dict[str, str], receipt.get("files", {})).get(path.name)
                            != hashlib.sha256(raw).hexdigest()
                        ):
                            raise BookRecoveryError("备份根凭证无法核验，已跳过引用清理")
                        collect(json.loads(raw))
                for path in self.context.history_dir.glob("*.jsonl"):
                    with path.open(encoding="utf-8") as stream:
                        for line in stream:
                            if line.strip():
                                collect(json.loads(line))
                store = self.context.glossary_store()
                with store.publication_lock():
                    previous = store.previous_path
                    if previous.exists():
                        collect(json.loads(previous.read_text(encoding="utf-8")))
                    book = store.load()
                    if book is None:
                        raise BookRecoveryError("词表不可读，已跳过引用清理")
                    collect(book.to_dict())
                    self.runtime.gc(
                        max_items=1000,
                        protected=protected,
                        protected_runs=protected_runs,
                    )
                    # The pending publisher serializes against this same book lock.
                    gc_pending(self.context.history_dir, protected)
                self._last_gc = time.monotonic()
                self._batches_since_gc = 0
            self.maintenance_error = ""
        except Exception as exc:  # noqa: BLE001 - 维护不改变已提交保存的事实
            self.maintenance_error = f"存储维护受阻，增强任务已暂停：{exc}"
            logger.warning(self.maintenance_error)
        finally:
            self._maintenance_lock.release()

    def verify_reopen(self, target_lines: tuple[str, ...]) -> bool:
        """重开核验：实际正文的分块摘要必须与清单根一致。"""
        if self._manifest is None:
            return False
        chunks: list[ChunkDigest] = []
        for index, first in enumerate(range(0, len(target_lines), CHUNK_SIZE)):
            last = min(first + CHUNK_SIZE, len(target_lines))
            chunks.append(
                ChunkDigest(
                    chunk_index=index,
                    digest=_text_sha("\n".join(target_lines[first:last])),
                    first_row=first,
                    last_row=last,
                )
            )
        root = _text_sha(
            json.dumps(
                [[item.chunk_index, item.digest] for item in chunks],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        return root == self._manifest.digest_root and len(chunks) == self._manifest.chunk_count


__all__ = [
    "CHUNK_SIZE",
    "BookSaveCoordinator",
    "BookSaveOutcome",
    "load_row_seeds",
]
