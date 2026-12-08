#!/usr/bin/env python3
"""阶段二/三：术语一致性计划、人工学习、语言标注与消费缓冲测试。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from src.application.glossary_edit_learning import propose_term_changes
from src.application.glossary_usage_store import PendingUsageBuffer, UsageSnapshotBuilder
from src.application.term_consistency import (
    PlanRow,
    apply_plan_patches,
    build_term_consistency_plan,
)
from src.application.term_sync_history import (
    KIND_ANNOTATION_UNDO,
    MetadataAnnotationEntry,
    MetadataRowChange,
    TermSyncHistory,
)
from src.application.translation_document import (
    LANGUAGE_SOURCE_USER_ANNOTATION,
    MetadataRevisionConflict,
    RowSeed,
    TranslationDocument,
    TranslationRow,
)
from src.application.translation_protocol_capabilities import (
    CHAT_CAPABILITIES,
    HUNYUAN_MT_CAPABILITIES,
    SILICONFLOW_CAPABILITIES,
    UNKNOWN_CAPABILITIES,
    capabilities_for_protocol,
    capabilities_from_api,
    resolve_translation_capabilities,
)
from src.domain.glossary import GlossaryRule, TargetMatchMode
from src.infrastructure.book_runtime_store import BookRuntimeStore


def _rule(
    source: str,
    target: str,
    *,
    variants: tuple[str, ...] = (),
    mode: TargetMatchMode = TargetMatchMode.AUTO,
    language: str = "zh",
) -> GlossaryRule:
    return GlossaryRule(
        source=source,
        target=target,
        target_language=language,
        target_match_mode=mode,
        target_variants=variants,
    )


def _row(index: int, source: str, target: str, **kwargs) -> PlanRow:
    return PlanRow(
        index=index,
        row_id=f"row-{index}",
        source=source,
        target=target,
        language=kwargs.pop("language", "zh"),
        manual=kwargs.pop("manual", False),
    )


# ── 计划器 ─────────────────────────────────


def test_plan_patches_machine_row_when_retired_target_unique():
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice arrived.", "艾丽斯来了。")],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    assert len(plan.patches) == 1
    patch = plan.patches[0]
    assert patch.old_fragment == "艾丽斯"
    assert patch.apply("艾丽斯来了。") == "爱丽丝来了。"
    assert plan.summary["patches"] == 1


def test_plan_manual_rows_wait_for_permission():
    row = _row(0, "Alice arrived.", "艾丽斯来了。", manual=True)
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[row],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    assert not plan.patches
    assert len(plan.manual_patch_proposals) == 1

    allowed = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[row],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
        allow_manual_patches=True,
    )
    assert len(allowed.patches) == 1


def test_plan_review_unknown_language_and_skips():
    rows = [
        _row(0, "Alice arrived.", "艾丽斯来了。"),
        _row(1, "Alice arrived.", "艾丽斯来了。", language=""),
        _row(2, "Alice arrived.", "Alice arrived.", language="en"),
        _row(3, "Alice arrived.", ""),
    ]
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=rows,
        rules=[_rule("Alice", "艾丽斯")],
    )
    # 已符合主译法的行无需修改；语言未知行待核，不能宣称全同步。
    assert not plan.is_fully_synced
    assert plan.language_unknown_indices == (1,)
    assert plan.language_skipped_indices == (2,)
    assert plan.untranslated_indices == (3,)
    assert not plan.patches and not plan.retranslation_indices


def test_plan_language_unknown_is_not_auto_patched():
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice arrived.", "艾丽斯来了。", language="")],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    assert 0 in plan.language_unknown_indices
    assert not plan.patches
    assert any(item.state == "unknown_language" for item in plan.review_items)


def test_plan_language_mismatch_is_skipped():
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice arrived.", "艾丽斯来了。", language="en")],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    assert plan.language_skipped_indices == (0,)
    assert not plan.patches


def test_plan_exception_blocks_automatic_patch():
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice arrived.", "艾丽斯来了。")],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
        exceptions={"row-0\x1fAlice\x1fzh"},
    )
    assert not plan.patches
    assert plan.exception_indices == (0,)


def test_plan_missing_rule_on_machine_row_needs_retranslation():
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice arrived.", "她来了。")],
        rules=[_rule("Alice", "爱丽丝")],
    )
    assert plan.retranslation_indices == (0,)


def test_plan_possible_state_is_review_not_retranslate():
    plan = build_term_consistency_plan(
        book_id="b",
        language="ru",
        rows=[_row(0, "Ivan arrived.", "Иван пришёл.", language="ru")],
        rules=[_rule("Ivan", "Иванов", language="ru", mode=TargetMatchMode.INFLECTED)],
    )
    assert plan.retranslation_indices == ()
    assert any(item.state != "unknown_language" for item in plan.review_items)


@pytest.mark.parametrize("details", [0, 1, 100])
def test_mixed_review_row_never_enters_whole_line_retranslation(details):
    plan = build_term_consistency_plan(
        book_id="b",
        language="en",
        rows=[_row(0, "Ann and Dan", "AnnaX walked", language="en")],
        rules=[
            _rule("Ann", "Anna", language="en", mode=TargetMatchMode.INFLECTED),
            _rule("Dan", "Daniel", language="en"),
        ],
        max_details=details,
    )
    assert plan.review_pending_indices == (0,)
    assert not plan.retranslation_indices
    assert not plan.is_fully_synced
    assert plan.summary["review_items"] == 1


@pytest.mark.parametrize("protection", ["exceptions", "protected"])
def test_mixed_protected_row_still_allows_independent_fragment(protection):
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice and Bob and Dan", "艾丽斯和旧名来了")],
        rules=[_rule("Alice", "爱丽丝"), _rule("Bob", "鲍勃"), _rule("Dan", "丹")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
        **{protection: {"row-0" + chr(31) + "Bob" + chr(31) + "zh"}},
    )
    assert len(plan.patches) == 1
    assert not plan.retranslation_indices


@pytest.mark.parametrize(
    "target,old,new",
    [
        ("ALICE saw Malice.", "alice", "Alicia"),
        ("bobcat and Cat", "cat", "Kitty"),
    ],
)
def test_legal_casefold_match_elsewhere_never_authorises_embedded_fragment(target, old, new):
    plan = build_term_consistency_plan(
        book_id="b",
        language="en",
        rows=[_row(0, "Term arrived", target, language="en")],
        rules=[_rule("Term", new, language="en")],
        retired_targets={("Term", "en"): (old,)},
    )
    assert not plan.patches


def test_casefold_equivalent_retired_fragments_are_not_unique():
    plan = build_term_consistency_plan(
        book_id="b",
        language="en",
        rows=[_row(0, "Alice arrived", "ALICE and alice.", language="en")],
        rules=[_rule("Alice", "Alicia", language="en")],
        retired_targets={("Alice", "en"): ("alice",)},
    )
    assert not plan.patches and not plan.retranslation_indices
    assert plan.review_pending_indices == (0,)


def test_plan_signature_changes_with_text_and_permissions():
    rows = [_row(0, "Alice arrived.", "艾丽斯来了。")]
    base = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=rows,
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    assert (
        base.signature
        == build_term_consistency_plan(
            book_id="b",
            language="zh",
            rows=rows,
            rules=[_rule("Alice", "爱丽丝")],
            retired_targets={("Alice", "zh"): ("艾丽斯",)},
        ).signature
    )
    changed = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[_row(0, "Alice arrived.", "艾丽斯来了！")],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    assert changed.signature != base.signature


def test_apply_plan_patches_checks_identity_and_revision():
    document = TranslationDocument(
        [TranslationRow(source="Alice arrived.", target="艾丽斯来了。", row_id="row-0")]
    )
    document.replace(
        ["Alice arrived."],
        ["艾丽斯来了。"],
        seeds=[RowSeed(row_id="row-0", language="zh")],
    )
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[PlanRow(0, "row-0", "Alice arrived.", "艾丽斯来了。", language="zh")],
        rules=[_rule("Alice", "爱丽丝")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    assert apply_plan_patches(document, plan.patches)["applied"] == 1
    assert document.row(0).target == "爱丽丝来了。"

    # 版本/内容已变化：旧计划拒绝写回。
    stale = replace(plan.patches[0], metadata_revision=plan.patches[0].metadata_revision + 5)
    document.update_target(0, "艾丽斯又来了。")
    assert apply_plan_patches(document, [stale])["conflicts"] == 1


def test_apply_plan_patches_supports_multiple_terms_in_one_row():
    document = TranslationDocument()
    document.replace(
        ["Alice met Bob."],
        ["艾丽斯见了鲍勃。"],
        seeds=[RowSeed(row_id="row-0", language="zh")],
    )
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=[PlanRow(0, "row-0", "Alice met Bob.", "艾丽斯见了鲍勃。", language="zh")],
        rules=[_rule("Alice", "爱丽丝"), _rule("Bob", "罗伯特")],
        retired_targets={("Alice", "zh"): ("艾丽斯",), ("Bob", "zh"): ("鲍勃",)},
    )
    assert len(plan.patches) == 2
    counts = apply_plan_patches(document, plan.patches)
    assert counts["applied"] == 1
    assert document.row(0).target == "爱丽丝见了罗伯特。"


# ── 人工学习 ───────────────────────────────


def test_edit_learning_confident_local_replacement():
    result = propose_term_changes(
        source_line="Alice arrived.",
        old_target="艾丽斯来了。",
        new_target="爱丽丝来了。",
        language="zh",
        rules=[_rule("Alice", "艾丽斯")],
    )
    assert result.has_confident
    proposal = result.proposals[0]
    assert proposal.source == "Alice"
    assert proposal.new_target == "爱丽丝"


def test_edit_learning_ignores_case_and_punctuation():
    assert not propose_term_changes(
        source_line="Alice arrived.",
        old_target="Alice",
        new_target="alice",
        language="zh",
        rules=[_rule("Alice", "alice")],
    ).all_items()
    assert not propose_term_changes(
        source_line="Alice arrived.",
        old_target="艾丽斯来了。",
        new_target="艾丽斯来了！",
        language="zh",
        rules=[_rule("Alice", "艾丽斯")],
    ).all_items()


def test_edit_learning_independent_region_survives_another_ambiguous_region():
    result = propose_term_changes(
        source_line="Alice met Bob.",
        old_target="艾丽斯见了鲍勃。",
        new_target="爱丽丝遇见了罗伯特。",
        language="zh",
        rules=[_rule("Alice", "艾丽斯"), _rule("Bob", "鲍勃")],
    )
    assert [(item.source, item.new_target) for item in result.proposals] == [("Bob", "罗伯特")]
    assert [item.source for item in result.ambiguous] == ["Alice"]


def test_edit_learning_unknown_rule_is_ambiguous():
    result = propose_term_changes(
        source_line="Alice arrived.",
        old_target="她来了。",
        new_target="她到了。",
        language="zh",
        rules=[_rule("Alice", "艾丽斯")],
    )
    assert not result.has_confident
    assert result.ambiguous
    assert result.ambiguous[0].source == ""


def test_edit_learning_inflected_language_stays_ambiguous():
    result = propose_term_changes(
        source_line="Ivan arrived.",
        old_target="Иван пришёл.",
        new_target="Иванов пришёл.",
        language="ru",
        rules=[_rule("Ivan", "Иван", language="ru", mode=TargetMatchMode.INFLECTED)],
    )
    assert not result.has_confident


# ── 语言标注 ───────────────────────────────


def _document() -> TranslationDocument:
    document = TranslationDocument()
    document.replace(["a", "b"], ["某译文", ""])
    return document


def test_annotate_language_only_unknown_by_default():
    document = _document()
    assert document.annotate_target_language(0, "zh-hans")
    assert document.row(0).target_language == "zh-hans"
    assert document.row(0).language_source == LANGUAGE_SOURCE_USER_ANNOTATION
    assert document.row(0).metadata_revision == 1
    # 已有语言：默认跳过。
    assert not document.annotate_target_language(0, "en")
    assert document.annotate_target_language(0, "en", overwrite=True)
    assert document.row(0).target_language == "en"
    assert document.row(0).metadata_revision == 2
    # 空译文跳过。
    assert not document.annotate_target_language(1, "zh")
    assert document.row(1).target_language == ""


def test_annotate_language_revision_conflict_and_restore():
    document = _document()
    assert document.annotate_target_language(0, "zh")
    with pytest.raises(MetadataRevisionConflict):
        document.annotate_target_language(0, "en", overwrite=True, expected_metadata_revision=0)
    assert document.restore_language(0, "", "", expected_metadata_revision=1)
    assert document.row(0).target_language == ""
    assert document.row(0).metadata_revision == 2
    assert not document.restore_language(0, "zh", "x", expected_metadata_revision=1)


def test_update_source_invalidates_language_but_keeps_identity():
    document = _document()
    document.annotate_target_language(0, "zh")
    row_id = document.row(0).row_id
    assert document.update_source(0, "changed")
    assert document.row(0).target_language == ""
    assert document.row(0).language_source == ""
    assert document.row(0).metadata_revision == 2
    assert document.row(0).row_id == row_id


def test_metadata_history_records_undo_and_redo(tmp_path):
    history = TermSyncHistory(tmp_path / "history")
    change = MetadataRowChange(
        row_id="r1",
        index=0,
        before_language="",
        before_source="",
        before_revision=0,
        after_language="zh",
        after_source=LANGUAGE_SOURCE_USER_ANNOTATION,
        after_revision=1,
    )
    entry = history.record_annotation(language="zh", source="user", rows=[change])
    assert history.latest_undoable_annotation().operation_id == entry.operation_id
    undo_rows = (
        replace(
            change,
            before_language="zh",
            before_source=LANGUAGE_SOURCE_USER_ANNOTATION,
            before_revision=1,
            after_language="",
            after_source="",
            after_revision=2,
        ),
    )
    history.record_annotation(
        language="zh",
        source="user",
        rows=undo_rows,
        kind=KIND_ANNOTATION_UNDO,
        related_operation_id=entry.operation_id,
    )
    assert history.latest_undoable_annotation() is None
    redo_entry = history.latest_redoable_annotation()
    assert redo_entry is not None
    assert redo_entry.operation_id


def test_metadata_entry_roundtrip():
    entry = MetadataAnnotationEntry(
        operation_id="op",
        kind="metadata_annotation",
        created_at="now",
        language="zh",
        source="user",
        rows=(
            MetadataRowChange(
                row_id="r",
                index=0,
                before_language="",
                after_language="zh",
                after_revision=1,
            ),
        ),
    )
    restored = MetadataAnnotationEntry.from_dict(entry.to_dict())
    assert restored == entry


# ── 能力值与消费缓冲 ───────────────────────


def test_protocol_capabilities_are_conservative():
    assert capabilities_for_protocol("unknown") is UNKNOWN_CAPABILITIES
    assert capabilities_for_protocol("hunyuan_mt") is HUNYUAN_MT_CAPABILITIES
    assert not HUNYUAN_MT_CAPABILITIES.allows_glossary
    assert CHAT_CAPABILITIES.allows_glossary
    assert resolve_translation_capabilities({"provider": "mystery"}) is UNKNOWN_CAPABILITIES
    assert resolve_translation_capabilities({"provider": "deepseek"}) is capabilities_for_protocol(
        "deepseek_chat"
    )
    assert (
        resolve_translation_capabilities({"translation_protocol": "hunyuan_mt"})
        is HUNYUAN_MT_CAPABILITIES
    )


def test_capabilities_from_declared_api():
    class Declared:
        translation_capabilities = CHAT_CAPABILITIES

    assert capabilities_from_api(Declared()) is CHAT_CAPABILITIES
    assert capabilities_from_api(object()) is UNKNOWN_CAPABILITIES


def test_legacy_hunyuan_config_keeps_specialised_protocol():
    """旧配置未声明格式时不能因适配器默认值改成聊天协议并注入术语。"""

    class SiliconFlowLike:
        translation_capabilities = SILICONFLOW_CAPABILITIES

    legacy = {"provider": "siliconflow", "model_name": "Hunyuan-MT-7B"}
    assert capabilities_from_api(SiliconFlowLike(), legacy) is HUNYUAN_MT_CAPABILITIES
    # 用户显式声明通用聊天格式时，按声明发送并允许注入。
    explicit = dict(legacy, translation_protocol="siliconflow_chat")
    assert capabilities_from_api(SiliconFlowLike(), explicit) is SILICONFLOW_CAPABILITIES


def test_pending_usage_buffer_acknowledges_only_after_success():
    buffer = PendingUsageBuffer()
    sequence = buffer.submit(
        [{"index": 0, "language": "zh", "batch_id": "b1", "rules": "[]", "hits": ["Alice"]}],
        row_ids={0: "r0"},
    )
    peeked_sequence, records = buffer.peek()
    assert peeked_sequence == sequence
    assert records[0].row_id == "r0"
    assert records[0].hits == ("Alice",)
    buffer.acknowledge(0)
    assert buffer.peek()[1]
    buffer.acknowledge(sequence)
    assert buffer.peek()[1] == ()


def test_usage_snapshot_builder_reuses_same_rules(tmp_path):
    runtime = BookRuntimeStore(tmp_path / "book_runtime.sqlite3")
    try:
        builder = UsageSnapshotBuilder(runtime)
        rules_json = '[{"source":"Alice","target":"艾丽斯","target_language":"zh"}]'
        digest_a, node_a = builder.node_for(rules_json)
        digest_b, node_b = builder.node_for(rules_json)
        assert digest_a == digest_b
        assert node_a is not None and node_b is not None
        assert node_a.digest == node_b.digest
        assert node_a.kind == "full"
    finally:
        runtime.close()


def test_coordinator_reuses_result_and_deduplicates_attempts():
    from src.application.term_consistency_coordinator import (
        ConsistencyStatus,
        TermConsistencyCoordinator,
    )

    document = TranslationDocument()
    document.replace(
        ["Alice arrived.", "Bob left."],
        ["艾丽斯来了。", "他走了。"],
        seeds=[RowSeed(row_id="row-0", language="zh"), RowSeed(row_id="row-1", language="zh")],
    )
    rows = [
        PlanRow(0, "row-0", "Alice arrived.", "艾丽斯来了。", language="zh"),
        PlanRow(1, "row-1", "Bob left.", "他走了。", language="zh"),
    ]
    plan = build_term_consistency_plan(
        book_id="b",
        language="zh",
        rows=rows,
        rules=[_rule("Alice", "爱丽丝"), _rule("Bob", "鲍勃")],
        retired_targets={("Alice", "zh"): ("艾丽斯",)},
    )
    requested: list[tuple[int, ...]] = []
    coordinator = TermConsistencyCoordinator(
        document=document,
        request_retranslation=lambda indices: requested.append(tuple(indices)) or True,
    )
    first = coordinator.execute(plan, allow_paid=True)
    assert first.applied == 1
    assert first.status is ConsistencyStatus.RETRANSLATING
    assert requested == [(1,)]
    second = coordinator.execute(plan, allow_paid=True)
    assert second.reused
    assert len(requested) == 1

    assert coordinator.should_dispatch(
        "row-0", language="zh", rules_digest="a", output_digest="out1", revision_key="rev1"
    )
    assert not coordinator.should_dispatch(
        "row-0", language="zh", rules_digest="a", output_digest="out2", revision_key="rev1"
    )
    assert coordinator.allow_explicit_retry([0], row_ids=["row-0", "row-1"]) == [0]
    assert coordinator.should_dispatch(
        "row-0", language="zh", rules_digest="a", output_digest="out3", revision_key="rev2"
    )
    coordinator.stop()
    stopped = coordinator.execute(plan, allow_paid=False)
    assert stopped.status is ConsistencyStatus.STOPPED


def test_commit_matcher_reuses_source_sets_across_target_rule_changes(monkeypatch):
    from unittest.mock import Mock

    from src.application import term_run_guard

    term_run_guard._source_matcher.cache_clear()
    matcher = Mock(wraps=term_run_guard.GlossaryMatcher)
    monkeypatch.setattr(term_run_guard, "GlossaryMatcher", matcher)
    try:
        for target in ("old", "new", "latest"):
            rule = GlossaryRule("Alice", target, "en")
            index = term_run_guard.RelevantRules([rule, GlossaryRule("Bob", "other", "en")])
            assert index.for_source("Alice arrived.") == (rule,)
            assert index.for_source("No match.") == ()
        matcher.assert_called_once()
    finally:
        term_run_guard._source_matcher.cache_clear()
