"""Full production GUI/controller run against the requested EPUB in isolated storage."""

# ruff: noqa: E402

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
from dataclasses import asdict
from pathlib import Path
from tkinter import messagebox
from zipfile import ZipFile

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from src.app_paths import AppPaths
from src.application.export_job import ExportJob, ExportResult
from src.application.feature_availability import (
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
)
from src.application.term_consistency import build_term_consistency_plan
from src.config.config_manager import ConfigManager
from src.infrastructure.storage_paths import StoragePathResolver
from src.ui.main_window import MainWindow
from src.utils.logger import setup_logging

EPUB = REPO.parent / "負けヒロインが多すぎる！ ＳＳＳ (ガガガ文庫).epub"
OUT = Path(tempfile.mkdtemp(prefix="glossary-full-book-"))
EVIDENCE = Path(__file__).resolve().parent
EVIDENCE.mkdir(parents=True, exist_ok=True)
(EVIDENCE / "latest_run.txt").write_text(str(OUT), encoding="utf-8")
START = time.monotonic()
report = {"output": str(OUT), "epub": str(EPUB), "ok": False}
lock = threading.RLock()
window = None
root = None
last_heartbeat = 0.0


def event(event_type, **data):
    record = {"elapsed_seconds": round(time.monotonic() - START, 2), "event": event_type, **data}
    with lock:
        with (OUT / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    print(json.dumps(record, ensure_ascii=False), flush=True)


def persist():
    with lock:
        (OUT / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def pump(seconds, predicate):
    global last_heartbeat
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        root.update()
        if predicate():
            return True
        now = time.monotonic()
        if now - last_heartbeat >= 30:
            last_heartbeat = now
            event(
                "heartbeat",
                translated=sum(bool(s.strip()) for s in window._document.target_lines()),
                rows=window._document.row_count,
                mode=window.translation_controller._current_mode,
                term_phase=getattr(getattr(window, "_term_ui_state", None), "phase", "importing"),
            )
        time.sleep(0.02)
    return False


def settled():
    return not (
        window.translation_controller.is_translating
        or getattr(window, "_term_plan_busy", False)
        or getattr(window, "_term_patch_active", False)
        or getattr(window, "_term_observation", None)
        or window._term_ui_state.phase in {"checking", "retranslating", "patching"}
    )


def dump_body(name):
    rows = [asdict(window._document.row(i)) for i in range(window._document.row_count)]
    (OUT / name).write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return rows


def audit(name):
    plan = build_term_consistency_plan(
        book_id=window._book_context.book_id,
        language="zh",
        rows=window._term_rule_rows(),
        rules=window._effective_glossary_rules("zh"),
    )
    data = asdict(plan)
    data["fully_synced"] = plan.is_fully_synced
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    event("audit", filename=name, summary=dict(plan.summary), fully_synced=plan.is_fully_synced)
    return plan


def dialog(title, message, **kwargs):
    event("dialog", title=str(title), message=str(message))
    if "ask" in kwargs.get("_kind", ""):
        return True


try:
    before_hash = hashlib.sha256(EPUB.read_bytes()).hexdigest()
    data = OUT / "data"
    cfg = data / "config"
    cfg.mkdir(parents=True)
    real_cfg = Path(os.environ["APPDATA"]) / "LightNovelTranslator/config"
    for name in ("api_config.json", "app_config.json"):
        shutil.copy2(real_cfg / name, cfg / name)
    raw = json.loads((cfg / "api_config.json").read_text(encoding="utf-8"))
    raw.update(enable_cache=False)
    (cfg / "api_config.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    app = json.loads((cfg / "app_config.json").read_text(encoding="utf-8"))
    app["storage"] = {}
    app["preflight_confirm_warnings"] = False
    (cfg / "app_config.json").write_text(json.dumps(app, ensure_ascii=False), encoding="utf-8")
    paths = AppPaths.create(
        data_dir=data, config_dir=cfg, workspace_dir=data / "workspace", log_dir=data / "logs"
    )
    resolver = StoragePathResolver(paths)
    storage = resolver.resolve(None)
    resolver.ensure_directories(storage)
    setup_logging(log_dir=paths.log_dir)
    config = ConfigManager(app_paths=paths)
    report["settings"] = {
        k: config.get_app_config().get(k)
        for k in ("target_language", "batch_lines", "translation_concurrency", "small_model_mode")
    }
    report["settings"].update(
        {
            k: raw.get(k)
            for k in ("provider", "model_name", "enable_stream", "context_window_tokens")
        }
    )
    configure_default_feature_availability(FeatureAvailability(FeatureLevel.FULL))
    # Dismiss informational dialogs; authorization is the user's full-book test request.
    messagebox.showinfo = dialog
    messagebox.showwarning = dialog
    messagebox.showerror = dialog
    messagebox.askyesno = lambda title, message, **kw: (
        event("confirmation", title=str(title), message=str(message)) or True
    )
    root = tk.Tk()
    root.withdraw()
    window = MainWindow(root, config, app_paths=paths, storage_paths=storage)
    root.report_callback_exception = lambda *args: event(
        "tk_exception", traceback="".join(traceback.format_exception(*args))
    )
    imported = window.file_importer._build_epub_import_result(EPUB)
    assert imported.succeeded, imported.user_message
    window.file_importer._commit_session(imported.session)
    assert pump(90, lambda: window._book_context is not None and not window._table_loading)
    report["rows"] = window._document.row_count
    report["source_sha256"] = before_hash
    event("imported", rows=report["rows"], settings=report["settings"], output=str(OUT))
    engine = window.translator.get()
    request = window._automatic_glossary_request_fn()
    scan_calls = []

    def scan_request(prompt, system):
        sequence = len(scan_calls)
        start = time.monotonic()
        response = request(prompt, system)
        (OUT / f"scan_response_{sequence:02d}.json").write_text(response or "", encoding="utf-8")
        payload = json.loads(prompt)
        record = {
            "sequence": sequence,
            "kind": "detect" if "original_samples" in payload else "extract",
            "seconds": round(time.monotonic() - start, 2),
            "source_lines": len(payload.get("original_lines", [])),
        }
        scan_calls.append(record)
        event("scan_response", **record)
        return response

    window._automatic_glossary_request_fn = lambda: scan_request
    requests = []
    real_transport = engine.api.translate_document_stream

    def transport(text, callback, context, **kwargs):
        with lock:
            sequence = len(requests)
            mode = window.translation_controller._current_mode
            record = {
                "sequence": sequence,
                "mode": mode,
                "input_chars": len(text),
                "system_chars": len(kwargs.get("system_prompt") or ""),
                "started": round(time.monotonic() - START, 2),
            }
            requests.append(record)
        event("translation_request", **record)
        result = real_transport(text, callback, context, **kwargs)
        record["finished"] = round(time.monotonic() - START, 2)
        record["response_chars"] = len(result or "")
        event("translation_response", **record)
        return result

    engine.api.translate_document_stream = transport
    flow = window._automatic_term_flow()
    window.term_consistency_btn.invoke()
    # Start immediately to exercise glossary-preparation/deferred-full-translation.
    window.translation_controller.start_translation()
    assert pump(
        1800, lambda: flow.phase in {"ready", "error", "stopped"} and flow.job is None
    ), "scan timeout"
    assert flow.phase == "ready", flow.message
    book = window._book_context.glossary_store().load()
    rules = [(r.source, r.target) for entity in book.entities for r in entity.rules]
    sources = window._document.source_lines()
    assert len(rules) == len(dict(rules))
    assert all(any(source in line for line in sources) for source, _ in rules)
    report.update(
        scan_calls=scan_calls,
        terms=len(rules),
        scan_fingerprints=dict(book.automatic_glossary_scans),
    )
    (OUT / "generated_glossary.json").write_text(
        json.dumps(book.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    persist()
    event("scan_complete", terms=len(rules), calls=len(scan_calls))
    assert pump(
        180,
        lambda: window.translation_controller.is_translating
        or any(r["mode"] == "full" for r in requests),
    ), "deferred full translation never started"
    assert pump(10800, settled), "full translation/automatic consistency timeout"
    assert window.save_and_flush(), "full book save failed"
    assert pump(180, lambda: not window._document.has_dirty_rows and settled())
    report["translated_rows"] = sum(bool(s.strip()) for s in window._document.target_lines())
    report["required_rows"] = sum(bool(s.strip()) for s in sources)
    dump_body("full_translation_rows.json")
    initial = audit("full_translation_audit.json")
    report["initial_audit"] = dict(initial.summary)
    persist()
    assert report["translated_rows"] == report["required_rows"], "missing translations remain"
    # Explicit full-book check exercises paid automatic repair for real violations.
    window._start_term_consistency_repair(auto=True, allow_auto_paid=True)
    assert pump(1800, settled), "full consistency repair timeout"
    assert window.save_and_flush()
    assert pump(180, lambda: not window._document.has_dirty_rows and settled())
    final = audit("final_audit.json")
    report["final_audit"] = dict(final.summary)
    report["fully_synced"] = final.is_fully_synced
    rows = dump_body("final_rows.json")
    report["body_sha256"] = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    report["requests"] = requests
    report["ui_phase"] = window._term_ui_state.phase
    report["ui_text"] = window._term_ui_state.text
    report["storage_error"] = getattr(window, "_term_storage_error", "")
    state = json.loads(window._book_context.state_path.read_text(encoding="utf-8"))
    report["pending_save_token"] = state.get("pending_save_token")
    report["mapping_dir"] = str(window.translation_controller.get_mapping_dir())
    assert not report["storage_error"] and not report["pending_save_token"]
    output_epub = OUT / "負けヒロインＳＳＳ_全量测试译文.epub"
    mapping_dir = report["mapping_dir"]
    targets = list(window._document.target_lines())
    job = ExportJob(
        output_path=output_epub,
        save_mapping=lambda: window.epub_processor.save_translations(mapping_dir, targets),
        export_to=lambda path: window.epub_processor.export_epub(mapping_dir, str(path)),
    )
    job.start()
    assert pump(180, lambda: not job.is_running)
    result = next(item for item in job.drain_events() if isinstance(item, ExportResult))
    assert result.succeeded, result.error_message
    with ZipFile(EPUB) as archive:
        original_images = {
            name: hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if name.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp"))
        }
    with ZipFile(output_epub) as archive:
        assert archive.testzip() is None
        exported_hashes = {
            hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if name.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".webp"))
        }
        report["original_images"] = len(original_images)
        report["images_preserved"] = all(
            value in exported_hashes for value in original_images.values()
        )
    report["exported_epub"] = str(output_epub)
    report["source_unchanged"] = hashlib.sha256(EPUB.read_bytes()).hexdigest() == before_hash
    assert report["source_unchanged"] and report["images_preserved"]
    report["ok"] = True
    event(
        "complete",
        translated=report["translated_rows"],
        terms=report["terms"],
        fully_synced=report["fully_synced"],
        output=str(OUT),
    )
except BaseException:
    report["traceback"] = traceback.format_exc()
    event("failure", traceback=report["traceback"])
    raise
finally:
    report["elapsed_seconds"] = round(time.monotonic() - START, 2)
    persist()
    shutil.copy2(OUT / "report.json", EVIDENCE / "run_report.json")
    if window is not None:
        window.close(decision="discard")
    if root is not None:
        root.destroy()
