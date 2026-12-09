"""Real persistence and scheduled-callback regressions for the guidance review."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import deque
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.application.book_glossary_store import BookGlossaryCorruptError
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation
from src.application.candidate_confirmation import adopt_candidate, reconcile_adoption_receipts
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.format_receipts import read_publication
from src.application.glossary_matching import GlossaryMatcher, match_target
from src.application.glossary_usage_store import UsageSnapshotBuilder
from src.application.term_consistency import (
    PlanRow,
    build_term_consistency_plan,
    forward_policy_key,
)
from src.application.term_history_plan import build_history_plan
from src.application.term_sync_history import TermSyncHistory
from src.application.translation_document import (
    MetadataRevisionConflict,
    RowSeed,
    TranslationDocument,
)
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument, TermCandidate
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice"
    )
    saver = BookSaveCoordinator(context)
    yield context, context.glossary_store(), saver
    saver.close()


def save_body(saver, token, *, usage=(), batches=(), nodes=()):
    saver.prepare(token)
    (saver.context.directory / "clipboard_target.txt").write_text("New", encoding="utf-8")
    return saver.commit(
        save_token=token,
        generation=1,
        target_lines=("New",),
        row_payload=(("r", 0, "Alice", "New", "en", "machine", False, 0, 0),),
        usage_payload=usage,
        batch_payload=batches,
        snapshot_nodes=nodes,
    )


def test_every_glossary_save_refreshes_receipt_and_blocks_rollback(book):
    context, store, saver = book
    BookStateMutation(store, saver.runtime).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency, enabled=True, allow_manual_term_patches=True
            ),
        )
    )
    save_body(saver, "body")
    receipt = read_publication(context.directory, artifact=store.path.name)
    assert receipt["published_digest"] == hashlib.sha256(store.path.read_bytes()).hexdigest()
    valid_bytes = store.path.read_bytes()
    store.path.write_text(
        json.dumps({"schema_version": 1, "revision": 0, "entities": []}), encoding="utf-8"
    )
    assert store.load() is None and "恢复" in store.corrupt_error
    assert not saver.reconcile_reopen(("New",))
    with pytest.raises(BookGlossaryCorruptError):
        store.save(BookGlossaryDocument(book_id=context.book_id))
    assert store.previous_path.read_bytes() != store.path.read_bytes()
    store.path.write_bytes(valid_bytes)
    assert store.load().consistency.enabled


def test_same_schema_external_change_and_missing_primary_are_not_accepted(book):
    context, store, _ = book
    raw = store.load().to_dict()
    raw["revision"] += 1
    store.path.write_text(json.dumps(raw), encoding="utf-8")
    assert store.load() is None
    store.path.unlink()
    assert store.load() is None and store.corrupt_error
    with pytest.raises(BookGlossaryCorruptError):
        store.save(BookGlossaryDocument(book_id=context.book_id))


def test_interrupted_daily_publication_accepts_only_exact_prepared_bytes(book, monkeypatch):
    import src.application.format_receipts as receipts

    context, store, _ = book
    document = replace(store.load(), revision=1)
    publish = receipts.record_publication
    monkeypatch.setattr(receipts, "record_publication", Mock(side_effect=OSError("after replace")))
    with pytest.raises(OSError):
        store.save(document)
    monkeypatch.setattr(receipts, "record_publication", publish)
    assert store.load() == document
    assert not list(context.directory.glob("format_write_*.pending.json"))
    monkeypatch.setattr(receipts, "record_publication", Mock(side_effect=OSError("after replace")))
    with pytest.raises(OSError):
        store.save(replace(document, revision=2))
    monkeypatch.setattr(receipts, "record_publication", publish)
    external = document.to_dict()
    external["revision"] = 99
    store.path.write_text(json.dumps(external), encoding="utf-8")
    assert store.load() is None
    assert list(context.directory.glob("format_write_*.pending.json"))


def test_candidate_publication_does_not_erase_glossary_receipt(book):
    context, store, _ = book
    before = read_publication(context.directory, artifact=store.path.name)
    candidates = CandidateStore(context.directory)
    legacy = {"schema_version": 1, "candidates": []}
    candidates.candidates_path.write_text(json.dumps(legacy), encoding="utf-8")
    candidates.save(CandidateDocument())
    assert read_publication(context.directory, artifact=store.path.name) == before
    assert store.load() is not None


def test_cached_history_stops_before_work_and_during_final_classification(book, monkeypatch):
    import src.application.term_history_plan as history

    context, _, saver = book
    kwargs = dict(
        book_id=context.book_id,
        language="en",
        rows=tuple(PlanRow(i, f"r{i}", "Alice", "Wrong", False, "en") for i in range(1024)),
        rules=(GlossaryRule("Alice", "New", "en"),),
        runtime_path=context.runtime_db_path,
        runtime_store=saver.runtime,
    )
    assert build_history_plan(**kwargs).plan.history_complete
    with pytest.raises(RuntimeError, match="已停止"):
        build_history_plan(**kwargs, cancelled=lambda: True)
    classification = False
    checks = 0
    original = history.build_term_consistency_plan

    def classify(**values):
        nonlocal classification
        classification = True
        return original(**values)

    def cancelled():
        nonlocal checks
        if classification:
            checks += 1
        return checks >= 5

    monkeypatch.setattr(history, "build_term_consistency_plan", classify)
    assert build_history_plan(**kwargs).timings["reused"] == 1.0
    assert not classification
    kwargs["rows"] = (replace(kwargs["rows"][0], target="Changed"), *kwargs["rows"][1:])
    with pytest.raises(RuntimeError, match="已停止"):
        build_history_plan(**kwargs, cancelled=cancelled)
    assert classification and checks == 5


def test_long_unmatched_line_and_target_scan_have_cancellation_checkpoints():
    calls = 0

    def cancelled():
        nonlocal calls
        calls += 1
        return calls == 4

    with pytest.raises(RuntimeError, match="已停止"):
        tuple(GlossaryMatcher(("Alice",)).find("x" * 100_000, cancelled=cancelled))
    calls = 0
    with pytest.raises(RuntimeError, match="已停止"):
        match_target("x" * 100_000, "Alice", target_language="ru", cancelled=cancelled)


def test_superseded_adoption_receipt_is_cleared_without_overwriting_new_draft(book):
    context, store, saver = book
    candidates = CandidateStore(context.directory)
    candidates.save(
        CandidateDocument(
            candidates=(TermCandidate("c", "Alice").with_draft("en", "First", origin="user"),)
        )
    )
    kwargs = dict(
        candidates=candidates,
        books=store,
        runtime=saver.runtime,
        candidate_id="c",
        language="en",
        source="Alice",
    )
    with patch("src.application.candidate_confirmation._clear_book_receipt"):
        first = adopt_candidate(**kwargs, expected=candidates.load(), target="First")
    draft = candidates.load()
    candidates.save(
        replace(
            draft,
            candidates=(draft.candidates[0].with_draft("en", "Second", origin="user"),),
            document_revision=draft.document_revision + 1,
        )
    )
    second = adopt_candidate(**kwargs, expected=candidates.load(), target="Second")
    newest = candidates.load()
    candidates.save(
        replace(
            newest,
            candidates=(newest.candidates[0].with_draft("en", "Unadopted", origin="user"),),
            document_revision=newest.document_revision + 1,
        )
    )
    assert first.rule_committed and second.rule_committed
    assert reconcile_adoption_receipts(candidates, store, saver.runtime) == 1
    assert not store.load().consistency.unacknowledged_candidate_adoptions
    state = candidates.load().candidates[0].state_for("en")
    assert (
        state.draft_target == "Unadopted"
        and state.adoption_receipt.operation_id == second.operation_id
    )
    assert reconcile_adoption_receipts(candidates, store, saver.runtime) == 0


def test_release_failure_does_not_invalidate_success_and_recovers_after_new_save(book, monkeypatch):
    context, store, saver = book
    rule = GlossaryRule("Alice", "New", "en")
    ref = saver.runtime.publish_immutable_set(
        "policy", (forward_policy_key("r", rule), forward_policy_key("other", rule))
    )
    BookStateMutation(store, saver.runtime).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                forward_only_policies_ref=ref,
                forward_only_policy_revision=doc.revision + 1,
            ),
        )
    )
    digest, node = UsageSnapshotBuilder(saver.runtime).node_for_rules((rule,))
    proof = dict(
        usage=(
            (
                "r",
                "en",
                "batch",
                digest,
                0,
                ("Alice",),
                hashlib.sha256(b"Alice").hexdigest(),
                hashlib.sha256(b"New").hexdigest(),
                0,
                0,
            ),
        ),
        batches=(
            (
                "batch",
                "run",
                0,
                0,
                digest,
                "en",
                "openai_chat",
                digest,
                store.load().revision,
                True,
            ),
        ),
        nodes=(node,),
    )
    complete = saver._complete_forward_release
    monkeypatch.setattr(saver, "_complete_forward_release", Mock(side_effect=OSError("locked")))
    first = save_body(saver, "first", **proof)
    assert first.manifest_published and first.forward_release_error
    assert saver.state_store.load().save_token == "first"
    second = save_body(saver, "second")
    assert second.manifest_published
    assert saver.runtime.get_prepare_token("forward-release-first")
    monkeypatch.setattr(saver, "_complete_forward_release", complete)
    saver.run_maintenance(idle=True)
    assert saver.runtime.get_prepare_token("forward-release-first") is None
    current = store.load().consistency.forward_only_policies_ref
    assert saver.runtime.load_immutable_set(current) == frozenset(
        (forward_policy_key("other", rule),)
    )


def test_abandoned_release_preparation_is_unpinned_after_pending_token_changes(book, monkeypatch):
    _, store, saver = book
    rule = GlossaryRule("Alice", "New", "en")
    ref = saver.runtime.publish_immutable_set(
        "policy", (forward_policy_key("r", rule), forward_policy_key("other", rule))
    )
    BookStateMutation(store, saver.runtime).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                forward_only_policies_ref=ref,
                forward_only_policy_revision=doc.revision + 1,
            ),
        )
    )
    digest, node = UsageSnapshotBuilder(saver.runtime).node_for_rules((rule,))
    proof = dict(
        usage=(
            (
                "r",
                "en",
                "batch",
                digest,
                0,
                ("Alice",),
                hashlib.sha256(b"Alice").hexdigest(),
                hashlib.sha256(b"New").hexdigest(),
                0,
                0,
            ),
        ),
        batches=(
            (
                "batch",
                "run",
                0,
                0,
                digest,
                "en",
                "openai_chat",
                digest,
                store.load().revision,
                True,
            ),
        ),
        nodes=(node,),
    )
    save_commit = saver.runtime.save_commit
    monkeypatch.setattr(
        saver.runtime, "save_commit", Mock(side_effect=OSError("transaction failed"))
    )
    with pytest.raises(OSError):
        save_body(saver, "abandoned", **proof)
    token = saver.runtime.get_prepare_token("forward-release-abandoned")
    assert token
    monkeypatch.setattr(saver.runtime, "save_commit", save_commit)
    save_body(saver, "next")
    assert saver.runtime.get_prepare_token("forward-release-abandoned") is None
    assert saver.runtime.get_prepare_token(f"set-{token['new_ref']}") is None
    assert store.load().consistency.forward_only_policies_ref == ref


def test_pending_rule_edits_do_not_bump_execution_or_prepare_snapshot(book, monkeypatch):
    _, store, saver = book
    pending = BookAliasRule("Alice", "Draft", "en", status="pending")
    store.save(
        replace(store.load(), entities=(BookEntity(id="e", label="Alice", rules=(pending,)),))
    )
    before = store.load()
    mutation = BookStateMutation(store, saver.runtime)
    prepare = Mock(side_effect=AssertionError("pending rules cannot change execution"))
    monkeypatch.setattr(mutation, "_prepare_snapshot", prepare)
    result = mutation.commit(
        lambda doc: doc.with_entities(
            (replace(doc.entities[0], rules=(replace(pending, target="Edited"),)),)
        )
    )
    assert not result.execution_changed
    assert result.document.consistency.execution_revision == before.consistency.execution_revision
    prepare.assert_not_called()
    confirmed = result.document.with_entities(
        (replace(result.document.entities[0], rules=(replace(pending, status="confirmed"),)),)
    )
    assert confirmed.consistency.execution_revision == before.consistency.execution_revision + 1


def test_explicit_glossary_edit_sets_origin_without_relabeling_legacy():
    window = GlossaryWindow.__new__(GlossaryWindow)
    window._edited_term = lambda: dict(
        source="Alice",
        target="New",
        target_language="en",
        target_match_mode="auto",
        target_variants=[],
    )
    window.rule_status_var = SimpleNamespace(get=lambda: "已确认")
    assert window._edited_book_rule().origin == "user_confirmed"
    legacy = BookAliasRule.from_mapping(dict(source="Alice", target="Old", target_language="en"))
    assert legacy.origin == "legacy"


@pytest.mark.parametrize("overwrite", (False, True))
def test_language_annotation_reports_stale_revision_even_for_same_value(overwrite):
    document = TranslationDocument()
    document.replace(["Alice"], ["New"])
    assert document.annotate_target_language(0, "en")
    with pytest.raises(MetadataRevisionConflict):
        document.annotate_target_language(
            0, "en", overwrite=overwrite, expected_metadata_revision=0
        )
    revision = document.row(0).metadata_revision
    assert not document.annotate_target_language(
        0, "en", overwrite=True, expected_metadata_revision=revision
    )
    assert document.row(0).metadata_revision == revision


class PumpRoot:
    def __init__(self, document):
        self.document = document
        self.pending = deque()
        self.max_writes = 0

    def after(self, _delay, callback):
        self.pending.append(callback)

    def pump_until(self, condition):
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline, "scheduled job did not finish"
            if not self.pending:
                time.sleep(0.001)
                continue
            before = self.document.version
            self.pending.popleft()()
            self.max_writes = max(self.max_writes, self.document.version - before)
            time.sleep(0.001)


def patch_window(book, count=350):
    context, store, saver = book
    store.save(
        replace(
            store.load(),
            entities=(
                BookEntity(id="e", label="Alice", rules=(BookAliasRule("Alice", "New", "en"),)),
            ),
            consistency=replace(store.load().consistency, enabled=True),
        )
    )
    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._book_context = context
    window._document = TranslationDocument()
    window._document.replace(
        ["Alice"] * count,
        ["Old"] * count,
        seeds=tuple(RowSeed(f"r{i}", language="en") for i in range(count)),
    )
    window._book_save_coordinator = saver
    window._book_glossary_store_for_state = lambda: store
    window._effective_glossary_rules = lambda language=None: store.load().confirmed_rules()
    window._ensure_term_storage_writable = lambda: None
    window._ensure_global_glossary_readable = lambda: None
    window._acquire_book_write_lease = Mock(return_value=True)
    window._release_book_write_if_idle = Mock()
    window._refresh_rows_after_group_restore = Mock()
    window._schedule_save_to_target = Mock()
    window._record_term_check = Mock(return_value=False)
    window._set_term_ui_state = Mock()
    window.update_status = Mock()
    window.root = PumpRoot(window._document)
    window.config_manager = SimpleNamespace(glossary_load_error="")
    window.translation_controller = SimpleNamespace(is_translating=False)
    window._term_run_bindings = {}
    plan = build_term_consistency_plan(
        book_id=context.book_id,
        language="en",
        rows=tuple(PlanRow(i, f"r{i}", "Alice", "Old", False, "en") for i in range(count)),
        rules=store.load().confirmed_rules(),
        retired_targets={("Alice", "en"): ("Old",)},
    )
    return window, plan


def test_real_finish_path_journals_off_ui_and_writes_at_most_100_per_callback(book, monkeypatch):
    window, plan = patch_window(book)
    main_thread = threading.get_ident()
    journal_threads = []
    record = TermSyncHistory.record_groups

    def checked_record(self, *args, **kwargs):
        journal_threads.append(threading.get_ident())
        return record(self, *args, **kwargs)

    monkeypatch.setattr(TermSyncHistory, "record_groups", checked_record)
    window._apply_term_patches_with_history = Mock(side_effect=AssertionError("sync UI path"))
    window._finish_term_consistency_plan(book[1].load(), plan)
    assert window._document.target_lines() == ["Old"] * 350
    window.root.pump_until(lambda: not window._term_patch_active)
    assert window._document.target_lines() == ["New"] * 350
    assert 0 < window.root.max_writes <= 100
    assert journal_threads and main_thread not in journal_threads
    assert (
        sum(len(receipt[-1].propagated_rows) for receipt in window._pending_term_groups.values())
        == 350
    )


def test_stop_between_patch_slices_preserves_only_actual_effect_receipts(book):
    window, plan = patch_window(book)
    window._start_term_patch_job(book[1].load(), plan)
    window.root.pump_until(lambda: window._document.row(0).target == "New")
    window._invalidate_term_sync_work()
    window.root.pump_until(lambda: not window._term_patch_active)
    count = sum(target == "New" for target in window._document.target_lines())
    assert 0 < count <= 100
    assert (
        sum(len(receipt[-1].propagated_rows) for receipt in window._pending_term_groups.values())
        == count
    )


def test_paid_attempt_reservation_always_follows_open_run_and_crash_keeps_authority(
    book, monkeypatch
):
    window, _ = patch_window(book, count=1)
    runtime = book[2].runtime
    reserve = runtime.reserve_term_attempts

    def crash_after_reservation(entries, run_id, **kwargs):
        assert run_id in book[1].load().consistency.open_runs
        assert reserve(entries, run_id, **kwargs)
        raise SystemExit("simulated process exit")

    monkeypatch.setattr(runtime, "reserve_term_attempts", crash_after_reservation)
    with pytest.raises(SystemExit):
        window._begin_term_open_run(
            "en", "signature", plan=SimpleNamespace(retranslation_indices=(0,))
        )
    assert book[1].load().consistency.open_runs
