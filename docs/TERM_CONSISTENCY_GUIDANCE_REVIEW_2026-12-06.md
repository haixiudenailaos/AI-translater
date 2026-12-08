# 术语一致性开发指导对照审查（2026-12-06）

发现 **4 项确认问题：1 项 P1、3 项 P2**，每项均经主审隔离复现和两位独立复核者确认（2/2）。本轮只添加审查材料，未修改实现代码。当前实现尚不能认定通过相应阶段退出门槛。

## 范围与判定依据

审查当前工作区的完整实现，包括未跟踪的新模块，而非仅比较 Git 已跟踪文件。以 [总体方案](./TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md) 为唯一行为权威，先对照 §4–§9，再核对 [阶段一](./TERM_CONSISTENCY_PHASE1_STORAGE_2026-12-03.md)、[阶段二](./TERM_CONSISTENCY_PHASE2_TRANSLATION_2026-12-03.md)、[阶段三](./TERM_CONSISTENCY_PHASE3_EDITING_2026-12-03.md) 和 [存储基准](./TERM_CONSISTENCY_STORAGE_BENCHMARK_2026-12-03.md)。历史 delta/history 脚本用于核对实验口径，本轮未重复运行；正式后端另做一次生产样本复测。

实现意图是以稳定书籍身份串联 JSON 权威规则及待办、SQLite 消费与历史证据、翻译约束、人工编辑和可恢复撤销。正式入口 [main.py:36](C:/Users/Administrator/Desktop/AI-translater-1.6/main.py:36) 当前注入 `STORAGE_PREVIEW`，不能沿用旧报告将其认定为已开放全部功能。以下问题针对现有后端及后续阶段执行路径。

## 确认问题

| 编号 | 问题与影响 | 修复建议 | 当前代码位置 |
| --- | --- | --- | --- |
| 1 · P1 | 已登记书籍加载不核验发布凭证；旧 schema 原地覆盖被接受，随后保存丢失词表中的身份和待办 | 补齐每次保存的准备/发布协议，并在加载及写入前校验 schema、身份与摘要；异常进入恢复/外部导入 | [book_glossary_store.py:154](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_glossary_store.py:154)，证据区间 154–160、239–243 |
| 2 · P2 | 已完成历史路径和最终分类不检查取消；十万行取消请求仍继续计算约 2.34 秒 | 将取消检查贯穿签名、证据回放和分类；每 256 行及长行内部检查，旧工作者退出后再开新工作者 | [term_history_plan.py:386](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/term_history_plan.py:386)，证据区间 384–398 |
| 3 · P2 | 较新候选采用回执使旧未确认回执永久滞留；反复发生会耗尽采用容量 | 在可证明已提交的前提下确认被后续采用取代的旧操作，保留较新草稿和回执 | [candidate_confirmation.py:458](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/candidate_confirmation.py:458)，证据区间 458–462 |
| 4 · P2 | Tk 回调同步准备并发布整批日志、提交状态和应用全部补丁；事件循环长时间不能响应 | 后台准备日志及摘要，在正文变更前持久化意图；主线程按最多 100 行/约 8ms 分片并重新核验版本、权限与取消 | [main_window.py:5789](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:5789)，证据区间 5789–5792 |

### 1. 发布凭证未用于防止旧格式回落

总体 §4.5 第 270–276 行要求：日常合法规则/项目保存也更新发布摘要；重开时发现 schema 回落、身份引用缺失或外部摘要变化，应暂停自动工作并提供恢复/外部导入。

`BookGlossaryStore.load()` 直接将当前文件反序列化，不比较已登记的发布 schema/摘要。`save()` 只在 `upgrade_id` 存在时调用 `record_publication()`，普通 schema 2 状态变更不会刷新摘要。直接在加载时增加旧摘要比较也不够，必须同时完成日常合法保存凭证，否则会把正常编辑误报为外部修改。

隔离复现先建立已登记剪贴板书籍，完成真实 schema 1→2 升级，保存开启状态及一项 pending，再通过 `BookSaveCoordinator` 完成正文、SQLite 与清单的同代保存。一次合法状态变更后，发布摘要未随之更新。将 canonical 词表替换为旧 schema 1 内容后，重开仍通过正文代核验；再经 `BookStateMutation` 切换模式，词表写出的 `book_id` 为 `""`，pending 数量为 0。该路径不能将格式回落隔离到恢复会话。

结论限定为已验证的剪贴板路径及同类未校验加载；EPUB 另有部分身份/恢复检查，不将本结论外推为所有 EPUB 路径均绕过恢复。这里丢失的是词表当前身份字段和同步状态，未声称正文被删除或全部备份不可恢复。

### 2. 历史缓存命中后无法及时取消

总体 §9.4 第 714–715 行要求单个后台扫描工作者、至少每 256 行检查取消、取消响应目标不超过 500ms。

`build_history_plan()` 的取消回调位于 `if not previously_complete` 的历史扫描内。历史已完成时仍需回放证据、生成完整分类，但最终调用 `build_term_consistency_plan()` 没有传递取消能力；后者整行循环也没有取消检查。签名构造及部分回放同样缺少检查点。

对 100,000 行先完成一次检查，再以相同输入调用并传入始终返回 True 的 `cancelled`：回调调用次数为 **0**，仍返回 `history_complete=True` 及 100,000 行重译分类，耗时 **2.341686 秒**。这是已请求取消后的继续计算，不能由“工作在后台”豁免。UI 的 token 失效会拒绝过期结果，因此不将此问题描述为过期结果仍然写入；但提前清理 busy 状态也不能保证旧工作者已停止，会允许新的工作与旧计算重叠。

### 3. 后续采用覆盖候选侧回执后，旧书籍回执不能收敛

总体 §7.3 第 487、493–497 行及 S3-3 要求采用各故障边界可恢复：规则与权威回执先提交，候选回执保存成功后条件清理书籍未确认记录；容量最多 1000 项或 4MiB。

复现仅在第一次采用后注入书籍确认清理未执行，规则和候选回执均已成功持久化。随后编辑为新草稿并再次成功采用，候选侧唯一回执更新为较新输入修订。`reconcile_adoption_receipts()` 遇到较新修订直接 `continue`；旧 operation_id 既不在当前 `confirmed_ids` 中，也不加入 `recovered`，因此最终清理集合永远不含它。

结果为两次采用均提交成功、恢复数量为 **0**、旧未确认记录仍为 **1**，反复重开不能清掉。应在充分核验旧权威提交及后续采用事实后确认旧操作，不能为了清理覆盖新草稿或新回执，也不能无证据地删除尚未完成的采用记录。

### 4. 整批补丁写回未遵守 Tk 分片预算

总体 §9.4 第 714、739 行要求写回最多 100 行/约 8ms 主动让出事件循环，通常回调不超过 16ms。

真实调用链为 Tk 轮询完成回调 → `_finish_term_consistency_plan()` → `coordinator.execute()` → `_apply_term_patches_with_history()`。调用处 [main_window.py:6144](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/main_window.py:6144) 同步执行协调器；被调用方法在第 5763–5772 行构造并持久化全部日志，随后在第 5789–5792 行提交状态并循环应用全部正文补丁。中间没有 `after` 分片或取消检查。仅把最后的正文循环切片仍会留下前面的同步压缩和文件 IO。

隔离调用真实方法，保留真实文档、日志、状态提交与数据库，仅替换无关的前置诊断：一次同步调用应用 **10,000 行**，耗时 **0.430844 秒**，全部 10,000 行均在返回前完成。该实验未启动 Tk 窗口，不冒充 GUI 心跳测量；阻塞路径由真实调用链和无让出点的实现共同确认。回调返回前，停止按钮无法经事件循环处理。

## 关键业务链与风险落点

```mermaid
flowchart TD
    A[打开已登记书籍] --> B[读取 canonical 词表]
    B --> C[按当前 schema 直接解析]
    C --> D[正文与 SQLite 代核验通过]
    D --> E[允许下一次状态保存]
    E --> F[旧格式缺省身份和待办被写回]
    B -. 合同要求先核验发布凭证 .-> G{schema / 身份 / 摘要异常}
    G --> H[暂停增强写入并进入恢复或外部导入]
    classDef normal fill:#bbdefb,color:#0d47a1,stroke:#1565c0;
    classDef risk fill:#ffccbc,color:#7f0000,stroke:#bf360c;
    classDef guard fill:#c8e6c9,color:#1a5e20,stroke:#2e7d32;
    class A,B,D normal;
    class C,E,F risk;
    class G,H guard;
```

```mermaid
flowchart TD
    A[后台 build_history_plan] --> B{历史是否已完成}
    B -->|否| C[历史扫描内检查取消]
    B -->|是| D[回放证据并分类：无取消检查]
    C --> D
    D --> E[Tk 完成回调校验 token 与规则]
    E --> F[同步 coordinator.execute]
    F --> G[准备并持久化全部日志]
    G --> H[同步提交状态并写全部正文补丁]
    H --> I[回调返回后事件循环才继续]
    classDef normal fill:#bbdefb,color:#0d47a1,stroke:#1565c0;
    classDef risk fill:#fff3e0,color:#8a3600,stroke:#ef6c00;
    classDef guard fill:#c8e6c9,color:#1a5e20,stroke:#2e7d32;
    class A,B,I normal;
    class D,F,G,H risk;
    class C,E guard;
```

## 验证记录

环境为 Windows 10 build 19045、Python 3.14.5。以下均为本轮执行结果，未以历史审查报告替代。

| 验证 | 结果与边界 |
| --- | --- |
| 全量 `python -m pytest -q --disable-warnings --maxfail=5` | **2800 passed，326.37 秒**；配置本机 Tcl/Tk 库路径后执行 |
| Pyright | **0 errors、0 warnings、0 informations** |
| `python -m ruff check src tests docs/benchmarks docs/verification/term_guidance_review_2026_12_06/audit_probe.py` | 通过 |
| `python -m ruff format --check src tests docs/benchmarks` | **未通过：12 个文件需格式化，293 个已符合**；作为仓库门禁结果，不另列为功能缺陷 |
| 审查复现脚本格式检查 | 通过 |
| `git diff --check` | 通过；只有现有 LF/CRLF 提示 |
| 四项隔离复现 | 全部复现；两位独立复核者分别确认全部四项（2/2） |

格式检查涉及 `src/application/translation_admission.py`、`src/infrastructure/exporter.py` 及 `tests/` 下的 `test_autosave_coordinator.py`、`test_bilingual_epub_export.py`、`test_document_session.py`、`test_long_context_cancellation.py`、`test_p0_3_missing_run_id.py`、`test_queue_concurrency_invariants.py`、`test_theme.py`、`test_translation_event_mailbox.py`、`test_translation_performance.py`、`test_txt_queue_recovery.py`。本轮未执行自动格式化。

隔离复现使用临时目录，不访问用户书籍、不调用模型、不打开 Tk 窗口。脚本中的断言刻意记录当前缺陷，修复后应改写为断言修复行为的正式回归测试。

- [audit_probe.py](C:/Users/Administrator/Desktop/AI-translater-1.6/docs/verification/term_guidance_review_2026_12_06/audit_probe.py)
- [probe_results.json](C:/Users/Administrator/Desktop/AI-translater-1.6/docs/verification/term_guidance_review_2026_12_06/probe_results.json)
- [production_benchmark.json](C:/Users/Administrator/Desktop/AI-translater-1.6/docs/verification/term_guidance_review_2026_12_06/production_benchmark.json)

复现命令：

```powershell
python docs/verification/term_guidance_review_2026_12_06/audit_probe.py
```

## 本轮正式后端基准与阶段结论

```powershell
python docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```

本轮仅运行 **1 次**：100,000 行、1000 条规则、10,000 个派发、200 行存储事务；313 full / 9687 delta，最大深度 31，完整检查 10,000 个节点。

| 指标 | 单次结果 |
| --- | --- |
| 后端初建 | 56.050 秒；本样本未包含首次正文输出 |
| 完整历史计划 | 16.732 秒，其中历史阶段 14.809 秒、冻结 0.610 秒、匹配 1.299 秒 |
| 100 次各增量 100 行 | p95 57.918ms；最慢 71.981ms |
| OS 进程峰值 | 124.570MiB |
| 主库 / 物理 WAL / 活动 WAL | 74.455 / 58.996 / 12.030MiB；主库加物理 WAL 133.451MiB |
| 值编码次数 | 10,999 |

单次结果落在相应数值预算内，脚本返回 `performance_budget_pass=true`。这只说明该合成后端样本通过脚本判据，不能代替总体 §9.4 要求的三次中位数、真实 Tk autosave、正文 TXT/EPUB 写入、最慢 UI 回调及在线 API 验收。初建维护最慢一次约 986ms、初建单次保存最慢约 1072ms，均属于本次后端工作样本，不将其当作真实 Tk 回调时间。

问题 1 违反 S1 格式/恢复不变量，问题 2 违反 S2 计划器取消约束，问题 3、4 分别违反 S3 采用恢复及编辑写回约束；前阶段不变量也应在后阶段继续成立。加上格式门禁未过，本轮结论为 **继续保留阶段预览，修复后再验收**。本轮未新增实际 GUI 全部 35 组场景录制、在线模型调用、真实自动保存节奏、三轮参考机中位数及长期压力全套材料，不能将 2800 项自动化测试通过解释为这些人工/生产验收已经完成。

## 2026-12-06 修复轮次更正

上述 12 个格式差异来自全局 Ruff 0.16.5 与仓库约束 `ruff>=0.6,<0.7` 的版本差异，不能据此认定仓库在其规定版本下格式不合格。修复轮次使用隔离安装的 Ruff 0.6.9，`check src tests docs/benchmarks` 与 `format --check src tests docs/benchmarks` 均通过，未批量改写上述 12 个文件。前文保留为当时实际工具输出记录；最终修复和验证见 `TERM_CONSISTENCY_GUIDANCE_REPAIRS_2026-12-06.md`。
