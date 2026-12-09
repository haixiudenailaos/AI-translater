"""Change a frequent glossary binding on a copy of the completed real book."""

# ruff: noqa: E402

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import tkinter as tk
import traceback
from dataclasses import replace
from pathlib import Path
from tkinter import messagebox

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from src.api.base_api import BaseAPI
from src.app_paths import AppPaths
from src.application.book_state_mutation import BookStateMutation
from src.application.feature_availability import (
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
)
from src.application.term_consistency import build_term_consistency_plan
from src.application.term_rule_changes import prepare_rule_transition
from src.config.config_manager import ConfigManager
from src.infrastructure.storage_paths import StoragePathResolver
from src.ui.main_window import MainWindow

out = Path(sys.argv[1]).resolve()
prior = json.loads((out / "report.json").read_text(encoding="utf-8"))
data = Path(tempfile.mkdtemp(prefix="rule-change-", dir=out)) / "data"
shutil.copytree(out / "data", data)
# Registries store absolute locations. Rebase only the fixture's registry so
# the copied identity is opened in its own data root rather than forked empty.
old_root = str((out / "data").resolve())


def rebase(value):
    if isinstance(value, str):
        return (
            str(data) + value[len(old_root) :]
            if value.casefold().startswith(old_root.casefold())
            else value
        )
    if isinstance(value, list):
        return [rebase(item) for item in value]
    if isinstance(value, dict):
        return {rebase(key): rebase(item) for key, item in value.items()}
    return value


registry = data / "books" / "registry.json"
registry.write_text(
    json.dumps(
        rebase(json.loads(registry.read_text(encoding="utf-8"))), ensure_ascii=False, indent=2
    ),
    encoding="utf-8",
)
requests = []
report = {"ok": False}


def forbidden(*args, **kwargs):
    requests.append("unexpected paid request")
    raise AssertionError(requests[-1])


BaseAPI.complete_auxiliary = forbidden
BaseAPI.translate_document_stream = forbidden
BaseAPI.translate_stream = forbidden
messagebox.showinfo = lambda *a, **k: None
messagebox.showwarning = lambda *a, **k: None
messagebox.showerror = lambda *a, **k: None
messagebox.askyesno = lambda title, message, **kw: (
    print("CONFIRM", title, message, flush=True) or True
)
messagebox.askyesnocancel = lambda title, message, **kw: (
    print("CONFIRM", title, message, flush=True) or True
)
paths = AppPaths.create(
    data_dir=data,
    config_dir=data / "config",
    workspace_dir=data / "workspace",
    log_dir=data / "logs",
)
resolver = StoragePathResolver(paths)
storage = resolver.resolve(None)
resolver.ensure_directories(storage)
configure_default_feature_availability(FeatureAvailability(FeatureLevel.FULL))
root = tk.Tk()
root.withdraw()
window = MainWindow(root, ConfigManager(app_paths=paths), app_paths=paths, storage_paths=storage)


def pump(seconds, predicate):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.02)
    return False


def idle():
    return not (
        getattr(window, "_term_plan_busy", False)
        or getattr(window, "_term_patch_active", False)
        or getattr(window, "_term_observation", None)
        or window.translation_controller.is_translating
    )


try:
    print("Opening copied book", str(data), flush=True)
    imported = window.file_importer._build_epub_import_result(Path(prior["epub"]))
    assert imported.succeeded
    window.file_importer._commit_session(imported.session)
    assert pump(90, lambda: window._book_context is not None and not window._table_loading)
    assert pump(90, idle)
    print("Imported", window._document.row_count, flush=True)
    assert sum(bool(s.strip()) for s in window._document.target_lines()) == 3105
    pump(2, lambda: False)
    original_targets = window._document.target_lines()
    rules = window._effective_glossary_rules("zh")
    candidates = []
    coverage = json.loads((out / "term_coverage.json").read_text(encoding="utf-8"))
    ordered = sorted(
        rules,
        key=lambda r: coverage.get(r.source, {}).get("counts", {}).get("exact", 0),
        reverse=True,
    )
    for rule in ordered[:12]:
        if rule.target_language != "zh":
            continue
        replacement = replace(rule, target="术语测试译名")
        hypothetical = [replacement if r.key == rule.key else r for r in rules]
        plan = build_term_consistency_plan(
            book_id=window._book_context.book_id,
            language="zh",
            rows=window._term_rule_rows(),
            rules=hypothetical,
            retired_targets={rule.key: (rule.target,)},
            action_rule_keys=frozenset({rule.key}),
            max_details=100000,
        )
        if len(plan.patches) >= 5 and not plan.retranslation_indices:
            candidates.append((len(plan.patches), rule, plan))
    assert candidates, "No suitable deterministic multirow binding found"
    _, rule, plan = max(candidates, key=lambda item: item[0])
    print("Chosen rule", rule.source, len(plan.patches), flush=True)
    manual_index = plan.patches[0].index
    window._document.update_target(
        manual_index, original_targets[manual_index], manually_edited=True, target_language="zh"
    )
    assert window.save_and_flush()
    assert pump(90, lambda: not window._document.has_dirty_rows and idle())
    runtime = window._book_save_coordinator.runtime
    store = window._book_context.glossary_store()

    def mutate(book):
        entities = []
        for entity in book.entities:
            changed = any(r.key == rule.key for r in entity.rules)
            bindings = tuple(
                replace(r, target="术语测试译名", retired_targets=(r.target,), origin="user_edit")
                if r.key == rule.key
                else r
                for r in entity.rules
            )
            entities.append(
                replace(
                    entity,
                    rules=bindings,
                    execution_revision=entity.execution_revision + int(changed),
                )
            )
        return prepare_rule_transition(
            book,
            book.with_entities(entities),
            global_rules=(),
            runtime=runtime,
            rows=window._term_rule_rows(),
        )

    BookStateMutation(store, runtime).commit(mutate)
    window._on_book_rules_changed()
    assert pump(90, lambda: "术语测试译名" in "\n".join(window._document.target_lines()))
    assert pump(90, idle)
    assert window.save_and_flush()
    assert pump(90, lambda: not window._document.has_dirty_rows and idle())
    pump(3, lambda: False)
    expected_targets = list(original_targets)
    for patch in plan.patches:
        if patch.index != manual_index:
            expected_targets[patch.index] = patch.apply(expected_targets[patch.index])
    actual = window._document.target_lines()
    mismatches = [i for i in range(len(actual)) if actual[i] != expected_targets[i]]
    changed = [i for i in range(len(actual)) if actual[i] != original_targets[i]]
    report.update(
        source_term=rule.source,
        old_target=rule.target,
        new_target="术语测试译名",
        rows_checked=len(actual),
        expected_patched_rows=len({p.index for p in plan.patches if p.index != manual_index}),
        changed_rows=changed,
        manual_index=manual_index,
        manual_preserved=actual[manual_index] == original_targets[manual_index],
        mismatches=mismatches,
        api_requests=requests,
        storage_error=getattr(window, "_term_storage_error", ""),
        ui_phase=window._term_ui_state.phase,
        ui_text=window._term_ui_state.text,
    )
    assert not mismatches, mismatches[:20]
    assert not requests
    assert report["manual_preserved"] and not report["storage_error"]
    report["ok"] = True
except BaseException:
    report["traceback"] = traceback.format_exc()
    raise
finally:
    (out / "rule_change_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    window.close(decision="discard")
    root.destroy()
