"""Compare eight-book retention with capacity-bounded glossary caches.

Run from the repository root: python -m tools.benchmark_glossary_cache_memory
tracemalloc reports Python allocations, not whole-process RSS. This deliberately
excludes active runtime aligners, cold-start parsing and OS/filesystem buffers.
"""

from __future__ import annotations

import argparse
import gc
import json
import platform
import sys
import tracemalloc
from pathlib import Path

from src.application import candidate_store, glossary_activity


def measure(
    kind: str, bounded: bool, books: int, rows: int, target_chars: int
) -> dict[str, object]:
    candidate_store._occurrence_cache.clear()
    glossary_activity._evidence_cache.clear()
    gc.collect()
    tracemalloc.start()
    retained: dict[str, object] = {}
    for book in range(books):
        key = f"memory-book-{book}"
        if kind == "occurrences":
            names = tuple(f"candidate-{book}-{i}" for i in range(1000))
            keys = {(names[i % 1000], i, "translated") for i in range(rows)}
            if bounded:
                candidate_store._cache_occurrences(Path(key), keys)
            else:
                retained[key] = keys
            del keys, names
        else:
            targets = {"zh": {i: f"{book}:{i}:" + "译" * target_chars for i in range(rows)}}
            if bounded:
                size = sys.getsizeof(targets) + sum(
                    sys.getsizeof(language)
                    + sys.getsizeof(lines)
                    + sum(sys.getsizeof(i) + sys.getsizeof(text) for i, text in lines.items())
                    for language, lines in targets.items()
                )
                entry = glossary_activity._EvidenceCacheEntry("fp", None, None, targets, 0, size)
                glossary_activity._cache_evidence(key, entry)
                del entry
            else:
                retained[key] = targets
            del targets
    gc.collect()
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    if bounded and kind == "occurrences":
        count = len(candidate_store._occurrence_cache)
        items = sum(len(row.keys) for row in candidate_store._occurrence_cache.values())
        accounted = sum(row.size_bytes for row in candidate_store._occurrence_cache.values())
    elif bounded:
        count = len(glossary_activity._evidence_cache)
        items = sum(
            len(lines)
            for row in glossary_activity._evidence_cache.values()
            for lines in row.targets.values()
        )
        accounted = sum(row.size_bytes for row in glossary_activity._evidence_cache.values())
    else:
        count, items, accounted = books, books * rows, None
    result: dict[str, object] = {
        "cache": kind,
        "mode": "capacity_bounded" if bounded else "eight_books_only",
        "retained_books": count,
        "retained_rows": items,
        "current_mib": round(current / 1024**2, 3),
        "peak_mib": round(peak / 1024**2, 3),
        "accounted_bytes": accounted,
    }
    candidate_store._occurrence_cache.clear()
    glossary_activity._evidence_cache.clear()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--books", type=int, default=8)
    parser.add_argument("--rows", type=int, default=50_000)
    parser.add_argument("--target-chars", type=int, default=256)
    args = parser.parse_args()
    if min(args.books, args.rows, args.target_chars) < 1:
        parser.error("books, rows and target-chars must be positive")
    results = [
        measure(kind, bounded, args.books, args.rows, args.target_chars)
        for kind in ("occurrences", "evidence")
        for bounded in (False, True)
    ]
    print(
        json.dumps(
            {
                "platform": platform.platform(),
                "python": platform.python_version(),
                "books": args.books,
                "rows_per_book": args.rows,
                "target_chars_per_row": args.target_chars,
                "measurement": "tracemalloc; synthetic allocations, not RSS or total runtime memory",
                "limits": {
                    "occurrence_keys": candidate_store._OCCURRENCE_CACHE_MAX_KEYS,
                    "occurrence_bytes": candidate_store._OCCURRENCE_CACHE_MAX_BYTES,
                    "evidence_rows": glossary_activity._EVIDENCE_CACHE_MAX_ROWS,
                    "evidence_bytes": glossary_activity._EVIDENCE_CACHE_MAX_BYTES,
                },
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
