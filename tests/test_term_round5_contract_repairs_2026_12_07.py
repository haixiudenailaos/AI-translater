"""Recovery isolation, capacity hysteresis, learned protections and dispatch reuse."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import src.application.glossary_runtime as glossary_runtime
from src.application.book_glossary_store import BookGlossaryStore
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.format_receipts import prepare_publication
from src.application.glossary_activity import encode_rules
from src.application.glossary_runtime import GlossaryRuntime, build_snapshot
from src.application.term_consistency import (
    build_term_consistency_plan,
    forward_policy_key,
)
from src.application.term_rule_changes import prepare_rule_transition
from src.application.term_run_guard import repair_attempt_entry
from src.application.translation_document import RowSeed, TranslationDocument
from src.core.translator import resolve_batch_glossary
from src.domain.book_consistency import ConsistencyState, classify_capacity
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument
from src.infrastructure.atomic_file import write_json_atomic
from src.ui.main_window import MainWindow
from tests.test_dynamic_glossary_translation import GlossaryConfigManager


def test_rebuild_published_corrupt_candidates_can_reopen_and_save(tmp_path):
    store = CandidateStore(tmp_path)
    store.save(CandidateDocument(source_fingerprint="old"))
    damaged = b'{"draft":'
    store.candidates_path.write_bytes(damaged)
    store.rebuild_corrupt(
        CandidateDocument(source_fingerprint="fresh"),
        expected_digest=hashlib.sha256(damaged).hexdigest(),
    )
    reopened = CandidateStore(tmp_path)
    assert reopened.load().source_fingerprint == "fresh"
    reopened.save(CandidateDocument(source_fingerprint="next"))
    assert reopened.load().source_fingerprint == "next"
    assert (tmp_path / "term_candidates.corrupt.json").read_bytes() == damaged


def test_rebuild_can_finish_receipt_after_publication_failure(tmp_path, monkeypatch):
    import src.application.format_receipts as receipts

    store = CandidateStore(tmp_path)
    store.save(CandidateDocument(source_fingerprint="old"))
    damaged = b"{"
    store.candidates_path.write_bytes(damaged)
    with monkeypatch.context() as patch:
        patch.setattr(receipts, "record_publication", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            store.rebuild_corrupt(
                CandidateDocument(source_fingerprint="fresh"),
                expected_digest=hashlib.sha256(damaged).hexdigest(),
            )
    assert CandidateStore(tmp_path).load().source_fingerprint == "fresh"
    assert not list(tmp_path.glob("format_write_*.pending.json"))


@pytest.mark.parametrize("kind", ["write", "upgrade"])
def test_shared_legacy_directory_does_not_resume_another_books_intent(tmp_path, kind):
    a = BookGlossaryStore(tmp_path / "a.book_glossary.json")
    b = BookGlossaryStore(tmp_path / "b.book_glossary.json")
    a.save(BookGlossaryDocument(book_id="a"))
    b.save(BookGlossaryDocument(book_id="b"))
    prepared = {
        "upgrade_id": "",
        "path": str(a.path.resolve()),
        "before_digest": "0" * 64,
        "expected_digest": "1" * 64,
        "schema": 2,
    }
    identity = hashlib.sha256(str(a.path.resolve()).encode()).hexdigest()[:16]
    pending = tmp_path / (
        "format_upgrade_pending.json"
        if kind == "upgrade"
        else f"format_write_{identity}.pending.json"
    )
    write_json_atomic(pending, prepared)
    before = a.path.read_bytes(), pending.read_bytes()
    assert b.load().book_id == "b"
    b.save(replace(b.load(), revision=1))
    assert b.load().revision == 1
    assert (a.path.read_bytes(), pending.read_bytes()) == before
    assert a.load() is None and a.corrupt_error


def test_shared_directory_recovers_only_the_requested_completed_write(tmp_path):
    a = BookGlossaryStore(tmp_path / "a.book_glossary.json")
    b = BookGlossaryStore(tmp_path / "b.book_glossary.json")
    a.save(BookGlossaryDocument(book_id="a"))
    b.save(BookGlossaryDocument(book_id="b"))
    updated = replace(a.load(), revision=2)
    prepare_publication(tmp_path, a.path, updated.to_dict())
    write_json_atomic(a.path, updated.to_dict())
    assert b.load().book_id == "b"
    assert len(list(tmp_path.glob("format_write_*.pending.json"))) == 1
    assert a.load().revision == 2
    assert not list(tmp_path.glob("format_write_*.pending.json"))


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice arrived.\nAlice arrived."
    )
    saver = BookSaveCoordinator(context)
    try:
        yield context, saver
    finally:
        saver.close()


def window(book):
    context, saver = book
    win = MainWindow.__new__(MainWindow)
    win.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    win._book_context = context
    win._book_save_coordinator = saver
    win._document = TranslationDocument()
    win._undo_stack = []
    win._redo_stack = []
    win.update_status = Mock()
    win.root = SimpleNamespace(after=Mock())
    win._queue_term_group_completion = Mock()
    return win


def test_capacity_pause_survives_cleanup_and_reopen_until_explicit_continue(book):
    context, _ = book
    win = window(book)
    size = [400]
    win._term_capacity_state = lambda: (classify_capacity(size[0] << 20), size[0] << 20)
    assert not win._allow_paid_term_work("repair")
    assert context.glossary_store().load().consistency.capacity_paused
    for mib in (300, 256, 240):
        size[0] = mib
        assert not win._allow_paid_term_work("repair")
    # A normal free check/mode change may replace its status text; the latch persists.
    BookStateMutation(context.glossary_store(), book[1].runtime).commit(
        lambda doc: replace(doc, consistency=replace(doc.consistency, pause_reason=""))
    )
    reopened = window(book)
    reopened._term_capacity_state = win._term_capacity_state
    assert not reopened._allow_paid_term_work("repair")
    size[0] = 300
    assert not reopened._resume_term_capacity_pause()
    size[0] = 240
    assert reopened._resume_term_capacity_pause()
    assert reopened._allow_paid_term_work("repair")
    assert not context.glossary_store().load().consistency.capacity_paused


def test_capacity_resume_keeps_pause_on_failed_validation(book, monkeypatch):
    context, saver = book
    win = window(book)
    win._set_term_pause_reason("存储容量：paused")
    win._term_capacity_state = lambda: ("ok", 240 << 20)
    monkeypatch.setattr(
        saver.runtime, "validate_recovery_references", Mock(side_effect=ValueError("missing base"))
    )
    assert not win._resume_term_capacity_pause()
    assert context.glossary_store().load().consistency.capacity_paused
    assert not win._allow_paid_term_work("repair")


def test_legacy_capacity_pause_is_migrated_without_a_new_fee_authorization():
    state = ConsistencyState.from_dict({"pause_reason": "存储容量：paused"})
    assert state.capacity_paused
    assert ConsistencyState.from_dict(state.to_dict()).capacity_paused


def test_manual_readoption_atomically_releases_only_its_protection(book):
    context, saver = book
    store = context.glossary_store()
    inherited = (GlossaryRule("Alice", "Approved", "en"), GlossaryRule("Bob", "B", "en"))
    store.save(
        replace(
            store.load(),
            entities=(BookEntity("e", rules=(BookAliasRule("Alice", "Old", "en"),)),),
            consistency=ConsistencyState(enabled=True),
        )
    )
    win = window(book)
    win._document.replace(["Alice arrived."] * 2, ["Approved arrived.", "Old arrived."])
    for index in range(2):
        win._document.annotate_target_language(index, "en")
    rows = win._term_rule_rows()
    mutation = BookStateMutation(store, saver.runtime)
    mutation.commit(
        lambda doc: prepare_rule_transition(
            doc, doc.with_entities(()), global_rules=inherited, runtime=saver.runtime, rows=rows
        )
    )
    unrelated = forward_policy_key(win._document.row(1).row_id, inherited[1])
    mutation.commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                forward_only_policies_ref=saver.runtime.update_immutable_set(
                    doc.consistency.forward_only_policies_ref, additions=(unrelated,)
                ),
            ),
        )
    )
    win.config_manager = SimpleNamespace(
        get_glossary=lambda: {"terms": json.loads(encode_rules(inherited))},
    )
    win._effective_glossary_rules = lambda language=None: (
        store.load().confirmed_rules() or inherited
    )
    for old, new in (("Approved arrived.", "New arrived."), ("New arrived.", "Approved arrived.")):
        win._document.update_target(0, new, manually_edited=True)
        win._on_manual_target_edit(0, old, new)
    state = store.load()
    assert state.confirmed_rules()[0].target == "Approved"
    assert saver.runtime.load_immutable_set(state.consistency.forward_only_policies_ref) == {
        unrelated
    }
    assert state.consistency.pending_sync_changes
    plan = build_term_consistency_plan(
        book_id=context.book_id,
        language="en",
        rows=(rows[1],),
        rules=state.confirmed_rules(),
        protected={unrelated},
        retired_targets={("Alice", "en"): ("Old",)},
    )
    assert not plan.protected_indices
    assert plan.patches or plan.retranslation_indices


def test_removing_book_override_protects_only_actual_source_matches(book):
    context, saver = book
    store = context.glossary_store()
    inherited = (
        GlossaryRule("Alice", "New", "en"),
        GlossaryRule("Alice Springs", "Town", "en"),
    )
    store.save(
        replace(
            store.load(),
            entities=(BookEntity("e", rules=(BookAliasRule("Alice", "Old", "en"),)),),
        )
    )
    win = window(book)
    win._document.replace(
        ["Alice arrived.", "Bob arrived.", "Malice", "Alice Springs"],
        ["Old arrived.", "Old arrived.", "Old", "Town"],
    )
    for index in range(4):
        win._document.annotate_target_language(index, "en")
    result = BookStateMutation(store, saver.runtime).commit(
        lambda doc: prepare_rule_transition(
            doc,
            doc.with_entities(()),
            global_rules=inherited,
            runtime=saver.runtime,
            rows=win._term_rule_rows(),
        )
    )
    assert saver.runtime.load_immutable_set(
        result.document.consistency.forward_only_policies_ref
    ) == {forward_policy_key(win._document.row(0).row_id, inherited[0])}


@pytest.mark.parametrize("authorization", [(-1, -1), (5, 3)])
def test_direct_annotation_preserves_fee_slot_even_through_language_roundtrip(authorization):
    doc = TranslationDocument()
    doc.replace(
        ["Alice"],
        ["Old"],
        seeds=(
            RowSeed(
                "r",
                language="en",
                metadata_revision=10,
                edit_revision=7,
                term_metadata_revision=authorization[0],
                term_edit_revision=authorization[1],
            ),
        ),
    )
    row = doc.row(0)
    before = row.term_authorization_revisions
    slot = repair_attempt_entry(row, "en", "rules")[0]
    assert doc.annotate_target_language(0, "fr", overwrite=True)
    assert doc.annotate_target_language(0, "en", overwrite=True)
    assert row.term_authorization_revisions == before
    assert repair_attempt_entry(row, "en", "rules")[0] == slot
    assert row.metadata_revision == 12
    assert row.target == "Old" and not row.manually_edited


def test_unchanged_dispatch_reuses_payload_and_digest_across_metadata_revisions(monkeypatch):
    rules = tuple(GlossaryRule(f"Name{i}", f"译名{i}", "en") for i in range(1000))
    config = GlossaryConfigManager(rules)
    runtime = GlossaryRuntime(config, core_limit=1000)
    run = SimpleNamespace(
        glossary_runtime=runtime,
        target_language="en",
        term_consistency_enabled=True,
        protocol_capabilities=SimpleNamespace(allows_glossary=True),
    )
    digest = Mock(wraps=glossary_runtime._rules_digest)
    monkeypatch.setattr(glossary_runtime, "_rules_digest", digest)
    payloads = []
    for _ in range(10):
        injection = resolve_batch_glossary(run, ["Name1"])
        payloads.append(injection.rules_json(["Name1"]))
        config.version += (
            1  # notes/progress can cause a new snapshot, with the same execution values
        )
    assert digest.call_count == 1
    assert all(value is payloads[0] for value in payloads)
    actual = {rule["source"]: rule for rule in json.loads(payloads[0])}
    expected = {rule["source"]: rule for rule in json.loads(encode_rules(rules))}
    assert actual == expected
    config._rules = (replace(rules[0], target="changed"), *rules[1:])
    injection = resolve_batch_glossary(run, ["Name1"])
    assert injection.rules_json(["Name1"]) != payloads[0]
    assert digest.call_count == 2


def test_injection_cache_tracks_hits_trimmed_core_and_bounded_retention():
    rules = tuple(GlossaryRule(f"Name{i}", f"Value{i}", "en") for i in range(12))
    snapshot = build_snapshot(target_language="en", rules=rules, core_limit=1)
    core = snapshot.batch_payload(["Name1"])
    trimmed = snapshot.batch_payload(["Name1"], include_core=False)
    assert core.rules_json != trimmed.rules_json
    assert json.loads(trimmed.rules_json) == json.loads(encode_rules((rules[1],)))
    for rule in rules:
        payload = snapshot.batch_payload([rule.source], include_core=False)
        assert payload.rules_json == encode_rules((rule,))
    assert len(snapshot._payload_cache.entries) <= 8
    assert snapshot._payload_cache.size_bytes <= 8 * 1024 * 1024
    large = build_snapshot(
        target_language="en", rules=(GlossaryRule("Huge", "x" * 1_100_000, "en"),)
    )
    large.batch_payload(["Huge"])
    assert not large._payload_cache.entries
