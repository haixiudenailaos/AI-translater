"""S3-4/S3-5：行例外、继承补修与术语组撤销/重做集成测试。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from src.application.book_registry import BookRegistry
from src.application.term_consistency import (
    PlanRow,
    build_term_consistency_plan,
    row_rule_key,
)
from src.application.term_group_undo import (
    DIRECTION_REDO,
    DIRECTION_UNDO,
    redo_term_change_group,
    undo_term_change_group,
)
from src.application.term_policy_sets import (
    build_exception_candidates,
    build_inherited_repair_preview,
    confirm_inherited_rule_repair,
    publish_row_exceptions,
)
from src.application.term_sync_history import (
    KIND_GROUP_REDO,
    KIND_GROUP_UNDO,
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import TranslationDocument
from src.application.translation_protocol_capabilities import (
    HUNYUAN_MT_CAPABILITIES,
    SILICONFLOW_CAPABILITIES,
    capabilities_from_api,
    default_protocol_for_selection,
)
from src.domain.book_consistency import ConsistencyState
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule


def _context(tmp_path, *, enabled: bool = True):
    registry = BookRegistry(tmp_path / "books")
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    document = BookGlossaryDocument(
        book_id=context.book_id,
        entities=(
            BookEntity(
                id="e1",
                label="Alice",
                rules=(BookAliasRule("Alice", "爱丽丝", "zh"), BookAliasRule("Bob", "鲍勃", "zh")),
            ),
        ),
        consistency=ConsistencyState(enabled=enabled),
    )
    context.glossary_store().save(document)
    return context


def _rule(source: str, target: str, *, language: str = "zh") -> GlossaryRule:
    return GlossaryRule(source=source, target=target, target_language=language)


def _row(index: int, source: str, target: str, *, language: str = "zh", manual: bool = False):
    return PlanRow(
        index=index,
        row_id=f"row-{index}",
        source=source,
        target=target,
        manual=manual,
        language=language,
    )


# ── 请求格式（S2-2） ─────────────────────────


def test_default_protocol_follows_provider_and_dedicated_model():
    assert default_protocol_for_selection("deepseek", "deepseek-chat") == "deepseek_chat"
    assert (
        default_protocol_for_selection("siliconflow", "deepseek-ai/DeepSeek-V3.2")
        == "siliconflow_chat"
    )
    assert default_protocol_for_selection("siliconflow", "tencent/Hunyuan-MT-7B") == "hunyuan_mt"
    assert default_protocol_for_selection("openai_compatible", "custom") == "openai_chat"
    assert default_protocol_for_selection("mystery", "x") == "unknown"


def test_explicit_protocol_config_overrides_api_class_default():
    class _Api:
        translation_capabilities = SILICONFLOW_CAPABILITIES

    # 显式声明优先：SiliconFlow 上的 Hunyuan-MT 必须能被表达成专用格式。
    assert (
        capabilities_from_api(_Api(), {"translation_protocol": "hunyuan_mt"})
        is HUNYUAN_MT_CAPABILITIES
    )
    # 未显式声明时沿用适配器声明。
    assert capabilities_from_api(_Api(), {}) is SILICONFLOW_CAPABILITIES


# ── 行例外（S3-4） ─────────────────────────


def test_planner_protected_and_stale_exception_are_reported():
    rules = [_rule("Alice", "爱丽丝")]
    rows = [_row(0, "Alice arrived.", "艾丽斯来了。")]
    key = row_rule_key("row-0", rules[0], "艾丽斯来了。")
    protected = build_term_consistency_plan(
        book_id="b", language="zh", rows=rows, rules=rules, protected={key}
    )
    assert protected.protected_indices == (0,)
    assert not protected.patches and not protected.retranslation_indices

    stale = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice arrived.", "换了别的译法。")],
        rules=rules,
        exceptions={key},
    )
    assert not stale.patches
    assert any(item.state == "stale_exception" for item in stale.review_items)


def test_exception_key_changes_when_rule_value_changes():
    rows = [_row(0, "Alice arrived.", "艾丽斯来了。")]
    first = row_rule_key("row-0", _rule("Alice", "爱丽丝"), rows[0].target)
    second = row_rule_key("row-0", _rule("Alice", "爱丽丝丝"), rows[0].target)
    assert first != second


def test_build_exception_candidates_only_lists_violations():
    rules = [_rule("Alice", "爱丽丝")]
    candidates = build_exception_candidates(
        [_row(0, "Alice arrived.", "艾丽斯来了。"), _row(1, "Alice left.", "爱丽丝走了。")],
        rules,
        language="zh",
    )
    assert [item.index for item in candidates] == [0]


def test_publish_row_exceptions_persists_immutable_set(tmp_path):
    context = _context(tmp_path)
    store = context.glossary_store()
    runtime = context.runtime_store()
    rules = [_rule("Alice", "爱丽丝")]
    candidates = build_exception_candidates(
        [_row(0, "Alice arrived.", "艾丽斯来了。")], rules, language="zh"
    )
    result = publish_row_exceptions(
        store=store, runtime=runtime, keys=[item.key for item in candidates], require_enabled=True
    )
    assert result.committed
    document = store.load()
    assert document is not None
    assert document.consistency.row_term_exceptions_ref == result.set_ref
    assert runtime.load_immutable_set(result.set_ref) == frozenset({candidates[0].key})


def test_publish_row_exceptions_requires_enabled_mode(tmp_path):
    context = _context(tmp_path, enabled=False)
    result = publish_row_exceptions(
        store=context.glossary_store(),
        runtime=context.runtime_store(),
        keys=["row-0\x1fAlice\x1fzh"],
        require_enabled=True,
    )
    assert not result.committed


# ── 按继承规则补修（S3-4） ─────────────────────


def test_inherited_repair_preview_skips_overridden_rules():
    inherited = [_rule("Alice", "爱丽丝"), _rule("Bob", "鲍勃")]
    rows = [_row(0, "Alice and Bob.", "艾丽斯和鲍勃。")]
    preview = build_inherited_repair_preview(
        language="zh",
        rows=rows,
        book_rules=[_rule("Bob", "鲍勃")],
        inherited_rules=inherited,
        mode_enabled=True,
    )
    assert [item.source_term for item in preview.candidates] == ["Alice"]
    assert preview.row_count == 1
    assert preview.mode_enabled


def test_confirm_inherited_repair_releases_policy_and_records_pending(tmp_path):
    context = _context(tmp_path)
    store = context.glossary_store()
    runtime = context.runtime_store()
    store.save(store.load().with_entities(()))
    rules = [_rule("Alice", "爱丽丝")]
    rows = [_row(0, "Alice arrived.", "艾丽斯来了。")]
    policy_key = row_rule_key("row-0", rules[0], "艾丽斯来了。")
    policy_ref = runtime.publish_immutable_set("policy", [policy_key])
    store.save(
        replace(
            store.load(),
            consistency=replace(store.load().consistency, forward_only_policies_ref=policy_ref),
        )
    )
    preview = build_inherited_repair_preview(
        language="zh",
        rows=rows,
        book_rules=(),
        inherited_rules=rules,
        policies={policy_key},
        mode_enabled=True,
    )
    assert preview.policy_keys == (policy_key,)
    result = confirm_inherited_rule_repair(
        store=store, runtime=runtime, preview=preview, current_inherited_rules=lambda: rules
    )
    assert result.committed
    assert result.released_policy_keys == (policy_key,)
    assert result.pending_keys == ("Alice\x1fzh",)
    document = store.load()
    assert document is not None
    assert "Alice\x1fzh" in document.consistency.pending_sync_changes
    # 保护全部解除后不应留下空引用。
    assert document.consistency.forward_only_policies_ref == ""


def test_confirm_inherited_repair_refuses_without_runtime(tmp_path):
    context = _context(tmp_path)
    preview = build_inherited_repair_preview(
        language="zh",
        rows=[_row(0, "Alice arrived.", "艾丽斯来了。")],
        book_rules=(),
        inherited_rules=[_rule("Alice", "爱丽丝")],
    )
    result = confirm_inherited_rule_repair(
        store=context.glossary_store(),
        runtime=None,
        preview=preview,
        current_inherited_rules=lambda: [_rule("Alice", "爱丽丝")],
    )
    assert not result.committed


# ── 术语组撤销/重做（S3-5） ────────────────────


def _document_with_history(tmp_path):
    document = TranslationDocument()
    document.replace(["Alice arrived.", "Bob left."], ["爱丽丝来了。", "鲍勃走了。"])
    history = TermSyncHistory(tmp_path / "history")
    entry = TermChangeGroupEntry(
        group_id="group-1",
        created_at="2026-12-03T00:00:00+00:00",
        status="committed",
        rule_keys=("Alice\x1fzh", "Bob\x1fzh"),
        rule_changes=(
            ("Alice", "zh", "艾丽斯", "爱丽丝"),
            ("Bob", "zh", "波布", "鲍勃"),
        ),
        edited_rows=(
            MetadataRowChange(
                row_id=document.row(0).row_id,
                index=0,
                before_target="艾丽斯来了。",
                after_target="爱丽丝来了。",
                rule_keys=("Alice\x1fzh",),
            ),
        ),
        propagated_rows=(
            MetadataRowChange(
                row_id=document.row(1).row_id,
                index=1,
                before_target="波布走了。",
                after_target="鲍勃走了。",
                rule_keys=("Bob\x1fzh",),
            ),
        ),
        source_language="zh",
    )
    history.record_group(entry)
    return document, history, entry


def test_group_undo_and_redo_restore_rows_and_rules(tmp_path):
    context = _context(tmp_path)
    store = context.glossary_store()
    runtime = context.runtime_store()
    document, history, entry = _document_with_history(tmp_path)

    undo = undo_term_change_group(
        document=document, entry=entry, store=store, runtime=runtime, history=history
    )
    assert undo.applied_rows == 2
    assert undo.restored_rules == 2
    assert document.row(0).target == "艾丽斯来了。"
    assert document.row(1).target == "波布走了。"
    saved = store.load()
    assert saved is not None
    assert (
        next(rule for rule in saved.confirmed_rules() if rule.source == "Alice").target == "艾丽斯"
    )
    assert history.latest_undoable_group() is None
    assert history.latest_redoable_group() is not None

    redo = redo_term_change_group(
        document=document, entry=entry, store=store, runtime=runtime, history=history
    )
    assert redo.applied_rows == 2
    assert document.row(0).target == "爱丽丝来了。"
    assert document.row(1).target == "鲍勃走了。"
    assert history.latest_redoable_group() is None
    # 重做成功后该组重新变为可撤销。
    assert history.latest_undoable_group() is not None


def test_group_undo_keeps_later_edits_and_reports_conflict(tmp_path):
    context = _context(tmp_path)
    document, history, entry = _document_with_history(tmp_path)
    document.update_target(1, "用户后来改的行。", manually_edited=True)
    result = undo_term_change_group(
        document=document,
        entry=entry,
        store=context.glossary_store(),
        runtime=context.runtime_store(),
        history=history,
    )
    assert result.applied_rows == 1
    assert result.conflict_rows == 1
    assert document.row(1).target == "用户后来改的行。"
    assert not result.fully_applied
    assert "冲突 1 行" in result.status_text(DIRECTION_UNDO)


def test_group_history_tracks_undo_and_redo_kinds(tmp_path):
    document, history, entry = _document_with_history(tmp_path)
    entry = replace(entry, rule_changes=())
    history.record_group(entry)
    undo_term_change_group(document=document, entry=entry, history=history)
    redo_entry = history.latest_redoable_group()
    assert redo_entry is not None and redo_entry.related_group_id == entry.group_id
    result = redo_term_change_group(document=document, entry=redo_entry, history=history)
    kinds = [item.get("kind") for item in history._entries]
    assert KIND_GROUP_UNDO in kinds
    assert KIND_GROUP_REDO in kinds
    assert result.succeeded
    assert "重做" in result.status_text(DIRECTION_REDO)


def test_group_undo_without_recorded_values_reports_reason(tmp_path):
    document, history, entry = _document_with_history(tmp_path)
    legacy = replace(entry, edited_rows=(), propagated_rows=(), rule_changes=())
    result = undo_term_change_group(document=document, entry=legacy, history=history)
    assert not result.succeeded
    assert result.reason


def test_editor_autosave_respects_book_write_lease(tmp_path):
    """主编辑器写正文前取得写占用；队列任务持锁时给出可见保存失败原因。"""
    from pathlib import Path

    from src.application.book_write_lease import BookWriteLeaseService
    from src.ui.main_window import _LazyTextFileWriter

    class _Handler:
        def write_file(self, path: str, content: str) -> str:
            Path(path).write_text(content, encoding="utf-8")
            return "ok"

    class _Service:
        def get(self) -> _Handler:
            return _Handler()

    target = tmp_path / "out.txt"
    writer = _LazyTextFileWriter(_Service())
    service = BookWriteLeaseService()
    lease = service.acquire(target, "队列任务 t1")
    try:
        with pytest.raises(OSError) as excinfo:
            writer.write_file(str(target), "内容")
        assert "写入" in str(excinfo.value)
    finally:
        lease.release()
    assert writer.write_file(str(target), "内容") == "ok"
    assert target.read_text(encoding="utf-8") == "内容"
