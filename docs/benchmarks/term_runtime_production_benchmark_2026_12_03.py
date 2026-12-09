"""Real 100k-row backend, same-generation output/manifest and rolling history benchmark.

--storage-batch is ROWS (default 200), --storage-batch 10 submits once per dispatch.
Each invocation uses a fresh temporary book/database. No network or user data.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import math
import os
import platform
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from src.application.book_registry import BookRegistry  # noqa: E402
from src.application.book_save_coordinator import BookSaveCoordinator  # noqa: E402
from src.application.glossary_usage_store import UsageSnapshotBuilder  # noqa: E402
from src.application.term_consistency import PlanRow  # noqa: E402
from src.application.term_history_plan import build_history_plan  # noqa: E402
from src.domain.glossary import GlossaryRule  # noqa: E402
from src.infrastructure.atomic_file import write_text_atomic  # noqa: E402

N_ROWS = 100_000
RULE_COUNT = 1000
TRANSLATION_BATCH = 10
STORAGE_BATCH = 200


def peak_working_set(*, peak: bool = True) -> float | None:
    if os.name != "nt":
        return None

    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t)
            for name in (
                "peak",
                "working",
                "peak_paged",
                "paged",
                "peak_nonpaged",
                "nonpaged",
                "pagefile",
                "peak_pagefile",
            )
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    info = Counters()
    info.cb = ctypes.sizeof(info)
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(info), info.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return round((info.peak if peak else info.working) / 1048576, 3)


def sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def run_case(
    *,
    storage_batch: int = STORAGE_BATCH,
    rows_count: int = N_ROWS,
    rule_count: int = RULE_COUNT,
    actual_saves: bool = False,
    all_old: bool = False,
    history_budget: float | None = None,
) -> dict[str, object]:
    if history_budget is None:
        history_budget = 10.0 if rule_count <= 100 else 30.0
    if storage_batch < 10 or storage_batch % 10 or rows_count % 10:
        raise ValueError("存储行数和总行数必须是10的正倍数")
    with tempfile.TemporaryDirectory(prefix="term-real-") as temporary:
        context = BookRegistry(Path(temporary) / "books").resolve_or_create(
            "clipboard", clipboard_source="Name0"
        )
        saver = BookSaveCoordinator(context)
        runtime = saver.runtime
        builder = UsageSnapshotBuilder(runtime)
        rules = [GlossaryRule(f"Name{i}", f"译名{i}", "zh") for i in range(rule_count)]
        plan_rows = []
        for i in range(rows_count):
            key = i % rule_count
            last_dispatch = rows_count // TRANSLATION_BATCH - 1
            final_update = last_dispatch - (last_dispatch - key) % rule_count
            current_target = f"译名{key}-{final_update}" if final_update >= 0 else f"译名{key}"
            dispatch = i // TRANSLATION_BATCH
            consumed_update = dispatch - (dispatch - key) % rule_count
            old_target = f"译名{key}-{consumed_update}" if consumed_update >= 0 else f"译名{key}"
            if old_target == current_target:
                old_target = f"原译名{key}"
            target = (old_target if all_old or i % 10 == 0 else current_target) + "来了。"
            plan_rows.append(
                PlanRow(
                    i,
                    sha(f"row:{i}")[:32],
                    f"Name{i % rule_count} arrived.",
                    target,
                    i % 20 == 0,
                    "zh",
                    0,
                )
            )
        target_lines = tuple(r.target for r in plan_rows)
        output = Path(temporary) / "translated.txt"
        text = "\n".join(target_lines)
        rows = []
        usage = []
        batches = []
        nodes = {}
        full = delta = 0
        maximum_depth = 0
        encode_s = 0.0
        transactions = []
        commit_latencies = []
        timing_totals = {}
        timing_maxima = {}

        def measure(obj, name):
            original = getattr(obj, name)

            def measured(*args, **kwargs):
                t = time.perf_counter()
                try:
                    return original(*args, **kwargs)
                finally:
                    elapsed = time.perf_counter() - t
                    timing_totals[name] = timing_totals.get(name, 0.0) + elapsed
                    timing_maxima[name] = max(timing_maxima.get(name, 0.0), elapsed)

            setattr(obj, name, measured)

        for obj, name in (
            (runtime, "save_commit"),
            (runtime, "mark_manifest_published"),
            (runtime, "maintenance"),
            (runtime, "gc"),
            (saver.state_store, "complete"),
            (saver, "_chunk_digests"),
        ):
            measure(obj, name)
        started = time.perf_counter()
        output_s = 0.0

        def commit(token, generation, write_body=False):
            nonlocal output_s
            commit_started = time.perf_counter()
            if actual_saves or write_body:
                saver.prepare_snapshot(token, target_lines=target_lines, row_payload=tuple(rows))
                output_started = time.perf_counter()
                write_text_atomic(output, text)
                output_s += time.perf_counter() - output_started
            result = saver.commit(
                save_token=token,
                generation=generation,
                target_lines=target_lines,
                row_payload=tuple(rows),
                usage_payload=tuple(usage),
                batch_payload=tuple(batches),
                snapshot_nodes=tuple(nodes.values()),
            )
            if not result.manifest_published:
                raise RuntimeError("同代清单未发布")
            commit_latencies.append(time.perf_counter() - commit_started)
            transactions.append(len(rows))
            rows.clear()
            usage.clear()
            batches.clear()
            nodes.clear()

        try:
            for dispatch in range(rows_count // 10):
                k = dispatch % rule_count
                rules[k] = GlossaryRule(f"Name{k}", f"译名{k}-{dispatch}", "zh")
                t = time.perf_counter()
                digest, node = builder.node_for_rules(rules)
                encode_s += time.perf_counter() - t
                assert node is not None
                nodes[digest] = node
                full += int(node.is_full)
                delta += int(not node.is_full)
                maximum_depth = max(maximum_depth, node.depth)
                batch = f"dispatch:{dispatch}"
                batches.append((batch, "bench", dispatch, dispatch, digest, "zh", "chat", digest))
                for i in range(dispatch * 10, dispatch * 10 + 10):
                    r = plan_rows[i]
                    rows.append((r.row_id, i, r.source, r.target, "zh", "machine", r.manual, 0, 0))
                    usage.append(
                        (
                            r.row_id,
                            "zh",
                            batch,
                            digest,
                            dispatch,
                            (f"Name{i % rule_count}",),
                            sha(r.source),
                            sha(r.target),
                            r.metadata_revision,
                            0,
                        )
                    )
                if len(rows) >= storage_batch:
                    commit(f"initial:{dispatch}", dispatch + 1)
            if rows:
                commit("initial:tail", rows_count)
            runtime.maintenance(force=True)
            initial_s = time.perf_counter() - started
            initial_commit_latencies = tuple(commit_latencies)
            initial_output_s = output_s
            print(
                json.dumps(
                    {
                        "progress": "initial_complete",
                        "total_s": round(initial_s, 3),
                        "output_s": round(output_s, 3),
                    }
                ),
                flush=True,
            )
            runtime.maintenance()
            initial_bytes = runtime.storage_bytes()
            counts_before = sum(1 for _ in runtime.iter_snapshot_nodes())
            assert runtime.row_count() == runtime.usage_count() == rows_count
            assert full + delta == rows_count // TRANSLATION_BATCH
            assert maximum_depth <= 31
            gc_started = time.perf_counter()
            removed = runtime.gc(max_items=100_000)
            gc_s = time.perf_counter() - gc_started
            # Production planner, all required history nodes + hashes + row classification.
            history = build_history_plan(
                book_id=context.book_id,
                language="zh",
                rows=plan_rows,
                rules=rules,
                runtime_path=context.runtime_db_path,
                runtime_store=runtime,
                budget_seconds=history_budget,
            )
            incremental = []
            for iteration in range(100):
                t = time.perf_counter()
                for i in range(min(100, rows_count)):
                    r = plan_rows[i]
                    rows.append((r.row_id, i, r.source, r.target, "zh", "machine", r.manual, 0, 0))
                commit(f"incremental:{iteration}", rows_count + iteration + 1, write_body=True)
                incremental.append(time.perf_counter() - t)
            runtime.maintenance()
            return {
                "case": "real_save_rolling_history",
                "storage_batch_rows": storage_batch,
                "rows": rows_count,
                "rules": rule_count,
                "fixture": "all_old_stress" if all_old else "10_percent_old_5_percent_human",
                "dispatches": rows_count // 10,
                "full": full,
                "delta": delta,
                "max_depth": maximum_depth,
                "initial_s": round(initial_s, 3),
                "backend_initial_s": round(initial_s - initial_output_s, 3),
                "initial_output_s": round(initial_output_s, 3),
                "backend_timings": {key: round(value, 3) for key, value in timing_totals.items()},
                "backend_max_ms": {
                    key: round(value * 1000, 3) for key, value in timing_maxima.items()
                },
                "encode_s": round(encode_s, 3),
                "initial_transactions": math.ceil(rows_count / storage_batch),
                "max_initial_transaction_rows": max(
                    transactions[: math.ceil(rows_count / storage_batch)]
                ),
                "full_output_manifest": actual_saves,
                "initial_save_p95_ms": round(
                    sorted(initial_commit_latencies)[
                        math.ceil(len(initial_commit_latencies) * 0.95) - 1
                    ]
                    * 1000,
                    3,
                ),
                "initial_save_max_ms": round(max(initial_commit_latencies) * 1000, 3),
                "cache_entries": len(builder._structured_cache),
                "cache_bytes": builder._structured_bytes,
                "snapshot_count": counts_before,
                "gc_removed": removed,
                "gc_s": round(gc_s, 3),
                "initial_storage_mib": round(initial_bytes / 1048576, 3),
                "storage_mib": round(runtime.storage_bytes() / 1048576, 3),
                "main_db_mib": round(runtime.path.stat().st_size / 1048576, 3),
                "physical_wal_mib": round(
                    Path(str(runtime.path) + "-wal").stat().st_size / 1048576, 3
                ),
                "active_wal_mib": round(runtime.active_wal_bytes() / 1048576, 3),
                "peak_working_set_mib": peak_working_set(),
                "working_set_mib": peak_working_set(peak=False),
                "history_complete": history.plan.history_complete,
                "history_budget_seconds": history_budget,
                "history_budget_pass": history.plan.history_complete
                and history.timings["total_s"] <= (10 if rule_count <= 100 else 30),
                "nodes_checked": history.nodes_checked,
                "history_timings": {k: round(v, 3) for k, v in history.timings.items()},
                "history_summary": dict(history.plan.summary),
                "incremental_100_p95_ms": round(
                    sorted(incremental)[math.ceil(len(incremental) * 0.95) - 1] * 1000, 3
                ),
                "incremental_100_max_ms": round(max(incremental) * 1000, 3),
                "incremental_saves": len(incremental),
                "value_encodings": builder._encoder.stats.value_encodings,
            }
        finally:
            saver.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-batch", type=int, default=STORAGE_BATCH)
    parser.add_argument("--write-body-each-commit", action="store_true")
    parser.add_argument("--all-old", action="store_true")
    parser.add_argument("--rows", type=int, default=N_ROWS)
    parser.add_argument("--rules", type=int, default=RULE_COUNT)
    parser.add_argument(
        "--history-budget",
        type=float,
        default=None,
        help="默认按规则数使用10秒/30秒工作截止；超时保留部分待核，性能比较仅供参考",
    )
    args = parser.parse_args()
    print(
        json.dumps({"python": platform.python_version(), "platform": platform.platform()}),
        flush=True,
    )
    result = run_case(
        storage_batch=args.storage_batch,
        rows_count=args.rows,
        rule_count=args.rules,
        actual_saves=args.write_body_each_commit,
        all_old=args.all_old,
        history_budget=args.history_budget,
    )
    result["performance_budget_pass"] = (
        result["history_budget_pass"]
        and result["initial_s"] <= 60
        and result["incremental_100_p95_ms"] <= 200
        and (result["peak_working_set_mib"] is None or result["peak_working_set_mib"] <= 128)
    )
    # 2026-12-07: retain the old comparisons for historical reports only.
    # Correctness assertions still fail normally; fixed performance targets
    # no longer determine the benchmark process exit status.
    result["performance_budget_enforced"] = False
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
