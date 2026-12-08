# 术语一致性第二轮代码审核（2026-12-07）

结论：按总体方案 §4–§9、阶段一至阶段三说明及存储基准文档审核当前工作区，未发现 P0/P1 问题；新增 3 项 P2、1 项 P3。上一轮审核（[TERM_CONSISTENCY_CODE_REVIEW_2026-12-07.md](TERM_CONSISTENCY_CODE_REVIEW_2026-12-07.md)）确认的 3 项修复仍在位。正式入口 [main.py:36](../main.py#L36) 仍为 `STORAGE_PREVIEW`，本轮结论不构成发布验收。

本轮只新增审核材料，未修改业务源码。工作区未提交实现、测试与文档均作为审核对象。

## 1. 审核范围与方法

- 文档：总体方案 §4/§5/§6/§7/§8/§9；阶段一（身份、格式、SQLite、迁移、占用、恢复 UI）；阶段二（翻译约束、消费链、补修、S2-8）；阶段三（人工学习、AI 编辑、候选 schema 2、撤销恢复）；存储/历史/规范片段基准。
- 代码：`src/domain/book_consistency.py`、`book_glossary.py`、`term_candidate.py`；`src/application/book_state_mutation.py`、`book_glossary_store.py`、`book_save_coordinator.py`、`document_state_store.py`、`term_consistency.py`、`term_rule_changes.py`、`term_sync_history.py`、`candidate_confirmation.py`、`translation_language_annotation.py`、`book_format_migration.py`；`src/infrastructure/book_runtime_store.py`；`src/ui/main_window.py`、`glossary_window.py`、`translation_controller.py`、`settings_window.py`；`main.py`。
- 方法：契约逐条对照代码路径；关键路径用真实应用函数在临时目录复现；运行术语核心回归。未启动 Tk、未调用在线 API。

## 2. 发现问题

### P2-1 词表“更新术语”修改原文/目标语言时不会替换旧绑定

位置：[glossary_window.py:2198](../src/ui/glossary_window.py#L2198)（`update_term`）、[glossary_window.py:1996](../src/ui/glossary_window.py#L1996)（`_upsert_book_rule`）。

`update_term` 记录 `original_key`，并按新 key 做冲突检查（第 2215–2227 行），说明允许改写原文/语言；但提交时只调用 `_upsert_book_rule(rule, ...)`。该函数仅替换 `item.key == rule.key` 的规则；新 key 在文档中不存在时，按 label 归并或新建实体追加，**原 key 的规则从不删除**。复现（真实函数、无 Tk）：

```text
[("Alice", "A", "auto", ()), ("Alicia", "A", "auto", ())]
```

把 `Alice` 改成 `Alicia` 后，本书同时保留两条绑定。

影响：旧规则继续参与注入与同步计划，用户看到“更新”变成“新增”；由于旧 key 仍在文档中，`prepare_rule_transition` 也不会把它识别为 `removed`，无法按 §7.1 建立“仅向后生效”策略。违反 §7.1“已采用规则在术语页继续编辑；保存后按下表区分是否同步”。

修复建议：当 `rule.key != original_key` 时，在同一 `mutate` 内先 `_delete_book_rule(*original_key)` 再 upsert；或在 `_upsert_book_rule` 增加 `replace_key` 参数，在同一文档发布中完成撤除与新增，并让 `prepare_rule_transition` 看到真实的 old/new 有效规则差异。

### P2-2 “设为本书术语”覆盖全局规则时未继承匹配方式与允许译法

位置：[main_window.py:5003](../src/ui/main_window.py#L5003)（`set_selected_book_term`）、[book_state_mutation.py:173](../src/application/book_state_mutation.py#L173)（`upsert_alias_rule` 新建分支）。

该入口只用 `store.load()` 在**本书**实体中查找 `before`（第 5059 行），从不读取全局/父语言有效规则；随后 `merge_term_change` 未传 `match_mode`/`variants`（第 5081–5089 行）。新建分支默认 `TargetMatchMode.AUTO`、空 `target_variants`（第 173–184 行）。

影响：若有效规则来自全局 `Alice → 艾丽斯 / WORD` 且带批准变体，用户对本书执行“设为本书术语”后得到 `Alice → 新 / AUTO` 且无变体。后续匹配范围与注入内容被静默改变，批准变体不再视为合规，可能产生额外修补/重译与误匹配。违反 §4.2 第 144 行“只有全局规则或父语言规则 → 复制必要匹配配置，创建本书当前语言的确认绑定”。上一轮已修复人工正文学习入口（[main_window.py:1400](../src/ui/main_window.py#L1400) 起显式传入 `match_mode` 与 `variants`），本入口属同一类缺陷的遗漏。

修复建议：用 `rule_catalog(global_rules, book)` + `select_glossary_rules(..., language)` 取有效旧规则，创建覆盖时传 `match_mode` 与保留的批准变体；若全局目标与新值相同，直接提示“已采用”而不创建冗余覆盖。

### P2-3 规则整体替换丢失 `retired_targets`，候选采用重置用户匹配方式

位置：[glossary_window.py:2055](../src/ui/glossary_window.py#L2055)（替换分支）、[glossary_window.py:1470](../src/ui/glossary_window.py#L1470)（候选采用 transform）、[glossary_window.py:1892](../src/ui/glossary_window.py#L1892)（`_edited_book_rule`）、[candidate_confirmation.py:261](../src/application/candidate_confirmation.py#L261)。

- `_upsert_book_rule` 对同 key 规则做整体替换，不复用旧规则的 `retired_targets`；`_edited_book_rule` 构造的规则也不携带该字段。复现：旧规则 `retired_targets=("艾丽丝",)`，经一次替换后变为 `retired: ()`。
- 候选采用的 `transform` 构造 `BookAliasRule` 时未设置 `target_match_mode`（第 1478–1484 行）；`adopt_candidate` 虽在 261–290 行保留了变体与弃用写法，但没有恢复 `match_mode`，既有本书 `WORD/SUBSTRING` 规则会被重置为 `AUTO`。

影响：`retired_targets` 是 §5.4“旧译法到新译法”候选片段的来源；编辑一次规则后，旧译法从候选集合消失，只能整行重译或进入人工复核，增加费用并降低命中率。候选采用重置匹配方式则改变后续合规判定，与 §7.1“收紧/放宽匹配条件应按用户实际变更处理”不一致。

修复建议：`_upsert_book_rule` 替换时合并旧 `retired_targets`（并保留 `candidate_id`/`operation_id` 以维持回执关联）；候选采用 transform 从现有本书规则或有效继承规则复制 `target_match_mode`。上一轮已确保人工学习保留变体与模式，本项补齐其余入口。

### P3-1 `apply_plan_patches` 统计单位不一致

位置：[term_consistency.py:693](../src/application/term_consistency.py#L693)、[term_consistency_coordinator.py:159](../src/application/term_consistency_coordinator.py#L159)。

`applied` 每行最多加 1，而 `skipped`/`conflicts` 按片段累加；协调器消息却统一显示“已修补 N 行；跳过 N 行；冲突 N 行”。一行含两个冲突片段时会显示“冲突 2 行”。当前生产 UI 走 `prepare_term_patches` 的同类路径（[main_window.py:6500](../src/ui/main_window.py#L6500) 附近按行汇总），`Coordinator.execute` 未被生产调用，因此影响低；但它属于 §9.1 应用层 API，建议统一为“片段”字段或拆分 `applied_patches`/`applied_rows`。

## 3. 已核验的关键契约

| 契约 | 代码证据 | 结果 |
| --- | --- | --- |
| 版本：词表 schema 2、候选 schema 2（读 1/2）、运行库 4、项目 3、清单 1 | [book_glossary.py:32](../src/domain/book_glossary.py#L32)、[term_candidate.py:18](../src/domain/term_candidate.py#L18)、[book_runtime_store.py:51](../src/infrastructure/book_runtime_store.py#L51)、[project_repository.py:36](../src/infrastructure/project_repository.py#L36)、[document_state_store.py:28](../src/application/document_state_store.py#L28) | 一致 |
| 发行门禁仍为预览 | [main.py:36](../main.py#L36) | 一致 |
| 人工学习继承有效规则 `match_mode`/变体（上轮修复） | [main_window.py:1400](../src/ui/main_window.py#L1400) | 在位 |
| 一致性状态字段、执行/元数据修订分离 | [book_consistency.py](../src/domain/book_consistency.py)、[book_glossary.py:345](../src/domain/book_glossary.py#L345) | 一致 |
| JSON/SQLite 原子提交顺序、CAS、pending 溢出引用 | [book_state_mutation.py](../src/application/book_state_mutation.py)、[term_pending_overflow.py](../src/application/term_pending_overflow.py) | 一致 |
| 保存协议：清单/凭证/正文/数据库顺序与失败语义 | [document_state_store.py](../src/application/document_state_store.py)、[book_save_coordinator.py](../src/application/book_save_coordinator.py)、[autosave.py](../src/application/autosave.py) | 一致 |
| 能力门禁：不支持注入时不派发正文/补修 | [translation_protocol_capabilities.py](../src/application/translation_protocol_capabilities.py)、[translation_controller.py:400](../src/ui/translation_controller.py#L400) | 一致 |
| 原文坐标、NFC/casefold 映射、幂等与歧义待核 | [term_consistency.py](../src/application/term_consistency.py)、[term_patch_application.py](../src/application/term_patch_application.py) | 一致 |
| 未知语言行、未译行、人工行处理 | [term_consistency.py](../src/application/term_consistency.py) | 一致 |
| S2-8 语言标注/撤销/消费失效 | [translation_language_annotation.py](../src/application/translation_language_annotation.py)、[book_runtime_store.py:826](../src/infrastructure/book_runtime_store.py#L826) | 一致 |
| 候选 schema 2、intent→提交→回执、同操作幂等 | [candidate_confirmation.py](../src/application/candidate_confirmation.py)、[term_candidate.py:637](../src/domain/term_candidate.py#L637) | 一致 |
| 组撤销与同值编辑不破坏撤销链 | [cell_edit_stack.py](../src/application/cell_edit_stack.py)、[main_window.py:1224](../src/ui/main_window.py#L1224) | 一致 |
| 恢复旧备份合并费用尝试凭证、GC 有界清理 | [book_format_migration.py:700](../src/application/book_format_migration.py#L700)、[book_runtime_store.py:1947](../src/infrastructure/book_runtime_store.py#L1947) | 一致（上轮修复） |

## 4. 回归与基准

术语核心回归（本轮执行）：

```powershell
.venv/Scripts/python.exe -m pytest tests/test_term_consistency_phase1.py tests/test_term_consistency_planning.py tests/test_translation_language_annotation.py tests/test_term_sync_undo_integration.py tests/test_candidate_schema_migration.py tests/test_term_review_fixes_2026_12_07.py -q
```

结果：`140 passed in 18.98s`。

delta 存储基准（单次，命令 `docs/benchmarks/term_storage_delta_benchmark_2026_12_03.py --case 1000_changing`）：

| 指标 | 本轮值 | 基准文档 §3 记录 |
| --- | --- | --- |
| 增量 100 行中位 / p95 ms | 14.776 / 18.855 | 15.414 / 53.739（三次最差） |
| 主库 / WAL 峰值 MiB | 28.875 / 33.303 | 28.875 / 33.303 |
| 主库+WAL 峰值 MiB | 61.143 | 61.143 |
| GC 后快照 / 最大深度 | 9008 / 31 | 9008 / 31 |
| 进程峰值 MiB | 28.973 | 28.242（三次最差） |

与基准文档同环境同量级，未接近 256/384/512 MiB 容量门限。本轮未重复全量 pytest（上轮记录 2873 passed）、Pyright/Ruff 与完整生产历史基准；上述通过结果不覆盖本轮四项新发现的反例。

## 5. 遗留观察与验收边界

- §4.3.1“本书改词后与尚未观察的全局变化合并进同一 pending”：沿用上轮定性保留项；当前实现不提前推进基线掩盖差异，重开可补观察，未在本轮重复计为缺陷。
- 35 项 GUI 场景、在线 API 真实计费、自动保存压力/崩溃恢复未在本轮自动化覆盖，仍属发布验收前置项。
- `TermConsistencyCoordinator.execute/should_dispatch` 未被生产 UI 调用；生产走 `prepare_term_patches` 与 `main_window` 的组合路径。建议在文档登记职责分工或删除死代码，避免两套统计/幂等语义漂移。

## 6. 建议修复顺序

1. P2-1：先修“更新术语”残留旧绑定，避免规则事实与用户意图分叉。
2. P2-2：补“设为本书术语”的有效规则继承，防止匹配语义静默变化。
3. P2-3：补规则替换/候选采用的 `retired_targets` 与 `match_mode` 保留。
4. P3-1：统一片段修补统计单位。

建议为以上四项各补一条回归：改名后仅保留一条绑定且旧 key 进入撤除保护；全局 `WORD` 规则下“设为本书术语”仍为 `WORD` 且变体保留；规则编辑后 `retired_targets` 仍在；候选采用不改变既有 `match_mode`。
