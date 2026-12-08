# 术语一致性代码审核修复记录（2026-12-04）

对应 [本次代码审核的 10 项发现](TERM_CONSISTENCY_CODE_AUDIT_2026-12-04.md)。本轮按用户“修复全部”指令修复生产调用链，并补充组合操作和失败注入回归。总体方案仍是唯一权威；本记录说明实现和验证结果，不修改设计契约。

## 逐项修复

| 原编号 | 修复结果 | 关键实现与回归证据 |
| --- | --- | --- |
| 1 自动保存与自身占用冲突 | 已修复 | TXT/EPUB lazy writer 借用主窗口持有的实际有效 lease；独立调用仍正常获取占用。相同 owner 不能绕过独占检查，嵌套申请失败不损坏原注册。 |
| 2 Ctrl+S 绕过占用及同代提交 | 已修复 | 生产控制器的同步、异步保存统一委托主窗口保存协调器；关闭自动保存时仍允许显式保存。实际输出占用冲突时拒绝覆盖；正文、行元数据和消费记录完整成功后清脏。另存路径登记失败保留失败状态和重试路径。 |
| 3 词表窗口覆盖过期整份状态 | 已修复 | `BookStateMutation` 在最新文档上应用字段变更。保留并发的模式、pending、open_runs；缓存规则与最新规则冲突时拒绝旧编辑并提示刷新。 |
| 4 全局变化丢失旧有效规则与撤除保护 | 已修复 | 使用持久化的完整规则目录快照比较真实语言继承结果。删除具体语言或同键书籍覆盖时，为既有已知语言行建立撤除保护，并保留旧译法待办。全局先变化、随后编辑无关书籍规则，也会先消费旧基线；缺失旧快照时保持旧基线并暂停。候选、人工学习和外部导入不再用仅含书籍规则的快照覆盖完整观察引用。 |
| 5 备份恢复未验证引用闭包及占用 | 已修复 | 默认备份包括一致 SQLite 在线副本、清单、词表、历史、候选和上一有效词表。恢复前在临时库检查摘要、身份、UUID、保存凭证、SQLite 完整性、消费/批次快照引用及保护/历史引用；获得实际资源独占权限后发布，发布校验失败回退当前快照。备份中不存在的候选及上一有效词表会清除，避免残留新回执。UI 停止翻译/计划、保存编辑并关闭旧运行库；另存后使用实际输出路径，取消的计划解除 busy，恢复后保持增强任务暂停。 |
| 6 消费冻结失败被误报成功 | 已修复 | 冻结异常进入 `metadata_error`；正文可单独成功，但元数据状态失败、dirty 和消费缓冲保留，持久化全文待核并暂停增强任务。同步 flush 也处理完整回执，修复后可以重试。 |
| 7 单元格撤销未恢复元数据 | 已修复 | 命令记录完整前后行语义和两端版本。条件恢复语言、来源、人工标记及原/译文，版本持续递增。交错多行的连续撤销/重做查找最近同一行命令；只有完整语义和可信版本边相接才推进回执，外部同值 ABA 不会被当作本地链。 |
| 8 自动补修跳过稀疏 API 重译 | 已修复 | 明确区分已授权自动续行与普通免费复检。正常翻译完成、显式规则变化、启用模式等授权触发可以进入原有预算/协议/凭证检查及稀疏派发；普通保存、重开和免费复检不产生自动付费。免费计划繁忙时按书籍/文档身份去重重排授权请求，切书或暂停后不延续旧授权。 |
| 9 pending 超限丢失恢复关联 | 已修复 | 保留已有组、日志、旧译法及尝试记录；可安全收敛的新增无明细意图合并为全文待核，无法保留引用的超限变更明确拒绝提交。历史按最新回执保留最近 200 项及待办引用组、未完成记录和逆操作依赖；解除引用后可回收。 |
| 10 候选 UI 重试不幂等 | 已修复 | 根据候选、语言、草稿版本与译法摘要复用书籍回执、候选回执或 intent 的操作 ID。相同草稿值和来源不增加版本。规则已提交而候选回执失败时只补候选；`already_adopted` 还核验当前正式规则。实际 UI 草稿保存→采用→回执失败→再次点击的回归确认复用同一操作。 |

## 保存与失败处理

```mermaid
flowchart TD
    A[编辑或显式保存] --> B[获取实际书籍及输出占用]
    B --> C[冻结同代正文 行元数据 消费]
    C --> D[worker 借用有效占用写正文]
    D --> E[提交 SQLite 与文档清单]
    E --> F[发布另存路径和完整保存回执]
    F --> G[确认消费并清脏]
    C -->|冻结失败| H[保留 dirty 和待核]
    E -->|提交失败| H
    F -->|登记失败| H
    H --> I[保留状态并允许重试]
    classDef ok fill:#bbdefb,color:#0d47a1,stroke:#0d47a1;
    classDef retry fill:#fff3e0,color:#e65100,stroke:#e65100;
    class A,B,C,D,E,F,G ok;
    class H,I retry;
```

## 规则变化与恢复

```mermaid
flowchart TD
    A[规则编辑或全局观察] --> B[读取持久旧有效目录与最新书籍状态]
    B --> C[比较语言继承并准备保护块和 pending]
    C --> D[统一提交规则 状态 观察引用]
    E[恢复备份] --> F[校验文件 数据库及引用闭包]
    F --> G[独占资源并备份当前状态]
    G --> H[发布并再次验证]
    H -->|成功| I[重新绑定运行库并保持增强工作暂停]
    H -->|失败| J[从当前快照回退并报告失败]
    classDef commit fill:#c8e6c9,color:#1a5e20,stroke:#1a5e20;
    classDef guard fill:#fff3e0,color:#e65100,stroke:#e65100;
    class A,B,C,D,E,F,G,H,I commit;
    class J guard;
```

## 验证

- 两名独立验证者分别复核全部 10 项；反馈的全局观察基线、真实候选 UI 重试、交错撤销、历史根保留、繁忙时授权接续、缺失候选恢复以及悬空消费快照场景均已补齐并复核。
- 最终重点回归：`test_term_audit_regressions.py`、`test_term_review_repairs.py`、`test_term_sync_undo_integration.py`、`test_translation_language_annotation.py`，**133 passed，36.33s**。
- 恢复重点复核：新增审核回归及 `test_term_storage_recovery.py`，**38 passed，24.03s**；其后新增的恢复 UI 实际另存路径/计划取消回归另行通过，并纳入上述 133 项。
- Ruff check 通过；Ruff format check：**295 files already formatted**；Pyright：**0 errors, 0 warnings**。
- 全量 pytest：**2491 passed, 1 deselected，258.31s**。本轮最后追加的恢复 UI 实际另存路径/计划取消单项在全量收集后加入，另行通过，并由最终 133 项重点回归覆盖；上述计数不将两次运行相加。
- `git diff --check` 通过。

最终重点命令：

```powershell
.venv\Scripts\python.exe -m pytest -q tests/test_term_audit_regressions.py tests/test_term_review_repairs.py tests/test_term_sync_undo_integration.py tests/test_translation_language_annotation.py
.venv\Scripts\python.exe -m pytest -q --deselect tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_render_generation_cancels_stale_chunks
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m ruff format --check .
.venv\Scripts\python.exe -m pyright
```

## 边界

1. 延续审核轮的单项排除：`GlossaryIndexTests::test_render_generation_cancels_stale_chunks`，既有 Tcl `scrlbar.tcl` 环境问题；不得将结果写成零排除全量通过。
2. 本轮没有运行在线付费 API、完整 35 组真实 GUI 验收或十万行生产性能门禁。已有基准文档及独立实验不能替代修改后这些链路的端到端验收。
3. 引用不完整的旧备份保留原文件并明确拒绝完整恢复；不会用空库或当前规则填补缺失历史。超限且无法无损保留引用的规则修改也会明确拒绝，原状态保留。
4. 保留工作区原有修改及未跟踪文件；本轮未提交 Git commit，未改动七份设计/基准依据。
