# 术语一致性存储原型基准（2026-12-03）

状态：文档附带的独立实验，不改src或正式用户数据。§1–3是200行批次历史对照；§5测10行派发的存储增长；§6新增全部10000历史节点/十万行检查与规范编码复用，并分测保存频率。§5标准库原型不导入应用模块，§6复用当前仓库matcher；都不是生产保存链/UI已完成的证据。

## 当前性能判定口径（2026-12-07）

按用户决定及总体方案开头/§9.4，固定耗时、合成体积、进程峰值和UI分片调优数字仅为观测指标，不再作为阶段或发布的硬门槛；超过参考值不阻塞后续开发，不要求为达标反复跑基准。本文件以下历史数值、当时“通过/未通过性能门禁”的结论及原始日志原样保留，属于旧口径证据，不覆盖当前规则。

脚本输出的 `history_budget_pass`、`performance_budget_pass` 继续表示旧阈值比较，不能据其布尔值判定当前验收是否通过。正式后端脚本新增 `performance_budget_enforced=false`，不再仅因这些比较为false而返回失败；数据/摘要等正确性断言仍正常失败退出。`history_complete`、节点/行计数、摘要/外键校验、引用闭包、费用凭证和未核范围等事实仍须如实验证；未完成的检查不能冒充完成。任务截止时间与分页续查行为继续保留，WAL/FULL、容量分级及数据保护约束不因本次调整放宽。后续只在定位实际退化时追加性能测量，完整GUI、在线协议与计费、实际保存/恢复的功能证据仍独立验收。

## 1. 样本与测量边界

- 本节为**历史原型**：100,000行、BATCH=200既用作存储事务又当作派发大小，只生成500个批次，不能代表主窗口默认10行/批。以下原数值不删除，但其1000_changing的22MiB不得用于真实10,000批次容量推断。
- 初次元数据分500个事务，每次200行；每行存16字节稳定ID、两个32字节摘要、语言、人工标记和编辑版本。
- 消费索引另分 500 个事务，每行只存批次引用和一个相关源别名键。完整规则 JSON 压缩后按摘要共享，批次关联快照；不将完整负载重复到各行。
- 三种负载：100 条共享规则、1,000 条共享规则、1,000 条且每批修改一条规则。最后一种明确测量快照不能整体去重的情况。
- 随后 100 次增量保存，每次更新 100 行元数据及消费引用；每次把相应两张表放入同一事务。报告初建、写入、增量 p95、数据库及 WAL 体积、工作集峰值。
- SQLite WAL、`synchronous=FULL`、4 MiB page cache、禁用 mmap；WAL 达 32 MiB 后尝试 checkpoint。Python 端逐批生成数据，避免测量脚本先构造十万份字典。
- 三个用例各用独立进程重复三次。计时包含输入构造、摘要、编码、SQL 和维护，不含应用的正文文件重写、Tk、匹配器、API 和操作系统冷盘控制。进程峰值含 Python/SQLite 原生内存；本机未测磁盘断电一致性。

## 2. 历史原型复现代码（200行批次）

将本节Python代码块保存到临时目录为 `term_storage_benchmark.py`，在仓库根目录执行 `.venv/Scripts/python.exe <临时脚本绝对路径>`。此脚本用于历史对照；新格式运行§5脚本。两者都只用标准库，在系统临时目录创建并清理数据库。Windows记录OS峰值工作集；其他平台需补对应指标。

```python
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
BATCH = 200
WAL_LIMIT = 32 * 1024 * 1024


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


def row_id(i):
    return hashlib.sha256(f"row:{i}".encode()).digest()[:16]


def metadata(i, revision=1):
    source = f"Name{i % 100} walked into the hall at chapter {i}."
    target = f"译名{i % 100}走进了大厅，第{i}章。修订{revision}"
    return (
        row_id(i),
        i,
        hashlib.sha256(source.encode()).digest(),
        hashlib.sha256(target.encode()).digest(),
        "zh",
        int(i % 20 == 0),
        revision,
    )


def run_case(kind):
    rule_count = 100 if kind == "100_shared" else 1000
    rules = [
        dict(
            source=f"Name{i}",
            target=f"译名{i}",
            target_language="zh",
            target_match_mode="auto",
            target_variants=[],
        )
        for i in range(rule_count)
    ]
    with tempfile.TemporaryDirectory(prefix="term-storage-") as temporary:
        path = Path(temporary) / "book_runtime.sqlite3"
        db = sqlite3.connect(path)
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA cache_size=-4096")
        db.execute("PRAGMA mmap_size=0")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.executescript("""
            CREATE TABLE rows(row_id BLOB PRIMARY KEY, idx INTEGER UNIQUE,
                source_sha BLOB, target_sha BLOB, language TEXT, manual INTEGER,
                edit_revision INTEGER) WITHOUT ROWID;
            CREATE TABLE rule_snapshots(digest BLOB PRIMARY KEY, codec TEXT,
                payload BLOB) WITHOUT ROWID;
            CREATE TABLE batches(batch_id TEXT PRIMARY KEY, digest BLOB NOT NULL
                REFERENCES rule_snapshots(digest)) WITHOUT ROWID;
            CREATE TABLE row_usage(row_id BLOB, language TEXT, batch_id TEXT
                REFERENCES batches(batch_id), hits_json TEXT,
                PRIMARY KEY(row_id,language), FOREIGN KEY(row_id) REFERENCES rows(row_id))
                WITHOUT ROWID;
        """)
        maximum_wal = 0
        maximum_combined = 0

        def maintain():
            nonlocal maximum_wal, maximum_combined
            wal = Path(str(path) + "-wal")
            size = wal.stat().st_size if wal.exists() else 0
            maximum_wal = max(maximum_wal, size)
            maximum_combined = max(maximum_combined, path.stat().st_size + size)
            if size >= WAL_LIMIT:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

        insert_meta = "INSERT OR REPLACE INTO rows VALUES(?,?,?,?,?,?,?)"
        # UPSERT keeps row identity and existing usage, unlike SQL REPLACE.
        upsert_meta = """INSERT INTO rows VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(row_id) DO UPDATE SET idx=excluded.idx,
            source_sha=excluded.source_sha,target_sha=excluded.target_sha,
            language=excluded.language,manual=excluded.manual,
            edit_revision=excluded.edit_revision"""
        insert_usage = "INSERT OR REPLACE INTO row_usage VALUES(?,?,?,?)"
        started = time.perf_counter()
        for offset in range(0, N, BATCH):
            with db:
                db.executemany(insert_meta, [metadata(i) for i in range(offset, offset + BATCH)])
            maintain()
        meta_s = time.perf_counter() - started
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        meta_mib = path.stat().st_size / 1048576

        known_digests = set()
        raw_payload_bytes = 0
        started = time.perf_counter()
        digest = None
        for batch in range(N // BATCH):
            payload = None
            if kind == "1000_changing" or digest is None:
                if kind == "1000_changing":
                    rules[0]["target"] = f"每批新译法{batch}"
                raw = json.dumps(
                    rules, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
                raw_payload_bytes = len(raw)
                digest = hashlib.sha256(raw).digest()
                if digest not in known_digests:
                    payload = zlib.compress(raw)
            batch_id = f"base:{batch}"
            with db:
                if payload is not None:
                    db.execute(
                        "INSERT INTO rule_snapshots VALUES(?,?,?)",
                        (digest, "json-zlib-v1", payload),
                    )
                    known_digests.add(digest)
                db.execute("INSERT INTO batches VALUES(?,?)", (batch_id, digest))
                offset = batch * BATCH
                db.executemany(
                    insert_usage,
                    [
                        (row_id(i), "zh", batch_id, json.dumps([f"Name{i % 100}"]))
                        for i in range(offset, offset + BATCH)
                    ],
                )
            maintain()
        usage_s = time.perf_counter() - started

        incremental = []
        for batch in range(100):
            started = time.perf_counter()
            offset = batch * 100
            batch_id = f"incremental:{batch}"
            with db:
                db.execute("INSERT INTO batches VALUES(?,?)", (batch_id, digest))
                db.executemany(upsert_meta, [metadata(i, 2) for i in range(offset, offset + 100)])
                db.executemany(
                    insert_usage,
                    [
                        (row_id(i), "zh", batch_id, json.dumps([f"Name{i % 100}"]))
                        for i in range(offset, offset + 100)
                    ],
                )
            maintain()
            incremental.append(time.perf_counter() - started)
        assert db.execute("SELECT count(*) FROM rows").fetchone()[0] == N
        assert db.execute("SELECT count(*) FROM row_usage").fetchone()[0] == N
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        expected_snapshots = 500 if kind == "1000_changing" else 1
        assert db.execute("SELECT count(*) FROM rule_snapshots").fetchone()[0] == expected_snapshots
        with db:
            db.execute("DELETE FROM batches WHERE batch_id NOT IN (SELECT batch_id FROM row_usage)")
            db.execute(
                "DELETE FROM rule_snapshots WHERE digest NOT IN (SELECT digest FROM batches)"
            )
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        result = dict(
            case=kind,
            metadata_s=round(meta_s, 3),
            usage_s=round(usage_s, 3),
            metadata_mib=round(meta_mib, 3),
            incremental_median_ms=round(statistics.median(incremental) * 1000, 3),
            incremental_p95_ms=round(
                sorted(incremental)[math.ceil(len(incremental) * 0.95) - 1] * 1000, 3
            ),
            final_db_mib=round(path.stat().st_size / 1048576, 3),
            maximum_wal_mib=round(maximum_wal / 1048576, 3),
            maximum_combined_mib=round(maximum_combined / 1048576, 3),
            peak_working_set_mib=peak_working_set(),
            rule_payload_bytes=raw_payload_bytes,
            snapshots_before_gc=expected_snapshots,
            snapshots_after_gc=db.execute("SELECT count(*) FROM rule_snapshots").fetchone()[0],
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
            )
        )
        for case in ("100_shared", "1000_shared", "1000_changing"):
            for repeat in range(3):
                completed = subprocess.run(
                    [sys.executable, __file__, "--case", case],
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
                print(completed.stdout.strip(), flush=True)
```

## 3. 历史结果与适用边界

实测环境：Windows 10 build 19045、CPython 3.14.5、SQLite 3.50.4，处理器报告 `Intel64 Family 6 Model 85 Stepping 4, GenuineIntel`。下表时间为三次独立进程的中位数，p95 和峰值取三次最差值；体积单位为 MiB。每次均验证两张逐行表 100,000 条、外键无悬挂及 quick_check 通过。

| 负载 | 元数据初建秒 | 消费初建秒 | 增量100行中位ms | 增量100行最差p95 ms | 元数据单独大小 | 最终主库 | 最差进程峰值 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 100条共享规则 | 8.975 | 7.326 | 14.270 | 27.828 | 13.152 | 17.930 | 25.410 |
| 1000条共享规则 | 8.893 | 7.692 | 14.118 | 18.954 | 13.152 | 17.938 | 26.133 |
| 1000条每批变化 | 9.314 | 10.055 | 14.459 | 24.333 | 13.152 | 22.113 | 26.605 |

所有用例实测 WAL 最大 32.989 MiB（允许一次事务越过 32 MiB 后 checkpoint）；主库+WAL 同时存在的最大体积分别 50.196 / 50.204 / 54.392 MiB，不应仅用最终文件大小预算磁盘。上述主库已 checkpoint、没有 VACUUM，包含可复用空闲页。规则负载未压缩约 11,081 / 112,781 / 112,792 字节；共享样本只存 1 份，变化样本维护前 500 份、GC 后 450 份，证明不同快照仍会增长。

| 用例 | 元数据初建三次秒 | 消费初建三次秒 | 每次进程的增量p95 ms |
| --- | --- | --- | --- |
| 100_shared | 8.975 / 8.852 / 9.019 | 7.326 / 7.604 / 7.202 | 16.534 / 17.808 / 27.828 |
| 1000_shared | 8.893 / 8.776 / 9.777 | 7.219 / 7.692 / 7.696 | 16.250 / 16.944 / 18.954 |
| 1000_changing | 9.394 / 9.314 / 9.028 | 10.440 / 9.895 / 10.055 | 17.130 / 19.712 / 24.333 |

元数据初建有 500 次 FULL 同步事务，故不能用分析器的 2.523 / 用户复现 2.606 秒比较存储初建。实际实现可合并首次导入事务优化，但不能降低持久化级别再声称同条件变快。原型采用简化表名、命中键 JSON 列、固定 UTF-8 文本及可复现哈希 ID，**不等于生产关系表/真实 UUID/多命中/语言来源/分块根/保存凭证/例外数据的最终布局**；生产验收必须复测这些额外成本。原型中初建只用 REPLACE 写不存在行，增量父行使用 UPSERT；生产一律用不会删除父行的 UPSERT。

## 4. 实施后的验收

阶段一/二以§5真实10行派发为主，生产服务必须复测100/1000共享及1000每派发变化，不以§3的500快照替代10,000派发。增加全部规则变化、长行/多命中、多语言、长读阻checkpoint、缺base、准备token与GC竞争、容量三级降级和真实正文保存；主方案§9.4定义预算，Tk最大回调/取消另测。基准不作为功能已通过的证据。

## 5. 真实10行派发与有界增量快照（本轮新增）

源代码：[独立实验脚本](benchmarks/term_storage_delta_benchmark_2026_12_03.py)。在仓库根目录执行：

```powershell
.venv\Scripts\python.exe docs/benchmarks/term_storage_delta_benchmark_2026_12_03.py
```

默认用三个独立子进程各跑一次1000_changing，直接输出环境及三条JSON原始记录；可加 `--case 100_shared` 或 `--case 1000_shared` 单跑共享负载。标准库脚本不导入应用模块，仅操作自动清理的临时目录。

固定输入：100,000行、1000条规则，**TRANSLATION_BATCH=10**，初建10,000个派发/批次；**STORAGE_BATCH=200**，20个派发合并一次消费事务，共500次FULL事务，不丢派发身份。每派发改变其首行实际命中的一个规则目标；源别名轮转，避免只改一条多数批次不命中的无关规则。随后100次×100行增量，各包含10个派发身份。生产不能为了合并事务延迟API尝试凭证，真实自动保存频率应另测。

快照格式与总体§4.3.2一致：规范执行映射完整内容做SHA-256，首个/每32个新内容节点存zlib full，其余存upsert/delete delta，最大depth31。历史原型压缩的是规则数组，本脚本压缩带稳定键的映射，规则字节约123,682，不能把两个原型的体积差全归因于delta。生产还须比较patch/full压缩大小并在大改动时取full、实现4MiB解压上限/异常节点保护；本实验只覆盖确定的单条patch输入，不验证这些恢复实现。

SQL保留base/批次/行外键并为base_digest、batch.digest及row_usage.batch_id建索引。所有10,000节点都保留到测量初建结束，断言313full及10,000批次；抽取104个跨链历史摘要重建校验。增量替换最早10,000行后，GC删除无批次/子节点引用的叶节点，保留9008节点（含仍为存活链base的旧节点）；断言行/消费各100,000、外键校验为空、quick_check=ok。GC在原型单事务内完成，**生产须按最多1000项/时间片拆分提交及取消**，本实验不证明生产清理响应已达标。

同一Windows/CPython3.14.5/SQLite3.50.4环境，3次独立进程，WAL/FULL、4MiB cache、禁mmap、32MiB尝试checkpoint。计时含构造/规范编码/摘要/压缩/SQL/维护，未包含Tk、真实正文输出、生产保存凭证/多命中/例外及断电测试。

| 指标 | 第1次 | 第2次 | 第3次 | 汇总口径 |
| --- | --- | --- | --- | --- |
| 元数据初建s | 8.937 | 8.989 | 8.790 | 中位8.937 |
| 消费初建s | 40.312 | 40.632 | 45.793 | 中位40.632 |
| 两部分合计s | 49.249 | 49.621 | 54.583 | 配对中位49.621，非两个中位相加 |
| 增量100行中位ms | 15.231 | 15.414 | 15.487 | 中位15.414 |
| 每进程增量p95 ms | 24.128 | 19.190 | 53.739 | 最差53.739 |
| 104次历史恢复校验s | 0.601 | 0.588 | 0.747 | 中位0.601 |
| GC耗时s | 0.326 | 0.329 | 0.621 | 中位0.329，单事务观测值 |
| checkpoint后主库MiB | 28.875 | 28.875 | 28.875 | 含未VACUUM的可复用页 |
| WAL峰值MiB | 33.303 | 33.303 | 33.303 | 允许一次事务跨过32MiB |
| 主库+WAL峰值MiB | 61.143 | 61.143 | 61.143 | 同时存在体积实测最大值 |
| 进程峰值MiB | 28.242 | 28.184 | 27.945 | OS峰值，最差28.242 |

上一轮试跑缺少row_usage.batch_id索引时GC约17.205s，补索引后为上表结果，不与试跑混算。表中消费初建仍包含每派发完整规则对象编码/哈希，delta没有令CPU成本只随单条变化增长；本轮已将优化定为总体§4.3.2的规范片段/修订缓存并在§6实测，不再只留“可以优化”的建议。

另单次运行100_shared分支验证10,000派发仍共享1个full、depth0，行/外键/历史恢复检查通过；这是共享路径的运行检查，未重复三次，不用它宣称共享负载的性能中位数达标。

结论仅限该样本：真实10,000派发的单条变化历史可有界恢复，最终28.875MiB，未接近512MiB软限额，初建配对中位49.621s。它不覆盖每批全部1000条都变化的极端，也没有证明生产字段和完整保存链≤60s；阶段一必须复测且留出余量。任意大改动按总体§4.3的256MiB预警、384MiB停止新增自动付费/降为免费复检、512MiB请求前准入执行，不能只在软限额时突然暂停。

## 6. 完整历史检查与规范字节复用（本轮追加）

源代码：[完整历史实验](benchmarks/term_history_benchmark_2026_12_03.py)，调用§5脚本的独立run_case扩展点；§5脚本默认仍全量编码、只做104次恢复抽样，保留旧基准的复现方式。新脚本在仓库根目录运行：

```powershell
.venv\Scripts\python.exe docs/benchmarks/term_history_benchmark_2026_12_03.py
```

默认3个独立子进程，均100000行/10000派发/1000规则每批变1条、200行消费事务，输出环境和全部JSON计数/分项时间。显式 `--storage-batch 10` 单跑每派发提交一次的对照；元数据首次导入仍200行/事务。参数改变的是消费保存频率，不是翻译派发大小，FULL同步级别保持不变。实际Tk自动保存触发/正文写入不是这个参数可替代的生产测试。

编码器缓存按键排序的规范规则值片段，替换只编码变更键，拼接成与旧canonical逐字节相同的完整JSON再SHA-256；**仍保留10000次完整内容哈希，不改内容身份**。共编码1000+9999=10999个规则值，而非1000万；另104次用旧完整对象编码oracle验证结果一致，计入消费初建耗时。启动还检查异序键、新增/删除、Unicode/转义/变体的片段编码一致性。这里只测每批改变一条值，不证明生产修订缓存、语言继承及任意注入集合切换已实现；不变派发复用的计数门禁仍须在生产补测。

完整历史检查在增量覆盖/GC**之前**另开只读连接，按合成派发数字序号遍历节点，验证每个delta.base等于当前滚动状态；313full解压一次，9687delta应用一次，每个节点都校验完整内容SHA-256。共享原文别名matcher只构建一次；每节点流式关联其10行，读取命中/语言/人工标记，重算两份文本摘要，与当前matcher命中取并集比较相关旧新规则，执行实际仓库PreparedTargetText/match_target校验并计数违规/人工保护。**这里是10000节点＋100000行全检查，不是用104次抽样外推**。后续旧104次随机恢复仍单独运行，未混入完整历史计时。

同一Windows10/CPython3.14.5/SQLite3.50.4，三次独立进程；计时从新reader连接/规则matcher构建到全节点/全行检查结束，包含SQL排序/读取、解压/解析、滚动更新、所有节点SHA及行匹配。使用新SQLite连接，OS缓存未冷置；只读稳定库，没有Tk输入冻结/真实plan对象和分页详情持久化，没有并发writer/分支/缺base/预算超时恢复。原型是完整历史扫描证据，**不是正式计划器端到端30s已验收**；生产按总体§8.2把这些额外成本全部计入同一个预算。

| 指标 | 第1次 | 第2次 | 第3次 | 汇总 |
| --- | --- | --- | --- | --- |
| 元数据初建s | 9.076 | 9.031 | 9.848 | 中位9.076 |
| 消费初建s | 18.830 | 20.206 | 20.589 | 中位20.206 |
| 配对初建总s | 27.906 | 29.237 | 30.437 | 中位29.237，低于45s内部目标 |
| 历史解析/滚动/SHA s | 12.487 | 14.070 | 13.877 | 中位13.877 |
| 行IO/双摘要/命中/匹配s | 8.820 | 9.882 | 9.442 | 中位9.442 |
| 完整历史检查总s | 21.447 | 24.099 | 23.467 | 中位23.467，含初始化余项 |
| 增量100行p95 ms | 19.127 | 24.359 | 29.842 | 最差29.842 |
| 进程峰值MiB | 40.191 | 40.527 | 40.312 | 最差40.527，包含实际matcher/编码缓存 |

三次均主库28.875MiB、WAL峰33.303MiB、主库+WAL峰61.143MiB；全部10000个历史节点校验通过、313full/9687delta、depth≤31，旧消费变化9900行、当前规则违规10000行，其中5000行人工保护；后续GC9008节点、行表/消费各100000、外键与quick_check通过。性能改善没有靠删历史、减少校验或改同步级别。

**保存频率对照（单次，非三次中位）**：执行 `.venv\Scripts\python.exe docs/benchmarks/term_history_benchmark_2026_12_03.py --storage-batch 10`（编码器 `canonical-fragments-v1`；delta脚本不支持此参数），元数据仍按200行初导9.440s，消费改为10000次FULL事务，累计57.194s；配对初建66.634s。消费提交每次包含该派发片段准备/拼接/SHA/快照与消费SQL/必要checkpoint，p95为7.160ms、最慢312.183ms；不含正文、清单、每次同代document_rows更新或API费用凭证，所以它不是生产单次保存已经≤200ms的证据。完整历史复查22.770s（解析13.496s、行IO/匹配9.102s），所有计数/摘要仍通过；主库28.875MiB、WAL峰32.989MiB、主库+WAL61.053MiB、进程峰40.785MiB。后续100行增量p95=19.882ms是另一个指标，不与10行消费提交p95混用。

这组数据说明强制每派发FULL的累计成本不能套200行批量初导≤60s预算；生产必须同时报告实际autosave触发次数、每次合并行数、凭证先落盘的独立事务、总累计时间和p95/最慢值。较慢的累积吞吐不允许降低FULL或延迟费用凭证，用户仍须能编辑/停止；若实际单次后台保存超过预算，保留同代/费用语义并先优化，不能用平均值遮掉长尾。

当前要求：完整历史计时包含全部历史解析，10/30秒、原型45秒和生产60秒均为观测参考，不作门禁。10行实际提交延迟及累计耗时与200行事务吞吐分别记录；任务截止后按总体§8.2发布部分待核、保留游标/签名和pending，免费续查，不能将未核历史行自动片段修补/付费/清完成标记。标准样本同样允许如实显示部分待核，不因耗时本身判阶段失败。

## 7. 正式后端的验收修复复测

本节使用 [正式后端脚本](benchmarks/term_runtime_production_benchmark_2026_12_03.py)，不是§3/5/6的简化原型。先前“生产初建55.6s、峰值171.4MiB、旧菜单随机恢复322s”的实现未通过完整门禁；这些数字不能支持“所有性能门禁均通过”的结论。本轮修复真实事务批次、full/delta、缓存内存和历史计划路径后重新测量，最终记录单独存为 `term_runtime_gate_final_2026_12_04.jsonl`；其余带 acceptance/intermediate/reference/v2 的文件包含中间失败或旧实现，不能混算最终中位数。

复现命令（仓库根目录；每次独立进程、新临时书籍）：

```powershell
1..3 | ForEach-Object { .venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 100 }
1..3 | ForEach-Object { .venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 }
.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 100 --history-budget 10
```

固定100,000行、10,000次真实10行派发、每次改变一条规则；`--storage-batch 200` 是每事务至多200行、共500次保存，不是派发大小。使用真实 `BookRegistry`、`UsageSnapshotBuilder.node_for_rules`、`BookSaveCoordinator`、SQLite关系表/清单/保存凭证、GC及 `build_history_plan`；WAL/FULL不降级。断言正文元数据/消费各100,000行、节点计数及depth≤31。每个进程另做100次×100行增量，包含实际正文原子写入、pending清单及完成清单；p95为进程内第95个样本，三进程报告最差p95。

初建测量是**已翻译静态正文的元数据/消费回填**，只计增量元数据、执行快照、关系表和保存凭证/完成清单，不重复写整份正文。不能把它称为Tk实际自动保存或请求前收费凭证验收；在线API不在脚本内。`--write-body-each-commit` 才会每次先prepare并原子输出全文，单独报告。首次输出根已计算后，只有不可变译文元组逐项相等才能复用根；初建内容不变不代表可以跳过消费/元数据持久化。

默认 `--history-budget 300` 专门用于完整扫描计时，避免用超时截断冒充通过；`history_budget_pass` 仍按100条≤10s/1000条≤30s且 `history_complete=true` 判断。额外 `--history-budget 10` 验证正式100条默认截止策略确实能完成。历史时间含输入签名、消费代、全部节点SHA/滚动解码、所有行文本/语言/元数据核验、历史证据及游标持久化、完整分类和计划对象；`history_s` 单列历史成本，`freeze_s` 是签名冻结成本。未创建真实Tk窗口，所以Tk分片调度/绘制耗时与API请求仍需真实GUI验证，不能据此宣称35组录制已完成。

标准夹具10%行仍使用旧译名，5%全文为人工保护；两组当前违规均10,000行，其中5,000人工待应用。消费规则变更数量与§6原型不同：100条为99,495行、1000条为94,995行，因为正式场景中该行实际命中的历史规则常已过期，即使现译文符合最新规则也记录历史差异；不能硬套原型9,900旧消费的计数。100条4,975个机器片段修补、25行稀疏重译；1000条4,750个片段修补、250行重译，另各5,000人工待应用，无未知历史。`--all-old` 是另一个全旧译文压力夹具，不混入标准样本中位。

生产改动：规范值片段复用与有界内容SHA缓存；行消费表 `WITHOUT ROWID` 与批次索引；一次有序SQL游标分块读取消费/命中；历史滚动逐节点校验；局部有界文本SHA、历史规则解析及匹配缓存；免费进度合并最多256块FULL提交。运行库schema3兼容迁移1/2，新增库页大小2048、连接缓存16MiB。PASSIVE checkpoint复用WAL物理分配；`storage_mib` 仍计主库+物理WAL，WAL-index双头核验不可信时回退物理大小；当前WAL代已提交帧不等于物理分配长度，也不等于全部未checkpoint帧。有效WAL>64MiB且长读阻checkpoint会暂停增强写，不改变FULL或删除活跃凭证。


| 正式后端指标 | 100条规则 | 1000条规则 |
| --- | --- | --- |
| 初建三次s | 39.548 / 40.76 / 40.203 | 52.656 / 52.713 / 52.946 |
| 初建中位s（≤60s） | 40.203 | 52.713 |
| 完整历史三次s | 8.72 / 8.932 / 8.726 | 16.952 / 16.976 / 17.812 |
| 完整历史中位s（分别≤10/30s） | 8.726 | 16.976 |
| 历史解析/IO/证据持久化中位s | 7.198 | 15.239 |
| 增量100行最差p95 ms（≤200ms） | 59.969 | 71.31 |
| 增量100行最慢ms | 78.823 | 101.049 |
| 进程峰值MiB（OS，≤128MiB） | 115.984 | 121.082 |
| 主库+物理WAL MiB | 93.443 | 95.339 |
| 200行初导保存最差p95/最慢ms | 254.124 / 953.65 | 192.343 / 914.737 |
| 规则值编码次数 | 10099 | 10999 |

六次均完整核验10,000节点，313full/9687delta、depth31、历史未知0；上述性能门禁没有用部分结果替代。快照总数10,001含首次导入空规则节点，GC回收这1个孤立节点；本脚本在增量前GC且保留全部批次，故保留10,000个节点，不套用§5覆写消费后9008节点的结果。200行初导单次保存含checkpoint的长尾约0.77–0.95s，单独披露；它不是100行增量p95，亦不能证明Tk回调延迟达标。

正式截止预算另测记录在 `term_runtime_budget_verified_2026_12_04.jsonl`：100条/10秒预算完整核验10,000节点，8.835s；1000条/30秒预算完整核验10,000节点，17.232s，未知历史均0。前一版在10秒中预留2秒给分类，曾于9,473节点提前截断（最终记录文件末尾保留失败样本，不能计入通过）；改为按行数预留最多1.5秒、标准样本1.25秒后重测通过。三次完整扫描表仍仅统计300秒无截断测量，正式截止单次验证不混入中位数。Tk调度余量仍需GUI计入，不能把未核历史当完成。

每10行强制完整保存对照（单次、非中位；原始记录 `term_runtime_gate_v2_2026_12_04.jsonl` 最后case）：命令 `.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 10 --write-body-each-commit`。10,000次保存累计431.791s，其中正文原子写入192.832s、其余238.959s；完整历史18.119s、OS峰值119.738MiB。该次使用增加延迟字段和100次增量前的脚本，后续100行增量仅20次，p95=39.188ms，不与上表100样本统计混算，也不据此声称10行单次p95已测。保存频率刻意强制，不代表实际Tk autosave间隔；累计时间不套500事务初建60s门禁。

最终仓库检查：`ruff check src tests docs/benchmarks` 通过；`ruff format --check src tests docs/benchmarks` 为274 files；Pyright 0 errors；完整 `pytest -q --tb=short` 为 **2355 passed in 242.58s**。全量回归期间修复旧三字段证据调用兼容，相关55项及增量证据11项单独通过；另一次全量曾因Tcl读取init.tcl的临时初始化错误失败1项，该项独立复跑通过，最终完整运行全部通过。真实GUI35组录制、在线API及Tk实际autosave节奏仍未计入本轮验收。


## 追加：新附件及契约复审修复复测（2026-12-05）

使用正式六进程脚本顺序运行100/1000规则各三次，原始记录 `benchmarks/term_contract_repairs_gate_2026_12_05.jsonl`。十万行、10000次10行派发、每派发一条规则变化；200行存储事务。全部完整核验10000个节点，313 full / 9687 delta / depth31。

| 规则数 | 初建中位s | 完整历史中位s | 增量最差p95/ms | OS峰值MiB |
| --- | --- | --- | --- | --- |
| 100 | 36.645 | 8.211 | 40.375 | 115.449 |
| 1000 | 44.690 | 14.471 | 40.917 | 120.469 |

两档均通过60s初建、10/30s完整历史、200ms增量和128MiB峰值门禁；没有减少历史节点校验、放宽FULL或删除保护/费用凭证。该测量不替代真实GUI自动保存节奏与35组人工操作闭环。

另增加原生Tk语言标注探针 `benchmarks/term_contract_gui_probe_2026_12_05.py`，分开记录冻结/写回心跳和实际日志子集；它记录保存调度请求，不将其当成正文/数据库已落盘。详细修复矩阵及测量边界见 [全部问题修复记录](TERM_CONSISTENCY_ALL_FINDINGS_REPAIRS_2026-12-05.md)。

## 追加：恢复与保存修复后的正式后端复测（2026-12-06）

运行 `.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30`。单次样本：100,000 行、10,000 次派发、500 次初建事务，完整核验 10,000 个历史节点，313 个 full、9,687 个 delta、最大深度 31。初建 48.487 秒，完整历史核验 14.833 秒，百行增量 p95 为 54.505 毫秒，峰值工作集 124.789 MiB。

这次为 1,000 规则档单次复测，不混入上述三次中位数；未启用逐次正文写出，不能用作真实 Tk 自动保存、GUI 场景或在线 API 验收。见[本轮审核修复](TERM_CONSISTENCY_REVIEW_CLOSURE_2026-12-06.md)。
