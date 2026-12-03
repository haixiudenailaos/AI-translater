"""Reproducible synthetic glossary review timing; no API requests or Tk.

Run from the repository root:
    python -m tools.benchmark_glossary_quality --rules 1000 --chars 300000 --repeats 10
Use --dense-target-check to additionally apply every rule to every target line.
Use --compare-unprepared to measure repeated tokenization on the same data.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
from time import perf_counter

from src.application.glossary_matching import PreparedTargetText, match_target
from src.application.quality_review import inspect_quality
from src.domain.glossary import GlossaryRule
from src.domain.project import TranslationProject


def summarize(samples: list[float]) -> dict[str, object]:
    return {
        "samples_seconds": [round(value, 4) for value in samples],
        "median_seconds": round(statistics.median(samples), 4),
        "p95_seconds": round(sorted(samples)[math.ceil(0.95 * len(samples)) - 1], 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rules", type=int, default=1000)
    parser.add_argument("--chars", type=int, default=300000)
    parser.add_argument("--lines", type=int, default=400)
    parser.add_argument("--repeats", type=int, default=10)
    parser.add_argument("--language", choices=("ru", "fi"), default="ru")
    parser.add_argument("--dense-target-check", action="store_true")
    parser.add_argument("--compare-unprepared", action="store_true")
    parser.add_argument("--max-review-p95-seconds", type=float)
    parser.add_argument("--max-dense-p95-seconds", type=float)
    args = parser.parse_args()
    if min(args.rules, args.chars, args.lines, args.repeats) <= 0 or args.chars < args.lines:
        parser.error("positive counts required; chars must be at least lines")
    rules = [
        GlossaryRule(
            f"Hero{i:04d}",
            f"Иван{i:04d}" if args.language == "ru" else f"Helsinki{i:04d}",
            args.language,
        )
        for i in range(args.rules)
    ]
    seed = (
        "Неизвестный путник встретил Ивана и продолжил своё путешествие. "
        if args.language == "ru"
        else "Tuntematon matkailija asuu Helsingissä ja jatkaa matkaansa. "
    )
    targets: list[str] = []
    sources: list[str] = []
    for index in range(args.lines):
        length = args.chars // args.lines + (index < args.chars % args.lines)
        targets.append((seed * (length // len(seed) + 1))[:length])
        source = rules[index % args.rules].source + " entered the room and spoke. "
        sources.append((source * (length // len(source) + 1))[:length])
    project = TranslationProject("bench", "synthetic.txt", "synthetic", "txt", "", sources, targets)
    samples: dict[str, list[float]] = {"full_review": []}
    if args.dense_target_check or args.compare_unprepared:
        samples["dense_prepared"] = []
    if args.compare_unprepared:
        samples["dense_unprepared"] = []
    review_lines = 0
    for _ in range(args.repeats):
        start = perf_counter()
        report = inspect_quality(project, glossary_terms=rules, target_language=args.language)
        samples["full_review"].append(perf_counter() - start)
        review_lines = report.glossary_review_lines
        for name in ("dense_prepared", "dense_unprepared"):
            if name not in samples:
                continue
            start = perf_counter()
            for text in targets:
                prepared = PreparedTargetText(text) if name == "dense_prepared" else text
                for rule in rules:
                    match_target(prepared, rule.target, target_language=args.language)
            samples[name].append(perf_counter() - start)
    results = {name: summarize(values) for name, values in samples.items()}
    print(
        json.dumps(
            {
                "platform": platform.platform(),
                "processor": platform.processor(),
                "cpu_count": os.cpu_count(),
                "python": platform.python_version(),
                "language": args.language,
                "rules": len(rules),
                "source_chars": sum(map(len, sources)),
                "target_chars": sum(map(len, targets)),
                "lines": len(targets),
                "distinct_source_rules_used": min(args.rules, args.lines),
                "source_rule_hits_per_line": 1,
                "dense_comparisons_per_run": args.rules * args.lines
                if "dense_prepared" in samples
                else 0,
                "repeats": args.repeats,
                "glossary_review_lines": review_lines,
                "p95_method": "nearest rank; small samples are not production latency estimates",
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    for name, limit in (
        ("full_review", args.max_review_p95_seconds),
        ("dense_prepared", args.max_dense_p95_seconds),
    ):
        if limit is not None and name in samples:
            values = samples[name]
            if sorted(values)[math.ceil(0.95 * len(values)) - 1] > limit:
                raise SystemExit(f"{name} exceeded p95 budget {limit}s")


if __name__ == "__main__":
    main()
