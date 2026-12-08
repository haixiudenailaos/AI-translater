# 术语一致性契约复审（2026-12-05）

后续处理：本报告六项问题的修复及复测见 [全部问题修复记录](TERM_CONSISTENCY_ALL_FINDINGS_REPAIRS_2026-12-05.md)。下文保留修复前审核证据。

原审核结论：当时实现不能宣告阶段一至三全部通过。本轮确认 **2 项 P1、4 项 P2**；两名独立复核者对全部六项均确认成立。此前修复报告中的通过结论不覆盖以下执行路径。

本轮是代码审核；未修改生产代码，仅增加本报告和临时合成书籍的可复现探针。既有未提交改动保留。

规范依据：总体方案 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` §4–§9、三阶段说明及存储基准。实现意图是以稳定书籍身份隔离状态，通过先准备后发布的提交链保存语言、消费和同步意图，并给人工操作提供独立、可条件恢复的历史。复审特别检查副本分叉、语言标注和真实候选窗口回调，而非仅检查应用层默认分支。

| 编号 | 问题 | 修复建议 | 当前代码 |
| --- | --- | --- | --- |
| 1 / P1 | Windows 完整 EPUB 副本分叉被未关闭的数据库连接阻断 | 用 `closing` 或 `try/finally` 显式关闭源、目标连接，关闭后才移除副本旧库；失败保留可恢复配套状态 | [book_registry.py:88](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_registry.py:88) |
| 2 / P1 | 新书副本仍可执行原书撤销组，改变新书正式规则 | 把原 `sync_history` 移出活动目录，初始化空历史；历史操作增加书籍身份核验 | [book_registry.py:533](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_registry.py:533) |
| 3 / P2 | 十万行语言标注首次执行即超过历史容量，且同步阻塞 Tk | 历史逐行凭证按块引用，冻结与写回分片，增加取消检查点和逐块保存统计；保留 50 MiB 限额 | [translation_language_annotation.py:70](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/translation_language_annotation.py:70) |
| 4 / P2 | 新语言标注没有清除旧元数据重做分支 | 新标注提交后使此前 metadata redo 失效，同时保留无关单元格历史 | [term_sync_history.py:474](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/term_sync_history.py:474) |
| 5 / P2 | 模式关闭时采用替换候选，丢失同步待办及旧译法 | 采用成功时始终原子登记变更及旧译法；模式开关只决定执行时间 | [glossary_window.py:1432](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/glossary_window.py:1432) |
| 6 / P2 | 真实 UI 候选采用未给正式绑定写入候选/操作关联和来源 | 应用层统一给自定义变换结果补写并核验 candidate_id、实际 operation_id、candidate_adoption 来源 | [glossary_window.py:1419](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/glossary_window.py:1419) |

## 1. 完整 EPUB 副本在 Windows 上分叉失败

总体 §4.1、阶段一 S1-1 要求复制冲突经明确选择后形成独立新书。`_backup_runtime_db_consistent` 使用 `with sqlite3.connect(...)`，但 SQLite 连接上下文退出只提交或回滚事务，不关闭连接。`_fork_epub_identity` 随后在第 539 行立即删除刚备份的源数据库。

完整复制一个已关闭的临时 EPUB 书籍，再执行 `conflict_policy="fork"`，实际抛出 `[WinError 32]`。副本的 `document_state.json` 此时已经移入格式备份目录，分叉不能完成，且副本处于部分准备状态。原书不受该探针修改。

## 2. 新书继承了旧书可执行的撤销历史

总体 §4.1 明确要求新书副本清空原书的撤销引用。当前分叉重建了 book_id、数据库、清单并重置 consistency，却保留原有 `sync_history/term_sync_history.jsonl`。组日志不含可供执行时核验的书籍身份，正式规则又被保留，因此旧组中的完整规则 CAS 仍然可以通过。

为独立验证本项，探针仅在测试进程中替换备份助手，显式关闭连接，排除第 1 项。新副本获得不同 book_id 后，原书组仍可选；实际执行该组撤销，将副本规则 `Alice → New` 改回 `Alice → Old`，返回 `restored_rules=1`。修复连接后，本项仍须单独修复。

```mermaid
flowchart LR
    A[复制 EPUB 映射目录] --> B[选择作为独立新书]
    B --> C[在线备份数据库]
    C --> D{连接是否关闭}
    D -->|当前没有关闭| E[Windows 删除旧库失败]
    D -->|隔离该缺陷后| F[生成新 book_id 和新库]
    F --> G[仍读取原 sync_history]
    G --> H[旧组撤销改变新书规则]
    style E fill:#fff3e0,color:#e65100
    style H fill:#fff3e0,color:#e65100
    style F fill:#bbdefb,color:#0d47a1
```

## 3. 十万行显式语言标注无法完成

总体 §5.6 要求批量标注按块保存、可停止并报告部分提交，逐行历史按块引用；§9.4 规定 Tk 分片与取消预算。真实 UI 在 `main_window.py:3767` 直接调用命令。`annotate_language` 同步遍历全部行并计算摘要，`_write` 再将完整变化列表写入单份准备日志，随后同步逐行改文档并重写完整效果日志。

空历史下，对十万条普通短译文首次标注 `en`，实测约 **1.770 秒**后在准备阶段报“未完成或被待办引用的同步历史已达50MiB”，实际标注 **0 行**。既没有可提交的分块，也没有期间取消检查点。这个结果证明标准十万行操作本身不能完成；时间是本轮单次诊断值，不是三次性能门禁。

## 4. 新标注后仍能重做旧分支

总体 §5.6 明确“新标注清该元数据动作的 redo”。`_annotation_heads` 仅更新同一个根操作的头，不在新 `metadata_annotation` 产生时废弃此前处于 undo 的分支。

复现顺序：第 1 行标注 `en` → 撤销 → 第 2 行新标注 `fr` → 查询重做。旧重做仍存在，实际执行后又把第 1 行标成 `en`，返回写入 1 行。探针对每一步都调用完成凭证提交，因此并非未落盘状态造成的误报。

## 5. 关闭模式采用候选遗漏待办及旧译法

总体 §3、§4.3、§7.1 和阶段三要求关闭模式时仍保存规则变更与同步意图，只暂停执行。真实 UI 的自定义变换只在 `updated.consistency.enabled` 时生成 `PendingSyncChange`，而新建的 BookAliasRule 也没有保存旧译法。

临时书籍已有 `Alice → Old` 且模式关闭。通过 `GlossaryWindow._adopt_candidates_with_receipts` 采用 `New` 后，正式规则及候选回执保存成功，但 `pending_count=0`、`retired_targets=[]`。这次替换没有留下供以后补修使用的可靠旧译法；没有历史机器消费可供反推的人工译文尤其受影响。

## 6. 正式绑定缺少候选采用关联

总体 §7.3 要求正式 binding 保留 candidate_id、operation_id，区分用户采用与旧规则。UI 在第 1419 行构造的规则只有 source、target、language、status；`adopt_candidate` 的自定义 `rule_transform` 分支直接接受该结果，跳过默认分支中的关联和来源写入。

同一真实 UI 探针保存后的正式规则中，`candidate_id=""`、`operation_id=""`、`origin="legacy"`，而候选侧已有成功采用回执。候选文件和正式绑定的关联不完整，来源也错误。应保留实体归属变换，但由统一采用用例保证这些提交后置条件。

```mermaid
flowchart LR
    A[候选窗口采用 New] --> B[候选 intent]
    B --> C[UI 自定义规则变换]
    C --> D{本书模式开启}
    D -->|否| E[跳过待办和旧译法]
    D -->|是| F[记录待办]
    C --> G[正式 binding 缺候选和操作 ID]
    E --> H[候选回执仍成功]
    F --> H
    G --> H
    style E fill:#fff3e0,color:#e65100
    style G fill:#fff3e0,color:#e65100
    style H fill:#bbdefb,color:#0d47a1
```

## 验证及范围

- 全量测试：`2670 passed, 1 failed in 280.14s`。失败项是 `TaskDetailChunkBoundaryTests::test_exactly_chunk_size_loads_in_one_batch`，失败发生在 `tk.Tk()` 初始化，提示不能读取 `ttk/classicTheme.tcl`；该项独立重跑 `1 passed in 0.35s`。本轮不将它列为已确认产品缺陷，也不把首次全量运行写成全部通过。
- Ruff check 通过；format 检查 293 个文件通过；Pyright 为 0 errors、0 warnings；`git diff --check` 通过，仅有行尾转换提示。
- 六项均由两名独立复核者确认；本轮新增探针只操作系统临时目录中的合成书籍，不读取或改写用户书籍。
- 生产性能基准没有在本轮重新执行。此前六进程数据与 35 组真实 GUI、在线 API、实际 autosave 心跳材料各有独立验证边界，不能用本轮探针或通过的单元测试替代。

复现脚本：[reproduce.py](C:/Users/Administrator/Desktop/AI-translater-1.6/docs/verification/term_contract_reaudit_2026_12_05/reproduce.py)。原始输出：[results.jsonl](C:/Users/Administrator/Desktop/AI-translater-1.6/docs/verification/term_contract_reaudit_2026_12_05/results.jsonl)。

```powershell
$env:PYTHONIOENCODING='utf-8'
.venv/Scripts/python.exe docs/verification/term_contract_reaudit_2026_12_05/reproduce.py
.venv/Scripts/python.exe -m pytest -q --tb=short
.venv/Scripts/python.exe -m pytest -q tests/test_p2_4_large_lists.py::TaskDetailChunkBoundaryTests::test_exactly_chunk_size_loads_in_one_batch --tb=short
.venv/Scripts/python.exe -m ruff check src tests docs/benchmarks
.venv/Scripts/python.exe -m ruff format --check src tests docs/benchmarks
.venv/Scripts/python.exe -m pyright
```
