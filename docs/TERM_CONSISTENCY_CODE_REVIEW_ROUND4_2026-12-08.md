# 术语一致性代码审核：第四轮（2026-12-08）

本轮确认 **2 项 P2** 与 **2 项 P3**（另有 1 项上轮 P3 仍未修复、1 项观察）。本轮只新增审核报告和探针，没有修改业务代码。

**覆盖范围说明**：本轮原计划分四个方向并行复核。实际只完成了「人工学习/候选/撤销」方向，以及主窗口旧复检入口的付费续接路径。「存储/身份/格式」「规则状态/快照/策略」「翻译与消费链」三个方向的审查代理因 API 用量上限（429）中途失败，这三个方向本轮**没有完成审核**，不能视为通过。

## 审核口径

以总体方案 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` 的 §4–§9 为唯一行为契约，对照阶段一、二、三及存储基准。按 2026-12-07 修订，固定耗时、合成体积、进程峰值只作观测；数据完整性、人工保护、费用凭证、持久化级别、格式安全和容量降级仍按硬约束审核。正式入口保留 `storage_preview` 是既定发行安排，不列为问题。生产执行路径按 `MainWindow` 的计划/补片与运行库凭证审核。

## 发现

| 编号 | 问题 | 建议 | 代码位置 |
| --- | --- | --- | --- |
| 1 | **P2：旧菜单「本书术语复检」确认的付费范围，在运行完成后被自动扩大到完整有效规则的增强付费补修** | 旧入口发起的运行完成后只做免费复检，或显式标记为 `legacy` 并跳过增强续接 | [main_window.py:7357](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7357)，[main_window.py:6963](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6963) |
| 2 | **P2：同一行内只要还有一处无法归属的改动，唯一可定位的术语改名也被降级为待确认，不写规则、不触发同步** | 按区间分别归属：自身区间完整归属的提议保持可提交，只把无法归属的区间列为待确认 | [glossary_edit_learning.py:141](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_edit_learning.py:141)，[glossary_edit_learning.py:165](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_edit_learning.py:165)，[glossary_edit_learning.py:186](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_edit_learning.py:186) |
| 3 | **P3：早期 schema 2 候选文件的修复路径凭 `ai_confidence` 伪造 AI 原始建议并丢弃人工草稿** | 与 schema 1 迁移一致，旧值一律迁为 `draft_origin=legacy_unknown` 的受保护草稿 | [term_candidate.py:713](C:/Users/Administrator/Desktop/AI-translater-1.6/src/domain/term_candidate.py:713)，对照 [term_candidate.py:625](C:/Users/Administrator/Desktop/AI-translater-1.6/src/domain/term_candidate.py:625) |
| 4 | **P3：对已关联术语组的单元格做 Ctrl+Z，会暂停全部术语同步而不只是该组** | 只暂停该 `group_id` 的未完成自动工作，其他组和规则的待办继续 | [main_window.py:1569](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:1569)，[main_window.py:4580](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4580) |

### 1. 旧复检确认的付费范围被自动扩大到增强付费补修

**触发条件：** 本书模式已启用，发行能力已升到 `translation_repair` 或 `full`；用户从工具菜单执行「本书术语复检」，对本书规则违规的机器行确认付费重译；运行完成并保存。

旧入口按设计只检查本书规则（[main_window.py:5980](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:5980)），付费确认也只覆盖这份计划（[main_window.py:6977](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6977)）。但运行完成后，[main_window.py:7357](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7357) 的 `_watch_term_open_run` 对非范围运行一律调用 `_start_term_consistency_repair(auto=True, allow_auto_paid=True)`，旧入口没有登记范围标记，所以走的是这一分支。增强计划使用完整有效规则；在 [main_window.py:6963](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6963) 中 `proceed = auto or messagebox.askyesno(...)`，`auto=True` 时不再确认，全局规则违规行会直接进入付费派发。

**本地复现（真实规划器、主窗口和运行库，未发 API）：** 原文 `Alice Bob`、译文 `Old NewBob`；本书规则 `Alice → New` 违规，全局规则 `Bob → NewBob` 已满足。

```text
legacy plan retranslation_indices: (0,)
confirmation dialogs shown: ['补充术语修复']
controller.retranslate_indices calls: [call((0,), run_label='term_recheck')]
open run registered: term-… in book json: True
follow-up repair calls after legacy run completed: [call(auto=True, allow_auto_paid=True)]
```

**影响：** 用户只授权了本书规则范围内的 N 行付费重译，续接步骤却按完整有效规则自动追加新的付费请求，违反 §8.2「模式开关不改变旧菜单的独立入口语义」和 §8.3 的显式授权边界。当前正式构建为 `storage_preview`，会被发行门禁挡住；升到 `translation_repair`/`full` 后在模式开启时可达。模式关闭时续接只做预览，不会付费。

**修复方向：** 旧入口发起的运行在 `_term_scoped_runs`（或独立标记）登记为 legacy，续接时只做免费复检，或回到旧入口的本书规则范围并再次确认；不要用 `auto=True, allow_auto_paid=True` 直接续接。

### 2. 行内任何无法归属的改动都会取消全部自动学习

`propose_term_changes` 用一个整行标志 `unresolved` 表示「存在无法归属的差异」（[glossary_edit_learning.py:141](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_edit_learning.py:141)），随后所有已归属的提议都因 `uncertain = unresolved or …` 被降级（[:165](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_edit_learning.py:165)），并在 [:186‑199](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_edit_learning.py:186) 把全部 confident 提议并入 ambiguous。

**本地复现（真实纯函数）：** 原文 `Alice met Bob.`，规则 `Alice → 艾丽斯`、`Bob → 鲍勃`。

| 编辑 | confident 提议 |
| --- | --- |
| `艾丽斯见到了鲍勃。` → `爱丽丝见到了鲍勃。` | `[('Alice', '艾丽斯', '爱丽丝')]` |
| → `爱丽丝见到了鲍勃。她走了。`（句尾追加） | 空 |
| → `那天，爱丽丝见到了鲍勃。`（句首追加） | 空 |
| → `爱丽丝见到了鲍勃，然后离开了。`（另一术语后加逗号） | 空 |

**影响：** §6.1 要求「简单且唯一的局部替换直接识别」「只修改一个且归属明确的也可以学习」，§3 要求「对应关系明确时，自动更新本书词表及全文」。实际结果是用户改术语的同时顺手改了一个标点或补了半句话，本书规则就不会建立，全文同步也不会启动，只留下「请手动设为本书术语」。这与该行是否「整句改写、重复词归属不明、跨术语区间」无关。现有测试只覆盖了两个术语都被改（`test_edit_learning_multiple_regions_is_ambiguous`）和紧贴术语的插入（`test_boundary_insertion_is_not_silently_learned`），远端无关改动没有用例。

**修复方向：** 按区间归属：某个提议自身的区间被可归属操作完整覆盖、且没有无法归属的操作与它重叠时，保持 confident；只把无法归属的区间单独列为待确认项。紧贴术语边界的插入仍可保守处理。

### 3. 早期 schema 2 候选修复伪造 AI 原始建议

[term_candidate.py:713‑748](C:/Users/Administrator/Desktop/AI-translater-1.6/src/domain/term_candidate.py:713) 对没有 `language_states` 的 schema 2 文件，只要存在 `ai_confidence` 就把 `suggested_target` 写成 `ai_original(source="legacy_ai")`、草稿置空。schema 1 迁移（[:625‑648](C:/Users/Administrator/Desktop/AI-translater-1.6/src/domain/term_candidate.py:625)）对同一份数据一律迁为 `draft_origin=legacy_unknown` 的受保护草稿。旧界面编辑建议值时不清除 `ai_confidence`，所以该字段不能证明值的来源。

探针输出：

```text
[P4.schema1_with_ai_confidence] draft='艾丽斯' origin='legacy_unknown' ai=None
[P4.schema2_repair_with_ai_confidence] draft=None origin='' ai='艾丽斯' ai_source='legacy_ai'
```

**影响：** 违反 §7.3「不伪造 AI 原始建议」。人工编辑过的值被重新标成 AI 输出，草稿丢失；并且 [candidate_ai_analysis.py:506‑518](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/candidate_ai_analysis.py:506) 在已有 `ai_original` 时跳过刷新，该值之后不会再被 AI 更新。受影响的是开发中间版本写出的 schema 2 文件，已发布版本为 schema 1。

### 4. 单元格撤销把全部术语同步一并暂停

[main_window.py:1565‑1569](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:1565) 对任何带 `group_id` 的单元格撤销/重做都调用 `_invalidate_term_sync_work`，后者在 [:4580](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4580) 把 `_term_sync_paused` 置为 `True`、停止协调器，并停止在途的 `term_recheck` 翻译。§6.3 只要求「暂停该组未完成自动工作」。其他规则、其他组的待办会被一并暂停，直到用户显式执行「补充术语修复」。仅代码路径核对，未做端到端复现。

## 上轮遗留

| 项 | 状态 |
| --- | --- |
| 第三轮 P3：完成检查结果只保留 4 份，`review_index_ref` 可能悬空 | **仍未修复**。[book_runtime_store.py:1680‑1687](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:1680) 裁剪时未排除 `consistency.review_index_ref` 指向的键 |
| 第三轮 P3：大批量语言标注的撤销/重做仍整份展开历史与全文行 | 本轮未复核 |
| 第三轮 P2：旧菜单清除增强待办/运行 | 已修复并有回归（`tests/test_term_legacy_completion_2026_12_08.py`）；本轮发现的是同一入口的另一条越界路径（问题 1） |

## 观察（不列为缺陷）

清空译文通过 `_apply_cell_value(..., source="user_edit")` 进入学习路径（[main_window.py:1752](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:1752)），会产生一条「待确认术语映射」状态提示，随后被「已清空 N 行译文」覆盖。不会写入规则或待办。

## 验证

| 检查 | 结果 |
| --- | --- |
| `.venv\Scripts\python.exe -m pytest -q --disable-warnings --maxfail=5` | **2997 passed in 498.15s**（审核前基线，本轮未改业务代码） |
| 旧复检付费续接探针 | 复现问题 1：运行完成后调用 `auto=True, allow_auto_paid=True` |
| 学习降级与 schema 2 修复探针 | 复现问题 2 的三种远端改动；问题 3 的输出来自编辑方向探针 |
| Ruff / Pyright / 存储基准 | 本轮未运行 |

全量测试通过不代表上述问题不存在：问题 1、2、4 当前没有对应回归。

## 未覆盖范围

以下方向本轮没有完成审核，需要在后续轮次补上：

- 存储/身份/格式：`book_registry`、`book_format_migration`、`book_save_coordinator`、`autosave`、`document_state_store`、`storage_paths`、`storage_migration`、`project_repository`、`mapping_repository`、`book_runtime_store` 的保存与容量部分、`settings_window` 存储 UI。
- 规则状态/快照/策略：`book_state_mutation`、`book_glossary_store`、`term_pending_overflow`、`term_policy_sets`、`term_snapshot_codec`、`book_runtime_store` 的快照与 GC、`term_history_plan`、`term_consistency`、`glossary_matching`、`glossary_impact`。
- 翻译与消费链：`translator`、`translation_controller`、`src/api/*`、协议能力、批次提交/消费、`open_runs`、语言标注主路径。

主审本轮只抽读了其中三处，均未发现问题：队列等待写锁后的恢复已按第一轮报告重读最新项目并核验指纹与人工/完成集合（[queue_scheduler.py:1722‑1769](C:/Users/Administrator/Desktop/AI-translater-1.6/src/core/queue_scheduler.py:1722)）；EPUB 复制冲突的分叉/关联分支（[book_registry.py:440‑638](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_registry.py:440)）；旧版兼容副本导出（[book_format_migration.py:941‑1089](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_format_migration.py:941)，注意到副本项目把人工标记与完成集合写为空，未验证旧版行为，未列为缺陷）。

未发送真实 API 请求，未做真实 GUI、在线计费或断电实验。

## 复现命令

在仓库根目录执行：

```powershell
.venv\Scripts\python.exe docs\verification\term_code_review_round4_2026_12_08\legacy_followup\probe_legacy_followup.py
.venv\Scripts\python.exe docs\verification\term_code_review_round4_2026_12_08\main\probe_learning_and_legacy_schema2.py
.venv\Scripts\python.exe docs\verification\term_code_review_round4_2026_12_08\editing\probe_round4_editing.py
.venv\Scripts\python.exe docs\verification\term_code_review_round4_2026_12_08\editing\probe_round4_editing3.py
```

`main/probe_learning_and_legacy_schema2.py` 的后半段（schema 2 修复）首次运行因 `ai_confidence` 字段类型写错抛 `ValueError`，已按 `editing/probe_round4_editing.py` 的写法改正，但受本轮用量上限影响未重跑；问题 3 以 `editing/probe_round4_editing.py` 的输出为准。
