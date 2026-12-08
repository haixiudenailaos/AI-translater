# 术语一致性开发审核：第二轮（2026-12-08）

当前工作区确认 **1 项 P2 问题**，两位独立复核代理均确认存在（2/2）。本轮审核没有修改业务代码。

## 审核口径

以总体方案 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` 的 §4–§9 为唯一行为契约，对照阶段一、二、三、存储基准及用户指定的 delta/history 实验脚本，检查当前工作区的实现和新增文件。固定性能数字依 2026-12-07 修订只作观测；当前正式入口保留 `storage_preview` 是既定发行安排，不列为问题。

本次重点复核身份与保存、实际消费链、人工保护、按范围继承补修，以及修补/重译提交守卫。此前同日报告的等待恢复和继承补修付费入口已经有实现修正，本轮不重复报告旧问题。

## 发现

| 编号 | 问题 | 建议 | 位置 |
| --- | --- | --- | --- |
| 1 | **P2：继承补修先裁剪规则，丢失同一行其他术语的保护及归属上下文** | 用完整有效规则完成安全分类，再限制允许执行的规则键；整行 API 重译必须检查全部相关术语的保护/例外/待核状态 | [main_window.py:6173](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6173)（6173–6176） |

用户在“按继承规则补修…”只选择 Alice 时，`scoped_rules` 先按 `selected_rule_keys` 删除 Bob 等未选中规则，再通过第 6083 行传给 `build_scoped_check`。后者用这份裁剪集合调用通用规划器。因此 `_ambiguous_patch_owner` 的命中和归属检查、整行重译的保护/例外/待核排除，都看不到同一行仍然有效的其他规则。

两个最小复现均使用真实规划器，未发送 API 请求：

| 输入 | 完整规则规划 | 仅选择 Alice 后的实际规划 |
| --- | --- | --- |
| 原文 `Alice met Bob.`；译文 `Old`；Alice 新译法 `NewAlice`、退役译法 `Old`；Bob 当前译法 `Old` | `ambiguous_owner`，没有补丁 | 生成 `Old → NewAlice` 补丁，丢失片段归属歧义 |
| 原文 `Alice met Bob.`；译文 `Someone met OldBob.`；Alice 当前译法 `NewAlice`；Bob 当前译法 `NewBob`，且 Bob 保留 forward-only 保护 | `protected_indices=(0,)`，不重译 | `retranslation_indices=(0,)`，未识别 Bob 保护 |

这不是仅有预览错误。片段提交端 `_start_term_patch_job` 只验证完整规则摘要未变化、权限及行版本，再应用补丁，不重新判断归属。付费入口 `_paid_term_input_guard` 只核验保护集合可读，未检查该行对未选中规则的保护。随后整行重译使用完整有效规则注入，结果通过普通版本守卫后能够提交，因而会把没有获准解除保护的 Bob 一并改变。

`execution_rule_digests` 虽保留完整规则摘要，但它只能证明规则没有变化，不能补回规划阶段丢失的安全上下文。此问题违反总体 §5.3 的多术语行分类、§5.4 的片段唯一归属，以及 §7.1 的“只解除选定规则/行保护”要求。两个影响属于同一根因，合并为一项。

```mermaid
flowchart LR
    A[选择行和 Alice 规则] --> B[先删除未选中的 Bob 规则]
    B --> C[按裁剪集合分类]
    C --> D[误判片段归属明确]
    C --> E[遗漏 Bob 的整行重译保护]
    style B fill:#fff3e0,color:#e65100
    style D fill:#ffebee,color:#b71c1c
    style E fill:#ffebee,color:#b71c1c
```

```mermaid
flowchart LR
    A[错误规划] --> B[片段提交：摘要与行版本仍吻合]
    A --> C[API 入口：保护集合可读]
    B --> D[错误补丁可写入正文]
    C --> E[整行请求注入完整规则]
    E --> F[受保护术语也可随结果提交]
    style D fill:#ffebee,color:#b71c1c
    style F fill:#ffebee,color:#b71c1c
```

建议增加两类回归：仅选中一个规则时，共享旧译片段仍须待核；同一行其他规则有前向保护、行例外或歧义时，仍须禁止整行自动重译。保留其他规则作为安全上下文，不代表允许执行这些规则的补丁。

## 验证

| 项目 | 本轮结果 |
| --- | --- |
| 全量 pytest | **2960 passed in 457.01s** |
| Ruff | `src main.py tests docs/benchmarks` 通过 |
| 格式检查 | 319 个文件通过 |
| Pyright | 143 个文件，0 错误、0 警告 |
| 定向复现 | 两个输入均复现完整规则与所选规则的错误分类差异 |
| 独立复核 | 两位代理各自复核全部发现，2/2 确认存在；最终按 P2 报告 |
| 正式后端单次基准 | 100,000 行、10,000 次派发、1,000 规则、200 行存储事务；完整核验 10,000 个节点，313 full / 9,687 delta / 最大深度 31；历史未知行 0 |

正式后端命令为 `.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 300`。单次初建 59.438 秒、完整历史计划 17.636 秒，百行增量 p95 57.093 毫秒；这些数字仅记录观测，不作为判定缺陷的阈值。本次未启用逐次正文输出，不代表真实 Tk 自动保存或在线 API 验收。指定的 delta/history 原型脚本已经审读，本轮采用正式后端作单次完整性复测，没有重跑原型的三次性能测量。

复现及本轮原始输出位于 `docs/verification/term_code_review_round2_2026_12_08/`。在仓库根目录执行：

```powershell
.venv\Scripts\python.exe docs/verification/term_code_review_round2_2026_12_08/scope_probes.py
```

全量自动化测试通过不代表该问题不存在，也不代表总体方案要求的 35 组真实 GUI、在线协议/计费和实际自动保存联合验收已经完成。本轮没有发送真实 API 请求。
