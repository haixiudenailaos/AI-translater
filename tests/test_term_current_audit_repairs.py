"""Regressions for the current audit and the four additional snapshot/policy findings."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_registry import BookRegistry
from src.application.book_state_mutation import BookStateMutation, upsert_alias_rule
from src.application.candidate_confirmation import adopt_candidate
from src.application.candidate_store import CandidateStore
from src.application.glossary_activity import encode_rules
from src.application.glossary_usage_store import UsageSnapshotBuilder
from src.application.term_consistency import PlanRow, forward_policy_key
from src.application.term_group_undo import undo_term_change_group
from src.application.term_history_plan import build_history_plan
from src.application.term_policy_sets import (
    build_inherited_repair_preview,
    confirm_inherited_rule_repair,
)
from src.application.term_scoped_check import build_scoped_check
from src.application.term_sync_history import TermSyncHistory
from src.domain.book_glossary import BookAliasRule, BookEntity
from src.domain.glossary import GlossaryRule, TargetMatchMode
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.infrastructure.book_runtime_store import (
    BatchRecord,
    BookRuntimeStore,
    RowMetadata,
    UsageRecord,
)
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from tests import test_term_consistency_acceptance_repairs as acceptance
from tests.test_term_consistency_acceptance_repairs import window
from tests.test_term_review_repairs import controller_for


@pytest.fixture
def book(tmp_path):
    yield from acceptance.book.__wrapped__(tmp_path)


def sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def plan_rows(document):
    return tuple(
        PlanRow(
            i,
            r.row_id,
            r.source,
            r.target,
            r.manually_edited,
            r.target_language,
            r.metadata_revision,
            r.edit_revision,
        )
        for i in range(document.row_count)
        for r in (document.row(i),)
    )


def save_rows(runtime, document, *, usage=False):
    rows = tuple(
        RowMetadata(
            r.row_id,
            i,
            source_sha=sha(r.source),
            target_sha=sha(r.target),
            language=r.target_language,
            language_source=r.language_source,
            edit_revision=r.edit_revision,
            metadata_revision=r.metadata_revision,
            manual=r.manually_edited,
        )
        for i in range(document.row_count)
        for r in (document.row(i),)
    )
    kwargs = {}
    if usage:
        node = build_snapshot_node(
            CanonicalRuleEncoder().encode((GlossaryRule("Alice", "Old", "en"),))
        )
        kwargs = dict(
            snapshot_nodes=(node,),
            batches=(BatchRecord("batch", snapshot_digest=node.digest, language="en"),),
            usage=tuple(
                UsageRecord(
                    r.row_id,
                    "en",
                    "batch",
                    node.digest,
                    hits=("Alice",),
                    source_sha=r.source_sha,
                    target_sha=r.target_sha,
                    metadata_revision=r.metadata_revision,
                    edit_revision=r.edit_revision,
                )
                for r in rows
            ),
        )
    runtime.save_commit(
        save_token=f"save-{document.version}-{usage}",
        generation=document.version,
        output_digest="",
        rows=rows,
        manifest_published=True,
        **kwargs,
    )


def set_rule(store, runtime, target):
    return BookStateMutation(store, runtime).commit(
        lambda d: d.with_entities(
            upsert_alias_rule(
                d.entities,
                source="Alice",
                target=target,
                language="en",
                origin="user_edit",
            )
        ),
        previous_snapshot_digest=runtime.latest_committed_digest(),
    )


def test_registry_serializes_threaded_registration_and_alias_updates(tmp_path, monkeypatch):
    registry = BookRegistry(tmp_path / "books")
    contexts = [registry.resolve_or_create("clipboard", clipboard_source=str(i)) for i in range(2)]
    registry.registry_path.unlink()
    original = registry._load_data
    first_read = threading.Event()

    def slow_read():
        data = original()
        first_read.set()
        time.sleep(0.02)
        return data

    monkeypatch.setattr(registry, "_load_data", slow_read)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(registry.register, contexts[0])
        assert first_read.wait(3)
        second = pool.submit(registry.register, contexts[1])
        first.result(5)
        second.result(5)
    assert len(original()["books"]) == 2
    with ThreadPoolExecutor(2) as pool:
        source = pool.submit(
            registry.associate_source, contexts[0].book_id, tmp_path / "source.txt"
        )
        target = pool.submit(
            registry.associate_target, contexts[0].book_id, tmp_path / "target.txt"
        )
        source.result(5)
        target.result(5)
    current = registry.book(contexts[0].book_id)
    assert current.source_path == tmp_path / "source.txt"
    assert current.target_path == tmp_path / "target.txt"


def test_registry_refuses_other_process_write_before_reading_old_state(tmp_path):
    registry = BookRegistry(tmp_path / "books")
    context = registry.resolve_or_create("clipboard", clipboard_source="Alice")
    code = """
import sys
from pathlib import Path
from src.application.book_registry import BookRegistry
from src.application.book_write_lease import WriteLeaseConflict
r = BookRegistry(Path(sys.argv[1]))
try:
    r.associate_project('other', sys.argv[2])
except WriteLeaseConflict:
    print('blocked')
else:
    raise AssertionError('concurrent registry write was accepted')
"""
    from src.application.book_glossary_store import BookGlossaryStore

    with BookGlossaryStore(registry.registry_path).publication_lock():
        result = subprocess.run(
            [sys.executable, "-c", code, str(registry.books_dir), context.book_id],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
    assert result.stdout.strip() == "blocked"
    registry.associate_project("other", context.book_id)
    assert registry._load_data()["project_aliases"]["other"] == context.book_id


def test_snapshot_same_full_and_a_b_a_reuses_original(book):
    _, store, runtime = book
    old = CanonicalRuleEncoder().encode(store.load().confirmed_rules())
    original, _ = runtime.import_encoded_snapshot(old)
    initial_count = runtime.stats()["nodes"]
    digest, _token = BookStateMutation(store, runtime)._prepare_snapshot(
        store.load(), store.load(), original.digest, "same-full"
    )
    assert digest == original.digest
    set_rule(store, runtime, "New")
    back = set_rule(store, runtime, "Old")
    assert back.snapshot_digest == original.digest
    assert runtime.resolve_node(original.digest) == original
    assert runtime.stats()["nodes"] == initial_count + 1


def test_learning_value_equal_to_existing_global_snapshot_can_publish(book):
    win = window(book)
    runtime = book[2]
    runtime.import_encoded_snapshot(
        CanonicalRuleEncoder().encode((GlossaryRule("Alice", "New", "en"),))
    )
    win._document.annotate_target_language(0, "en")
    win._document.update_target(0, "New arrived.", manually_edited=True)
    win._on_manual_target_edit(0, "Old arrived.", "New arrived.")
    assert book[1].load().confirmed_rules()[0].target == "New"


def test_candidate_can_adopt_same_content_as_existing_global_snapshot(book, tmp_path):
    _, store, runtime = book
    node, _ = runtime.import_encoded_snapshot(
        CanonicalRuleEncoder().encode((GlossaryRule("Alice", "New", "en"),))
    )
    candidates = CandidateStore(tmp_path / "candidates")
    candidates.save(
        CandidateDocument(
            candidates=(TermCandidate("c", "Alice").with_draft("en", "New", origin="user"),)
        )
    )
    result = adopt_candidate(
        candidates=candidates,
        expected=candidates.load(),
        books=store,
        runtime=runtime,
        candidate_id="c",
        language="en",
        source="Alice",
        target="New",
        previous_snapshot_digest=node.digest,
    )
    assert result.rule_committed and result.candidate_updated
    assert store.load().confirmed_rules()[0].target == "New"
    assert runtime.resolve_node(node.digest) == node


def test_existing_delta_can_be_imported_or_prepared_without_reencoding(book):
    _, store, runtime = book
    rules = tuple(GlossaryRule(f"Name{i}", f"Target{i}", "en") for i in range(100))
    encoder = CanonicalRuleEncoder()
    base = encoder.encode(rules)
    full, _ = runtime.import_encoded_snapshot(base)
    changed = (*rules[:-1], replace(rules[-1], target="Changed"))
    encoded = encoder.encode(changed)
    delta = build_snapshot_node(
        encoded,
        previous=full,
        previous_fragments=base.fragments,
        previous_full_size=full.payload_size,
    )
    assert not delta.is_full
    runtime.register_snapshot_node(delta)
    imported, _ = runtime.import_encoded_snapshot(encoded)
    assert imported == delta
    assert runtime.import_encoded_snapshot(base)[0] == full
    transformed = store.load().with_entities(
        tuple(
            BookEntity(
                id=f"e-{i}", label=r.source, rules=(BookAliasRule(r.source, r.target, "en"),)
            )
            for i, r in enumerate(changed)
        )
    )
    assert CanonicalRuleEncoder().encode(transformed.confirmed_rules()).digest == delta.digest
    digest, token = BookStateMutation(store, runtime)._prepare_snapshot(
        store.load(), transformed, delta.digest, "reused-delta"
    )
    assert digest == delta.digest
    assert runtime.resolve_node(digest) == delta
    assert runtime.get_prepare_token(token)["digest"] == digest
    base_document = store.load().with_entities(
        tuple(
            BookEntity(
                id=f"e-{i}", label=r.source, rules=(BookAliasRule(r.source, r.target, "en"),)
            )
            for i, r in enumerate(rules)
        )
    )
    digest, _ = BookStateMutation(store, runtime)._prepare_snapshot(
        store.load(), base_document, delta.digest, "reused-full"
    )
    assert digest == full.digest and runtime.resolve_node(digest) == full


@pytest.mark.parametrize("structured_first", [False, True])
def test_mixed_usage_inputs_reuse_pending_head_and_save_atomically(tmp_path, structured_first):
    with BookRuntimeStore(tmp_path / "book.sqlite3") as runtime:
        builder = UsageSnapshotBuilder(runtime)
        rules = (GlossaryRule("Alice", "A", "en"),)
        calls = [
            lambda: builder.node_for_rules(rules),
            lambda: builder.node_for(encode_rules(rules)),
        ]
        if not structured_first:
            calls.reverse()
        digest, first = calls[0]()
        second_digest, second = calls[1]()
        assert first is second and digest == second_digest
        assert first.base_digest != first.digest
        runtime.save_commit(
            save_token="mixed",
            generation=1,
            output_digest="",
            snapshot_nodes=(first, second),
            manifest_published=True,
        )
        assert runtime.stats()["nodes"] == 1


def test_same_digest_node_builder_returns_previous_even_at_full_boundary():
    encoded = CanonicalRuleEncoder().encode((GlossaryRule("Alice", "A", "en"),))
    full = build_snapshot_node(encoded)
    previous = replace(full, depth=31)
    assert (
        build_snapshot_node(encoded, previous=previous, previous_fragments=encoded.fragments)
        is previous
    )


@pytest.mark.parametrize("structured_first", [False, True])
def test_mixed_usage_a_b_a_reuses_pending_node_across_both_caches(tmp_path, structured_first):
    with BookRuntimeStore(tmp_path / "book.sqlite3") as runtime:
        builder = UsageSnapshotBuilder(runtime)
        a = tuple(GlossaryRule(f"Name{i}", f"Target{i}", "en") for i in range(100))
        b = (*a[:-1], replace(a[-1], target="Changed"))
        first = (
            builder.node_for_rules
            if structured_first
            else lambda r: builder.node_for(encode_rules(r))
        )
        other = (
            (lambda r: builder.node_for(encode_rules(r)))
            if structured_first
            else builder.node_for_rules
        )
        digest, node_a = first(a)
        _, node_b = other(b)
        _, node_again = other(a)
        assert node_again is node_a
        runtime.save_commit(
            save_token="aba",
            generation=1,
            output_digest="",
            snapshot_nodes=(node_a, node_b, node_again),
            manifest_published=True,
        )
        assert {r.key: r for r in runtime.resolve_snapshot(digest)} == {r.key: r for r in a}


def test_json_encoder_resets_patch_cursor_after_rule_count_shrinks():
    encoder = CanonicalRuleEncoder()
    rules = tuple(GlossaryRule(f"Name{i}", f"Target{i}", "en") for i in range(5))
    encoder.encode_json(encode_rules(rules))
    rules = (*rules[:-1], replace(rules[-1], target="Changed"))
    encoder.encode_json(encode_rules(rules))
    assert encoder._wire_last == 4
    encoder.encode_json(encode_rules(rules[:2]))
    final = tuple(replace(rule, target=f"Next{i}") for i, rule in enumerate(rules[:2]))
    actual = encoder.encode_json(encode_rules(final))
    assert actual == CanonicalRuleEncoder().encode(final)


def prepare_local_patch(book):
    context, store, runtime = book
    win = window(book)
    win._document.annotate_target_language(0, "en")
    save_rows(runtime, win._document, usage=True)
    original_usage = tuple(runtime.iter_usage())[0]
    set_rule(store, runtime, "New")
    plan = build_history_plan(
        book_id=context.book_id,
        language="en",
        rows=plan_rows(win._document),
        rules=store.load().confirmed_rules(),
        runtime_path=None,
        runtime_store=runtime,
        retired_targets={("Alice", "en"): ("Old",)},
    ).plan
    assert len(plan.patches) == 1 and plan.history_complete
    assert win._apply_term_patches_with_history(win._document, plan.patches)["applied"] == 1
    return win, original_usage


@pytest.mark.parametrize("scoped", [False, True])
def test_saved_local_patch_closes_history_without_rewriting_consumption(book, scoped):
    context, store, runtime = book
    win, original_usage = prepare_local_patch(book)
    save_rows(runtime, win._document)
    assert win._commit_saved_term_groups(win._document.version)

    def check():
        if scoped:
            return build_scoped_check(
                book_id=context.book_id,
                rows=plan_rows(win._document),
                rules_for_language=lambda _: store.load().confirmed_rules(),
                runtime=runtime,
            ).plan
        return build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=plan_rows(win._document),
            rules=store.load().confirmed_rules(),
            runtime_path=None,
            runtime_store=runtime,
        ).plan

    for _ in range(2):
        plan = check()
        assert not plan.history_unknown_indices and not plan.patches
        if not scoped:
            assert plan.history_complete and plan.is_fully_synced
    assert tuple(runtime.iter_usage())[0] == original_usage
    # The derived binding remains useful after undo history expires and a book is reopened.
    TermSyncHistory(context.history_dir).path.unlink()
    with BookRuntimeStore(context.runtime_db_path) as reopened:
        plan = build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=plan_rows(win._document),
            rules=store.load().confirmed_rules(),
            runtime_path=None,
            runtime_store=reopened,
        ).plan
        assert plan.history_complete and not plan.history_unknown_indices


@pytest.mark.parametrize(
    "boundary", ["prepared", "unsaved", "later_edit", "wrong_book", "source", "gap"]
)
def test_local_proof_never_accepts_uncommitted_or_conflicting_changes(book, boundary):
    context, store, runtime = book
    win, _ = prepare_local_patch(book)
    if boundary != "unsaved":
        save_rows(runtime, win._document)
    if boundary != "prepared":
        assert win._commit_saved_term_groups(win._document.version)
    if boundary == "later_edit":
        win._document.update_target(0, "Other", manually_edited=True)
    elif boundary in ("wrong_book", "gap"):
        history = TermSyncHistory(context.history_dir)
        entry = history.groups()[0]
        raw = entry.to_dict()
        if boundary == "wrong_book":
            raw["book_id"] = "different-book"
        else:
            raw["propagated_rows"][0]["before_edit_revision"] = 99
        # Corrupt input is injected into a temporary test book only.
        raw["kind"] = "term_group"
        history.path.write_text(json.dumps(raw), encoding="utf-8")
    elif boundary == "source":
        win._document.update_source(0, "Alice changed")
    plan = build_history_plan(
        book_id=context.book_id,
        language="en",
        rows=plan_rows(win._document),
        rules=store.load().confirmed_rules(),
        runtime_path=None,
        runtime_store=runtime,
    ).plan
    if boundary != "source":
        assert not plan.history_complete and plan.history_unknown_indices == (0,)
    assert not plan.patches


def api_controller(win, book):
    win._book_context = book[0]
    controller = controller_for(win)
    win.translation_controller = controller
    controller._current_mode = "term_recheck"
    controller._current_run_id = "api"
    controller._result_target_language = "en"
    controller._committing_rules_json = encode_rules(book[1].load().confirmed_rules())
    controller._term_commit_callback = win._on_term_rows_committed
    win._term_controller_runs = {"api": "repair-run"}
    return controller


@pytest.mark.parametrize("log_failure", [False, True])
def test_api_repair_records_before_write_and_group_undo_restores_it(book, monkeypatch, log_failure):
    context, store, runtime = book
    win = window(book)
    win._document.replace(["Alice arrived.", "Alice arrived."], ["Old arrived.", "She arrived."])
    for i in range(2):
        win._document.annotate_target_language(i, "en")
    win._document.update_target(0, "New arrived.", manually_edited=True)
    win._on_manual_target_edit(0, "Old arrived.", "New arrived.")
    group_id = store.load().consistency.pending_sync_changes["Alice\x1fen"].change_group
    controller = api_controller(win, book)
    original = TermSyncHistory.record_groups

    def prepare(history, groups):
        assert win._document.row(1).target == "She arrived."
        assert groups[0].propagated_rows[-1].before_target == "She arrived."
        if log_failure:
            raise OSError("disk full")
        original(history, groups)

    with monkeypatch.context() as patch:
        patch.setattr(TermSyncHistory, "record_groups", prepare)
        accepted = controller._apply_to_document({1: "New arrived."})
    if log_failure:
        assert accepted == {} and win._document.row(1).target == "She arrived."
        assert win._term_sync_paused
        return
    assert accepted == {1: "New arrived."}
    prepared = win._term_sync_history().find_group(group_id)
    assert prepared.status == "prepared" and len(prepared.propagated_rows) == 1
    save_rows(runtime, win._document)
    assert win._commit_saved_term_groups(win._document.version)
    history = win._term_sync_history()
    entry = history.find_group(group_id)
    result = undo_term_change_group(
        document=win._document, entry=entry, store=store, runtime=runtime, history=history
    )
    assert result.applied_rows == 2
    assert win._document.snapshot_targets()[1] == ("Old arrived.", "She arrived.")


def test_legacy_menu_keeps_book_scope_with_global_only_hits(book):
    win = window(book)
    win._document.replace(["GlobalName", "Alice"], ["OldGlobal", "Wrong"])
    for i in range(2):
        win._document.annotate_target_language(i, "en")
    win.config_manager.get_app_config = lambda: {"target_language": "en"}
    win._effective_glossary_rules = lambda language=None: (
        *book[1].load().confirmed_rules(),
        GlossaryRule("GlobalName", "GlobalTarget", "en"),
    )
    callbacks = deque()
    win.root.after = lambda _delay, callback: callbacks.append(callback)
    win._finish_term_consistency_plan = Mock()
    win._start_term_consistency_repair(legacy=True)
    deadline = time.monotonic() + 5
    while not win._finish_term_consistency_plan.called and time.monotonic() < deadline:
        if callbacks:
            callbacks.popleft()()
        time.sleep(0.001)
    assert win._finish_term_consistency_plan.called
    plan = win._finish_term_consistency_plan.call_args.args[1]
    assert plan.retranslation_indices == (1,)
    assert win._paid_term_input_guard(plan) is not None


def test_corrupt_global_input_preserves_observation_and_stops_local_planning(book):
    win = window(book)
    snapshot = {
        "terms": [{"source": "GlobalName", "target": "GlobalTarget", "target_language": "en"}]
    }
    win.config_manager = SimpleNamespace(
        get_glossary=lambda: snapshot,
        get_app_config=lambda: {"target_language": "en"},
        glossary_load_error="",
    )
    win._observe_global_glossary(book[0])
    before = book[1].load()
    snapshot["terms"] = []
    win.config_manager.glossary_load_error = "invalid JSON: glossary.json"
    win._observe_global_glossary(book[0])
    after = book[1].load()
    assert (
        after.consistency.last_observed_global_digest
        == before.consistency.last_observed_global_digest
    )
    assert (
        after.consistency.last_observed_effective_rules_ref
        == before.consistency.last_observed_effective_rules_ref
    )
    assert "GlobalName\x1fen" not in after.consistency.pending_sync_changes
    assert win._term_sync_paused
    win._start_term_consistency_repair()
    assert not getattr(win, "_term_plan_busy", False) and win._term_sync_paused
    snapshot["terms"] = [{"source": "GlobalName", "target": "Next", "target_language": "en"}]
    win.config_manager.glossary_load_error = ""
    win._observe_global_glossary(book[0])
    assert (
        book[1].load().consistency.last_observed_global_digest
        != before.consistency.last_observed_global_digest
    )


@pytest.mark.parametrize(
    "change", ["target", "removed", "variants", "match_mode", "book_override", "unrelated"]
)
def test_inherited_confirm_revalidates_current_global_and_book_execution(book, change):
    _, store, runtime = book
    rule = GlossaryRule("Bob", "New", "en")
    rows = (PlanRow(0, "row", "Bob", "Old", language="en"),)
    key = forward_policy_key("row", rule)
    ref = runtime.publish_immutable_set("policy", (key,))
    doc = store.load()
    store.save(replace(doc, consistency=replace(doc.consistency, forward_only_policies_ref=ref)))
    preview = build_inherited_repair_preview(
        language="en",
        rows=rows,
        inherited_rules=(rule,),
        book_rules=store.load().confirmed_rules(),
        policies=(key,),
        mode_enabled=True,
    )
    current = (rule,)
    if change == "target":
        current = (replace(rule, target="Other"),)
    elif change == "removed":
        current = ()
    elif change == "variants":
        current = (replace(rule, target_variants=("Variant",)),)
    elif change == "match_mode":
        current = (replace(rule, target_match_mode=TargetMatchMode.WORD),)
    elif change == "book_override":
        BookStateMutation(store, runtime).commit(
            lambda d: d.with_entities(
                upsert_alias_rule(
                    d.entities, source="Bob", target="Book", language="en", origin="user_edit"
                )
            )
        )
    else:
        current = (rule, GlossaryRule("Carol", "Other", "en"))
    before = store.load()
    result = confirm_inherited_rule_repair(
        store=store, runtime=runtime, preview=preview, current_inherited_rules=lambda: current
    )
    assert result.committed == (change == "unrelated")
    if change != "unrelated":
        assert store.load() == before
        assert runtime.load_immutable_set(ref) == frozenset((key,))


def test_inherited_rules_change_during_prepare_keeps_protection(book):
    _, store, runtime = book
    rule = GlossaryRule("Bob", "New", "en")
    key = forward_policy_key("row", rule)
    ref = runtime.publish_immutable_set("policy", (key,))
    doc = store.load()
    store.save(replace(doc, consistency=replace(doc.consistency, forward_only_policies_ref=ref)))
    preview = build_inherited_repair_preview(
        language="en",
        rows=(PlanRow(0, "row", "Bob", "Old", language="en"),),
        inherited_rules=(rule,),
        book_rules=(),
        policies=(key,),
        mode_enabled=True,
    )
    reads = iter(((rule,), (replace(rule, target="Later"),)))
    result = confirm_inherited_rule_repair(
        store=store, runtime=runtime, preview=preview, current_inherited_rules=lambda: next(reads)
    )
    assert not result.committed
    assert store.load().consistency.forward_only_policies_ref == ref


def test_next_local_patch_can_extend_cached_proof_after_history_expires(book):
    context, store, runtime = book
    win, original = prepare_local_patch(book)
    save_rows(runtime, win._document)
    win._commit_saved_term_groups(win._document.version)

    def check(retired=None):
        return build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=plan_rows(win._document),
            rules=store.load().confirmed_rules(),
            runtime_path=None,
            runtime_store=runtime,
            retired_targets=retired,
        ).plan

    assert check().is_fully_synced
    # Completed pending roots are released before their undo history may expire.
    BookStateMutation(store, runtime).commit(
        lambda d: replace(d, consistency=replace(d.consistency, pending_sync_changes={}))
    )
    TermSyncHistory(context.history_dir).path.unlink()
    set_rule(store, runtime, "Newest")
    next_plan = check({("Alice", "en"): ("New",)})
    assert len(next_plan.patches) == 1
    win._apply_term_patches_with_history(win._document, next_plan.patches)
    save_rows(runtime, win._document)
    win._commit_saved_term_groups(win._document.version)
    assert check().is_fully_synced
    assert tuple(runtime.iter_usage())[0] == original


def test_api_group_undo_keeps_later_manual_edit(book):
    _, store, runtime = book
    win = window(book)
    win._document.replace(["Alice", "Alice"], ["Old", "Other"])
    for i in range(2):
        win._document.annotate_target_language(i, "en")
    win._document.update_target(0, "New", manually_edited=True)
    win._on_manual_target_edit(0, "Old", "New")
    group_id = store.load().consistency.pending_sync_changes["Alice\x1fen"].change_group
    controller = api_controller(win, book)
    assert controller._apply_to_document({1: "New"}) == {1: "New"}
    save_rows(runtime, win._document)
    win._commit_saved_term_groups(win._document.version)
    win._document.update_target(1, "Later", manually_edited=True)
    history = win._term_sync_history()
    result = undo_term_change_group(
        document=win._document,
        entry=history.find_group(group_id),
        store=store,
        runtime=runtime,
        history=history,
    )
    assert result.applied_rows == 1 and result.conflict_rows == 1
    assert win._document.row(1).target == "Later"


def test_valid_empty_global_input_is_still_a_real_withdrawal(book):
    win = window(book)
    snapshot = {"terms": [{"source": "GlobalName", "target": "Target", "target_language": "en"}]}
    win.config_manager = SimpleNamespace(
        get_glossary=lambda: snapshot,
        get_app_config=lambda: {"target_language": "en"},
        glossary_load_error="",
    )
    win._observe_global_glossary(book[0])
    before = book[1].load().consistency.last_observed_global_digest
    snapshot["terms"] = []
    win._observe_global_glossary(book[0])
    after = book[1].load()
    assert after.consistency.last_observed_global_digest != before
    assert "GlobalName\x1fen" in after.consistency.pending_sync_changes
    assert not getattr(win, "_term_sync_paused", False)
