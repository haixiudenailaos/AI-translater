# 术语一致性当前工作区审核（2026-12-06）

以总体方案 §4–§9 为行为契约，对照三个阶段说明、存储基准及两份历史实验脚本检查当前工作区实现，包括未跟踪的新模块。已有修复报告只作为线索，不替代代码证据。本轮未修改实现、未调用在线 API、未重新执行十万行性能基准，也未完成全部 GUI 场景验收。

实现意图：贯通稳定书籍身份、增量消费保存、翻译补修、人工学习和条件撤销，同时保留故障恢复依据。

## 确认问题

三项均经两位独立复核者确认。

| 编号 | 问题 | 建议 | 代码位置 |
| --- | --- | --- | --- |
| 1 | **P1：恢复旧备份后正文与侧车不配套，仍报告成功。** 默认备份只收集词表、数据库、清单、候选和历史，发布也不恢复 TXT、剪贴板或 EPUB 正文。备份后正文发生变化时，恢复旧数据库/清单后，主窗口继续使用当前正文；随后保存凭证核验失败，增强处理继续被阻断，但界面仍依据 `result.restored` 提示成功。违反总体 §4.5 的配套恢复与成功校验要求。 | 备份明确声明恢复范围，提供同代正文；恢复前预览当前正文差异并取得选择。成功条件必须包含实际正文、数据库与清单配套核验。若副本缺少配套正文，应拒绝完整恢复或明确执行经确认的差异导入，保留当前版本。 | `src/application/book_format_migration.py:156–175,380–407`；`src/ui/main_window.py:4566–4582` |
| 2 | **P2：恢复入口固定选择首个备份，其他版本不可选择。** `inspect_recovery()` 按目录名字典序返回，界面直接取 `previews[0]`，没有备份列表选择或正文/规则差异预览。多个有效版本存在时，用户无法恢复指定版本；创建恢复快照后，目录名顺序还会改变下一次固定选择对象。违反总体 §4.5、S1-8 的列出、比较并选择要求。 | 提供备份选择列表，展示时间、范围及正文/规则差异；用户选定后重新核验该备份再发布。 | `src/ui/main_window.py:4526–4539`；`src/application/book_format_migration.py:292` |
| 3 | **P1：正式入口在阶段验收未完成时注入 FULL。** `main.py` 无条件设置 FULL，注释宣称三个阶段已通过门禁。阶段三 §5 明确全部35组场景及端到端材料通过后才升 FULL；最新12月6日修复记录仍列出真实 GUI、在线 API、实际 Tk 自动保存压力待验收。当前启动已允许完整增强能力，发行门禁不能发挥约束。此项是发布契约问题，不等于断言所有增强功能均有运行错误。 | 将正式发行能力保持在已验收级别；开发验证通过显式依赖注入使用 FULL，补齐阶段退出证据后再提升正式能力。 | `main.py:34–37`；阶段三说明 §5；`docs/TERM_CONSISTENCY_CURRENT_AUDIT_REPAIRS_2026-12-06.md` 验收边界 |

## 复现与验证

问题1使用独立临时剪贴板书籍调用真实 `BookRegistry`、`TranslationDocument`、`BookSaveCoordinator`、`BookFormatMigration`：

1. 保存正文 `old` 及其元数据/清单，创建默认备份。
2. 人工修改为 `new`，成功保存，关闭保存协调器。
3. 调用 `restore_backup`，重新创建协调器并对实际正文调用 `reconcile_reopen`。

实际结果：`restore_reported_success=True`，`body_after_restore='new'`，`reopen_verified=False`，诊断为正文与完成清单不一致。备份中没有正文文件。临时目录随实验结束删除。

业务链：

```mermaid
flowchart LR
  A[保存旧正文并备份] --> B[编辑并保存新正文]
  B --> C[恢复旧数据库和清单]
  C --> D[当前正文保持新版本]
  D --> E[重开核验失败]
  C --> F[恢复入口仍提示成功]
  classDef normal fill:#bbdefb,color:#0d47a1,stroke:#0d47a1;
  classDef error fill:#fff3e0,color:#a63c00,stroke:#a63c00;
  class A,B normal;
  class C,D,E,F error;
```

技术链：

```mermaid
sequenceDiagram
  participant UI as 恢复入口
  participant Migration as BookFormatMigration
  participant Save as BookSaveCoordinator
  UI->>Migration: restore_backup(固定首个备份)
  Migration->>Migration: 发布旧数据库、清单、规则
  Migration-->>UI: restored=True
  UI->>Save: 使用当前正文重新核验
  Save-->>UI: recovery_error
  UI->>UI: 仍按 restored 显示成功
```

本轮运行：

```text
.venv\Scripts\python.exe -m pytest tests/test_term_current_audit_repairs.py tests/test_term_sync_undo_integration.py tests/test_term_storage_recovery.py tests/test_translation_language_annotation.py -q --disable-warnings
89 passed in 15.08s
```

此结果仅代表这四个文件的现有回归通过。未重跑全量测试、Ruff/Pyright、性能门禁和真实 GUI/在线请求，不能据此宣布三个阶段全部验收通过。
