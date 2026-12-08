"""Round-seven repairs: snapshot pins, referenced check results, block-wise inverse, aliases, notices."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import BookStateMutation
from src.application.term_check_cache import save_check
from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.application.term_rule_changes import prepare_rule_transition
from src.application.term_sync_history import TermSyncHistory
from src.application.translation_document import RowSeed, TranslationDocument
from src.application.translation_language_annotation import (
    AnnotationSnapshot,
    SparseAnnotationSnapshot,
    annotate_language,
    invert_language_annotation_blocks,
)
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.infrastructure.book_runtime_store import BookRuntimeStore, RuntimeStoreError
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder
from tests import test_term_consistency_acceptance_repairs as acceptance
from tests.test_term_guidance_repairs_2026_12_06 import patch_window


@pytest.fixture
def book(tmp_path):
    yield from acceptance.book.__wrapped__(tmp_path)


# ── §4.3.1 有效规则快照的准备凭证 ─────────────────────────────


def test_imported_snapshot_is_pinned_until_the_reference_is_published(tmp_path):
    runtime = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        encoded = CanonicalRuleEncoder().encode((GlossaryRule("Alice", "New", "en"),))
        pins: list[str] = []
        node, digest = runtime.import_encoded_snapshot(encoded, pins=pins)
        assert digest == node.digest == encoded.digest
        assert len(pins) == 1
        token = pins[0]
        assert token.startswith("request-import-")
        assert token in runtime.list_prepare_tokens(kind="rule_snapshot")
        # 维护线程恰好落在“写节点”和“发布 JSON 引用”之间：准备凭证是根。
        assert runtime.gc() == 0
        assert runtime.resolve_snapshot(node.digest, verify=True)
        runtime.delete_prepare_token(token)
        assert runtime.gc() == 1
        with pytest.raises(RuntimeStoreError):
            runtime.resolve_snapshot(node.digest, verify=True)
    finally:
        runtime.close()


def test_rule_transition_pin_survives_gc_before_json_publication(book):
    _context, store, runtime = book
    pins: list[str] = []
    current = store.load()
    updated = prepare_rule_transition(
        current,
        current.with_entities(
            (BookEntity(id="alice", label="Alice", rules=(BookAliasRule("Alice", "New", "en"),)),)
        ),
        global_rules=(),
        runtime=runtime,
        pins=pins,
    )
    ref = updated.consistency.last_observed_effective_rules_ref
    assert ref and len(pins) == 1
    runtime.gc()
    assert runtime.resolve_snapshot(ref, verify=True)
    for token in pins:
        runtime.delete_prepare_token(token)
    runtime.gc()
    with pytest.raises(RuntimeStoreError):
        runtime.resolve_snapshot(ref, verify=True)


def test_commit_scope_releases_imported_snapshot_pins(book):
    _context, store, runtime = book
    result = BookStateMutation(store, runtime).commit(
        lambda doc: prepare_rule_transition(
            doc,
            doc.with_entities(
                (
                    BookEntity(
                        id="alice", label="Alice", rules=(BookAliasRule("Alice", "New", "en"),)
                    ),
                )
            ),
            global_rules=(),
            runtime=runtime,
        )
    )
    ref = result.document.consistency.last_observed_effective_rules_ref
    assert ref
    assert not [token for token in runtime.list_prepare_tokens() if "import" in token]
    assert runtime.resolve_snapshot(ref, verify=True)


def test_global_observation_releases_its_snapshot_pin_after_publication(book):
    context, store, runtime = book
    window = acceptance.window(book)
    window.config_manager = SimpleNamespace(
        get_glossary=lambda: {
            "terms": [{"source": "Global", "target": "G", "target_language": "en"}]
        },
        get_app_config=lambda: {"target_language": "en"},
        glossary_load_error="",
    )
    window._ensure_term_storage_writable = lambda: None
    window._observe_global_glossary(context)
    state = store.load().consistency
    assert state.last_observed_effective_rules_ref
    assert runtime.resolve_snapshot(state.last_observed_effective_rules_ref, verify=True)
    assert not [token for token in runtime.list_prepare_tokens() if "import" in token]


# ── §8.3 完成检查结果的引用不得被裁剪 ─────────────────────────


def test_completed_check_pruning_keeps_the_referenced_result(tmp_path):
    runtime = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        header = json.dumps({"signature": "s"})
        for index in range(6):
            runtime.save_completed_check(
                f"k{index}",
                "sig",
                header,
                [("review_pending_indices", 0, "[]")],
                keep_keys=("k0",),
            )
        assert runtime.completed_check("k0") is not None
        assert runtime.completed_check("k1") is None
        assert runtime.completed_check("k5") is not None
        # 没有再声明引用时，k0 回到普通裁剪规则。
        runtime.save_completed_check("k6", "sig", header, [("review_pending_indices", 0, "[]")])
        assert runtime.completed_check("k0") is None
    finally:
        runtime.close()


def test_save_check_forwards_referenced_keys_to_the_store():
    plan = build_term_consistency_plan(
        book_id="book",
        language="en",
        rows=(PlanRow(0, "r", "Alice", "Old", language="en"),),
        rules=(GlossaryRule("Alice", "New", "en"),),
    )
    runtime = SimpleNamespace()
    recorded: dict[str, object] = {}

    def record(*args, **kwargs):
        recorded.update(kwargs)

    runtime.save_completed_check = record
    save_check(cast(BookRuntimeStore, runtime), "key", plan, keep_refs=("check:old", "not-a-ref"))
    assert list(cast(list[str], recorded["keep_keys"])) == ["old"]


# ── §5.6 大范围语言标注逆操作按块处理 ─────────────────────────


def test_annotation_rows_stream_block_by_block_and_honour_cancellation(tmp_path):
    document = TranslationDocument()
    document.replace([f"S{i}" for i in range(700)], [f"T{i}" for i in range(700)])
    history = TermSyncHistory(tmp_path)
    result = annotate_language(document, history, range(700), "en")
    header = history.latest_undoable_annotation_header()
    assert header is not None and header.get("rows_ref")
    assert [row.row_id for row in history.iter_annotation_rows(header)] == [
        change.row_id for change in result.rows
    ]
    with pytest.raises(RuntimeError):
        list(history.iter_annotation_rows(header, cancelled=lambda: True))


def test_block_inverse_on_sparse_snapshot_covers_exactly_the_journal_rows(tmp_path):
    document = TranslationDocument()
    document.replace([f"S{i}" for i in range(1000)], [f"T{i}" for i in range(1000)])
    history = TermSyncHistory(tmp_path)
    annotate_language(document, history, range(0, 1000, 2), "en")
    header = history.latest_undoable_annotation_header()
    assert header is not None
    journal = list(history.iter_annotation_rows(header))
    frozen = {}
    for change in journal:
        index = document.find_row_index(change.row_id)
        row = document.row(index)
        frozen[index] = (row.source, row.target, document.row_seed(index))
    result = invert_language_annotation_blocks(
        SparseAnnotationSnapshot(frozen, document.row_count),
        history,
        header,
        kind="metadata_undo",
        prepare_only=True,
    )
    assert len(result.rows) == 500 and result.conflicts == 0
    assert {change.index for change in result.rows} == set(frozen)


def test_large_inverse_job_never_freezes_the_whole_book(book, monkeypatch):
    context, _store, _runtime = book
    window, _plan = patch_window(book, 900)
    window._document.replace(
        [f"S{i}" for i in range(900)],
        [f"T{i}" for i in range(900)],
        seeds=tuple(RowSeed(f"r{i}") for i in range(900)),
    )
    history = window._term_sync_history()
    assert history is not None
    assert history.directory == context.history_dir
    result = annotate_language(window._document, history, range(0, 900, 2), "en")
    assert len(result.rows) == 450
    header = history.latest_undoable_annotation_header()
    assert header is not None and header.get("rows_ref")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("逆操作不得复制整本书的冻结快照")

    monkeypatch.setattr(AnnotationSnapshot, "__init__", forbidden)
    identity = window._metadata_action_context()
    assert identity is not None
    window._start_metadata_annotation_job(identity, (), "", False, inverse_kind="metadata_undo")
    window.root.pump_until(lambda: not window._metadata_annotation_active)
    assert [window._document.row(i).target_language for i in range(900)] == [""] * 900
    assert [window._document.row(i).metadata_revision for i in range(0, 900, 2)] == [2] * 450
    assert [window._document.row(i).metadata_revision for i in range(1, 900, 2)] == [0] * 450


# ── 译文路径别名冲突可见 ──────────────────────────────────────


def test_target_alias_reassignment_is_reported_and_queryable(tmp_path, caplog):
    registry = BookRegistry(tmp_path / "books")
    first = registry.resolve_or_create("txt", source_path=tmp_path / "a.txt")
    target = tmp_path / "out.txt"
    registry.associate_target(first.book_id, target)
    found = registry.find_by_target(target)
    assert found is not None and found.book_id == first.book_id
    second = registry.resolve_or_create("txt", source_path=tmp_path / "b.txt")
    with caplog.at_level(logging.WARNING, logger="src.application.book_registry"):
        registry.associate_target(second.book_id, target)
    assert "译文路径别名改记" in caplog.text
    found = registry.find_by_target(target)
    assert found is not None and found.book_id == second.book_id


# ── 副本/升级提示跨提交与重开保留 ─────────────────────────────


def test_migration_notices_survive_state_commits_and_reload(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    store = context.glossary_store()
    runtime = context.runtime_store()
    try:
        notice = "已作为新书副本导入：保留正式规则，清空原书模式/待办/费用与行身份。"
        store.save(BookGlossaryDocument(book_id=context.book_id, migration_warnings=(notice,)))
        result = BookStateMutation(store, runtime).commit(
            lambda doc: replace(doc, consistency=replace(doc.consistency, enabled=True))
        )
        assert result.document.migration_warnings == (notice,)
        reloaded = store.load()
        assert reloaded is not None
        assert reloaded.migration_warnings == (notice,)
        assert reloaded.with_entities(()).migration_warnings == (notice,)
        assert reloaded.with_consistency(reloaded.consistency).migration_warnings == (notice,)
    finally:
        runtime.close()
