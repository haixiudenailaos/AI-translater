"""Fault injection and real scheduled entry points for the December 6 reaudit."""

import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.application.book_glossary_store import BookGlossaryPublicationPending
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import (
    BookStateCommitError,
    BookStateConflict,
    BookStateMutation,
)
from src.application.term_check_cache import load_check, save_check
from src.application.term_consistency import PlanRow, build_term_consistency_plan
from src.application.term_history_plan import build_history_plan
from src.application.term_policy_sets import publish_row_exceptions
from src.application.term_rule_changes import prepare_rule_transition
from src.domain.glossary import GlossaryRule
from src.ui.main_window import MainWindow
from tests.test_term_guidance_repairs_2026_12_06 import (
    book as book_fixture,
)
from tests.test_term_guidance_repairs_2026_12_06 import (
    patch_window,
    save_body,
)

book = book_fixture


@pytest.mark.parametrize("target", ["New", "partial"])
def test_legacy_failed_body_pending_preserves_warning_and_allows_controlled_resave(book, target):
    context, _, saver = book
    save_body(saver, "completed")
    saver.prepare("failed-write")
    saver.close()
    reopened = BookSaveCoordinator(context)
    try:
        assert reopened.reconcile_reopen((target,))
        assert reopened.pending_manifest_token() == "failed-write"
        assert reopened.recovery_warning and not reopened.verified_reopen
        reopened.prepare("retry")
    finally:
        reopened.close()


def test_published_rule_returns_pending_receipt_and_releases_its_snapshot(book):
    import src.application.format_receipts as receipts

    _, store, saver = book
    from src.application.book_state_mutation import upsert_alias_rule

    with patch.object(receipts, "record_publication", side_effect=OSError("receipt offline")):
        result = BookStateMutation(store, saver.runtime).commit(
            lambda doc: replace(
                doc,
                entities=upsert_alias_rule(
                    doc.entities,
                    source="Alice",
                    target="New",
                    language="en",
                    origin="user_confirmed",
                ),
            )
        )
    assert result.changed and result.publication_pending
    assert store.load() == result.document
    assert not saver.runtime.list_prepare_tokens(kind="rule_snapshot")
    assert not list(store.path.parent.glob("format_write_*.pending.json"))


def test_direct_store_exposes_post_publication_result(book):
    _, store, _ = book
    document = replace(store.load(), revision=9)
    with patch(
        "src.application.format_receipts.record_publication", side_effect=OSError("receipt")
    ):
        with pytest.raises(BookGlossaryPublicationPending) as caught:
            store.save(document)
    assert caught.value.document == document == store.load()


@pytest.mark.parametrize("conflict", [False, True])
def test_prepublication_failure_or_cas_releases_request_preparations(book, conflict):
    from src.application.book_state_mutation import upsert_alias_rule

    _, store, saver = book
    mutation = BookStateMutation(store, saver.runtime)
    original = mutation._prepare_snapshot

    def prepare(*args):
        result = original(*args)
        if conflict:
            store.save(replace(store.load(), revision=10))
        return result

    with patch.object(mutation, "_prepare_snapshot", side_effect=prepare):
        if conflict:
            with pytest.raises(BookStateConflict):
                mutation.commit(
                    lambda doc: replace(
                        doc,
                        entities=upsert_alias_rule(
                            doc.entities,
                            source="Alice",
                            target="New",
                            language="en",
                            origin="user_confirmed",
                        ),
                    )
                )
        else:
            with patch.object(store, "save", side_effect=OSError("before replace")):
                with pytest.raises(BookStateCommitError):
                    mutation.commit(
                        lambda doc: replace(
                            doc,
                            entities=upsert_alias_rule(
                                doc.entities,
                                source="Alice",
                                target="New",
                                language="en",
                                origin="user_confirmed",
                            ),
                        )
                    )
    assert not saver.runtime.list_prepare_tokens(kind="rule_snapshot")
    for _ in range(5):
        saver.runtime.gc()
    assert saver.runtime.stats()["nodes"] == 0


def test_failed_exception_publication_releases_only_new_preparation(book):
    _, store, saver = book
    active = saver.runtime.publish_immutable_set("policy", ("active",))
    with patch.object(store, "save", side_effect=OSError("disk full")):
        result = publish_row_exceptions(store=store, runtime=saver.runtime, keys=("abandoned",))
    assert not result.committed
    assert len(saver.runtime.list_prepare_tokens()) == 1
    assert saver.runtime.get_prepare_token(f"set-{active}")
    for _ in range(5):
        saver.runtime.gc()
    assert saver.runtime.load_immutable_set(active) == {"active"}


def test_failed_rule_transition_releases_prepared_policy(book):
    _, store, saver = book
    from src.application.book_state_mutation import upsert_alias_rule

    BookStateMutation(store, saver.runtime).commit(
        lambda doc: replace(
            doc,
            entities=upsert_alias_rule(
                doc.entities, source="Alice", target="Book", language="en", origin="user_confirmed"
            ),
        )
    )
    previous = store.load()
    with patch.object(store, "save", side_effect=OSError("disk full")):
        with pytest.raises(BookStateCommitError):
            BookStateMutation(store, saver.runtime).commit(
                lambda doc: prepare_rule_transition(
                    doc,
                    replace(doc, entities=()),
                    global_rules=(GlossaryRule("Alice", "Global", "en"),),
                    runtime=saver.runtime,
                    rows=(PlanRow(0, "r", "Alice", "Book", False, "en"),),
                )
            )
    assert store.load() == previous
    assert not saver.runtime.list_prepare_tokens(kind="immutable_set")


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("historical_other", [False, True])
def test_fragment_ownership_conflicts_never_patch_or_retranslate(manual, historical_other):
    plan = build_term_consistency_plan(
        book_id="b",
        language="en",
        rows=(PlanRow(0, "r", "Alice and Bob", "Old met someone", manual, "en"),),
        rules=(
            GlossaryRule("Alice", "New", "en"),
            GlossaryRule("Bob", "BobNew" if historical_other else "Old", "en"),
        ),
        retired_targets={
            ("Alice", "en"): ("Old",),
            ("Bob", "en"): ("Old",) if historical_other else (),
        },
        allow_manual_patches=True,
    )
    assert not plan.patches and not plan.retranslation_indices
    assert plan.review_pending_indices == (0,)


def test_global_change_between_actual_write_slices_stops_old_patches(book):
    win, plan = patch_window(book)
    win._start_term_patch_job(book[1].load(), plan)
    win.root.pump_until(lambda: win._document.row(0).target == "New")
    written = win._document.target_lines().count("New")
    win._effective_glossary_rules = lambda language=None: (GlossaryRule("Alice", "Newest", "en"),)
    win.root.pump_until(lambda: not win._term_patch_active)
    assert win._document.target_lines().count("New") == written <= 100


def check_window(book, *, count=1000, target="New"):
    win, _ = patch_window(book, count)
    for index in range(count):
        win._document.apply_term_target(index, target)
    saver = book[2]
    saver.prepare("complete-body")
    saver.commit(
        save_token="complete-body",
        generation=win._document.version,
        target_lines=tuple(win._document.target_lines()),
        row_payload=win._document.metadata_snapshot(range(count)),
    )
    win._document.clear_dirty()
    win._last_term_save = (book[0].book_id, win._document, win._document.version)
    win._autosave = SimpleNamespace(state="CLEAN")
    win._record_term_check = MainWindow._record_term_check.__get__(win)
    win.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    return win


def test_real_entry_reuses_completed_check_without_freeze_or_classification(book):
    win = check_window(book)
    with (
        patch("src.ui.main_window.messagebox.showinfo"),
        patch(
            "src.application.term_history_plan.build_term_consistency_plan",
            wraps=build_term_consistency_plan,
        ) as classify,
    ):
        for _ in range(2):
            win._start_term_consistency_repair()
            win.root.pump_until(lambda: not win._term_plan_busy)
            if getattr(win, "_term_cache_worker", None):
                win._term_cache_worker.join(5)
        assert classify.call_count == 1
        ref = book[1].load().consistency.review_index_ref
        assert ref.startswith("check:") and load_check(book[2].runtime, ref)
        del win._term_completed_plan_cache
        win._start_term_consistency_repair()
        win.root.pump_until(lambda: not win._term_plan_busy)
        win._term_cache_worker.join(5)
        assert classify.call_count == 1  # SQLite reuse, independent of the memory result.
        win._document.update_target(0, "Different")
        win._start_term_consistency_repair(check_only=True)
        win.root.pump_until(lambda: not win._term_plan_busy)
        win._term_cache_worker.join(5)
        assert classify.call_count == 2


def test_completed_review_indices_survive_sqlite_paging(book):
    context, _, saver = book
    plan = build_term_consistency_plan(
        book_id=context.book_id,
        language="en",
        rows=tuple(PlanRow(i, f"r{i}", "Alice", "Wrong") for i in range(1201)),
        rules=(GlossaryRule("Alice", "New", "en"),),
    )
    ref = save_check(saver.runtime, "test", plan)
    assert load_check(saver.runtime, ref) == plan
    assert saver.runtime.completed_review_page(ref, 0) == tuple(range(500))
    assert saver.runtime.completed_review_page(ref, 2) == tuple(range(1000, 1201))
    assert saver.runtime.completed_pending_page(ref, offset=490, limit=200)


def test_other_language_rules_do_not_change_legacy_history_signature(book):
    context, _, saver = book
    english = GlossaryRule("Alice", "New", "en")
    signatures = []
    for french in ("Un", "Deux"):
        result = build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=(PlanRow(0, "r", "Alice", "New", False, "en"),),
            rules=(english,),
            check_rules=(english, GlossaryRule("Alice", french, "fr")),
            runtime_path=context.runtime_db_path,
            runtime_store=saver.runtime,
            retired_targets={("Alice", "fr"): (french,)},
        )
        signatures.append(result.plan.signature)
    assert signatures[0] == signatures[1]


def test_crashed_preparation_owner_releases_orphans_but_keeps_active_and_backup_roots(book):
    from src.infrastructure.book_runtime_store import BookRuntimeStore

    context, _, saver = book
    interrupted = BookRuntimeStore(context.runtime_db_path)
    orphan = interrupted.publish_immutable_set("policy", ("orphan",))
    backup = interrupted.publish_immutable_set("policy", ("backup",))
    active = saver.runtime.publish_immutable_set("policy", ("active",))
    saver.runtime.gc(protected=(backup,))
    orphan_token = next(
        token for token in interrupted.list_prepare_tokens() if token.startswith(f"set-{orphan}@")
    )
    assert saver.runtime.get_prepare_token(orphan_token)
    interrupted.close()
    for _ in range(5):
        saver.runtime.gc(protected=(backup,))
    assert not saver.runtime.get_prepare_token(orphan_token)
    assert saver.runtime.get_prepare_token(f"set-{active}")
    assert saver.runtime.load_immutable_set(backup) == {"backup"}
    with pytest.raises(Exception, match="缺失|不存在|找不到"):
        saver.runtime.load_immutable_set(orphan)


def test_failed_autosave_cancels_pending_only_if_actual_output_unchanged(book):
    from src.application.autosave import AutosaveCoordinator, SaveSnapshot
    from src.application.translation_document import TranslationDocument

    context, _, saver = book
    output = context.directory / "clipboard_target.txt"
    for partial in (False, True):
        output.write_text("Before", encoding="utf-8")

        class Writer:
            def __init__(self, partial):
                self.partial = partial

            def write_file(self, _path, _content):
                if self.partial:
                    output.write_text("Partial", encoding="utf-8")
                raise OSError("write failed")

        autosave = AutosaveCoordinator(
            document=TranslationDocument(),
            file_handler=Writer(partial),
            epub_processor=SimpleNamespace(),
            schedule_callback=lambda *_: None,
            result_callback=lambda *_: None,
            metadata_hook=saver,
        )
        autosave._save_worker(SaveSnapshot(1, output, None, ("After",), save_token="failure"))
        assert not autosave._result_queue.get_nowait().succeeded
        assert bool(saver.pending_manifest_token()) is partial


def test_failed_cache_page_write_never_publishes_partial_completed_result(book):
    _, _, saver = book

    def pages():
        yield "review_pending_indices", 0, "[0]"
        raise OSError("cache write interrupted")

    with pytest.raises(OSError):
        saver.runtime.save_completed_check("failed", "signature", "{}", pages())
    assert saver.runtime.completed_check("failed") is None


@pytest.mark.parametrize("corrupt", [False, True])
def test_bad_cached_pages_never_clear_real_pending_check(book, corrupt):
    win = check_window(book, count=1, target="Wrong")
    win._start_term_consistency_repair(check_only=True)
    win.root.pump_until(lambda: not win._term_plan_busy)
    win._term_cache_worker.join(5)
    ref = book[1].load().consistency.review_index_ref
    assert ref and not win._last_term_plan.is_fully_synced
    del win._term_completed_plan_cache
    if corrupt:
        book[2].runtime._connection.execute(
            "UPDATE term_check_pages SET payload=? WHERE cache_key=?", (b"corrupt", ref[6:])
        )
    else:
        book[2].runtime._connection.execute(
            "DELETE FROM term_check_pages WHERE cache_key=?", (ref[6:],)
        )
    assert load_check(book[2].runtime, ref) is None
    win._start_term_consistency_repair(check_only=True)
    win.root.pump_until(lambda: not win._term_plan_busy)
    win._term_cache_worker.join(5)
    assert not win._last_term_plan.is_fully_synced
    assert book[1].load().consistency.requires_full_check


def test_same_set_from_two_active_operations_has_independent_gc_pins(book):
    from src.infrastructure.book_runtime_store import BookRuntimeStore

    context, _, saver = book
    other = BookRuntimeStore(context.runtime_db_path)
    try:
        with other.preparation_scope():
            with saver.runtime.preparation_scope():
                ref = saver.runtime.publish_immutable_set("exception", ("same",))
                assert other.publish_immutable_set("exception", ("same",)) == ref
            for _ in range(5):
                saver.runtime.gc()
            assert other.load_immutable_set(ref) == {"same"}
            assert len(other.list_prepare_tokens(kind="immutable_set")) == 1
        for _ in range(5):
            saver.runtime.gc()
        assert not other.list_prepare_tokens(kind="immutable_set")
    finally:
        other.close()


def test_failed_same_set_does_not_unpin_an_active_preparation(book):
    _, store, saver = book
    active = saver.runtime.publish_immutable_set("exception", ("same",))
    with patch.object(store, "save", side_effect=OSError("disk full")):
        assert not publish_row_exceptions(
            store=store, runtime=saver.runtime, keys=("same",)
        ).committed
    for _ in range(5):
        saver.runtime.gc()
    assert saver.runtime.get_prepare_token(f"set-{active}")
    assert saver.runtime.load_immutable_set(active) == {"same"}


def test_cache_payload_generation_never_holds_runtime_lock(book):
    runtime = book[2].runtime
    producing, release, read_done = threading.Event(), threading.Event(), threading.Event()

    def pages():
        producing.set()
        assert release.wait(5)
        yield "review_pending_indices", 0, "[0]"

    writer = threading.Thread(
        target=lambda: runtime.save_completed_check("lock", "s", "{}", pages())
    )
    reader = threading.Thread(target=lambda: (runtime.database_uuid(), read_done.set()))
    writer.start()
    assert producing.wait(5)
    reader.start()
    try:
        assert read_done.wait(1), "cache producer blocked synchronous runtime reads"
    finally:
        release.set()
        writer.join(5)
        reader.join(5)


def test_cache_capacity_failure_does_not_discard_a_completed_history_check(book):
    context, _, saver = book
    with patch.object(saver.runtime, "save_completed_check", side_effect=OSError("capacity cap")):
        result = build_history_plan(
            book_id=context.book_id,
            language="en",
            rows=(PlanRow(0, "r", "Alice", "New", False, "en"),),
            rules=(GlossaryRule("Alice", "New", "en"),),
            runtime_path=context.runtime_db_path,
            runtime_store=saver.runtime,
        )
    assert result.plan.history_complete and result.plan.is_fully_synced


def test_background_cache_does_not_race_canonical_revision_on_immediate_recheck(book):
    win = check_window(book, count=10)
    producing, release = threading.Event(), threading.Event()
    save = book[2].runtime.save_completed_check

    def delayed_save(*args, **kwargs):
        if str(args[0]).startswith("history-"):
            return save(*args, **kwargs)
        producing.set()
        assert release.wait(5)
        return save(*args, **kwargs)

    with (
        patch.object(book[2].runtime, "save_completed_check", side_effect=delayed_save),
        patch("src.ui.main_window.messagebox.showinfo"),
        patch("src.ui.main_window.logger.warning") as warning,
    ):
        win._start_term_consistency_repair()
        win.root.pump_until(lambda: not win._term_plan_busy)
        assert producing.wait(5)
        first_worker = win._term_cache_worker
        revision = book[1].load().revision
        release.set()
        first_worker.join(5)
        assert book[1].load().revision == revision
        win._start_term_consistency_repair()
        win.root.pump_until(lambda: not win._term_plan_busy)
        win._term_cache_worker.join(5)
        assert not warning.called


def test_scoped_selected_rule_keeps_full_execution_guard_and_can_apply(book):
    win, _ = patch_window(book, 2)
    current = book[1].load()
    entity = current.entities[0]
    book[1].save(
        replace(
            current,
            entities=(
                replace(entity, rules=(replace(entity.rules[0], retired_targets=("Old",)),)),
            ),
        )
    )
    win.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    effective = (GlossaryRule("Alice", "New", "en"), GlossaryRule("Bob", "Bob", "en"))
    win._effective_glossary_rules = lambda language=None: effective
    win._start_term_consistency_repair(
        auto=True,
        selected_row_ids=frozenset({win._document.row(0).row_id}),
        selected_rule_keys=frozenset({("Alice", "en")}),
    )
    win.root.pump_until(
        lambda: not win._term_plan_busy and not getattr(win, "_term_patch_active", False)
    )
    assert win._document.row(0).target == "New"
    assert win._document.row(1).target == "Old"
    assert win._last_term_plan.execution_rule_digests


def test_scoped_mixed_languages_check_guards_each_language_before_apply(book):
    from src.domain.book_glossary import BookAliasRule
    from src.domain.glossary import select_glossary_rules

    win, _ = patch_window(book, 2)
    win._document.annotate_target_language(1, "fr", overwrite=True)
    current = book[1].load()
    book[1].save(
        replace(
            current,
            entities=(
                replace(
                    current.entities[0],
                    rules=(
                        BookAliasRule("Alice", "New", "en", retired_targets=("Old",)),
                        BookAliasRule("Alice", "Nouveau", "fr", retired_targets=("Old",)),
                    ),
                ),
            ),
        )
    )
    win.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    win._effective_glossary_rules = lambda language=None: select_glossary_rules(
        (*book[1].load().confirmed_rules(), GlossaryRule("Bob", "Bob", "en")), language or "en"
    )
    win._start_term_consistency_repair(
        auto=True,
        selected_row_ids=frozenset(win._document.row(i).row_id for i in range(2)),
        selected_rule_keys=frozenset({("Alice", "en"), ("Alice", "fr")}),
    )
    win.root.pump_until(
        lambda: not win._term_plan_busy and not getattr(win, "_term_patch_active", False)
    )
    assert win._document.target_lines() == ["New", "Nouveau"]
    assert set(win._last_term_plan.execution_rule_digests) == {"en", "fr"}
