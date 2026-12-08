# 术语一致性第六轮修复记录（2026-12-08）

依据总体方案 §4–§9、三阶段说明及当前存储基准口径，修复本轮范围补修发现与用户附件 R6-1～R6-8、4 项 P3/观察。正式入口继续使用既定的 `storage_preview`。

## 修复对应

| 项目 | 修复行为 | 主要代码 |
| --- | --- | --- |
| 本轮范围补修 | 完整有效规则参与片段归属、保护、例外和歧义分类；所选规则键单独限制修改动作。保留全部语言的执行摘要及写入版本守卫。 | `term_consistency.py`、`term_scoped_check.py`、`main_window.py` |
| R6-1 保存代 | SQLite 行、消费、保存凭证与完成清单统一使用持久保存代。进程内 `document.version` 继续用于自动保存结果确认。旧版 max 清单只在对应 token、正文、分块和行数全部核验后修正。 | `book_save_coordinator.py`、`document_state_store.py` |
| R6-2 正文成功、SQLite 失败 | 重开保留 pending 和可见待重存提示，受影响消费证据标为未知，允许保存当前正文及元数据。没有 pending 的外部正文变化、身份不符、旧完成库损坏、正文不符合已知准备意图等仍阻止覆盖。 | `book_save_coordinator.py`、`book_runtime_store.py` |
| R6-3 纯元数据失败 | 正文写入前在 SQLite 持久化临时保存意图，包含预期正文摘要及变更行元数据/双摘要；小清单只保留 token。重开不再用旧正文相同推断新元数据已提交；可核验准备行恢复语言、人工标记和授权版本并标记待保存。旧意图不足时保守恢复未知及人工保护。 | `autosave.py`、`book_save_coordinator.py` |
| R6-4 撤销栈 | 身份、内容或版本已失效的命令退出活动栈并保留原因。同一行断链命令一并禁用，无关行仍可连续撤销/重做；组 ID 与编辑 ID 保留。占用等临时失败仍可重试。 | `cell_edit_stack.py`、`main_window.py` |
| R6-5 编辑来源 | 单元格写入要求显式来源；只有 `user_edit` 能学习，与 `record` 是否记录普通历史独立。命令记录来源，撤销/重做显式传入对应来源。 | `cell_edit_stack.py`、`main_window.py` |
| R6-6 忽略与采用 | 忽略清除各语言未提交采用意图；应用层拒绝为 ignored 候选发布新规则。已有权威提交回执继续幂等补齐，保留 ignored 状态，不撤销已提交事实。 | `term_candidate.py`、`candidate_confirmation.py` |
| R6-7 GC 根 | 收集当前、previous 及有身份/文件摘要凭证的备份 JSON 中全部 open_runs。不可核验根时暂停清理，仍使用有界 GC 和原有快照 base 闭包。 | `book_save_coordinator.py`、`book_format_migration.py` |
| R6-8 待办溢出块 | 缺块、摘要/格式异常统一为 `PendingRecoveryError`；状态提交转换为 `BookStateConflict` 并暂停增强写入。修补准备和 UI 检查均保留原状态并显示恢复路径。 | `term_pending_overflow.py`、`book_state_mutation.py`、`term_patch_application.py`、`main_window.py` |
| P3 批量语言标注 | 超过 256 行路径同样捕获容量/维护错误，在开始写入前提示未修改。 | `main_window.py` |
| P3 扫描位置索引 | 按保留的人工候选 ID 映射新扫描位置；同原文指纹下保留 translated 证据，原文变化时不搬用旧证据。 | `candidate_store.py`、`glossary_window.py` |
| P3 未编辑 AI 建议 | 仅输入值实际变化才写 user 草稿；直接采用原建议保留 AI 输入通道及版本。采用前继续验证候选版本，拒绝过期窗口。 | `glossary_window.py` |
| P3 入口与历史提示 | 待处理窗口增加“标注译文语言…”入口；历史裁剪保存固定大小过期标记，历史窗口及撤销/重做空状态明确提示已过期、不可撤销。 | `main_window.py`、`term_history_window.py`、`term_sync_history.py` |

## 保存恢复语义

```mermaid
flowchart TD
    A[冻结本次正文和元数据] --> B[SQLite 保存临时意图]
    B --> C[清单登记 pending token]
    C --> D[保存正文]
    D --> E{SQLite 同代提交}
    E -->|成功| F[发布完成清单并释放意图]
    E -->|中断| G[保留 pending 与准备证据]
    G --> H[重开核验旧完成库与实际正文]
    H -->|可解释| I[消费未知、显示待重存、允许受控保存]
    H -->|无法核验| J[保留文件并提示恢复]
    I --> A
    style F fill:#c8e6c9,color:#1a5e20
    style I fill:#fff3e0,color:#e65100
    style J fill:#ffebee,color:#b71c1c
```

临时意图不复制完整正文或规则到 JSON，不将未提交消费补造成成功消费；费用尝试槽、前向保护集合和书籍规则权威保持原有约束。没有跨文件事务的假设。

## 验证

新增回归集中在 `tests/test_term_round6_repairs_2026_12_08.py`，覆盖真实保存器跨三个会话、正文与纯元数据提交故障、旧版凭证兼容、损坏拦截、完整规则范围规划及真实主窗口入口、撤销断链、显式来源、忽略/回执恢复、备份/previous GC 根、待办块损坏、候选来源/位置、批量标注和历史过期提示。

首轮全量为 2986 passed、2 failed：历史窗口测试桩缺新增控件，以及一次发生在业务执行前的 Tk 初始化失败。补齐测试桩后，两项和新增回归单独运行为 33 passed。最终全量重新运行为 **2991 passed in 461.41s（7 分 41 秒）**，无失败。

最终定向回归：**33 passed in 11.56s**，其中本轮新增参数化回归 31 项。Pyright 检查 143 个文件，0 错误、0 警告；Ruff 检查通过，320 个文件格式检查通过，`git diff --check` 通过。

十万行生产基准使用 `--storage-batch 200 --rules 1000 --history-budget 300 --write-body-each-commit`，每次提交包含完整正文，经过新增保存准备意图链：

| 观测项 | 结果 |
| --- | --- |
| 输入规模 | 100,000 行、1,000 条规则、10,000 个派发快照 |
| 快照结构 | full 313、delta 9,687、最大深度 31 |
| 历史正确性 | `history_complete=true`，核验 10,000 节点，未知历史行 0 |
| 初建总耗时 | 94.227 秒，其中正文输出 10.231 秒 |
| 完整历史与匹配 | 17.105 秒 |
| 百行增量保存（100 次） | p95 84.179 毫秒，最大 97.057 毫秒 |
| 存储与进程内存峰值 | 133.681 MiB、125.023 MiB |

基准保留原始 `performance_budget_pass=false`，并明确 `performance_budget_enforced=false`；按 2026-12-07 修订，固定时间/内存数字是观测，不作为强制门禁。数据、引用、人工保护和费用事实仍按正确性测试验证。

验证原始输出保存于 [本轮证据目录](verification/term_round6_repairs_2026_12_08/)；此前范围补修的真实类复现脚本再次运行成功，歧义归属转人工确认、其他术语保护阻断整行重译。

没有发送真实在线 API 请求，未执行断电实验或录制完整 GUI 联合验收。固定性能数字只作观测；正文/元数据一致性、引用完整、人工保护和费用事实继续作为正确性约束。
