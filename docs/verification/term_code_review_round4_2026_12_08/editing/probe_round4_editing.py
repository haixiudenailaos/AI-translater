#!/usr/bin/env python3
"""Round-4 independent review probes (editing / candidates / undo).

Read-only probes: they build throw-away state under tmp dirs and never touch
src/, tests/ or main.py.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path

from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import find_alias_rule, merge_term_change
from src.application.candidate_ai_analysis import AnalysisSuggestion, apply_analysis_suggestions
from src.application.candidate_confirmation import adopt_candidate
from src.application.candidate_store import CandidateStore
from src.application.glossary_edit_learning import propose_term_changes
from src.application.translation_document import TranslationDocument
from src.application.translation_evidence import EvidenceSummary, apply_evidence_suggestions
from src.domain.book_consistency import ConsistencyState
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import (
    CANDIDATE_STATUS_CONFIRMED,
    CANDIDATE_STATUS_IGNORED,
    DRAFT_ORIGIN_LEGACY_UNKNOWN,
    CandidateDocument,
    SuggestionState,
    TermCandidate,
)
from src.infrastructure.book_runtime_store import BookRuntimeStore

RESULTS: list[tuple[str, str]] = []


def record(name: str, detail: str) -> None:
    RESULTS.append((name, detail))
    print(f"[{name}] {detail}")


def _rule(source: str, target: str, language: str = "zh") -> GlossaryRule:
    return GlossaryRule(source=source, target=target, target_language=language)


# ── P1: manual learning -> variants / retirement / other aliases ──────────
def probe_learning_variants() -> None:
    entities = (
        BookEntity(
            id="e1",
            label="Alice",
            rules=(
                BookAliasRule("Alice", "艾丽斯", "zh", target_variants=("爱丽丝", "Alicia")),
                BookAliasRule("Alicia", "艾丽西娅", "zh"),
            ),
        ),
    )
    document = BookGlossaryDocument(book_id="b1", entities=entities)
    # user edits 艾丽斯 -> 爱丽丝 ; old variant 爱丽丝 becomes the new main target
    updated = merge_term_change(
        document,
        source="Alice",
        target="爱丽丝",
        language="zh",
        origin="user_edit",
        variants=("Alicia",),
        retired_targets=("艾丽斯",),
    )
    found = find_alias_rule(updated.entities, "Alice", "zh")
    rule = found[1]
    record(
        "P1.variants",
        f"target={rule.target!r} variants={rule.target_variants!r} retired={rule.retired_targets!r}",
    )
    other = find_alias_rule(updated.entities, "Alicia", "zh")
    record("P1.other_alias", f"Alicia rule target={other[1].target!r} (unchanged={other[1].target == '艾丽西娅'})")
    record(
        "P1.new_main_not_variant",
        f"new main in variants: {'爱丽丝' in rule.target_variants}",
    )
    record(
        "P1.old_main_retired",
        f"old main retired: {'艾丽斯' in rule.retired_targets}; old main still allowed: {'艾丽斯' in rule.target_variants}",
    )


# ── P2: propose_term_changes language / multi-term / ambiguity ─────────────
def probe_proposals() -> None:
    rules = [_rule("Alice", "艾丽斯"), _rule("Bob", "鲍勃")]
    result = propose_term_changes(
        source_line="Alice met Bob.",
        old_target="艾丽斯见到了鲍勃。",
        new_target="爱丽丝见到了鲍勃。",
        language="zh",
        rules=rules,
    )
    record(
        "P2.single",
        f"proposals={[(p.source, p.old_target, p.new_target, p.kind) for p in result.proposals]}",
    )
    result2 = propose_term_changes(
        source_line="Alice met Bob.",
        old_target="艾丽斯见到了鲍勃。",
        new_target="爱丽丝见到了小鲍勃。",
        language="zh",
        rules=rules,
    )
    record(
        "P2.two_terms",
        f"proposals={[(p.source, p.old_target, p.new_target) for p in result2.proposals]} "
        f"ambiguous={[(p.source, p.reason) for p in result2.ambiguous]}",
    )
    result3 = propose_term_changes(
        source_line="Alice met Bob.",
        old_target="艾丽斯见到了鲍勃。",
        new_target="",
        language="zh",
        rules=rules,
    )
    record(
        "P2.clear",
        f"proposals={len(result3.proposals)} ambiguous={len(result3.ambiguous)}",
    )


# ── P3: candidate draft survival across every refresh path ────────────────
def probe_draft_survival() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = CandidateStore(Path(tmp))
        base = TermCandidate(id="c1", source="Alice", status="pending")
        doc = CandidateDocument(
            source_fingerprint="fp",
            extractor_version=1,
            suggestion_language="zh",
            candidates=(
                base.with_draft("zh", "爱丽丝", origin="user"),
                replace(base, id="c2", source="Bob").with_draft("zh", "", origin="user"),
            ),
        )
        store.save(doc)
        loaded = store.load()
        assert loaded is not None

        # AI refresh
        ai = apply_analysis_suggestions(
            loaded,
            [
                AnalysisSuggestion("c1", "person", "艾丽丝", "", "", "high"),
                AnalysisSuggestion("c2", "person", "鲍勃", "", "", "high"),
            ],
            target_language="zh",
        )
        record(
            "P3.ai_refresh",
            f"c1.draft={ai.candidates[0].draft_for('zh')!r} c2.draft={ai.candidates[1].draft_for('zh')!r}",
        )

        # local evidence refresh
        summary = EvidenceSummary(
            suggestions={"c1": ("艾丽丝", 3), "c2": ("鲍勃", 2)},
            evaluated=("c1", "c2"),
        )
        local = apply_evidence_suggestions(loaded, summary, target_language="zh")
        record(
            "P3.local_refresh",
            f"c1.draft={local.candidates[0].draft_for('zh')!r} c2.draft={local.candidates[1].draft_for('zh')!r}",
        )

        # refresh_local (machine channel refresh)
        refreshed = loaded.refresh_machine_channels("zh")
        record(
            "P3.refresh_local",
            f"c1.draft={refreshed.candidates[0].draft_for('zh')!r} c2.draft={refreshed.candidates[1].draft_for('zh')!r}",
        )

        # rescan (merge_rebuild) same fingerprint
        fresh = CandidateDocument(
            source_fingerprint="fp",
            extractor_version=1,
            suggestion_language="zh",
            candidates=(
                TermCandidate(id="cNEW1", source="Alice", frequency=9),
                TermCandidate(id="cNEW2", source="Bob", frequency=4),
            ),
        )
        merged = loaded.merge_rebuild(fresh)
        record(
            "P3.rescan_same_fp",
            f"c1.id={merged.candidates[0].id} draft={merged.candidates[0].draft_for('zh')!r} | "
            f"c2.id={merged.candidates[1].id} draft={merged.candidates[1].draft_for('zh')!r}",
        )

        # rescan with changed fingerprint
        fresh2 = replace(fresh, source_fingerprint="fp2")
        merged2 = loaded.merge_rebuild(fresh2)
        record(
            "P3.rescan_new_fp",
            f"c1.id={merged2.candidates[0].id} draft={merged2.candidates[0].draft_for('zh')!r} | "
            f"c2.id={merged2.candidates[1].id} draft={merged2.candidates[1].draft_for('zh')!r}",
        )

        # language switch projection
        switched = loaded.project_suggestions_for("en")
        record(
            "P3.language_switch",
            f"c1.draft(zh)={switched.candidates[0].draft_for('zh')!r} "
            f"c1.effective(zh)={switched.candidates[0].effective_target_for('zh')!r}",
        )

        # without_suggestions
        cleared = loaded.without_suggestions()
        record(
            "P3.without_suggestions",
            f"c1.draft={cleared.candidates[0].draft_for('zh')!r} c2.draft={cleared.candidates[1].draft_for('zh')!r}",
        )


# ── P4: legacy schema-1 attribution ───────────────────────────────────────
def probe_legacy_attribution() -> None:
    legacy_ai = {
        "schema_version": 1,
        "source_fingerprint": "fp",
        "extractor_version": 1,
        "suggestion_language": "zh",
        "candidates": [
            {
                "id": "c1",
                "source": "Alice",
                "status": "pending",
                "suggested_target": "艾丽斯",
                "ai_confidence": "high",
                "category_hint": "person",
            }
        ],
    }
    doc = CandidateDocument.from_dict(legacy_ai)
    state = doc.candidates[0].state_for("zh")
    record(
        "P4.schema1_with_ai_confidence",
        f"draft={state.draft_target!r} origin={state.draft_origin!r} "
        f"ai={state.ai_original.target if state.ai_original else None!r} "
        f"ai_source={state.ai_original.source if state.ai_original else None!r}",
    )
    schema2_repair = {
        "schema_version": 2,
        "source_fingerprint": "fp",
        "extractor_version": 1,
        "suggestion_language": "zh",
        "candidates": [
            {
                "id": "c1",
                "source": "Alice",
                "status": "pending",
                "suggested_target": "艾丽斯",
                "ai_confidence": "high",
                "category_hint": "person",
            }
        ],
    }
    doc2 = CandidateDocument.from_dict(schema2_repair)
    state2 = doc2.candidates[0].state_for("zh")
    record(
        "P4.schema2_repair_with_ai_confidence",
        f"draft={state2.draft_target!r} origin={state2.draft_origin!r} "
        f"ai={state2.ai_original.target if state2.ai_original else None!r} "
        f"ai_source={state2.ai_original.source if state2.ai_original else None!r}",
    )
    plain = {
        "schema_version": 2,
        "source_fingerprint": "fp",
        "extractor_version": 1,
        "suggestion_language": "zh",
        "candidates": [
            {"id": "c1", "source": "Alice", "status": "pending", "suggested_target": "艾丽斯"}
        ],
    }
    doc3 = CandidateDocument.from_dict(plain)
    state3 = doc3.candidates[0].state_for("zh")
    record(
        "P4.schema2_plain_suggestion",
        f"draft={state3.draft_target!r} origin={state3.draft_origin!r} ai={state3.ai_original!r}",
    )


# ── P5: adoption idempotency / re-adoption / ignore-with-intent ───────────
def probe_adoption() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        registry = BookRegistry(root / "books")
        context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
        books = context.glossary_store()
        runtime = BookRuntimeStore(context.runtime_db_path)
        try:
            store = CandidateStore(root / "candidates")
            cand = TermCandidate(id="c1", source="Alice", status="pending").with_draft(
                "zh", "爱丽丝", origin="user"
            )
            store.save(
                CandidateDocument(
                    source_fingerprint="fp",
                    extractor_version=1,
                    suggestion_language="zh",
                    candidates=(cand,),
                )
            )
            expected = store.load()
            assert expected is not None
            first = adopt_candidate(
                candidates=store,
                expected=expected,
                books=books,
                runtime=runtime,
                candidate_id="c1",
                language="zh",
                source="Alice",
                target="爱丽丝",
            )
            record(
                "P5.first_adoption",
                f"op={first.operation_id} rule={first.rule_committed} cand={first.candidate_updated} "
                f"status={first.status}",
            )
            # second adoption without operation id (user double click)
            updated = store.load()
            assert updated is not None
            second = adopt_candidate(
                candidates=store,
                expected=updated,
                books=books,
                runtime=runtime,
                candidate_id="c1",
                language="zh",
                source="Alice",
                target="爱丽丝",
            )
            rules = books.load().confirmed_rules()
            record(
                "P5.second_adoption",
                f"op={second.operation_id} status={second.status} rule_count={len(rules)} "
                f"target={rules[0].target if rules else None!r}",
            )
            # user edits the draft afterwards -> new revision, then adopts again
            newdoc = store.load()
            assert newdoc is not None
            edited = replace(
                newdoc,
                candidates=tuple(
                    c.with_draft("zh", "爱丽丝2", origin="user") if c.id == "c1" else c
                    for c in newdoc.candidates
                ),
            )
            store.save(edited)
            latest = store.load()
            assert latest is not None
            third = adopt_candidate(
                candidates=store,
                expected=latest,
                books=books,
                runtime=runtime,
                candidate_id="c1",
                language="zh",
                source="Alice",
                target="爱丽丝2",
            )
            rules3 = books.load().confirmed_rules()
            receipt_state = store.load().candidates[0].state_for("zh")
            record(
                "P5.new_draft_adoption",
                f"status={third.status} rule_target={rules3[0].target if rules3 else None!r} "
                f"receipt_input_rev={receipt_state.adoption_receipt.input_revision if receipt_state.adoption_receipt else None} "
                f"draft_rev={receipt_state.draft_revision}",
            )
            # ignore while an intent exists
            ignored_doc = store.load()
            assert ignored_doc is not None
            with_intent = replace(
                ignored_doc,
                candidates=tuple(
                    c.with_adoption_intent(
                        "zh",
                        {
                            "operation_id": "op-intent",
                            "candidate_id": c.id,
                            "language": "zh",
                            "input_channel": "draft",
                            "input_revision": c.state_for("zh").draft_revision,
                            "value_digest": "x",
                        },
                    )
                    if c.id == "c1"
                    else c
                    for c in ignored_doc.candidates
                ),
            )
            store.save(with_intent)
            before = store.load().candidates[0].state_for("zh")
            ignored = store.load().with_candidate_statuses({"c1": CANDIDATE_STATUS_IGNORED})
            store.save(ignored)
            after = store.load().candidates[0].state_for("zh")
            record(
                "P5.ignore_clears_intent",
                f"intent_before={before.adoption_intent is not None} "
                f"intent_after={after.adoption_intent is not None} "
                f"receipt_after={after.adoption_receipt is not None}",
            )
        finally:
            runtime.close()


# ── P6: group undo must not overwrite later edits / later rules ───────────
def probe_group_undo_conflicts() -> None:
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
        document = TranslationDocument(
            [
                TranslationRowShim("Alice arrived.", "艾丽斯来了。", "zh-hans", "row-0"),
            ]
        )
        record("P6.setup", f"row target={document.row(0).target!r} language={document.row(0).target_language!r}")


class TranslationRowShim:
    """Minimal stand-in for TranslationRow used by the probe only."""

    def __init__(self, source, target, language, row_id):
        self.source = source
        self.target = target
        self.target_language = language
        self.language_source = "user_edit"
        self.manually_edited = True
        self.edit_revision = 0
        self.row_id = row_id
        self.metadata_revision = 0
        self.term_metadata_revision = -1
        self.term_edit_revision = -1


def main() -> None:
    probe_learning_variants()
    probe_proposals()
    probe_draft_survival()
    probe_legacy_attribution()
    probe_adoption()
    out = Path(__file__).with_name("probe_round4_editing_output.txt")
    out.write_text(
        "\n".join(f"[{name}] {detail}" for name, detail in RESULTS), encoding="utf-8"
    )
    print("written", out)


if __name__ == "__main__":
    main()
