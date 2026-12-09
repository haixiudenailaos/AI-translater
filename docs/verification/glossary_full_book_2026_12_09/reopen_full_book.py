"""Independently reopen the complete persisted translation, prohibiting network use."""

# ruff: noqa: E402

from __future__ import annotations

import hashlib
import json
import sys
import time
import tkinter as tk
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from src.api.base_api import BaseAPI
from src.app_paths import AppPaths
from src.application.feature_availability import (
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
)
from src.config.config_manager import ConfigManager
from src.infrastructure.storage_paths import StoragePathResolver
from src.ui.main_window import MainWindow

out = Path(sys.argv[1]).resolve()
prior = json.loads((out / "report.json").read_text(encoding="utf-8"))
expected = json.loads((out / "final_rows.json").read_text(encoding="utf-8"))
requests = []


def forbidden(*args, **kwargs):
    requests.append("forbidden API request")
    raise AssertionError(requests[-1])


BaseAPI.complete_auxiliary = forbidden
BaseAPI.translate_document_stream = forbidden
BaseAPI.translate_stream = forbidden
data = out / "data"
paths = AppPaths.create(
    data_dir=data,
    config_dir=data / "config",
    workspace_dir=data / "workspace",
    log_dir=data / "logs",
)
storage = StoragePathResolver(paths).resolve(None)
configure_default_feature_availability(FeatureAvailability(FeatureLevel.FULL))
root = tk.Tk()
root.withdraw()
window = MainWindow(root, ConfigManager(app_paths=paths), app_paths=paths, storage_paths=storage)
window._automatic_glossary_request_fn = forbidden


def pump(seconds, predicate):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.02)
    return False


try:
    imported = window.file_importer._build_epub_import_result(Path(prior["epub"]))
    assert imported.succeeded, imported.user_message
    window.file_importer._commit_session(imported.session)
    assert pump(90, lambda: window._book_context is not None and not window._table_loading)
    assert window._document.row_count == len(expected)
    mismatches = []
    for i, row in enumerate(expected):
        actual = window._document.row(i)
        for key in (
            "source",
            "target",
            "row_id",
            "target_language",
            "manually_edited",
            "edit_revision",
            "metadata_revision",
        ):
            if getattr(actual, key) != row[key]:
                mismatches.append({"index": i, "field": key})
    assert not mismatches, mismatches[:20]
    flow = window._automatic_term_flow()
    assert flow.ready()
    flow.start()
    assert flow.job is None
    assert pump(90, lambda: not getattr(window, "_term_plan_busy", False))
    pump(3, lambda: False)
    book = window._book_context.glossary_store().load()
    assert dict(book.automatic_glossary_scans) == prior["scan_fingerprints"]
    state = json.loads(window._book_context.state_path.read_text(encoding="utf-8"))
    assert not state.get("pending_save_token")
    assert not window.file_importer.book_recovery_error
    assert not window._document.has_dirty_rows
    assert window.translator.get().api is None
    assert not requests
    assert hashlib.sha256(Path(prior["epub"]).read_bytes()).hexdigest() == prior["source_sha256"]
    result = {
        "ok": True,
        "rows": len(expected),
        "translated_rows": sum(bool(row["target"].strip()) for row in expected),
        "row_content_and_metadata_preserved": True,
        "scan_skipped": True,
        "api_requests": requests,
        "api_still_uninitialized": True,
        "pending_save_token": state.get("pending_save_token"),
        "recovery_error": window.file_importer.book_recovery_error,
        "source_unchanged": True,
    }
    (out / "reopen_report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False))
finally:
    window.close(decision="discard")
    root.destroy()
