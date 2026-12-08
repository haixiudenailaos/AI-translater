# 术语一致性模式代码审核（2026-12-04）

本轮确认 **10 个问题：6 个 P1、4 个 P2**。当前实现尚不能按总体方案宣告验收完成。审核未修改业务代码，仅新增本报告；保留工作区原有修改。

**依据与范围**

以用户指定的 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` 为唯一权威，重点核对 §4–§9；同时读取三个阶段文档、存储基准文档和两个实验脚本。审核对象为当前工作区术语一致性功能的实际实现，包含主窗口入口、词表导入、候选采用、正文保存、SQLite 凭证、学习与组撤销的调用链。此前审核/修复文档不作为代码已经正确的证据。

实现意图是让人工术语修改及明确采用的 AI 建议成为本书规则，并把规则、待办、消费证据、正文传播与撤销恢复接成持久闭环。

下列每项均经过主审和两个独立验证者确认存在（2/2）。P1 表示应优先修复的数据丢失、错误采用或主要流程阻断；P2 表示应修复的恢复、同步或学习能力缺口。第 7 项两位验证者对 P1/P2 有分歧，本报告按规则已保存且可以人工重试的实际影响定为 P2。

| 编号 | 问题 | 修复建议 | 代码定位 |
|---|---|---|---|
| 1 | P1：批量导入仅保存最后一条 | 循环传递累计文档，提交后核对数量 | [glossary_window.py:2154](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/glossary_window.py:2154) |
| 2 | P1：同行多个术语组丢失传播日志 | 按实际写入顺序记录各组可逆变更 | [main_window.py:4306](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4306) |
| 3 | P1：无组补丁自动修改正文却不记历史 | 为每次自动修改准备持久组记录 | [main_window.py:4265](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4265) |
| 4 | P1：旧候选值被记为最新草稿已采用 | 校验采用输入的修订与值摘要 | [candidate_confirmation.py:179](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/candidate_confirmation.py:179) |
| 5 | P1：未另存剪贴板书籍无法恢复译文 | 接入内部恢复文件保存及按书籍 ID 恢复 | [main_window.py:2324](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:2324) |
| 6 | P1：其他已尝试行阻断选中重试及新行补修 | 按行筛选额度，选中重试限制计划范围 | [main_window.py:4523](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:4523) |
| 7 | P2：重开不能补齐缺失的候选采用回执 | 从书籍权威回执条件补写候选状态 | [candidate_confirmation.py:335](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/candidate_confirmation.py:335) |
| 8 | P2：中断保存的清单/凭证恢复未接入开书 | 校验实际正文与保存凭证后补发布清单 | [book_save_coordinator.py:71](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_save_coordinator.py:71) |
| 9 | P2：确定的局部改名与多个改名无法学习 | 将差异映射回完整术语区间并逐项验证 | [glossary_edit_learning.py:124](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_edit_learning.py:124) |
| 10 | P2：本书术语导入绕过一致性变更提交 | 通过统一 mutation 生成待办并通知同步 | [glossary_window.py:2157](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/glossary_window.py:2157) |

**1. P1：批量导入仅保存最后一条**

- 证据范围：`src/ui/glossary_window.py:2152–2157`，辅助位置 `:1779`。
- 触发：向本书词表一次导入 Alice、Bob 两条新规则。
- 结果：成功提示导入 2 条，真实 `BookGlossaryStore` 中只有 Bob。循环给局部 `document` 赋值，却没有把累计文档传给 `_upsert_book_rule(document=...)`；后者每次从未更新的 `self._book_document` 初始缓存构造结果。前面条目的结果被后面的结果替换。
- 影响：批量导入静默丢条，用户看到的成功数量不等于持久化数量。
- 建议：每次从上一轮结果构造下一轮结果，通过统一提交一次保存最终文档；覆盖“空词表导入多条”“已有规则加多条”“同别名多语言”场景。统一提交另见问题 10。

**2. P1：同行多个术语组丢失传播日志**

- 证据范围：`src/ui/main_window.py:4306–4309`，准备记录位于 `:4274–4292`。
- 触发：同一行同时受两个不同 `change_group` 的术语补丁影响。
- 复现：原文 `Alice and Bob`，旧译文“艾丽斯和波勃”，两个组分别把名字改为“爱丽丝”和“鲍勃”。正文两处均改成功，但两个组的 `propagated_rows` 均为 0。
- 原因：准备日志分别计算“只应用该组”的行后值，实际写入一次应用所有组；最终用整行等于各组单独后值过滤日志，两个比较均失败，随后覆盖准备记录。
- 影响：真实传播行没有保留在组日志中，组撤销无法恢复这些自动修改。违反总体 §4.3 第 4 条、§6.3 的传播记录与条件撤销契约。
- 建议：按实际提交顺序保存每组的前后状态及版本，或记录可独立条件逆转的片段；交叉组撤销要保留其他组的有效修改。

**3. P1：无组补丁自动修改正文却不记历史**

- 证据范围：`src/ui/main_window.py:4263–4267`；实际修改在 `:4306`。
- 触发：补丁对应 pending 没有 `change_group`。这不是只靠构造坏输入才会发生：`prepare_rule_transition` 在 `src/application/term_rule_changes.py:79–83` 创建的待办就没有组 ID。
- 复现：执行无组的有效局部补丁，正文改变，历史目录没有新增记录。
- 影响：显式改词后的正常补修路径能发生完全无准备日志的自动写入，无法兑现组恢复。总体 §4.3 第 4 条要求所有自动修改先准备日志，日志失败时暂停该组。
- 建议：无组待办进入自动写回前先创建并持久化操作组及关联；任何补丁没有准备日志都应阻止正文修改。本问题独立于问题 2，即使只改一个术语也会发生。

**4. P1：旧候选值被记为最新草稿已采用**

- 证据范围：`src/application/candidate_confirmation.py:179–195`；读取候选在 `:119–124`，候选回写在 `:263–276`。
- 触发：界面持有草稿 revision 1 的值，此后同候选磁盘草稿更新到 revision 2，再按旧界面值采用。
- 复现：旧值 `OldDraft`、新值 `NewDraft`。采用返回成功，书籍规则保存 `OldDraft`，候选仍保留 `NewDraft`，但旧值的 committed 回执使用 revision 2。
- 原因：`checked_latest` 只检查扫描身份，未验证此次采用的草稿修订；操作拿调用方旧 `target` 算值摘要，却从最新文档拿 `input_revision`。准备及最终回执也没有对应输入的条件校验。
- 影响：旧值被错误授权为最新输入，界面无法可靠区分后来新草稿是否已采用。违反总体 §7.3、场景 9。
- 建议：调用链显式携带用户采用的输入修订和值摘要，在锁内以它们做条件提交；最终回执只绑定原输入，不把后来新草稿标为已采用。

**5. P1：未另存剪贴板书籍无法恢复译文**

- 证据范围：`src/ui/main_window.py:2324–2326`；恢复入口过滤位于 `:1895–1898`。
- 触发：导入剪贴板并翻译/编辑，在首次另存为之前异常退出。
- 证据：`FileImporter.import_clipboard` 创建的会话没有 `target_path`；保存调度遇此情况立即返回。`clipboard_target.txt` 只在注册创建时写入，生产代码未找到后续写者；最近书籍列表又仅保留非空且存在的 `source_path`，剪贴板书籍被排除。重新导入剪贴板会分配新书籍 ID。
- 影响：创建后的译文没有恢复落盘，关联行语言/消费状态也不能完成正文同代保存，用户没有恢复该书的 UI 入口。正常关闭有未保存提示，本问题针对异常退出恢复。违反总体 §4.1 第 3/4 条、§4.4。
- 建议：外部译文路径为空时，将内部 `clipboard_target.txt` 接入同一保存协调器；提供按 `book_id` 打开恢复书籍的入口，并保持后续另存的书籍身份。

**6. P1：其他已尝试行阻断选中重试及新行补修**

- 证据范围：`src/ui/main_window.py:4523–4524`、`:4557–4566`；SQLite 整批拒绝位于 `src/infrastructure/book_runtime_store.py:745–750`。
- 触发：两行都曾尝试失败，用户只选择一行重试；或计划同时包含已尝试失败行和从未尝试的新行。
- 复现：两行已有凭证后，仅清除所选第 0 行的槽位，再预留整本计划，返回 False；已清除的所选行仍不能派发。
- 原因：重试入口只清选择行的凭证，随后重新生成全书计划；`reserve_term_attempts` 遇任何重复槽位就回滚整批。无关失败行持续阻断本可执行的行。
- 影响：“重试选中行”主要流程失效，已尝试行也会阻断新增工作。总体 §8.3 要求单行尝试上限及选择项显式重试。
- 建议：免费计划按行排除已占自动额度的项并保留待核状态；显式重试按稳定行 ID 限制范围，创建所选项的新尝试，不清其他行凭证。

**7. P2：重开不能补齐缺失的候选采用回执**

- 证据范围：`src/application/candidate_confirmation.py:335–345`；主窗口开书调用在 `src/ui/main_window.py:2768–2770`。
- 触发：规则和书籍权威采用回执已提交，但候选回执写入失败，随后重开。
- 故障注入结果：采用返回 `rule_committed=True`、`candidate_updated=False`；恢复写入后执行 reconcile，返回 0，候选回执仍为空，书籍未确认回执仍有 1 条。
- 原因：恢复函数只收集候选中已经存在的回执，再清理对应书籍回执，没有从书籍权威记录补写候选的分支。
- 影响：文档承诺的重开自动恢复没有完成。手动再次采用可以续做，规则本身没有丢失，因此本报告按 P2 处理。
- 建议：按 operation ID、candidate ID、语言、输入修订和值摘要补齐候选回执；保留后来新草稿，成功后再确认清除书籍记录。遵循总体 §7.3，不能用当前规则是否仍存在代替权威历史回执。

**8. P2：中断保存的清单/凭证恢复未接入开书**

- 证据范围：`src/application/book_save_coordinator.py:71–83`；开书接线在 `src/ui/main_window.py:2712–2752`。
- 触发：正文、SQLite 提交成功，`DocumentStateStore.complete` 发布清单失败，然后重开。
- 故障注入结果：重开仍能得到双摘要匹配的语言种子，但 pending token 保留，清单摘要核验返回 False。生产开书路径没有调用 `verify_reopen`，也没有 pending token 与 `save_commits` 的恢复核对。
- 影响：已提交和未完成保存无法按设计在开书时收敛；冲突也没有进入明确恢复/待核流程。现有 UUID 与逐行双摘要提供部分保护，本问题不据此断言已发生错误付费或译文覆盖。
- 建议：在使用恢复元数据、启动增强任务之前，核对实际正文、数据库保存凭证及清单；匹配才补发布清单，不匹配保留待核。对应总体 §4.4 的“数据库成功而清单失败”恢复契约。

**9. P2：确定的局部改名与多个改名无法学习**

- 证据范围：`src/application/glossary_edit_learning.py:124–141`，完整译法校验位于 `:206`。
- 复现一：唯一已知规则 Alice→“艾丽斯”，原文命中 Alice，人工把“艾丽斯来了”改为“艾丽丝来了”。算法只得到“斯→丝”的最小差异，无法命中完整术语，明确提议数为 0。
- 复现二：一行内两个独立、可确定归属的术语改名，被 `len(regions) > 1` 无条件归为歧义，明确提议数为 0。
- 影响：总体 §6.1、场景 8 要求的局部替换及同批多条明确映射未实现，常见改名需要额外人工指定。
- 建议：将差异映射回旧译文的完整术语区间，验证原文命中、区间外上下文及重复/重叠；逐个接受确定映射，真正不确定的项保留确认。

**10. P2：本书术语导入绕过一致性变更提交**

- 证据范围：`src/ui/glossary_window.py:2155–2162`；正确的统一路径位于 `:1710–1745`。
- 触发：模式启用时从词表窗口导入本书术语；即使只导入一条、避开问题 1，也会发生。
- 复现：真实存储导入后规则已保存，但 `pending_sync_changes={}`、`requires_full_check=False`，`book_rules_changed` 回调为 0 次。
- 原因：直接 `store.save(document)`，绕过 `BookStateMutation`、`prepare_rule_transition` 和规则变更通知。辅助 `_upsert_book_rule` 只构造结果，没有隐藏的统一提交。
- 影响：已译正文不会通过该操作进入预期待同步链；直接提交缓存整份文档也失去统一状态修订校验。违反总体 §4.3.1、§6.2。
- 建议：将累计导入变换交给 `_apply_book_change` 或相同语义的统一 mutation，原子保存规则与待办并发出变更通知。

**实际链路示意**

```mermaid
flowchart LR
    A[导入多条本书术语] --> B[每次从原缓存构造文档]
    B --> C[只保存最后条并提示全部成功]
    C --> D[直接保存词表]
    D --> E[缺少统一待办及同步通知]
    F[人工编辑或候选采用] --> G[统一规则变更提交]
    G --> H[保存规则及待办]
    H --> I[计划正文补修]
    style C fill:#ffebee,color:#b71c1c
    style E fill:#ffebee,color:#b71c1c
    style G fill:#e3f2fd,color:#0d47a1
    style H fill:#e3f2fd,color:#0d47a1
```

```mermaid
flowchart TD
    A[补修计划] --> B{补丁有组 ID}
    B -->|无| C[未准备日志仍写正文]
    B -->|有| D[按各组单独预测行后值]
    D --> E[一次写入全部组补丁]
    E --> F{最终整行等于单组后值}
    F -->|同行多组时不等| G[传播记录被过滤为空]
    H[选中失败行重试] --> I[只清所选行凭证]
    I --> J[预留全书计划]
    J --> K[其他已尝试行导致整批拒绝]
    style C fill:#ffebee,color:#b71c1c
    style G fill:#ffebee,color:#b71c1c
    style K fill:#ffebee,color:#b71c1c
    style A fill:#e3f2fd,color:#0d47a1
    style H fill:#e3f2fd,color:#0d47a1
```

**本轮验证结果及边界**

- 专项测试：`test_term_consistency_acceptance_repairs.py`、`test_term_review_repairs.py`、`test_term_storage_recovery.py`、`test_term_sync_undo_integration.py`、`test_candidate_schema_migration.py`、`test_translation_language_annotation.py`，合计 **167 passed（28.62s）**。
- 全量 `pytest -q --tb=short`：**2492 passed，1 failed（265.50s）**。失败为 `tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_search_with_category_filter` 的 `setUp -> tk.Tk()`，抛出无法读取 `init.tcl` 的 TclError；尚未进入该测试业务断言。
- 同一失败项随后单独复跑：**1 passed（0.60s）**。表明本次失败未稳定复现；不能把整套测试记为全绿，也不能把它当作上述功能缺陷的证明。
- `ruff check src tests docs/benchmarks`：通过。
- `ruff format --check src tests docs/benchmarks`：通过，280 个文件格式符合要求。
- Pyright：0 errors、0 warnings。
- 问题中的最小复现使用临时存储/故障注入，不调用真实翻译 API。本轮没有完成真实 GUI 全链、在线翻译、发布构建及十万行生产性能门禁；没有重跑两个实验脚本，文档中的既有实验数字不算本轮性能验收结果。

建议先修复 1–6，再完成 7–10 的恢复与接线；修复后针对上述触发条件增加有意义的回归验证，并执行受影响的集成检查。
