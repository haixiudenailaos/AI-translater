"""Publish a confirmed rule and its candidate status with failure rollback."""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from ..domain.book_consistency import AdoptionReceiptRef, PendingSyncChange
from ..domain.book_glossary import BookGlossaryDocument
from ..domain.term_candidate import (
    CANDIDATE_STATUS_CONFIRMED,
    CANDIDATE_STATUS_IGNORED,
    AdoptionReceipt,
    CandidateDocument,
    CandidateLanguageState,
    TermCandidate,
)
from ..infrastructure.book_runtime_store import BookRuntimeStore
from .book_glossary_store import BookGlossaryStore
from .book_state_mutation import (
    ORIGIN_CANDIDATE_ADOPTION,
    BookStateConflict,
    BookStateMutation,
    find_alias_rule,
    upsert_alias_rule,
)
from .candidate_store import CandidateStore
from .glossary_activity import book_lock

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AdoptionResult:
    operation_id: str
    rule_committed: bool
    candidate_updated: bool
    status: str = ""
    reason: str = ""
    rule_execution_revision: int = 0


def _value_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class AdoptionInput:
    channel: str
    revision: int
    value_digest: str

    @classmethod
    def from_state(cls, state: CandidateLanguageState, target_digest: str) -> AdoptionInput:
        selected = state.effective_input
        if selected is None:
            # Direct callers can supply an explicit value when there is no stored input.
            return cls("explicit", state.draft_revision, target_digest)
        channel, revision, value = selected
        return cls(channel, revision, _value_digest(value.strip()))

    def matches(self, channel: object, revision: object, digest: object) -> bool:
        # Previous schema-2 writers recorded draft revisions only. Require a
        # matching draft and digest before using one as proof of the current input.
        return (
            self.channel == (channel or "draft")
            and self.revision == revision
            and self.value_digest == digest
        )


def adoption_input(state: CandidateLanguageState, target: str) -> AdoptionInput:
    return AdoptionInput.from_state(state, _value_digest(target))


def _with_committed_receipt(candidate: TermCandidate, receipt: AdoptionReceipt) -> TermCandidate:
    language = receipt.language
    state = candidate.state_for(language)
    current_input = AdoptionInput.from_state(state, receipt.value_digest)
    intent = state.adoption_intent
    updated = candidate.with_language_state(
        language,
        replace(
            state,
            adoption_receipt=receipt,
            adoption_intent=(
                None if (intent or {}).get("operation_id") == receipt.operation_id else intent
            ),
        ),
    )
    if (
        candidate.status != CANDIDATE_STATUS_IGNORED
        and not candidate.needs_reassociation
        and current_input.matches(
            receipt.input_channel, receipt.input_revision, receipt.value_digest
        )
    ):
        updated = updated.with_status(CANDIDATE_STATUS_CONFIRMED)
        if language not in updated.confirmed_languages:
            updated = replace(updated, confirmed_languages=(*updated.confirmed_languages, language))
    return updated


def _restore(path: Path, original: bytes | None) -> None:
    from .format_receipts import restore_publication

    restore_publication(path.parent, path, original)


def confirm_candidate_rules(
    candidates: CandidateStore,
    expected: CandidateDocument,
    books: BookGlossaryStore,
    updated_rules: BookGlossaryDocument,
    statuses: Mapping[str, str],
    language: str,
) -> CandidateDocument:
    """Reject stale candidates before any rule write; undo rules if status fails.

    The book lock also keeps runtime readers from seeing an uncommitted rule.
    Each file is atomic; this is exception rollback, not a cross-file power-loss
    transaction. The previous valid book remains available for explicit recovery.
    """
    with book_lock(candidates.candidates_path), book_lock(books.path):
        latest = candidates.checked_latest(expected)
        updated = latest.with_candidate_statuses(statuses, confirmed_language=language)
        original_book = books.path.read_bytes() if books.path.exists() else None
        original_candidates = (
            candidates.candidates_path.read_bytes() if candidates.candidates_path.exists() else None
        )
        try:
            books.save(updated_rules)
            candidates.save(updated)
        except (OSError, ValueError) as exc:
            # A durability failure can be raised after replacement. Restore both
            # files, not just the primary glossary, before reporting a failure.
            try:
                _restore(books.path, original_book)
                _restore(candidates.candidates_path, original_candidates)
            except OSError as rollback_error:
                raise OSError(
                    "候选确认未完整保存且回滚失败；请重新加载并从上一有效词表备份核对恢复。"
                ) from rollback_error
            raise OSError("候选状态保存失败，正式规则已回滚，请重试。") from exc
        return updated


def adopt_candidate(
    *,
    candidates: CandidateStore,
    expected: CandidateDocument,
    books: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    candidate_id: str,
    language: str,
    source: str,
    target: str,
    expected_input_revision: int | None = None,
    expected_input: AdoptionInput | None = None,
    operation_id: str = "",
    pending: PendingSyncChange | None = None,
    previous_snapshot_digest: str = "",
    rule_transform: Callable[[BookGlossaryDocument], BookGlossaryDocument] | None = None,
) -> AdoptionResult:
    """候选采用：先 intent，再统一规则提交，最后候选回执（§7.3）。

    规则提交前失败可用同 ID 续做；规则成功而候选失败时保留书籍回执，重开
    由 :func:`reconcile_adoption_receipts` 按操作 ID 补齐，不回滚规则、不重复
    付费。
    """
    if runtime is None:
        return AdoptionResult(
            operation_id, False, False, reason="运行库不可用，草稿已保留，采用未发布"
        )
    value_digest = _value_digest(target)
    latest = candidates.checked_latest(expected)
    candidate = next((item for item in latest.candidates if item.id == candidate_id), None)
    if candidate is None:
        return AdoptionResult(operation_id, False, False, reason="候选不存在或已被移除")
    if candidate.needs_reassociation:
        return AdoptionResult(
            operation_id, False, False, reason="原文已变化，待重新关联；请核对原文后重新扫描"
        )
    state = candidate.state_for(language)
    if candidate.legacy_unscoped_suggestion is not None and state.draft_target is None:
        return AdoptionResult(
            operation_id, False, False, reason="旧建议语言未知，请先显式归属语言或填写该语言草稿"
        )
    expected_candidate = next(
        (item for item in expected.candidates if item.id == candidate_id), None
    )
    selected_input = expected_input
    if selected_input is None and expected_candidate is not None:
        selected_input = AdoptionInput.from_state(
            expected_candidate.state_for(language), value_digest
        )
    if (
        selected_input is None
        or not target.strip()
        or candidate.source != source
        or selected_input.value_digest != value_digest
        or selected_input != AdoptionInput.from_state(state, value_digest)
        or (
            expected_input_revision is not None
            and selected_input.revision != expected_input_revision
        )
    ):
        return AdoptionResult(
            operation_id, False, False, reason="候选草稿或建议已更新，请刷新后重新确认采用。"
        )
    runtime.ensure_enhancement_writable()
    existing_receipt = state.adoption_receipt
    book_document = books.load()
    if book_document is None:
        return AdoptionResult(operation_id, False, False, reason="本书规则不可读")
    current_rule = find_alias_rule(book_document.entities, source, language)
    rule_present = (
        current_rule is not None and current_rule[1].confirmed and current_rule[1].target == target
    )
    requested_receipt = book_document.consistency.unacknowledged_candidate_adoptions.get(
        operation_id
    )
    if requested_receipt is not None and (
        requested_receipt.candidate_id != candidate_id
        or requested_receipt.language != language
        or not selected_input.matches(
            requested_receipt.input_channel,
            requested_receipt.candidate_revision,
            requested_receipt.value_digest,
        )
    ):
        return AdoptionResult(operation_id, False, False, reason="操作 ID 已绑定其他采用输入。")
    committed_receipt = next(
        (
            receipt
            for receipt in book_document.consistency.unacknowledged_candidate_adoptions.values()
            if receipt.candidate_id == candidate_id
            and receipt.language == language
            and selected_input.matches(
                receipt.input_channel, receipt.candidate_revision, receipt.value_digest
            )
            and (rule_present or receipt.operation_id == operation_id)
            and (not operation_id or receipt.operation_id == operation_id)
        ),
        None,
    )
    if candidate.status == CANDIDATE_STATUS_IGNORED and committed_receipt is None:
        if (
            existing_receipt is not None
            and existing_receipt.status in ("", "committed")
            and (not operation_id or existing_receipt.operation_id == operation_id)
            and selected_input.matches(
                existing_receipt.input_channel,
                existing_receipt.input_revision,
                existing_receipt.value_digest,
            )
        ):
            return AdoptionResult(
                existing_receipt.operation_id,
                True,
                True,
                status="already_adopted",
                rule_execution_revision=existing_receipt.rule_execution_revision,
            )
        return AdoptionResult(operation_id, False, False, reason="候选已忽略，未提交的采用已取消。")
    op_id = operation_id
    if not op_id and committed_receipt is not None:
        op_id = committed_receipt.operation_id
    if (
        not op_id
        and existing_receipt is not None
        and rule_present
        and selected_input.matches(
            existing_receipt.input_channel,
            existing_receipt.input_revision,
            existing_receipt.value_digest,
        )
    ):
        op_id = existing_receipt.operation_id
    intent = state.adoption_intent
    if (
        operation_id
        and intent
        and intent.get("operation_id") == operation_id
        and not (
            selected_input.matches(
                intent.get("input_channel"),
                intent.get("input_revision"),
                intent.get("value_digest"),
            )
        )
    ):
        return AdoptionResult(operation_id, False, False, reason="操作 ID 已绑定其他采用输入。")
    if (
        not op_id
        and intent
        and selected_input.matches(
            intent.get("input_channel"), intent.get("input_revision"), intent.get("value_digest")
        )
    ):
        op_id = str(intent.get("operation_id", ""))
    op_id = op_id or uuid.uuid4().hex
    if existing_receipt is not None and existing_receipt.operation_id == op_id:
        if not selected_input.matches(
            existing_receipt.input_channel,
            existing_receipt.input_revision,
            existing_receipt.value_digest,
        ):
            return AdoptionResult(op_id, False, False, reason="操作 ID 已绑定其他采用输入。")
        # 同一操作 ID 只返回既有结果；重复双击/重开恢复不重复建规则或计费。
        return AdoptionResult(
            op_id,
            True,
            True,
            status="already_adopted",
            rule_execution_revision=existing_receipt.rule_execution_revision,
        )
    intent = {
        "operation_id": op_id,
        "candidate_id": candidate_id,
        "language": language,
        "input_channel": selected_input.channel,
        "input_revision": selected_input.revision,
        "value_digest": value_digest,
    }
    rule_key = (source, language)

    def _transform(document: BookGlossaryDocument) -> BookGlossaryDocument:
        if rule_transform is not None:
            # 调用方保留实体归属/读音证据等既有词表语义，采用顺序仍由这里统一。
            updated = rule_transform(document)
        else:
            entities = upsert_alias_rule(
                document.entities,
                source=source,
                target=target,
                language=language,
                origin=ORIGIN_CANDIDATE_ADOPTION,
                candidate_id=candidate_id,
                operation_id=op_id,
            )
            updated = document.with_entities(entities)
        found = find_alias_rule(updated.entities, source, language)
        if found is None or found[1].target != target:
            raise BookStateConflict("候选变换结果与采用值不一致")
        old = find_alias_rule(document.entities, source, language)
        retired = (old[1].target,) if old and old[1].target != target else ()
        variants = tuple(
            dict.fromkeys((*(old[1].target_variants if old else ()), *found[1].target_variants))
        )
        variants = tuple(value for value in variants if value not in (*retired, target))
        from .book_state_mutation import merge_alias_replacement

        updated = replace(
            updated,
            entities=tuple(
                replace(
                    entity,
                    rules=tuple(
                        merge_alias_replacement(
                            old[1] if old else None,
                            replace(
                                rule,
                                candidate_id=candidate_id,
                                operation_id=op_id,
                                origin=ORIGIN_CANDIDATE_ADOPTION,
                                target_variants=variants,
                                retired_targets=tuple(
                                    dict.fromkeys(
                                        (
                                            *(old[1].retired_targets if old else ()),
                                            *retired,
                                            *rule.retired_targets,
                                        )
                                    )
                                ),
                            ),
                        )
                        if rule.key == rule_key
                        else rule
                        for rule in entity.rules
                    ),
                )
                for entity in updated.entities
            ),
        )
        old = find_alias_rule(document.entities, source, language)
        retired = (old[1].target,) if old and old[1].target != target else ()
        from .book_state_mutation import with_pending_change

        updated = with_pending_change(
            updated,
            pending
            or PendingSyncChange(
                rule_key=f"{source}\x1f{language}",
                language=language,
                retired_targets=retired,
            ),
        )
        consistency = updated.consistency
        receipts = dict(consistency.unacknowledged_candidate_adoptions)
        receipts[op_id] = AdoptionReceiptRef(
            operation_id=op_id,
            candidate_id=candidate_id,
            language=language,
            candidate_revision=selected_input.revision,
            input_channel=selected_input.channel,
            rule_execution_revision=document.consistency.execution_revision
            + int(document.execution_digest() != updated.execution_digest()),
            value_digest=value_digest,
            rule_keys=(f"{rule_key[0]}\x1f{rule_key[1]}",),
        )
        consistency = replace(consistency, unacknowledged_candidate_adoptions=receipts)
        if pending is not None:
            consistency = consistency.merge_pending(pending)
        return replace(updated, consistency=consistency)

    mutation = BookStateMutation(books, runtime)
    try:
        # Keep suggestion refreshes out from input validation through rule publication.
        with book_lock(candidates.candidates_path):
            current = candidates.checked_latest(expected)
            current_candidate = next(
                (item for item in current.candidates if item.id == candidate_id), None
            )
            if (
                current_candidate is None
                or current_candidate.source != source
                or current_candidate.needs_reassociation
                or current_candidate.status != candidate.status
                or current_candidate.state_for(language) != state
            ):
                return AdoptionResult(
                    op_id, False, False, reason="候选草稿或建议已更新，请刷新后重新确认采用。"
                )
            prepared = replace(
                current,
                candidates=tuple(
                    item.with_adoption_intent(language, intent) if item.id == candidate_id else item
                    for item in current.candidates
                ),
                document_revision=current.document_revision + 1,
            )
            candidates.publish_locked(prepared)
            if committed_receipt is not None and committed_receipt.operation_id == op_id:
                from .book_state_mutation import BookMutationResult

                result = BookMutationResult(
                    document=book_document, operation_id=op_id, changed=False
                )
            else:
                result = mutation.commit(
                    _transform,
                    previous_snapshot_digest=previous_snapshot_digest,
                    expected_revision=book_document.revision,
                    require_runtime=True,
                )
    except BookStateConflict as exc:
        return AdoptionResult(op_id, False, False, reason=str(exc))

    execution_revision = (
        committed_receipt.rule_execution_revision
        if committed_receipt is not None and committed_receipt.operation_id == op_id
        else result.document.consistency.execution_revision
    )
    receipt = AdoptionReceipt(
        operation_id=op_id,
        candidate_id=candidate_id,
        language=language,
        input_revision=selected_input.revision,
        input_channel=selected_input.channel,
        value_digest=value_digest,
        rule_keys=(f"{rule_key[0]}\x1f{rule_key[1]}",),
        rule_execution_revision=execution_revision,
        status="committed",
    )
    try:
        with book_lock(candidates.candidates_path):
            current = candidates.load()
            if current is None:
                raise ValueError(candidates.unsupported_error or candidates.corrupt_error)
            candidates.publish_locked(  # noqa: SLF001 - 同一书籍锁内条件发布
                replace(
                    current,
                    candidates=tuple(
                        _with_committed_receipt(item, receipt) if item.id == candidate_id else item
                        for item in current.candidates
                    ),
                    document_revision=current.document_revision + 1,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 规则已提交，候选回执待恢复
        logger.error("规则已采用，候选状态待恢复 (operation=%s): %s", op_id, exc)
        return AdoptionResult(
            op_id,
            True,
            False,
            status="candidate_pending",
            reason=f"规则已采用，候选状态待恢复：{exc}",
            rule_execution_revision=result.document.consistency.execution_revision,
        )

    _clear_book_receipt(books, runtime, op_id, result.document.revision)
    return AdoptionResult(
        op_id,
        True,
        True,
        status="adopted",
        rule_execution_revision=result.document.consistency.execution_revision,
    )


def _clear_book_receipt(
    books: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
    operation_id: str,
    expected_revision: int,
) -> None:
    def _transform(document: BookGlossaryDocument) -> BookGlossaryDocument:
        receipts = {
            key: value
            for key, value in document.consistency.unacknowledged_candidate_adoptions.items()
            if key != operation_id
        }
        return replace(
            document,
            consistency=replace(document.consistency, unacknowledged_candidate_adoptions=receipts),
        )

    try:
        BookStateMutation(books, runtime).commit(_transform, expected_revision=expected_revision)
    except Exception as exc:  # noqa: BLE001 - 重开按操作 ID 继续清理
        logger.warning("清理候选采用回执失败，重开将继续: %s", exc)


def reconcile_adoption_receipts(
    candidates: CandidateStore,
    books: BookGlossaryStore,
    runtime: BookRuntimeStore | None,
) -> int:
    """补齐权威采用回执后清理书籍记录；保留后来草稿及其采用意图。"""
    document = books.load()
    candidate_document = candidates.load()
    if document is None or candidate_document is None:
        return 0
    confirmed_ids: set[str] = set()
    superseded: set[str] = set()
    recovered: list[str] = []
    with book_lock(candidates.candidates_path):
        current = candidates.load()
        if current is None:
            return 0
        confirmed_ids = {
            state.adoption_receipt.operation_id
            for candidate in current.candidates
            for state in candidate.language_states.values()
            # Early schema-2 writers omitted status on the final receipt.
            # Explicit intent/prepared statuses are never proof of adoption.
            if state.adoption_receipt is not None
            and state.adoption_receipt.status in ("", "committed")
        }
        items = list(current.candidates)
        for ref in document.consistency.unacknowledged_candidate_adoptions.values():
            if ref.operation_id in confirmed_ids:
                continue
            for index, candidate in enumerate(items):
                if candidate.id != ref.candidate_id or not ref.language:
                    continue
                state = candidate.state_for(ref.language)
                if state.adoption_receipt and (
                    state.adoption_receipt.rule_execution_revision > ref.rule_execution_revision
                    or (
                        (state.adoption_receipt.input_channel or "draft")
                        == (ref.input_channel or "draft")
                        and state.adoption_receipt.input_revision > ref.candidate_revision
                    )
                ):
                    newer = state.adoption_receipt
                    # Both the old book-side receipt and the newer, durably
                    # committed candidate receipt prove completed adoptions.
                    # A later draft/intent alone is never sufficient evidence.
                    if (
                        newer.status == "committed"
                        and newer.candidate_id == ref.candidate_id
                        and newer.language == ref.language
                        and newer.rule_execution_revision >= ref.rule_execution_revision
                    ):
                        superseded.add(ref.operation_id)
                    break
                receipt = AdoptionReceipt(
                    operation_id=ref.operation_id,
                    candidate_id=ref.candidate_id,
                    language=ref.language,
                    input_revision=ref.candidate_revision,
                    input_channel=ref.input_channel,
                    value_digest=ref.value_digest,
                    rule_keys=ref.rule_keys,
                    rule_execution_revision=ref.rule_execution_revision,
                    status="committed",
                )
                items[index] = _with_committed_receipt(candidate, receipt)
                recovered.append(ref.operation_id)
                break
        if recovered:
            candidates.publish_locked(
                replace(
                    current,
                    candidates=tuple(items),
                    document_revision=current.document_revision + 1,
                )
            )
    stale = [
        key
        for key in document.consistency.unacknowledged_candidate_adoptions
        if key in confirmed_ids or key in recovered or key in superseded
    ]
    for operation_id in stale:
        _clear_book_receipt(books, runtime, operation_id, document.revision)
        document = books.load()
        if document is None:
            break
    return len(stale)
