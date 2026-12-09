"""Eight guidance/round-three fixes: real storage and UI command regressions."""

import sqlite3
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator, load_row_seeds
from src.application.book_state_mutation import BookStateMutation, find_alias_rule
from src.application.candidate_confirmation import adopt_candidate
from src.application.candidate_store import CandidateStore
from src.application.cell_edit_stack import CellRowState
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.term_consistency import (
    FragmentPatch,
    PlanRow,
    TermConsistencyPlan,
    build_term_consistency_plan,
    forward_policy_key,
    rule_execution_digest,
)
from src.application.term_consistency_coordinator import TermConsistencyCoordinator
from src.application.term_group_undo import redo_term_change_group, undo_term_change_group
from src.application.term_rule_changes import prepare_rule_transition
from src.application.term_run_guard import repair_attempt_entry
from src.application.term_sync_history import (
    MetadataRowChange,
    TermChangeGroupEntry,
    TermSyncHistory,
)
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule, TargetMatchMode
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.infrastructure.book_runtime_store import (
    RUNTIME_SCHEMA_VERSION,
    BookRuntimeStore,
    RuntimeStoreError,
)
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    saver = BookSaveCoordinator(context)
    yield context, saver
    saver.close()


def candidate_window(context, runtime, monkeypatch):
    store = CandidateStore(context.directory)
    store.save(
        CandidateDocument(
            suggestion_language="zh",
            candidates=(TermCandidate("c", "Alice").with_draft("zh", "Alice New", origin="user"),),
        )
    )
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.window = object()
    window.book_store = context.glossary_store()
    window._book_document = window.book_store.load()
    window._book_loaded = True
    window._candidate_store = store
    window._candidate_document = store.load()
    window._selected_candidate_ids = lambda: ["c"]
    window._current_target_language = lambda: "zh"
    window._suggestions_usable_for = lambda language: True
    window.candidate_target_var = SimpleNamespace(get=lambda: "Alice New")
    window.book_runtime_provider = lambda: runtime
    window.book_write_guard = Mock()
    window._scope = SimpleNamespace(get=lambda: "global")
    window._render_candidates = Mock()
    window.load_candidates = Mock()
    window._all_global_rules = lambda: ()
    for name in ("showwarning", "showerror", "showinfo"):
        monkeypatch.setattr(f"src.ui.glossary_window.messagebox.{name}", Mock())
    return window


@pytest.mark.parametrize("failure", ["missing", "runtime_error", "guard"])
def test_candidate_failure_keeps_draft_and_never_publishes(book, monkeypatch, failure):
    context, saver = book
    window = candidate_window(context, saver.runtime, monkeypatch)
    before = window.book_store.load()
    if failure == "missing":
        window.book_runtime_provider = lambda: None
    elif failure == "runtime_error":
        window.book_runtime_provider = Mock(side_effect=RuntimeError("recovery required"))
    else:
        window.book_write_guard.side_effect = RuntimeError("write lease unavailable")
    window.confirm_selected_candidates()
    assert window.book_store.load() == before
    candidate = window._candidate_store.load().candidates[0]
    assert candidate.state_for("zh").draft_target == "Alice New"
    assert candidate.status == "pending"
    assert candidate.state_for("zh").adoption_receipt is None
    assert candidate.state_for("zh").adoption_intent is None


def test_application_adoption_requires_runtime_before_intent(book):
    context, _ = book
    candidates = CandidateStore(context.directory)
    candidates.save(
        CandidateDocument(
            candidates=(TermCandidate("c", "Alice").with_draft("zh", "A", origin="user"),)
        )
    )
    expected = candidates.load()
    before = context.glossary_store().load()
    result = adopt_candidate(
        candidates=candidates,
        expected=expected,
        books=context.glossary_store(),
        runtime=None,
        candidate_id="c",
        language="zh",
        source="Alice",
        target="A",
    )
    assert not result.rule_committed
    assert candidates.load() == expected
    assert context.glossary_store().load() == before


def test_paid_slot_survives_group_undo_redo_and_reopen(book):
    context, saver = book
    doc = TranslationDocument()
    doc.replace(
        ["Alice"], ["wrong"], seeds=[RowSeed(row_id="r", language="zh", language_source="machine")]
    )
    before = replace(doc.row(0))
    digest = rule_execution_digest((GlossaryRule("Alice", "A", "zh"),))
    entry = repair_attempt_entry(before, "zh", digest)
    assert saver.runtime.reserve_term_attempts((entry,), "paid")
    doc.update_term_translation(0, "still wrong", target_language="zh")
    row = doc.row(0)
    group = TermChangeGroupEntry(
        "g",
        "2026-12-07T00:00:00+00:00",
        "committed",
        propagated_rows=(
            MetadataRowChange(
                row_id="r",
                index=0,
                before_language="zh",
                after_language="zh",
                before_source="machine",
                after_source="machine",
                before_revision=before.metadata_revision,
                after_revision=row.metadata_revision,
                before_edit_revision=before.edit_revision,
                after_edit_revision=row.edit_revision,
                before_target=before.target,
                after_target=row.target,
                rule_keys=("Alice\x1fzh",),
            ),
        ),
    )
    history = TermSyncHistory(context.history_dir)
    history.record_group(group)
    for _ in range(2):
        assert (
            undo_term_change_group(
                document=doc,
                entry=group,
                store=context.glossary_store(),
                runtime=saver.runtime,
                history=history,
            ).applied_rows
            == 1
        )
        assert (
            redo_term_change_group(
                document=doc,
                entry=group,
                store=context.glossary_store(),
                runtime=saver.runtime,
                history=history,
            ).applied_rows
            == 1
        )
        assert saver.runtime.available_term_attempts(
            (repair_attempt_entry(row, "zh", digest),)
        ) == (False,)
    assert row.edit_revision > before.edit_revision
    saver.prepare("save")
    saver.commit(
        save_token="save",
        generation=doc.version,
        target_lines=doc.snapshot_targets()[1],
        row_payload=doc.metadata_snapshot(),
    )
    reopened = TranslationDocument()
    reopened.replace(
        doc.source_lines(),
        doc.target_lines(),
        seeds=load_row_seeds(context, doc.source_lines(), doc.target_lines()),
    )
    assert saver.runtime.available_term_attempts(
        (repair_attempt_entry(reopened.row(0), "zh", digest),)
    ) == (False,)
    # Actual user input grants a new authorization, but undo returns to the used one.
    state = CellRowState.capture(reopened.row(0))
    reopened.update_target(0, "user spelling", manually_edited=True)
    row = reopened.row(0)
    assert saver.runtime.available_term_attempts((repair_attempt_entry(row, "zh", digest),)) == (
        True,
    )
    assert reopened.restore_cell_state(
        0, state, edit_revision=row.edit_revision, metadata_revision=row.metadata_revision
    )
    assert saver.runtime.available_term_attempts((repair_attempt_entry(row, "zh", digest),)) == (
        False,
    )


def test_schema4_upgrade_preserves_legacy_slots_and_future_version_is_untouched(tmp_path):
    path = tmp_path / "runtime.sqlite3"
    with BookRuntimeStore(path) as runtime:
        runtime.reserve_term_attempts((("slot", "r", "attempt"),), "paid")
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE document_rows DROP COLUMN term_metadata_revision")
        db.execute("ALTER TABLE document_rows DROP COLUMN term_edit_revision")
        db.execute("PRAGMA user_version=4")
    with BookRuntimeStore(path) as runtime:
        assert (
            runtime._connection.execute("PRAGMA user_version").fetchone()[0]
            == RUNTIME_SCHEMA_VERSION
        )
        assert runtime.available_term_attempts((("slot", "r", "attempt"),)) == (False,)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=999")
    original = path.read_bytes()
    with pytest.raises(RuntimeStoreError):
        BookRuntimeStore(path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("key", [("Alicia", "zh"), ("Alice", "zh-tw")])
def test_update_term_replaces_original_binding_and_preserves_entity(book, monkeypatch, key):
    context, saver = book
    store = context.glossary_store()
    original = BookAliasRule(
        "Alice", "Old", "zh", candidate_id="c", operation_id="op", retired_targets=("Older",)
    )
    store.save(
        store.load().with_entities(
            (BookEntity("e", label="Person", rules=(original, BookAliasRule("Al", "Al", "zh"))),)
        )
    )
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.book_store = store
    window._scope = SimpleNamespace(get=lambda: "book")
    window.term_tree = SimpleNamespace(
        selection=lambda: ["one"], item=lambda _: {"values": ["Alice", "Old", "person", "zh"]}
    )
    window._edited_book_rule = lambda: BookAliasRule(*key[:1], "New", key[1])
    window.edit_category_var = SimpleNamespace(get=lambda: "person")
    window._ensure_book_document = store.load
    window._apply_book_change = lambda mutation: BookStateMutation(store, saver.runtime).commit(
        mutation
    )
    window._after_book_edit = Mock()
    window.update_term()
    result = store.load()
    assert find_alias_rule(result.entities, "Alice", "zh") is None
    owner, rule = find_alias_rule(result.entities, *key)
    assert owner.id == "e"
    assert find_alias_rule(result.entities, "Al", "zh")
    assert (rule.candidate_id, rule.operation_id) == ("c", "op")
    assert set(rule.retired_targets) == {"Old", "Older"}
    assert rule.value_digest


def test_replacement_retains_provenance_and_recomputes_digest():
    old = BookAliasRule(
        "Alice",
        "Old",
        "zh",
        candidate_id="c",
        operation_id="op",
        value_digest="stale",
        retired_targets=("Older",),
    )
    doc = BookGlossaryDocument("book", entities=(BookEntity("e", rules=(old,)),))
    result = GlossaryWindow._upsert_book_rule(
        SimpleNamespace(), BookAliasRule("Alice", "New", "zh"), "person", document=doc
    )
    rule = find_alias_rule(result.entities, "Alice", "zh")[1]
    assert (rule.candidate_id, rule.operation_id) == ("c", "op")
    assert set(rule.retired_targets) == {"Old", "Older"}
    assert rule.value_digest and rule.value_digest != "stale"


def test_candidate_adoption_keeps_matching_variants_and_new_receipt(book, monkeypatch):
    context, saver = book
    store = context.glossary_store()
    old = BookAliasRule(
        "Alice",
        "Old",
        "zh",
        TargetMatchMode.WORD,
        ("Approved",),
        candidate_id="previous",
        operation_id="old-op",
        retired_targets=("Older",),
    )
    store.save(store.load().with_entities((BookEntity("e", rules=(old,)),)))
    window = candidate_window(context, saver.runtime, monkeypatch)
    window.confirm_selected_candidates()
    rule = find_alias_rule(store.load().entities, "Alice", "zh")[1]
    assert rule.target == "Alice New"
    assert rule.target_match_mode is TargetMatchMode.WORD
    assert rule.target_variants == ("Approved",)
    assert set(rule.retired_targets) == {"Old", "Older"}
    receipt = window._candidate_store.load().candidates[0].state_for("zh").adoption_receipt
    assert rule.candidate_id == "c" and rule.operation_id == receipt.operation_id != "old-op"
    assert rule.value_digest


@pytest.mark.parametrize("scope", ["global", "book"])
@pytest.mark.parametrize("inherited_language", ["zh", "zh-cn"])
def test_explicit_book_term_inherits_effective_rule_and_queues_when_disabled(
    book, monkeypatch, inherited_language, scope
):
    context, saver = book
    # 用例验证“未启用一致性时仍排队”，显式关闭默认开启的本书模式。
    store = context.glossary_store()
    book_document = store.load()
    store.save(
        replace(book_document, consistency=replace(book_document.consistency, enabled=False))
    )
    window = MainWindow.__new__(MainWindow)
    window._term_action_allowed = lambda **kwargs: True
    window._release_book_write_if_idle = Mock()
    window.root = object()
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["New"], seeds=[RowSeed(row_id="r", language="zh-cn")])
    window._selected_row_indices = lambda: [0]
    window._book_glossary_store_for_state = context.glossary_store
    window._term_sync_history = lambda: TermSyncHistory(context.history_dir)
    window._acquire_book_write_lease = lambda purpose: True
    window._book_save_coordinator = saver
    window._on_book_rules_changed = Mock()
    window.update_status = Mock()
    inherited = GlossaryRule(
        "Alice", "Old", inherited_language, TargetMatchMode.WORD, ("Approved",)
    )
    window.config_manager = SimpleNamespace(
        get_glossary=lambda: {
            "terms": [
                {
                    "source": "Alice",
                    "target": "Old",
                    "target_language": inherited_language,
                    "target_match_mode": "word",
                    "target_variants": ["Approved"],
                }
            ]
        }
    )
    if scope == "book":
        store = context.glossary_store()
        store.save(
            store.load().with_entities(
                (
                    BookEntity(
                        "parent",
                        rules=(
                            BookAliasRule(
                                "Alice",
                                "Old",
                                inherited_language,
                                TargetMatchMode.WORD,
                                ("Approved",),
                            ),
                        ),
                    ),
                )
            )
        )
        window.config_manager = SimpleNamespace(get_glossary=lambda: {"terms": []})
    monkeypatch.setattr(
        "src.ui.main_window.simpledialog.askstring", Mock(side_effect=["Alice", "New"])
    )
    window.set_selected_book_term()
    result = context.glossary_store().load()
    rule = find_alias_rule(result.entities, "Alice", "zh-cn")[1]
    assert rule.target_match_mode is TargetMatchMode.WORD
    assert rule.target_variants == ("Approved",)
    assert rule.retired_targets == ("Old",)
    assert not result.consistency.enabled
    assert any(
        item.rule_key == "Alice\x1fzh-cn" and "Old" in item.retired_targets
        for item in result.consistency.pending_sync_changes.values()
    )
    window._on_book_rules_changed.assert_not_called()


def test_same_value_readoption_releases_only_relevant_forward_policy_atomically(book):
    context, saver = book
    store = context.glossary_store()
    inherited = (GlossaryRule("Alice", "New", "zh"), GlossaryRule("Bob", "B", "zh"))
    store.save(
        store.load().with_entities((BookEntity("e", rules=(BookAliasRule("Alice", "Old", "zh"),)),))
    )
    rows = (PlanRow(0, "r", "Alice Bob", "Old B", False, "zh"),)
    mutation = BookStateMutation(store, saver.runtime)
    mutation.commit(
        lambda current: prepare_rule_transition(
            current,
            current.with_entities(()),
            global_rules=inherited,
            runtime=saver.runtime,
            rows=rows,
        )
    )
    current = store.load()
    protected = saver.runtime.update_immutable_set(
        current.consistency.forward_only_policies_ref,
        additions=(forward_policy_key("r", inherited[1]),),
    )
    mutation.commit(
        lambda current: replace(
            current,
            consistency=replace(
                current.consistency, forward_only_policies_ref=protected, pending_sync_changes={}
            ),
        )
    )
    new_entities = (BookEntity("new", rules=(BookAliasRule("Alice", "New", "zh"),)),)

    def adopt(current):
        return prepare_rule_transition(
            current,
            current.with_entities(new_entities),
            global_rules=inherited,
            runtime=saver.runtime,
            rows=rows,
        )

    # Simulate failure after SQLite preparation: published JSON keeps its old policies.
    original_save = store.save
    store.save = Mock(side_effect=OSError("publication failed"))
    with pytest.raises((OSError, RuntimeError)):
        mutation.commit(adopt)
    store.save = original_save
    assert store.load().consistency.forward_only_policies_ref == protected
    mutation.commit(adopt)
    result = store.load()
    policies = saver.runtime.load_immutable_set(result.consistency.forward_only_policies_ref)
    assert policies == frozenset((forward_policy_key("r", inherited[1]),))
    assert result.consistency.pending_sync_changes
    plan = build_term_consistency_plan(
        book_id=context.book_id,
        language="zh",
        rows=rows,
        rules=inherited,
        protected=policies,
    )
    assert not plan.protected_indices


def test_patch_message_distinguishes_rows_and_fragments():
    doc = TranslationDocument()
    doc.replace(["Alice"], ["Old Old"], seeds=[RowSeed(row_id="r", language="zh")])
    patches = tuple(
        FragmentPatch(0, "r", ("Alice", "zh"), "Alice", "Old", "New", span, "Old Old", 0)
        for span in ((0, 3), (4, 7))
    )
    coordinator = TermConsistencyCoordinator(doc)
    result = coordinator.execute(TermConsistencyPlan("book", "zh", "ok", "rules", patches=patches))
    assert result.applied == 1 and "已修补 1 行" in result.message
    stale = coordinator.execute(
        TermConsistencyPlan("book", "zh", "stale", "rules", patches=patches)
    )
    assert stale.conflicts == 2 and "冲突 2 个片段" in stale.message
    skipped = tuple(replace(patch, span=(-1, -1)) for patch in patches)
    result = coordinator.execute(
        TermConsistencyPlan("book", "zh", "skip", "rules", patches=skipped)
    )
    assert result.skipped == 2 and "跳过 2 个片段" in result.message


@pytest.mark.parametrize("destination", ["missing", "other", "NEW"])
def test_entity_rebinding_never_duplicates_or_loses_existing_provenance(destination):
    from src.ui.glossary_window import NEW_ENTITY_MARKER

    old = BookAliasRule(
        "Alice", "Old", "zh", candidate_id="c", operation_id="op", retired_targets=("Older",)
    )
    doc = BookGlossaryDocument(
        "book",
        entities=(
            BookEntity("owner", label="Person", rules=(old,)),
            BookEntity("other", label="Other"),
        ),
    )
    selected = NEW_ENTITY_MARKER if destination == "NEW" else destination
    result = GlossaryWindow._upsert_book_rule(
        SimpleNamespace(),
        BookAliasRule("Alice", "New", "zh"),
        "person",
        document=doc,
        entity_id=selected,
    )
    bindings = [
        (entity, rule)
        for entity in result.entities
        for rule in entity.rules
        if rule.key == ("Alice", "zh")
    ]
    assert len(bindings) == 1
    entity, rule = bindings[0]
    assert rule.candidate_id == "c" and rule.operation_id == "op"
    assert set(rule.retired_targets) == {"Old", "Older"}
    if destination == "missing":
        assert entity.id == "owner" and entity.label == "Person"
    elif destination == "other":
        assert entity.id == "other"
    else:
        assert entity.id not in {"owner", "other"}
