#!/usr/bin/env python3
"""阶段一：身份、格式与增量保存基础测试（总体方案 §4、§9.2 场景 6/19/28–33）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.application.book_glossary_store import (
    BookGlossaryStore,
    BookGlossaryVersionError,
)
from src.application.book_registry import (
    BookIdentityConflict,
    BookRegistry,
)
from src.application.book_state_mutation import (
    ORIGIN_USER_EDIT,
    BookStateConflict,
    BookStateMutation,
    merge_term_change,
)
from src.application.document_state_store import (
    DocumentStateManifest,
    DocumentStateStore,
    ManifestTooLargeError,
)
from src.application.feature_availability import (
    FeatureAvailability,
    FeatureLevel,
)
from src.domain.book_consistency import ConsistencyState, PendingSyncChange
from src.domain.book_glossary import (
    BookAliasRule,
    BookEntity,
    BookGlossaryDocument,
)
from src.domain.glossary import GlossaryRule
from src.infrastructure.book_runtime_store import (
    BatchRecord,
    BookRuntimeStore,
    RowMetadata,
    UsageRecord,
)
from src.infrastructure.term_snapshot_codec import (
    CanonicalRuleEncoder,
    SnapshotRevisionCache,
    build_snapshot_node,
    content_digest,
    restore_fragments,
)


def _rule(source: str, target: str, language: str = "zh") -> GlossaryRule:
    return GlossaryRule(source=source, target=target, target_language=language)


def _entity(source: str, target: str) -> BookEntity:
    return BookEntity(
        id=f"ent-{source}",
        label=source,
        rules=(
            BookAliasRule(
                source=source, target=target, target_language="zh", origin=ORIGIN_USER_EDIT
            ),
        ),
    )


# ── 格式与状态 ─────────────────────────────


def test_schema1_upgrades_to_schema2_and_keeps_entities():
    legacy = {
        "schema_version": 1,
        "book_id": "abc",
        "revision": 3,
        "entities": [_entity("Alice", "艾丽斯").to_dict()],
    }
    document = BookGlossaryDocument.from_dict(legacy)
    assert document.schema_version == 2
    assert document.book_id == "abc"
    assert document.revision == 3
    # 术语一致性默认开启：旧版 schema 升级后同样启用。
    assert document.consistency.enabled is True
    assert document.entities[0].rules[0].target == "艾丽斯"
    assert "schema 1" in document.migration_warnings[0]
    assert document.to_dict()["schema_version"] == 2
    assert "consistency" in document.to_dict()


def test_future_schema_is_read_only_not_corruption():
    store_dir = Path(__file__).parent / "_tmp_schema"
    store_dir.mkdir(exist_ok=True)
    path = store_dir / "book_glossary.json"
    path.write_text(
        json.dumps({"schema_version": 9, "book_id": "x", "entities": []}),
        encoding="utf-8",
    )
    try:
        store = BookGlossaryStore.for_directory(store_dir)
        assert store.load() is None
        assert store.unsupported_error
        assert not store.corrupt_error
        with pytest.raises(BookGlossaryVersionError):
            store.save(BookGlossaryDocument(book_id="x"))
    finally:
        for child in store_dir.iterdir():
            child.unlink()
        store_dir.rmdir()


def test_with_entities_preserves_consistency_and_bumps_execution_only_on_change():
    document = BookGlossaryDocument(
        book_id="b",
        consistency=ConsistencyState(enabled=True, state_revision=4, execution_revision=2),
        entities=(_entity("Alice", "艾丽斯"),),
    )
    note_only = document.with_entities(
        (
            BookEntity(
                id="ent-Alice",
                label="Alice",
                note="备注变化",
                rules=document.entities[0].rules,
            ),
        )
    )
    assert note_only.consistency.enabled is True
    assert note_only.consistency.state_revision == 5
    assert note_only.consistency.execution_revision == 2

    changed = document.with_entities((_entity("Alice", "爱丽丝"),))
    assert changed.consistency.execution_revision == 3

    consistency_only = document.with_consistency(
        ConsistencyState(enabled=False, state_revision=4, execution_revision=2)
    )
    assert consistency_only.entities == document.entities
    assert consistency_only.consistency.enabled is False


def test_state_roundtrip_pending_capacity():
    pending = PendingSyncChange(
        rule_key="Alice\u0000zh",
        language="zh",
        execution_revision=3,
        retired_targets=("艾丽斯",),
        change_group="grp",
        status="pending",
    )
    state = ConsistencyState(
        enabled=True,
        pending_sync_changes={pending.rule_key: pending},
        last_check_summary={"patched": 2},
    )
    restored = ConsistencyState.from_dict(state.to_dict())
    assert restored.enabled is True
    assert restored.pending_sync_changes[pending.rule_key].retired_targets == ("艾丽斯",)
    assert restored.last_check_summary == {"patched": 2}


def test_feature_availability_gates():
    assert FeatureAvailability().term_consistency_visible is False
    preview = FeatureAvailability(term_consistency=FeatureLevel.STORAGE_PREVIEW)
    assert preview.term_consistency_visible
    assert not preview.allows_translation_repair
    assert preview.preview_notice
    full = FeatureAvailability(term_consistency=FeatureLevel.FULL)
    assert full.allows_translation_repair and full.allows_manual_learning


# ── 身份登记 ───────────────────────────────


def test_txt_same_path_reuses_id_and_copy_creates_new_book(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    source = tmp_path / "novel.txt"
    source.write_text("hello", encoding="utf-8")
    target = tmp_path / "novel_译文.txt"
    target.write_text("", encoding="utf-8")

    first = registry.resolve_or_create("txt", source_path=source, target_path=target)
    again = registry.resolve_or_create("txt", source_path=source, target_path=target)
    assert first.book_id == again.book_id
    assert (first.directory / "book_glossary.json").exists()
    assert (first.runtime_db_path).exists()
    assert (first.state_path).exists()

    copy = tmp_path / "novel - 副本.txt"
    copy.write_text("hello", encoding="utf-8")
    second = registry.resolve_or_create("txt", source_path=copy, target_path=None)
    assert second.book_id != first.book_id


def test_clipboard_new_import_gets_new_id_and_restore_files(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    first = registry.resolve_or_create(
        "clipboard", clipboard_source="原文", clipboard_target="译文"
    )
    second = registry.resolve_or_create("clipboard", clipboard_source="原文")
    assert first.book_id != second.book_id
    assert (first.directory / "clipboard_source.txt").read_text(encoding="utf-8") == "原文"
    assert (first.directory / "clipboard_target.txt").read_text(encoding="utf-8") == "译文"


def test_epub_copy_conflict_requires_explicit_fork_or_move(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    mapping_a = tmp_path / "mapping_a"
    mapping_a.mkdir()
    original = registry.resolve_or_create(
        "epub", mapping_dir=mapping_a, source_path=tmp_path / "a.epub"
    )
    assert original.book_id

    mapping_b = tmp_path / "mapping_b"
    mapping_b.mkdir()
    (mapping_b / "book_glossary.json").write_text(
        (mapping_a / "book_glossary.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    with pytest.raises(BookIdentityConflict):
        registry.resolve_or_create("epub", mapping_dir=mapping_b)

    forked = registry.resolve_or_create("epub", mapping_dir=mapping_b, conflict_policy="fork")
    assert forked.book_id != original.book_id

    # 旧路径不再存在时才允许“移动/关联”复用原 ID。
    mapping_c = tmp_path / "mapping_c"
    mapping_c.mkdir()
    (mapping_c / "book_glossary.json").write_text(
        (mapping_a / "book_glossary.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    import shutil

    shutil.rmtree(mapping_a)
    moved = registry.resolve_or_create("epub", mapping_dir=mapping_c, conflict_policy="associate")
    assert moved.book_id == original.book_id
    assert moved.mapping_dir == mapping_c.resolve()


def test_target_alias_distinguishes_source(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    source = tmp_path / "a.txt"
    source.write_text("s", encoding="utf-8")
    book = registry.resolve_or_create("txt", source_path=source)
    target = tmp_path / "a_译文.txt"
    registry.associate_target(book.book_id, target)
    assert registry.find_by_target(target).book_id == book.book_id
    assert registry.find_by_source(target) is None


# ── 清单 ───────────────────────────────────


def test_manifest_roundtrip_and_size_limit(tmp_path):
    store = DocumentStateStore(tmp_path / "document_state.json")
    manifest = DocumentStateManifest(book_id="b", database_uuid="db")
    published = store.publish_manifest(manifest)
    assert published.size_bytes <= 64 * 1024
    loaded = store.load()
    assert loaded is not None and loaded.book_id == "b"
    huge = DocumentStateManifest(book_id="b", database_uuid="db", digest_root="x" * (70 * 1024))
    with pytest.raises(ManifestTooLargeError):
        store.publish_manifest(huge)
    assert json.loads(store.path.read_text(encoding="utf-8"))["book_id"] == "b"


# ── 快照编码 / 运行时库 ────────────────────


def test_canonical_encoding_matches_full_json_oracle():
    rules = [_rule("Alice", "艾丽斯"), _rule("Bob", "鲍勃")]
    encoder = CanonicalRuleEncoder()
    encoded = encoder.encode(rules)
    oracle = json.dumps(
        sorted(
            [
                {
                    "source": "Alice",
                    "target": "艾丽斯",
                    "target_language": "zh",
                    "target_match_mode": "auto",
                    "target_variants": [],
                },
                {
                    "source": "Bob",
                    "target": "鲍勃",
                    "target_language": "zh",
                    "target_match_mode": "auto",
                    "target_variants": [],
                },
            ],
            key=lambda item: (item["source"], item["target_language"]),
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    assert encoded.payload == oracle
    assert encoded.digest == content_digest(oracle)


def test_fragment_reuse_counts_only_changed_values():
    rules = [_rule(f"Name{i}", f"译名{i}") for i in range(1000)]
    encoder = CanonicalRuleEncoder()
    encoder.encode(rules)
    assert encoder.stats.value_encodings == 1000

    changed = [*rules[:-1], _rule("Name999", "新译名")]
    encoder.encode(changed)
    assert encoder.stats.value_encodings == 1001
    assert encoder.stats.fragment_reuses == 999
    assert encoder.stats.full_encodings == 2


def test_delta_depth_and_full_checkpoint(tmp_path):
    store = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        encoder = CanonicalRuleEncoder()
        rules = [_rule(f"Name{i}", f"译名{i}") for i in range(50)]
        previous = None
        previous_fragments = None
        head = ""
        max_depth = 0
        for batch in range(40):
            rules[0] = _rule("Name0", f"译名{batch}")
            encoded = encoder.encode(rules)
            node = build_snapshot_node(
                encoded,
                previous=previous,
                previous_fragments=previous_fragments,
                previous_full_size=store.full_compressed_size_for(head) if head else None,
            )
            store.register_snapshot_node(node)
            max_depth = max(max_depth, node.depth)
            previous = node
            head = node.digest
            previous_fragments = dict(encoded.fragments)
            assert set(store.resolve_snapshot(node.digest)) == set(rules)
        assert max_depth <= 31
        assert head
        count = store.snapshot_chain_length(head)
        assert 1 <= count <= 32
        fragments, nodes = restore_fragments(head, store)
        assert fragments
        assert nodes == count
    finally:
        store.close()


def test_runtime_store_commit_and_usage_pagination(tmp_path):
    store = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        encoded = CanonicalRuleEncoder().encode([_rule("Alice", "艾丽斯")])
        node = build_snapshot_node(encoded)
        store.register_snapshot_node(node)
        rows = [
            RowMetadata(
                row_id=f"r{i}",
                row_index=i,
                source_sha="s",
                target_sha="t",
                language="zh",
                manual=(i == 2),
                metadata_revision=1,
                generation=1,
            )
            for i in range(5)
        ]
        usage = [
            UsageRecord(
                row_id=f"r{i}",
                language="zh",
                batch_id="b1",
                rules_digest=node.digest,
                hits=("Alice",),
                generation=1,
            )
            for i in range(5)
        ]
        commit = store.save_commit(
            save_token="tok1",
            generation=1,
            output_digest="out",
            rows=rows,
            usage=usage,
            batches=(BatchRecord(batch_id="b1", snapshot_digest=node.digest),),
            snapshot_nodes=(),
        )
        assert commit.rows_written == 5
        assert store.row_count() == 5
        assert [row.row_index for row in store.iter_rows(page_size=2)] == [0, 1, 2, 3, 4]
        collected = list(store.iter_usage("zh", page_size=2))
        assert len(collected) == 5
        assert collected[0].hits == ("Alice",)
        assert store.resolve_snapshot(node.digest)[0].target == "艾丽斯"
        assert store.get_batch("b1").snapshot_digest == node.digest
        assert store.save_commit_row("tok1")["output_digest"] == "out"

        # 删除行会级联清理消费引用。
        store.save_commit(
            save_token="tok2",
            generation=2,
            output_digest="out2",
            deleted_row_ids=("r0",),
        )
        assert store.row_count() == 4
        assert all(item.row_id != "r0" for item in store.iter_usage("zh"))
    finally:
        store.close()


def test_runtime_store_rejects_batch_conflict(tmp_path):
    from src.infrastructure.book_runtime_store import SnapshotConflictError

    store = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        store.save_commit(
            save_token="t",
            generation=1,
            output_digest="o",
            batches=(BatchRecord(batch_id="b1", snapshot_digest="d1"),),
        )
        with pytest.raises(SnapshotConflictError):
            store.save_commit(
                save_token="t2",
                generation=2,
                output_digest="o",
                batches=(BatchRecord(batch_id="b1", snapshot_digest="d2"),),
            )
    finally:
        store.close()


def test_immutable_sets_and_prepare_tokens(tmp_path):
    store = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        set_id = store.publish_immutable_set("exception", ["r1", "r2"])
        assert store.publish_immutable_set("exception", ["r2", "r1"]) == set_id
        assert store.load_immutable_set(set_id) == frozenset({"r1", "r2"})
        assert list(store.iter_immutable_set(set_id, page_size=1)) == ["r1", "r2"]

        store.put_prepare_token("tok", "rule_snapshot", {"digest": "x"})
        assert store.get_prepare_token("tok")["digest"] == "x"
        assert len(store.list_prepare_tokens()) == 2
        assert store.get_prepare_token(f"set-{set_id}")
        assert "tok" in store.list_prepare_tokens()
        store.delete_prepare_token("tok")
        assert store.get_prepare_token("tok") is None
    finally:
        store.close()


def test_state_mutation_prepares_snapshot_then_publishes_json(tmp_path):
    books = tmp_path / "books"
    registry = BookRegistry(books)
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    store = context.glossary_store()
    runtime = BookRuntimeStore(context.runtime_db_path)
    try:
        mutation = BookStateMutation(store, runtime)
        result = mutation.commit(
            lambda document: merge_term_change(
                document,
                source="Alice",
                target="爱丽丝",
                language="zh",
                origin=ORIGIN_USER_EDIT,
                pending=PendingSyncChange(rule_key="Alice\u0000zh", language="zh"),
            ),
            previous_snapshot_digest=runtime.latest_committed_digest(),
            snapshot_ref_field="last_observed_effective_rules_ref",
            require_runtime=True,
        )
        assert result.changed and result.execution_changed
        assert result.snapshot_digest
        saved = store.load()
        assert saved is not None
        assert saved.confirmed_rules()[0].target == "爱丽丝"
        assert saved.consistency.last_observed_effective_rules_ref == result.snapshot_digest
        assert saved.consistency.pending_sync_changes
        assert runtime.resolve_snapshot(result.snapshot_digest)[0].target == "爱丽丝"
        assert runtime.list_prepare_tokens() == []

        with pytest.raises(BookStateConflict):
            mutation.commit(
                lambda document: document,
                expected_revision=saved.revision + 5,
            )
    finally:
        runtime.close()


def test_state_mutation_conflicting_global_edit_is_reported(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    context = registry.resolve_or_create("clipboard", clipboard_source="x")
    store = context.glossary_store()
    mutation = BookStateMutation(store, None)
    original = store.load()
    assert original is not None
    mutation.commit(
        lambda document: document.with_consistency(
            ConsistencyState(enabled=True, allow_manual_term_patches=True)
        )
    )
    with pytest.raises(BookStateConflict):
        # 用旧修订代提交：模拟并发编辑。
        mutation.commit(lambda document: document, expected_revision=original.revision)


def test_revision_cache_is_bounded():
    cache = SnapshotRevisionCache(max_entries=2, max_bytes=1024 * 1024)
    encoder = CanonicalRuleEncoder()
    for index in range(3):
        encoded = encoder.encode([_rule(f"N{index}", f"T{index}")])
        cache.put(str(index), encoded)
    assert cache.get("0") is None
    assert cache.get("2") is not None


def test_gc_keeps_snapshot_referenced_by_prepare_token(tmp_path):
    from src.infrastructure.term_snapshot_codec import build_snapshot_node

    store = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        encoded = CanonicalRuleEncoder().encode([_rule("Alice", "艾丽斯")])
        node = build_snapshot_node(encoded)
        store.register_snapshot_node(node)
        store.put_prepare_token("pending", "rule_snapshot", {"digest": node.digest})
        store.gc(max_items=100)
        assert store.resolve_node(node.digest) is not None
        store.delete_prepare_token("pending")
        store.gc(max_items=100)
        assert store.resolve_node(node.digest) is None
    finally:
        store.close()


def test_write_lease_blocks_same_output_and_allows_readers(tmp_path):
    from src.application.book_write_lease import (
        BookWriteLeaseService,
        WriteIntent,
        WriteLeaseConflict,
    )

    service = BookWriteLeaseService()
    target = tmp_path / "out.txt"
    lease = service.acquire(target, "主窗口")
    try:
        with pytest.raises(WriteLeaseConflict):
            service.acquire(target, "队列任务")
        reader = service.acquire(target, "只读查看", intent=WriteIntent.READ)
        reader.release()
        assert service.describe(target)["holder"] == "主窗口"
    finally:
        lease.release()
    # 释放后其他写入者可以获取。
    with service.acquire(target, "队列任务"):
        pass
