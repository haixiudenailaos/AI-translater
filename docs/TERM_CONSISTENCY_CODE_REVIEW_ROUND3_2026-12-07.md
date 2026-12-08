# 术语一致性第三轮代码审核（2026-12-07）

结论：按总体方案 §4–§9、阶段一至阶段三说明及存储基准审核当前工作区，未发现 P0/P1。确认 **4 项 P2、1 项 P3**：其中 3 项 P2 与 1 项 P3 是[第二轮审核](TERM_CONSISTENCY_CODE_REVIEW_ROUND2_2026-12-07.md)已报告、[当日修复记录](TERM_CONSISTENCY_REVIEW_REPAIRS_2026-12-07.md)未覆盖的问题，本轮用真实应用函数再次复现（仍存在）；另 1 项 P2 为本轮新增。正式入口 [main.py:36](../main.py#L36) 仍为 `STORAGE_PREVIEW`，本结论不构成发布验收。

本轮只新增审核材料与复现脚本，未修改业务源码。工作区未提交实现、测试与文档均作为审核对象。

## 1. 审核范围与方法

- 文档：总体方案 §4/§5/§6/§7/§8/§9；阶段一（身份、格式、SQLite、迁移、占用、恢复 UI）；阶段二（约束、消费链、补修、S2-8）；阶段三（人工学习、AI 编辑、候选 schema 2、撤销恢复）；存储/历史/规范片段基准；第二轮审核与 2026-12-07 修复记录。
- 代码：`src/domain/book_consistency.py`、`book_glossary.py`、`term_candidate.py`；`src/application/book_state_mutation.py`、`book_glossary_store.py`、`book_save_coordinator.py`、`book_format_migration.py`、`book_registry.py`、`book_write_lease.py`、`document_state_store.py`、`autosave.py`、`term_consistency.py`、`term_patch_application.py`、`term_group_undo.py`、`term_sync_history.py`、`term_policy_sets.py`、`translation_language_annotation.py`、`candidate_store.py`、`candidate_confirmation.py`、`term_run_guard.py`、`term_check_cache.py`；`src/infrastructure/book_runtime_store.py`；`src/ui/main_window.py`、`glossary_window.py`、`translation_controller.py`、`settings_window.py`；`main.py`。
- 方法：契约逐条对照代码路径；关键反例用真实函数在临时目录复现；运行术语核心回归、Ruff 与 Pyright。未启动 Tk、未调用在线 API、未读写用户真实书籍。

## 2. 发现的问题

| 编号 | 严重度 | 问题与影响 | 修复建议 | 代码位置 |
| --- | --- | --- | --- | --- |
| 1 | P2（上轮遗留） | 词表“更新术语”改写原文或目标语言后，旧 `(source, language)` 绑定不删除，用户看到的“更新”变成“新增两条绑定”；旧规则继续参与注入与同步计划，`prepare_rule_transition` 也不会把旧键识别为撤除，无法建立“仅向后生效”策略。 | 当 `rule.key != original_key` 时，在同一 `mutate` 内先删除旧绑定再 upsert；或给 `_upsert_book_rule` 增加 `replace_key`，让撤除与新增在同一次文档发布中完成。 | [glossary_window.py:2198](../src/ui/glossary_window.py#L2198)、[glossary_window.py:1996](../src/ui/glossary_window.py#L1996) |
| 2 | P2（上轮遗留） | “设为本书术语”只在**本书实体**里查旧规则，不读取全局/父语言有效规则，调用 `merge_term_change` 时也未传 `match_mode` / `variants`。全局 `WORD` 规则及批准变体在新建本书覆盖后静默变成 `AUTO` 且无变体，改变后续合规判定并可能产生额外修补/重译。 | 用 `rule_catalog(global_rules, book)` + `select_glossary_rules(..., language)` 取有效旧规则，复制 `target_match_mode` 与批准变体；目标与全局相同时直接提示“已采用”而不建冗余覆盖。 | [main_window.py:5059](../src/ui/main_window.py#L5059)、[main_window.py:5081](../src/ui/main_window.py#L5081) |
| 3 | P2（上轮遗留） | 规则整体替换丢失 `retired_targets`、`candidate_id`、`operation_id`、`value_digest`；候选采用路径构造 `BookAliasRule` 时也未设置 `target_match_mode`。影响：§5.4 旧译法定位来源丢失；§7.3 正式绑定无法保留候选来源；中断的 prepared 组恢复依赖 `rule.operation_id == group_id`（[term_sync_history.py:855](../src/application/term_sync_history.py#L855)），编辑过规则后可能无法完成核验并长期阻塞片段准备。 | `_upsert_book_rule` 替换同键规则时合并旧 `retired_targets` 并保留候选/操作来源；`_edited_book_rule` 携带这些字段；候选采用 transform 从现有本书或有效继承规则复制 `target_match_mode`。 | [glossary_window.py:1892](../src/ui/glossary_window.py#L1892)、[glossary_window.py:2055](../src/ui/glossary_window.py#L2055)、[glossary_window.py:1478](../src/ui/glossary_window.py#L1478) |
| 4 | P2（本轮新增） | 显式“设为本书术语”在模式关闭时**不写同步待办**（`pending=None`），开启时才写。与 §4.3.1“模式关闭仅保存待办”、§7.1“关闭模式只记待办”及 B5“统一采用用例总是同事务保存同步意图，模式只决定是否运行”不一致：关闭期间的显式采用缺少持久同步意图，只能依赖之后重新启用时的签名检查兜底。 | 无论模式开关都提交 `PendingSyncChange` 与旧译法；是否立即执行仍由模式决定。若产品决定关闭时不允许该动作，应在入口显式禁用并提示，而不是静默少记待办。 | [main_window.py:5088](../src/ui/main_window.py#L5088) |
| 5 | P3（上轮遗留） | `apply_plan_patches` 中 `applied` 按行累加，`skipped`/`conflicts` 按片段累加；协调器文案统一显示为“已修补 N 行；跳过 N 行；冲突 N 行”，一行含两个冲突片段会显示“冲突 2 行”。生产 UI 主要走 `prepare_term_patches` 路径，影响低，但属于 §9.1 应用层 API 的口径不一致。 | 统一为“片段”字段，或拆分 `applied_patches`/`applied_rows`，文案同步调整。 | [term_consistency.py:693](../src/application/term_consistency.py#L693)、[term_consistency_coordinator.py:159](../src/application/term_consistency_coordinator.py#L159) |

### 复现证据

复现脚本调用真实应用函数（`_upsert_book_rule`、`merge_term_change`、`undo_term_change_group`），不启动 Tk、不调用 API，退出码 1 表示 3 项缺陷按预期复现：

```text
{"case": "same_key_edit_keeps_provenance", "retired_targets": [], "candidate_id": "", "operation_id": "", "value_digest": "", "pass": false}
{"case": "key_change_replaces_old_binding", "rules": [["Alice", "zh"], ["Alicia", "zh"]], "pass": false}
{"case": "explicit_book_term_inherits_effective_rule", "match_mode": "auto", "variants": [], "pass": false}
{"case": "multi_fragment_group_undo", "restored": "艾丽斯遇见了鲍勃", "applied_rows": 2, "conflict_rows": 0, "pass": true}
```

第 2 项复现输入为“本书无 Alice 绑定、有效规则来自全局 `Alice → 艾丽斯 / WORD / 变体「艾丽丝」`”；第 4 项顺带验证了一行两个术语片段的组撤销可完整恢复，未发现问题。

```mermaid
flowchart LR
    A[全局 WORD 规则及变体] --> B[设为本书术语]
    B --> C{是否读取有效旧规则}
    C -->|否| D[AUTO 且无变体]
    C -->|是| E[保持 WORD 与批准变体]
    style D fill:#ffebee,color:#8b0000
    style E fill:#c8e6c9,color:#1a5e20
```

## 3. 已核验的关键契约

| 契约 | 代码证据 | 结果 |
| --- | --- | --- |
| 版本：词表 2、候选 2（读 1/2）、运行库 4、项目 3、清单 1 | [book_glossary.py:32](../src/domain/book_glossary.py#L32)、[term_candidate.py:18](../src/domain/term_candidate.py#L18)、[book_runtime_store.py:51](../src/infrastructure/book_runtime_store.py#L51)、[project_repository.py:36](../src/infrastructure/project_repository.py#L36)、[document_state_store.py:28](../src/application/document_state_store.py#L28) | 一致 |
| 发行门禁仍为预览，且不写入本书模式 | [main.py:36](../main.py#L36)、[feature_availability.py](../src/application/feature_availability.py) | 一致 |
| 规则 JSON 为唯一权威；SQLite 先准备后发布、CAS 与 pending 溢出 | [book_state_mutation.py:302](../src/application/book_state_mutation.py#L302)、[term_pending_overflow.py](../src/application/term_pending_overflow.py) | 一致 |
| 容量常量与执行检查：1000 键/4MiB、512KiB 清单、100k 例外、256/384/512MiB 分级 | [book_consistency.py](../src/domain/book_consistency.py)、[main_window.py:7205](../src/ui/main_window.py#L7205) | 一致 |
| 保存协议：先准备清单凭证，再正文，同代 SQLite 事务，最后发布完成凭证 | [autosave.py:619](../src/application/autosave.py#L619)、[book_save_coordinator.py](../src/application/book_save_coordinator.py) | 一致 |
| 强制校验历史有效快照/base 闭包，缺失报恢复错误并暂停增强写 | [main_window.py:3289](../src/ui/main_window.py#L3289)、[book_runtime_store.py:1404](../src/infrastructure/book_runtime_store.py#L1404) | 一致（上轮修复在位） |
| 恢复旧备份合并费用凭证；源不可核验时写持久费用屏障 | [book_format_migration.py:738](../src/application/book_format_migration.py#L738) | 一致（上轮修复在位） |
| 失效批次与无引用快照的有界 GC，保留 base 闭包与费用表 | [book_runtime_store.py:1935](../src/infrastructure/book_runtime_store.py#L1935)、[book_save_coordinator.py:600](../src/application/book_save_coordinator.py#L600) | 一致（上轮修复在位） |
| 请求格式能力：子类显式声明，未声明保守 unknown；Hunyuan 专用不注入 | [translation_protocol_capabilities.py](../src/application/translation_protocol_capabilities.py)、[base_api.py:118](../src/api/base_api.py#L118) | 一致 |
| 费用槽忽略自身输出文本变化，仅规则/用户修订/显式重试重置 | [term_run_guard.py:67](../src/application/term_run_guard.py#L67)、[book_runtime_store.py:993](../src/infrastructure/book_runtime_store.py#L993) | 一致 |
| S2-8 标注只改元数据、版本单调、条件撤销/重做、无 API/学习 | [translation_language_annotation.py](../src/application/translation_language_annotation.py)、[translation_document.py:329](../src/application/translation_document.py#L329) | 一致 |
| 语言标注/组撤销的完成凭证等保存成功后才写入 | [main_window.py:2748](../src/ui/main_window.py#L2748)、[main_window.py:4572](../src/ui/main_window.py#L4572) | 一致 |
| 候选 schema 2 草稿 null 与空串区分、刷新只动机器通道 | [term_candidate.py:186](../src/domain/term_candidate.py#L186)、[term_candidate.py:880](../src/domain/term_candidate.py#L880) | 一致 |
| 空词表、损坏、未来版本、缺运行库分别诊断，恢复不以空对象覆盖 | [book_runtime_store.py:318](../src/infrastructure/book_runtime_store.py#L318)、[book_registry.py:846](../src/application/book_registry.py#L846) | 一致 |

## 4. 回归与静态检查

本轮执行：

```powershell
.venv/Scripts/python.exe -m pytest tests/test_term_consistency_phase1.py tests/test_term_consistency_planning.py tests/test_translation_language_annotation.py tests/test_term_sync_undo_integration.py tests/test_candidate_schema_migration.py tests/test_term_review_fixes_2026_12_07.py -q
.venv/Scripts/python.exe -m ruff check src main.py
.venv/Scripts/python.exe -m ruff format --check src main.py
.venv/Scripts/python.exe -m pyright
.venv/Scripts/python.exe docs/verification/term_review_2026_12_07_r3/reproduce_findings.py
```

| 检查 | 结果 |
| --- | --- |
| 术语核心回归 | 140 passed，17.98 秒 |
| Ruff check | 通过 |
| Ruff format --check | 155 files already formatted |
| Pyright | 0 errors，0 warnings |
| 复现脚本 | 退出码 1：3 项缺陷按预期复现；多片段组撤销 1 项通过 |

这些通过结果说明既有回归未失败，不覆盖上表 5 项反例。本轮未重跑全量 pytest 与十万行生产基准（上一轮记录 2901 passed、独立三次基准通过），不能以本轮定向结果替代发布门禁。

## 5. 范围与验收边界

- 总体方案要求的 35 组真实 GUI 场景、在线模型/计费验收、真实 Tk autosave 压力与崩溃恢复材料仍未生成；本轮不声称三阶段验收完成。
- `TermConsistencyCoordinator.execute/should_dispatch` 仍未被生产 UI 调用，生产走 `prepare_term_patches` 与主窗口组合路径；建议在文档登记职责分工或删除死代码，避免两套统计/幂等语义漂移（沿用上轮观察）。
- §4.3.1“本书改词后与尚未观察的全局变化合并进同一 pending”仍按上一轮定性保留：当前实现不提前推进基线掩盖差异，重开后补观察，本轮不重复计为缺陷。
- 审核为契约逐条对照与定点复现，不构成对全部组合状态的穷尽证明。

## 6. 建议修复顺序

1. 问题 1：先修“更新术语”残留旧绑定，避免规则事实与用户意图分叉（影响注入与撤除保护）。
2. 问题 2：补“设为本书术语”的有效规则继承，防止匹配语义静默变化。
3. 问题 3：补规则替换/候选采用的 `retired_targets`、候选来源与 `target_match_mode`，恢复 prepared 组可核验性。
4. 问题 4：统一“显式采用”的待办契约，模式只决定是否执行。
5. 问题 5：统一片段修补统计单位。

建议为 1–4 各补一条回归：改名后仅保留一条绑定且旧键进入撤除保护；全局 `WORD` 规则下“设为本书术语”仍为 `WORD` 且变体保留；规则编辑后 `retired_targets`、`operation_id` 仍在；模式关闭时显式采用仍写入待办。

## 7. 可复查材料

- [复现脚本](verification/term_review_2026_12_07_r3/reproduce_findings.py)
- [复现输出](verification/term_review_2026_12_07_r3/reproduce_output.txt)
- 复现命令：`.venv/Scripts/python.exe docs/verification/term_review_2026_12_07_r3/reproduce_findings.py`（需仓库根目录在 `PYTHONPATH`；脚本只在系统临时目录创建历史并清理）
