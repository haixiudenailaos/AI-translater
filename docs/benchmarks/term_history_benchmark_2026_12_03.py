"""Independent full-history experiment; imports the repository's actual matcher."""

import hashlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
import zlib
from pathlib import Path

from term_storage_delta_benchmark_2026_12_03 import canonical, run_case

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from src.application.glossary_matching import (  # noqa: E402
    GlossaryMatcher,
    PreparedTargetText,
    match_target,
)


class CanonicalFragments:
    """Same canonical JSON/SHA identity; reuse unchanged encoded rule values."""

    def __init__(self):
        self.fragments = {}
        self.keys = ()
        self.encoded_rules = 0
        self.full_checks = 0

    def reset(self, rules):
        self.keys = tuple(sorted(rules))
        self.fragments = {key: canonical(key) + b":" + canonical(rules[key]) for key in self.keys}
        self.encoded_rules += len(rules)

    def patch(self, rules, upsert, deleted=()):
        structure_changed = False
        for key in deleted:
            self.fragments.pop(key, None)
            structure_changed = True
        for key in upsert:
            structure_changed |= key not in self.fragments
            self.fragments[key] = canonical(key) + b":" + canonical(rules[key])
            self.encoded_rules += 1
        if structure_changed:
            self.keys = tuple(sorted(self.fragments))

    def raw(self):
        return b"{" + b",".join(self.fragments[key] for key in self.keys) + b"}"

    def __call__(self, rules, key):
        if not self.fragments:
            self.reset(rules)
        else:
            self.patch(rules, (key,))
        raw = self.raw()
        # Sample full re-encoding as an oracle; cost is included in initial-build timing.
        if self.full_checks % 97 == 0:
            assert raw == canonical(rules)
        self.full_checks += 1
        return raw


def full_history_check(path, current_rules):
    started = time.perf_counter()
    db = sqlite3.connect(path)
    db.execute("PRAGMA cache_size=-4096")
    db.execute("PRAGMA mmap_size=0")
    db.execute("PRAGMA query_only=ON")
    matcher = GlossaryMatcher(current_rules)
    current_encoded = {key: canonical(value) for key, value in current_rules.items()}
    historical = {}
    historical_encoded = {}
    fragments = CanonicalFragments()
    previous = None
    full_count = delta_count = checked_batches = checked_rows = violations = stale_rows = 0
    manually_blocked = 0
    history_s = row_s = 0.0
    # Order is synthetic dispatch ordinal, never lexical batch_id or document row order.
    cursor = db.execute("""SELECT b.batch_id,s.digest,s.kind,s.depth,s.base_digest,s.payload
        FROM batches b JOIN rule_snapshots s ON s.digest=b.digest
        ORDER BY CAST(substr(b.batch_id,6) AS INTEGER)""")
    while True:
        tick = time.perf_counter()
        record = cursor.fetchone()
        if record is None:
            history_s += time.perf_counter() - tick
            break
        batch_id, digest, kind, depth, base, payload = record
        value = json.loads(zlib.decompress(payload))
        if kind == "full":
            assert depth == 0 and base is None
            historical = value
            fragments.reset(historical)
            historical_encoded = {key: canonical(rule) for key, rule in historical.items()}
            full_count += 1
        else:
            assert base == previous and 1 <= depth <= 31
            for key in value["delete"]:
                historical.pop(key, None)
                historical_encoded.pop(key, None)
            historical.update(value["upsert"])
            fragments.patch(historical, value["upsert"], value["delete"])
            for key, rule in value["upsert"].items():
                historical_encoded[key] = canonical(rule)
            delta_count += 1
        # All 10,000 nodes verified, not a 104-node sample or an unchecked rolling state.
        assert hashlib.sha256(fragments.raw()).digest() == digest
        previous = digest
        checked_batches += 1
        history_s += time.perf_counter() - tick
        tick = time.perf_counter()
        rows = db.execute(
            """SELECT r.idx,r.source_sha,r.target_sha,r.language,r.manual,u.hits_json
            FROM row_usage u JOIN rows r ON r.row_id=u.row_id WHERE u.batch_id=?""",
            (batch_id,),
        )
        for index, source_sha, target_sha, language, manual, hits_json in rows:
            source = f"Name{index % 1000} chapter {index}"
            target = f"译名{index % 1000} 第{index}章 修订1"
            assert hashlib.sha256(source.encode()).digest() == source_sha
            assert hashlib.sha256(target.encode()).digest() == target_sha
            assert language == "zh"
            old_hits = set(json.loads(hits_json))
            current_hits = set(matcher.find(source))
            assert old_hits == current_hits == {f"Name{index % 1000}"}
            relevant = old_hits | current_hits
            stale_rows += any(
                historical_encoded.get(key) != current_encoded.get(key) for key in relevant
            )
            prepared = PreparedTargetText(target)
            invalid = False
            for key in current_hits:
                rule = current_rules[key]
                match = match_target(
                    prepared,
                    rule["target"],
                    target_language=language,
                    mode=rule["target_match_mode"],
                    variants=rule["target_variants"],
                )
                invalid |= not match.confirmed
            violations += invalid
            manually_blocked += invalid and bool(manual)
            checked_rows += 1
        row_s += time.perf_counter() - tick
    db.close()
    total_s = time.perf_counter() - started
    assert (checked_batches, checked_rows, full_count, delta_count) == (10_000, 100_000, 313, 9687)
    assert (stale_rows, violations, manually_blocked) == (9900, 10_000, 5000)
    return dict(
        history_nodes=checked_batches,
        history_rows=checked_rows,
        history_full_decodes=full_count,
        history_delta_applies=delta_count,
        history_reconstruction_s=round(history_s, 3),
        history_row_io_match_s=round(row_s, 3),
        history_total_s=round(total_s, 3),
        history_stale_rows=stale_rows,
        history_violations=violations,
        history_manual_blocked=manually_blocked,
    )


def experiment(storage_batch):
    fragments = CanonicalFragments()
    result = run_case(
        "1000_changing",
        encoder=fragments,
        history_check=full_history_check,
        storage_batch=storage_batch,
    )
    result.update(
        encoder="canonical-fragments-v1",
        encoded_rule_entries=fragments.encoded_rules,
        canonical_oracle_checks=(fragments.full_checks - 1) // 97 + 1,
        initial_total_s=round(result["metadata_s"] + result["usage_s"], 3),
    )
    return result


def check_fragment_encoding():
    rules = {
        "z": {"target": '引号"\\换行\n', "target_variants": ["é", "中文"]},
        "a": {"target": "", "target_match_mode": "auto"},
    }
    fragments = CanonicalFragments()
    fragments.reset(rules)
    assert fragments.raw() == canonical(rules)
    rules["z"]["target"] = "改译😀"
    rules["中"] = {"target": "增加", "target_match_mode": "word"}
    del rules["a"]
    fragments.patch(rules, ("z", "中"), ("a",))
    assert fragments.raw() == canonical(rules)


if __name__ == "__main__":
    check_fragment_encoding()
    if len(sys.argv) == 3 and sys.argv[1] == "--storage-batch":
        print(json.dumps(experiment(int(sys.argv[2])), ensure_ascii=False), flush=True)
    else:
        print(
            json.dumps(
                dict(
                    python=platform.python_version(),
                    sqlite=sqlite3.sqlite_version,
                    platform=platform.platform(),
                    processor=platform.processor(),
                )
            ),
            flush=True,
        )
        for _repeat in range(3):
            completed = subprocess.run(
                [sys.executable, __file__, "--storage-batch", "200"],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
            print(completed.stdout.strip(), flush=True)
