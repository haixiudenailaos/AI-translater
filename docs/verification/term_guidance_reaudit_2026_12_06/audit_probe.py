"""Offline review probes; temporary books only, no API calls or user data."""

from __future__ import annotations

import json
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_term_guidance_repairs_2026_12_06 import patch_window  # noqa: E402

from src.application.book_registry import BookRegistry  # noqa: E402
from src.application.book_save_coordinator import BookSaveCoordinator  # noqa: E402
from src.application.term_consistency import (  # noqa: E402
    PlanRow,
    apply_plan_patches,
    build_term_consistency_plan,
)
from src.application.term_history_plan import build_history_plan  # noqa: E402
from src.application.translation_document import RowSeed, TranslationDocument  # noqa: E402
from src.domain.glossary import GlossaryRule  # noqa: E402
from src.ui.main_window import MainWindow  # noqa: E402


@contextmanager
def temporary_book():
    with tempfile.TemporaryDirectory(prefix="term-reaudit-") as directory:
        context = BookRegistry(Path(directory) / "books").resolve_or_create(
            "clipboard", clipboard_source="Alice"
        )
        saver = BookSaveCoordinator(context)
        try:
            yield context, context.glossary_store(), saver
        finally:
            saver.close()


def ambiguous_owner():
    results = []
    for manual in (False, True):
        rows = (PlanRow(0, "r", "Alice and Bob", "Old met someone", manual, "en"),)
        rules = (GlossaryRule("Alice", "New", "en"), GlossaryRule("Bob", "Old", "en"))
        plan = build_term_consistency_plan(
            book_id="b",
            language="en",
            rows=rows,
            rules=rules,
            retired_targets={("Alice", "en"): ("Old",)},
            allow_manual_patches=manual,
        )
        doc = TranslationDocument()
        doc.replace(
            [rows[0].source],
            [rows[0].target],
            seeds=(RowSeed("r", language="en", manually_edited=manual),),
        )
        counts = apply_plan_patches(doc, plan.patches)
        results.append(
            {
                "manual": manual,
                "patches": len(plan.patches),
                "reviews": len(plan.review_items),
                "after": doc.row(0).target,
                "counts": counts,
            }
        )
        assert not plan.patches and plan.review_items
        assert not plan.retranslation_indices
        assert doc.row(0).target == "Old met someone"
    return results


def changed_global_during_slices():
    with temporary_book() as book:
        context, store, _saver = book
        win, _ = patch_window(book, 350)
        store.save(replace(store.load(), entities=()))
        current_rules = [GlossaryRule("Alice", "New", "en")]
        win._effective_glossary_rules = lambda language=None: tuple(current_rules)
        win.config_manager = SimpleNamespace(
            glossary_load_error="",
            get_app_config=lambda: {"target_language": "en"},
            get_glossary=lambda: {
                "terms": [
                    {"source": r.source, "target": r.target, "target_language": "en"}
                    for r in current_rules
                ]
            },
        )
        win._start_term_consistency_repair = Mock()
        plan = build_term_consistency_plan(
            book_id=context.book_id,
            language="en",
            rows=tuple(PlanRow(i, f"r{i}", "Alice", "Old", False, "en") for i in range(350)),
            rules=current_rules,
            retired_targets={("Alice", "en"): ("Old",)},
        )
        win._start_term_patch_job(store.load(), plan)
        win.root.pump_until(lambda: win._document.row(0).target == "New")
        before = win._document.target_lines().count("New")
        current_rules[:] = [GlossaryRule("Alice", "Newest", "en")]
        # Exercise the actual notification and durable global-observer path.
        win._on_book_rules_changed()
        observed_digest = store.load().consistency.last_observed_global_digest
        win.root.pump_until(lambda: not win._term_patch_active)
        after = win._document.target_lines().count("New")
        assert 0 < before <= 100 and after == before and observed_digest
        return {
            "written_before_global_change": before,
            "obsolete_writes_after_global_change": after - before,
            "current_effective_target": current_rules[0].target,
            "global_change_durably_observed": bool(observed_digest),
        }


def repeated_complete_check():
    with temporary_book() as book:
        context, store, _saver = book
        win, _plan = patch_window(book, 1000)
        for index in range(win._document.row_count):
            win._document.apply_term_target(index, "New")
        win._document.clear_dirty()
        win._last_term_save = (context.book_id, win._document, win._document.version)
        win._autosave = SimpleNamespace(state="CLEAN")
        win._record_term_check = MainWindow._record_term_check.__get__(win)
        win.config_manager = SimpleNamespace(
            glossary_load_error="", get_app_config=lambda: {"target_language": "en"}
        )
        counters = []
        classification = build_term_consistency_plan

        def classify(**kwargs):
            counters.append(len(kwargs["rows"]))
            return classification(**kwargs)

        with (
            patch("src.ui.main_window.messagebox.showinfo"),
            patch("src.application.term_history_plan.build_term_consistency_plan", classify),
            patch(
                "src.application.term_history_plan.build_history_plan", wraps=build_history_plan
            ) as planner,
        ):
            for _ in range(2):
                win._start_term_consistency_repair()
                win.root.pump_until(lambda: not win._term_plan_busy)
                assert store.load().consistency.last_checked_signature
                assert not store.load().consistency.requires_full_check
                assert not store.load().consistency.pending_sync_changes
        assert planner.call_count == 1 and counters == [1000]
        return {"planner_calls": planner.call_count, "classified_rows_each_time": counters}


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "ambiguous_fragment_owner": ambiguous_owner(),
                "stale_global_patch": changed_global_during_slices(),
                "repeated_completed_check": repeated_complete_check(),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
