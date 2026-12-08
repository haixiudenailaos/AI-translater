# 术语一致性：按开发指导文档审核（2026-12-07）

后续状态：本报告保留修复前审核结论；两项问题及用户补充的四项问题已完成修复，全量 2937 条测试通过，结果见 [六项修复记录](TERM_CONSISTENCY_SIX_GUIDANCE_REPAIRS_2026-12-07.md)。

## 结论

本轮发现两项可复现的 P2 正确性问题：旧翻译批次保存会提前解除后来建立的“仅向后生效”保护；规则经后续人工编辑改回同值后，旧组撤销仍会覆盖用户后来的规则选择。两项均涉及总体方案的强制保护契约，应在开放相关自动写回/组撤销能力前修复。

现有全量回归 2921 项通过，Ruff、格式检查和 Pyright 通过；这不能覆盖本报告新增的两个反例。审核未修改业务源码或既有测试，仅新增本报告与隔离复现材料。

## 依据、范围与判定口径

以 [总体方案](TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md) 为唯一规范权威，重点核对 §4–§9，并结合以下阶段与实验材料：

- [阶段一：身份、格式、SQLite、迁移、占用与恢复](TERM_CONSISTENCY_PHASE1_STORAGE_2026-12-03.md)
- [阶段二：翻译约束、消费链、补修与语言标注](TERM_CONSISTENCY_PHASE2_TRANSLATION_2026-12-03.md)
- [阶段三：人工学习、候选 schema 2、AI 编辑与撤销](TERM_CONSISTENCY_PHASE3_EDITING_2026-12-03.md)
- [存储与历史基准](TERM_CONSISTENCY_STORAGE_BENCHMARK_2026-12-03.md)
- [delta 实验脚本](benchmarks/term_storage_delta_benchmark_2026_12_03.py) 与 [完整历史实验脚本](benchmarks/term_history_benchmark_2026_12_03.py)

代码的实现意图是把规则、稳定行身份、消费快照、恢复凭证、费用授权与人工操作串成可恢复的一致性闭环。本轮沿这些提交和恢复链审核当前工作区实现，包含未提交文件；已有审核/修复记录只作背景，不替代当前代码证据。

遵循文档 2026-12-07 更新：固定耗时、合成体积、进程峰值与 UI 分片数字只作观测参考，不把旧基准阈值作为缺陷或发布门禁。本轮未为追逐数值重跑长基准；提交顺序、引用完整、历史未知保护、人工保护、费用与容量约束仍按强制契约核对。

## 问题表

| 编号 | 问题 | 建议 | 代码链接 |
| --- | --- | --- | --- |
| 1 · P2 | 旧批次消费保存仅凭行 ID 解除新建的前向保护 | 以派发时的规则/策略凭证核验，只释放保护建立后按相应新规则派发并成功提交的行 | [book_save_coordinator.py:411](../src/application/book_save_coordinator.py:411) |
| 2 · P2 | 后续人工编辑 B→A→B 后，旧组撤销把最新 B 覆盖为 A | 引入独立且单调的规则写入版本/凭证，组日志与逆操作按该凭证检查冲突 | [term_group_undo.py:212](../src/application/term_group_undo.py:212) |

### 1. 旧批次保存提前解除“仅向后生效”保护

**位置：** `src/application/book_save_coordinator.py:411–415`；调用处 `:308` 将本次消费记录的全部 `row_id` 传入 `_prepare_forward_release`。删除保护的条件只检查行 ID，没有核验对应批次是在保护建立前还是之后派发，也没有核验它是否消费了该策略对应的新规则。

**触发路径：**

1. 本书规则为 `Alice → Old`，继承规则为 `Alice → Inherited`；普通翻译批次按旧本书规则冻结并派发。
2. 用户删除本书覆盖，系统对已有译文建立前向保护，阻止其自动切换为继承译法。
3. 此前派发的普通旧批次迟到成功并保存。普通模式允许保存这种仍有效的正文；`translation_controller.py:412–416` 只给 `retranslate` / `term_recheck` 建立规则过期拒绝守卫。
4. 保存器仅因该行有消费记录便移除刚建立的保护。随后完整历史检查对该行生成 `Old → Inherited` 片段修补。

**契约与影响：** 总体 §7.1 第 462 行明确规定，只有“后续按新规则派发的正常整行翻译成功提交”才能据此释放该行保护；普通旧批次按 §8.2 可保存并不等于它取得了释放新保护的资格。这会让撤除覆盖后的已有正文重新进入自动改写范围。

**复现结果：** `policy_before=1`、`policy_after=0`、`saved=true`；真实 `build_history_plan` 返回 `history_complete=true`、`history_unknown=[]`、`next_patches=1`。复现消费数据包含完整十字段 payload、原/译文 SHA-256 及元数据/编辑修订，排除了因历史证据缺失而只能待核的情况。脚本确认生成错误修补计划，没有对用户真实正文执行修补。

**建议：** 将释放资格绑定到派发时冻结的规则与策略版本/令牌，按规则键和行核验。普通旧批次正文照常保存，但缺少“保护建立后按新规则派发”证据时保留保护。保持现有保存准备、提交与崩溃恢复顺序，不能用提交发生在撤除之后替代派发凭证。

```mermaid
flowchart LR
    A[旧规则批次已派发] --> B[撤除覆盖并建立保护]
    B --> C[旧批次迟到保存]
    C --> D[仅按行 ID 删除保护]
    D --> E[完整历史检查生成继承译法修补]
    style A fill:#bbdefb,color:#0d47a1
    style B fill:#c8e6c9,color:#1a5e20
    style C fill:#bbdefb,color:#0d47a1
    style D fill:#fff3e0,color:#a63c00
    style E fill:#fff3e0,color:#a63c00
```

### 2. 同值回环绕过规则组撤销的后续编辑保护

**位置：** `src/application/term_group_undo.py:212–216` 只比较当前规则与旧组的序列化写后值。关联原因在 `src/application/book_state_mutation.py:110–115`：`merge_alias_replacement` 保留原 `operation_id`，而当前规则缺少另一个独立写入版本参与该守卫。

**触发路径：**

1. 原人工学习组将规则从 A 改为 B；生产入口 `main_window.py:1400–1406` 使用 `origin=user_edit`、`operation_id=group_id`。
2. 用户后来在词表中手动保存为 A，再保存为 B。词表编辑同为 `user_edit`，`_upsert_book_rule` 经 `merge_alias_replacement` 保留原操作来源。
3. 退役译法集合也随 A/B 替换恢复原状，当前完整规则字典再次等于旧组写后值；实体 `execution_revision` 已由 2 增至 4，但组撤销未核验这一变化。
4. 撤销旧组时没有报告后续修改冲突，规则被恢复为 A，覆盖了用户后来明确保存的 B。

**契约与影响：** 总体 §6.3 第 435 行要求本书规则按写后值/摘要及修订凭证条件恢复，保留后来的规则修改，版本单调提升。值相等只说明当前译法相同，不能证明期间没有新的人工写入。该问题会使历史组撤销越过后续操作边界。

**复现结果：** `rule_equal_after_later_edits=true`、实体修订 `2 → 4`、`restored_rules=1`、`failed_rules=0`、`final_target=A`。原组及后续词表编辑的来源均与生产人工编辑链一致。

**建议：** 保留候选/采用来源字段；另为规则绑定维护持久、单调的写入修订或唯一写入令牌，真实后续编辑必须更新它。组日志记录该凭证，undo/redo 比较并沿已验证逆操作链更新。不要把 `operation_id` 同时当作来源和写入版本，也不要用全书版本阻断其他规则的无关编辑。

```mermaid
flowchart LR
    A[原组 A 改为 B] --> B[后续人工 B 改为 A 再改为 B]
    B --> C[规则值和来源再次相同]
    C --> D[组撤销只比较规则字典]
    D --> E[最新人工 B 被恢复为 A]
    style A fill:#bbdefb,color:#0d47a1
    style B fill:#c8e6c9,color:#1a5e20
    style C fill:#fff3e0,color:#a63c00
    style D fill:#fff3e0,color:#a63c00
    style E fill:#fff3e0,color:#a63c00
```

## 验证证据

- 全量回归：`2921 passed in 432.84s (0:07:12)`，退出码 0；[完整日志](verification/term_guidance_audit_2026_12_07/pytest.txt)。
- `ruff check src tests docs/benchmarks main.py` 通过；同范围 `ruff format --check` 显示 `317 files already formatted`。整理证据后包含新增复现脚本再查，318 个文件均已格式化，Ruff 仍通过；[检查输出](verification/term_guidance_audit_2026_12_07/checks.json)。
- Pyright：`0 errors, 0 warnings, 0 informations`；[日志](verification/term_guidance_audit_2026_12_07/pyright.txt)。保持仓库固定版本，升级提示不计为代码缺陷。
- `git diff --check` 通过；既有 LF/CRLF 提示不作为问题。
- 历史实验脚本的 `check_fragment_encoding()` 规范编码 oracle 通过；此项不是完整历史/生产性能基准验收。
- [两项隔离复现脚本](verification/term_guidance_audit_2026_12_07/reproduce_findings.py) 使用临时书籍、真实存储和应用函数，不调用在线 API，不读写用户真实书籍；[本次输出](verification/term_guidance_audit_2026_12_07/reproduction.jsonl)。

从仓库根目录复现：

```powershell
.venv\Scripts\python.exe docs/verification/term_guidance_audit_2026_12_07/reproduce_findings.py
```

两位独立复核者分别检查了全部两项的存在性、生产可达性、严重程度与误报条件；最终逐项结论见下表。复现脚本是审核证据，不代替后续修复应添加的回归测试。

| 问题 | 复核 A | 复核 B | 共识 |
| --- | --- | --- | --- |
| 1 | 确认 P2 | 确认 P2 | 2/2，高置信度 |
| 2 | 确认 P2 | 确认 P2 | 2/2，高置信度 |

复核 B 特别检查了控制器的规则过期守卫：`:1285` 从 `_write_glossary_runtime` 读取，普通模式该值为 `None`，所以不会进入 `:1323` 的规则匹配拒绝分支，不能挡住问题 1。对于问题 2，提交时的文档 CAS 使用即时读取的当前版本，只保护此次提交竞争，不能识别此前已经完成的 A/B 回环编辑。

## 验收边界

正式入口 `main.py:36` 仍选择 `FeatureLevel.STORAGE_PREVIEW`。本报告是代码与离线验证结论，不能据此宣告三阶段或发布验收全部完成。真实 GUI 场景矩阵、在线协议与计费，以及 Tk 实际自动保存/恢复仍需各自的功能证据；本轮没有完成这些独立验收，也没有把材料缺失另列为第三项代码缺陷。

两个新增反例未修复，审核结论为需修正上述正确性问题后复验。
