"""Native Tk response probe for annotation; autosave scheduling is recorded, not mocked as saved."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.application.book_registry import BookRegistry  # noqa: E402
from src.application.book_save_coordinator import BookSaveCoordinator  # noqa: E402
from src.application.feature_availability import FeatureAvailability, FeatureLevel  # noqa: E402
from src.application.term_sync_history import TermSyncHistory  # noqa: E402
from src.application.translation_document import TranslationDocument  # noqa: E402
from src.ui.main_window import MainWindow  # noqa: E402


def run(rows: int, cancel_after: int) -> dict:
    root = tk.Tk()
    root.withdraw()
    callbacks = []
    heartbeats = []
    scheduled_saves = 0
    after = root.after

    def measured_after(delay, callback):
        def wrapped():
            started = time.perf_counter()
            try:
                callback()
            finally:
                callbacks.append((callback.__name__, time.perf_counter() - started))

        return after(delay, wrapped)

    root.after = measured_after
    with tempfile.TemporaryDirectory(prefix="term-contract-gui-") as temporary:
        context = BookRegistry(Path(temporary) / "books").resolve_or_create(
            "clipboard", clipboard_source="Source"
        )
        saver = BookSaveCoordinator(context)
        ui = MainWindow.__new__(MainWindow)
        ui.root = root
        ui.feature_availability = FeatureAvailability(FeatureLevel.FULL)
        ui._document = TranslationDocument()
        ui._document.replace(["Source"] * rows, ["Target"] * rows)
        version = ui._document.version
        ui._current_book_context = lambda: context
        ui._book_glossary_store_for_state = context.glossary_store
        ui._book_save_coordinator = saver
        ui._metadata_action_context = lambda: ("probe",)
        ui._acquire_book_write_lease = lambda _operation: True
        ui._release_book_write_if_idle = lambda: True
        ui.translation_controller = SimpleNamespace(is_translating=False)
        ui._set_term_ui_state = lambda *_: None
        ui.update_status = lambda *_: None

        def schedule_save(_delay=0):
            nonlocal scheduled_saves
            scheduled_saves += 1

        ui._schedule_save_to_target = schedule_save
        cancel_requested_at = None

        def heartbeat():
            nonlocal cancel_requested_at
            heartbeats.append(time.perf_counter())
            if (
                cancel_after
                and ui._document.version - version >= cancel_after
                and cancel_requested_at is None
            ):
                cancel_requested_at = time.perf_counter()
                ui._metadata_annotation_cancel.set()
            if getattr(ui, "_metadata_annotation_active", False):
                root.after(5, heartbeat)

        started = time.perf_counter()
        ui._start_metadata_annotation_job(("probe",), list(range(rows)), "en", False)
        root.after(5, heartbeat)
        deadline = time.monotonic() + 90
        while getattr(ui, "_metadata_annotation_active", False):
            if time.monotonic() > deadline:
                raise TimeoutError("annotation probe timed out")
            root.update()
            time.sleep(0.001)
        finished = time.perf_counter()
        written = sum(ui._document.row(i).target_language == "en" for i in range(rows))
        receipt = TermSyncHistory(context.history_dir).latest_undoable_annotation()
        if receipt is None or len(receipt.rows) != written:
            raise AssertionError("journal must describe the actual applied subset")
        if cancel_after:
            assert 0 < written < rows
        else:
            assert written == rows
        result = {
            "rows": rows,
            "cancel_after": cancel_after,
            "written": written,
            "elapsed_s": round(finished - started, 3),
            "callback_max_ms": round(max((item[1] for item in callbacks), default=0) * 1000, 3),
            "slowest_callbacks": [
                (name, round(duration * 1000, 3))
                for name, duration in sorted(callbacks, key=lambda item: item[1], reverse=True)[:8]
            ],
            "heartbeat_max_gap_ms": round(
                max((b - a for a, b in zip(heartbeats, heartbeats[1:], strict=False)), default=0)
                * 1000,
                3,
            ),
            "cancel_to_stopped_ms": round((finished - cancel_requested_at) * 1000, 3)
            if cancel_requested_at
            else None,
            "save_requests": scheduled_saves,
            "journal_rows": len(receipt.rows),
            "scope": "real Tk freeze/apply, real history; output/autosave IO tested separately",
        }
        saver.close()
    root.destroy()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--cancel-after", type=int, default=0)
    args = parser.parse_args()
    print(json.dumps(run(args.rows, args.cancel_after), ensure_ascii=False))


if __name__ == "__main__":
    main()
