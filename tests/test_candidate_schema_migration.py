#!/usr/bin/env python3
"""候选 schema 1→2、人工状态保留与采用回执（总体方案 §7.3）。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from src.application.book_registry import BookRegistry
from src.application.candidate_confirmation import adopt_candidate
from src.application.candidate_store import CandidateStore
from src.domain.term_candidate import (
    CANDIDATE_SCHEMA_VERSION,
    CANDIDATE_STATUS_CONFIRMED,
    DRAFT_ORIGIN_LEGACY_UNKNOWN,
    AdoptionReceipt,
    CandidateDocument,
    TermCandidate,
    UnsupportedCandidateVersion,
)
from src.infrastructure.book_runtime_store import BookRuntimeStore


def _candidate(**overrides) -> TermCandidate:
    base = TermCandidate(id="c1", source="Alice", status="pending")
    return replace(base, **overrides)


def _legacy_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "source_fingerprint": "fp",
        "extractor_version": 1,
        "truncated_count": 0,
        "languages": ["zh"],
        "suggestion_language": "zh",
        "candidates": [
            {
                "id": "c1",
                "source": "Alice",
                "frequency": 3,
                "first_position": 0,
                "last_position": 30,
                "chapter_counts": {"ch1": 3},
                "snippets": ["Alice arrived."],
                "signals": ["mixed_script_run"],
                "status": "pending",
                "suggested_target": "艾丽斯",
                "suggestion_evidence_count": 2,
                "confirmed_languages": [],
            }
        ],
    }


def test_schema1_migrates_to_draft_without_faking_ai_source():
    document = CandidateDocument.from_dict(_legacy_payload())
    assert document.schema_version == CANDIDATE_SCHEMA_VERSION == 2
    assert document.document_revision == 0
    candidate = document.candidates[0]
    state = candidate.state_for("zh")
    assert state.draft_target == "艾丽斯"
    assert state.draft_origin == DRAFT_ORIGIN_LEGACY_UNKNOWN
    assert state.ai_original is None
    payload = document.to_dict()
    assert payload["schema_version"] == 2
    assert "document_revision" in payload
    assert payload["candidates"][0]["language_states"]["zh"]["draft_target"] == "艾丽斯"


def test_future_schema_is_read_only(tmp_path):
    path = tmp_path / "term_candidates.json"
    path.write_text(json.dumps({"schema_version": 99, "candidates": []}), encoding="utf-8")
    with pytest.raises(UnsupportedCandidateVersion):
        CandidateDocument.from_dict({"schema_version": 99, "candidates": []})
    store = CandidateStore(tmp_path)
    assert store.load() is None
    assert store.unsupported_error
    assert not store.corrupt_error
    # 只读：不能重扫覆盖未知版本。
    assert not path.exists() or "99" in path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        store.save(CandidateDocument(candidates=(_candidate(),)))


def test_draft_null_and_explicit_empty_are_distinct():
    candidate = _candidate()
    assert candidate.draft_for("zh") is None
    candidate = candidate.with_draft("zh", "", origin="user")
    assert candidate.draft_for("zh") == ""
    assert candidate.effective_target_for("zh") == ""
    candidate = candidate.with_draft("zh", "爱丽丝", origin="user")
    assert candidate.draft_for("zh") == "爱丽丝"
    assert candidate.state_for("zh").draft_revision == 2


def test_merge_rebuild_preserves_drafts_receipts_and_ids():
    receipt = AdoptionReceipt(operation_id="op1", candidate_id="c1", language="zh")
    candidate = _candidate().with_draft("zh", "爱丽丝", origin="user")
    candidate = candidate.with_adoption_receipt("zh", receipt)
    stored = CandidateDocument(
        source_fingerprint="fp",
        candidates=(candidate,),
        suggestion_language="zh",
        document_revision=4,
    )
    fresh = CandidateDocument(
        source_fingerprint="fp",
        candidates=(_candidate(id="new-id", frequency=9),),
        suggestion_language="zh",
    )
    merged = stored.merge_rebuild(fresh)
    kept = merged.candidates[0]
    assert kept.id == "c1"
    assert kept.frequency == 9
    assert kept.draft_for("zh") == "爱丽丝"
    assert kept.state_for("zh").adoption_receipt.operation_id == "op1"


def test_without_suggestions_keeps_human_draft_and_receipt():
    receipt = AdoptionReceipt(operation_id="op1", candidate_id="c1", language="zh")
    candidate = _candidate().with_draft("zh", "爱丽丝", origin="user")
    candidate = candidate.with_adoption_receipt("zh", receipt)
    document = CandidateDocument(source_fingerprint="fp", candidates=(candidate,))
    cleared = document.without_suggestions()
    kept = cleared.candidates[0]
    assert kept.draft_for("zh") == "爱丽丝"
    assert kept.state_for("zh").adoption_receipt.operation_id == "op1"


def test_store_backs_up_schema1_before_upgrade(tmp_path):
    store = CandidateStore(tmp_path)
    store.candidates_path.write_text(
        json.dumps(_legacy_payload(), ensure_ascii=False), encoding="utf-8"
    )
    document = store.load()
    assert document is not None
    store.save(document)
    backup = tmp_path / "format_backups" / "term_candidates.schema1.json"
    assert backup.exists()
    rewritten = json.loads(store.candidates_path.read_text(encoding="utf-8"))
    assert rewritten["schema_version"] == 2


def test_adopt_candidate_publishes_rule_receipt_and_clears_book_receipt(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    books = context.glossary_store()
    runtime = BookRuntimeStore(context.runtime_db_path)
    try:
        candidate_store = CandidateStore(tmp_path / "candidates")
        document = CandidateDocument(
            source_fingerprint="fp",
            suggestion_language="zh",
            candidates=(_candidate().with_draft("zh", "爱丽丝", origin="user"),),
        )
        candidate_store.save(document)
        expected = candidate_store.load()
        assert expected is not None
        result = adopt_candidate(
            candidates=candidate_store,
            expected=expected,
            books=books,
            runtime=runtime,
            candidate_id="c1",
            language="zh",
            source="Alice",
            target="爱丽丝",
        )
        assert result.rule_committed and result.candidate_updated
        book_document = books.load()
        assert book_document is not None
        assert book_document.confirmed_rules()[0].target == "爱丽丝"
        assert not book_document.consistency.unacknowledged_candidate_adoptions
        updated = candidate_store.load()
        assert updated is not None
        kept = updated.candidates[0]
        assert kept.status == CANDIDATE_STATUS_CONFIRMED
        assert kept.state_for("zh").adoption_receipt.operation_id == result.operation_id
        assert kept.state_for("zh").adoption_intent is None

        # 同操作 ID 重复采用：只补状态，不重复建规则。
        again = adopt_candidate(
            candidates=candidate_store,
            expected=updated,
            books=books,
            runtime=runtime,
            candidate_id="c1",
            language="zh",
            source="Alice",
            target="爱丽丝",
            operation_id=result.operation_id,
        )
        assert again.status == "already_adopted"
        assert len(books.load().confirmed_rules()) == 1
    finally:
        runtime.close()


def test_adopt_candidate_keeps_caller_rule_transform_semantics(tmp_path):
    """§7.3：采用顺序由用例负责，实体归属等既有语义由调用方补丁保留。"""
    from src.application.book_state_mutation import find_alias_rule
    from src.domain.book_glossary import BookAliasRule, BookEntity

    registry = BookRegistry(tmp_path / "books2")
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    books = context.glossary_store()
    runtime = BookRuntimeStore(context.runtime_db_path)
    try:
        candidate_store = CandidateStore(tmp_path / "candidates2")
        candidate_store.save(
            CandidateDocument(
                source_fingerprint="fp",
                suggestion_language="zh",
                candidates=(_candidate(),),
            )
        )

        def transform(document):
            rule = BookAliasRule("Alice", "爱丽丝", "zh", status="confirmed", candidate_id="c1")
            entity = BookEntity(id="e1", label="Alice", category="person", rules=(rule,))
            return replace(document, entities=(entity,))

        result = adopt_candidate(
            candidates=candidate_store,
            expected=candidate_store.load(),
            books=books,
            runtime=runtime,
            candidate_id="c1",
            language="zh",
            source="Alice",
            target="爱丽丝",
            rule_transform=transform,
        )
        assert result.rule_committed and result.candidate_updated
        book = books.load()
        assert book is not None
        located = find_alias_rule(book.entities, "Alice", "zh")
        assert located is not None and located[0].category == "person"
        assert not book.consistency.unacknowledged_candidate_adoptions
    finally:
        runtime.close()


def test_reconcile_adoption_receipts_clears_only_confirmed_operations(tmp_path):
    """规则已提交、候选回执在重开后补齐，随后才清书籍未确认回执。"""
    from src.application.book_state_mutation import BookStateMutation
    from src.application.candidate_confirmation import reconcile_adoption_receipts
    from src.domain.book_consistency import AdoptionReceiptRef

    registry = BookRegistry(tmp_path / "books3")
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    books = context.glossary_store()
    runtime = BookRuntimeStore(context.runtime_db_path)
    try:
        candidate_store = CandidateStore(tmp_path / "candidates3")
        receipt = AdoptionReceipt(operation_id="op1", candidate_id="c1", language="zh")
        candidate_store.save(
            CandidateDocument(candidates=(_candidate().with_adoption_receipt("zh", receipt),))
        )
        BookStateMutation(books, runtime).commit(
            lambda doc: replace(
                doc,
                consistency=replace(
                    doc.consistency,
                    unacknowledged_candidate_adoptions={
                        "op1": AdoptionReceiptRef(operation_id="op1", candidate_id="c1"),
                        "op2": AdoptionReceiptRef(operation_id="op2", candidate_id="c2"),
                    },
                ),
            )
        )
        assert reconcile_adoption_receipts(candidate_store, books, runtime) == 1
        remaining = books.load().consistency.unacknowledged_candidate_adoptions
        assert set(remaining) == {"op2"}
    finally:
        runtime.close()
