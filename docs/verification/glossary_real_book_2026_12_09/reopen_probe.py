"""Reopen isolated persisted data in a separate process, with API access forbidden."""

from __future__ import annotations

import json
import sys
import time
import tkinter as tk
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from src.app_paths import AppPaths  # noqa: E402
from src.application.feature_availability import (  # noqa: E402
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
)
from src.config.config_manager import ConfigManager  # noqa: E402
from src.infrastructure.storage_paths import StoragePathResolver  # noqa: E402
from src.ui.main_window import MainWindow  # noqa: E402

out = Path(sys.argv[1]).resolve()
prior = json.loads((out / "report.json").read_text(encoding="utf-8"))
assert prior["ok"]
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
requests = []


def forbidden_request():
    requests.append("unexpected API initialization")
    raise AssertionError(requests[-1])


window._automatic_glossary_request_fn = forbidden_request


def pump(seconds, predicate):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.03)
    return False


try:
    imported = window.file_importer._build_epub_import_result(Path(prior["epub"]))
    assert imported.succeeded, imported.user_message
    window.file_importer._commit_session(imported.session)
    assert pump(90, lambda: window._book_context is not None and not window._table_loading)
    flow = window._automatic_term_flow()
    assert flow.ready()
    flow.start()
    assert flow.job is None
    assert pump(90, lambda: not getattr(window, "_term_plan_busy", False))
    pump(3, lambda: False)
    doc = window._document
    assert doc.row(prior["wrong_index"]).target == prior["after_wrong"]
    assert doc.row(prior["correct_index"]).target == prior["expected"] + "来了！"
    assert sum(bool(row.strip()) for row in doc.target_lines()) == 2
    assert not doc.has_dirty_rows
    glossary = window._book_context.glossary_store().load()
    assert dict(glossary.automatic_glossary_scans) == prior["scans"]
    state = json.loads(window._book_context.state_path.read_text(encoding="utf-8"))
    assert not state.get("pending_save_token")
    assert not window.file_importer.book_recovery_error
    assert not requests
    assert window.translator.get().api is None
    result = {
        "ok": True,
        "rows": doc.row_count,
        "nonempty_targets": 2,
        "repaired_target_persisted": True,
        "correct_target_persisted": True,
        "scan_fingerprint_persisted": True,
        "scan_skipped": True,
        "api_requests": requests,
        "api_still_uninitialized": True,
        "pending_save_token": state.get("pending_save_token"),
        "recovery_error": window.file_importer.book_recovery_error,
    }
    (out / "reopen_report.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
finally:
    window.close(decision="discard")
    root.destroy()
