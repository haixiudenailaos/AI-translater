#!/usr/bin/env python3
"""Round-4 probes #2: group undo conflicts, manual patch permission, learning."""

from __future__ import annotations

import tempfile
from dataclasses import replace
from pathlib import Path

from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import find_alias_rule
from src.application.glossary_edit_learning import propose_term_changes
from src.application.term_consistency import PlanRow
from src.application.term_group_undo import undo_term_change_group
from src.application.term_patch_application import (
    FrozenPatchRows,
    prepare_term_patches,
)
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import TranslationDocument, TranslationRow
from src.domain.book_consistency import ConsistencyState
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule

RESULTS: list[tuple[str, str]] = []


def record(name: str, detail: str) -> None:
    RESULTS.append((name, detail))
    print(f"[{name}] {detail}")


def _rule(source: str, target: str, language: str = "zh") -> GlossaryRule:
    return GlossaryRule(source=source, target=target, target_language=language)


# ── learning: two independent replacements in one row ─────────────────────
def probe_two_terms() -> None:
    rules = [_rule("Alice", "艾丽斯"), _rule("Bob", "鲍勃")]
    result = propose_term_changes(
        source_line="Alice met Bob.",
        old_target="艾丽斯见到了鲍勃。",
        new_target="爱丽丝见到了波勃。",
        language="zh",
        rules=rules,
    )
    record(
        "L1.two_replacements",
        f"proposals={[(p.source, p.old_target, p.new_target, p.kind) for p in result.proposals]} "
        f"ambiguous={[(p.source, p.old_target, p.new_target, p.reason) for p in result.ambiguous]}",
    )
    # one term changed, the other term untouched
    result2 = propose_term_changes(
        source_line="Alice met Bob.",
        old_target="艾丽斯见到了鲍勃。",
        new_target="爱丽丝见到了鲍勃先生。",
        language="zh",
        rules=rules,
    )
    record(
        "L2.one_changed_other_touched",
        f"proposals={[(p.source, p.old_target, p.new_target, p.kind) for p in result2.proposals]} "
        f"ambiguous_count={len(result2.ambiguous)}",
    )
    # same term twice in the row
    result3 = propose_term_changes(
        source_line="Alice met Alice.",
        old_target="艾丽斯见到了艾丽斯。",
        new_target="爱丽丝见到了爱丽丝。",
        language="zh",
        rules=rules,
    )
    record(
        "L3.repeated_term",
        f"proposals={[(p.source, p.old_target, p.new_target, p.kind) for p in result3.proposals]} "
        f"ambiguous_count={len(result3.ambiguous)}",
    )


# ── group undo must not overwrite a later user edit / later rule ──────────
def probe_group_undo() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        registry = BookRegistry(root / "books")
        context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
        books = context.glossary_store()
        books.save(
            BookGlossaryDocument(
                book_id=context.book_id,
                entities=(
                    BookEntity(
                        id="e1",
                        label="Alice",
                        rules=(BookAliasRule("Alice", "爱丽丝", "zh"),),
                    ),
                ),
                consistency=ConsistencyState(enabled=True),
            )
        )
        history = TermSyncHistory(root / "history")
        document = TranslationDocument(
            [
                TranslationRow(
                    source="Alice arrived.",
                    target="艾丽斯来了。",
                    manually_edited=True,
                    target_language="zh-hans",
                    language_source="user_edit",
                    row_id="row-0",
                )
            ]
        )
        entry = TermChangeGroupEntry(
            group_id="g1",
            created_at="2026-12-08T00:00:00+00:00",
            status="committed",
            journal_phase="effects",
            source_language="zh",
            rule_changes=(("Alice", "zh", "艾丽斯", "爱丽丝"),),
            rule_before=(),
            rule_after=(),
            edited_rows=(
                MetadataRowChange(
                    row_id="row-0",
                    index=0,
                    before_language="zh-hans",
                    after_language="zh-hans",
                    before_revision=0,
                    after_revision=0,
                    before_edit_revision=0,
                    after_edit_revision=1,
                    before_target="艾丽斯来了。",
                    after_target="爱丽丝来了。",
                    rule_keys=("Alice\x1fzh",),
                ),
            ),
            propagated_rows=(),
        )
        # The row currently still holds the *pre-group* value; simulate the group write.
        document.update_target(0, "爱丽丝来了。", manually_edited=True)
        row = document.row(0)
        record(
            "G0.setup",
            f"target={row.target!r} edit_rev={row.edit_revision} meta_rev={row.metadata_revision}",
        )
        result = undo_term_change_group(
            document=document,
            entry=entry,
            store=books,
            runtime=None,
            history=history,
        )
        record(
            "G1.undo_ok",
            f"applied={result.applied_rows} conflicts={result.conflict_rows} "
            f"rules={result.restored_rules} failed_rules={result.failed_rules} "
            f"target_after={document.row(0).target!r} manual={document.row(0).manually_edited}",
        )

        # Now a later user edit on the same row must block the inverse.
        document2 = TranslationDocument(
            [
                TranslationRow(
                    source="Alice arrived.",
                    target="爱丽丝来了。",
                    manually_edited=True,
                    target_language="zh-hans",
                    language_source="user_edit",
                    row_id="row-0",
                )
            ]
        )
        document2.update_target(0, "爱丽丝她自己来了。", manually_edited=True)
        result2 = undo_term_change_group(
            document=document2,
            entry=entry,
            store=books,
            runtime=None,
            history=history,
        )
        record(
            "G2.undo_after_later_edit",
            f"applied={result2.applied_rows} conflicts={result2.conflict_rows} "
            f"target_after={document2.row(0).target!r}",
        )

        # A later rule change must block the rule restore.
        books.save(
            BookGlossaryDocument(
                book_id=context.book_id,
                entities=(
                    BookEntity(
                        id="e1",
                        label="Alice",
                        rules=(BookAliasRule("Alice", "爱丽丝2", "zh"),),
                    ),
                ),
                consistency=ConsistencyState(enabled=True),
            )
        )
        document3 = TranslationDocument(
            [
                TranslationRow(
                    source="Alice arrived.",
                    target="爱丽丝来了。",
                    manually_edited=True,
                    target_language="zh-hans",
                    language_source="user_edit",
                    row_id="row-0",
                )
            ]
        )
        document3.update_target(0, "艾丽斯来了。", manually_edited=True)
        result3 = undo_term_change_group(
            document=document3,
            entry=entry,
            store=books,
            runtime=None,
            history=history,
        )
        record(
            "G3.undo_after_later_rule",
            f"applied={result3.applied_rows} conflicts={result3.conflict_rows} "
            f"rules={result3.restored_rules} failed_rules={result3.failed_rules} "
            f"target_after={document3.row(0).target!r}",
        )
        current = find_alias_rule(books.load().entities, "Alice", "zh")
        record("G3.rule_after", f"rule target={current[1].target!r}")


# ── manual fragment patch permission at commit time ───────────────────────
def probe_manual_permission() -> None:
    from src.application.term_consistency import FragmentPatch

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        registry = BookRegistry(root / "books")
        context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
        books = context.glossary_store()
        books.save(
            BookGlossaryDocument(
                book_id=context.book_id,
                entities=(
                    BookEntity(
                        id="e1",
                        label="Alice",
                        rules=(BookAliasRule("Alice", "爱丽丝", "zh"),),
                    ),
                ),
                consistency=ConsistencyState(enabled=True, allow_manual_term_patches=False),
            )
        )
        history = TermSyncHistory(root / "history")
        document = TranslationDocument(
            [
                TranslationRow(
                    source="Alice arrived.",
                    target="艾丽斯来了。",
                    manually_edited=True,
                    target_language="zh-hans",
                    language_source="user_edit",
                    row_id="row-0",
                )
            ]
        )
        patch = FragmentPatch(
            index=0,
            row_id="row-0",
            rule_key=("Alice", "zh"),
            source_term="Alice",
            old_fragment="艾丽斯",
            new_fragment="爱丽丝",
            span=(0, 3),
            expected_target="艾丽斯来了。",
            metadata_revision=0,
            manual=True,
        )
        try:
            prepare_term_patches(
                FrozenPatchRows({0: document.row(0)}),
                (patch,),
                history=history,
                store=books,
                runtime=None,
            )
            record("M1.manual_without_permission", "NO ERROR (unexpected)")
        except RuntimeError as exc:
            record("M1.manual_without_permission", f"RuntimeError: {exc}")

        try:
            prepare_term_patches(
                FrozenPatchRows({0: document.row(0)}),
                (patch,),
                history=history,
                store=books,
                runtime=None,
                manual_confirmed=True,
            )
            record("M2.manual_with_explicit_confirm", "prepared OK")
        except RuntimeError as exc:
            record("M2.manual_with_explicit_confirm", f"RuntimeError: {exc}")

        # per-book permission enabled
        state = books.load()
        books.save(
            replace(
                state,
                consistency=replace(state.consistency, allow_manual_term_patches=True),
            )
        )
        try:
            prepared = prepare_term_patches(
                FrozenPatchRows({0: document.row(0)}),
                (patch,),
                history=history,
                store=books,
                runtime=None,
            )
            record(
                "M3.manual_with_book_permission",
                f"operations={len(prepared.operations)} conflicts={prepared.conflicts}",
            )
        except RuntimeError as exc:
            record("M3.manual_with_book_permission", f"RuntimeError: {exc}")

        # mode disabled -> no write at all
        state = books.load()
        books.save(
            replace(state, consistency=replace(state.consistency, enabled=False))
        )
        try:
            prepare_term_patches(
                FrozenPatchRows({0: document.row(0)}),
                (patch,),
                history=history,
                store=books,
                runtime=None,
                manual_confirmed=True,
            )
            record("M4.mode_disabled", "NO ERROR (unexpected)")
        except RuntimeError as exc:
            record("M4.mode_disabled", f"RuntimeError: {exc}")


def main() -> None:
    probe_two_terms()
    probe_group_undo()
    probe_manual_permission()
    out = Path(__file__).with_name("probe_round4_editing2_output.txt")
    out.write_text(
        "\n".join(f"[{name}] {detail}" for name, detail in RESULTS), encoding="utf-8"
    )
    print("written", out)


if __name__ == "__main__":
    main()
