# 术语一致性：剩余问题与交接任务（2026-12-04）

> 2026-12-04 第二轮更新：本文下列条目保留为历史交接记录；本轮已修复 P0-2 队列等待、
> 主窗口占用释放时机及本文未列出的协议/普通运行登记/停止恢复/人工权限/费用身份问题。
> 当前修复范围和验证以 [第二轮修复记录](TERM_CONSISTENCY_REVIEW_FIXES_2026-12-04.md) 为准；
> P0-3 全局观察差异、P0-4 重开清单恢复和其他独立验收缺口仍须按其各自范围处理。


用途：交接给下一个开发者/AI，继续按总体方案完成剩余工作。**当前工作区是唯一事实来源**，本文只列
“尚未完成或尚未验证”的部分，并写清证据、期望行为、修改位置与验收方式。规范以
[总体方案](TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md) §4–§9 与三份阶段说明为准；本文不重复规范全文。

---

## 0. 当前状态（先读，避免重做）

### 0.1 已实现且已有自动化测试

- 书籍身份 `BookRegistry` / `BookContext`、`books/<book_id>/` 布局、TXT/EPUB/剪贴板别名、
  EPUB 复制分叉（运行库一致性备份）、`books/registry.json`。
- 本书词表 schema 2 + `consistency` 唯一状态；schema 1→2 **落盘前**升级备份
  （`format_backups/glossary_schema1_*/manifest.json`）。
- 统一提交 `BookStateMutation.commit`（先 SQLite 快照+准备 token，再 CAS 发布 JSON 规则/pending/引用）。
- 运行库 `book_runtime.sqlite3`：`document_rows`、`chunk_digests`、`save_commits`、
  `translation_batches`、`row_rule_usage`、`row_rule_hits`（WITHOUT ROWID）、`rule_snapshots`
  （full/delta，31 层上限、25% 大补丁回退 full、8 项/8 MiB 缓存）、`prepare_tokens`、attempt 表。
- 保存链：`BookSaveCoordinator` + autosave 同代保存（清单 pending → 正文 → SQLite 事务 → 清单完成）；
  `load_row_seeds` 按双摘要恢复元数据，并校验清单/运行库 `database_uuid`。
- 模式与任务覆盖：`term_consistency_enabled` 存本书 JSON；主窗口勾选后
  `translator.force_glossary_injection` 覆盖旧全局 `glossary_injection_enabled=False`；队列不继承。
- 计划器 `build_term_consistency_plan`、历史滚动 `build_history_plan`、协调器
  `TermConsistencyCoordinator`（签名复用、尝试键/费用上限、停止令牌）。
- 语言标注（S2-8）：显式语言对话框、单行/多选/范围、覆盖确认、空译文跳过、日志先写意图再改文档、
  独立 undo/redo、只免费重算。
- 人工学习、组撤销/重做、`edit_id` 两栈协调、词表窗口草稿/采用（schema 2）、候选 intent/receipt、
  `reconcile_adoption_receipts`（开书补齐）、采用走统一规则提交（`rule_transform` 保留实体归属）。
- “应用待应用的人工术语片段…”：确认后只改确定片段，并入同一次协调器执行。
- 继承规则补修、前向生效策略集合、恢复新版备份/外部修改导入/兼容副本导出、设置页路径预览与迁移。
- 主窗口写占用（本轮刚加入，见 P0-1）：保存前获取、冲突保留 dirty 并重试、翻译/重译/选中行/超长
  入口获取、停止/保存成功/切书/关闭释放、“保存并让出书籍写入权限…”菜单。

### 0.2 最近一次已验证的门禁

在加入“主窗口写占用”之前：`pytest` **2403 passed, 1 deselected**；`ruff check` / `ruff format --check`
全过；`pyright` 0 error。**写占用相关代码尚未跑完整门禁**（见 P0-1）。

### 0.3 已知环境问题（不要误判为代码缺陷）

`tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_render_generation_cancels_stale_chunks`
在本机失败：Python 3.14 的 Tcl 安装缺少 `scrlbar.tcl`，无法创建 Tk 根。跑全量时用
`--deselect` 排除该项。

---

## 1. P0：功能/契约未完成

### P0-1 主窗口写占用刚实现，必须补跑门禁并覆盖关键路径

- 现状：本轮在 `src/ui/main_window.py` 加入
  `_release_book_write_lease` / `_acquire_book_write_lease`（约 L2081–2144）、
  `save_and_yield_book_write`（约 L2146）、保存前获取（约 L2196）、保存成功释放（约 L2216）、
  翻译/重译/选中行/超长入口获取、停止按钮释放、切书与关闭释放、工具菜单入口。
- 已有单元测试：`tests/test_term_consistency_acceptance_repairs.py::test_book_write_lease_blocks_same_output_and_reports_holder`。
- 待办：
  1. 跑 `ruff check .`、`ruff format --check .`、`pyright`、全量 `pytest`（命令见 §5）。
  2. 补一条“冲突时保留 dirty 并重试”的测试：伪造 `BookWriteLease` 被占用 → `_schedule_save_to_target`
     不启动写入、状态为“等待书籍写入权限”、`root.after` 被登记；释放后重试可保存。
  3. 检查释放时机：`_on_save_result` 仅在非翻译中释放；关闭窗口的释放必须在
     `flush_pending_save` + `_autosave.close()` 之后（当前已如此，勿提前）。
  4. 检查 `_acquire_book_write_lease` 在测试替身（`MainWindow.__new__`）上不得抛 AttributeError。

### P0-2 队列冲突目前是“注册失败”，规范要求“可见等待”

- 规范：§4.1.1「主窗口已有未保存编辑或翻译写会话；队列写相同输出/映射 → 队列进入可见
  ‘等待书籍写入权限’，列出占用方、资源及取消/重试；不当作 API 失败，不计请求次数……等待任务
  不占模型并发槽」。
- 现状：`src/core/queue_scheduler.py` 的 `_acquire_output_lease`（约 L3046）在冲突时返回阻止原因，
  `register_task` 直接失败，`src/core/concurrent_manager.py` 抛
  `RuntimeError("无法加入队列：<原因>")`。用户必须手动重试，没有“等待中”任务。
- 需要实现：
  1. 任务注册时若仅因写占用冲突失败，进入 `WAITING_WRITE_LEASE`（或复用 `PARTIAL` 前的等待态）
     的持久任务状态，`wait_reason`/占用方/资源可由 UI 读取；`concurrent_window` 状态列已支持
     `wait_reason`（`src/ui/concurrent_window.py` 约 L390），直接复用。
  2. 等待期间不占 API 并发槽、不计 API 失败/重试次数；调度循环周期性重试获取占用（有界退避）。
  3. 提供“取消等待”“立即重试”动作；获取成功后自动继续原任务，不重建任务。
  4. 补回归：`tests/test_queue_scheduler_compatibility.py` 或新用例覆盖
     “冲突→等待→释放→自动继续”“取消等待不产生 API 请求”“等待不占并发槽”。

### P0-3 全局词表观察不处理“替换/撤除”，前向策略未建立

- 规范：§4.3「重开解引用 `last_observed_effective_rules_ref` 比较最新有效规则，补记新增/替换/撤除
  及仅向后生效策略」；§7.1「撤除操作形成按规则键/当前执行摘要记录的‘仅向后生效’策略」；
  场景 27「全局保存后当前书籍尚未来得及记待办就退出，重开能区分新增/替换与撤除」。
- 现状：`src/ui/main_window.py::_observe_global_glossary`（约 L2555）只把“全局有、本书没有”的
  **新增键**登记为 pending；同一键的目标被替换、或全局撤除该键时不会记录，也不会写入
  `forward_only_policies_ref`。因此删除全局规则后，已有正文可能被后续全检当成“违规定义”重译。
- 需要实现：
  1. 读取/快照旧的有效规则（`last_observed_effective_rules_ref` 指向的 SQLite 快照；旧摘要缺失时
     只建立基线，不推断历史撤除）。
  2. 按键比较：新增 → pending；目标/变体变化 → pending（带 `retired_targets`）；撤除 → 写
     `policy_sets` 不可变集合（保护撤除时已有稳定行 ID），再发布引用与 pending/操作 ID。
  3. 全局变化与本次字段补丁必须在同一 pending 发布中合并，不能只推进摘要。
  4. 补测试：新增/替换/撤除三种差异；撤除后普通全检不改旧正文；重新采用/“按继承规则补修…”
     才解除保护（场景 25）。

### P0-4 重开核验缺少保存凭证/清单根核验

- 规范：§4.4「重开先核对清单、数据库 UUID、保存凭证及实际正文」「数据库成功而清单失败：重开先看
  `save_commits` 和实际正文，吻合才补发布清单」。
- 现状：`load_row_seeds`（`src/application/book_save_coordinator.py` 约 L58）已校验
  `database_uuid` + 逐行双摘要；但：
  - `BookSaveCoordinator.verify_reopen`（约 L289）**无生产调用**；
  - 开书路径不检查清单 `pending_save_token` 是否遗留；
  - 不检查 `save_commits` 中最新 `save_token/generation` 与实际正文摘要是否吻合。
- 需要实现：在 `_on_book_context_ready`（`main_window.py` 约 L2463）初始化协调器后调用一次核验：
  清单有 `pending_save_token` → 查 `save_commits` 与正文分块根，吻合才补发布完成凭证；
  否则保留清单、标记“术语元数据待核验”，不自动改正文、不付费。失败要有可读状态与重试入口。
- 补测试：正文成功/清单缺失、数据库成功/清单失败、`pending_save_token` 遗留三种边界。

---

## 2. P1：规范要求但缺验收材料/实现不完整

### P1-1 冻结旧读写器的降级测试（§4.5 ①–⑤）缺失

- 现状：仓库内没有冻结的旧版读写实现，也没有
  「schema2 解析失败 → `BookGlossaryStore.load()` 返回 None → 旧主窗口回退全局规则仍可普通翻译」
  的真实回归；没有「旧项目 schema 3 被写回 2 丢 `book_id`」的测试。
- 需要：
  1. 用 Git 历史（v1.6.5 提交）复制最小旧读写器到 `tests/frozen_legacy/`（只读，不改）。
  2. 覆盖：① schema2 词表解析失败→store None→普通翻译回退全局、漏本书规则的真实后果；
     ② 旧项目 3→2 写回丢 `book_id`、新版能检测；③ 旧版从 `.previous` 恢复造成外部改动、新版拦截；
     ④ 兼容副本在旧版编辑/保存仍使用副本规则、新版源不变；⑤ schema1/项目2 正向迁移及中断恢复。
- 注意：不能用新代码模拟旧行为代替。

### P1-2 性能门禁未按真实生产保存链复测

- 规范：§9.4 与 [存储基准](TERM_CONSISTENCY_STORAGE_BENCHMARK_2026-12-03.md) 的生产门禁。
- 现状：基准脚本已存在，但没有本轮“真实保存链”的原始数据：10 行/派发 × 10,000 批次、200 行事务
  独立计、1000 条每派发变 1 条（313 full / 最大 depth 31）、完整历史 ≤30 s（100 规则 ≤10 s）、
  增量 100 行 p95 ≤200 ms、主库 ≤80 MiB、WAL ≤64 MiB、进程峰值 ≤128 MiB、容量 256/384/512 MiB 分级。
- 复现命令（在仓库根目录）：
  ```powershell
  .venv\Scripts\python.exe docs\benchmarks\term_storage_delta_benchmark_2026_12_03.py --case 1000_changing
  .venv\Scripts\python.exe docs\benchmarks\term_runtime_production_benchmark_2026_12_03.py --storage-batch 10 --write-body-each-commit
  .venv\Scripts\python.exe docs\benchmarks\term_runtime_production_benchmark_2026_12_03.py --storage-batch 200
  .venv\Scripts\python.exe docs\benchmarks\term_history_benchmark_2026_12_03.py --storage-batch 10
  ```
- 需要：把原始输出（环境、三次数据、中位数、分项耗时、体积/内存）写入基准文档新章节；
  未达标的先优化，不能用“后台运行”或 104 次抽样代替。

### P1-3 35 组真实 GUI 验收与材料未执行

- 规范：§9.2 场景 1–35（含 12a/12b、18a/18b、20a/20b、21a/21b）。
- 现状：单元/集成测试覆盖了大部分后端契约，但没有真实 GUI 录制/截图与在线/离线 API 场景证据。
- 需要：按场景逐条录制（TXT/EPUB/剪贴板、过滤视图、混合语言、人工/机器混合、撤销矩阵、
  Hunyuan 与通用协议组合、容量降级），材料放 `docs/` 并列出未执行项。

### P1-4 模式状态展示未形成规范状态机

- 规范：§5.1「状态显示‘已启用，待翻译 / 翻译中保持一致 / 译后检查中 / 本地修补中 / 重译中 /
  已同步 / 部分待处理 / 已关闭’，提供停止、查看待处理、重试」。
- 现状：只有零散 `update_status(...)` 文本，没有集中状态变量与对应控件；缺失“查看待处理”入口的
  聚合视图（待应用/待核/语言未知/失败可分别定位）。
- 需要：新增不可变 `TermConsistencyUiState`，由模式、计划结果、协调器结果驱动；主界面显示状态 +
  停止/查看待处理/重试三个动作；“已完成全文术语同步”只在计划判定 fully synced 时出现。

---

## 3. P2：已知次要缺陷（可独立修）

| 编号 | 位置 | 问题 | 建议 |
| --- | --- | --- | --- |
| P2-1 | `src/application/book_write_lease.py` 约 L94 | `_ActiveRegistry.forget` 释放 WRITE 时也会把同 owner 的 READ 计数 -1，导致只读保护被提前解除 | `BookWriteLease` 记录 intent，`forget` 只在 READ 时减计数、WRITE 时删 owner |
| P2-2 | `src/application/book_glossary_store.py` 约 L195 | 升级备份 manifest 的 `book_id` 恒为 `""`，无法按书校验 | 从当前文档读取 `book_id` 写入 manifest；`inspect_recovery` 展示真实 ID |
| P2-3 | `src/application/book_state_mutation.py` 约 L276 | 快照编码/SQLite 准备在 `book_lock` 内执行；规范要求 worker 先准备、短锁 CAS | 把 `_prepare_snapshot` 移到锁外，锁内只重读修订、校验旧值并发布；补准备 token 释放测试 |
| P2-4 | `src/ui/main_window.py::_allow_paid_term_work` | 512 MiB 拒绝级只拦付费工作；自动片段修补/元数据增强写入仍继续 | 拒绝级同时阻止新增增强写入（本地补丁、例外/回执新增），只保留免费检查与正文保存 |
| P2-5 | `src/application/glossary_usage_store.py::UsageSnapshotBuilder` | 结构化/JSON 两条路径互相清缓存；插入时不校验 delta 的 base 是否已存在 | 插入前校验 base 闭包（或同事务先插 base），避免外部删库/回退备份产生孤立 delta；补 GC 根测试 |

---

## 4. 交接约束

- 不要重做 §0.1 已列功能；改动前先读对应代码，避免覆盖上一轮修复
  （旧 Hunyuan 配置协议保持、清空译文清语言、`metadata_revision` 提升、分叉一致性备份、
  模式注入覆盖、模式控件冻结、候选采用顺序、升级备份、UUID 校验）。
- 本书 `book_glossary.json` 仍是模式/待办唯一权威；SQLite 不存第二份 enabled/pending。
- 失败路径必须保留 pending/回执/费用凭证，不得用空集合或“已完成”掩盖。
- 修改后同步更新总体方案/阶段文档中受影响段落，不能留下两份相反契约。

## 5. 验证命令

```powershell
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m ruff format --check .
.venv\Scripts\python.exe -m pyright
.venv\Scripts\python.exe -m pytest -q --deselect tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_render_generation_cancels_stale_chunks
```

验收完成标准：上述命令全绿；P0 全部有对应自动化测试；P1 材料落到 `docs/`；P2 至少修复 P2-1/P2-2
并补测试。
