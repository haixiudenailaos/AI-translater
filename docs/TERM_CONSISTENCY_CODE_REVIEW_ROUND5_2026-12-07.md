# 术语一致性开发审核：第五轮（2026-12-07）

本轮发现 4 项 P2 问题，均经隔离复现及两名独立复核者确认。审核未修改业务代码。

修复状态（2026-12-07）：以下 4 项及用户补充的 2 项偏差均已修复；实现和最新验证结果见 [第五轮修复闭环](TERM_CONSISTENCY_ROUND5_REPAIRS_2026-12-07.md)。下文保留修复前的审核证据。

依据为总体方案《TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md》§4–§9，以及阶段一、阶段二、阶段三、存储基准说明和两份基准脚本。按总体方案 2026-12-07 的调整，固定耗时、合成体积、进程峰值只作观测；持久化、保护、容量降级和缓存契约仍需满足。本轮覆盖当前工作区实现，包括未跟踪的新增模块，未把历史测试日志作为本轮通过证据。

实现意图：通过每书 SQLite 保存不可变快照、逐行消费和恢复凭证，以书籍 JSON 原子发布规则及待办，连接翻译、人工学习、候选采用和组撤销。

| No. | 问题 | 修复建议 | 代码位置 |
| --- | --- | --- | --- |
| 1 | P2：损坏候选重建未更新发布凭证，重建后仍不可用 | 备份损坏文件后执行准备、原子写入、发布凭证确认，并检查重读结果 | [candidate_store.py:242](/C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/candidate_store.py:242)，242–244 |
| 2 | P2：容量暂停缺少恢复阈值与明确继续条件 | 持久保存容量暂停；低于 256 MiB、校验且用户继续后才解除 | [main_window.py:7300](/C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:7300)，7300–7306 |
| 3 | P2：正文人工学习未解除对应的仅向后生效保护 | 通过统一规则转换准备保护、规则和待办，并同次 CAS 发布 | [main_window.py:1425](/C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:1425)，1425 |
| 4 | P2：不变派发仍反复完整编码并计算注入摘要 | 对实际注入集合及执行值使用有界缓存，复用已核验摘要和 payload | [glossary_runtime.py:77](/C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_runtime.py:77)，77–80 |

## 1. 候选重建与旧发布摘要冲突

触发条件：候选曾正常保存，因而存在 `format_publication.json`；随后候选主文件损坏，用户确认重建，且新内容与原发布内容不同。

`rebuild_corrupt` 保留坏文件并写入新 JSON，却没有执行正常保存使用的 `prepare_publication` / `record_publication`。随后 `load` 仍按旧摘要校验，返回 `None`；方法未传播该失败，后续普通保存也因损坏状态被拒绝。正常扫描或人工处理过候选的书籍会遇到这个恢复失败。

隔离复现：临时目录内 `save(old)` → 写入损坏字节 → `rebuild_corrupt(fresh)`。结果：坏文件备份存在，但重读为 `None`，错误为“与已发布的格式/摘要不符”，下一次 `save` 仍被阻止。现有损坏重建测试从未建立发布凭证的坏文件开始，未覆盖此条件。

建议复用可中断恢复的发布协议，不能直接清除或绕过摘要校验。对应阶段三候选损坏恢复及格式发布契约。

## 2. 容量降级过早恢复付费

`_allow_paid_term_work` 只判断当次容量，进入保守状态的历史没有参与准入。容量从 400 MiB 降到 300 MiB，便返回允许；降到 240 MiB 时还会自动清除容量暂停原因。自动补修路径在 `main_window.py:6617–6655` 可直接使用这个准入，不经过本次费用确认。

隔离复现：调用实际准入方法，只替换容量读取和 UI 输出，序列 `400 → 300 → 240 MiB` 得到 `False → True → True`，最后暂停原因为空。未分配大库、未调用 API。

总体 §4.3（第 193 行）和验收项 35 明确要求：降到 256 MiB 以下，完成校验并经用户继续后才恢复付费，不因 GC 自动派发。应保留每书容量暂停锁定状态，免费检查或维护完成不能自行解除；显式继续入口也须先验证恢复阈值。

## 3. 人工学习遗漏保护解除

`_on_manual_target_edit` 的转换只调用 `merge_term_change`，最终直接返回 `updated`，没有通过 `prepare_rule_transition` 发布保护变化。后续观察器也无法补齐：其传入的前后文档相同，未传递本次采用键；全局摘要未变化时还会直接返回。

隔离复现使用真实书籍 JSON、SQLite、人工学习入口和规划器：

1. 本书有 `Alice → Old`，全局为 `Alice → Approved`；两行译文分别为 `Approved arrived.`、`Old arrived.`。
2. 删除本书覆盖，通过正常转换建立两行继承规则的仅向后生效保护。
3. 第一行正文依次人工编辑 `Approved → New → Approved`，两次均成功学习为正式本书规则。
4. 保护引用保持不变，仍含两条策略；第二行继续出现在 `protected_indices=(1,)`，没有补丁或重译计划。

总体 §7 的撤除规则及末尾补充（第 827 行）要求，明确重新采用或替换对应绑定，应解除相关保护，即使与继承规则同值。应让人工学习沿用统一转换准备，在一次 JSON CAS 中发布规则、待办和对应保护解除，并保留无关键的保护。

## 4. 注入摘要未使用不变集合缓存

每次 `resolve_batch_glossary` 都调用 `snapshot.injection_digest`，继而进入 `_rules_digest`，完整构造规则身份列表、`json.dumps` 和 SHA-256。即使快照对象与实际注入集合完全相同也重复执行。

隔离计数：同一不可变快照及同一命中输入，连续 10 次派发解析，完整 `_rules_digest` 调用 10 次。独立复核还对同一 1000 条规则注入集合执行 3 次，观察到每次均完整处理 1000 条规则。

这里已有 `_execution_fragment` 的 LRU，不能将问题描述成每批都重新编码每条发送规则值。缺陷是缺少实际注入集合层面的已核验摘要和完整 payload 复用，尤其注入摘要仍每批全量序列化、哈希。总体 §4.3.2 第 221–225 行明确要求不变派发免重编码/重哈希，并计入发送路径；这项交付契约不受固定性能时间改为观测指标的调整影响。

建议使用含规范语言、有效执行身份、实际注入键集合、选择配置、能力及编码版本的有界缓存；不能仅按书籍修订缓存而忽略批次命中变化，也不能改用修订号替代内容摘要。

## 调用及提交链

```mermaid
flowchart LR
    A[规则或正文人工学习] --> B[准备快照与保护变化]
    B --> C[JSON CAS 发布规则与待办]
    C --> D[免费规划和本地修补]
    D --> E{需要付费补修}
    E -->|是| F[容量恢复条件与请求前凭证]
    F --> G[稀疏派发并保存消费]
    classDef prepare fill:#bbdefb,color:#0d47a1
    classDef gate fill:#fff3e0,color:#e65100
    class B,C prepare
    class E,F gate
```

```mermaid
flowchart LR
    A[确认重建候选] --> B[备份损坏主文件]
    B --> C[写入新 JSON]
    C --> D[按旧发布摘要校验]
    D --> E[仍判损坏并阻止后续保存]
    B -.修复流程.-> F[准备发布凭证]
    F --> G[原子写入并确认新摘要]
    G --> H[重读验证成功]
    classDef bad fill:#ffebee,color:#b71c1c
    classDef good fill:#c8e6c9,color:#1a5e20
    class C,D,E bad
    class F,G,H good
```

## 本轮验证与边界

- 全量 pytest：2942 passed，390.22 秒。
- Ruff 检查通过；格式检查：317 files already formatted。
- Pyright：143 个文件，0 errors / warnings。
- 四项问题分别以临时目录、真实生产函数或容量替身复现，两名独立复核者均逐项确认；未发送真实 API 请求。
- 未执行真实 GUI、在线 API 和真实自动保存节奏的完整验收；基础检查通过不等于这些端到端门禁已经通过。
- 组逆操作仅有 intent、缺少 effects 的崩溃窗口已由阶段三追加条款明确转人工核对，本轮不作为缺陷。
- 未因固定性能参考值判缺陷，也未为追求参考耗时重复跑大型基准。
