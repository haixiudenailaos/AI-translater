"""Independent synthetic storage experiment; never opens application book data."""

import ctypes
import hashlib
import json
import math
import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

N = 100_000
TRANSLATION_BATCH = 10
STORAGE_BATCH = 200
CHECKPOINT_INTERVAL = 32
WAL_LIMIT = 32 * 1024 * 1024


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def row_id(index):
    return hashlib.sha256(f"row:{index}".encode()).digest()[:16]


def metadata(index, revision=1, rule_count=1000):
    return (
        row_id(index),
        index,
        hashlib.sha256(f"Name{index % rule_count} chapter {index}".encode()).digest(),
        hashlib.sha256(f"译名{index % rule_count} 第{index}章 修订{revision}".encode()).digest(),
        "zh",
        int(index % 20 == 0),
        revision,
    )


def peak_working_set():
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
    return round(info.peak / 1048576, 3)


def run_case(kind, *, encoder=None, history_check=None, storage_batch=STORAGE_BATCH):
    if kind not in {"100_shared", "1000_shared", "1000_changing"}:
        raise ValueError(f"unknown case: {kind}")
    if storage_batch <= 0 or storage_batch % TRANSLATION_BATCH or N % storage_batch:
        raise ValueError("storage batch must divide N and contain whole dispatches")
    count = 100 if kind == "100_shared" else 1000
    rules = {
        f"Name{i}": dict(
            source=f"Name{i}",
            target=f"译名{i}",
            target_language="zh",
            target_match_mode="auto",
            target_variants=[],
        )
        for i in range(count)
    }
    with tempfile.TemporaryDirectory(prefix="term-delta-") as temporary:
        path = Path(temporary) / "book_runtime.sqlite3"
        db = sqlite3.connect(path)
        for pragma in (
            "page_size=4096",
            "journal_mode=WAL",
            "synchronous=FULL",
            "cache_size=-4096",
            "mmap_size=0",
            "foreign_keys=ON",
            "wal_autocheckpoint=0",
        ):
            db.execute(f"PRAGMA {pragma}")
        db.executescript("""
            CREATE TABLE rows(row_id BLOB PRIMARY KEY, idx INTEGER UNIQUE,
                source_sha BLOB, target_sha BLOB, language TEXT, manual INTEGER,
                edit_revision INTEGER) WITHOUT ROWID;
            CREATE TABLE rule_snapshots(digest BLOB PRIMARY KEY, kind TEXT, depth INTEGER,
                base_digest BLOB REFERENCES rule_snapshots(digest), payload BLOB) WITHOUT ROWID;
            CREATE TABLE batches(batch_id TEXT PRIMARY KEY, digest BLOB NOT NULL
                REFERENCES rule_snapshots(digest)) WITHOUT ROWID;
            CREATE INDEX snapshot_base ON rule_snapshots(base_digest);
            CREATE INDEX batch_snapshot ON batches(digest);
            CREATE TABLE row_usage(row_id BLOB, language TEXT, batch_id TEXT REFERENCES batches(batch_id),
                hits_json TEXT, PRIMARY KEY(row_id,language),
                FOREIGN KEY(row_id) REFERENCES rows(row_id)) WITHOUT ROWID;
            CREATE INDEX usage_batch ON row_usage(batch_id);
        """)
        max_wal = max_combined = 0

        def maintain():
            nonlocal max_wal, max_combined
            wal = Path(str(path) + "-wal")
            size = wal.stat().st_size if wal.exists() else 0
            max_wal = max(max_wal, size)
            max_combined = max(max_combined, path.stat().st_size + size)
            if size >= WAL_LIMIT:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

        upsert_meta = """INSERT INTO rows VALUES(?,?,?,?,?,?,?) ON CONFLICT(row_id) DO UPDATE SET
            idx=excluded.idx,source_sha=excluded.source_sha,target_sha=excluded.target_sha,
            language=excluded.language,manual=excluded.manual,edit_revision=excluded.edit_revision"""
        upsert_usage = """INSERT INTO row_usage VALUES(?,?,?,?) ON CONFLICT(row_id,language)
            DO UPDATE SET batch_id=excluded.batch_id,hits_json=excluded.hits_json"""
        started = time.perf_counter()
        # Initial document import stays at 200 rows/transaction; dispatch-save cadence is separate.
        for offset in range(0, N, STORAGE_BATCH):
            with db:
                db.executemany(
                    upsert_meta,
                    [metadata(i, rule_count=count) for i in range(offset, offset + STORAGE_BATCH)],
                )
            maintain()
        metadata_s = time.perf_counter() - started
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

        previous = None
        depth = 0
        max_raw = 0
        snapshot_rows = []
        batch_rows = []
        usage_rows = []
        dispatch_save_timings = []
        started = time.perf_counter()
        for batch in range(N // TRANSLATION_BATCH):
            if batch % (storage_batch // TRANSLATION_BATCH) == 0:
                group_started = time.perf_counter()
            # Change a rule hit by this dispatch, not an unrelated constant alias.
            key = f"Name{batch * TRANSLATION_BATCH % count}"
            if kind == "1000_changing":
                rules[key]["target"] = f"每批新译法{batch}"
            raw = canonical(rules) if encoder is None else encoder(rules, key)
            max_raw = max(max_raw, len(raw))
            digest = hashlib.sha256(raw).digest()
            if digest != previous:
                full = previous is None or depth >= CHECKPOINT_INTERVAL - 1
                patch = canonical({"upsert": {key: rules[key]}, "delete": []})
                packed_full = zlib.compress(raw) if full else None
                packed_patch = zlib.compress(patch)
                # Production additionally compares full/patch size for large edits.
                depth = 0 if full else depth + 1
                snapshot_rows.append(
                    (
                        digest,
                        "full" if full else "delta",
                        depth,
                        None if full else previous,
                        packed_full if full else packed_patch,
                    )
                )
            batch_id = f"base:{batch}"
            batch_rows.append((batch_id, digest))
            offset = batch * TRANSLATION_BATCH
            usage_rows.extend(
                (row_id(i), "zh", batch_id, json.dumps([f"Name{i % count}"]))
                for i in range(offset, offset + TRANSLATION_BATCH)
            )
            previous = digest
            # Twenty actual dispatches per storage transaction; batch identity is retained.
            if (batch + 1) % (storage_batch // TRANSLATION_BATCH) == 0:
                with db:
                    db.executemany("INSERT INTO rule_snapshots VALUES(?,?,?,?,?)", snapshot_rows)
                    db.executemany("INSERT INTO batches VALUES(?,?)", batch_rows)
                    db.executemany(upsert_usage, usage_rows)
                maintain()
                snapshot_rows.clear()
                batch_rows.clear()
                usage_rows.clear()
                dispatch_save_timings.append(time.perf_counter() - group_started)
        usage_s = time.perf_counter() - started
        assert db.execute("SELECT count(*) FROM batches").fetchone()[0] == 10_000
        snapshots_before = db.execute("SELECT count(*) FROM rule_snapshots").fetchone()[0]
        full_before = db.execute(
            "SELECT count(*) FROM rule_snapshots WHERE kind='full'"
        ).fetchone()[0]
        assert snapshots_before == (10_000 if kind == "1000_changing" else 1)
        assert full_before == (313 if kind == "1000_changing" else 1)
        history_result = {} if history_check is None else history_check(path, rules)

        def restore(digest):
            patches = []
            while True:
                node_kind, node_depth, base, payload = db.execute(
                    "SELECT kind,depth,base_digest,payload FROM rule_snapshots WHERE digest=?",
                    (digest,),
                ).fetchone()
                value = json.loads(zlib.decompress(payload))
                if node_kind == "full":
                    assert node_depth == 0
                    break
                patches.append(value)
                assert len(patches) <= CHECKPOINT_INTERVAL - 1
                digest = base
            for patch in reversed(patches):
                for removed in patch["delete"]:
                    value.pop(removed, None)
                value.update(patch["upsert"])
            return value

        started = time.perf_counter()
        for batch in range(0, 10_000, 97):
            expected = db.execute(
                "SELECT digest FROM batches WHERE batch_id=?", (f"base:{batch}",)
            ).fetchone()[0]
            assert hashlib.sha256(canonical(restore(expected))).digest() == expected
        restore_check_s = time.perf_counter() - started
        incremental = []
        for batch in range(100):
            started = time.perf_counter()
            offset = batch * 100
            with db:
                # 100 dirty rows still represent ten ten-line dispatches.
                db.executemany(
                    "INSERT INTO batches VALUES(?,?)",
                    [(f"incremental:{batch}:{j}", digest) for j in range(10)],
                )
                db.executemany(
                    upsert_meta, [metadata(i, 2, count) for i in range(offset, offset + 100)]
                )
                db.executemany(
                    upsert_usage,
                    [
                        (
                            row_id(i),
                            "zh",
                            f"incremental:{batch}:{(i - offset) // 10}",
                            json.dumps([f"Name{i % count}"]),
                        )
                        for i in range(offset, offset + 100)
                    ],
                )
            maintain()
            incremental.append(time.perf_counter() - started)
        started = time.perf_counter()
        with db:
            db.execute("DELETE FROM batches WHERE batch_id NOT IN (SELECT batch_id FROM row_usage)")
            # Base links are GC roots too. Remove only unreferenced leaves in bounded rounds.
            for _ in range(CHECKPOINT_INTERVAL):
                result = db.execute("""DELETE FROM rule_snapshots WHERE digest IN (
                    SELECT s.digest FROM rule_snapshots s WHERE NOT EXISTS
                    (SELECT 1 FROM batches b WHERE b.digest=s.digest) AND NOT EXISTS
                    (SELECT 1 FROM rule_snapshots child WHERE child.base_digest=s.digest) LIMIT 1000)""")
                if result.rowcount == 0:
                    break
        gc_s = time.perf_counter() - started
        maintain()
        assert db.execute("SELECT count(*) FROM rows").fetchone()[0] == N
        assert db.execute("SELECT count(*) FROM row_usage").fetchone()[0] == N
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        result = dict(
            case=kind,
            translation_batch=TRANSLATION_BATCH,
            storage_batch=storage_batch,
            metadata_storage_batch=STORAGE_BATCH,
            initial_usage_transactions=len(dispatch_save_timings),
            dispatch_save_p95_ms=round(
                sorted(dispatch_save_timings)[math.ceil(len(dispatch_save_timings) * 0.95) - 1]
                * 1000,
                3,
            ),
            dispatch_save_max_ms=round(max(dispatch_save_timings) * 1000, 3),
            initial_batches=10_000,
            snapshots_before_gc=snapshots_before,
            full_before_gc=full_before,
            snapshots_after_gc=db.execute("SELECT count(*) FROM rule_snapshots").fetchone()[0],
            max_depth=db.execute("SELECT max(depth) FROM rule_snapshots").fetchone()[0],
            metadata_s=round(metadata_s, 3),
            usage_s=round(usage_s, 3),
            restore_104_checks_s=round(restore_check_s, 3),
            gc_s=round(gc_s, 3),
            incremental_median_ms=round(statistics.median(incremental) * 1000, 3),
            incremental_p95_ms=round(
                sorted(incremental)[math.ceil(len(incremental) * 0.95) - 1] * 1000, 3
            ),
            final_db_mib=round(path.stat().st_size / 1048576, 3),
            maximum_wal_mib=round(max_wal / 1048576, 3),
            maximum_combined_mib=round(max_combined / 1048576, 3),
            peak_working_set_mib=peak_working_set(),
            max_rule_payload_bytes=max_raw,
            **history_result,
        )
        db.close()
        return result


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--case":
        print(json.dumps(run_case(sys.argv[2]), ensure_ascii=False), flush=True)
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
                [sys.executable, __file__, "--case", "1000_changing"],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
            print(completed.stdout.strip(), flush=True)
