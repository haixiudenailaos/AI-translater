"""规则变更的待办、有效快照与撤除保护准备；JSON 仍是唯一提交点。"""

from collections.abc import Sequence
from dataclasses import replace

from ..domain.book_consistency import PendingSyncChange
from ..domain.book_glossary import BookGlossaryDocument
from ..domain.glossary import GlossaryRule, select_glossary_rules
from ..infrastructure.book_runtime_store import BookRuntimeStore
from ..infrastructure.term_snapshot_codec import CanonicalRuleEncoder
from .book_state_mutation import with_pending_change
from .glossary_matching import GlossaryMatcher
from .term_consistency import PlanRow, forward_policy_key


def rule_catalog(
    global_rules: Sequence[GlossaryRule], document: BookGlossaryDocument
) -> tuple[GlossaryRule, ...]:
    rules = {rule.key: rule for rule in global_rules}
    rules.update({rule.key: rule for rule in document.confirmed_rules()})
    return tuple(rules[key] for key in sorted(rules))


def prepare_rule_transition(
    current: BookGlossaryDocument,
    updated: BookGlossaryDocument,
    *,
    global_rules: Sequence[GlossaryRule],
    runtime: BookRuntimeStore | None,
    rows: Sequence[PlanRow] = (),
    old_catalog: Sequence[GlossaryRule] | None = None,
    adopted_keys: Sequence[tuple[str, str]] = (),
    pins: list[str] | None = None,
) -> BookGlossaryDocument:
    """准备不可变块后返回规则与 pending 同文件发布的文档。

    rows 是冻结的 PlanRow；删除具体语言绑定时按真实继承规则建立旧行保护。
    ``pins`` 收集本次新有效规则快照的准备凭证，供不在 ``preparation_scope``
    内的调用方在 JSON 发布或放弃后释放；作用域内的调用方不需要传。
    """
    if old_catalog is not None:
        old_rules = tuple(old_catalog)
    elif current.consistency.last_observed_effective_rules_ref:
        if runtime is None:
            raise ValueError("缺少运行库，无法核验旧有效规则快照")
        old_rules = runtime.resolve_snapshot(current.consistency.last_observed_effective_rules_ref)
    elif current.consistency.last_observed_global_digest:
        raise ValueError("旧有效规则快照缺失，无法核验撤除保护，请恢复一致备份")
    else:
        old_rules = rule_catalog(global_rules, current)
    new_rules = rule_catalog(global_rules, updated)
    previous_book = {rule.key: rule for rule in current.confirmed_rules()}
    adopted = set(adopted_keys) | {
        rule.key for rule in updated.confirmed_rules() if previous_book.get(rule.key) != rule
    }
    if old_rules == new_rules and not adopted:
        return updated
    if runtime is not None:
        runtime.ensure_enhancement_writable(16384)
    policies: set[str] = set()
    old_ref = current.consistency.forward_only_policies_ref
    removals: set[str] = set()
    if old_ref:
        if runtime is None:
            raise ValueError("缺少运行库，不能核验既有撤除保护")
        runtime.immutable_set_count(old_ref)
        row_languages = {row.row_id: row.language for row in rows}
        for key in runtime.iter_immutable_set(old_ref):
            parts = key.split("\x1f")
            if len(parts) not in (4, 5):
                continue
            language = row_languages.get(parts[0], parts[2])
            effective = select_glossary_rules(new_rules, language)
            if any(rule.source == parts[1] and rule.key in adopted for rule in effective):
                removals.add(key)
    languages = {rule.key[1] for rule in (*old_rules, *new_rules)} | {
        row.language for row in rows if row.language
    }
    old_keys = {rule.key for rule in old_rules}
    new_keys = {rule.key for rule in new_rules}
    removed = (old_keys - new_keys) | (
        {rule.key for rule in current.confirmed_rules()}
        - {rule.key for rule in updated.confirmed_rules()}
    )
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for language in sorted(languages):
        before = {rule.source: rule for rule in select_glossary_rules(old_rules, language)}
        after = {rule.source: rule for rule in select_glossary_rules(new_rules, language)}
        protected_rules: dict[str, GlossaryRule] = {}
        for source in before.keys() | after.keys():
            old, new = before.get(source), after.get(source)
            if old == new and (new is None or new.key not in adopted):
                continue
            rule = new or old
            if rule is None:
                continue
            retired = tuple(dict.fromkeys((old.target, *old.target_variants))) if old else ()
            change_key = f"{rule.key[0]}\x1f{rule.key[1]}"
            if (change_key, retired) not in seen:
                seen.add((change_key, retired))
                updated = with_pending_change(
                    updated,
                    PendingSyncChange(
                        rule_key=change_key, language=language, retired_targets=retired
                    ),
                )
            if old is not None and old.key in removed and new is not None:
                protected_rules[source] = new
        if protected_rules:
            matcher = GlossaryMatcher(
                rule.source
                for rule in after.values()
                if rule.source.strip() and rule.target.strip()
            )
            for row in rows:
                if row.language != language or not row.target.strip():
                    continue
                for source in matcher.find(row.source):
                    if source in protected_rules:
                        policies.add(forward_policy_key(row.row_id, protected_rules[source]))
    consistency = replace(updated.consistency, requires_full_check=True)
    if runtime is not None:
        if policies or removals:
            consistency = replace(
                consistency,
                forward_only_policies_ref=(
                    runtime.update_immutable_set(old_ref, additions=policies, removals=removals)
                    if old_ref
                    else runtime.publish_immutable_set("policy", policies)
                ),
                # Only new protections advance the dispatch boundary; releasing
                # other rows must not invalidate concurrently dispatched batches.
                forward_only_policy_revision=current.revision + 1
                if policies
                else current.consistency.forward_only_policy_revision,
            )
        node, _ = runtime.import_encoded_snapshot(
            CanonicalRuleEncoder().encode(new_rules), pins=pins
        )
        consistency = replace(consistency, last_observed_effective_rules_ref=node.digest)
    elif removed and rows:
        raise ValueError("运行库不可用，无法保存撤除保护，规则未修改")
    return replace(updated, consistency=consistency)
