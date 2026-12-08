# 术语一致性开发指导代码复审（2026-12-07）

本轮确认 **3项功能缺陷：2项P1、1项P2**，均有可运行反例，两名独立复核者分别核验全部问题并全部确认。应用业务源码未修改。正式入口仍为 `STORAGE_PREVIEW`，候选采用和组撤销问题属于显式注入FULL后的功能路径，不应描述为默认发行入口已开放的故障。

用户在审核过程中明确要求“性能预算不再纠结了，修改一下对应的规定，然后继续审查”。本轮已调整五份规范及正式后端基准脚本：固定耗时、合成体积、进程峰值和分片调优数字改为观测参考，不再据超出这些数字阻塞阶段、发布或后续开发。原先发现的十万行同步冻结耗时降为性能观察，不列入待修复功能缺陷；61.258秒初建也不再作为阻塞项。

## 1. 范围、依据与修改内容

审核对象为当前工作区实现，包含未提交和未跟踪的术语一致性源码；起始HEAD为 `cb75be6`。已有业务改动、测试、旧审核报告均保留。本轮先读总体§4/§5/§6/§7/§8/§9，再对照阶段接口和真实调用链检查。

唯一行为权威为[总体方案](TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md)。辅助依据为[阶段一](TERM_CONSISTENCY_PHASE1_STORAGE_2026-12-03.md)、[阶段二](TERM_CONSISTENCY_PHASE2_TRANSLATION_2026-12-03.md)、[阶段三](TERM_CONSISTENCY_PHASE3_EDITING_2026-12-03.md)、[存储基准说明](TERM_CONSISTENCY_STORAGE_BENCHMARK_2026-12-03.md)，以及用户列出的delta和完整历史原型脚本。原型实验不代替生产保存链证据。

本轮修改：

- 总体方案开头增加2026-12-07现行口径，同步§4.4、§8.2、§9.4及相关条目；三个阶段的固定性能门槛同步改为观测参考。
- 基准说明保留历史原始数值，明确旧阈值布尔字段不能判定当前验收是否通过。
- `docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py` 保留旧阈值比较，新增 `performance_budget_enforced=false`，移除仅因性能比较为false而退出失败的分支，并同步命令帮助。数据/摘要等正确性断言仍正常抛错。
- 新增本报告和 `docs/verification/term_guidance_reaudit_2026_12_07/` 审核材料；没有修改应用功能实现或提升发行能力。

实现意图是让同一本书的规则、模式和待办由书籍JSON统一发布，SQLite提供不可变快照、消费证据及恢复凭证；翻译、候选采用、人工编辑与撤销共同遵守保护及费用边界。以下问题分别破坏失败时提交、费用授权连续性和明确重新采用的语义。

## 2. 功能发现

| 编号 | 问题 | 建议 | 代码位置（当前版本） |
| --- | --- | --- | --- |
| 1 · P1 | 运行库不可用时，候选采用退回直接保存，绕过写入保护和采用回执 | 缺少运行库即拒绝发布正式规则、保留草稿，全部采用强制走guard和统一提交 | [glossary_window.py:1337](../src/ui/glossary_window.py#L1337)，最小范围1337–1348 |
| 2 · P1 | 组撤销/重做提高行版本，使已用费用额度被重新识别为可用 | 将用户授权代与防迟到版本分开，或为所有逆操作持久沿用既有尝试槽 | [term_group_undo.py:313](../src/application/term_group_undo.py#L313)，最小范围313–317 |
| 3 · P2 | 重新采用与继承规则同值的本书规则，未解除已有forward-only保护 | 显式采用事件独立于执行集合差异，原子发布新policy引用和相应待办 | [term_rule_changes.py:46](../src/application/term_rule_changes.py#L46)，最小范围46–48 |

### 1 · P1：运行库失败时，候选采用仍发布正式规则

触发条件：FULL功能路径中，当前书籍运行库提供器返回None或抛错，用户采用候选。`_book_runtime()` 在1427–1436行吞掉提供器异常并返回None；1337–1348行因此进入旧回退分支。1381–1393行通过 `confirm_candidate_rules()` 或 `book_store.save()` 直接发布规则，只有新采用方法才在1450–1452行调用 `book_write_guard`。

这条回退既不执行SQLite准备，也不发布采用intent/权威回执和对应pending。真实主窗口在协调器初始化失败时会将协调器置为None并保存恢复错误（`main_window.py:3108–3122`），而提供器在7301–7303行允许返回None，因此不只是测试中人为构造的缺依赖。

反例使用真实 `GlossaryWindow._apply_candidate_status` 和真实磁盘stores，仅替换窗口呈现及运行库提供器。提供器抛出 `RuntimeError("runtime unavailable")`；guard若被调用会拒绝写入。实际结果为：

```json
{"rule_published":true,"guard_called":false,"pending":0,"receipt":null,"errors":0}
```

违反总体§4.3.1、§7.3和S3-2/S3-3：SQLite准备失败不得发布规则，不允许JSON优先的生产旁路，采用必须具备可恢复的操作ID与回执。建议运行库不可用时保留候选草稿并显示恢复原因；移除生产采用流程中的旧直接保存回退。

```mermaid
flowchart LR
    A[用户采用候选] --> B{运行库可用}
    B -->|是| C[写入guard与intent]
    C --> D[SQLite准备]
    D --> E[JSON规则与pending及回执]
    B -->|否或异常| F[旧确认分支]
    F --> G[直接保存规则与候选状态]
    classDef default fill:#bbdefb,color:#0d47a1,stroke:#0d47a1;
    classDef defect fill:#ffebee,color:#b71c1c,stroke:#b71c1c;
    class F,G defect;
```

### 2 · P1：组逆操作未继承已消耗的自动修正额度

触发条件：一行机器译文已消耗本规则/用户修订代的自动修正尝试，API输出仍违规；随后该行经历术语组撤销和重做，且期间用户未编辑正文或标注语言。

`repair_attempt_entry()` 将 `metadata_revision` 和 `edit_revision` 纳入费用slot（`term_run_guard.py:73–85`）。组逆操作通过313–317行的 `apply_term_target()` 写回，后者会提高机器行的edit_revision（`translation_document.py:281–290`）。已用尝试沿用的 `carry_term_attempts()` 在生产调用方中只存在于API提交路径 `main_window.py:6851–6877`；组逆操作及其同代保存完成路径没有沿用旧slot。

反例先预留费用尝试，模拟一次真实API输出提交并沿用写后费用槽，再用真实组历史执行undo和redo。规则及最终违规译文不变，edit_revision变为3；费用表原来的两条记录仍在，当前行slot却从不可用变成可用：

```json
{"available_before":false,"available_after":true,"target":"新错译","edit_revision":3,"original_receipts":2}
```

违反总体§6.3、§8.3和S2-6：撤销/重做不重置费用，程序输出和逆操作的版本更新不代表新的用户授权代。后续普通补修或允许自动付费的入口会把该行当作首次尝试，失去旧凭证对失败重试的拦截。

边界：redo自身在 `main_window.py:4608` 使用 `auto=False`；6555–6565行仍有普通付费确认。反例证明的是费用资格被重新开放，未调用在线API，也不主张“点击redo立即无提示付费”。普通确认不能替代已尝试项专门的重试授权和既往费用提示。

建议单独保存用户授权修订代，保留edit_revision用于结果/撤销冲突保护；或让全部程序逆操作和本地修补关联原费用槽，并在允许下一次派发前持久化。

```mermaid
flowchart LR
    A[自动修正尝试已记录] --> B[机器提交后沿用费用槽]
    B --> C[组undo与redo]
    C --> D[编辑版本继续递增]
    D --> E[按新版本计算新slot]
    E --> F[误判为可首次尝试]
    classDef default fill:#e8f5e9,color:#1b5e20,stroke:#1b5e20;
    classDef defect fill:#fff3e0,color:#bf360c,stroke:#bf360c;
    class D,E,F defect;
```

### 3 · P2：同值重新采用没有解除撤除策略

触发条件：全局已有 `Alice → 新译`，本书曾以 `Alice → 旧译` 覆盖。删除本书覆盖后，为已有译文建立继承“新译”的forward-only保护；用户随后明确重新添加本书 `Alice → 新译`。

删除覆盖与重新添加都经过真实 `prepare_rule_transition()` 和 `BookStateMutation`。重新添加的规则与当前继承执行集合相等，46–48行提前返回，未解除原policy，也不建立该采用事件的同步待办。该函数其余路径也只有增加policy的处理；词表保存调用点为 `glossary_window.py:1958–1959`。

反例中，本书新规则已保存，原policy引用仍在；真实 `build_term_consistency_plan()` 得到：

```json
{"local_rule":"新译","protected":[0],"patches":0,"retranslation":[]}
```

总体§7.1明确规定，“重新采用/替换该键”与“按继承规则补修”都是解除对应策略的显式动作。本例语言和执行摘要相同，旧policy仍精确命中，不能以“改规则后摘要自然变化”排除。已有独立继承补修入口也不能代替重新采用所承诺的行为。

建议显式传递采用/替换的规则键，先准备移除对应保护的新集合，再与相应pending在同次JSON提交发布；不能用执行集合相同推断用户没有重新采用。

## 3. 验证结果与原始证据

本轮全部反例在临时书籍目录运行，不访问用户正式书籍、不发API。[复现脚本](verification/term_guidance_reaudit_2026_12_07/reproduce_findings.py)包含三个功能反例和一项性能观察，[原始输出](verification/term_guidance_reaudit_2026_12_07/reproduce_output.jsonl)及[汇总](verification/term_guidance_reaudit_2026_12_07/summary.json)已保存。

```powershell
.\.venv\Scripts\python.exe docs/verification/term_guidance_reaudit_2026_12_07/reproduce_findings.py
```

| 检查 | 本轮结果 | 证据 |
| --- | --- | --- |
| 完整pytest | 2900 passed、1 skipped，409.09s | [pytest.txt](verification/term_guidance_reaudit_2026_12_07/pytest.txt) |
| Ruff check | 通过；覆盖src、tests、docs/benchmarks、main.py及新复现脚本 | [ruff_check.txt](verification/term_guidance_reaudit_2026_12_07/ruff_check.txt) |
| Ruff format --check | 317 files already formatted | [ruff_format.txt](verification/term_guidance_reaudit_2026_12_07/ruff_format.txt) |
| Pyright | 143个文件，0 errors、0 warnings | [pyright.json](verification/term_guidance_reaudit_2026_12_07/pyright.json) |
| 功能反例 | 3项断言全部通过；两位独立复核者均确认全部3项 | 复现脚本、原始输出及summary.json |
| 基准新口径 | 注入超参考值时正常返回，旧比较仍为false；注入正确性断言仍抛出 | [benchmark_policy_check.json](verification/term_guidance_reaudit_2026_12_07/benchmark_policy_check.json) |

完整pytest在文档和基准退出判定调整前运行；应用业务源码始终未改。随后针对唯一脚本逻辑改动验证退出行为并重跑Ruff，不为文档和基准结果展示再次执行全部测试或重跑长基准。

## 4. 性能观察（依用户新口径，不列为缺陷或阻塞）

以下三次独立进程测量在用户调整要求前已完成，使用真实生产后端脚本：

```powershell
.\.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```

| 指标 | 本轮观测 |
| --- | --- |
| 初建三次 | 59.925 / 61.804 / 61.258s，中位61.258s |
| 完整历史三次 | 17.172 / 17.332 / 16.856s，中位17.172s |
| 历史解析中位 | 14.477s |
| 百行增量最差进程p95 / 最慢样本 | 57.203 / 81.933ms |
| OS峰值工作集最大 | 125.215MiB |
| 主库 / 物理WAL / 两者合计 | 74.455 / 58.996 / 133.451MiB |

三次均100000行、10000派发及历史节点、500次至多200行初建事务；313full、9687delta、depth31。全部历史检查完成，无历史未知；每次另测100次百行增量。环境为Windows 10 build19045、CPython3.14.5、SQLite3.50.4。[原始三次日志](verification/term_guidance_reaudit_2026_12_07/benchmark_1000.jsonl)保留旧脚本的阈值比较结果，不能据其中false判当前门禁失败。

边界：初建是静态已译正文的消费/元数据回填，没有开启逐次全文写出，不是Tk实际autosave。百行增量含正文原子写入。新口径生效后未重跑100规则档、共享档、每10行强制全文保存或原型基准；旧文档数据不冒充本轮新测。

同步冻结观察：`autosave.py:417,432–434`在主线程调用全量正文快照和元数据快照；`translation_document.py:383–405,430–435`直接遍历。100000行五次调用耗时为52.737/89.112/47.331/52.764/48.674ms，中位52.737ms。只是直接函数微基准，没有真实Tk心跳，不能证明完整GUI不可响应或取消失败。按新规范仅记录为未来分片/结构共享的优化线索，不再按500行/8ms数字列P2缺陷。

## 5. 验收边界与后续处理

继续保留：规则/引用发布顺序、费用凭证、结果版本校验、人工保护、WAL/FULL、容量降级及恢复正确性。固定性能数字的调整不代表三个阶段整体通过，也不授权提升正式入口。

本轮没有完成35组真实GUI完整操作材料、在线协议与供应商计费验收、实际Tk autosave的保存/中断恢复全链验证。单元测试、临时反例及后端基准不能替代这些功能证据。已确认的三项缺陷应在对应功能阶段退出前处理。

后续修复可选择：全部，或1（候选采用失败旁路）、2（组逆操作费用额度）、3（重新采用解除保护）。本报告只给出可审阅的问题与建议，未擅自修复应用业务逻辑。
