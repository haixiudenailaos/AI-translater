# 术语一致性实现审核（2026-12-04）

初审结论：发现 3 项 P1，三项均通过独立复现，并由两名复核代理分别核对全部问题，确认率均为 2/2。用户随后授权修复，当前修复状态与验证见文末；下文问题描述保留初审证据。

## 依据与范围

以 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` §4–§9 为权威，结合阶段一、阶段二、阶段三说明、存储基准及两个原型脚本，检查当前工作区术语一致性相关实现。工作区包含大量未提交修改与新增文件，因此审核对象为当前文件内容，不以历史审核记录或 Git 已跟踪差异代替实际实现。

重点核查身份与写占用、同代保存及重开核验、规则变更与撤除策略、语言继承、历史计划、人工学习、候选采用回执和撤销调用链。历史文档中已经由当前代码修复的问题不重复列入。

## 发现

| 编号 | 严重度与问题 | 主要位置 | 修复建议 |
| --- | --- | --- | --- |
| 1 | P1：未保存编辑未持有占用，之后保存会覆盖队列的新结果 | `src/ui/main_window.py:2484–2490` | 编辑前取得写占用，不以自动保存开关决定是否占用；重新取得权限后核验输出版本，发现外部变化时处理冲突或分叉，不能直接整文覆盖。 |
| 2 | P1：补修排除父语言规则，漏检后误报已同步 | `src/application/term_consistency.py:236–241` | 复用语言继承选择语义，区分规则绑定语言与译文实际语言；同步核查人工学习和继承补修预览中的精确语言过滤。 |
| 3 | P1：其他术语的片段修补使撤除保护失效 | `src/application/term_rule_changes.py:87–90` | 为仅向后策略使用稳定行/规则及执行身份；或同代迁移仍有效的保护，不能用整行译文摘要变化隐式解除保护。 |

### 1. 未保存编辑与队列写入发生串行旧副本覆盖

规范：总体 §4.1.1 要求主窗口有未保存编辑时，队列等待同一输出；恢复编辑前检测输出签名并重载，脏内容不能自动刷新。

`_apply_cell_value` 在修改文档前没有取得占用，之后才调用 `_schedule_save_to_target`。后者在 `auto_save=False` 时直接返回，绕过占用获取。队列因此可在主窗口有脏编辑时取得同一输出的锁。主窗口之后通过 `_save_book_document` / `save_and_flush` 重新取得锁，`_acquire_book_write_lease` 只保存句柄，没有重读或核验前一写入者的正文；autosave 用内存译文整文写出。

实际复现使用现有 `saved_window` 测试夹具及真实 `BookWriteLeaseService`、保存服务，全部文件位于自动清理的临时目录：

1. 主窗口存在未保存译文 `new`，自动保存关闭。
2. 调用 `_schedule_save_to_target()`。
3. 队列成功取得本书全部写资源及同一输出的占用，将输出写为 `queue-completed-result` 后释放。
4. 主窗口 `_save_book_document(output, True)` 返回成功，输出变回 `new`。

运行输出：

```text
queue_acquired_while_main_dirty True True
explicit_save_result True
output_after_save new
```

自动保存开启时，冲突也发生在编辑已经写入内存之后；延迟重试仍不校验外部正文，不能消除同类覆盖。

### 2. 父语言规则未参与子语言补修

规范：总体 §4.2 要求复用现有真实语言继承；§5.3、§5.5 要求完整分类并据实判断同步结果。

`merge_effective_rules` / `select_glossary_rules` 为 `zh-hans` 选择 `zh` 规则时保留原绑定语言。生产 `_effective_glossary_rules` 将这些规则经 `build_history_plan` 原样传入计划器。计划器却要求 `rule.target_language == normalized`，因此排除合法的父语言规则。

实际复现：`Alice → NewAlice` 绑定 `en`，行原文 `Alice`、译文 `Wrong`、语言 `en-gb`；通过真实合并及历史计划入口，得到所有违规分类为空、`is_fully_synced=True`。无外层语言重绑定补偿。

同样的精确语言过滤见 `glossary_edit_learning.propose_term_changes` 和 `term_policy_sets._usable_rules`；修复时应核查继承规则的人工学习及显式继承补修，不应通过改写持久规则语言来掩盖身份差异。

### 3. 同行其他术语修补解除前向保护

规范：总体 §7.1 明确“其他术语片段修补不解除保护”；只有对应正常新翻译或显式采用/继承补修等动作才能按约定更新策略。

`prepare_rule_transition` 以 `row_rule_key` 发布撤除保护。该键包含整行译文 SHA，实际集合只含完整键。计划器只匹配当前完整键或实际存在于集合的稳定前缀，没有为前向策略提取旧键前缀。`_apply_term_patches_with_history` 也没有迁移其他术语的保护。

实际复现：同行原文 `Alice and Bob`，译文 `oldA and oldB`；Alice 被前向策略保护，Bob 可改为 `newB`。第一次计划只生成 Bob 补丁且保护行是 `(0,)`；执行后第二次计划生成 Alice 补丁，保护行变为空。对于无消费历史的外部译文/已标注语言行，该路径直接可达；不依赖伪造消费证据。

## 流程定位

```mermaid
flowchart LR
    A[人工提交编辑] --> B[更新内存文档并标脏]
    B --> C{自动保存开启?}
    C -->|否| D[未登记写占用]
    D --> E[队列取得占用并保存新译文]
    E --> F[主窗口取得占用]
    F --> G[旧内存副本覆盖输出]
    C -->|是| H[编辑之后才尝试占用]
    H -->|冲突| F
    style D fill:#fff3e0,color:#8a3500
    style G fill:#ffcdd2,color:#7f0000
```

```mermaid
flowchart LR
    A[冻结文档和有效规则] --> B[历史核验及计划分类]
    B --> C[精确语言过滤遗漏继承规则]
    C --> D[错误判定已同步]
    B --> E[Alice 受保护 Bob 可修补]
    E --> F[仅修改 Bob 片段]
    F --> G[整行摘要变化]
    G --> H[下轮 Alice 保护键不再匹配]
    style D fill:#ffcdd2,color:#7f0000
    style H fill:#ffcdd2,color:#7f0000
```

## 验证及边界

- 相关定向回归：111 passed，包含术语审计、验收修复、组撤销、候选迁移和存储恢复。
- Ruff：`ruff check src tests docs/benchmarks` 通过。
- 格式检查：`ruff format --check src tests docs/benchmarks` 通过，283 个文件。
- Pyright：0 errors / 0 warnings。
- 全量 pytest：2523 passed / 1 deselected，268.53 秒。按既有环境说明排除 `tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_render_generation_cancels_stale_chunks`，该真实 Tk 用例未在本轮验证。
- 三项针对性复现独立于原有通过测试；不把“既有测试全绿”等同于规范验收完成。
- 本轮未重新执行十万行性能基准、35 组真实 GUI 验收或在线 API 费用验收。基准文档中的历史数字是既有材料，不是本轮复测结果。
- 未更改产品代码，也未执行修复。


## 授权修复（2026-12-04）

三项问题均已修复，保留工作区原有开发改动。

1. 编辑和撤销/重做在修改模型、表格、命令栈之前取得本书写占用；关闭自动保存仍持有占用。会话记录输出文件及映射代的文件版本，重新取得写权限后比较版本。外部变化时，脏内容保留并拒绝覆盖，允许另存；干净视图走后台重载，重载期间发生编辑则丢弃重载结果。TXT/EPUB 导入核验读取前后版本。语言标注复用已有主窗口占用，避免与自身锁冲突。
2. 计划器、历史扫描、人工学习和继承补修预览复用真实语言继承选择。持久规则保留绑定语言，匹配使用译文实际语言；历史片段按当前和旧绑定各自查找，旧检查签名升级以触发重新核验。父语言学习创建具体当前语言的本书绑定及对应待办；精确覆盖和兄弟语言隔离保持生效。
3. 新前向策略键绑定稳定行 ID、规则键及执行值摘要，移除整行译文摘要；读取兼容旧五段键和稳定前缀。显式继承补修定位并解除原存储键。正常整行翻译的消费和正文同代提交后，使用不可变集合与 BookStateMutation 条件发布移除该行保护的新引用；准备凭证支持数据库提交后、JSON 发布前中断恢复。片段保存无消费增量，不解除保护；消费落盘失败保留保护。未完成且已有提交凭证的策略发布准备记录不按 24 小时过期清理。

新增回归文件：`tests/test_independent_review_fixes.py`。

```mermaid
flowchart LR
    A[提交编辑] --> B[取得写占用并核验输出版本]
    B -->|版本一致| C[修改模型与命令栈并持有占用]
    B -->|外部变化且有脏编辑| D[保留编辑并拒绝覆盖]
    B -->|外部变化且干净| E[后台重载后重试]
    C --> F[保存正文和消费凭证]
    F -->|正常整行翻译| G[条件发布新策略引用]
    F -->|片段修补| H[保留原保护]
    style B fill:#bbdefb,color:#0d47a1
    style D fill:#fff3e0,color:#e65100
    style G fill:#c8e6c9,color:#1a5e20
```

验证结果：

- 全量 pytest：2533 passed、1 skipped、1 deselected，268.57 秒。沿用初审排除项 `tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_render_generation_cancels_stale_chunks`（此前已确认 Tcl 环境问题）。
- 最终相关回归：85 passed；导入与会话回归另测 37 passed。全量启动后追加的两个失败保存/片段保护用例包含在最终回归内；新增回归文件合计 13 项通过。
- 项目 `.venv` 环境：Ruff check 通过，Ruff format --check 共 285 个文件通过，Pyright 零错误。
- 未运行真实 GUI、付费 API 或生产性能基准；本次通过不等同于全部功能的人工验收。
