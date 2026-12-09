"""Real EPUB, real API, isolated storage; evidence via the debug server."""

from __future__ import annotations

import faulthandler
import json
import os
import shutil
import sys
import tempfile
import time
import tkinter as tk
import traceback
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
EPUB = REPO.parent / "負けヒロインが多すぎる！ ＳＳＳ (ガガガ文庫).epub"
REAL_CFG = Path(os.environ["APPDATA"]) / "LightNovelTranslator/config"
sys.path.insert(0, str(REPO))

from src.app_paths import AppPaths  # noqa: E402
from src.application.feature_availability import (  # noqa: E402
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
)
from src.config.config_manager import ConfigManager  # noqa: E402
from src.infrastructure.storage_paths import StoragePathResolver  # noqa: E402
from src.ui.automatic_glossary_flow import AutomaticGlossaryFlow  # noqa: E402
from src.ui.main_window import MainWindow  # noqa: E402
from src.utils.logger import setup_logging  # noqa: E402


# #region debug-point A-D:runtime-evidence
def event(hypothesis, message, **data):
    payload = {
        "sessionId": "glossary-real-book",
        "runId": os.environ.get("GLOSSARY_PROBE_RUN", "pre-fix"),
        "hypothesisId": hypothesis,
        "location": "real_book_e2e.py",
        "msg": "[DEBUG] " + message,
        "data": data,
    }
    env = (REPO / ".dbg/glossary-real-book.env").read_text()
    endpoint = env.split("DEBUG_SERVER_URL=")[1].splitlines()[0]
    urllib.request.urlopen(
        urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
        ),
        timeout=3,
    ).close()


# #endregion

OUT = Path(tempfile.mkdtemp(prefix="glossary-review-"))
report = {"output": str(OUT), "epub": str(EPUB)}
event("D", "isolated setup", output=str(OUT))
data = OUT / "data"
cfg = data / "config"
cfg.mkdir(parents=True)
shutil.copy2(REAL_CFG / "api_config.json", cfg / "api_config.json")
raw = json.loads((cfg / "api_config.json").read_text(encoding="utf-8"))
# Bounded test waits. Credentials, endpoint and model are unchanged.
raw.update(http_connect_timeout=10.0, http_read_timeout=35.0, api_max_attempts=1)
if os.environ.get("GLOSSARY_NONSTREAM"):
    raw["enable_stream"] = False
(cfg / "api_config.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
paths = AppPaths.create(
    data_dir=data, config_dir=cfg, workspace_dir=data / "workspace", log_dir=data / "logs"
)
resolver = StoragePathResolver(paths)
storage = resolver.resolve(None)
resolver.ensure_directories(storage)
config = ConfigManager(app_paths=paths)
setup_logging(log_dir=paths.log_dir)


def pump(seconds, predicate):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        time.sleep(0.03)
    return False


root = tk.Tk()
root.withdraw()
window = None
faulthandler.dump_traceback_later(120, repeat=True)
try:
    configure_default_feature_availability(FeatureAvailability(FeatureLevel.FULL))
    window = MainWindow(root, config, app_paths=paths, storage_paths=storage)
    imported = window.file_importer._build_epub_import_result(EPUB, progress_callback=None)
    assert imported.succeeded, imported.user_message
    window.file_importer._commit_session(imported.session)
    assert pump(90, lambda: window._book_context is not None and not window._table_loading)
    event("D", "EPUB imported", rows=window._document.row_count)
    engine = window.translator.get()
    before = engine.api is None
    real_request = window._automatic_glossary_request_fn()
    assert callable(real_request)
    event("A", "first-use API initialized", was_none=before, api=type(engine.api).__name__)
    calls = []
    translation_requests = []
    real_transport = engine.api.translate_document_stream

    def checked_transport(*args, **kwargs):
        mode = window.translation_controller._current_mode
        translation_requests.append(mode)
        event("D", "document translation dispatched", mode=mode, count=len(translation_requests))
        assert mode == "term_recheck", "unrelated paid translation was requested"
        assert len(translation_requests) == 1, "unexpected additional paid request"
        return real_transport(*args, **kwargs)

    engine.api.translate_document_stream = checked_transport

    def request(prompt, system):
        kind = "detect" if "original_samples" in json.loads(prompt) else "extract"
        sequence = len(calls)
        event("A", "request begin", kind=kind, sequence=sequence)
        start = time.monotonic()
        response_dir = os.environ.get("GLOSSARY_RESPONSE_DIR")
        response = (
            (Path(response_dir) / f"response_{sequence:02d}.json").read_text(encoding="utf-8")
            if response_dir
            else real_request(prompt, system)
        )
        (OUT / f"response_{sequence:02d}.json").write_text(response or "", encoding="utf-8")
        record = {"kind": kind, "sequence": sequence, "seconds": round(time.monotonic() - start, 2)}
        calls.append(record)
        event("A", "request completed", **record)
        return response

    window._automatic_glossary_request_fn = lambda: request
    flow = window._automatic_term_flow()
    window.term_consistency_btn.invoke()
    assert pump(900, lambda: flow.phase in {"ready", "error", "stopped"} and flow.job is None)
    report.update(scan_phase=flow.phase, scan_message=flow.message, api_calls=calls)
    report["scan_responses_replayed"] = bool(os.environ.get("GLOSSARY_RESPONSE_DIR"))
    report["stream_enabled"] = raw.get("enable_stream", True)
    assert flow.phase == "ready", flow.message
    book = window._book_context.glossary_store().load()
    rules = [(rule.source, rule.target) for entity in book.entities for rule in entity.rules]
    source_lines = tuple(window._document.source_lines())
    assert all(any(source in line for line in source_lines) for source, _ in rules)
    assert len(rules) == len(dict(rules))
    report.update(rules=len(rules), scans=dict(book.automatic_glossary_scans))
    event("B", "real scan persisted", terms=len(rules), scans=report["scans"])
    reopened_flow = AutomaticGlossaryFlow(window)
    assert reopened_flow.ready()
    before_calls = len(calls)
    reopened_flow.start()
    assert reopened_flow.job is None and len(calls) == before_calls
    report["reloaded_scan_skipped"] = True
    event("D", "persisted scan skipped after flow reload")

    def settled():
        return (
            not getattr(window, "_term_plan_busy", False)
            and not getattr(window, "_term_patch_active", False)
            and not window.translation_controller.is_translating
            and window._term_ui_state.phase not in {"checking", "retranslating", "patching"}
        )

    assert pump(90, settled), "post-scan check did not settle"
    term = "八奈見杏菜"
    expected = dict(rules)[term]
    indices = [i for i, line in enumerate(source_lines) if term in line and 2 <= len(line) <= 24]
    correct_index, wrong_index = indices[0], indices[-1]
    assert correct_index != wrong_index
    correct_target = expected + "来了！"
    window._document.update_target(correct_index, correct_target, target_language="zh")
    window._document.update_target(wrong_index, "她到了。", target_language="zh")
    old_plan = getattr(window, "_last_term_plan", None)
    assert window.save_and_flush(), "explicit save failed"
    assert pump(90, lambda: not window._document.has_dirty_rows)
    event("C", "modified body saved", correct=correct_index, wrong=wrong_index)
    assert pump(
        90,
        lambda: window._last_term_plan is not None
        and window._last_term_plan is not old_plan
        and not window._term_plan_busy,
    ), "auto consistency plan did not finish"
    plan = window._last_term_plan
    report.update(plan_summary=dict(plan.summary), retranslation=list(plan.retranslation_indices))
    event("D", "sparse plan generated", **report["plan_summary"], indices=report["retranslation"])
    assert wrong_index in plan.retranslation_indices
    assert correct_index not in plan.retranslation_indices
    assert pump(180, settled), "paid repair did not settle within test deadline"
    assert pump(30, lambda: not window._document.has_dirty_rows)
    pump(2, lambda: False)
    after_wrong = window._document.row(wrong_index).target
    after_correct = window._document.row(correct_index).target
    report.update(
        correct_index=correct_index,
        wrong_index=wrong_index,
        expected=expected,
        after_wrong=after_wrong,
        correct_untouched=after_correct == correct_target,
        repaired=expected in after_wrong,
        ui_phase=window._term_ui_state.phase,
        ui_text=window._term_ui_state.text,
        storage_error=getattr(window, "_term_storage_error", ""),
        translation_requests=translation_requests,
    )
    assert translation_requests == ["term_recheck"]
    assert sum(bool(row.strip()) for row in window._document.target_lines()) == 2
    event("D", "repair outcome", **report)
    assert report["correct_untouched"] and report["repaired"] and not report["storage_error"]
    report["ok"] = True
except BaseException:
    report["traceback"] = traceback.format_exc()
    event("D", "probe failed", traceback=report["traceback"])
    raise
finally:
    faulthandler.cancel_dump_traceback_later()
    (OUT / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    event("D", "report saved", report=str(OUT / "report.json"))
    if window is not None:
        window.close(decision="discard")
    root.destroy()
