# 术语一致性再次审核问题修复（2026-12-06）

本轮按总体方案 §4–§9 及三个阶段文档，修复用户补充问题和上一轮审核发现的全部五组问题。正式入口继续使用 `STORAGE_PREVIEW`。本报告记录本轮实际验证，不把离线测试视为完整 GUI/API 验收。

## 修复与对应行为

| 问题 | 修复后的行为 | 主要实现 |
| --- | --- | --- |
| P1：正文写盘失败遗留 pending | autosave 写前记录实际输出修订；写入抛错且输出未变化时取消本次 pending。重开遇到无 save_commit 的 pending，只有实际正文与上次完成清单、数据库逐块核验一致才清除；部分写入和身份不一致继续保留待恢复状态 | `autosave.py`、`book_save_coordinator.py` |
| P2：JSON 已发布仍误报提交失败 | 区分发布前失败与权威 JSON 已替换后的凭证失败。后者返回已提交结果及 `publication_pending`，保留凭证重试语义，避免用户把成功提交当成失败重做 | `book_glossary_store.py`、`book_state_mutation.py` |
| P2：失败操作的准备 token、快照和集合永久滞留 | 为操作建立准备作用域，提交、CAS 冲突、放弃均释放本操作凭证；相同内容的集合按操作/拥有者分别持有准备凭证，不能释放其他活动操作的引用。运行库使用 OS 租约证明拥有者中断后再回收孤儿；GC 每次最多核验 100 项并轮转游标，保留活动和备份根 | `book_runtime_store.py`、`immutable_sets.py`、`term_policy_sets.py` |
| P2：真实入口未复用完成检查、分页引用只写不读 | 主窗口在冻结正文之前检查会话修订/已核验保存凭证、当前语言有效规则、保护、待办及历史代；无变化时复用内存结果或后台加载 SQLite 完成结果。完成签名、摘要和 `review_index_ref` 接入真实路径；分页按 500 项保存，待办界面只读请求页。历史计划器也按完整签名复用；旧复检签名前先过滤当前语言规则与弃用译法 | `main_window.py`、`term_check_cache.py`、`term_history_plan.py`、`term_consistency_ui_state.py` |
| P1：唯一目标字符串被误当作唯一术语归属 | 同时检查同行其他原文命中术语的当前译法、变体及旧译法对目标区间的竞争；歧义进入待核，保留机器行和人工行正文，不自动重译 | `term_consistency.py` |
| P2：分片写回未核验有效全局规则 | 每片实际写回前核验有效规则执行摘要和全局载入状态，变化即停止后续旧补丁；定向/多语言计划携带各语言的完整有效规则摘要，避免把选择子集摘要误当作全部规则 | `main_window.py`、`term_consistency.py` |

准备凭证问题归属用户第 2 项，因此上述六行对应五组问题。

缓存页带完整页清单、SHA-256 和各字段项数；缺页、压缩损坏或数量不符均作为缓存未命中，不清除待办。所有页与头在同一事务中发布，保留最新四份结果。JSON 索引可先指向尚未就绪的缓存，读取时仍按未命中处理。后台缓存不再修改 JSON 修订代，避免与紧接着的前台检查发生 CAS 冲突。缓存序列化、哈希、压缩和完整结果解压均在运行库锁外；容量不足只使缓存写入失败，已完成的检查结果仍正常返回。分页实现兼容项目声明的 Python 3.10，不依赖 Python 3.12 的 `itertools.batched`。

对于不含拥有者证据的旧准备凭证，保守保留；不能仅凭年龄判断其他进程已中断。

## 关键流程

```mermaid
flowchart TD
    A[登记 pending 后写正文] --> B{写入成功}
    B -->|成功| C[提交数据库与完成清单]
    B -->|抛错| D{实际输出修订未变}
    D -->|是| E[取消本次 pending]
    D -->|否或不能核验| F[保留待恢复凭证]
    G[重开且 pending 无对应提交] --> H{正文与上次完成状态逐块一致}
    H -->|是| E
    H -->|否| F
    classDef normal fill:#bbdefb,color:#0d47a1,stroke:#1565c0;
    classDef safe fill:#c8e6c9,color:#1a5e20,stroke:#2e7d32;
    classDef review fill:#fff3e0,color:#e65100,stroke:#ef6c00;
    class A,B,D,G,H normal;
    class C,E safe;
    class F review;
```

```mermaid
flowchart TD
    A[真实检查入口] --> B{正文修订与规则保护历史签名一致}
    B -->|是| C{内存结果或完整分页缓存可核验}
    C -->|是| D[复用完成计划和请求页]
    C -->|否| E[分片冻结与后台完整检查]
    B -->|否| E
    E --> F[发布检查签名摘要与索引]
    F --> G[后台原子发布缓存页]
    G -->|失败| H[保留检查结果 下次免费重查]
    classDef normal fill:#bbdefb,color:#0d47a1,stroke:#1565c0;
    classDef safe fill:#c8e6c9,color:#1a5e20,stroke:#2e7d32;
    classDef optional fill:#fff3e0,color:#e65100,stroke:#ef6c00;
    class A,B,C,E normal;
    class D,F safe;
    class G,H optional;
```

## 验证记录

新增回归文件：`tests/test_term_reaudit_fixes_2026_12_06.py`。覆盖真实 BookRegistry/SQLite/保存协调器、autosave 异常、发布前后故障、CAS 冲突、两运行库同集合持有、拥有者中断及备份根、损坏缓存、真实主窗口重复检查和全局规则分片交错。

两位独立复核者完成修复复核；最终复核实测缓存生产器暂停 350ms 时，第二次 UI 检查入口 8.9ms 返回；缓存解压暂停时数据库读取 0.092ms 返回。110 个活动凭证加末尾孤儿的轮转实验，第 2 轮清除孤儿，全部活动凭证保留。这些为门控复现实测，不是完整 GUI 心跳验收。

修复后的隔离探针输出保存在 [audit_probe_result.json](verification/term_reaudit_fixes_2026_12_06/audit_probe_result.json)：机器/人工歧义各为 0 补丁、1 待核、正文不变；首片 100 行后修改全局规则，后续旧值写入为 0；1000 行连续两次检查，计划器只调用 1 次、仅分类 1000 行。

| 验证 | 实际结果 |
| --- | --- |
| 新增故障与入口回归（含定向/多语言写回） | **28 passed，8.60 秒** |
| 前 26 项新增回归与两项旧人工补丁用例合跑 | **28 passed，14.03 秒** |
| 相关四文件回归（新增用例补强前） | **93 passed，25.25 秒** |
| Pyright 1.1.411 | **0 errors / 0 warnings / 0 informations**，143 文件 |
| Ruff 0.6.9 check | 通过 |
| Ruff format --check | 通过，314 文件 |
| git diff --check | 通过，仅已有换行符提示 |
| 最终全量 pytest | **2873 passed，496.69 秒**；[完整输出](verification/term_reaudit_fixes_2026_12_06/full_pytest.txt) |

首轮全量为 **2866 passed、2 failed，509.48 秒**。两项失败为既有人工补丁测试夹具未满足新增的有效规则守卫：一个使用字面量 `rules` 冒充执行摘要且计划目标未写入本书规则，另一个未提供有效规则接口。夹具改为真实执行摘要及本书规则读取后，两项与新增 26 项合跑均通过；保留生产守卫。

独立单进程生产基准命令：

```powershell
.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```

原始结果：[production_benchmark.jsonl](verification/term_reaudit_fixes_2026_12_06/production_benchmark.jsonl)。基准运行期间未并行运行测试。

| 指标 | 本次结果 | 预算 |
| --- | --- | --- |
| 初建 100,000 行、10,000 次派发、500 次存储事务 | 53.483 秒 | ≤60 秒 |
| 完整历史检查 | 15.931 秒 | ≤30 秒且完整 |
| 历史节点 | 10,000；313 full / 9,687 delta；深度 31 | 全部核验 |
| 历史未知行 | 0 | 不以跳过未知冒充完成 |
| 100 次百行增量 p95 / 最大 | 88.407 / 100.195 毫秒 | p95≤200 毫秒 |
| OS 峰值工作集 | 125.078 MiB | ≤128 MiB |
| 主库 / 物理 WAL | 74.455 / 58.996 MiB | 按真实占用报告 |
| 规则值编码次数 | 10,999 | 保持增量编码 |
| `performance_budget_pass` | **true** | 通过 |

该基准为千规则档单次复测，不混入既有三次中位数。峰值内存接近预算，不能据一次测量推断所有环境均有相同余量。初建未启用逐次正文写出，不作为真实自动保存节奏验收。

## 验收边界

所有新增故障注入均使用临时书籍，不修改用户书籍，不调用模型。真实 Tk 操作闭环、实际自动保存节奏和在线 API 仍属于独立验收；本轮不改变发行能力开关。
