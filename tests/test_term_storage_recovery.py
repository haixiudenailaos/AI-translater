#!/usr/bin/env python3
"""阶段一：保存协调器、格式迁移、恢复与兼容导出测试。"""

from __future__ import annotations

import json

import pytest

from src.application.book_format_migration import (
    BookFormatMigration,
    iter_json_array,
    iter_legacy_usage_rows,
)
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator, load_row_seeds
from src.application.document_state_store import DocumentStateStore
from src.application.translation_document import TranslationDocument
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument


def _context(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    return registry.resolve_or_create("clipboard", clipboard_source="Alice")


def test_save_coordinator_writes_rows_usage_and_manifest(tmp_path):
    context = _context(tmp_path)
    coordinator = BookSaveCoordinator(context)
    try:
        document = TranslationDocument()
        document.replace(["Alice", "Bob"], ["艾丽斯", "鲍勃"])
        rows = document.metadata_snapshot([0, 1])
        token = "tok-1"
        coordinator.prepare(token)
        assert coordinator.pending_manifest_token() == token
        outcome = coordinator.commit(
            save_token=token,
            generation=document.version,
            target_lines=("艾丽斯", "鲍勃"),
            row_payload=rows,
            usage_payload=(
                (
                    document.row(0).row_id,
                    "zh",
                    "batch-1",
                    "digest-1",
                    1,
                    ("Alice",),
                ),
            ),
            batch_payload=(("batch-1", "run", 1, 1, "digest-1", "zh", "openai_chat", "exec"),),
        )
        assert outcome.rows_written == 2
        assert outcome.manifest_published
        manifest = DocumentStateStore(context.state_path).load()
        assert manifest is not None
        assert manifest.save_token == token
        assert manifest.pending_save_token == ""
        assert manifest.row_count == 2
        assert coordinator.verify_reopen(("艾丽斯", "鲍勃"))
        assert not coordinator.verify_reopen(("艾丽斯", "变化"))

        seeds = load_row_seeds(context, ["Alice", "Bob"], ["艾丽斯", "鲍勃"])
        assert seeds[0].row_id == document.row(0).row_id
        # 内容不吻合：不搬用元数据。
        mismatched = load_row_seeds(context, ["Alice", "Bob"], ["别的", "鲍勃"])
        assert mismatched[0].language == ""
    finally:
        coordinator.close()


def test_migration_backup_inspect_restore(tmp_path):
    context = _context(tmp_path)
    store = context.glossary_store()
    store.save(
        BookGlossaryDocument(
            book_id=context.book_id,
            entities=(
                BookEntity(
                    id="e1",
                    label="Alice",
                    rules=(BookAliasRule("Alice", "艾丽斯", "zh"),),
                ),
            ),
        )
    )
    migration = BookFormatMigration(context)
    upgrade_id = migration.create_upgrade_backup(label="schema")
    previews = migration.inspect_recovery()
    assert any(item.backup_id == upgrade_id and item.restorable for item in previews)

    # 破坏当前规则后恢复。
    store.save(BookGlossaryDocument(book_id=context.book_id))
    assert not store.load().confirmed_rules()
    result = migration.restore_backup(upgrade_id)
    assert result.restored
    restored = store.load()
    assert restored is not None and restored.confirmed_rules()[0].target == "艾丽斯"
    assert (context.backups_dir / result.recovery_snapshot).exists()


def test_export_legacy_copy_is_independent_and_schema1(tmp_path):
    context = _context(tmp_path)
    context.glossary_store().save(
        BookGlossaryDocument(
            book_id=context.book_id,
            entities=(
                BookEntity(id="e1", label="Alice", rules=(BookAliasRule("Alice", "艾丽斯", "zh"),)),
            ),
        )
    )
    migration = BookFormatMigration(context)
    destination = tmp_path / "legacy"
    result = migration.export_legacy_copy(
        destination,
        project_id="0123456789abcdef",
        source_text="Alice",
        target_text="艾丽斯",
    )
    glossary = json.loads(result.glossary_path.read_text(encoding="utf-8"))
    assert glossary["schema_version"] == 1
    assert "consistency" not in glossary
    project = json.loads(result.project_path.read_text(encoding="utf-8"))
    assert project["schema_version"] == 2
    assert "book_id" not in project
    # canonical 不被修改。
    canonical = context.glossary_store().load()
    assert canonical is not None and canonical.schema_version == 2
    with pytest.raises(ValueError):
        migration.export_legacy_copy(context.directory, project_id="0123456789abcdef")


def test_external_preview_and_import_goes_through_rule_commit(tmp_path):
    context = _context(tmp_path)
    external = tmp_path / "external.book_glossary.json"
    external.write_text(
        json.dumps(
            BookGlossaryDocument(
                book_id="other",
                entities=(
                    BookEntity(
                        id="x", label="Alice", rules=(BookAliasRule("Alice", "爱丽丝", "zh"),)
                    ),
                ),
            ).to_dict(),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    migration = BookFormatMigration(context)
    preview = migration.preview_external_changes(external)
    assert preview.glossary_readable and preview.has_differences
    assert not migration.import_external_changes(external, accept=False).applied
    result = migration.import_external_changes(external, runtime=None, accept=True)
    assert not result.applied
    with context.runtime_store() as runtime:
        result = migration.import_external_changes(external, runtime=runtime, accept=True)
    assert result.applied
    document = context.glossary_store().load()
    assert document is not None
    assert document.confirmed_rules()[0].target == "爱丽丝"
    assert document.consistency.requires_full_check
    assert document.consistency.pending_sync_changes
    assert document.consistency.last_observed_effective_rules_ref


def test_runtime_db_backup_includes_uncheckpointed_wal_frames(tmp_path):
    """§4.1/§4.4：分叉备份必须包含 WAL 中已提交的数据，不能只搬主库。"""
    import sqlite3

    from src.application.book_registry import _backup_runtime_db_consistent

    source = tmp_path / "live.sqlite3"
    writer = sqlite3.connect(str(source), isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE t(value TEXT)")
        writer.execute("INSERT INTO t VALUES('committed')")
        assert (tmp_path / "live.sqlite3-wal").exists()

        backup = tmp_path / "backup.sqlite3"
        _backup_runtime_db_consistent(source, backup)
        with sqlite3.connect(str(backup)) as reader:
            assert reader.execute("SELECT value FROM t").fetchall() == [("committed",)]
    finally:
        writer.close()


def test_schema1_glossary_is_backed_up_before_schema2_save(tmp_path):
    """§4.5：schema 1→2 落盘前必须先把旧规则与有效备份复制到独立目录。"""
    from src.application.book_glossary_store import BookGlossaryStore

    path = tmp_path / "book_glossary.json"
    legacy = {
        "schema_version": 1,
        "book_id": "book-1",
        "revision": 0,
        "entities": [
            {
                "id": "e1",
                "category": "term",
                "label": "Alice",
                "rules": [
                    {"source": "Alice", "target": "艾丽斯", "target_language": "zh"},
                ],
            }
        ],
    }
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
    store = BookGlossaryStore.for_directory(tmp_path)
    document = store.load()
    assert document is not None and document.schema_version == 2

    store.save(document)
    manifests = sorted((tmp_path / "format_backups").glob("glossary_schema1_*/upgrade.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["book_id"] == "book-1"
    assert manifest["schema_version"] == 1
    assert "book_glossary.json" in manifest["files"]
    assert (manifests[0].parent / "book_glossary.json").exists()
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == 2

    # 已是 schema 2 的日常保存不再重复生成升级备份。
    store.save(store.load())
    assert len(list((tmp_path / "format_backups").glob("glossary_schema1_*"))) == 1


def test_row_seed_restore_requires_matching_database_uuid(tmp_path):
    """§4.4：清单/运行库 UUID 不符时不得搬用另一本库的逐行元数据。"""
    from src.infrastructure.book_runtime_store import BookRuntimeStore

    context = _context(tmp_path)
    coordinator = BookSaveCoordinator(context)
    document = TranslationDocument()
    try:
        document.replace(["Alice"], ["艾丽斯"])
        coordinator.commit(
            save_token="tok-uuid",
            generation=1,
            target_lines=("艾丽斯",),
            row_payload=document.metadata_snapshot([0]),
        )
        seeds = load_row_seeds(context, ["Alice"], ["艾丽斯"])
        assert seeds[0].row_id == document.row(0).row_id
    finally:
        coordinator.close()

    for suffix in ("", "-wal", "-shm"):
        target = context.runtime_db_path.with_name(context.runtime_db_path.name + suffix)
        target.unlink(missing_ok=True)
    BookRuntimeStore(context.runtime_db_path).close()
    from src.application.book_save_coordinator import BookRecoveryError

    with pytest.raises(BookRecoveryError, match="UUID"):
        load_row_seeds(context, ["Alice"], ["艾丽斯"])


def test_streaming_json_array_reader(tmp_path):
    array_path = tmp_path / "array.json"
    array_path.write_text('[{"index": 1}, {"index": 2}, {"index": 3}]', encoding="utf-8")
    assert [item["index"] for item in iter_json_array(array_path, chunk_size=5)] == [1, 2, 3]  # type: ignore[index]
    legacy = tmp_path / "term_rule_usage.json"
    legacy.write_text(
        json.dumps({"source_fingerprint": "fp", "rows": [{"index": 1, "language": "zh"}]}),
        encoding="utf-8",
    )
    assert list(iter_legacy_usage_rows(legacy)) == [{"index": 1, "language": "zh"}]
    legacy.write_text(json.dumps([{"index": 1, "language": "zh"}]), encoding="utf-8")
    assert list(iter_legacy_usage_rows(legacy)) == [{"index": 1, "language": "zh"}]


def test_legacy_object_streams_rows_and_fingerprint_after_array(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from src.application.book_format_migration import legacy_usage_fingerprint

    legacy = tmp_path / "term_rule_usage.json"
    payload = {
        "extra": {"rows": [{"index": -1}]},
        "rows": [{"index": i, "language": "en", "target": "x" * 100} for i in range(2000)],
        "source_fingerprint": "verified",
    }
    legacy.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        type(legacy), "read_text", Mock(side_effect=AssertionError("whole-file read"))
    )
    assert legacy_usage_fingerprint(legacy) == "verified"
    assert [row["index"] for row in iter_legacy_usage_rows(legacy)] == list(range(2000))


def test_format_publication_cannot_revert_pending_save_token(tmp_path, monkeypatch):
    """术语/格式发布与保存准备并发时不得覆盖刚登记的 pending 凭证。

    两个写入者都会读改写 document_state.json；若发布方在读取旧清单后整体
    写回，保存方刚写入的 pending_save_token 会被清空，下一次保存会被误判为
    “书籍清单已在外部变化”。
    """
    import threading

    from src.application.format_receipts import _publish_manifest_receipt

    context = _context(tmp_path)
    store = DocumentStateStore(context.state_path)
    read_done = threading.Event()
    release = threading.Event()
    original_load = DocumentStateStore.load

    def slow_load(self):
        manifest = original_load(self)
        if threading.current_thread().name == "publisher":
            read_done.set()
            assert release.wait(5)
        return manifest

    monkeypatch.setattr(DocumentStateStore, "load", slow_load)
    errors = []

    def publish():
        try:
            _publish_manifest_receipt(
                context.directory,
                {
                    "published_format": "book_glossary.json",
                    "published_schema": 2,
                    "published_digest": "digest",
                },
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def prepare():
        with store.lock():
            latest = store.load()
            assert latest is not None
            store.mark_pending(latest, "pending-token")

    publisher = threading.Thread(target=publish, name="publisher")
    saver = threading.Thread(target=prepare, name="save")
    publisher.start()
    assert read_done.wait(5)
    saver.start()
    release.set()
    publisher.join(5)
    saver.join(5)

    assert not errors
    assert not publisher.is_alive() and not saver.is_alive()
    final = store.load()
    assert final is not None
    assert final.pending_save_token == "pending-token"
    assert final.published_format == "book_glossary.json"


def test_save_failure_pause_reason_is_recoverable_but_capacity_is_not():
    """保存失败诊断可被成功保存/完整检查清除；容量与计费诊断必须保留。"""
    from src.domain.book_consistency import sync_pause_reason

    save_failure = (
        "未写入正文：无法登记术语保存凭证，请修复后重试："
        "书籍清单已在外部变化，请重新打开核验后保存"
    )
    assert sync_pause_reason(save_failure, "") == ""
    metadata_failure = "正文已保存，术语元数据未保存：运行库不可用"
    assert sync_pause_reason(metadata_failure, "") == ""
    capacity = (
        "本书术语数据约 400 MiB（保守级 384 MiB）：已暂停付费重译，仅执行免费本地复检与待办登记。"
    )
    assert sync_pause_reason(capacity, "") == capacity
    assert sync_pause_reason("interrupted", "已启用，暂无可用规则") == "已启用，暂无可用规则"
    assert sync_pause_reason("", "已启用，暂无可用规则") == "已启用，暂无可用规则"
