"""Dispatch provenance, rule ABA, unreadable globals and custom endpoint regressions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from docs.verification.term_guidance_audit_2026_12_07.reproduce_findings import (
    probe_old_batch_releases_new_policy,
    probe_rule_aba_undo,
)
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.book_state_mutation import BookStateMutation, find_alias_rule
from src.application.glossary_runtime import GlossaryRuntime
from src.application.glossary_usage_store import UsageSnapshotBuilder
from src.application.term_consistency import forward_policy_key
from src.application.term_consistency_coordinator import TermWorkLifecycle
from src.application.term_group_undo import redo_term_change_group, undo_term_change_group
from src.application.term_rule_changes import prepare_rule_transition
from src.application.term_sync_history import TermChangeGroupEntry, TermSyncHistory
from src.application.translation_document import RowSeed, TranslationDocument
from src.application.translation_protocol_capabilities import capabilities_from_api
from src.domain.book_glossary import BookAliasRule
from src.domain.glossary import GlossaryRule
from src.infrastructure.book_runtime_store import (
    RUNTIME_SCHEMA_VERSION,
    BatchRecord,
    BookRuntimeStore,
)
from src.ui.glossary_window import GlossaryWindow
from src.ui.main_window import MainWindow
from src.ui.settings_window import SettingsWindow
from tests.test_dynamic_glossary_translation import GlossaryConfigManager
from tests.test_term_guidance_and_round3_repairs_2026_12_07 import candidate_window


@pytest.fixture
def book(tmp_path):
    context = BookRegistry(tmp_path / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice\nBob"
    )
    saver = BookSaveCoordinator(context)
    yield context, saver
    saver.close()


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _protect(book, rules):
    context, saver = book
    ref = saver.runtime.publish_immutable_set(
        "policy", [forward_policy_key("r", rule) for rule in rules]
    )
    result = BookStateMutation(context.glossary_store(), saver.runtime).commit(
        lambda doc: replace(
            doc,
            consistency=replace(
                doc.consistency,
                forward_only_policies_ref=ref,
                forward_only_policy_revision=doc.revision + 1,
            ),
        )
    )
    return ref, result.document.revision


def _save_consumption(book, *, token, rules, revision, normal=True, evidence=True, target="New"):
    _, saver = book
    digest, node = UsageSnapshotBuilder(saver.runtime).node_for_rules(rules)
    usage = ("r", "en", token, digest, 0, tuple(r.source for r in rules))
    if evidence:
        usage += (_sha("Alice Bob"), _sha(target), 0, 0)
    saver.prepare(token)
    result = saver.commit(
        save_token=token,
        generation=1,
        target_lines=(target,),
        row_payload=(("r", 0, "Alice Bob", target, "en", "machine", False, 0, 0),),
        usage_payload=(usage,),
        batch_payload=(
            (token, "run", 0, 0, digest, "en", "openai_chat", digest, revision, normal),
        ),
        snapshot_nodes=(node,) if node else (),
    )
    return result


def test_old_dispatched_batch_keeps_new_protection_and_full_history_plan(tmp_path):
    result = probe_old_batch_releases_new_policy(tmp_path)
    assert result["saved"] and result["history_complete"]
    assert result["policy_before"] == result["policy_after"] == 1
    assert result["next_patches"] == 0 and not result["next_retranslate"]


@pytest.mark.parametrize("case", ["new", "old", "repair", "missing_evidence", "wrong_rule"])
def test_only_matching_new_normal_consumption_releases_policy(book, case):
    context, saver = book
    rule = GlossaryRule("Alice", "New", "en")
    bob = GlossaryRule("Bob", "Bob New", "en")
    ref, boundary = _protect(book, (rule, bob))
    rules = (replace(rule, target="Old"),) if case == "wrong_rule" else (rule,)
    result = _save_consumption(
        book,
        token=case,
        rules=rules,
        revision=boundary - 1 if case == "old" else boundary,
        normal=case != "repair",
        evidence=case != "missing_evidence",
    )
    assert result.manifest_published
    document = context.glossary_store().load()
    actual = saver.runtime.load_immutable_set(document.consistency.forward_only_policies_ref)
    expected = {forward_policy_key("r", bob)}
    if case != "new":
        expected.add(forward_policy_key("r", rule))
        assert document.consistency.forward_only_policies_ref == ref
    assert actual == expected
    assert document.consistency.forward_only_policy_revision == boundary
    batch = saver.runtime.get_batch(case)
    assert batch.book_revision == (boundary - 1 if case == "old" else boundary)
    assert batch.normal_translation == (case != "repair")


def test_old_legacy_policy_without_dispatch_boundary_stays_protected(book):
    context, saver = book
    rule = GlossaryRule("Alice", "New", "en")
    ref, boundary = _protect(book, (rule,))
    BookStateMutation(context.glossary_store(), saver.runtime).commit(
        lambda doc: replace(
            doc, consistency=replace(doc.consistency, forward_only_policy_revision=0)
        )
    )
    _save_consumption(book, token="legacy-policy", rules=(rule,), revision=boundary)
    assert context.glossary_store().load().consistency.forward_only_policies_ref == ref


def test_schema5_upgrade_preserves_batch_but_does_not_invent_dispatch_proof(tmp_path):
    path = tmp_path / "runtime.sqlite3"
    with BookRuntimeStore(path) as runtime:
        runtime.save_commit(
            save_token="initial",
            generation=1,
            output_digest="",
            batches=(BatchRecord("legacy-batch"),),
        )
        runtime.reserve_term_attempts((("slot", "r", "used"),), "paid")
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE translation_batches DROP COLUMN book_revision")
        db.execute("ALTER TABLE translation_batches DROP COLUMN normal_translation")
        db.execute("PRAGMA user_version=5")
    with BookRuntimeStore(path) as runtime:
        assert (
            runtime._connection.execute("PRAGMA user_version").fetchone()[0]
            == RUNTIME_SCHEMA_VERSION
        )
        batch = runtime.get_batch("legacy-batch")
        assert batch.book_revision == -1 and not batch.normal_translation
        assert runtime.available_term_attempts((("slot", "r", "used"),)) == (False,)
        assert runtime._connection.execute("PRAGMA foreign_key_check").fetchone() is None


def test_rule_aba_conflicts_instead_of_overwriting_later_choice(tmp_path):
    result = probe_rule_aba_undo(tmp_path)
    assert result["restored_rules"] == 0 and result["failed_rules"] == 1
    assert result["final_target"] == "B"


def _change_rule(book, source, target):
    context, saver = book
    window = GlossaryWindow.__new__(GlossaryWindow)
    return (
        BookStateMutation(context.glossary_store(), saver.runtime)
        .commit(
            lambda doc: window._upsert_book_rule(
                BookAliasRule(
                    source, target, "en", origin="user_edit", operation_id="adoption-origin"
                ),
                "term",
                document=doc,
            )
        )
        .document
    )


def test_rule_write_receipts_survive_reopen_and_allow_inverse_chain(book):
    context, saver = book
    a = _change_rule(book, "Alice", "A")
    b = _change_rule(book, "Alice", "B")
    before = find_alias_rule(a.entities, "Alice", "en")[1]
    after = find_alias_rule(b.entities, "Alice", "en")[1]
    assert before.write_id and before.write_id != after.write_id
    # An unrelated rule edit must not invalidate this binding's undo.
    _change_rule(book, "Bob", "Bob New")
    history = TermSyncHistory(context.history_dir)
    group = TermChangeGroupEntry(
        "g",
        "2026-12-07T00:00:00+00:00",
        "committed",
        book_id=context.book_id,
        rule_changes=(("Alice", "en", "A", "B"),),
        rule_before=(before.to_dict(),),
        rule_after=(after.to_dict(),),
    )
    history.record_group(group)
    saver.close()
    reopened = BookSaveCoordinator(context)
    try:
        doc = TranslationDocument()
        args = dict(
            document=doc,
            entry=group,
            store=context.glossary_store(),
            runtime=reopened.runtime,
            history=history,
        )
        result = undo_term_change_group(**args)
        assert result.restored_rules == 1 and result.failed_rules == 0
        current = find_alias_rule(context.glossary_store().load().entities, "Alice", "en")[1]
        assert current.target == "A" and current.write_id not in (before.write_id, after.write_id)
        assert current.operation_id == "adoption-origin"
        redo = redo_term_change_group(**args)
        assert redo.restored_rules == 1 and redo.failed_rules == 0
        current = find_alias_rule(context.glossary_store().load().entities, "Alice", "en")[1]
        assert current.target == "B" and current.write_id != after.write_id
        assert undo_term_change_group(**args).restored_rules == 1
    finally:
        reopened.close()


def _seed_observation(book):
    context, saver = book
    rules = (GlossaryRule("Alice", "Old", "en"), GlossaryRule("Bob", "Bob", "en"))
    return (
        BookStateMutation(context.glossary_store(), saver.runtime)
        .commit(
            lambda doc: prepare_rule_transition(
                doc,
                doc,
                global_rules=rules,
                runtime=saver.runtime,
                old_catalog=(),
            )
        )
        .document
    )


def _broken_config():
    return SimpleNamespace(
        glossary_load_error="glossary.json: invalid JSON",
        get_glossary=lambda: {"terms": []},
        get_glossary_rules=lambda language: (),
    )


def test_book_rule_edit_preserves_baseline_pending_and_recovery_diagnostic(book, monkeypatch):
    context, saver = book
    before = _seed_observation(book)
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.config_manager = _broken_config()
    window.book_store = context.glossary_store()
    window._book_document = before
    window._book_loaded = True
    window._dirty = True
    window.window = object()
    window._book_runtime = lambda: saver.runtime
    window.book_rules_changed = Mock()
    warning = Mock()
    monkeypatch.setattr("src.ui.glossary_window.messagebox.showwarning", warning)
    mutate = Mock()
    assert not window._apply_book_change(mutate)
    mutate.assert_not_called()
    assert context.glossary_store().load() == before and window._dirty
    text = warning.call_args.args[1]
    assert "glossary.json" in text and "重新导入" in text
    window.book_rules_changed.assert_not_called()


def test_candidate_adoption_fails_before_intent_and_keeps_observation(book, monkeypatch):
    context, saver = book
    before = _seed_observation(book)
    window = candidate_window(context, saver.runtime, monkeypatch)
    # Use the real checked catalog loader instead of the test helper's empty stub.
    window._all_global_rules = GlossaryWindow._all_global_rules.__get__(window)
    window.config_manager = _broken_config()
    window.confirm_selected_candidates()
    assert context.glossary_store().load() == before
    state = window._candidate_store.load().candidates[0].state_for("zh")
    assert state.draft_target == "Alice New"
    assert state.adoption_intent is None and state.adoption_receipt is None


def _main_window(book):
    context, saver = book
    window = MainWindow.__new__(MainWindow)
    window._term_action_allowed = lambda **kwargs: True
    window.root = object()
    window._document = TranslationDocument()
    window._document.replace(["Alice"], ["New"], seeds=[RowSeed(row_id="r", language="en")])
    window._selected_row_indices = lambda: [0]
    window._book_glossary_store_for_state = context.glossary_store
    window._term_sync_history = lambda: TermSyncHistory(context.history_dir)
    window._book_save_coordinator = saver
    window._acquire_book_write_lease = lambda purpose: True
    window._release_book_write_if_idle = Mock()
    window._on_book_rules_changed = Mock()
    window.update_status = Mock()
    window.config_manager = _broken_config()
    return window


def test_explicit_book_term_cannot_treat_unreadable_globals_as_empty(book, monkeypatch):
    context, _ = book
    before = _seed_observation(book)
    window = _main_window(book)
    monkeypatch.setattr(
        "src.ui.main_window.simpledialog.askstring", Mock(side_effect=["Alice", "New"])
    )
    window.set_selected_book_term()
    assert context.glossary_store().load() == before
    assert "glossary.json" in window.update_status.call_args.args[0]
    window._on_book_rules_changed.assert_not_called()


def test_inherited_preview_reports_load_error_and_recovery_not_empty_result(book, monkeypatch):
    context, _ = book
    before = _seed_observation(book)
    window = _main_window(book)
    warning, info = Mock(), Mock()
    monkeypatch.setattr("src.ui.main_window.simpledialog.askstring", Mock(return_value="1"))
    monkeypatch.setattr("src.ui.main_window.messagebox.showwarning", warning)
    monkeypatch.setattr("src.ui.main_window.messagebox.showinfo", info)
    window.preview_inherited_rule_repair()
    assert context.glossary_store().load() == before
    assert "glossary.json" in warning.call_args.args[1]
    assert "重新导入" in warning.call_args.args[1]
    info.assert_not_called()


def test_production_lifecycle_has_no_alternative_executor_or_fee_cache():
    lifecycle = TermWorkLifecycle()
    token = lifecycle.work_token
    assert lifecycle.is_current(token)
    lifecycle.stop()
    assert not lifecycle.is_current(token)
    lifecycle.resume()
    assert not lifecycle.is_current(token)
    assert lifecycle.is_current(lifecycle.work_token)
    assert not hasattr(lifecycle, "execute") and not hasattr(lifecycle, "should_dispatch")


def test_hunyuan_to_custom_dialog_saves_chat_and_final_request_injects_terms(monkeypatch):
    """Invoke the real dialog save callback, then the real API over MockTransport."""
    buttons = {}

    class Var:
        def __init__(self, value=None):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    def widget(*args, **kwargs):
        result = Mock()
        if kwargs.get("text") == "保存并使用":
            buttons["save"] = kwargs["command"]
        return result

    dialog = Mock(winfo_screenwidth=lambda: 1920, winfo_screenheight=lambda: 1080)
    monkeypatch.setattr("src.ui.settings_window.tk.Toplevel", lambda parent: dialog)
    monkeypatch.setattr("src.ui.settings_window.tk.StringVar", Var)
    monkeypatch.setattr("src.ui.settings_window.tk.BooleanVar", Var)
    for name in ("Frame", "Label", "Entry", "Button", "Checkbutton"):
        monkeypatch.setattr(f"src.ui.settings_window.ttk.{name}", widget)
    for name in ("showinfo", "showwarning", "showerror"):
        monkeypatch.setattr(f"src.ui.settings_window.messagebox.{name}", Mock())
    old = {
        "provider": "siliconflow",
        "translation_protocol": "hunyuan_mt",
        "model_name": "tencent/Hunyuan-MT-7B",
    }
    saved = {}

    def save(config):
        saved.update(config)
        return SimpleNamespace(failed=False, session_only=False)

    config = SimpleNamespace(
        get_provider_config=lambda provider: {
            "base_url": "https://example.com/v1",
            "api_key": "test-key",
            "model_name": "chat",
        },
        save_api_config=save,
        get_api_config=lambda: dict(saved),
    )
    window = SettingsWindow.__new__(SettingsWindow)
    window.window = Mock()
    window.config_manager = config
    window.api_config = old
    window._protocol_id = "hunyuan_mt"
    window._protocol_manual = True
    for name, value in (
        ("temperature", 0),
        ("provider", "siliconflow"),
        ("provider_display", "SiliconFlow"),
        ("base_url", ""),
        ("api_key", ""),
        ("model", ""),
        ("protocol", ""),
    ):
        setattr(window, name + "_var", Var(value))
    window.provider_display_map = {"openai_compatible": "OpenAI compatible"}
    window.model_combo = Mock()
    window.protocol_combo = Mock()
    window.callback = Mock()
    window.open_custom_api_dialog()
    buttons["save"]()
    assert saved["translation_protocol"] == window._protocol_id == "openai_chat"
    assert not window._protocol_manual
    assert "通用聊天" in window.protocol_var.get()

    from src.api.openai_compatible_api import OpenAICompatibleAPI
    from src.core.translator import TranslatorEngine

    manager = GlossaryConfigManager((GlossaryRule("Alice", "艾丽斯", "zh"),))
    manager._api_config.update(saved, enable_cache=False, enable_batch=False)
    engine = TranslatorEngine(manager)
    engine._init_api()
    engine.glossary_runtime = GlossaryRuntime(manager)
    requests = []

    def response(request):
        body = json.loads(request.content)
        requests.append(body)
        user = body["messages"][-1]["content"]
        text = "\n".join(line[:10] + "艾丽斯" for line in user.splitlines())
        data = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
        return httpx.Response(200, text="data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n")

    assert isinstance(engine.api, OpenAICompatibleAPI)
    capabilities = capabilities_from_api(engine.api, saved)
    assert capabilities.supports_system_prompt and capabilities.supports_glossary_injection
    events, completed = [], []
    try:
        with httpx.Client(transport=httpx.MockTransport(response)) as client:
            monkeypatch.setattr(engine.api, "_using_client", lambda: nullcontext(client))
            engine.translate_fast_mode(
                "Alice", lambda _, data: events.append(data), completed.append
            )
        assert completed[0].status.value == "succeeded"
        assert len(requests) == 1
        system = requests[0]["messages"][0]
        assert system["role"] == "system" and "Alice → 艾丽斯" in system["content"]
        identity = next(event["batch_identity"] for event in events if event.get("batch_identity"))
        assert identity.protocol_id == "openai_chat"
    finally:
        engine.api.close()
