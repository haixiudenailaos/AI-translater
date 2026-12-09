"""Measure committed 100k annotation reads without opening a Tk window.

Run from the repository root:
    python docs/benchmarks/term_reopen_resume_2026_12_05.py
"""

import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.application.term_sync_history import MetadataRowChange, TermSyncHistory
from src.application.translation_document import TranslationDocument
from src.application.translation_language_annotation import recover_language_annotations
from src.infrastructure.book_runtime_store import BookRuntimeStore


def measure(callback):
    started = time.perf_counter()
    result = callback()
    return result, round((time.perf_counter() - started) * 1000, 3)


def main():
    with tempfile.TemporaryDirectory(prefix="term-reopen-benchmark-") as temporary:
        directory = Path(temporary)
        document = TranslationDocument()
        document.replace(["Alice"] * 100000, ["New"] * 100000)
        rows = tuple(
            MetadataRowChange(document.row(index).row_id, index, after_language="en")
            for index in range(document.row_count)
        )
        history = TermSyncHistory(directory / "history")
        _, record_ms = measure(
            lambda: history.record_annotation(
                language="en", source="user_annotation", rows=rows, operation_id="large"
            )
        )
        with BookRuntimeStore(directory / "runtime.sqlite3") as runtime:
            with patch.object(
                TermSyncHistory,
                "_expand_entry",
                side_effect=AssertionError("unexpected block expansion"),
            ) as expand:
                recovered, reopen_ms = measure(
                    lambda: recover_language_annotations(
                        document, TermSyncHistory(history.directory), runtime
                    )
                )
                headers, list_ms = measure(
                    lambda: TermSyncHistory(history.directory).metadata_headers(limit=20)
                )
                heads, heads_ms = measure(
                    lambda: TermSyncHistory(history.directory)._annotation_heads()
                )
                expansions = expand.call_count
        history.record_annotation(
            language="en",
            source="user_annotation",
            rows=(MetadataRowChange("latest", 100000),),
            operation_id="latest",
        )
        latest, undo_ms = measure(
            lambda: TermSyncHistory(history.directory).latest_undoable_annotation()
        )
        print(
            json.dumps(
                {
                    "rows": len(rows),
                    "record_annotation_ms": record_ms,
                    "reopen_recovery_ms": reopen_ms,
                    "history_headers_ms": list_ms,
                    "annotation_heads_ms": heads_ms,
                    "latest_small_undo_after_large_ms": undo_ms,
                    "blocks_expanded_for_reopen_list_heads": expansions,
                    "recovered": recovered,
                    "listed_rows": headers[0]["rows_count"],
                    "undo_heads": len(heads),
                    "selected_operation": latest.operation_id,
                    "reopen_200ms_gate": reopen_ms <= 200,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
