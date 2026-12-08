# 术语一致性代码审核：第三轮（2026-12-08）

当前工作区确认 **1 项 P2** 与 **2 项 P3/观察**。本轮只新增审核报告，没有修改业务代码。此前同日两轮报告的等待写锁恢复、继承补修付费入口及范围补修问题已由实现修正，本轮不重复报告。

## 审核口径

以总体方案 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` 的 §4–§9 为唯一行为契约，对照阶段一、二、三、存储基准及指定的 delta/history 实验脚本，检查当前工作区实现。按 2026-12-07 修订，固定耗时、合成体积、进程峰值只作观测；数据完整性、人工保护、费用凭证、持久化级别、格式安全和容量降级仍按硬约束审核。正式入口保留 `storage_preview` 是既定发行安排，不列为问题。

重点复核：旧菜单与增强状态的所有权边界、完成检查的清理条件、检查结果缓存引用、语言标注的大范围逆操作。

## 发现

| 编号 | 问题 | 建议 | 代码位置 |
| --- | --- | --- | --- |
| 1 | **P2：旧菜单「本书术语复检」按本书规则判定“已同步”，却清除该语言全部增强待办、未完成运行和签名** | 旧入口不得调用增强完成记录，或显式传入 `legacy` 并跳过增强状态的清理与“已同步”判定 | [main_window.py:7591](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7591)，[main_window.py:6926](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6926)，[main_window.py:7369](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7369) |
| 2 | **P3：完成检查结果只保留 4 份，`review_index_ref` 可能在引用未解除前被清理** | 保留当前 `review_index_ref` 指向的键，再执行数量裁剪 | [book_runtime_store.py:1680](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:1680) |
| 3 | **P3：大批量语言标注的撤销/重做仍整份展开历史与全文行** | 逆操作按块引用迭代，冻结只覆盖本次需要的行范围 | [main_window.py:4249](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4249)，[translation_language_annotation.py:293](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/translation_language_annotation.py:293) |

### 1. 旧复检把“本书规则已满足”当成增强全量检查完成，丢失全局派发意图

**触发条件：** 本书模式已启用，该语言存在全局规则 / 前向保护产生的 `pending_sync_changes` 或遗留 `open_runs`，但本书自己的规则在已有译文中都满足；用户从工具菜单执行“本书术语复检”。

旧入口按设计只检查本书规则：

- [main_window.py:5980](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:5980) 在 `legacy=True` 时把规则裁剪为 `document.confirmed_rules()`；
- [main_window.py:6192](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6192) 只把这份本书规则作为 `check_rules` 传给 `build_history_plan`；
- [term_history_plan.py:429](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/term_history_plan.py:429) 在存在 `check_rules` 时只用本书规则生成分类，`is_fully_synced`（[term_consistency.py:121](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/term_consistency.py:121)）因此只覆盖本书规则。

随后 [main_window.py:6926](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6926) 无论是否为 `legacy` 都调用 `_record_term_check`。该方法在 [main_window.py:7400](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7400) 按语言删除 `pending_sync_changes`，在 [main_window.py:7383](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7383) 删除该语言尚未绑定的 `open_runs`，并把 `last_checked_signature` 写成旧复检签名、把 `requires_full_check` 置为 `False`、清空暂停原因（[main_window.py:7405](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7405)）。完成文案也会显示“已完成全文术语同步”。

**本地复现 1（真实规划器，未发 API）：**

行原文 `Alice Bob`、译文 `New OldBob`；本书规则 `Alice → New` 已满足，全局规则 `Bob → NewBob` 明确违规，且该语言存在全局待办与运行标记。

| 规划方式 | `history_complete` | `is_fully_synced` | 重译行 |
| --- | --- | --- | --- |
| 旧菜单（`check_rules=本书规则`） | `True` | `True` | 空 |
| 同输入按完整有效规则 | `True` | `False` | `(0,)` |

**本地复现 2（真实 `_record_term_check`）：** 在上述旧菜单计划上记录 `applied=0`，状态由

```text
pending = ['Bob\x1fen']，open_runs = ['run-1']，requires_full_check 未记录
```

变为

```text
pending = []，open_runs = []，last_checked_signature = legacy-signature
requires_full_check = False，pause_reason = ''
```

`terms` 与 `open_runs` 的清理条件只比较了 `plan.is_fully_synced`，没有区分该计划是否覆盖全局有效规则、是否来自旧菜单。

**影响：**

- 全局规则变更/前向保护的持久同步意图被静默删除；`_observe_global_glossary` 已推进 `last_observed_global_digest`，重开不会再补记这次变化；
- 刚刚中断的增强运行标记被当作已完成清除，恢复依据丢失；
- 状态显示“已完成全文术语同步”，但全局规则违规行仍未处理，违反 §5.5“有残留问题不能显示全文已同步”；
- 若本书没有规则而全局有规则，旧计划还会把界面置为“已启用，暂无可用规则”，掩盖真实规则来源。

**修复方向：** 旧菜单可以维持“只检查本书规则”的原范围，但不得写增强权威完成状态。最小修正是给 `_record_term_check` 传入 `legacy`（或由旧入口直接跳过完成记录），在 `legacy` 时：

1. 不删除任何 `pending_sync_changes`、`open_runs`；
2. 不把 `requires_full_check` 置为 `False`，不清空暂停原因；
3. 不覆盖 `last_checked_signature` / `last_check_summary` / `review_index_ref`；
4. 不显示“已完成全文术语同步”，只报告旧菜单的书本规则检查结果。

需要清理全局待办时，应让用户走增强全量检查（`build_history_plan` 的完整有效规则输入），或仅在旧检查结果为“本书规则待处理”时保留原有待办。

```mermaid
flowchart LR
    A[旧菜单：本书规则] --> B[计划 is_fully_synced=True]
    B --> C[按语言删除 pending/open_runs]
    C --> D[写旧签名并清 requires_full_check]
    D --> E[全局规则违规行永不再自动补修]
    style C fill:#fff3e0,color:#e65100
    style E fill:#ffebee,color:#b71c1c
```

### 2. P3：检查结果缓存只保留 4 份，引用可能悬空

[book_runtime_store.py:1680](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:1680) 每次发布完成后只保留最后 4 条 `term_check_results`，并删除其余页面。一次完整检查实际会写两条记录：历史解析缓存 `check:history-*` 和界面完成检查 `check:<key>`。若某次完整检查因 `applied > 0`、绑定代不符或引用提交失败而没有推进 `review_index_ref`（[main_window.py:7447](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7447)），旧引用可能在后续检查中被裁剪，而书籍状态仍指向它。当前会话有内存计划兜底，重开后“查看待处理”会因页面缺失回到空列表，直到再次免费检查。

契约 §8.3 要求“索引引用未解除前不清理”。建议在删除前把 `consistency.review_index_ref` 对应的键排除在外，或确认引用已推进后再裁剪；缺失页面应显式提示“待处理索引已过期，请重新检查”，而不是当作空待办。

### 3. P3：大批量语言标注逆操作未真正按块处理

`_start_metadata_annotation_job` 的逆操作路径在后台直接调用 `latest_undoable_annotation()` / `latest_redoable_annotation()`（[main_window.py:4249](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4249)），这两个方法通过 `_expand_entry` 把块引用展开成全部行的 `MetadataAnnotationEntry`；随后 `invert_language_annotation` 一次遍历并构造全部 `changes`（[translation_language_annotation.py:293](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/translation_language_annotation.py:293)），而冻结阶段又复制整本书的所有行（[main_window.py:4279](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4279)）。这些工作虽然不在 Tk 线程，且逐行检查取消，但对十万行书籍仍是整份列表/历史展开，不符合“大范围操作按块引用、分片可停止”的存储约束。建议逆操作按 `rows_ref` 分块迭代，冻结只覆盖待处理行，并在每块之间检查取消。

## 验证

| 检查 | 结果 |
| --- | --- |
| `.venv\Scripts\python.exe -m pytest -q --disable-warnings --maxfail=5` | **2991 passed in 509.59s** |
| `.venv\Scripts\python.exe -m ruff check src main.py tests docs/benchmarks` | 通过 |
| `.venv\Scripts\python.exe -m pyright --outputjson` | 143 个文件，0 错误、0 警告 |
| 旧菜单规划与完成记录探针 | 已确认本书规则计划 `is_fully_synced=True`，完整有效规则计划 `False/retranslation=(0,)`；完成记录清除 `pending`、`open_runs`、`requires_full_check` |
| `docs/benchmarks/term_history_benchmark_2026_12_03.py --storage-batch 200` | 100,000 行、10,000 派发、313 full / 9,687 delta、最大深度 31、GC 后 9,008 节点；历史 22.66s、编码条目 10,999；结构断言通过 |

本轮未发送真实 API 请求，未完成真实 GUI/在线计费/自动保存联合验收；上述基准仅验证原型脚本与摘要结构，不替代正式后端及真实 Tk 保存链验收。全量自动化测试通过不代表问题 1 不存在，旧菜单与增强状态的混合操作当前没有对应回归。

## 复现命令

在仓库根目录执行（探针为临时脚本，未纳入仓库）：

```powershell
.venv\Scripts\python.exe docs\benchmarks\term_history_benchmark_2026_12_03.py --storage-batch 200
```

问题 1 的最小复现使用真实 `build_history_plan`、`BookRuntimeStore` 与 `MainWindow._record_term_check`，构造一条本书规则已满足、全局规则违规的行，并预置该语言的 `pending_sync_changes` 与 `open_runs`；旧菜单计划判定 `is_fully_synced=True`，完成记录后两项均被清空。
