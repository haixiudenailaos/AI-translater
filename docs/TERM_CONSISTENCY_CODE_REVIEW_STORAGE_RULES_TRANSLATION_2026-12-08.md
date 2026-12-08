# 术语一致性代码审核：存储/身份、规则状态/快照、翻译流程（2026-12-08）

本次针对第四轮报告明确**未完成审核**的三个方向补齐审核：存储与书籍身份、规则状态与快照、翻译流程。结论为 **1 项 P2 + 1 项仍未修复的 P3 + 2 项观察**。本轮只新增报告与一个临时探针，没有修改业务代码。

## 审核口径

以 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` §4–§9 为唯一行为契约，对照阶段一/二/三文档与存储基准。按 2026-12-07 修订，固定耗时与合成体积只作观测；数据完整性、人工保护、费用凭证、持久化级别、格式安全与容量降级按硬约束审核。`storage_preview` 为既定发行安排，不列为问题。

覆盖文件：

| 方向 | 本轮实际阅读 |
| --- | --- |
| 存储/身份 | `book_registry`、`format_receipts`、`book_glossary_store`、`document_state_store`、`book_save_coordinator`（prepare/commit/reconcile/维护）、`autosave`（冻结与结果处理）、`project_repository`（load/save/_bind_book）、`book_write_lease` |
| 规则状态/快照 | `book_state_mutation`、`term_rule_changes`、`term_snapshot_codec`、`immutable_sets`、`term_pending_overflow`、`term_policy_sets`（例外发布）、`book_consistency`、`book_runtime_store`（快照/GC/检查缓存/容量门禁）、`term_check_cache` |
| 翻译流程 | `translator`（run context、每批快照、消费身份、预算回调）、`translation_controller`（协议预检、运行初始化、迟到结果守卫）、`translation_protocol_capabilities`、`glossary_runtime`、`glossary_usage_store`、`main_window`（运行准备/open run/全局观察） |

## 发现

| 编号 | 级别 | 问题 | 建议 | 代码位置 |
| --- | --- | --- | --- | --- |
| 1 | **P2** | 有效规则快照节点由 `import_encoded_snapshot` 写入，**没有准备 token 固定**；JSON 引用在随后的提交中才发布，GC 可在两步之间把节点删掉，留下永久悬空的 `last_observed_effective_rules_ref` | 该节点必须与 `_prepare_snapshot` 一样先登记准备 token（或并入 `BookStateMutation` 的快照准备），JSON 发布成功后才释放 | [term_rule_changes.py:134](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/term_rule_changes.py:134)，[main_window.py:3654](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:3654)，[book_runtime_store.py:2163](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:2163)，[book_runtime_store.py:2043](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:2043) |
| 2 | P3（沿用） | 完成检查结果只保留 4 条，`review_index_ref` 仍可能在引用解除前被裁剪（第三/四轮已报，未修复） | 裁剪前排除 `consistency.review_index_ref` 指向的键；缺页时显式提示“索引已过期” | [book_runtime_store.py:1680](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:1680) |
| 3 | 观察 | `associate_target` / `associate_source` 无序覆盖已有别名，且 `find_by_target` 在 `src/` 内没有调用方 | 若后续要交付“按译文路径显式恢复”，需先补别名冲突检查；否则可不改 | [book_registry.py:353](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_registry.py:353)，[book_registry.py:283](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_registry.py:283) |
| 4 | 观察 | `BookStateMutation.commit` 发布的文档固定清空 `migration_warnings`，新书副本/旧格式升级的提示在第一次状态提交后消失 | 如仍需向用户展示来源提示，应落到独立字段或诊断区，不要复用一次性 warning | [book_state_mutation.py:501](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_state_mutation.py:501) |

### 1. P2：有效规则快照没有准备凭证，GC 与 JSON 发布之间的窗口会删掉被引用节点

**触发条件：** 本书存在有效规则（全局或本书）并发生任一规则变更（正文学习、词表编辑、候选采用、全局观察）；紧接着后台维护线程在“节点已写入 SQLite”与“JSON 引用已发布”之间执行一次 GC。

**代码路径：**

1. [term_rule_changes.py:134](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/term_rule_changes.py:134) 调用 `runtime.import_encoded_snapshot(...)`，随后把 `node.digest` 写入 `consistency.last_observed_effective_rules_ref`；
2. [main_window.py:3656](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:3656) 的全局观察在同一函数内同样直接 `import_encoded_snapshot`；
3. `import_encoded_snapshot`（[book_runtime_store.py:2163](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:2163)）只调用 `save_commit(..., snapshot_nodes=(node,))`，**不写 `prepare_tokens`**；而正常的规则变更路径 `_prepare_snapshot`（[book_state_mutation.py:597](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_state_mutation.py:597)）是有 `put_prepare_token` 的；
4. GC 的引用判定只承认 `translation_batches`、`usage_snapshot_roots`、其他节点的 `base_digest`、`gc_protected_roots`（来自 JSON `*_ref`/`*_digest` 与准备 token）四类（[book_runtime_store.py:2051-2067](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:2051)）。新节点此时四类都不满足。

**本地复现（真实运行库，未发 API）：**

```text
imported node: full 4af11034b214 depth 0
prepare tokens after import: []
gc removed: 1
node still resolvable: False
re-import digest same: True node returned: full
```

即：导入后的节点没有准备凭证，`gc(protected=())` 立即把它删掉；同一内容再次导入才会重建。

**影响：** 若 GC 恰好落在两步之间，随后提交的 `book_glossary.json` 会永久引用一个已删除的快照。之后：

- `_observe_global_glossary` 用 `runtime.resolve_snapshot(ref, verify=True)` 核对旧基线时会抛“缺少快照节点”，代码会设置 `_term_storage_error` 并 `runtime.enhancement_error`（[main_window.py:3619-3633](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:3619)），本书增强功能停摆，直到用户恢复配套备份；
- `prepare_rule_transition` 的撤除保护计算同样会因 `resolve_snapshot` 失败而拒绝提交（[term_rule_changes.py:40-45](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/term_rule_changes.py:40)）。

这违反 §4.3.1“准备 token 临时固定新块，直到发布或明确放弃才释放，防止 GC 在两步间删除它”与“绝不能先发布不存在的引用”。窗口较窄（依赖维护线程恰好命中），但后果是持久化的权威引用损坏，不能靠重试自愈。

```mermaid
sequenceDiagram
    participant UI as 规则提交线程
    participant DB as book_runtime.sqlite3
    participant GC as 维护线程
    participant JSON as book_glossary.json
    UI->>DB: import_encoded_snapshot（无 prepare token）
    GC->>DB: gc(protected=当前JSON引用)
    GC->>DB: 判定无引用，删除新节点
    UI->>JSON: 发布 last_observed_effective_rules_ref=已删摘要
    Note over JSON: 权威状态指向不存在的快照
```

**修复方向：** 让 `import_encoded_snapshot` 的调用方在同一准备作用域内固定节点，例如：

- 由 `BookStateMutation` 承担“有效规则快照”的登记（它已有 `preparation_scope` 与 `put_prepare_token`；把 `snapshot_ref_field` 真正用起来即可）；
- 或在 `import_encoded_snapshot` 增加 `pin=True` 分支，写入 `kind="rule_snapshot"` 的准备 token，并在 JSON 发布成功后按 token 释放。

需同时覆盖 `main_window` 的全局观察兜底分支与 `book_format_migration` 的导入路径。

### 2. P3（沿用）：检查结果裁剪仍可能让 `review_index_ref` 悬空

`save_completed_check` 每次发布后只保留最后 4 条 `term_check_results`（[book_runtime_store.py:1680-1687](C:/Users/Administrator/Desktop/AI-translater-1.6/src/infrastructure/book_runtime_store.py:1680)），删除时没有排除 `consistency.review_index_ref` 指向的键。一次完整检查会写 `check:history-*` 与 `check:<key>` 两条，多次 `applied>0` 的检查或引用推进失败都会把旧引用挤出保留窗口。当前会话有内存计划兜底，重开后“查看待处理”会因缺页得到空列表。

建议与第三轮相同：裁剪前把 `review_index_ref` 对应键排除；缺页显式提示“待处理索引已过期，请重新检查”，不要当作空待办。

### 3. 观察：译文路径别名只写不读

`associate_target`（[book_registry.py:353](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_registry.py:353)）在另存成功后无条件写入 `target_aliases`，与 `register` 合并记录时也没有检查该别名是否已属于另一本书；同时 `find_by_target`（[book_registry.py:283](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_registry.py:283)）在 `src/` 内没有调用方。也就是说“译文别名用于显式恢复”目前没有实际读取路径，别名冲突也不会被任何逻辑观察到。

若后续要交付该恢复入口，需先补别名冲突检查（另一本书已占用同一译文路径时提示而不是覆盖）；若暂不交付，本项不构成缺陷。

### 4. 观察：状态提交清空迁移提示

`BookStateMutation._commit` 构造 `final_document` 时固定 `migration_warnings=()`（[book_state_mutation.py:501-507](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_state_mutation.py:501)）。“已作为新书副本导入……”“已为既有 EPUB 映射目录补充 book_id……”等提示会在第一次规则/状态提交后消失。诊断信息丢失不影响数据正确性，但会让用户后续无法从词表状态看到来源。

## 已核对且未发现问题的关键链路

| 方向 | 结论 |
| --- | --- |
| 写占用与锁顺序 | `publication_lock` = 进程内 RLock + 跨进程文件锁 + 线程局部重入；`save` 顺序为“词表锁 → 发布凭证锁 → registry 锁”，与 `register`/`record_format_publication` 的加锁顺序一致，未发现反向持有 |
| 发布凭证字节一致 | `prepare_publication` 用 `JSONEncoder(ensure_ascii=False, indent=2).iterencode` 计算预期摘要，与 `write_json_atomic` 的 `json.dump(..., ensure_ascii=False, indent=2)` 字节一致，`resume_publication` 不会误判“外部修改” |
| 清单与身份 | `_validate_and_register` 同时核验词表 `book_id`、清单 `book_id`、运行库 `database_uuid`；`load_row_seeds` 失败即抛恢复错误，不创建替代库 |
| 保存中断恢复 | `prepare` 先写清单 pending + SQLite 保存意图；`reconcile_reopen` 区分“有提交行/无提交行”，无提交行时按准备行恢复并标记受影响消费未知；`_pending_row_intent` 对字段类型、行位置、重复索引均拒绝 |
| 规则 CAS 与容量 | `BookStateMutation` 短锁读→准备→长锁内重读 `latest` 比对 `to_dict()` 再发布；待办溢出先写块再发布引用，缺块/摘要不符转 `BookStateConflict` 并暂停增强写入；512 KiB 清单与 4 MiB 待办预算均在提交前检查 |
| 不可变集合 | 512 项分块、版本根共享未变化块、前缀区间不重叠校验、叶块摘要校验、`prepare_tokens` 固定新根；`_reconcile_abandoned_preparations` 用 OS 租约证明中断者不会发布 |
| 快照编码 | 内容摘要仍是完整规范 JSON 的 SHA-256；delta 深度 ≤31、重建 ≤32 节点且逐节点校验摘要；大补丁回退 full；`encode_json` 的区间复用失败即退回完整解析 |
| 翻译协议预检 | `_check_term_protocol` 在 `_begin_run` 派发前检查 `known`/`allows_glossary`，Hunyuan-MT 专用协议按不支持注入登记；`resolve_batch_glossary` 二次校验能力，模式开启时快照不可用直接拒绝发送而不是静默忽略 |
| 每批快照与重试 | `submit_batch` 每批取一次快照；预算超限先删未命中核心再重算，并把精简后的对象回写给 `consumption_identity()`，消费记录与实际注入一致；`_recover_batch` 内重试复用同一对象 |
| 迟到结果守卫 | `_apply_to_document` 的 `_write_rows` 守卫包含 `edit_revision` 与 `metadata_revision`（含已提交元数据回执），并按 `changed_rule_keys` 拒绝规则已变的迟到结果；`_new_run_id` 会重置 `_write_glossary_runtime` 等运行态 |

## 验证

| 检查 | 结果 |
| --- | --- |
| 临时探针 `.tmp_audit_probe_snapshot_pin.py`（真实 `BookRuntimeStore`） | 复现问题 1：导入后 `prepare tokens` 为空，`gc` 删除该节点 |
| 代码路径核对 | 问题 2 的 4 条裁剪限制与 `review_index_ref` 读取点未变；观察 3、4 由静态阅读确认 |

本轮未运行为全量测试（第四轮基线为 2997 passed，其后第六轮修复后为 2991 passed），未发送真实 API 请求，未做真实 GUI/在线计费/断电实验。问题 1 的复现只证明“节点可被 GC 删除”，命中还需要维护线程恰好插入该窗口；本轮未构造真实并发时序。

## 复现命令

```powershell
.venv\Scripts\python.exe .tmp_audit_probe_snapshot_pin.py
```

脚本与既有复现脚本一样是临时证据，不纳入仓库（本轮结束已删除）。
