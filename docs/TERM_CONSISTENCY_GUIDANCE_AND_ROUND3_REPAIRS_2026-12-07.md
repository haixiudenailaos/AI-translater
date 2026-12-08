# 开发指导复审与第三轮审核问题修复（2026-12-07）

本记录覆盖本聊天确认的 3 项功能问题，以及 `TERM_CONSISTENCY_CODE_REVIEW_ROUND3_2026-12-07.md` 的 5 项问题，共 8 项。历史审核报告和复现材料保留原样。正式发行入口仍为 `STORAGE_PREVIEW`。

## 修复清单

| 编号 | 原问题 | 修复与回归证据 |
| --- | --- | --- |
| G1 / P1 | 缺运行库时采用候选退回直接保存，绕过守卫、准备、待办及回执 | 移除生产 UI 的旧确认回退；应用用例在写 intent 前拒绝空 runtime，并要求运行库提交。缺提供器、提供器异常及写守卫失败均保留草稿且不发布。回归 `test_candidate_failure_keeps_draft_and_never_publishes`、`test_application_adoption_requires_runtime_before_intent`。 |
| G2 / P1 | 术语组 undo/redo 提高行版本后重新获得自动收费资格 | 将收费授权代与防迟到行版本分开，机器输出、片段修补、组逆操作保持授权代；单元格命令保存并恢复对应授权代。运行库 schema 5、保存快照与重开种子持久化；原费用凭证不删除。回归 `test_paid_slot_survives_group_undo_redo_and_reopen`、schema4 升级及未来版拒绝测试。 |
| G3 / P2 | 与继承规则同值的本书重新采用没有解除 forward-only 保护 | 规则变更识别新建/替换绑定及显式采用事件，不仅比较有效规则值；相关策略引用、待办及规则同次发布，其他绑定保护保留。SQLite 准备后 JSON 发布失败仍保留旧引用。回归 `test_same_value_readoption_releases_only_relevant_forward_policy_atomically`。 |
| R3-1 / P2 | 更新术语改变原文或语言后残留旧绑定 | 更新命令传入原键，同一变更删除原绑定并写新绑定；保留原实体及其他别名，碰撞时拒绝发布。回归真实 `update_term` 的原文/语言两种变更。 |
| R3-2 / P2 | “设为本书术语”丢失有效规则的匹配方式与批准变体 | 使用本书/全局合并后的有效规则继承字段，退役旧主译法；覆盖全局、本书父语言与精确语言四种组合。回归 `test_explicit_book_term_inherits_effective_rule_and_queues_when_disabled`。 |
| R3-3 / P2 | 整体替换丢退役译法及来源，候选采用重置匹配方式 | 共用字段合并保留候选/操作来源和历史退役译法，值摘要按新值重算；候选采用继承匹配方式/批准变体，记录本次 candidate_id 和新 operation_id。另验证实体迁移唯一绑定及失效实体引用回退。 |
| R3-4 / P2 | 模式关闭时显式“设为本书术语”不记待办 | 无论模式是否启用均记 pending；enabled 仅决定是否启动同步。与继承字段四种组合一起验证持久化待办、退役译法及不立即执行。 |
| R3-5 / P3 | 修补统计文案混用行和片段 | 保持现有返回契约：applied 为行数，skipped/conflicts 为片段数；提示明确写“行/个片段”。多片段成功、过期冲突和跳过均有回归。 |

主要代码：`src/ui/glossary_window.py`、`src/ui/main_window.py`、`src/application/book_state_mutation.py`、`candidate_confirmation.py`、`term_rule_changes.py`、`translation_document.py`、`cell_edit_stack.py`、`term_run_guard.py`、`book_save_coordinator.py`、`autosave.py`、`translation_language_annotation.py`、`term_consistency.py`、`term_consistency_coordinator.py`、`src/infrastructure/book_runtime_store.py`。

## 兼容与验证口径

- 运行库 user_version 从 4 升至 5，旧 1/2/3/4 在事务内迁移；新增 term_metadata_revision / term_edit_revision 默认 -1，旧记录回退原行版本，不清收费凭证。未来版拒绝且不改原库。
- 现有旧 9 字段保存载荷仍可读；生产快照新增两个授权字段，与正文及元数据同代保存。
- 旧测试中依赖空运行库成功采用的夹具改为真实 SQLite；候选建议使用语言通道，运行库句柄在测试结束关闭。新测试独立验证缺库失败，未恢复生产旁路。
- 第三轮历史复现脚本不改写：其中两个低层夹具没有传入“原键”或“待继承全局规则”，不能用旧调用的退出码判断修复后的 UI 命令。新增回归直接执行实际 `update_term` 与 `set_selected_book_term`。
- 用户已决定固定性能预算不再阻塞；规范与生产基准入口已同步。旧“超值应退出 1”断言改为观测口径，并确认正确性断言仍传播。不运行长性能基准追逐固定数字。

## 验证结果

最终完整门禁原始日志与汇总见 [verification 目录](verification/term_guidance_and_round3_repairs_2026_12_07/summary.json)。

- 最终完整 pytest：**2920 passed, 1 skipped in 428.65s**，退出码 0。原有跳过项保留。
- 相关回归：117 passed in 21.32s；其中新专项为 19 项参数化用例，另新增 1 项性能基准正确性失败传播测试。
- Ruff 0.6.9：`check src tests docs/benchmarks main.py` 通过；format check：317 files already formatted。
- Pyright 1.1.411：143 files，0 errors / 0 warnings。
- `git diff --check` 通过。
- 首轮完整测试发现的旧夹具/旧性能断言失败已修正；最终结果来自修正后的完整重跑。各轮原始日志分别保留，不以定向测试代替完整门禁。

## 未声称完成的验收

测试使用临时书籍、真实领域/应用/存储函数，UI 呈现和输入对话框使用替身；不代表真实桌面全流程验收。35 组真实 GUI 场景、在线 API 实际计费及 Tk autosave 压力仍未独立验收。保留 `STORAGE_PREVIEW`，本记录不构成发布验收。
