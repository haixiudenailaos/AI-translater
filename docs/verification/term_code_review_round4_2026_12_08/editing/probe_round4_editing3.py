#!/usr/bin/env python3
"""Round-4 probes #3: independent history per group-undo scenario + learning isolation."""

from __future__ import annotations

import tempfile
from pathlib import Path

from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import find_alias_rule
from src.application.glossary_edit_learning import propose_term_changes
from src.application.term_group_undo import undo_term_change_group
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


def _entry() -> TermChangeGroupEntry:
    return TermChangeGroupEntry(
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


def _book(context, target: str = "爱丽丝"):
    return BookGlossaryDocument(
        book_id=context.book_id,
        entities=(
            BookEntity(
                id="e1",
                label="Alice",
                rules=(BookAliasRule("Alice", target, "zh"),),
            ),
        ),
        consistency=ConsistencyState(enabled=True),
    )


def _document(target: str) -> TranslationDocument:
    return TranslationDocument(
        [
            TranslationRow(
                source="Alice arrived.",
                target=target,
                manually_edited=True,
                target_language="zh-hans",
                language_source="user_edit",
                row_id="row-0",
            )
        ]
    )


def probe_group_undo_isolated() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        registry = BookRegistry(root / "books")
        context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
        books = context.glossary_store()

        # A: later plain user edit on the row
        books.save(_book(context))
        history = TermSyncHistory(root / "hA")
        doc = _document("爱丽丝来了。")
        doc.update_target(0, "爱丽丝她自己来了。", manually_edited=True)
        res = undo_term_change_group(
            document=doc, entry=_entry(), store=books, runtime=None, history=history
        )
        record(
            "G2.later_edit",
            f"applied={res.applied_rows} conflicts={res.conflict_rows} rules={res.restored_rules} "
            f"failed={res.failed_rules} target={doc.row(0).target!r} rule={find_alias_rule(books.load().entities, 'Alice', 'zh')[1].target!r}",
        )

        # B: later rule change
        books.save(_book(context, target="爱丽丝2"))
        history = TermSyncHistory(root / "hB")
        doc = _document("爱丽丝来了。")
        res = undo_term_change_group(
            document=doc, entry=_entry(), store=books, runtime=None, history=history
        )
        record(
            "G3.later_rule",
            f"applied={res.applied_rows} conflicts={res.conflict_rows} rules={res.restored_rules} "
            f"failed={res.failed_rules} target={doc.row(0).target!r} rule={find_alias_rule(books.load().entities, 'Alice', 'zh')[1].target!r}",
        )

        # C: metadata revision changed (language annotation) on the row
        books.save(_book(context))
        history = TermSyncHistory(root / "hC")
        doc = _document("爱丽丝来了。")
        doc.annotate_target_language(0, "zh-hant", overwrite=True)
        res = undo_term_change_group(
            document=doc, entry=_entry(), store=books, runtime=None, history=history
        )
        record(
            "G4.metadata_changed",
            f"applied={res.applied_rows} conflicts={res.conflict_rows} target={doc.row(0).target!r} "
            f"lang={doc.row(0).target_language!r}",
        )


def probe_learning_isolation() -> None:
    rules = [_rule("Alice", "艾丽斯"), _rule("Bob", "鲍勃")]
    cases = {
        "only_alice_changed": ("艾丽斯见到了鲍勃。", "爱丽丝见到了鲍勃。"),
        "alice_plus_unrelated_tail": ("艾丽斯见到了鲍勃。", "爱丽丝见到了鲍勃，然后离开了。"),
        "alice_plus_space": ("艾丽斯见到了鲍勃。", "爱丽丝 见到了鲍勃。"),
        "alice_plus_punct": ("艾丽斯见到了鲍勃。", "爱丽丝，见到了鲍勃。"),
        "alice_plus_suffix_after_bob": ("艾丽斯见到了鲍勃。", "爱丽丝见到了鲍勃先生。"),
        "alice_plus_prefix_before_bob": ("艾丽斯见到了鲍勃。", "爱丽丝见到了小鲍勃。"),
        "only_alice_plus_trailing_sentence": (
            "艾丽斯见到了鲍勃。",
            "爱丽丝见到了鲍勃。她走了。",
        ),
    }
    for name, (old, new) in cases.items():
        result = propose_term_changes(
            source_line="Alice met Bob.",
            old_target=old,
            new_target=new,
            language="zh",
            rules=rules,
        )
        record(
            f"L5.{name}",
            f"confident={[(p.source, p.old_target, p.new_target) for p in result.proposals]} "
            f"ambiguous={[(p.source, p.old_target, p.new_target) for p in result.ambiguous]}",
        )


def main() -> None:
    probe_group_undo_isolated()
    probe_learning_isolation()
    out = Path(__file__).with_name("probe_round4_editing3_output.txt")
    out.write_text(
        "\n".join(f"[{name}] {detail}" for name, detail in RESULTS), encoding="utf-8"
    )
    print("written", out)


if __name__ == "__main__":
    main()
