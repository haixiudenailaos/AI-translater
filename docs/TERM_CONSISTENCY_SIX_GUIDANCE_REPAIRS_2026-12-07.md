# 六项审核问题修复记录（2026-12-07）

依据总体方案 §4–§9、阶段一至三及存储基准说明，修复用户补充的四项问题及本轮审核发现的两项问题。正式入口仍为 `STORAGE_PREVIEW`；本记录是代码修复与离线回归结果，不构成发布验收。性能固定数字遵循总体方案 2026-12-07 调整，不为追逐历史数字反复运行长基准。

| 问题 | 修复与保护边界 | 回归证据 |
| --- | --- | --- |
| 旧普通翻译批次错误解除后来新增的 forward-only 保护（P2） | 派发时冻结书籍修订与普通翻译资格，经事件、缓冲和保存传入 SQLite；释放时核对策略创建修订、快照、语言、行双摘要/编辑及元数据版本、实际命中规则与译法。补修、旧派发、缺凭证或不同规则消费均保留保护；恢复同时核对策略引用及创建修订 | 原始真实反例及新/旧/补修/缺证据/不同规则测试；既有中断恢复与端到端消费身份测试 |
| 规则 A→B 后又 B→A→B，旧组撤销覆盖后来人工选择（P2） | 统一 mutation 为实际规则写入生成独立 `write_id`；无关规则和无变化写入保留令牌。撤销比较完整规则凭证，逆操作也产生新令牌；持久化 `rule_restored_from`，仅完整旧令牌匹配的已核验恢复链衔接前组，保留候选和来源 operation_id | 原始 ABA 反例、重开持久化、无关规则修改、连续撤销/重做及重开历史后连续两组撤销 |
| 全局词表载入失败被当空词表，伪造待办并推进基线（P1） | 全局规则读取、候选采用意图准备前、显式本书术语及人工学习有效规则入口检查 `glossary_load_error`。失败保留规则、pending、观察引用，显示路径/原因与重新导入或恢复备份入口 | 本书编辑、候选采用、显式术语回归断言权威状态不变；候选意图不提前提交 |
| 自定义 OpenAI 兼容端点继承 Hunyuan 请求协议（P2） | 保存显式设置 `translation_protocol=openai_chat`，同步内部协议及手动标记并刷新选项 | 调用真实设置保存回调，从 SiliconFlow/Hunyuan 切换；真实兼容 API 经 MockTransport 检查最终 system 消息、术语和 protocol identity |
| 继承补修预览误报没有规则（P3） | 预览统一使用受检 `_current_inherited_rules`；载入失败显示诊断与恢复提示 | 预览回归，断言错误说明而非空规则结论 |
| 生产 UI 与离线协调器职责混淆（P3） | UI 实例改为 `TermWorkLifecycle`；离线 execute/should_dispatch 保留但不接生产。总体方案 §8.1、阶段三与模块说明登记职责 | 生命周期测试与生产调用链检查 |

## 持久格式与兼容

运行库 schema 从 5 升至 6，为 `translation_batches` 增加 `book_revision` 和 `normal_translation`。旧批次默认 `-1/false`，不能凭迁移获得解除保护资格；原消费、费用凭证和快照保留，同批次 ID 的不同新凭证拒绝覆盖。兼容旧 8 字段 batch payload，新路径写 10 字段。

本书 schema 2 增加可缺省的 `forward_only_policy_revision` 与规则 `write_id`。旧策略缺修订时仅接受在当前书籍修订派发且有完整新格式凭证的普通消费；旧批次仍保守保留保护。旧规则加载时令牌为空，后续真实修改才生成新令牌。缺令牌的旧撤销日志在无法证明相等时保守报告冲突，不覆盖后来写入。

## 生产与离线职责

| 入口 | 职责与限制 |
| --- | --- |
| `MainWindow._apply_term_patches_with_history` 调用应用层 `prepare_term_patches` | 生产共享计划与应用链；组合行版本/人工保护、持久费用授权、保存与恢复 |
| `TermWorkLifecycle` | 生产任务停止、恢复、取消令牌；不执行计划，不决定费用 |
| `TermConsistencyCoordinator.execute/should_dispatch` | 离线/单元测试的内存计划与幂等工具；没有生产保存、恢复及持久费用能力，不能用作 UI 执行器 |

```mermaid
flowchart TD
    A[普通批次派发] --> B[冻结书籍修订与规则快照]
    B --> C[正文及消费凭证待保存]
    C --> D{新普通消费及行和规则凭证均匹配}
    D -->|否| E[保存正文并保留保护]
    D -->|是| F[准备策略释放引用]
    F --> G[同事务保存正文元数据与消费]
    G --> H{策略引用和创建修订仍匹配}
    H -->|是| I[发布策略释放]
    H -->|否| E
    classDef proof fill:#bbdefb,color:#0d47a1
    classDef keep fill:#fff3e0,color:#e65100
    classDef save fill:#c8e6c9,color:#1a5e20
    class B,D,H proof
    class E keep
    class F,G,I save
```

## 验证结果

新增回归文件：`tests/test_term_six_guidance_repairs_2026_12_07.py`（16 条通过）。同时增强已有合法保护释放、中断恢复、schema 升级及完整消费身份传递测试，保证新凭证要求不以放宽生产校验满足旧测试。

最终全量前的相关回归：`test_term_consistency_acceptance_repairs.py`、新增六项回归文件、`test_term_sync_undo_integration.py` 共 80 条通过；补强历史重开断言后，连续组撤销与 ABA 两项定向复验通过。首次全量在用户中断时尚未结束，日志保留为 `pytest-interrupted.txt`；其中发现的连续组撤销问题已修复，最终结果另记。

最终全量 `pytest -q`：**2937 passed in 462.28s**，退出码 0。Ruff 检查及格式检查通过（318 文件），Pyright 检查 143 文件，0 错误、0 警告；`git diff --check` 通过。原始审核证据保留，本轮证据单独位于 `docs/verification/term_six_guidance_repairs_2026_12_07/`，其中 `pytest.txt` 为最终全量结果、`pyright.json` 为类型检查、`reproductions.jsonl` 为两项原始反例修复后的输出。

本次未调用在线计费服务，也未完成真实 Tk 交互及打包应用发布验收；设置用例检查真实请求组装，但网络由 MockTransport 替代。
