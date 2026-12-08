# 术语一致性实现代码审核（2026-12-04）

> 后续状态：用户要求的全部修复已实施；逐项结果与最终验证见 [审核修复记录](TERM_CONSISTENCY_AUDIT_REPAIRS_2026-12-04.md)。下文保留审核时的原始发现与证据。

本次按总体方案作为唯一权威，核对当前工作区实现，发现 **10 项问题：6 项 P1、4 项 P2**。尚不满足完整交付条件。实现意图是把书籍身份、规则变更、逐行语言及规则消费、补修、人工编辑与撤销接入同一持久化和恢复契约；主要缺口集中在生产 UI 调用链绕过已有协调器，以及失败分支未保留完整状态。

本轮只审核并新增本报告，未修改实现、测试或开发指导文档。工作区原有修改及未跟踪文件均保留。位置为审核时当前文件行号。

## 审核依据与验证方法

- `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md`：重点核对 §4–§9，并核对追加修复契约。
- `TERM_CONSISTENCY_PHASE1_STORAGE_2026-12-03.md`：身份、SQLite、保存、迁移、占用与恢复入口。
- `TERM_CONSISTENCY_PHASE2_TRANSLATION_2026-12-03.md`：约束、消费、补修与 S2-8 语言标注。
- `TERM_CONSISTENCY_PHASE3_EDITING_2026-12-03.md`：人工学习、候选 schema 2 与撤销恢复。
- `TERM_CONSISTENCY_STORAGE_BENCHMARK_2026-12-03.md` 及用户指定的两个 benchmark 脚本：核对预算和实验边界，本轮没有重新运行性能实验。

通过调用链阅读、临时文件/内存对象的最小复现和既有回归检查确认问题。两名独立验证者分别复核全部发现，10 项均获得 2/2 存在性确认。没有把旧审查文档中的未解决条目直接当作本轮结论。

P1 表示优先处理的保存、状态丢失或保护失效问题；P2 表示特定交互、容量或自动衔接下的功能契约缺口。

## 发现总表

| 编号 | 级别 | 问题 | 修复方向 | 主要代码位置 |
| --- | --- | --- | --- | --- |
| 1 | P1 | 自动保存与自身持有的写权限冲突 | 在生产保存链复用已有 lease，明确唯一持有者和释放责任 | [main_window.py:95](../src/ui/main_window.py#L95) |
| 2 | P1 | Ctrl+S 绕过写占用和同代元数据提交 | 显式保存接入统一保存协调器，完整成功后再清脏 | [translation_controller.py:2368](../src/ui/translation_controller.py#L2368) |
| 3 | P1 | 词表窗口直接保存过期整份状态 | 统一执行最新状态上的字段变更、CAS 和 pending 提交 | [glossary_window.py:1700](../src/ui/glossary_window.py#L1700) |
| 4 | P1 | 全局词表变化未比较旧有效规则，丢失撤除保护 | 读取旧规则快照并区分新增、替换和撤除 | [main_window.py:2608](../src/ui/main_window.py#L2608) |
| 5 | P1 | 恢复只校验词表可解析，缺失数据库引用仍报成功 | 在独占写权限下恢复并校验一致备份及引用闭包 | [book_format_migration.py:250](../src/application/book_format_migration.py#L250) |
| 6 | P1 | 消费快照失败后仍报告元数据保存成功 | 保留失败/未知状态，暂停增强任务并重试消费持久化 | [autosave.py:409](../src/application/autosave.py#L409) |
| 7 | P2 | 普通单元格撤销只恢复文本，不能恢复语言等元数据 | 记录编辑前后元数据与版本，并条件恢复 | [main_window.py:1013](../src/ui/main_window.py#L1013) |
| 8 | P2 | 自动补修跳过所有需要 API 的稀疏重译 | 按触发原因区分已授权自动续行和需手动继续的恢复 | [main_window.py:4187](../src/ui/main_window.py#L4187) |
| 9 | P2 | pending 超限清空既有组、日志和旧译法关联 | 仅收敛新增意图，保留历史及费用去重引用根 | [book_state_mutation.py:298](../src/application/book_state_mutation.py#L298) |
| 10 | P2 | 候选重复采用生成新操作 ID，真实 UI 重试不幂等 | 按候选、语言、输入版本和译法复用持久化 intent/receipt | [candidate_confirmation.py:118](../src/application/candidate_confirmation.py#L118) |

## 保存调用链

下面两条路径分别触发问题 1、2；它们需要不同修复，不能仅调整锁的 owner 字符串。

```mermaid
flowchart TD
    A[编辑或翻译提交] --> B[主窗口取得书籍写权限]
    B --> C[AutosaveCoordinator]
    C --> D[Lazy writer 再次申请同一资源]
    D --> E[与自身占用冲突，正文未写入]
    F[Ctrl+S 或菜单保存] --> G[TranslationController]
    G --> H[原始 FileHandler 直接写正文]
    H --> I[清除 document 和 autosave 的 dirty]
    I --> J[写占用与同代元数据协调被绕过]
    classDef normal fill:#bbdefb,color:#0d47a1,stroke:#0d47a1;
    classDef failure fill:#ffebee,color:#b71c1c,stroke:#b71c1c;
    class A,B,C,F,G normal;
    class D,E,H,I,J failure;
```

## 逐项证据与建议

### 1. [P1] 自动保存重复申请写权限，阻塞自身保存

- 证据位置：`src/ui/main_window.py:94–96`；EPUB 对应 `105–107`。生产构造在 `312–315` 注入这两个 writer，`2222` 的调度入口先通过 `_acquire_book_write_lease` 取得同资源权限，翻译入口也持有写会话。
- 触发：已登记书籍的主窗口取得输出写权限后执行自动保存。外层 owner 为“主窗口（保存）”或“主窗口（翻译）”，内层 writer 再以“主编辑器”申请，注册表拒绝后抛出异常。
- 运行复现：持有真实 `BookWriteLeaseService` lease 后调用真实 `_LazyTextFileWriter.write_file`，得到 `OSError`，底层 writer 调用数为 0。TXT 和 EPUB 包装器具有同一缺陷。
- 影响：正常编辑和翻译后的自动保存失败；此问题不以术语一致性模式开启为前提。
- 建议：由统一保存入口管理 lease，并把有效权限传给工作线程或让内层验证既有权限。仅统一 owner 名称不能保证操作系统锁可重入。
- 契约：总体方案 §4.1.1、§4.4。

### 2. [P1] 显式保存绕过占用和同代元数据提交，并清除待保存状态

- 证据位置：`src/ui/translation_controller.py:2368–2372` 直接给 `TextExportJob` 注入 `self.file_handler.write_file`；主窗口 `260–285` 注入的是原始 service，且成功回调为 `_mark_clean_after_save`。菜单和 Ctrl+S 直接进入该控制器保存入口。
- 触发：队列占用同一个输出时按 Ctrl+S；或者语言标注、人工状态、消费信息尚未提交时手动保存。`2252–2255` 的成功回调最终在 `main_window.py:2410–2419` 清除 dirty 并取消自动保存的待调度工作。
- 运行复现：队列持有真实 lease 时，通过真实 `FileHandler` 和控制器同步保存链仍返回成功，目标从队列正文被覆盖成旧编辑器正文，文档与 autosave 均被标记为干净。异步生产路径使用同一个原始写入服务。
- 影响：可覆盖其他写者的结果；文本保存成功也会使尚未完成同代提交的元数据失去自动保存机会。剪贴板首次另存尤其不应只更新目标路径并清脏。
- 建议：Ctrl+S、菜单保存和自动保存统一经过书籍写权限与 `BookSaveCoordinator`；明确区分正文成功、元数据成功和仍需重试的状态，完整完成前不清除相关 dirty。
- 契约：总体方案 §4.1.1、§4.4、§8.2。

### 3. [P1] 词表窗口以缓存副本覆盖最新 consistency 状态

- 证据位置：`src/ui/glossary_window.py:1689` 取得窗口缓存文档，`1700–1701` 执行 `mutate(document)` 后直接 `store.save(updated)`。
- 触发：窗口打开后后台或主窗口更新了 enabled、pending、open_runs 等状态，随后在词表窗口增加、修改或删除规则。
- 运行复现：窗口缓存旧 enabled=false 文档；另一路通过 `BookStateMutation` 保存 enabled=true、全检标记和运行记录；窗口保存规则后 enabled 回到 false，新的状态被覆盖。
- 影响：丢失最新运行/同步状态；该规则编辑路径本身也没有完成规则、有效快照与 pending 的统一原子提交。
- 建议：只保留编辑意图和预期旧值，在 `BookStateMutation` 中读取最新文档、CAS 合并字段、准备引用并一起提交规则与 pending；成功后发布统一变更通知。
- 契约：总体方案 §4.3、§4.3.1、§7.1。

### 4. [P1] 全局词表观察缺少旧有效规则，撤除保护无法建立

- 证据位置：`src/ui/main_window.py:2608–2613` 仅选取当前所有未被本书同键覆盖的全局规则；`2633–2636` 随后推进摘要基线。
- 触发：两次会话之间删除全局规则，尤其删除具体语言规则后暴露父语言规则，或删除最后一条有效规则。
- 静态证据：此观察链未读取 `last_observed_effective_rules_ref`，不能比较旧/新有效值，也未保存被撤除规则的旧译法及 forward-only 保护集合。删至无当前规则时，摘要仍可推进而没有新建 full-check 待办。
- 影响：无法遵守“撤除只影响未来，已有译文不自动反向改写”的保护；继承出的规则可参与后续补修而缺少旧规则撤除保护。
- 边界：同键替换通常仍会因遍历当前规则而产生 pending，问题不是所有替换都未被发现，而是没有正确保存变化前状态和撤除语义。
- 建议：读取并验证旧有效规则快照，复用真实语言继承顺序计算差异；按新增、替换、撤除原子发布 pending、retired targets、保护集合及新观察基线。
- 契约：总体方案 §4.3、§7.1、验收场景 27。

### 5. [P1] 备份恢复未恢复引用闭包就宣布成功

- 证据位置：`src/application/book_format_migration.py:241–254` 把备份词表覆盖到 canonical 后，只校验摘要和 `glossary_store().load()`；`inspect_recovery` 在 `196–207` 同样主要验证词表文件。
- 触发：备份词表引用的 exception/policy/history/snapshot 块不存在于当前数据库，或后台写者仍在运行时执行恢复。
- 运行复现：构造词表可解析、但例外集合引用不存在的备份，`restore_backup` 仍返回 `restored=True`。
- 影响：UI 可报告恢复成功，但恢复后的保护与历史引用不可用。恢复路径也未取得书籍写权限并冻结写者；失败发生在 canonical 已被替换之后，当前副本虽另有快照保存，失败分支没有回滚 canonical。
- 建议：在独占写权限下准备恢复副本，校验书籍 ID、数据库 UUID、保存凭证及所有被引用数据的闭包；一致发布后才报成功，失败保持当前 canonical 或恢复回当前版本。
- 契约：总体方案 §4.3.1、§4.5。

### 6. [P1] 消费快照异常被吞掉，保存结果仍宣称元数据成功

- 证据位置：`src/application/autosave.py:409–413` 在 `_usage_provider()` 异常时只记录 warning，继续使用默认空 usage、batch 和 snapshot payload 构造 `SaveSnapshot`。
- 触发：行元数据快照成功，但消费快照读取、组装或预算检查抛异常。
- 运行复现：使用真实 `BookSaveCoordinator`，让 provider 抛 `ValueError`；结果为 autosave `CLEAN`、1 行元数据已提交、usage 数为 0，保存结果仍为 `metadata_succeeded=True` 且无 metadata_error。
- 影响：新行状态和旧消费信息被当作一次成功提交，增强任务失去准确的失败信号。现有消费缓冲通常仍保留，后续保存也可能重试，因此本项不宣称所有消费必然永久丢失。
- 建议：把消费捕获失败显式传递为元数据未完成；先保留 requires_full_check/消费未知及运行准备状态，保留缓冲，暂停依赖此提交的增强收尾或付费派发。正文可单独保存成功。
- 契约：总体方案 §4.3 容量降级、§4.4、§8.2。

### 7. [P2] 普通单元格撤销不能恢复语言和人工状态

- 证据位置：`src/ui/main_window.py:1013–1019` 的 `CellEditCommand` 仅保存文本和一个 metadata_revision；`1038–1044` 在版本校验后仍只调用 `_apply_cell_value(record=False)`。`src/application/cell_edit_stack.py:27–33` 没有编辑前后语言、来源、人工状态和 edit_revision。
- 触发：清空已有已知语言译文后 Ctrl+Z，或编辑原文后撤销。
- 运行复现：已标注 zh 的译文 `old` 清空后撤销，文本恢复为 `old`，`target_language` 仍为空。原文撤销也会再次走语言失效逻辑。
- 影响：用户撤销文本后丢失原有语言证据，后续学习、术语匹配与人工保护不再等价于编辑前状态；只比较当前文本也不能提供所需的编辑版本凭证。
- 建议：命令记录前后语言、来源、人工状态及编辑/元数据版本，恢复时按稳定行 ID 和预期后状态做条件更新；同文本回转不能绕过版本冲突。
- 契约：总体方案 §4.4、§6.3。

### 8. [P2] 自动补修路径不继续需要 API 的确定违规机器行

- 证据位置：`src/ui/main_window.py:4187` 将稀疏重译分支限制为 `not auto`；正常翻译完成并确认保存的链路在 `4503` 使用 `auto=True`，人工学习后 `1242` 的本地同步入口同样传入自动模式。
- 触发：模式启用，正常翻译结束或用户已提交术语修改；规划结果包含无法安全本地修补、需要稀疏 API 重译的明确违规机器行。
- 影响：确定本地修补可以执行，需 API 的机器行却留在 pending，必须额外点击菜单才能继续，未完成方案约定的自动全文同步。
- 建议：传递触发原因和已有授权，正常完成/明确规则编辑按预算与保护检查自动续行；取消、失败、关闭模式和重开恢复仍保留手动继续边界。
- 契约：总体方案 §5.2、§5.5、§6.2。

### 9. [P2] pending 容量降级清空既有历史关联

- 证据位置：`src/application/book_state_mutation.py:298–304` 在容量超限时直接把 `pending_sync_changes` 替换成空字典。
- 触发：独立待办键超过 1000 或待办数据超出容量预算。
- 运行复现：构造 1001 个含组和日志引用的待办后提交，结果 remaining=0、requires_full_check=true。
- 影响：全检标记保留了粗粒度扫描意图，但既有旧译法、change_group、log_ref 和尝试关联不再可达，无法保留原来的撤销与去重依据。本项不宣称此分支直接删除 SQLite 费用记录。
- 建议：只把新增意图收敛为全检，既有组、凭证及撤销引用继续作为根保留；无法内联的细节转成有引用历史块，无法安全定位时标待核。
- 契约：总体方案 §4.3 容量约定、§8.3。

### 10. [P2] 候选采用真实 UI 重试没有复用操作凭证

- 证据位置：`src/application/candidate_confirmation.py:118–125` 未传 operation_id 时先生成 UUID，只有显式传相同 ID 才命中已有 receipt。生产 UI `src/ui/glossary_window.py:1277–1288` 不传该 ID。
- 触发：对同一候选、语言、草稿版本和译法再次采用，尤其正式规则已提交、候选状态写回失败后用户重试。
- 运行复现：相同输入连续两次不传 ID，均返回 adopted，操作 ID 不同，书籍 revision 从 2 增至 4。
- 影响：同一输入会重复提交规则/待办；候选写回持续失败时还会积累未确认回执。采用本身不直接调用翻译 API，因此不能据此断言已经重复计费。
- 建议：生成新 ID 前按候选、语言、input_revision、value_digest 匹配现有 intent/receipt，并核对书籍侧提交；已提交只补候选状态，未提交复用同 ID 重试，确有新输入才生成新操作。
- 契约：总体方案 §4.3、§7.3。

## 规则状态与恢复链的共同缺口

```mermaid
flowchart LR
    A[词表窗口缓存] --> B[直接覆盖整份规则状态]
    B --> C[新 pending 和 open_runs 丢失]
    D[消费快照异常] --> E[空 payload 继续提交]
    E --> F[错误报告元数据成功]
    G[备份词表] --> H[只检查解析与摘要]
    H --> I[引用缺失仍报告恢复成功]
    classDef input fill:#bbdefb,color:#0d47a1,stroke:#0d47a1;
    classDef failure fill:#ffebee,color:#b71c1c,stroke:#b71c1c;
    class A,D,G input;
    class B,C,E,F,H,I failure;
```

## 验证结果与交付边界

| 检查 | 本轮结果 |
| --- | --- |
| 六个重点测试文件 | 153 passed，25.76s |
| 全量 pytest，排除下述一项 | 2457 passed, 1 deselected，225.68s |
| Ruff check | 通过 |
| Ruff format --check | 293 files already formatted |
| Pyright | 0 errors, 0 warnings |
| 最小故障/交互复现 | 已执行；使用临时目录和测试对象，无实现修改 |
| 用户指定的两个性能实验 | 已读脚本及既有测量文档；本轮未重新实测 |
| 35 组真实 GUI 验收、在线 API | 本轮未执行 |

全量命令：

```powershell
.venv\Scripts\python.exe -m pytest -q --deselect tests/test_p2_4_large_lists.py::GlossaryIndexTests::test_render_generation_cancels_stale_chunks
```

排除项对应项目既有记录中的 Tcl `scrlbar.tcl` 环境问题，本轮结果不能表述为零排除全量通过。

重点测试命令：

```powershell
.venv\Scripts\python.exe -m pytest -q tests/test_term_review_repairs.py tests/test_term_storage_recovery.py tests/test_term_sync_undo_integration.py tests/test_candidate_schema_migration.py tests/test_term_consistency_phase1.py tests/test_term_consistency_acceptance_repairs.py
```

既有测试通过不能消除上述生产链缺陷：例如候选幂等测试显式复用了 operation_id，但真实 UI 没有；隔离 writer 的测试也未覆盖主窗口已持有 lease 的生产调用链。后续修复应优先补这些具体集成场景。

建议修复顺序为 1/2 两条保存路径，其次 3/4/5/6 的规则、恢复和消费状态一致性，最后处理 7–10，并完成相应故障注入和生产 UI 衔接验收。
