"""Probe: does a legacy-menu paid recheck escalate to an unconfirmed enhanced paid repair?

Run from repo root:  .venv/Scripts/python.exe docs/verification/term_code_review_round4_2026_12_08/legacy_followup/probe_legacy_followup.py
No API request is sent; the controller is a recording stub.
"""

import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

import src.ui.main_window as mw  # noqa: E402
from src.application.book_registry import BookRegistry  # noqa: E402
from src.application.book_save_coordinator import BookSaveCoordinator  # noqa: E402
from src.application.book_state_mutation import BookStateMutation  # noqa: E402
from src.application.feature_availability import FeatureAvailability, FeatureLevel  # noqa: E402
from src.application.translation_document import RowSeed, TranslationDocument  # noqa: E402
from src.domain.book_glossary import BookAliasRule, BookEntity  # noqa: E402
from src.domain.glossary import GlossaryRule  # noqa: E402
from src.ui.main_window import MainWindow  # noqa: E402
from tests.test_term_guidance_repairs_2026_12_06 import PumpRoot  # noqa: E402


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="legacy_followup_"))
    context = BookRegistry(tmp / "books").resolve_or_create(
        "clipboard", clipboard_source="Alice Bob"
    )
    store = context.glossary_store()
    saver = BookSaveCoordinator(context)
    BookStateMutation(store, saver.runtime).commit(
        lambda book: replace(
            book,
            entities=(BookEntity("alice", rules=(BookAliasRule("Alice", "New", "en"),)),),
            consistency=replace(book.consistency, enabled=True),
        )
    )

    window = MainWindow.__new__(MainWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window._document = TranslationDocument()
    # Book rule Alice -> New is violated by "Old"; global rule Bob -> NewBob is satisfied.
    window._document.replace(["Alice Bob"], ["Old NewBob"], seeds=(RowSeed("r", language="en"),))
    window._book_context = context
    window._book_save_coordinator = saver
    window._book_glossary_store_for_state = lambda: store
    window._effective_glossary_rules = lambda language=None: (
        *store.load().confirmed_rules(),
        GlossaryRule("Bob", "NewBob", "en"),
    )
    window.config_manager = SimpleNamespace(
        glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
    )
    window._autosave = SimpleNamespace(state="CLEAN")
    window.translation_controller = SimpleNamespace(
        is_translating=False,
        retranslate_indices=Mock(return_value=True),
    )
    window._term_sync_paused = False
    window._term_consistency_coordinator = Mock()
    window._set_term_ui_state = Mock()
    window.update_status = Mock()
    window._set_term_pause_reason = Mock()
    window.root = PumpRoot(window._document)

    rows = window._document.metadata_snapshot(None)
    targets = tuple(window._document.target_lines())
    saver.prepare_snapshot("saved", target_lines=targets, row_payload=rows)
    saver.commit(
        save_token="saved",
        generation=window._document.version,
        target_lines=targets,
        row_payload=rows,
    )
    window._document.clear_dirty()
    window._last_term_save = (context.book_id, window._document, window._document.version)

    asked = []
    mw.messagebox.askyesno = lambda *a, **k: asked.append(a[0]) or True
    mw.messagebox.showinfo = Mock()
    mw.messagebox.showwarning = Mock()

    started = Mock(wraps=window._start_term_consistency_repair)
    window._start_term_consistency_repair = started

    window.run_book_term_recheck()
    window.root.pump_until(lambda: not window._term_plan_busy)

    plan = window._last_term_plan
    print("legacy plan retranslation_indices:", plan.retranslation_indices)
    print("confirmation dialogs shown:", asked)
    print("controller.retranslate_indices calls:", window.translation_controller.retranslate_indices.call_args_list)
    run_id = next(iter(window._term_controller_runs.values()), "") if getattr(window, "_term_controller_runs", {}) else ""
    print("open run registered:", run_id, "in book json:", run_id in store.load().consistency.open_runs)

    # Simulate the real completion contract: rows committed, run finished, same-generation save clean.
    window._term_committed_rows = {run_id: (window._document.version, True)}
    window._term_finished_runs = {run_id: True}
    window._last_term_save = (context.book_id, window._document, window._document.version)
    started.reset_mock()
    window._watch_term_open_run(run_id)
    print("follow-up repair calls after legacy run completed:", started.call_args_list)
    print("status messages:", [c.args[0] for c in window.update_status.call_args_list if c.args])
    saver.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
