"""Six sequential fresh processes: three samples each of 100 and 1000 rules."""

import argparse
import json
import statistics
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    script = Path(__file__).with_name("term_runtime_production_benchmark_2026_12_03.py")
    records = []
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as output:
        for rules in (100, 1000):
            for sample in range(1, 4):
                completed = subprocess.run(
                    [sys.executable, str(script), "--rules", str(rules)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                )
                if not completed.stdout:
                    raise RuntimeError(completed.stderr)
                record = json.loads(completed.stdout.splitlines()[-1])
                record["sample"] = sample
                records.append(record)
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
                output.flush()
                print(
                    json.dumps(
                        {
                            "rules": rules,
                            "sample": sample,
                            "initial_s": record["initial_s"],
                            "history_s": record["history_timings"]["total_s"],
                            "passed": record["performance_budget_pass"],
                        }
                    ),
                    flush=True,
                )
                if completed.returncode not in (0, 1):
                    raise RuntimeError(completed.stderr)
        summaries = []
        for rules in (100, 1000):
            samples = [record for record in records if record["rules"] == rules]
            summary = {
                "rules": rules,
                "initial_median_s": statistics.median(record["initial_s"] for record in samples),
                "history_median_s": statistics.median(
                    record["history_timings"]["total_s"] for record in samples
                ),
                "incremental_worst_p95_ms": max(
                    record["incremental_100_p95_ms"] for record in samples
                ),
                "peak_max_mib": max(record["peak_working_set_mib"] or 0 for record in samples),
            }
            summary["passed"] = (
                summary["initial_median_s"] <= 60
                and summary["history_median_s"] <= (10 if rules == 100 else 30)
                and summary["incremental_worst_p95_ms"] <= 200
                and summary["peak_max_mib"] <= 128
                and all(record["history_complete"] for record in samples)
            )
            summaries.append(summary)
        output.write(json.dumps({"summaries": summaries}, ensure_ascii=False) + "\n")
        print(json.dumps({"summaries": summaries}), flush=True)
    if not all(summary["passed"] for summary in summaries):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
