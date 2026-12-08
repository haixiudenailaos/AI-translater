# 术语一致性指导文档审核问题修复记录

日期：2026-12-06。依据总体方案 §4–§9，以及 S1/S2/S3 和存储预算文档。本轮范围为前次指导文档审核的 4 项问题与用户追加 F1–F5，共 9 项；在原有工作区修改上继续完成，未重置其他开发内容。

## 修复结果

| 编号 | 问题与修复后的行为 | 主要实现 |
| --- | --- | --- |
| R1 | 普通词表、候选、项目保存均先登记目标精确摘要，再发布文件及按制品区分的凭证；加载拒绝已发布文件的 schema 回落、同 schema 外部改写及缺失。中断只补发与准备摘要完全一致的文件，不能把任意外部内容重新合法化。 | `format_receipts.py`、`book_glossary_store.py`、`candidate_store.py`、`project_repository.py` |
| R2 | 取消检查覆盖冻结摘要、缓存历史证据回放、源码/译文匹配和最终分类；主窗口在旧 worker 真正退出前不允许启动重叠任务。历史续做按持久化检查点验证，不依赖取消函数固定调用次数。 | `term_cancellation.py`、`term_history_plan.py`、`term_consistency.py`、`term_scoped_check.py`、`glossary_matching.py`、`main_window.py` |
| R3 | 新采用回执可确认同候选、同语言、已提交且版本较旧的书籍侧回执已被取代，清理旧回执，同时保留最新草稿与新采用结果；清理重复运行幂等。 | `candidate_confirmation.py` |
| R4 | Tk 路径分批冻结输入，后台准备、压缩、持久化日志及校验权限；正文每回调最多 100 次修改并设约 8ms 时间预算。实际效果另行发布；停止、普通编辑、模式或权限变化阻止后续写入。 | `term_patch_application.py`、`main_window.py`、`term_sync_history.py` |
| F1 | 数据库提交后的策略释放异常转为“待恢复”，不再把已成功的正文/元数据保存误报为失败，完成清单仍可发布。下一次保存、重开及维护按 `save_commit` 核对旧准备 token：已提交则完成，未提交且无当前发布者则回收；新策略不会被旧释放操作覆盖。 | `book_save_coordinator.py`、`book_runtime_store.py`、`autosave.py`、`main_window.py` |
| F2 | 执行摘要只包含 confirmed 规则的执行投影，pending 值与备注变化不提升文档执行版本、不触发快照准备；pending 转 confirmed 或 confirmed 撤除仍改变摘要。 | `book_glossary.py` |
| F3 | 词表新增/确认显式写 `user_confirmed`，词表改写写 `user_edit`，持久化候选采用保留 `candidate_adoption`；加载旧数据继续保守保留 `legacy`。 | `glossary_window.py` |
| F4 | 语言标注先检查预期 metadata_revision，再判断是否同值或可跳过；版本过期同值操作计入冲突，版本相同的同值操作仍不增加修订。 | `translation_document.py` |
| F5 | 先提交书籍 `open_runs`，再预约付费尝试；普通失败退还未启动尝试并清理运行，进程中断留下可核验的 open_run，随后不会凭空重复请求。 | `main_window.py` |

R1 同时补齐显式恢复：先验证备份结构、schema 和书籍身份，再保留隔离副本并发布恢复字节及新凭证；候选确认失败补偿同时恢复原文件和凭证。完整书籍恢复清除已被恢复结果取代的准备凭证，恢复失败时则从快照还原原准备凭证。

书籍完整备份并不包含外部 `projects/<id>.json` 时，恢复后从恢复前快照保留该未恢复制品的既有发布凭证，避免将仍然有效的新项目误报为回退。凭证来源是恢复前持久化证据，不按当前项目字节重新计算并接受外部改写；合并/登记失败仍回滚原书籍、凭证和准备文件。

R4 同时补齐部分写回后进程退出：日志将 `planned_propagated_rows` 与实际 `propagated_rows` 分开，并纳入既有分块及容量预算。重开按 SQLite 中的正文双摘要、语言和修订证明逐行执行前缀；支持同一行多个术语组，以及有完整修订链的早期准备日志。未执行后缀不进入撤销效果；后续普通编辑、ABA 或未保存内存不能被冒认为已落盘修补。修补收尾期间撤销会先取消并等待效果日志完成，避免互相覆盖。

```mermaid
flowchart LR
    A[保存准备精确摘要] --> B[原子发布制品]
    B --> C[发布该制品凭证]
    B -->|此处中断| D[重开比对准备摘要]
    D -->|完全一致| C
    D -->|不一致| E[保留文件并进入恢复]
    C --> F[正文与元数据保存完成]
    F --> G{策略释放成功}
    G -->|失败| H[保存成功且保留待恢复 token]
    H --> I[下次保存或维护按 save_commit 恢复回收]
    classDef normal fill:#bbdefb,color:#0d47a1,stroke:#1565c0;
    classDef guard fill:#c8e6c9,color:#1a5e20,stroke:#2e7d32;
    classDef pending fill:#fff3e0,color:#8a3600,stroke:#ef6c00;
    class A,B,F normal;
    class C,D,I guard;
    class E,H pending;
```

```mermaid
sequenceDiagram
    participant UI as Tk 事件循环
    participant Worker as 后台任务
    participant History as 同步历史
    participant DB as 保存后的 SQLite
    UI->>UI: 分批冻结输入
    UI->>Worker: 提交冻结输入
    Worker->>History: 原子准备完整修补意图
    Worker-->>UI: 返回可执行操作
    loop 有界正文片段
        Worker->>Worker: 检查最新规则及权限
        Worker-->>UI: 允许下一批
        UI->>UI: 校验行版本并写回最多 100 次
    end
    UI->>Worker: 返回实际执行集合
    Worker->>History: 发布实际效果
    UI->>DB: 正文自动保存后提交元数据
    Note over History,DB: 若中途退出，按落盘摘要与修订证明实际执行前缀
```

## 回归与门禁

新增测试文件：

- `tests/test_term_guidance_repairs_2026_12_06.py`：16 项，覆盖 9 项修复的主要持久化、取消、分批调度与进程退出边界。
- `tests/test_term_publication_recovery_2026_12_06.py`：12 项，覆盖候选回退、恢复验证、补偿及整书准备凭证处理。
- `tests/test_term_project_publication_2026_12_06.py`：5 项，覆盖项目回退、日常发布中断、删除恢复及其他制品凭证保留。
- `tests/test_term_patch_crash_recovery_2026_12_06.py`：9 项，覆盖部分写回落盘、同一行多组、早期日志兼容、后续编辑及未保存内存。
- `tests/test_term_restore_external_publication_2026_12_06.py`：3 项，覆盖整书恢复时未恢复的外部项目凭证保留、外部篡改仍被拒绝、合并失败完整补偿。

两位独立复核者重新检查实现，并针对恢复边界补充修复和回归。既有测试中“发布后外部降级仍可升级”的样本改为真正未登记的旧文件；固定取消调用数改为实际持久化检查点；UI 测试改为泵送真实异步调度；准备日志与实际效果日志分别批写，相关旧次数断言据此更新。

最终代码验证（Windows 10 build 19045、Python 3.14.5）：

| 验证 | 结果 |
| --- | --- |
| `python -m pytest -q --disable-warnings --maxfail=20` | **2845 passed，372.78 秒**；配置本机 Tcl/Tk 库路径后运行 |
| Pyright 1.1.414，仓库配置范围 | **0 errors、0 warnings、0 informations**；142 个源码文件 |
| Ruff 0.6.9 `check src tests docs/benchmarks` | **通过** |
| Ruff 0.6.9 `format --check src tests docs/benchmarks` | **通过，312 个文件已符合** |
| `git diff --check` | **通过**；仅有既存 LF/CRLF 提示 |
| 生产后端基准 | **单次预算通过**，详情见下一节 |

相对前次 2800 项基线新增 45 项回归。第一次完整复跑的 3 项失败已关闭：保留早期 schema-2 最终采用回执省略 status 的兼容（显式 prepared/intent 仍不当作成功）；旧迁移备份篡改测试先走显式合法恢复再验证坏备份被拒绝；日志次数断言涵盖意图与实际效果两次批量发布。上表为这些调整及整书外部凭证修复完成后的最终全量结果。

9 项代码问题及本轮发现的相关恢复边界已完成修复。该结论不表示下文列出的人工与生产验收已经完成。

## 单次生产后端基准

```powershell
python docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```

本轮运行 1 次，未与全量测试同时运行：100,000 行、1000 条规则、10,000 次派发、500 次初建存储事务（最多 200 行/事务），313 full / 9687 delta，最大深度 31，完整核验 10,000 个历史节点。

| 指标 | 本轮单次结果 |
| --- | --- |
| 后端初建 | 54.196 秒 |
| 完整历史计划 | 15.561 秒；历史 13.361 秒、冻结 0.800 秒、匹配 1.385 秒 |
| 增量 100 行保存，100 次 | p95 51.986ms；最大 79.454ms |
| OS 进程峰值 | 124.828MiB |
| 主库 / 物理 WAL / 活动 WAL | 74.455 / 58.996 / 12.030MiB |
| 值编码次数 / 初建快照数 | 10,999 / 10,000 |
| 脚本预算判据 | `performance_budget_pass=true` |

该次脚本未启用 `--write-body-each-commit`，首次正文输出不计入初建；不能据此宣称真实 TXT/EPUB 写出或 Tk autosave 达标。历史样本为脚本默认 `10_percent_old_5_percent_human`。

## 验收边界

本轮分批调度测试使用真实后台线程、持久化组件及测试事件泵，验证日志不在主线程准备和单回调写入上限。约 8ms 是代码调度预算，不是最慢真实 Tk 回调的实测保证。

尚未执行：真实 35 组 GUI 录制、在线协议与计费、实际 Tk autosave 心跳、参考机三次基准中位数及长期压力全套验收。自动测试及单次后端样本不能替代这些验收，阶段发行门禁仍按总体方案执行。

前次 `docs/verification/term_guidance_review_2026_12_06/audit_probe.py` 刻意断言旧缺陷，作为历史复现证据保留；修复后的门禁使用正式回归测试，不再将该旧探针作为通过条件。

## 本轮证据文件

- [完整测试输出](verification/term_guidance_repairs_2026_12_06/pytest.txt)
- [Pyright 诊断](verification/term_guidance_repairs_2026_12_06/pyright.json)
- [Ruff 检查](verification/term_guidance_repairs_2026_12_06/ruff_check.txt)、[格式检查](verification/term_guidance_repairs_2026_12_06/ruff_format.txt)、[版本](verification/term_guidance_repairs_2026_12_06/ruff_version.txt)
- [生产基准结果](verification/term_guidance_repairs_2026_12_06/production_benchmark.json)、[完整输出](verification/term_guidance_repairs_2026_12_06/production_benchmark.jsonl)
