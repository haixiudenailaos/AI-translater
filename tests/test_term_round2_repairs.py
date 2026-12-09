"""Review regressions: safe inherited repair, external changes and legacy candidates."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_format_migration import BookFormatMigration
from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import BookStateMutation, upsert_alias_rule
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_consistency import PlanRow, forward_policy_key
from src.application.term_history_plan import build_history_plan
from src.application.term_policy_sets import (
    build_inherited_repair_preview,
    confirm_inherited_rule_repair,
)
from src.application.term_rule_changes import rule_catalog
from src.application.term_scoped_check import build_scoped_check
from src.application.translation_document import TranslationDocument
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule, TargetMatchMode
from src.domain.term_candidate import CandidateDocument, SuggestionState, TermCandidate
from src.infrastructure.book_runtime_store import BatchRecord, RowMetadata, UsageRecord
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.main_window import MainWindow


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "txt", source_path=tmp_path / "s.txt"
    )
    with context.runtime_store() as runtime:
        yield context, runtime


def external_file(tmp_path, rules):
    entities = tuple(
        BookEntity(f"external-{i}", label=r.source, rules=(r,)) for i, r in enumerate(rules)
    )
    path = tmp_path / "external.json"
    path.write_text(json.dumps(BookGlossaryDocument(entities=entities).to_dict()), encoding="utf-8")
    return path


def save_rule(context, runtime, target="Old", **kwargs):
    return (
        BookStateMutation(context.glossary_store(), runtime)
        .commit(
            lambda d: d.with_entities(
                upsert_alias_rule(
                    d.entities,
                    source="Alice",
                    target=target,
                    language="en",
                    origin="user_edit",
                    **kwargs,
                )
            )
        )
        .document
    )


@pytest.mark.parametrize("manual", [False, True])
def test_inherited_preview_never_publishes_full_row_as_old_term(book, manual):
    context, runtime = book
    rule = GlossaryRule("Alice", "New", "en")
    row = PlanRow(0, "row", "Alice smiled.", "Old smiled.", manual=manual, language="en")
    preview = build_inherited_repair_preview(
        language="en", rows=(row,), book_rules=(), inherited_rules=(rule,), mode_enabled=True
    )
    assert preview.candidates[0].observed_targets == (row.target,)
    assert confirm_inherited_rule_repair(
        store=context.glossary_store(),
        runtime=runtime,
        preview=preview,
        current_inherited_rules=lambda: (rule,),
    ).committed
    pending = context.glossary_store().load().consistency.pending_sync_changes
    assert not next(iter(pending.values())).retired_targets
    for plan in (
        build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=(row,),
            rules=(rule,),
            runtime_path=None,
            runtime_store=runtime,
            allow_manual_patches=True,
        ).plan,
        build_scoped_check(
            book_id=context.book_id,
            rows=(row,),
            rules_for_language=lambda _: (rule,),
            runtime=runtime,
            allow_manual_patches=True,
        ).plan,
    ):
        assert not plan.patches
        assert plan.retranslation_indices == (() if manual else (0,))
        assert plan.manual_pending_indices == ((0,) if manual else ())


def test_inherited_repair_still_uses_verified_term_history(book):
    context, runtime = book
    old, new = GlossaryRule("Alice", "Old", "en"), GlossaryRule("Alice", "New", "en")
    source, target = "Alice smiled.", "Old smiled."

    def sha(text):
        return hashlib.sha256(text.encode()).hexdigest()

    node = build_snapshot_node(CanonicalRuleEncoder().encode((old,)))
    runtime.save_commit(
        save_token="save",
        generation=1,
        output_digest=sha(target),
        rows=(
            RowMetadata("row", 0, source_sha=sha(source), target_sha=sha(target), language="en"),
        ),
        usage=(
            UsageRecord(
                "row",
                "en",
                "batch",
                node.digest,
                hits=("Alice",),
                source_sha=sha(source),
                target_sha=sha(target),
                metadata_revision=0,
                edit_revision=0,
            ),
        ),
        batches=(BatchRecord("batch", snapshot_digest=node.digest),),
        snapshot_nodes=(node,),
    )
    row = PlanRow(0, "row", source, target, language="en")
    plan = build_scoped_check(
        book_id=context.book_id, rows=(row,), rules_for_language=lambda _: (new,), runtime=runtime
    ).plan
    assert len(plan.patches) == 1
    assert plan.patches[0].apply(target) == "New smiled."


def test_external_replacement_atomically_records_old_value_pending_and_baseline(book, tmp_path):
    context, runtime = book
    # 用例验证未启用时的外部替换行为，显式关闭默认开启的本书模式。
    store = context.glossary_store()
    document = store.load()
    store.save(replace(document, consistency=replace(document.consistency, enabled=False)))
    before = save_rule(context, runtime)
    external = external_file(tmp_path, (BookAliasRule("Alice", "New", "en"),))
    result = BookFormatMigration(context).import_external_changes(
        external, runtime=runtime, accept=True
    )
    assert result.applied and result.changed_rules == 1
    document = context.glossary_store().load()
    assert document.confirmed_rules()[0].target == "New"
    assert document.consistency.requires_full_check
    assert document.consistency.pending_sync_changes["Alice\x1fen"].retired_targets == ("Old",)
    assert not document.consistency.enabled
    assert runtime.resolve_snapshot(
        document.consistency.last_observed_effective_rules_ref
    ) == rule_catalog((), document)
    assert (
        document.consistency.last_observed_global_digest == CanonicalRuleEncoder().encode(()).digest
    )
    revision = document.revision
    assert (
        BookFormatMigration(context)
        .import_external_changes(external, runtime=runtime, accept=True)
        .changed_rules
        == 0
    )
    assert context.glossary_store().load().revision == revision
    assert before.consistency.open_runs == document.consistency.open_runs


@pytest.mark.parametrize("change", ["delete", "variants", "mode", "pending"])
def test_external_preview_and_import_all_execution_differences(book, tmp_path, change):
    context, runtime = book
    save_rule(context, runtime, variants=("Ally",))
    old = context.glossary_store().load().entities[0].rules[0]
    changes = {
        "variants": {"target_variants": ("Alicia",)},
        "mode": {"target_match_mode": TargetMatchMode.CONTINUOUS},
        "pending": {"status": "pending"},
    }
    new = None if change == "delete" else replace(old, **changes[change])
    path = external_file(tmp_path, () if new is None else (new,))
    migration = BookFormatMigration(context)
    preview = migration.preview_external_changes(path)
    assert len(preview.changes) == 1 and preview.has_differences
    receipt = migration.import_external_changes(path, runtime=runtime, accept=True, preview=preview)
    assert receipt.applied and receipt.changed_rules == 1
    document = context.glossary_store().load()
    rules = [r for e in document.entities for r in e.rules]
    if new is None:
        assert not rules
    else:
        assert (
            rules[0].target,
            rules[0].target_variants,
            rules[0].target_match_mode,
            rules[0].status,
        ) == (new.target, new.target_variants, new.target_match_mode, new.status)
    assert document.consistency.requires_full_check


@pytest.mark.parametrize("change", ["delete", "pending"])
def test_external_withdrawal_protects_inherited_rules_without_touching_text(book, tmp_path, change):
    context, runtime = book
    save_rule(context, runtime)
    rules = () if change == "delete" else (BookAliasRule("Alice", "Old", "en", status="pending"),)
    path = external_file(tmp_path, rules)
    inherited = GlossaryRule("Alice", "Inherited", "en")
    row = PlanRow(0, "row", "Alice smiled.", "Old smiled.", manual=True, language="en")
    assert (
        BookFormatMigration(context)
        .import_external_changes(
            path, runtime=runtime, accept=True, rows=(row,), global_rules=(inherited,)
        )
        .applied
    )
    state = context.glossary_store().load().consistency
    assert forward_policy_key(row.row_id, inherited) in runtime.load_immutable_set(
        state.forward_only_policies_ref
    )
    assert row.target == "Old smiled." and row.manual


@pytest.mark.parametrize("failure", ["snapshot", "json", "global", "revision", "file", "runtime"])
def test_external_import_failure_preserves_authoritative_state(
    book, tmp_path, monkeypatch, failure
):
    context, runtime = book
    save_rule(context, runtime)
    path = external_file(tmp_path, (BookAliasRule("Alice", "New", "en"),))
    migration = BookFormatMigration(context)
    preview = migration.preview_external_changes(path)
    if failure == "snapshot":
        monkeypatch.setattr(
            runtime, "import_encoded_snapshot", Mock(side_effect=OSError("disk full"))
        )
    elif failure == "json":
        monkeypatch.setattr(
            "src.application.book_glossary_store.BookGlossaryStore.save",
            Mock(side_effect=OSError("disk full")),
        )
    elif failure == "revision":
        BookStateMutation(context.glossary_store(), runtime).commit(
            lambda d: replace(d, consistency=replace(d.consistency, pause_reason="new state"))
        )
    elif failure == "file":
        path.write_text("{}", encoding="utf-8")
    original = context.glossary_path.read_bytes()
    receipt = migration.import_external_changes(
        path,
        runtime=None if failure == "runtime" else runtime,
        accept=True,
        preview=preview,
        current_global_rules=(lambda: (GlossaryRule("Bob", "B", "en"),))
        if failure == "global"
        else None,
    )
    assert not receipt.applied
    assert context.glossary_path.read_bytes() == original


def test_import_merges_unobserved_global_change_with_local_change(book, tmp_path):
    context, runtime = book
    document = save_rule(context, runtime)
    old_global, new_global = GlossaryRule("Bob", "OldB", "en"), GlossaryRule("Bob", "NewB", "en")
    node, _ = runtime.import_encoded_snapshot(
        CanonicalRuleEncoder().encode(rule_catalog((old_global,), document))
    )
    BookStateMutation(context.glossary_store(), runtime).commit(
        lambda d: replace(
            d,
            consistency=replace(
                d.consistency,
                last_observed_effective_rules_ref=node.digest,
                last_observed_global_digest=CanonicalRuleEncoder().encode((old_global,)).digest,
            ),
        )
    )
    path = external_file(tmp_path, (BookAliasRule("Alice", "New", "en"),))
    assert (
        BookFormatMigration(context)
        .import_external_changes(path, runtime=runtime, accept=True, global_rules=(new_global,))
        .applied
    )
    state = context.glossary_store().load().consistency
    assert state.pending_sync_changes["Alice\x1fen"].retired_targets == ("Old",)
    assert state.pending_sync_changes["Bob\x1fen"].retired_targets == ("OldB",)
    assert set(runtime.resolve_snapshot(state.last_observed_effective_rules_ref)) == {
        GlossaryRule("Alice", "New", "en"),
        new_global,
    }


def test_import_pins_effective_snapshot_until_json_publication(book, tmp_path, monkeypatch):
    context, runtime = book
    path = external_file(tmp_path, (BookAliasRule("Alice", "New", "en"),))
    from src.application.book_glossary_store import BookGlossaryStore

    save = BookGlossaryStore.save

    def save_after_gc(store, document):
        runtime.gc(max_items=1000)
        assert runtime.resolve_snapshot(document.consistency.last_observed_effective_rules_ref)
        save(store, document)

    monkeypatch.setattr(BookGlossaryStore, "save", save_after_gc)
    assert (
        BookFormatMigration(context)
        .import_external_changes(path, runtime=runtime, accept=True)
        .applied
    )
    assert not any(token.startswith("external-import-") for token in runtime.list_prepare_tokens())


def candidate_document():
    draft = TermCandidate("draft", "Alice").with_draft("en", "Human draft", origin="user")
    draft = draft.with_draft("fr", "Brouillon", origin="user")
    blank = TermCandidate("blank", "Bob").with_ai_suggestion("en", SuggestionState("AI"))
    blank = blank.with_draft("en", "", origin="user")
    ai = TermCandidate("ai", "Carol").with_ai_suggestion(
        "en", SuggestionState("AI Carol", evidence_count=2)
    )
    other = TermCandidate(
        "other", "Dave", status="confirmed", confirmed_languages=("fr",)
    ).with_draft("fr", "French", origin="user")
    return CandidateDocument(candidates=(draft, blank, ai, other), suggestion_language="fr")


@pytest.mark.parametrize(
    "language,expected",
    [("en", ["Human draft", "", "AI Carol", ""]), ("fr", ["Brouillon", "", "", "French"])],
)
def test_legacy_candidate_projection_uses_selected_channels_and_preserves_empty(language, expected):
    document = candidate_document()
    original = document.to_dict()
    payload = document.to_legacy_dict(language)
    assert payload["schema_version"] == 1
    assert [c["suggested_target"] for c in payload["candidates"]] == expected
    assert all("language_states" not in c for c in payload["candidates"])
    assert payload["candidates"][-1]["status"] == ("confirmed" if language == "fr" else "pending")
    assert document.to_dict() == original


def test_export_candidates_is_independent_and_readable_by_frozen_old_reader(book, tmp_path):
    context, _ = book
    store = CandidateStore(context.directory)
    store.save(candidate_document())
    original = store.candidates_path.read_bytes()
    result = BookFormatMigration(context).export_legacy_copy(
        tmp_path / "legacy",
        project_id="0123456789abcdef",
        source_text="Alice",
        target_text="Old",
        candidate_language="en",
    )
    path = result.destination / "0123456789abcdef.terms" / "term_candidates.json"
    assert path.is_file() and store.candidates_path.read_bytes() == original
    fixture = (
        Path(__file__).parent / "fixtures/legacy_reader_2026_12_03/src/domain/term_candidate.py.txt"
    )
    script = """
import json, sys, types
from pathlib import Path
module = types.ModuleType('legacy_candidates')
sys.modules[module.__name__] = module
exec(compile(Path(sys.argv[1]).read_text(encoding='utf-8'), sys.argv[1], 'exec'), module.__dict__)
document = module.CandidateDocument.from_dict(json.loads(Path(sys.argv[2]).read_text(encoding='utf-8')))
assert document.schema_version == 1 and document.suggestion_language == 'en'
assert [c.suggested_target for c in document.candidates] == ['Human draft', '', 'AI Carol', '']
assert document.candidates[-1].status == 'pending'
print('legacy_candidate_read_ok')
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", script, str(fixture), str(path)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert "legacy_candidate_read_ok" in completed.stdout


def test_legacy_export_requires_language_and_keeps_unscoped_draft_unassigned(book, tmp_path):
    context, _ = book
    document = CandidateDocument(
        candidates=(TermCandidate("c", "Alice").with_draft("", "Unknown", origin="legacy_unknown"),)
    )
    CandidateStore(context.directory).save(document)
    with pytest.raises(ValueError, match="语言"):
        BookFormatMigration(context).export_legacy_copy(
            tmp_path / "cancelled", project_id="0123456789abcdef"
        )
    assert not list((tmp_path / "cancelled").rglob("term_candidates.json"))
    assert document.to_legacy_dict("en")["candidates"][0]["suggested_target"] == ""


def window_for_import(context, runtime, monkeypatch, path):
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.root = None
    window._document = TranslationDocument()
    window._document.replace(["Alice smiled."], ["Old smiled."])
    window._current_book_context = lambda: context
    window._book_save_coordinator = SimpleNamespace(runtime=runtime)
    window.translation_controller = SimpleNamespace(is_translating=False, is_cancelling=False)
    window.config_manager = SimpleNamespace(
        get_glossary=lambda: {"terms": []}, glossary_load_error=""
    )
    for name in (
        "update_status",
        "_ensure_term_storage_writable",
        "_invalidate_term_sync_work",
        "_release_book_write_if_idle",
        "_refresh_term_consistency_control",
        "_start_term_consistency_repair",
    ):
        setattr(window, name, Mock())
    window._acquire_book_write_lease = Mock(return_value=True)
    monkeypatch.setattr("src.ui.main_window.filedialog.askopenfilename", lambda **kw: str(path))
    monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **kw: True)
    monkeypatch.setattr("src.ui.main_window.messagebox.showerror", Mock())
    return window


def test_external_ui_only_schedules_free_check_and_leaves_text_unchanged(
    book, tmp_path, monkeypatch
):
    context, runtime = book
    path = external_file(tmp_path, (BookAliasRule("Alice", "New", "en"),))
    window = window_for_import(context, runtime, monkeypatch, path)
    window.import_external_book_changes()
    window._start_term_consistency_repair.assert_called_once_with(auto=True, check_only=True)
    window._invalidate_term_sync_work.assert_called_once()
    assert window._document.target_lines() == ["Old smiled."]


@pytest.mark.parametrize("cancel", ["confirmation", "lease"])
def test_external_ui_cancel_or_denied_lease_never_changes_rules(
    book, tmp_path, monkeypatch, cancel
):
    context, runtime = book
    path = external_file(tmp_path, (BookAliasRule("Alice", "New", "en"),))
    window = window_for_import(context, runtime, monkeypatch, path)
    original = context.glossary_path.read_bytes()
    if cancel == "confirmation":
        monkeypatch.setattr("src.ui.main_window.messagebox.askyesno", lambda *a, **kw: False)
    else:
        window._acquire_book_write_lease.return_value = False
    window.import_external_book_changes()
    assert context.glossary_path.read_bytes() == original
    window._start_term_consistency_repair.assert_not_called()


def test_legacy_ui_language_cancellation_does_not_create_copy(book, tmp_path, monkeypatch):
    context, _ = book
    CandidateStore(context.directory).save(candidate_document())
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.root = None
    window._current_book_context = lambda: context
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["Old"])
    window.file_importer = SimpleNamespace(current_source_path=None, current_target_path=None)
    window._prompt_language_dialog = Mock(return_value=None)
    destination = tmp_path / "copy"
    monkeypatch.setattr("src.ui.main_window.filedialog.askdirectory", lambda **kw: str(destination))
    window.export_legacy_compatible_copy()
    assert not destination.exists()
    window._prompt_language_dialog.assert_called_once()


def test_epub_export_places_candidates_in_independent_mapping(tmp_path):
    mapping = tmp_path / "mapping"
    mapping.mkdir()
    source = tmp_path / "book.epub"
    source.write_bytes(b"epub-source")
    (mapping / "content_mapping.json").write_text(
        json.dumps(
            {
                "content_mappings": {
                    "row": {"line_number": 0, "original_text": "Alice", "translated_text": "Old"}
                }
            }
        ),
        encoding="utf-8",
    )
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "epub", mapping_dir=mapping, source_path=source
    )
    candidates = CandidateStore(mapping)
    candidates.save(candidate_document())
    original = candidates.candidates_path.read_bytes()
    result = BookFormatMigration(context).export_legacy_copy(
        tmp_path / "legacy",
        project_id="0123456789abcdef",
        source_text="Alice",
        target_text="Old",
        candidate_language="fr",
    )
    path = result.destination / "mapping/term_candidates.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1 and payload["suggestion_language"] == "fr"
    assert payload["candidates"][0]["suggested_target"] == "Brouillon"
    assert candidates.candidates_path.read_bytes() == original


def test_legacy_ui_passes_explicit_language_including_regional_codes(book, tmp_path, monkeypatch):
    context, _ = book
    candidate = TermCandidate("c", "Alice").with_draft("en-gb", "British", origin="user")
    CandidateStore(context.directory).save(CandidateDocument(candidates=(candidate,)))
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.root = None
    window._current_book_context = lambda: context
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["Old"])
    window.file_importer = SimpleNamespace(current_source_path=None, current_target_path=None)
    window._prompt_language_dialog = Mock(return_value="en-gb")
    destination = tmp_path / "copy"
    monkeypatch.setattr("src.ui.main_window.filedialog.askdirectory", lambda **kw: str(destination))
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", Mock())
    window.export_legacy_compatible_copy()
    assert "en-gb" in window._prompt_language_dialog.call_args.kwargs["extra_languages"]
    payload = json.loads(
        next(destination.rglob("term_candidates.json")).read_text(encoding="utf-8")
    )
    assert payload["suggestion_language"] == "en-gb"
    assert payload["candidates"][0]["suggested_target"] == "British"
