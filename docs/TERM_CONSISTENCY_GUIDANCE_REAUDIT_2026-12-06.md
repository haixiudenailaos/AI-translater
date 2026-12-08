# 术语一致性开发指导再次审核（2026-12-06）

本轮确认 **3 项问题：1 项 P1、2 项 P2**。三项均完成主审离线复现与两位独立复核（2/2 确认存在）。未修改业务实现；新增本报告、隔离复现脚本和验证输出。正式入口仍是 `storage_preview`，不能因自动化门禁通过而升级发行能力。

## 范围与依据

审核当前工作区完整术语一致性实现，包括未跟踪的新模块。以 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` §4–§9 为唯一行为契约，对照阶段一身份/格式/SQLite/占用/恢复、阶段二翻译/消费/补修/语言标注、阶段三学习/候选/撤销，以及存储基准。两个历史实验脚本用于核对测量边界，本轮运行正式后端脚本，没有把历史原型当作生产验收。

实现意图：稳定书籍身份贯通 JSON 权威规则与待办、SQLite 行元数据与消费证据、翻译约束和可恢复编辑；既有修复确已覆盖发布凭证、历史取消、候选回执及主线程分片等问题。本轮继续核对这些实现之间的执行边界，以下仅列有证据的缺陷。

## 确认问题

| 编号 | 问题与影响 | 修复建议 | 最小证据位置 |
| --- | --- | --- | --- |
| 1 · P1 | 旧译法字符串唯一被当作术语归属唯一，会改掉同行另一条已经合规的术语；人工行获准自动修补时同样受影响 | 结合同行全部原文命中及目标片段建立归属检查；多个术语竞争同片段时列为待核，禁止自动替换 | [term_consistency.py:548](../src/application/term_consistency.py:548)，548–555；补丁进入自动集合见 379–386 |
| 2 · P2 | 全局规则变化后，正在执行的分片补丁仍按旧译法继续写入 | 冻结并核对实际有效规则及全局载入状态；规则变更使旧写回令牌失效，并在实际提交前重新核验 | [main_window.py:5750](../src/ui/main_window.py:5750)，5750–5765 |
| 3 · P2 | 已保存、同签名且无待办的补检仍重新匹配分类全书，未兑现完成结果复用 | 将完成签名、摘要及可恢复详情接入真实 UI 入口；无变化时直接展示已完成结果，签名通过增量维护判断 | [term_history_plan.py:399](../src/application/term_history_plan.py:399)，399–411；真实入口见 [main_window.py:5589](../src/ui/main_window.py:5589) |

### 1. 同行片段归属歧义没有阻止自动写回

总体 §5.4 要求片段与术语可唯一对应，并保留已批准译法；目标字符串只出现一次不能证明其属于哪个源术语。

隔离输入为：原文 `Alice and Bob`，译文 `Old met someone`，当前规则 `Alice → New`、`Bob → Old`，Alice 的弃用译法为 `Old`。此时目标中唯一的 Old 同时是 Bob 的合规译法，没有对齐证据证明应归 Alice。

实际计划生成 1 个 `Old → New` 自动补丁、0 个待核项。经真实 `apply_plan_patches` 后成为 `New met someone`，Bob 原本满足的规则失配。机器行及 `allow_manual_patches=True` 的人工行均复现。`_build_patch` 只接收单条规则及其旧译法，不检查其他命中规则对目标区间的所有权。需要在计划阶段消除该歧义，不能仅依靠后续复检再花费请求补救已经误改的正文。

### 2. 分片写回保护没有覆盖全局执行规则

总体 §5.4、§8.1 要求提交前核对最新规则，规则变更使旧计划失效。

`_start_term_patch_job.permission_signature()` 包含本书 `execution_digest()`、开关、人工许可和两类保护引用，未包含当前语言的有效全局规则或全局载入错误。全局观察会推进观察快照及 pending，但不会改变本书实体执行摘要；`_on_book_rules_changed()` 没有撤销当前补丁令牌。

隔离复现使用真实临时书籍、SQLite、同步日志、分片调度和全局观察回调：本书没有覆盖，350 行使用全局 `Alice → New`；首片写完 100 行后把有效全局规则改为 `Alice → Newest`，调用真实 `_on_book_rules_changed()`。确认全局变化已持久观察后，余下 **250 行仍写成旧值 New**。一位独立复核者还使用真实全局词表保存及通知链确认此路径。工具菜单在片段任务期间仍可进入词表编辑，因此该交错并非只能由测试伪造。

本问题限定为全局有效规则变化；本书实体执行摘要变化已有拦截。两位复核者均确认问题存在，严重性分别评为 P1/P2，本报告按有界旧值写入、后续仍有复检路径保守记 P2。

### 3. 历史缓存没有替代完成结果缓存

总体 §8.3 要求同签名已有完成检查且无新待办时，重复勾选/菜单补检复用结果，不重新全扫。

真实 UI 入口每次冻结全书并调用 `build_history_plan()`；历史已完整校验时可跳过节点解析，但函数末尾仍无条件调用 `build_term_consistency_plan()`，再次匹配分类全部行。`last_checked_signature` 和 `last_check_summary` 在 UI 只被写入，没有被读取来复用完成结果。`TermConsistencyCoordinator.execute()` 中的缓存未接入该执行链。

对 1000 行已合规、已保存文档连续两次执行真实入口，并使用真实 `_record_term_check()`：两次前后均无 pending、无需 full check，保存了相同完成签名，但分类器调用两次、每次 1000 行。独立复核同样确认第二次历史节点数为 0，而全文分类仍执行。此问题不意味着重复付费；影响是重复扫描及大书处理成本。

## 执行链与缺口

```mermaid
flowchart LR
    A[原文命中 Alice 与 Bob] --> B[Alice 旧译法 Old]
    B --> C[目标中只出现一次 Old]
    C --> D[生成 Old 到 New 补丁]
    D --> E[Bob 已合规译法消失]
    C -. 应先校验 .-> F{片段是否存在多个术语归属}
    F -->|存在歧义| G[待核并保留正文]
    classDef normal fill:#bbdefb,color:#0d47a1,stroke:#1565c0;
    classDef risk fill:#ffccbc,color:#7f0000,stroke:#bf360c;
    classDef guard fill:#c8e6c9,color:#1a5e20,stroke:#2e7d32;
    class A,B normal;
    class C,D,E risk;
    class F,G guard;
```

```mermaid
sequenceDiagram
    participant UI as Tk 分片任务
    participant State as 本书状态
    participant Global as 全局规则
    UI->>State: 记录本书执行摘要与许可
    UI->>UI: 首片写回100行
    Global->>Global: New 改成 Newest
    Global->>State: 更新观察快照与待办
    UI->>State: 比较本书执行摘要与许可
    State-->>UI: 本书实体摘要未变
    UI->>UI: 其余250行继续写旧值New
    Note over UI,Global: 每片提交应同时核验实际有效规则并撤销旧任务
```

## 本轮验证

所有复现使用临时目录，不访问用户书籍、不调用模型。分片测试通过回调队列驱动实际应用方法，没有启动真实 Tk 窗口，不作为 GUI 心跳证据。

| 检查 | 实际结果 |
| --- | --- |
| 全量 pytest | **2845 passed，409.87 秒** |
| Pyright 1.1.411 | **0 errors / 0 warnings / 0 informations**，分析 142 文件 |
| Ruff 0.6.9 check | 通过；遵循仓库 `>=0.6,<0.7` 约束 |
| Ruff format --check | 通过，313 文件符合格式 |
| git diff --check | 通过，仅既有 LF/CRLF 提示 |
| 三项隔离复现 | 均复现；两位独立复核者均确认三项存在 |

正式后端命令：

```powershell
.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```

首轮与全量测试并行，初建 64.422 秒，脚本返回 `performance_budget_pass=false`；该原始输出保留，但并行负载不符合独立参考测量口径，不能据此单独判定生产门禁失败。随后停止并行测试，独立复跑一次：

| 指标 | 独立单次结果 |
| --- | --- |
| 样本 | 100000 行、1000 规则、10000 派发、200 行/存储事务 |
| 初建 | **58.440 秒**；未包含首次正文输出 |
| 完整历史检查 | **16.961 秒**，含冻结 0.678 秒、历史 14.659 秒、匹配 1.607 秒 |
| 全历史节点 | 10000，313 full / 9687 delta，最大深度 31 |
| 增量100行×100次 | p95 **62.889ms**，最慢 81.031ms |
| OS 进程峰值 | **124.922MiB** |
| 主库 / 物理WAL / 活动WAL | 74.455 / 58.996 / 12.030MiB；主库加物理WAL 133.451MiB |
| 值编码 | 10999 |
| 脚本综合判据 | `performance_budget_pass=true` |

这是一次符合脚本数值预算的合成后端测量。没有新增三次中位数、10行实际 autosave 节奏、完整 GUI 35组流程、在线协议/计费及长期压力材料，不足以宣布三个阶段全部验收。保持 `storage_preview`，修复上述问题后按阶段门禁继续验收。

## 交付材料

- [隔离复现脚本](verification/term_guidance_reaudit_2026_12_06/audit_probe.py)
- [复现结果](verification/term_guidance_reaudit_2026_12_06/probe_results.json)
- [全量测试输出](verification/term_guidance_reaudit_2026_12_06/pytest.txt)
- [Pyright输出](verification/term_guidance_reaudit_2026_12_06/pyright.json)
- [独立后端基准](verification/term_guidance_reaudit_2026_12_06/production_benchmark_isolated.jsonl)
- [并行负载基准原始记录](verification/term_guidance_reaudit_2026_12_06/production_benchmark_parallel_load.jsonl)

审查与修复选择遵循 `C:/Users/Administrator/.codex/skills/TRAE-code-review/SKILL.md` Step 7："After presenting the review table, ask the user which issues they want to fix." 本轮用户授权为审核，因此交付具体发现供选择，未代为修改实现。可选择：修复全部、问题1片段归属、问题2全局过期写回、问题3完成结果缓存。
