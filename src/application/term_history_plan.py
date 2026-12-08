"""Production rolling history planner; SQLite progress is resumable by frozen input signature."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, TypedDict, cast

from ..domain.glossary import GlossaryRule, normalize_target_language, select_glossary_rules
from ..infrastructure.book_runtime_store import BookRuntimeStore
from ..infrastructure.term_snapshot_codec import (
    CanonicalRuleEncoder,
    apply_delta,
    content_digest,
    decompress_content,
    join_fragments,
    restore_fragments,
)
from .term_cancellation import check_cancelled, checked_items, text_digest, update_text_digest
from .term_consistency import PlanRow, TermConsistencyPlan, build_term_consistency_plan
from .term_edit_evidence import LocalEditEvidence

logger = logging.getLogger(__name__)


class _HistoryEvidenceChunk(TypedDict):
    changed: list[str]
    rows: list[tuple[str, dict[str, Any]]]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HistoryPlanResult:
    plan: TermConsistencyPlan
    timings: Mapping[str, float]
    nodes_checked: int = 0
    full_nodes: int = 0
    delta_nodes: int = 0


def build_history_plan(
    *,
    book_id: str,
    language: str,
    rows: Sequence[PlanRow],
    rules: Sequence[GlossaryRule],
    check_rules: Sequence[GlossaryRule] | None = None,
    runtime_path: Path | None,
    runtime_store: BookRuntimeStore | None = None,
    retired_targets: Mapping[tuple[str, str], Sequence[str]] | None = None,
    exceptions: frozenset[str] = frozenset(),
    protected: frozenset[str] = frozenset(),
    allow_manual_patches: bool = False,
    budget_seconds: float = 30.0,
    started_at: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    keep_check_refs: Sequence[str] = (),
) -> HistoryPlanResult:
    check_cancelled(cancelled)
    started = started_at if started_at is not None else time.perf_counter()
    language = normalize_target_language(language)
    rules = select_glossary_rules(rules, language)
    if check_rules is not None:
        check_rules = select_glossary_rules(check_rules, language)
    relevant_keys = {rule.key for rule in (*rules, *(check_rules or ()))}
    retired_targets = {
        key: value for key, value in (retired_targets or {}).items() if key in relevant_keys
    }
    parts = language.split("-") if language else []
    binding_languages = (*("-".join(parts[:n]) for n in range(len(parts), 0, -1)), "")
    by_id = {
        row.row_id: row
        for row in checked_items(rows, cancelled)
        if normalize_target_language(row.language) == language
    }
    # Includes all input identity/text/language/policy/metadata, never a UI dropdown guess.
    hasher = hashlib.sha256()
    hasher.update(b"term-history-sparse-evidence-v7\x00")
    hasher.update(
        json.dumps(
            [
                book_id,
                language,
                [
                    (
                        r.source,
                        r.target,
                        r.target_language,
                        r.target_match_mode.value,
                        r.target_variants,
                    )
                    for r in rules
                ],
                sorted(exceptions),
                sorted(protected),
                allow_manual_patches,
                None if check_rules is None else CanonicalRuleEncoder().encode(check_rules).digest,
                sorted((str(k), list(v)) for k, v in (retired_targets or {}).items()),
            ],
            ensure_ascii=False,
        ).encode()
    )
    for r in checked_items(rows, cancelled):
        update_text_digest(
            hasher,
            json.dumps(
                [
                    r.row_id,
                    r.source,
                    r.target,
                    r.language,
                    r.manual,
                    r.metadata_revision,
                    r.edit_revision,
                ],
                ensure_ascii=False,
            ),
            cancelled,
        )
    signature = hasher.hexdigest()
    freeze_s = time.perf_counter() - started
    if runtime_store is not None:
        signature = _sha(
            signature
            + runtime_store.history_stamp()
            + LocalEditEvidence(runtime_store, book_id).stamp()
        )
    elif runtime_path is not None:
        with BookRuntimeStore(runtime_path, cache_kib=8192) as stamp_reader:
            signature = _sha(
                signature
                + stamp_reader.history_stamp()
                + LocalEditEvidence(stamp_reader, book_id).stamp()
            )
    from .term_check_cache import load_check, save_check

    cache_key = f"history-{signature}"
    if runtime_store is not None:
        cached = load_check(runtime_store, f"check:{cache_key}")
        check_cancelled(cancelled)
        if cached is not None and cached.history_complete:
            return HistoryPlanResult(
                cached,
                {
                    "freeze_s": freeze_s,
                    "history_s": 0.0,
                    "matching_s": 0.0,
                    "total_s": time.perf_counter() - started,
                    "reused": 1.0,
                },
            )
    current = CanonicalRuleEncoder().encode(rules).fragments
    current_keys = {rule.source: rule.key for rule in rules}
    row_retired: dict[str, dict[tuple[str, str], tuple[str, ...]]] = {}
    known: set[str] = set()
    changed: set[int] = set()
    removed: set[str] = set()
    unknown: set[str] = set()
    all_usage: set[str] = set()
    fragments: dict[tuple[str, str], bytes] = {}
    decoder = CanonicalRuleEncoder()
    head = ""
    nodes = full = delta = 0

    @lru_cache(maxsize=4096)
    def evidence_sha(text: str) -> str:
        return text_digest(text, cancelled)

    @lru_cache(maxsize=4096)
    def old_spellings(fragment: bytes) -> tuple[str, ...]:
        value = json.loads(fragment)
        return (value["target"], *value.get("target_variants", []))

    history_started = time.perf_counter()
    complete = True
    if runtime_store is not None or runtime_path is not None:
        context = (
            nullcontext(runtime_store)
            if runtime_store is not None
            else BookRuntimeStore(cast(Path, runtime_path), cache_kib=8192)
        )
        with context as runtime:
            local_edits = LocalEditEvidence(runtime, book_id)
            # One book writer; each bounded query releases its lock before CPU work.
            all_usage = {
                by_id[row_id].row_id
                for row_id in checked_items(runtime.iter_usage_row_ids(language), cancelled)
                if row_id in by_id
            }
            cursor, previously_complete = runtime.history_position(signature)
            resume_token = f"history-row-resume-{signature}"
            resume = runtime.get_prepare_token(resume_token) or {}
            resume_seq = int(cast(int, resume.get("seq", 0)))
            resume_count = int(cast(int, resume.get("count", 0)))
            resume_chunk = int(cast(int, resume.get("chunk", 0)))

            def consume(row_id: str, evidence: Mapping[str, Any]) -> None:
                if row_id not in by_id:
                    return
                row_id = by_id[row_id].row_id
                if evidence.get("unknown"):
                    removed.add(row_id)
                    return
                known.add(row_id)
                if evidence.get("changed"):
                    changed.add(by_id[row_id].index)
                for source, target_language, targets in evidence.get("retired", []):
                    row_retired.setdefault(row_id, {})[(source, target_language)] = tuple(targets)

            stored_evidence = (
                runtime.history_evidence(signature, max(cursor, resume_seq))
                if cursor or resume_seq
                else ()
            )
            for _chunk, saved_evidence in checked_items(stored_evidence, cancelled):
                chunk_evidence = cast(_HistoryEvidenceChunk, saved_evidence)
                for row_id in checked_items(chunk_evidence["changed"], cancelled):
                    if row_id in by_id:
                        known.add(row_id)
                        changed.add(by_id[row_id].index)
                for member_id, member in checked_items(chunk_evidence["rows"], cancelled):
                    consume(member_id, member)
            if cursor:
                known.update(
                    row_id
                    for row_id in checked_items(
                        runtime.iter_checked_usage_row_ids(language, cursor), cancelled
                    )
                    if row_id in by_id
                )
            pending: list[tuple[str, str]] = []

            def flush_evidence(
                seq: int,
                node_chunk: int,
                changed_ids: list[str],
                rows_with_evidence: list[tuple[str, dict[str, object]]],
            ) -> None:
                payload = {"changed": changed_ids, "rows": rows_with_evidence}
                pending.append(
                    (f"@{seq:020d}:{node_chunk:08d}", json.dumps(payload, ensure_ascii=False))
                )
                changed_ids.clear()
                rows_with_evidence.clear()

            complete = previously_complete
            if not previously_complete:
                complete = True
                usage_stream = runtime.iter_history_usage(
                    language, cursor, include_current_row_index=False
                )
                usage_item = next(usage_stream, None)
                for seq, node in runtime.iter_snapshot_nodes(cursor):
                    if cancelled is not None and cancelled():
                        raise RuntimeError("术语检查已停止")
                    if time.perf_counter() - started >= max(
                        0.0, budget_seconds - min(1.5, len(rows) / 80000)
                    ):
                        complete = False
                        break
                    valid = True
                    try:
                        if node.is_full:
                            fragments = dict(
                                decoder.encode_json(
                                    decompress_content(node).decode("utf-8")
                                ).fragments
                            )
                            full += 1
                        elif node.base_digest == head:
                            fragments = apply_delta(fragments, node.payload)
                            delta += 1
                        else:
                            fragments, _ = restore_fragments(node.base_digest, runtime)
                            fragments = apply_delta(fragments, node.payload)
                            delta += 1
                        payload = join_fragments(fragments)
                        if (
                            content_digest(payload) != node.digest
                            or len(payload) != node.content_length
                        ):
                            raise ValueError("历史快照校验失败")
                        head = node.digest
                    except Exception:
                        valid = False
                        head = ""
                        fragments = {}
                    nodes += 1
                    node_evidence: list[tuple[str, dict[str, object]]] = []
                    node_changed: list[str] = []
                    node_chunk = resume_chunk if seq == resume_seq else 0
                    node_rows = 0
                    initial_valid: list[tuple[str, dict[str, object]]] = []
                    interrupted = False

                    while usage_item is not None and int(usage_item[0]["snapshot_seq"]) == seq:
                        if node_rows and node_rows % 256 == 0:
                            if cancelled is not None and cancelled():
                                usage_stream.close()
                                raise RuntimeError("术语检查已停止")
                            if time.perf_counter() - started >= max(
                                0.0, budget_seconds - min(1.5, len(rows) / 80000)
                            ):
                                complete = False
                                interrupted = True
                                break
                        record, hit_keys = usage_item
                        usage_item = next(usage_stream, None)
                        node_rows += 1
                        if seq == resume_seq and node_rows <= resume_count:
                            continue
                        row_id = str(record["row_id"])
                        row = by_id.get(row_id)
                        if row is None:
                            continue
                        row_id = row.row_id
                        evidence: dict[str, object] = {"retired": [], "changed": False}
                        if not valid or (
                            (
                                row.language != record["language"]
                                or row.metadata_revision != record["metadata_revision"]
                                or row.edit_revision != record["edit_revision"]
                                or evidence_sha(row.source) != record["source_sha"]
                                or evidence_sha(row.target) != record["target_sha"]
                            )
                            and not local_edits.matches(record, row)
                        ):
                            evidence["unknown"] = True
                        else:
                            targets: list[tuple[str, str, list[str]]] = []
                            for source in checked_items(hit_keys, cancelled):
                                old = next(
                                    (
                                        fragments[(source, binding)]
                                        for binding in binding_languages
                                        if (source, binding) in fragments
                                    ),
                                    None,
                                )
                                key = current_keys.get(source)
                                new = current.get(key) if key is not None else None
                                if old != new:
                                    evidence["changed"] = True
                                    if old is not None and new is not None:
                                        present = [
                                            spelling
                                            for spelling in old_spellings(old)
                                            if spelling and spelling in row.target
                                        ]
                                        if present and key is not None:
                                            targets.append((source, key[1], present))
                                    elif old is not None:
                                        evidence["unknown"] = True
                            evidence["retired"] = targets
                        consume(row_id, evidence)
                        if evidence.get("unknown") or evidence.get("retired"):
                            node_evidence.append((row_id, evidence))
                        elif evidence.get("changed"):
                            node_changed.append(row_id)
                        elif node_rows > 256 or seq == resume_seq:
                            # Shared snapshots may own an entire book. Persist exact
                            # checked row IDs so a mid-node resume never guesses them.
                            node_evidence.append((row_id, evidence))
                        else:
                            initial_valid.append((row_id, evidence))
                        if node_rows == 256:
                            node_evidence.extend(initial_valid)
                            initial_valid.clear()
                        if len(node_changed) + len(node_evidence) >= 512:
                            flush_evidence(seq, node_chunk, node_changed, node_evidence)
                            node_chunk += 1
                    if interrupted:
                        node_evidence.extend(initial_valid)
                    if node_changed or node_evidence:
                        flush_evidence(seq, node_chunk, node_changed, node_evidence)
                        node_chunk += 1
                    if interrupted:
                        # Include the initial valid rows too: they have no sparse
                        # evidence on the fast ten-row dispatch path.
                        runtime.save_history_progress(signature, cursor, False, pending)
                        pending.clear()
                        runtime.put_prepare_token(
                            resume_token,
                            "free_history_resume",
                            {
                                "seq": seq,
                                "count": node_rows,
                                "chunk": node_chunk,
                            },
                        )
                        break
                    cursor = seq
                    if seq == resume_seq:
                        runtime.delete_prepare_token(resume_token)
                        resume_seq = resume_count = resume_chunk = 0
                    # Free-check progress may safely replay after a crash. Bound its
                    # FULL commits by evidence chunks, not the 32-node codec depth:
                    # a checkpoint after every 320 rows otherwise dominates the
                    # 100-rule/10-second gate on Windows. At most 256 small chunks
                    # remain pending, independently of full/delta chain boundaries.
                    if len(pending) >= 256:
                        runtime.save_history_progress(signature, cursor, False, pending)
                        pending.clear()
                usage_stream.close()
                local_edits.flush()
                if cancelled is not None and cancelled():
                    raise RuntimeError("术语检查已停止")
                runtime.save_history_progress(signature, cursor, complete, pending)
            unknown = (all_usage - known) | removed
            complete = complete and not unknown
    del fragments
    known.clear()
    all_usage.clear()
    history_s = time.perf_counter() - history_started
    scan_started = time.perf_counter()
    plan = build_term_consistency_plan(
        book_id=book_id,
        language=language,
        rows=rows,
        rules=rules if check_rules is None else check_rules,
        retired_targets=retired_targets,
        row_retired_targets=row_retired,
        history_unknown=unknown,
        input_signature=signature,
        exceptions=exceptions,
        protected=protected,
        allow_manual_patches=allow_manual_patches,
        cancelled=cancelled,
    )
    summary = dict(plan.summary)
    summary.update(historical_indices=len(changed), history_unknown_indices=len(unknown))
    plan = replace(
        plan,
        signature=signature,
        history_complete=complete,
        historical_indices=tuple(sorted(changed)),
        history_unknown_indices=tuple(sorted(by_id[x].index for x in unknown if x in by_id)),
        summary=summary,
    )
    if check_rules is not None:
        from .term_consistency import rule_execution_digest

        plan = replace(plan, rules_digest=rule_execution_digest(rules))
    if complete and runtime_store is not None:
        check_cancelled(cancelled)
        try:
            save_check(runtime_store, cache_key, plan, keep_refs=keep_check_refs)
        except Exception:
            # The completed result remains valid even when its optional cache
            # cannot be published (for example at the enhancement capacity cap).
            logger.warning("完成检查缓存发布失败，将在下次检查时重新计算", exc_info=True)
    return HistoryPlanResult(
        plan,
        {
            "freeze_s": freeze_s,
            "history_s": history_s,
            "matching_s": time.perf_counter() - scan_started,
            "total_s": time.perf_counter() - started,
        },
        nodes,
        full,
        delta,
    )
