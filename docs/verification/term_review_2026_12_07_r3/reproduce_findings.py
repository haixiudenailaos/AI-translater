"""第三轮代码审核复现脚本（2026-12-07）。

只调用真实应用函数；不启动 Tk，不调用在线 API。运行方式：

    .venv/Scripts/python.exe docs/verification/term_review_2026_12_07_r3/reproduce_findings.py

脚本在系统临时目录创建历史文件并自动清理，不读写用户真实书籍。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from src.application.book_state_mutation import find_alias_rule, merge_term_change
from src.application.term_group_undo import undo_term_change_group
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import TranslationDocument, TranslationRow
from src.domain.book_glossary import (
    BookAliasRule,
    BookEntity,
    BookGlossaryDocument,
    RULE_STATUS_CONFIRMED,
)
from src.domain.glossary import TargetMatchMode
from src.ui.glossary_window import GlossaryWindow


def _doc(rule: BookAliasRule) -> BookGlossaryDocument:
    return BookGlossaryDocument(book_id="book", entities=(BookEntity("e1", rules=(rule,)),))


def case_same_key_edit_loses_metadata() -> dict[str, object]:
    """§7.3/§6.3：编辑已采用规则后应保留候选来源与旧译法。"""
    old = BookAliasRule(
        "Alice",
        "艾丽斯",
        "zh",
        target_match_mode=TargetMatchMode.WORD,
        target_variants=("艾丽丝",),
        status=RULE_STATUS_CONFIRMED,
        origin="candidate_adoption",
        candidate_id="cand-1",
        operation_id="op-1",
        value_digest="vd-1",
        retired_targets=("艾麗斯",),
    )
    edited = BookAliasRule.from_mapping(
        {
            "source": "Alice",
            "target": "爱丽丝",
            "target_language": "zh",
            "target_match_mode": TargetMatchMode.WORD.value,
            "target_variants": ["艾丽丝"],
            "status": RULE_STATUS_CONFIRMED,
            "origin": "user_edit",
        }
    )
    updated = GlossaryWindow._upsert_book_rule(
        SimpleNamespace(), edited, "person", document=_doc(old)
    )
    found = find_alias_rule(updated.entities, "Alice", "zh")
    assert found is not None
    rule = found[1]
    return {
        "case": "same_key_edit_keeps_provenance",
        "retired_targets": list(rule.retired_targets),
        "candidate_id": rule.candidate_id,
        "operation_id": rule.operation_id,
        "value_digest": rule.value_digest,
        "pass": bool(rule.retired_targets and rule.candidate_id and rule.operation_id),
    }


def case_key_change_keeps_old_binding() -> dict[str, object]:
    """§7.1：更新术语改写原文/语言后不应残留旧绑定。"""
    edited = BookAliasRule.from_mapping(
        {"source": "Alicia", "target": "A", "target_language": "zh", "origin": "user_edit"}
    )
    updated = GlossaryWindow._upsert_book_rule(
        SimpleNamespace(), edited, "person", document=_doc(BookAliasRule("Alice", "A", "zh"))
    )
    keys = sorted(list(rule.key) for entity in updated.entities for rule in entity.rules)
    return {"case": "key_change_replaces_old_binding", "rules": keys, "pass": keys == [["Alicia", "zh"]]}


def case_missing_inheritance() -> dict[str, object]:
    """§4.2：只有全局/父语言规则时，新建本书覆盖应复制匹配模式与批准变体。"""
    updated = merge_term_change(
        _doc(BookAliasRule("Bob", "鲍勃", "zh")),
        source="Alice",
        target="爱丽丝",
        language="zh",
        origin="user_edit",
        operation_id="op-2",
    )
    found = find_alias_rule(updated.entities, "Alice", "zh")
    assert found is not None
    rule = found[1]
    return {
        "case": "explicit_book_term_inherits_effective_rule",
        "match_mode": rule.target_match_mode.value,
        "variants": list(rule.target_variants),
        "pass": rule.target_match_mode is TargetMatchMode.WORD
        and rule.target_variants == ("艾丽丝",),
    }


def case_multi_fragment_undo() -> dict[str, object]:
    """§6.3：一行多个术语片段的组撤销应完整恢复。"""
    doc = TranslationDocument(
        [TranslationRow(source="Alice met Bob", target="艾丽斯遇见了鲍勃", row_id="row-1")]
    )
    assert doc.apply_term_target(0, "爱丽丝遇见了鲍勃")
    assert doc.apply_term_target(0, "爱丽丝遇见了鲍比")
    changes = (
        MetadataRowChange(
            row_id="row-1",
            index=0,
            before_target="艾丽斯遇见了鲍勃",
            after_target="爱丽丝遇见了鲍勃",
            before_edit_revision=0,
            after_edit_revision=1,
        ),
        MetadataRowChange(
            row_id="row-1",
            index=0,
            before_target="爱丽丝遇见了鲍勃",
            after_target="爱丽丝遇见了鲍比",
            before_edit_revision=1,
            after_edit_revision=2,
        ),
    )
    entry = TermChangeGroupEntry(
        group_id="group-1",
        created_at="2026-12-07T00:00:00+00:00",
        status="committed",
        journal_phase="effects",
        propagated_rows=changes,
    )
    with tempfile.TemporaryDirectory() as tmp:
        history = TermSyncHistory(Path(tmp))
        history.record_group(entry)
        result = undo_term_change_group(document=doc, entry=entry, history=history)
        restored = doc.row(0).target
    return {
        "case": "multi_fragment_group_undo",
        "restored": restored,
        "applied_rows": result.applied_rows,
        "conflict_rows": result.conflict_rows,
        "pass": restored == "艾丽斯遇见了鲍勃" and result.conflict_rows == 0,
    }


def main() -> int:
    cases = [
        case_same_key_edit_loses_metadata(),
        case_key_change_keeps_old_binding(),
        case_missing_inheritance(),
        case_multi_fragment_undo(),
    ]
    for case in cases:
        print(json.dumps(case, ensure_ascii=False))
    return 0 if all(case["pass"] for case in cases) else 1


if __name__ == "__main__":
    raise SystemExit(main())
