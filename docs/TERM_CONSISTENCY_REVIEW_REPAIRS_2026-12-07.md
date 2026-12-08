# 术语一致性审核问题修复（2026-12-07）

本轮修复 2026-12-07 代码审核确认的三项问题，以及用户补充的三项问题。依据总体方案 §4–§9，并交叉核对三个阶段说明及生产存储预算。工作区原有未提交实现、文档和测试均保留；未提交 Git commit。正式发行能力继续为 `STORAGE_PREVIEW`。

## 修复结果

| 问题 | 最终行为 | 主要实现 |
| --- | --- | --- |
| 恢复旧备份重置费用额度 | 发布恢复库之前合并当前恢复快照中的原始、显式重试及新增费用凭证；同槽冲突保留原占用并另存确定性审计项，重复恢复幂等。 | `book_format_migration.py::_retain_term_attempts` |
| 失效消费批次永久固定快照 | 按当前行消费、活跃运行、历史/当前状态/备份保护摘要及准备 token 有界回收失效批次，再回收无引用快照；保留 base 闭包与费用表。 | `book_runtime_store.py::gc/_gc_batches`、`book_save_coordinator.py::run_maintenance` |
| 人工学习丢失继承匹配模式 | 按实际有效旧规则的 key 复制 `target_match_mode` 和变体，包括全局来源及父语言来源；新本书覆盖保持原匹配语义。 | `main_window.py::_on_manual_target_edit` |
| 消费批次身份字段丢失 | 派发时冻结 run、派发序号、文档修订、协议、实际执行规则摘要，贯穿结果/事件、控制器、activity、mailbox、缓冲和 SQLite；同批次任一身份维度冲突即拒绝保存。三个 worker 显式传入所属 run ID。 | `translation_events.py`、`translator.py`、`translation_controller.py`、`main_window.py::_on_usage_rows`、`glossary_usage_store.py::usage_payload` |
| 同值单元格提交破坏撤销链 | 文本、语言及人工标记均未变化时不推进编辑修订、不增加文档版本、不标脏、不新增命令；实际变化仍同步更新修订与 dirty/version。 | `translation_document.py::update_target`、`main_window.py::_apply_cell_value` |
| 全局摘要相同绕过缺失历史引用 | 在全局摘要提前返回之前强制校验历史有效快照及 base 闭包，绕过 LRU；缺失/损坏明确报恢复错误，保留观察基线并持久暂停增强改写。 | `main_window.py::_observe_global_glossary`、`book_runtime_store.py::resolve_snapshot(verify=True)` |

## 复核发现并补齐的恢复与 GC 边界

初版费用合并在当前 SQLite 已损坏或丢失时错误阻止有效备份恢复。最终版本区分源读取失败与目标写入失败：源不可核验时允许恢复正文，在 staged 数据库持久写入 `runtime_meta.term_attempts_recovery_error`；目标写入失败仍向外传播并回滚。该屏障阻止自动及显式重试的费用预留与增强写入，跨重开、重复恢复、协调器核验及清除内存错误仍有效。UI 重开后显示待核原因与暂停状态。普通正文保存仍通过原清单/SQLite 凭证链完成。不能从旧备份推断损坏库中未知的费用；本轮没有添加自动清除该屏障的入口。

初版批次 GC 还可能回收快照构建器缓存中的 head/base，使下一次自动保存首次失败。最终版本在实际快照 GC 后使构建缓存失效；head 不在库中则根据当前完整规则重建 full。自动保存从编码消费快照至提交/失败退出使用短锁计数的 `snapshot_build_scope`：期间 GC 可继续清理批次/集合，但暂停删除规则快照。消费事务成功后立即释放当前线程保护，让同次保存后的维护继续回收无引用快照；失败退出由 finally 释放，成功退出不重复减计数，嵌套保留外层保护。不将构建器缓存永久当作持久根，也不因持续翻译而推迟所有快照回收。

```mermaid
flowchart LR
    A[恢复有效旧备份] --> B[准备 staged 数据库]
    C[当前恢复快照] --> D{费用凭证可核验}
    D -->|是| E[合并原始及重试凭证]
    D -->|否| F[持久费用待核屏障]
    B --> G[发布前合并或记录屏障]
    E --> G
    F --> G
    G --> H[恢复正文及配套状态]
    H --> I[费用未知时继续阻止自动增强及付费]
    style F fill:#fff3e0,color:#7a3200
    style G fill:#bbdefb,color:#0d47a1
    style I fill:#fff3e0,color:#7a3200
```

```mermaid
flowchart LR
    A[派发时冻结批次身份] --> B[worker 结果及进度事件]
    B --> C[核验并提交有效译文行]
    C --> D[activity 与 mailbox]
    D --> E[显式传入消费缓冲]
    E --> F[自动保存保护编码及提交窗口]
    F --> G[同代 SQLite 正文元数据及消费身份]
    G --> H[有界清理失效批次及无引用快照]
    H --> I[构建器缓存失效或重建 full]
    I --> F
    style A fill:#c8e6c9,color:#1a5e20
    style F fill:#bbdefb,color:#0d47a1
    style I fill:#fff3e0,color:#7a3200
```

## 验证

新增回归文件：`tests/test_term_review_fixes_2026_12_07.py`，28 个用例覆盖上述六项修复以及损坏/缺失费用源、重复恢复、GC 缓存祖先和编码至提交窗口。结合既有 `test_term_review_all_fixes.py` 共 44 项定向测试通过。

两位独立复核者分别核验全部六项。初版两个回归由复核发现并修正；最终均确认闭环，其中一位独立跑完新增 28 项，另一位单独实测恢复后 `prepare → 正文写入 → commit → 重开核验` 成功且费用屏障仍在。其较宽组合曾遭遇 Windows Python 3.14 的 `0x80000003` 进程异常，该次中止不计为通过。

| 自动检查 | 结果 |
| --- | --- |
| 主修复全量 pytest（最终窄调整前） | 2901 passed，421.83 秒 |
| UI 暂停接线后的相关回归 | 75 passed，15.87 秒 |
| GC 固定页查询优化后的相关回归 | 74 passed，31.12 秒 |
| 提交后释放保护的最终版本，六模块分别独立进程验证 | 105 passed，其中新增文件 28 项 |
| Pyright | 143 files，0 errors，0 warnings |
| Ruff check | 通过 |
| Ruff format --check | 156 files already formatted |

全量进程启动后补充了费用待核的 UI 暂停接线与对应断言，随后还优化了 GC 分页查询及提交后的保护释放；这些最终窄调整没有重跑全量，以对应的 105 项分模块回归核验。原始日志见 [全量测试](verification/term_review_repairs_2026_12_07/pytest.txt)、[UI 调整回归](verification/term_review_repairs_2026_12_07/targeted_pytest.txt)、[类型检查](verification/term_review_repairs_2026_12_07/pyright.json)、[Ruff](verification/term_review_repairs_2026_12_07/lint.txt)、[复核 A](verification/term_review_repairs_2026_12_07/validator_a_fixes.json)、[复核 B](verification/term_review_repairs_2026_12_07/validator_b_fixes.json)。

最终独立进程结果：新增六问题文件 28 项、既有恢复回归 16 项、阶段一 21 项、存储恢复 9 项、autosave 28 项、重译 3 项，合计 105 项。最后的组合运行也出现 Windows Python `0x80000003` 原生中止，根因未定位；[中止日志](verification/term_review_repairs_2026_12_07/final_combined_native_abort.txt) 保留且不计为通过。独立模块均正常完成，没有以屏蔽该异常的方式改动测试或生产代码。最终汇总与逐模块耗时见 [验证汇总](verification/term_review_repairs_2026_12_07/verification_summary.json)，对应源文件摘要见 [SHA-256 清单](verification/term_review_repairs_2026_12_07/source_sha256.json)。

生产基准初次复测的前两次独立初建为 61.847 / 60.085 秒，超过单次脚本的 60 秒判定；没有把这两次计为通过。其第三次与后续检查发生资源竞争，单列保留。针对新批次 GC 的逐行引用查询，将引用判断合并到固定 64 行分页 SQL 中，并将单次扫描限制为最多 1000 批次，保持删除额度、50ms 截止及所有引用保护。该优化后的恢复/存储回归见 [74 项日志](verification/term_review_repairs_2026_12_07/gc_final_pytest.txt)。最终生产三次测量与优化前记录分别保留，未修改预算阈值。

审核阶段的旧复现脚本和旧失败日志保留作为历史证据；它们断言原缺陷行为，不能作为修复后通过记录。

## 生产存储与完整历史基准

GC 固定页查询版本连续三个独立进程测量，期间未运行 pytest 或 Pyright，均 `performance_budget_pass=true`。

```powershell
.venv/Scripts/python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```

| 指标 | 第一次 | 第二次 | 第三次 | 汇总与预算 |
| --- | ---: | ---: | ---: | --- |
| 十万行初建 / 秒 | 56.660 | 56.063 | 55.144 | 中位 56.063，≤60 |
| 完整历史检查 / 秒 | 16.191 | 16.272 | 16.257 | 中位 16.257，≤30 |
| 百行增量保存 p95 / 毫秒 | 56.368 | 57.198 | 59.033 | 最差 59.033，≤200 |
| OS 进程峰值 / MiB | 125.305 | 125.012 | 124.930 | 最高 125.305，≤128 |

三次均完整核验 10,000 快照节点与 100,000 行，313 full / 9687 delta，最大深度 31，规则值编码 10,999 次，历史未知为零。主库 74.455 MiB、物理 WAL 58.996 MiB、活动 WAL 12.488 MiB，主库加物理 WAL 133.451 MiB，按脚本口径分别报告。未减少内容摘要验证、降低 FULL 同步或删除费用/保护凭证。

原始记录：[第一次](verification/term_review_repairs_2026_12_07/benchmark_1.jsonl)、[第二次](verification/term_review_repairs_2026_12_07/benchmark_2.jsonl)、[第三次](verification/term_review_repairs_2026_12_07/benchmark_3.jsonl)。优化前记录采用 `benchmark_before_gc_query_*.jsonl` 名称保留。此脚本直接调用保存协调器，不经过 Tk autosave 的编码保护窗口；随后对提交后及时释放该窗口的细化由最终专项回归核验。

## 保留的观察项与验收边界

用户列为非缺陷的“本书改词后通过 `after(0)` 观察补记尚未观察的全局变化”本轮保留，未把它计入六项缺陷。与总体 §4.3.1 同次 pending 合并发布的文字差异仍应在统一提交用例中处理；当前实现不提前推进基线掩盖差异，重开可补观察。

本轮为代码修复及自动化验证，未执行真实 Tk 界面的 35 组场景、在线模型/计费验收或实际 GUI autosave 压力验证。生产存储基准采用脚本定义的 200 行合并建库及百行增量保存，未启用 `--write-body-each-commit`。不能据此提升正式发行能力或宣称三个阶段完整验收。
