# 术语一致性实现代码审核（2026-12-05）

后续状态：用户授权修复全部六项后，已实施修复；详见 [修复与验证记录](TERM_CONSISTENCY_REVIEW_REPAIRS_2026-12-05.md)。以下保留修复前审核证据及当时结论。

审核对象为当前工作区的三个阶段实现，包含未提交修改及新增模块。以 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` 为唯一权威，对照阶段一、二、三说明及存储基准、两份独立实验脚本；历史审核报告不作为实现正确性的证据。本次只审核，未修改生产代码。

结论：存在六项已确认问题，尚不满足完整阶段退出条件。全部发现经过两名独立复核者核对，确认率均为 2/2。P1 为应优先修复的数据证据或任务控制问题；P2 为占用及容量实现缺口。

## 发现

| 编号 | 问题 | 修复建议 | 代码位置 |
| --- | --- | --- | --- |
| 1 | **[P1] 元数据保存将旧消费重新绑定到新原文** | 消费保存独立的原译文摘要及版本，或在原文/语言绑定变化时事务失效旧消费；历史读取不得使用当前行摘要证明旧消费。 | `src/infrastructure/book_runtime_store.py:494–497, 993–998` |
| 2 | **[P1] 普通撤销不暂停关联术语组** | Ctrl+Z 接管原始编辑时取消未发布提议、暂停关联自动任务及已排定回调；Ctrl+Y 不恢复旧同步授权。 | `src/ui/main_window.py:1425–1450` |
| 3 | **[P1] 组撤销/重做没有使在途补修失效** | 在逆操作前取消后台计划、停止实际补修控制器并拒绝其迟到结果，防止余下批次继续花费请求。 | `src/ui/main_window.py:3908–3915`；同类入口为 `redo_term_sync_group`、`recover_pending_term_inverse` |
| 4 | **[P2] 组逆操作在检查书籍写权限前已修改正文和规则** | undo/redo/recover 统一先获取实际正文/数据库资源占用并核验外部输出；失败时不执行规则或正文逆操作。 | `src/ui/main_window.py:3908–3915`；同类入口为 `redo_term_sync_group`、`recover_pending_term_inverse` |
| 5 | **[P2] 保护/例外集合仍全量复制，分页也全量解压** | 落实最多512项分块、共享未变块及有界读写，GC保留有效根的闭包。 | `src/infrastructure/book_runtime_store.py:1219–1225, 1274–1277` |
| 6 | **[P2] 活动例外上限错误地降为2000** | 对齐总方案的100000项上限，并在分块后补容量边界测试。 | `src/application/term_policy_sets.py:46, 167–171` |

### 1. 旧消费被最新元数据认证

契约：总体 §4.4 要求原文编辑主动使消费失效；§5.6 禁止语言标注把旧消费重新认证；§8.2 要求消费与身份、语言、双摘要绑定。

`save_commit` 对同一 row_id 只更新 `document_rows`，未提供新 usage 时保留旧 `row_rule_usage/row_rule_hits`。`iter_history_usage` 又从最新 `document_rows` 取 source_sha、target_sha、metadata_revision。历史计划器比较的是当前文本与当前行摘要，而不是当时消费的绑定；`source_revision` 没有参与该历史查询及核验。

临时数据库实证：

1. 保存 `row_id=r, source=Alice, target=Old, language=en, metadata_revision=0`，登记 Alice→Old 的真实消费。
2. 同一行改原文为 Bob，再显式标注回 en；仅提交新行元数据 `metadata_revision=2`，不提交新消费。
3. 当前规则保留 Alice→Old，并增加 Bob→New，执行正式 `build_history_plan`。
4. 实际输出 `old_usage_retained=1, history_complete=True, history_unknown=(), historical_indices=()`。历史读取返回 Bob 的新摘要与 Alice 的旧命中，错误承认历史已核验。

原文修改时暂时清语言只能暂缓问题，后续合法标注回同语言即暴露。复核还验证了当前规则改为 Alice→New、Bob→Robert 时，错误认证行进入片段修补及稀疏重译分类。

### 2. Ctrl+Z 后关联同步仍会继续

契约：总体 §6.3 要求普通撤销只改单元格，暂停该组未完成自动工作，避免把刚撤销单元格再次改回；redo 不重用旧授权。

`_note_term_cell_undo` 只更新 cell_undone 和版本日志，没有暂停组、取消已排定的 `_on_book_rules_changed` 回调或停止正在执行的补修。普通撤销的 `_apply_cell_value(record=False)` 仍安排保存；成功保存后 `_on_save_result` 安排 `_auto_term_local_sync`，继续按已经发布的新规则修补。`record=False` 只阻止重新学习，不能阻止已授权的同步继续工作。即使原始单元格保留人工保护，其他机器行仍会扩散；允许自动修补人工片段时原始行也会被改回。

### 3–4. 组逆操作缺少任务失效及占用准入

契约：总体 §6.3 明确组撤销先使相关任务失效；§4.1.1 要求所有实际写资源遵守占用，不能以 SQLite/规则文件锁代替正文输出权限。

三个 UI 入口直接调用逆操作用例；用例可以提交规则并 `document.apply_term_target`。直到随后 `_schedule_save_to_target` 才检查正文写占用。规则的 publication_lock/CAS 确实存在，但不提供正文资源准入，也不停止控制器的后续 API 请求。

使用真实 TranslationDocument 和 MainWindow 组撤销方法、模拟对话框/历史与权限服务的复现：令 `_acquire_book_write_lease` 返回 False，控制器保持 term_recheck 运行，撤销传播行 New→Old。实际输出：

```text
target_after_denied_lease=Old
lease_checked=0
sync_stopped=0
translation_stopped=0
```

因此这是逆操作前置检查缺失，不能依靠修改后的保存失败弥补。任务取消与占用准入分别列项，因为二者需要不同修复及回归断言。

### 5. 集合没有按512项结构共享

契约：总体 §4.3 明确例外/保护集合最多512项分块、版本根共享未变块，不能移除一个元素就复制十万行集合。

`publish_immutable_set` 对全部成员排序、JSON编码、哈希、zlib压缩，然后保存一条完整 blob。`iter_immutable_set` 先 `load_immutable_set` 全量解压及排序，再切Python数组。大量仅向后保护项中改一项仍重写整个集合；备份/历史固定的每个旧根都保留一份整集合负载。当前十万行消费基准未覆盖此压力，不能用其通过结果证明此契约已满足。

### 6. 第2001项例外被提前拒绝

总体 §4.3 规定每书100000项活动例外。实现常量为2000，并在 `publish_row_exceptions` 直接拒绝超过该值的新增。本问题是明确的功能容量偏差，独立于集合分块修复。

## 执行链及风险位置

```mermaid
flowchart LR
    A[人工改词] --> B[发布本书规则和待办]
    B --> C[排定全文同步]
    A --> D[Ctrl+Z恢复单元格]
    D --> E[仅更新组日志]
    E --> F[保存后自动检查]
    C --> G[同步仍可执行]
    F --> G
    G --> H[再次扩散或请求补修]
    style E fill:#fff3e0,color:#e65100
    style G fill:#ffcdd2,color:#7f0000
```

```mermaid
flowchart LR
    A[真实翻译消费] --> B[旧批次及命中]
    C[修改原文并重新标注语言] --> D[更新document_rows]
    B --> E[历史SQL关联最新行]
    D --> E
    E --> F[用当前摘要证明旧消费]
    F --> G[错误判定历史完整]
    style E fill:#fff3e0,color:#e65100
    style F fill:#ffcdd2,color:#7f0000
```

## 本次验证与边界

- `ruff check src tests docs/benchmarks`：通过。
- `ruff format --check src tests docs/benchmarks`：285个文件通过。
- `pyright`：0 errors、0 warnings。
- 完整 `pytest -q --tb=short`：2545 passed、1 failed，270.73秒。失败为 `SettingsWindowValidationTests.test_api_form_does_not_expose_or_submit_max_tokens` 在 Tk 初始化时报告无法读取 icons.tcl；该单项独立重跑 1 passed（0.49秒）。不能把该次完整运行写成全部通过，亦不能据初始化失败归咎术语业务逻辑。
- 两项最小复现仅使用临时数据库/模拟UI依赖，未访问真实书籍或在线API。
- 正式后端单次复测：`.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30`，Python 3.14.5 / Windows 10 19045。十万行、10000派发、500保存事务：初建44.157秒，完整历史14.808秒（全部10000节点、未知0），100行增量100次的p95为45.837ms/最慢55.454ms，OS峰值120.574MiB；313 full / 9687 delta / depth31，规则值编码10999次。主库62.008MiB、物理WAL34.256MiB、合计96.264MiB。200行初建保存p95为216.459ms/最慢842.942ms，单独披露，不与100行增量混用。当前单次样本满足对应初建/完整历史/增量/峰值预算，不能替代三次中位数、100规则档及真实Tk时序验收。未重新执行历史原型的三进程实验。
- 未执行35组真实GUI录制、在线API以及Tk真实autosave心跳/取消时延验收；本次审核不宣告阶段一至三全部通过。

建议先修复1–4的证据与任务边界，再补5–6及相应大集合压力回归，随后重跑阶段门禁。
