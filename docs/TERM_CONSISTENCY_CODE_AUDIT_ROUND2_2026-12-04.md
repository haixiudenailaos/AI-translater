# 术语一致性实现代码审核（第二轮，2026-12-04）

> 本文只记录本轮审核结论，未修改实现、测试或设计文档；工作区原有修改和未跟踪文件均保留。
> 审核依据为 [总体方案](TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md) §4–§9、三份阶段说明、
> [存储基准](TERM_CONSISTENCY_STORAGE_BENCHMARK_2026-12-03.md) §5–§7 及两个基准脚本。
> 上一轮 10 项 P1/P2 的修复已逐项复核（见 §4），本轮结论针对**当前工作区**剩余缺口。

本轮确认 **10 项主要问题**（3 项 P1、7 项 P2）与 **3 项次要观察**。代码质量门禁本身是干净的：
Ruff、Pyright、九个重点回归文件与全量测试均通过；问题集中在“失败分支的状态保持”、
“重开核验/恢复未接入生产链”、“容量与维护调度未闭环”三类，而不是语法或测试失败。

| 编号 | 级别 | 问题 | 主要位置 |
| --- | --- | --- | --- |
| 1 | P1 | 重开核验 `verify_reopen` 无生产调用，`pending_save_token`/`save_commits` 开书不核对 | [book_save_coordinator.py:289](../src/application/book_save_coordinator.py#L289)、[main_window.py:2681](../src/ui/main_window.py#L2681) |
| 2 | P1 | 清单 UUID 与运行库不符/运行库缺失时静默丢语言元数据且永不修复 | [book_save_coordinator.py:74](../src/application/book_save_coordinator.py#L74)、[book_registry.py:698](../src/application/book_registry.py#L698) |
| 3 | P1 | 翻译启动失败后不释放书籍写占用（已复现） | [main_window.py:4609](../src/ui/main_window.py#L4609) |
| 4 | P2 | 512 MiB 拒绝级只拦付费派发，不拦本地片段修补/状态写入 | [main_window.py:4950](../src/ui/main_window.py#L4950) |
| 5 | P2 | 开书在 Tk 线程全量读取行元数据，并无条件安排全量回写 | [file_importer.py:430](../src/ui/file_importer.py#L430)、[file_importer.py:568](../src/ui/file_importer.py#L568) |
| 6 | P2 | `BookStateMutation.commit` 持锁完成编码/建快照/SQLite 登记 | [book_state_mutation.py:263](../src/application/book_state_mutation.py#L263) |
| 7 | P2 | WAL 维护失败被归类为“术语元数据未保存”，与事实相反 | [book_save_coordinator.py:241](../src/application/book_save_coordinator.py#L241)、[autosave.py:611](../src/application/autosave.py#L611) |
| 8 | P2 | 运行库 GC 与过期准备块清理未接入生产调度 | [book_runtime_store.py:1243](../src/infrastructure/book_runtime_store.py#L1243) |
| 9 | P2 | 术语一致性 UI 状态机与“查看待处理”聚合入口未交付 | [main_window.py:2097](../src/ui/main_window.py#L2097) |
| 10 | P2 | 删除/缩短文档未提交行删除，旧元数据与分块摘要残留 | [book_runtime_store.py:400](../src/infrastructure/book_runtime_store.py#L400)、[book_save_coordinator.py:253](../src/application/book_save_coordinator.py#L253) |

## 1. 主要发现与证据

### 1. [P1] 重开核验未接入生产调用链

- 证据：`BookSaveCoordinator.verify_reopen`（[book_save_coordinator.py:289](../src/application/book_save_coordinator.py#L289)）
  只在 `tests/test_term_storage_recovery.py`、`tests/test_term_consistency_acceptance_repairs.py` 中调用；
  `grep verify_reopen(` 在 `src/` 无调用点。
- 开书入口 [_on_book_context_ready](../src/ui/main_window.py#L2681) 只创建协调器、恢复语言标注准备记录，
  然后直接 `_observe_global_glossary` / `_reconcile_candidate_adoptions`；
  `pending_manifest_token()` 也只在迁移/核对代码里出现，开书路径没有读取。
- 触发：上次保存“数据库成功、清单失败”或进程在正文写入后中断，清单仍带 `pending_save_token`；
  或正文被外部修改后重开。
- 影响：违反 §4.4「重开先核对清单、数据库 UUID、保存凭证及实际正文」「数据库成功而清单失败：
  吻合才补发布清单」。当前既不补发布、也不把不一致行标待核，下一次保存会直接用新清单覆盖
  未完成凭证，丢失“待核验”状态。
- 建议：在 `_on_book_context_ready` 初始化协调器后执行一次核验：遗留 pending token 时查
  `save_commits`+实际正文分块根，吻合才补发布完成凭证；不吻合保留清单并标记“术语元数据待核验”，
  提供可读状态与重试入口。

### 2. [P1] 清单 UUID 不符或运行库缺失时静默丢失语言元数据

- 证据：`load_row_seeds`（[book_save_coordinator.py:74](../src/application/book_save_coordinator.py#L74)）
  在 `manifest.database_uuid != runtime.database_uuid()` 时只 `logger.warning` 并返回空元组；
  `_restore_row_seeds`（[file_importer.py:551](../src/ui/file_importer.py#L551)）只处理异常，
  该分支没有用户可见提示。
- `DocumentStateStore.complete`（[document_state_store.py:176](../src/application/document_state_store.py#L176)）
  保留传入清单的 `database_uuid`，全仓库没有任何把清单 UUID 重写为当前运行库 UUID 的路径；
  `BookRegistry._validate_and_register`（[book_registry.py:698](../src/application/book_registry.py#L698)）
  只核对 `book_id`，不核对数据库 UUID；`_initialize_book_files` 仅在清单不存在时创建
  （[book_registry.py:685](../src/application/book_registry.py#L685)）。
- 触发：删掉/替换 `book_runtime.sqlite3`，或用旧备份恢复数据库文件但保留清单。
- 影响：逐行语言/来源/人工标记全部退化为未知（后续学习、匹配、保护失效），且清单与运行库
  永久不一致；紧接着 `_maybe_seed_full_metadata`（[file_importer.py:568](../src/ui/file_importer.py#L568)）
  会安排全量回写，把“未知语言”写进新库，用户无从得知原语言证据已丢失。违反 §4.4
  「清单/数据库损坏报告并保留副本，不能当作从未生成而覆盖」。
- 建议：UUID 不符/运行库缺失时进入显式诊断状态（阻止自动增强写入、保留旧库副本、给出恢复入口），
  并在成功核验后把清单 UUID 重绑定为当前库；不得静默继续。

### 3. [P1] 翻译启动失败泄漏书籍写占用（已复现）

- 代码：[_on_text_run_start](../src/ui/main_window.py#L4609) 先 `_acquire_book_write_lease("翻译")`，
  随后三个失败分支（`store is None`、`book is None`、`_begin_term_open_run` 返回空）都直接
  `return False`，没有释放已取得的 lease；`_begin_run` 的异常回滚也只重置控件状态。
- 复现（临时目录 + 真实 `BookWriteLeaseService`，未修改实现）：

```text
start_returned: False
holder_after_failed_start: 主窗口（翻译）
lease_held_by_fake: True
```

- 影响：正文/规则状态不可读时翻译没有启动，但同一输出仍被“主窗口（翻译）”占用；队列任务会一直
  显示“等待书籍写入权限”，直到用户切书、关闭或手动“保存并让出”。这会把一次启动失败放大成
  队列长时间阻塞，也不符合“失败必须保留/释放真实资源”的约定。
- 建议：启动准入改为“先完成状态检查，再取占用”，或在失败分支统一释放
  `_release_book_write_lease()`；补一条“store/book/open_run 准备失败后不持有写占用”的回归。

### 4. [P2] 512 MiB 拒绝级没有阻止本地增强写入

- 证据：容量准入只在付费派发前调用一次（[main_window.py:4474](../src/ui/main_window.py#L4474)）；
  `_allow_paid_term_work`（[main_window.py:4950](../src/ui/main_window.py#L4950)）在
  `CAPACITY_LEVEL_REJECT` 时只返回 `False`。
- 但本地片段修补 `_apply_term_patches_with_history`（[main_window.py:4244](../src/ui/main_window.py#L4244)）、
  人工片段确认、候选采用回执、例外/策略写入都没有容量判断。
- 影响：§4.3 要求“预计超过 512 MiB 的新增增强写入在请求前拒绝”，当前只拒绝 API 请求；
  大书在拒绝级仍可继续增加行元数据、历史组和不可变集合，逼近或越过硬边界后才由 SQLite/磁盘失败
  暴露，且提示不成体系。
- 建议：把容量级别作为**所有增强写入**的准入（至少拒绝级同时阻止本地补丁、例外/回执新增），
  保留免费检查与普通正文保存。

### 5. [P2] 开书在 Tk 线程全量读元数据，并无条件安排全量回写

- 证据：`_commit_session` 明确要求“必须在 Tk 主线程调用”（[file_importer.py:430](../src/ui/file_importer.py#L430)），
  其中调用 `load_row_seeds`（[book_save_coordinator.py:58](../src/application/book_save_coordinator.py#L58)），
  后者用 `runtime.iter_rows(page_size=512)` 把**全部行**读入字典并逐行做两次 SHA-256。
- `_maybe_seed_full_metadata`（[file_importer.py:568](../src/ui/file_importer.py#L568)）在**每次**
  会话提交都调用 `mark_full_metadata_pending()`，没有区分“首次导入/外部变更”和“正常重开”；
  下一次保存因此对十万行全量 `metadata_snapshot(None)` 并 UPSERT。
- 影响：§4.4 要求“加载/摘要验证在后台分块完成”“重开后台全量核验”；当前十万行开书会在 Tk
  回调里做全表扫描，首次保存又退回全量元数据写入，与“只写 dirty 行”的增量保存目标冲突
  （数据正确时不丢内容，但 UI 响应和保存成本明显高于设计预算）。
- 建议：把 `load_row_seeds` 改为后台分块（至少分页 + 让出事件循环），并按“清单/正文核验结果”
  决定是否需要全量元数据初始化；正常重开且逐行摘要全部吻合时不安排全量回写。

### 6. [P2] `BookStateMutation.commit` 在书籍锁内完成编码与快照准备

- 证据：[book_state_mutation.py:276](../src/application/book_state_mutation.py#L276) 进入
  `book_lock(...)` 后依次执行 `transform`、容量收敛、`execution_digest` 比较、
  `_prepare_snapshot`（规范编码、`restore_fragments`、`build_snapshot_node`、SQLite
  `put_prepare_token`/`register_snapshot_node`）以及 JSON 原子保存。
- 影响：§4.3.1 要求“短锁读取修订代，worker 在锁外准备不可变块，最后短锁 CAS 发布”。
  大规则集/长历史链时，编码与 SQLite 写入全部串行在书籍锁上，会阻塞保存 worker、
  全局观察与其他规则提交；虽不产生数据错误，但违反“后台准备不占 book_lock 等待”的明确约束。
- 建议：把 `_prepare_snapshot` 移到锁外（带准备 token），锁内只重读 `state_revision`、
  校验预期旧值与全局版本并发布；补“准备成功/JSON 失败保留准备块”的锁外时序测试。

### 7. [P2] WAL 维护失败被误报为“术语元数据未保存”

- 证据：`BookSaveCoordinator.commit` 在 SQLite 事务和完成清单都已成功后调用
  `self.runtime.maintenance()`（[book_save_coordinator.py:241](../src/application/book_save_coordinator.py#L241)）；
  `maintenance()` 在“长读阻塞 checkpoint 且活动 WAL > 64 MiB”时抛
  `RuntimeStoreError`（[book_runtime_store.py:1239](../src/infrastructure/book_runtime_store.py#L1239)）。
  autosave 把这个异常统一包成 `metadata_error`（[autosave.py:611](../src/application/autosave.py#L611)），
  主窗口显示“正文已保存，术语元数据未保存”并保留 dirty。
- 影响：元数据其实已提交、清单已发布，却按失败处理；dirty 未清会触发重复保存，用户看到的
  原因也不可操作（真实原因是长读/checkpoint，而不是元数据写入）。§4.4 要求“WAL ≥64 MiB
  暂停增强写入并提示”，提示应指向容量/长读，不应伪装成元数据失败。
- 建议：维护失败与元数据提交结果分开建模（例如 `maintenance_paused` 字段），主窗口据此
  暂停增强任务并提示“存储维护受阻”，但不把已成功提交标为失败。

### 8. [P2] GC 与过期准备块清理未接入生产调度

- 证据：`BookRuntimeStore.gc`（[book_runtime_store.py:1243](../src/infrastructure/book_runtime_store.py#L1243)）
  仅被 `docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py:222` 与
  `tests/test_term_consistency_phase1.py` 调用；生产侧 `BookSaveCoordinator.commit` 只调用
  `maintenance()`（仅 checkpoint），`main_window`/`autosave` 没有 GC 调度。
- 准备 token 的 24 小时过期回收也只在 `gc()` 内执行，因此发布失败留下的准备块不会被生产路径清理。
- 另一个接入风险：`gc()` 的根集合来自 `translation_batches`、`row_rule_usage`、调用方
  `protected` 与 base 闭包，**不自动包含** `consistency.last_observed_effective_rules_ref`
  等状态引用；若按现状接入且调用方不传 protected，会删除观察基线与策略依赖的快照。
- 影响：违反 §4.4「每完成 100 个派发批次或空闲 5 分钟安排有界引用清理」；长期运行后孤立节点与
  准备块只增不减，容量分级会更早触发。
- 建议：在单书协调器内按派发计数/空闲计时调度 `gc`（每轮 ≤1000 项、可取消），并把当前书籍
  状态/备份/撤销日志/运行/准备 token 的引用显式传入 protected。

### 9. [P2] UI 状态机与“查看待处理”聚合未交付

- 证据：`_update_term_control_states`（[main_window.py:2097](../src/ui/main_window.py#L2097)）只开关
  按钮；全仓库检索“已启用，待翻译 / 翻译中保持一致 / 译后检查中 / 本地修补中 / 重译中 / 已同步 /
  部分待处理 / 已关闭”与“查看待处理”均无命中（仅零散 `update_status` 文本与消息框）。
- 影响：§5.1 要求状态文字、停止/查看待处理/重试三个动作，且“已完成全文术语同步”只在计划判定
  fully synced 时出现；当前用户无法从固定区域判断“模式启用”和“结果是否已同步”的区别，
  待应用/待核/语言未知/失败也无法聚合定位（各入口仍可分别操作，但缺统一视图）。
- 建议：新增不可变 `TermConsistencyUiState`，由模式、计划结果和协调器结果驱动；主界面固定
  状态行 + 三个动作，状态文案与计划分类严格对应。

### 10. [P2] 删除/缩短文档未提交行删除，旧元数据与分块摘要残留

- 证据：`BookRuntimeStore.save_commit` 支持 `deleted_row_ids`（[book_runtime_store.py:400](../src/infrastructure/book_runtime_store.py#L400)、
  删除逻辑在 411–414），但全仓库无调用方；`BookSaveCoordinator.commit` 不透传删除集合。
  `_chunk_digests`（[book_save_coordinator.py:253](../src/application/book_save_coordinator.py#L253)）
  在文档变短时只重算 `range(total_chunks)`，不删除 `chunk_digests` 中多余的旧块；
  由于 `len(existing) != total_chunks` 持续成立，之后**每次保存都会全量重算分块摘要**。
- 触发：同一本书原文被编辑为更少行后重新导入（同路径复用 book_id），或未来加入删行操作。
- 影响：§4.4 要求“删除/移位增量提交”；当前 `document_rows`/`row_rule_usage`/`row_rule_hits`
  保留已不存在的行，`chunk_digests` 保留旧块，十万行书每次保存多出全量分块哈希成本，
  存储只增不减；虽不直接改写正文，但“已保存状态”与实际文档行数不一致。
- 建议：在保存快照中携带被删除/移出的稳定 row_id 集合（与新旧 row_count 一并冻结），
  同一事务删除对应行/消费/命中并清理过期 chunk；补“缩短文档/中间插入”的回归。

## 2. 次要观察

| 编号 | 级别 | 观察 | 证据 |
| --- | --- | --- | --- |
| A | P2 | 关书/切书在 Tk 线程执行 `wal_checkpoint(TRUNCATE)` 与 schema 迁移（v1/v2→v3 的整表复制），长读时最多阻塞 `busy_timeout` 5 秒 | [book_runtime_store.py:307](../src/infrastructure/book_runtime_store.py#L307)、[book_runtime_store.py:359](../src/infrastructure/book_runtime_store.py#L359)、[main_window.py:2700](../src/ui/main_window.py#L2700) |
| B | P2 | 队列注册在进程内 `try_acquire` 失败时未重置 `_last_write_conflict`，管理器的“无法加入队列”分支可能显示上一次的占用方；与“可见等待”语义不一致 | [queue_scheduler.py:1206](../src/core/queue_scheduler.py#L1206)、[concurrent_manager.py:283](../src/core/concurrent_manager.py#L283) |
| C | P2 | `UsageSnapshotBuilder` 的结构化/JSON 两条缓存互相清空；新 delta 节点插入前不校验 base 是否已存在（当前由外键报错兜底，失败窗口靠 `reset_after_failure` 恢复），诊断信息不明确 | [glossary_usage_store.py:186](../src/application/glossary_usage_store.py#L186)、[book_runtime_store.py:500](../src/infrastructure/book_runtime_store.py#L500) |

## 3. 上一轮 10 项修复的复核结论

| 上轮编号 | 结论 | 复核依据 |
| --- | --- | --- |
| 1 自动保存与自身占用冲突 | 已修复 | lazy writer 借用主窗口有效 lease；`_save_book_document` 对同一输出复用已持有 lease |
| 2 Ctrl+S 绕过占用/同代提交 | 已修复 | 控制器 `save_document` 注入主窗口统一保存；另存路径仅成功后登记 |
| 3 词表窗口覆盖过期状态 | 已修复 | `_apply_book_change` 在 `BookStateMutation` 中基于最新文档做字段补丁与 CAS，实体冲突拒绝 |
| 4 全局观察丢失撤除保护 | 已修复 | `_observe_global_glossary` 读取 `last_observed_effective_rules_ref`，经 `prepare_rule_transition` 计算撤除策略；旧快照缺失时暂停 |
| 5 恢复未校验引用闭包 | 已修复 | `restore_backup` 在独占写权限下验证身份/UUID/凭证/引用并回退恢复快照 |
| 6 消费快照失败误报成功 | 已修复 | `_start_save` 捕获 provider 异常写入 `metadata_error`；`_on_save_result` 保留 dirty 并持久化待核 |
| 7 单元格撤销不恢复元数据 | 已修复 | `CellEditCommand` 保存前后完整行语义与版本，`restore_cell_state` 条件递增 |
| 8 自动补修跳过稀疏重译 | 已修复 | `_watch_term_open_run` 成功后以 `allow_auto_paid=True` 接续；普通保存/重开仍只免费检查 |
| 9 pending 超限丢历史关联 | 已修复 | `commit` 容量分支保留旧组/日志/旧译法，无法保留时拒绝提交 |
| 10 候选 UI 重试不幂等 | 已修复 | `adopt_candidate` 按候选/语言/修订/值摘要复用 operation_id；UI 不强制传 ID |

## 4. 验证记录

| 检查 | 结果 |
| --- | --- |
| 重点回归（9 个文件：audit/review/phase1/planning/storage/language/undo/candidate/acceptance） | **254 passed，52.39s** |
| Ruff check | 通过（All checks passed） |
| Pyright | **0 errors, 0 warnings** |
| 全量 pytest（排除既有 Tcl 环境用例） | **2492 passed, 1 deselected，261.81s**；命令：`pytest -q --deselect tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_render_generation_cancels_stale_chunks` |
| 写占用泄漏复现 | 已执行；真实 `BookWriteLeaseService`，失败启动后 holder 仍为“主窗口（翻译）” |
| 基准数据一致性 | `term_runtime_gate_final_2026_12_04.jsonl` 与基准文档 §7 的初建/历史/p95/编码次数逐项吻合；本轮未重跑十万行基准 |

未执行：在线供应商 API、35 组真实 GUI 录制、修改后的十万行生产基准、旧版二进制降级实机测试。
既有 `tests/` 中没有冻结的旧读写器目录，§4.5 ①–⑤ 的“旧版真实行为”回归仍缺（上轮 P1-1），
`docs/` 也没有 GUI 录制材料（上轮 P1-3）；这两项属于交付材料缺口，不因本轮单元测试通过而消失。

## 5. 建议修复顺序

1. 先修 P1 保存/占用链：重开核验接入（1）、UUID 失配显式诊断（2）、启动失败释放占用（3）。
2. 再闭环容量与维护：拒绝级阻止增强写入（4）、GC/准备块调度与根集合（8）、WAL 维护结果分账（7）。
3. 然后处理性能与格式增量：开书后台分块与按需全量元数据（5）、锁外准备快照（6）、删除/移位提交（10）。
4. 最后补 UI 状态机（9）与次要观察 A–C，并补齐旧读写器降级测试与 GUI/基准材料。
