# 轻小说翻译器后续功能开发指南

适用基线为 V1.6.5 分支工作区，含 2026-12-15 的五项修复。面向接手代码的 AI 开发者和验收人员。此文档定义建议方案，未发布的模块名、表名、交互、阈值、里程碑均可根据后续需求调整。产品价格、模型能力、用户授权不能从示例推断。

[接手说明](#start) · [公共约束](#common) · [质检中心](#quality) · [费用与预算](#cost) · [图片恢复](#images) · [系列术语库](#series) · [验证与交付](#acceptance)

<a id="start"></a>

## 0. 接手时先做什么

**建议复制给下一位 AI 的任务说明**

> 阅读根目录 AGENTS.md 和本指南。先确认当前分支与工作区，不重置任何未提交改动。按本次指定的模块和里程碑实施。未指定时先完成 Q1 质检中心只读版，并验证后汇报。先阅读下方列出的真实入口和测试，给出本次涉及的文件、数据迁移和风险。写最小失败测试再修改代码。使用模拟提供商、临时数据目录和合成书籍。不要发送真实书稿、触发付费请求或对真实书库做迁移演练。每个阶段都要实际运行对应定向测试，说明通过数、未覆盖情形、回滚方法和下一步。不要把设计中的能力表述为已经实现。用户最新指令及仓库规则优先。

**阅读顺序**　先读第 1 章的公共约束，然后按下表定位。优先让已有数据可见，再开放会写入书库、覆盖译文或产生费用的动作。

| 顺序 | 里程碑 | 可以独立验收的结果 | 依赖与暂缓项 |
|---|---|---|---|
| 1 | Q1、Q2 质检中心 | 全书报告、定位、忽略和增量复检 | Q1 纯本地。Q3 付费重译等待 C1 预估 |
| 2 | C1、C2、C3 费用 | 预览、按书账本、可选预算控制 | 未覆盖所有付费入口前不能宣称全书硬限额 |
| 3 | Q3 定向处理 | 只发送用户确认的行，逐行检查结果 | 依赖 Q1、Q2、C1，接入已启用的 C2/C3 |
| 4 | I1、I2、I3 图片 | 逐张记录、续跑、失败重试、原图对照 | I1 可先离线开发。联网动作沿用 C2/C3 |
| 5 | S1、S2、S3 系列 | 建系列、跨卷继承、冲突与影响分析 | 规则接入要同时覆盖主编辑器、队列、质检和历史 |

每个阶段对应一个可单独评审的变更。若同时被要求完成全部阶段，按依赖连续推进。不要因实现某个模块顺手重排主窗口、替换 UI 框架或重写队列。

### 0.1 先确认代码版本

在仓库根目录使用 PowerShell。若未安装项目虚拟环境，使用仓库当前声明的开发依赖与受支持的 Python 版本。

```powershell
git status --short
git log -1 --oneline
Get-Content -Encoding UTF8 AGENTS.md
$python = ".\.venv\Scripts\python.exe"
& $python -V
rg -n 'build_preflight_report|def run_quality_check|def retranslate_indices|def image_run_status|def merge_effective_rules' src
```

本指南中的路径均相对仓库根目录。通过符号定位，避免依赖行号。若缺少 `src/application/translation_prompt.py`、`image_run_status` 或 `selected_indices`，先核对修复是否已同步。分支名和版本号相同也可能缺少未提交文件。

### 0.2 本次修复构成后续基线

| 已有能力 | 后续实现必须保留的行为 | 建议回归入口 |
|---|---|---|
| 选区原文 | `TranslationController.translate_selected_rows` 通过适配器读取文档，保留 `00123`，跳过空白。无文档的旧调用者走 Tcl 原始字符串 | `tests/test_preflight_quality_usage.py` |
| 选区预检 | 已有译文的选中行进入预检，未选长行不能触发长行告警。预检覆盖与写回授权是两件事 | 同上 |
| 预估 | `build_preflight_report` 使用 `plan_batches`、固定指令和协议。Hunyuan-MT 使用专用用户提示。当前估值未扣缓存，未计动态术语、重试及额外分析 | 同上、`tests/test_long_context_ui.py` |
| 复检 | 筛选重新显示靠前行时恢复原顺序，结果归零时“质检问题”视图为空。INFO 仍单独计数 | `tests/test_main_window_filter_order.py`、`tests/test_target_language_glossary.py` |
| 图片 | 主窗口两种模式共用 `ImageTextTranslator.process_all_images`，队列复用 `image_run_status`。成功数、跳过数、失败数可对账 | `tests/test_image_translation_workflow.py` |

<a id="common"></a>

## 1. 四项功能共用的工程约束

### 1.1 从实际入口跟踪数据

| 责任 | 先读现有代码 | 开发时的边界 |
|---|---|---|
| 用户操作和主线程 | [主窗口](../src/ui/main_window.py)、[翻译控制器](../src/ui/translation_controller.py)、[表格适配器](../src/ui/translation_table_adapter.py) | 新窗口只管理控件、事件和视图状态。跨功能规则放在 application 或 domain |
| 行与书籍身份 | [文档模型](../src/application/translation_document.py)、[书籍注册](../src/application/book_registry.py)、[会话](../src/application/document_session.py) | 表格 item、显示行号、文件名都不能作为持久身份。使用 BookContext.book_id、row_id 和版本信息 |
| 翻译与调度 | [引擎](../src/core/translator.py)、[队列](../src/core/queue_scheduler.py)、[批次规划](../src/application/batch_planner.py)、[请求预算](../src/application/request_budget.py) | 继续复用现有准入、限流、行定位、缓存及失败恢复。只在边界接入统计或检查 |
| 存储与并发 | [路径解析](../src/infrastructure/storage_paths.py)、[写租约](../src/application/book_write_lease.py)、[保存协调](../src/application/book_save_coordinator.py)、[运行库](../src/infrastructure/book_runtime_store.py) | 使用当前数据目录。正文、规则、费用和派生缓存各自定义写入者与恢复语义 |
| 异步 UI | [通用邮箱](../src/ui/ui_callback_mailbox.py)、[翻译事件](../src/application/translation_events.py)、[翻译邮箱](../src/ui/translation_event_mailbox.py) | 进度可按键合并，最终结果和计费事件不能因界面关闭而丢失。控件操作只在 Tk 主线程执行 |

建议统一异步流程如下。业务写入成功后即使 UI 已关闭，也需要留下可恢复结果。

```mermaid
flowchart TD
    A[主线程捕获书籍与行版本] --> B[后台构建计划]
    B --> C{是否有付费或覆盖操作}
    C -->|有| D[展示范围和费用并取得对应授权]
    C -->|无| E[核验计划版本]
    D --> E
    E -->|过期| F[终止旧计划并提示刷新]
    E -->|有效| G[执行并记录结果]
    G --> H[提交前核验当前行和规则]
    H -->|已变化| I[保留人工修改并记录跳过]
    H -->|未变化| J[通过已有协调器保存]
    I --> K[邮箱通知当前会话]
    J --> K
    style D fill:#fff3e0,color:#7c2d12
    style F fill:#fee2e2,color:#7f1d1d
    style J fill:#dcfce7,color:#14532d
```

### 1.2 快照与写回

1. Tk 主线程采集当前书籍、session_id、文档实例或代次、语言、所选行的稳定 ID 和版本。纯读取任务也带 request_id，连续点击时仅最新任务可以更新视图。
2. 传给线程的数据为不可变元组或冻结值。`TranslationDocument.row(i)` 返回可变对象，复制必要字段。大书按块采集，在各块之间核对文档版本。组装途中变化则丢弃并重新排队。
3. 展示计划与实际发送共用一份范围。任何会等待的弹窗、自动术语准备、模型切换、批次拆分都有机会让计划失效。发送前复核书、语言、模型、规则摘要和目标行版本。范围扩大或费用上界增加时重新确认。
4. 正文写入沿用 `TranslationController._apply_to_document`、文档模型、已有撤销与保存链路。不要直接改 Treeview、项目 JSON 或运行库中的行来伪造提交。流式预览不进入质检、术语学习或最终译文统计。
5. 插入或删除导致绝对行号变化时，从 row_id 重新定位。若同一 row_id 的原文摘要、edit_revision、metadata_revision 或目标语言不同，记录过期。不要自动把付费结果覆盖到新行上。
6. 取消后停止新任务，处理已派发请求的终态。关闭窗口时避免 UI 线程无限等待。旧任务的 UI 通知按 session_id 丢弃，费用仍记入原书，绝不能转给新打开的书。

### 1.3 存储、迁移和回滚

- 优先放在 `ResolvedStoragePaths.books_dir` 管理的目录或当前 EPUB 的 mapping 目录。不要硬编码仓库、桌面或可执行文件旁的路径。若新目录不在现有迁移清单内，补齐 `src/infrastructure/storage_migration.py` 和备份测试。
- 下文建议费用与系列用独立 SQLite 库，避免立即修改复杂的书内运行库。每线程独立连接，短事务，设置有限等待。事务内不做网络请求、弹窗或等待另一个数据库。多进程写入依赖数据库唯一约束和版本条件，进程内互斥只能作为补充。
- 首次写入前检查版本。新建空库可直接建表。升级时先制作可读取的备份，SQLite 使用一致性备份，验证版本、行数和完整性，再事务迁移。重复启动必须幂等。遇到更高版本切换只读并告知用户，禁止用空库覆盖。
- 磁盘满或文件被占用时，区分未提交、已提交但界面未刷新、写入结果未知。最后一种先按操作 ID 重查，不重复执行付费动作。对无法确认的预算保留占用并提供核对入口。
- 诊断日志只记录功能、随机任务 ID、阶段、计数、时间和原因码。书稿、原始响应、凭据、完整请求、临时图片链接不进入费用表或诊断导出。用户主动导出的业务报告要预览字段和目标路径。
- 新功能按阶段设置独立开关。关闭质检面板可以恢复原筛选；关闭预算控制不能清除账本；禁用系列继承前要提示规则变化；回退图片功能前生成兼容清单。降级前验证旧版仍能读取正文与已有译图。

<a id="quality"></a>

## 2. 质检中心（Q1–Q3）

### 2.1 用户目标和现状

译者在一万行中希望先处理漏译和内部标记，再核对数字、重复和术语。点击问题看原句、译句和上下文，改完只复检受影响行。允许保留有意重复的台词。第一次打开时绝不自动发起翻译。

[quality_review.py](../src/application/quality_review.py) 已有 `inspect_quality`、`QualityReport`、`QualityIssue`、`ignored_issue_ids` 和 `to_dict`。现有 `MainWindow.run_quality_check` 将非 INFO 问题折叠为表格行集合，未保留完整交互报告。先扩充报告消费层，保留当前判定阈值和旧入口。

| 类型 | 初始分组 | 展示证据与默认动作 |
|---|---|---|
| MISSING_TRANSLATION | 错误 | 非空原文及空译文。定位、人工补译、加入补译列表 |
| INTERNAL_MARKER | 错误 | 标记片段及所在行。可编辑，不自动删除类似正文的字符串 |
| NUMBER_MISMATCH | 警告 | 原译两侧数字列表，标出缺失、增加、重复次数。日期和单位交给人判断 |
| UNCHANGED_TRANSLATION | 警告 | 并列显示原文与译文。专名可忽略 |
| LENGTH_ANOMALY | 警告 | 原译长度与比例，不推断模型必然漏译 |
| REPEATED_TRANSLATION | 警告 | 同组首行、当前行和跳转。允许同一句对白重复出现 |
| GLOSSARY_MISS | 警告 | 原词、期望译名、允许变体、语言与来源。跳转规则或查看影响 |
| GLOSSARY_REVIEW | 待人工复核 | 词形或分词不确定，独立计数。不得自动改写，不计入红色错误 |

### 2.2 Q1 只读工作流

建议新建 `src/application/quality_session.py`、`src/ui/quality_window.py` 和 `tests/test_quality_session.py`。主窗口负责注入回调和书籍上下文，不再堆叠报告逻辑。

```text
质检中心    第 2 卷 · 中文    [重新检查] [取消] [导出报告]
错误 2 项    警告 4 项    待复核 1 项    涉及 5 行    已忽略 1 项
[全部章节 ▾] [全部类型 ▾] [只看未解决] [搜索原文或译文       ]
章节    原文行号    级别    类型          原因                    状态
02         128      警告    数字不一致    12 → 10                 待处理
───────────────────────────────────────────────────────────────────
前一句 ……
原文   Alice has 12 apples.
译文   爱丽丝有 10 个苹果。
后一句 ……
[定位正文] [编辑译文] [忽略此项] [加入重译列表]
```

1. 入口保留“运行质检”，新增“查看最近报告”。同一书只建一个窗口实例。无书、加载中、报告过期、检查中、无问题、检查失败分别有明确状态。报告过期时允许查看，禁用基于旧行的写操作。
2. 主线程取 `_build_runtime_project()` 的副本、章节、行身份、语言和 `_effective_glossary_rules` 的不可变结果。混合目标语言的书按行记录的语言分组检查术语。未标注语言显示“语言待确认”，不得静默改写语言元数据。普通数字、长度、漏译检查不依赖语言。
3. 后台执行纯检查，给每个问题附加稳定身份。建议定义 `ReviewSnapshot(book_id, session_id, document_version, language, rules_digest, rows)` 和 `ReviewFinding(key, row_id, line_index, severity, kind, evidence, state)`。evidence 用结构化字段，禁止从中文 message 反向解析数字和行号。
4. 汇总同时保留“问题项数”和“去重行数”。默认按级别、文档行号、类型排序，正文仍按文档顺序。左键选中显示详情，双击或 Enter 定位。Esc 关闭并还原焦点。选中一行的多个问题时，重译候选只出现一次。
5. 定位时调用 `TranslationDocument.find_row_index` 和 `TranslationTableAdapter.item_id`。若正文筛选挡住该行，提示并临时切到全部，记住原筛选与滚动位置。返回时按最新文档恢复。查找失败显示“正文已变化，请复检”。
6. 替换当前报告后同步 `_quality_issue_items`、首次选中行、筛选状态和 onboarding 通知。零问题时清空旧问题列表。只有 INFO 时保留待核入口，不自动切换到红色问题筛选。
7. 展示大报告时，分页或按时间分片插入 Tk 控件。长文本详情允许复制和折行。确认 100%、150%、200% 缩放、键盘导航、长章节名及 1024×768 窗口下仍可操作。所有耗时计算和文件写入放到后台。
8. 导出优先支持 UTF-8 JSON。默认仅包含报告版本、生成时间、语言、统计、行号、类型、原因码和处理状态。原文、译文、规则内容需勾选并确认。写入临时文件再原子替换。取消不得留下半份报告。

### 2.3 Q2 忽略、已处理与增量更新

**建议接口**，均是待实现的方法。参数是值对象，UI 只接收已计算的结果。

```python
class QualitySession:
    def inspect(self, snapshot, *, cancelled) -> "ReviewReport": ...
    def refresh(self, previous, snapshot, changed_row_ids, *, cancelled) -> "ReviewReport": ...
    def set_disposition(self, key, disposition, *, expected_revision) -> None: ...
    def plan_retranslation(self, snapshot, selected_keys) -> "ReviewPlan": ...
```

持久记录建议只保存用户动作。位置为 `books_dir/review/<book_id>.sqlite3`，文件名使用经过校验的内部标识。无持久书籍身份时只提供本次会话忽略，明确说明关闭后失效。

| 字段 | 约束 |
|---|---|
| book_id、row_id、kind、evidence_hash | 联合唯一。evidence_hash 对规范化 JSON 做 SHA-256，携带算法版本 |
| disposition | ignored、acknowledged。resolved 从新检查推导，不允许按钮直接把仍存在的错误视为已修复 |
| revision、updated_at | 条件更新，发生冲突时刷新对应行，不覆盖另一个窗口的选择 |

证据至少含原译文摘要、实际语言、规则判定版本。术语包含 source、target、variants、match_mode 和命中规则标识。重复问题还需首行 row_id 和归一化译文摘要。现有非术语 issue_id 使用类型与行号，不能直接跨重开作为永久忽略键。删除或修改证据后旧忽略自动失效。同一行忽略数字问题不得隐藏标记残留。支持“查看已忽略”和“撤销忽略”。

**增量算法**

1. 维护 `row_id → findings`、`row_id → normalized_target`、`normalized_target → 按文档序排列的 row_id 集合`。与现有检测器使用完全相同的空白、casefold、长度和标点处理，把公用函数提取出来。
2. 编辑提交、撤销、重做、批次成功写入、术语补修后，累积实际发生变化的 row_id。建议 250 ms 合并窗口。流式预览不得触发。连续编辑结束后再处理最后一次变化。
3. 重算变更行的局部检查。重复译文依赖其他行，取编辑前和编辑后两个分组的并集，重新选首行并刷新所有关联提示。例如 A、B、C 同译，A 改掉后 B 不再重复，C 应指向 B。
4. 规则改变时按变化前后原词的并集定位影响行。复用 [glossary_impact.py](../src/application/glossary_impact.py) 和 [term_run_guard.py](../src/application/term_run_guard.py)。证据缺失、语言整体变化、整书替换、行重排或版本不连续时回退到完整的本地质检。这里所说的完整质检是用户书籍检查，不是运行全仓测试。
5. 只在 session_id、任务序号、文档版本仍相符时交换结果。取消保留上次有效报告并标记过期。若某条问题消失，选中下一条；若列表清空，焦点返回结果摘要。
6. 用随机编辑序列比较增量和完整检查。按稳定行 ID、类型、严重度、结构化证据排序后逐项相等。不要只比较条数。

### 2.4 Q3 定向重译的边界

- 预览按行去重，显示原选中项数、有效行数、跳过的人工行、空原文、语言不明行以及预计输入和输出。默认排除人工编辑、已失效和 INFO。首版让人工行走编辑器，避免批量覆盖。
- 按实际目标语言分组。混合语言分别生成计划，串行进入已有单任务控制。用户取消后不再启动后续语言组。命中缓存也要走同一写回验证。
- 先检查 `TranslationController.retranslate_indices`。它接受绝对索引，默认运行标签为 `term_recheck`，内部不会替你完成质检费用确认。不得直接复制默认标签，以免误用术语修补凭证。要么提取通用稀疏重译用例，要么显式支持 `quality_recheck`，并逐一核对 `_new_run_id`、`_begin_run`、进度分发、终态分发、`_apply_to_document`、回退预览、保存和费用来源。新标签不能丢失已有规则版本保护。
- 只有用户确认的索引可以派发，使用行 ID 与版本快照。失败保持旧译文，成功通过文档提交，收到保存结果后才标记已保存。每一行都重新检查，生成成功不等于问题已解决。报告分别列出已解决、仍有问题、冲突跳过、失败和取消。
- 导出 EPUB 时允许展示仍有问题的摘要，不擅自新增强制拦截，也不在导出时自动调用模型。

### 2.5 Q 验收清单

| 编号 | 构造与操作 | 必须观察到 |
|---|---|---|
| Q01 | 原文 12，译文 10 且含 [LINE_001] | 两项一行。忽略数字后仍显示标记错误 |
| Q02 | 只有词形待核 | 待核可以定位，普通问题行集合为空，付费调用为零 |
| Q03 | 首轮 B、C，次轮 A、B、C，再修复全部 | 顺序为 BC、ABC、空。切回全部后 ABC |
| Q04 | 三个相同长译文，编辑首行后撤销 | 首行引用和忽略状态随证据恢复，结果与整书复检相同 |
| Q05 | 选三项分属同一机器行和一行人工译文 | 只发一行，报告跳过人工行，原译文无改动 |
| Q06 | 等待重译时编辑该行或切换到另一本 | 过期结果不写入。已发生费用归原书 |
| Q07 | 检查中再次检查，后台按相反顺序返回 | 只展示最新版本，关闭窗口无 Tk 异常 |
| Q08 | 无 API 配置、离线、空白书稿 | 本地检查可运行，无网络、无覆盖、状态准确 |

<a id="cost"></a>

## 3. 费用预览、统计与可选上限（C1–C3）

### 3.1 先分清三种数字

| 数字 | 来源 | 允许的用途 |
|---|---|---|
| 预估用量 | 分批计划、提示词、模型配置、预计输出 | 开始前决策。可显示范围，不能作为账单 |
| 返回用量 | 服务商返回且能匹配本次请求的 usage | 与当时的价格快照计算费用。没有明确金额凭证时仍称“按用量估算” |
| 结算金额 | 服务商明确返回的可归属金额或用户核账记录 | 单独标记来源与币种。不可与同次请求的估算相加 |

现有 [usage.py](../src/application/usage.py) 的 `UsageStatistics.record_metrics_delta` 汇总成功请求、重试、缓存和估算 Token。`MainWindow._record_translation_usage` 在运行终态读取累计快照；切换书籍会重新初始化窗口统计。它不能可靠还原每个请求的归属与实际结算。`BookRuntimeStore.iter_usage` 保存的术语使用证据和 `reserve_term_attempts` 的补修授权也不能充当金额账本。

### 3.2 C1 价格与开始前预览

建议新增 `src/domain/pricing.py`、`src/application/cost_preview.py` 和 `src/ui/cost_panel.py`。先提供不开启预算控制的只读估算，测准后再接入储存。复用 [设置页](../src/ui/settings_window.py) 和已有 `input_price_per_million`、`output_price_per_million`。参考 [术语窗口](../src/ui/glossary_window.py) 对候选 AI 分析的估价逻辑，统一单位和显示。读取配置使用 `load_secret=False`。

**价格方案建议**

```json
{
  "schema_version": 1,
  "price_id": "demo-chat-v1",
  "provider": "example",
  "endpoint_id": "configured-endpoint-id",
  "model": "demo-model",
  "currency": "CNY",
  "input_price_per_million": "2.00",
  "cached_input_price_per_million": "0.50",
  "output_price_per_million": "6.00",
  "image_per_unit": null,
  "valid_from_utc": "2026-12-01T00:00:00Z"
}
```

这是合成价格。禁止作为真实默认值。金额从字符串解析为 Decimal，校验有限、非负、币种明确。空白为未知，零表示用户明确配置免费。模型、提供商、计价端点、能力或币种变化时要求匹配价格方案。不要把完整访问地址、查询参数或 Key 作为持久标识。修改价格只影响新请求，已有记录保存原价格版本。

**计算规则**

1. `build_preflight_report` 为基础输入。长上下文按实际预算分批，小模型按单行。按批次取运行时相同的 `GlossaryRuleSnapshot.batch_payload` 计算动态规则追加量。不要为每一批都加整本术语表。若无法取得一致快照，写明“未含动态术语”。
2. 只在能复现运行时缓存键、有效期、协议、提示版本和注入摘要时估计命中。现有 `SmartCache.get` 有统计或访问副作用时，新增只读探测接口。不得把按行重复误作整批命中。展示未知命中时不预先减价。
3. 输出估算采用与语言对、模型、任务类型匹配的历史样本。首版可以用现有输出基数和公开标注的上下浮动展示情景范围。明确样本数和来源。`output_budget_tokens` 是请求规划额度，不能直接当已消费 Token。
4. 费用公式为 `(普通输入 × 输入价 + 缓存输入 × 缓存价 + 可计费输出 × 输出价) / 1_000_000 + 图像计费单位 × 单价`。先判断提供商的 input_tokens 是否已含缓存，若已含则先减去缓存部分。响应已包含 reasoning 时不能重复叠加。对不支持的阶梯价格、按分辨率计费或未知细分项显示待核金额。
5. 金额计算保留精度，入库建议用 Decimal 规范化字符串或统一 10⁻¹² 货币单位的整数并检查范围。只在展示时舍入。预算保留向上取整，不能把大量小额请求逐次舍为零。不同币种分栏，未配置汇率时永不相加。
6. 预览列出书名、操作、目标行数、预计请求数、估计输入和输出、缓存可确认数、估计范围、价格版本、未覆盖项和本书累计。默认折叠嵌入预检区域，保留现有普通无风险操作不增加弹窗、超长模式展示预算说明的行为。需确认的付费操作合并到原确认框。
7. 估算与开始之间若切换模型、选区、语言或术语版本，旧预览过期。展示新估算后再按当前授权决定是否启动。为每个预览生成不含正文的 plan_digest。

**手算样例**　输入总量 100,000，含缓存 20,000，输出 40,000。按上例价格，普通输入 0.16 元，缓存输入 0.01 元，输出 0.24 元，合计 **0.41 元**。若另有一次本地缓存命中，费用增加 0。若价格未配置，只显示数量和“价格未配置”，不显示 0 元。

### 3.3 C2 逐次请求账本

建议新增 `src/application/usage_ledger.py` 接口、`src/infrastructure/sqlite_usage_ledger.py` 实现。一个库管理多书，建议位置 `books_dir/accounting/usage.sqlite3`。按 book_id 隔离；临时书使用明确的 session scope，保存为正式书后按唯一事件 ID 关联一次。复制、分叉书籍不继承历史费用或预算。

最小表结构草案如下。正式落地补齐版本迁移、索引、约束、异常处理和备份。

```sql
CREATE TABLE price_snapshot (
    price_id TEXT PRIMARY KEY,
    currency TEXT NOT NULL,
    rates_json TEXT NOT NULL,
    captured_utc TEXT NOT NULL
);
CREATE TABLE usage_attempt (
    attempt_id TEXT PRIMARY KEY,
    book_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    logical_request_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
    feature TEXT NOT NULL,
    model_id TEXT NOT NULL,
    price_id TEXT REFERENCES price_snapshot(price_id),
    state TEXT NOT NULL,
    meter_source TEXT NOT NULL,
    input_tokens INTEGER,
    cached_tokens INTEGER,
    output_tokens INTEGER,
    image_units INTEGER,
    reserved_units INTEGER NOT NULL DEFAULT 0 CHECK (reserved_units >= 0),
    cost_units INTEGER CHECK (cost_units IS NULL OR cost_units >= 0),
    started_utc TEXT NOT NULL,
    finished_utc TEXT,
    UNIQUE (book_id, run_id, logical_request_id, attempt_no)
);
CREATE INDEX usage_by_book_time ON usage_attempt(book_id, started_utc);
CREATE INDEX usage_by_run ON usage_attempt(book_id, run_id, feature);
```

- 建议增加 `budget_policy(book_id, currency, limit_units, policy_revision, enabled)`，按书和币种唯一。更正使用追加的 adjustment 表记录原请求、差额、原因和时间，保留历史。不用删除失败记录来调整费用。
- feature 至少包括正文、选区重译、质检重译、术语补修、自动术语提取、候选分析、图片 OCR、图生图。队列和主窗口另设 origin，避免同一请求按功能与入口重复计费。连接测试、未绑定书籍的模型测试归独立范围。
- logical_request_id 表示一个逻辑批次。重试保留此 ID，attempt_no 递增。缩批重派使用新逻辑 ID 和父请求 ID，单独计量。attempt_id 在物理调用前创建并持久化。事件重放保持原 ID，不能重新随机生成。
- 状态建议 `reserved → sent → metered / estimated / unknown`，发送前取消可进入 released。本地缓存命中单独统计，不记物理调用。明确有响应但用量未知时保留估算标识。超时、断网、取消无法确定是否计费时记 unknown。迟到的有效 usage 可以把 estimated 或 unknown 替换为 metered，重复终态不能重复扣费。
- 每个 ledger 操作用唯一 ID 和预期旧状态做条件更新。对账单更正和迟到回调分别测试重复投递。不要在 Tk 事件是否被消费上决定是否记账。

**必须逐个核对的入口**

| 调用位置 | 应挂接的事件 | 常见重复或缺失 |
|---|---|---|
| [base_api.py](../src/api/base_api.py) 的 _direct_translate、translate_stream、vision_query | 实际 transport 发送前、收到最终 usage、重试、取消和失败 | 上层包装与底层同时记一次。无 usage 的流式尾包不能伪造成 0 |
| [translator.py](../src/core/translator.py) 与 [queue_scheduler.py](../src/core/queue_scheduler.py) | 传入冻结的 book_id、run_id、分批 ID、来源和价格快照，记录本地缓存命中 | 队列复用引擎时读了当前 UI 的书。恢复时把已完成批次再统计一次 |
| [automatic_glossary.py](../src/application/automatic_glossary.py)、[candidate_ai_analysis.py](../src/application/candidate_ai_analysis.py)、术语补修 | 显式标记各自用途，贯通到真正发请求的一层 | 自动扫描先于正文预检，可能已有费用。补修授权凭证与金额分开 |
| [image_text_translator.py](../src/core/image_text_translator.py)、[image_translator.py](../src/core/image_translator.py) | OCR 独立，图片生成按每次实际调用，记录成功响应但下载失败 | 生成后下载失败不代表未收费。不可把下载重试当新生成 |
| `MainWindow._record_translation_usage` | 只读汇总与兼容显示 | 禁止再把累计快照增量加到逐请求账本 |

优先通过不可变的请求上下文传递身份。线程池、引擎复用、回调延迟都不应依赖全局“当前书”。若 SDK 内部存在不可见的重试，先核对客户端设置，无法逐次计量的路径明确标成“仅逻辑请求统计”，不要虚构请求数。

### 3.4 C3 可选限额与并发

**默认关闭。** 先交付提醒阈值，再交付主动暂停。上游 RPM、TPM、上下文长度、术语补修次数与用户货币限额相互独立。不要把费用限制写进 `ProviderLimiter` 的速率算法。

1. 获取实际请求、最终输出上限和价格，计算本次可解释的保留金额 R。软提醒可用预估值。严格模式缺少价格、可信输出上界或计价单位时不自动发出，提供调整设置与取消。接口只能约束应用下一次派发，服务商最终出账仍需核对。
2. 用短事务 `BEGIN IMMEDIATE` 读取同书同币种预算版本、已确认花费 S、未结保留 H。若 `S + H + R > limit`，不插入新保留，释放数据库锁，返回“等待预算”。否则插入唯一 reserved 并提交。重放同一 ID 返回原结果，不再增加 H。
3. 释放事务后再进行网络操作。发送前取消释放 R。请求交给传输层后状态为 sent，此后无法确认时保留待核，重启时不能直接清零。模型回包成功后同一事务写实际用量并消除原保留。若估算转为实际，差额只影响一次累计。
4. 暂停只阻止新请求。已发请求按原路径保存、记录和归还并发额度。释放无须继续占用的工作线程和调度配额，保存待执行索引与暂停原因。队列中其他书继续。用户提高预算、补齐价格或核销未知项后再次准入，不能绕开限流。
5. 两个线程共享 1.00 元限制，已有 0.60 元，同时申请 0.30 元。必须恰有一个成功。若成功请求实际 0.08 元，第二次申请应能继续。首次请求若发送后失联，仍保留 0.30 元并展示“待核”。
6. 开启严格控制时，账本不可写必须在派发前提示。关闭控制时统计写入故障可降级并显示缺口。用户选择清理统计前，警示清理范围，活跃保留与待核请求禁止静默删除。

**验收测试**　建议 `tests/test_cost_preview.py`、`tests/test_usage_ledger.py`、`tests/test_spend_limit.py`。使用临时 SQLite 和确定性假时钟。断言 0.41 手算、缺价、免费、币种隔离、更换价格、两个窗口并发、同一事件投递三次、同一批拆分、延迟回包、切书、磁盘错误、进程恢复、自动术语预处理和图片下载失败。每项同时检查 UI 数字、账本行数和假 transport 调用次数。

<a id="images"></a>

## 4. 图片翻译增量恢复与对照（I1–I3）

### 4.1 现有文件与目标

当前 `images.json` 描述原图，可能由映射版本目录提供。使用 `resolve_mapping_file` 和 [image_asset_store.py](../src/infrastructure/image_asset_store.py) 的 `load_image_bytes`，同时支持旧 base64 和本地文件。`ImageTextTranslator.process_all_images` 负责检测、筛选与生成，`ImageTranslator.translate_images` 返回成功映射。当前每次运行结束会原子写入 `image_translation_result.json`。它是导出清单，无法表达每张图的未决请求或取消边界。

当前状态字段为 `succeeded / partial / failed / empty`。summary 的 detected 是交给生成器的数量，全部插图模式并没有执行 OCR。检测或读取失败数为 `failed - (detected - translated)`。成功译图、确认无需翻译和失败三者之和应等于本次完成遍历的总数。未来新增缓存、取消和待核时，单独定义可对账的状态，保留旧字段含义。

建议新增 `src/application/image_workflow.py`、`src/infrastructure/image_result_store.py`、`src/ui/image_review_window.py`。原图始终只读。初版只在同一 EPUB 映射内复用，避免把不同书稿或不同用户配置的结果误混。

### 4.2 I1 缓存身份与逐张持久化

先把 `_process_single_image` 的成功或失败返回值适配为结构化结果，再保留旧批处理返回成功字典的兼容层。每张完成立刻记录。只在循环末写整本清单仍会丢失中间进度。

| 持久对象 | 建议位置与字段 |
|---|---|
| 图像任务库 | `<mapping_dir>/image_jobs.sqlite3`。run_id、book_id、源映射版本、目标语言、mode、开始与终止时间、版本号 |
| 原图索引 | 书籍身份、EPUB 内完整路径、原图 SHA-256、实际格式、尺寸。路径用于引用，内容摘要用于判断复用 |
| OCR 结果 | ocr_key、状态、检测策略版本、来源模型、时间。默认只存检测结论和必要摘要，负结果有策略版本。失败不得作为无字缓存 |
| 生成尝试 | image_key、原图引用、attempt_id、状态、结果摘要、相对路径、原因码、是否可能已计费、更新时间 |
| 当前采用结果 | 同一源版本、原图路径和目标语言唯一，保存采用的不可变产物 ID，允许切回原图 |
| 译图产物 | `<mapping_dir>/translated_images/<image_key>/<output_sha>.<ext>`。不可覆盖已被旧清单引用的文件 |
| 导出兼容清单 | `<mapping_dir>/image_translation_result.json`。保留 result_map 和 result_count，仅发布当前已验证且已采用的译图 |

**键生成规则**

- 用固定字段名、排序键、UTF-8、明确默认值和 schema 版本序列化。字符串直接拼接会产生边界歧义。不能用 Python 进程内 hash。键中不含密钥、临时下载地址、时间或随机任务 ID。
- ocr_key 覆盖原图内容摘要、预处理策略、OCR 提供商与模型、检测提示版本、识别语言或目标语言相关策略。若 OCR 只提取原始文字且检测策略独立，可拆分识别缓存与判断缓存。现有逻辑检测“非中文”，切换目标语言时不能把这个结论当通用语言检测。
- image_key 覆盖原图内容摘要、规范化目标语言、提供商、端点身份、模型版本、最终生成提示摘要、实际使用的 OCR 信息、图片规格、处理策略和影响画面的术语摘要。只要最终输入相同，可让多个不同原图引用共享产物；各引用的采用状态仍独立。
- 同一键重新生成时新建 attempt。若提供商返回内容不同，用输出摘要分开存放，用户可从预览中选版本。重新生成失败不替换此前同键、同语言、同源且已核验的已采用结果。原图、语言或策略变化时旧结果只保留为历史，不静默发布。
- 命中时先核对作用域、完整路径、存在性、文件摘要、可解码性和导出尺寸条件。产物丢失或损坏进入需要修复状态，禁止仅凭文件名跳过。

### 4.3 I2 续跑与费用边界

```mermaid
flowchart TD
    A[读取原图并核对版本] --> B{有可复用的已采用产物}
    B -->|是| C[验证后加入导出清单]
    B -->|否| D{需要 OCR}
    D -->|是| E[复用或执行检测]
    E -->|无待译文字| F[确认跳过]
    E -->|检测失败| G[加入检测失败列表]
    E -->|需要翻译| H[预留费用并登记尝试]
    D -->|全部插图| H
    H --> I[提交一次生成请求]
    I -->|结果未知| J[待核对费用]
    I -->|取得结果| K[下载 校验 原子落盘]
    K -->|成功| C
    K -->|失败| L[保留已生成证据 优先恢复下载]
    style C fill:#dcfce7,color:#14532d
    style J fill:#ffedd5,color:#7c2d12
    style L fill:#fee2e2,color:#7f1d1d
```

| 状态 | 重开后的默认行为 | 不允许的行为 |
|---|---|---|
| pending、cancelled_before_send | 用户继续后重新规划 | 未确认自动发起新任务 |
| no_text | 同一检测策略命中时跳过。全部插图模式可显式覆盖 | 把 OCR 超时当成无文字 |
| detection_failed | 只重试检测失败项，区分本地读取失败与网络检测失败 | 无提示降级到全图付费 |
| generating、sent_unknown | 先查本地凭证。服务商支持查询时按原请求查询，无法判定则待核 | 自动重发可能已计费的生成 |
| generated_pending_download | 若已有可安全复用的服务商结果标识，恢复原产物下载 | 下载失败自动再调用生成 |
| generation_failed | 区分明确拒绝、配置错误、可重试和计费未知 | 确认前重复尝试费用不明的项目 |
| ready、adopted | 检查摘要，通过后复用。只导出 adopted | 把未采用预览自动混入导出 |
| stale、corrupt | 给出失效原因，允许修复或保留原图 | 使用另一语言或另一书的历史图片 |

**写入和恢复顺序**

1. 主窗口与队列按映射目录申请同一图片任务写租约，冲突时展示“当前书的图片已由另一任务处理”。不要长时间持有正文写锁。导出持有不可变产物快照或引用，清理时跳过。
2. 冻结原图清单版本和设置，分别展示总引用数、唯一图片数、可复用、待 OCR、待生成、待核和预计费用。OCR 未配置时沿用用户明确确认。配置在确认后丢失则暂停，不扩大处理范围。
3. 调用前写 attempt_id 和预算保留。服务商返回后先记金额归属和结果阶段，再下载。沿用现有下载、格式、尺寸和解码检查，不能为续跑绕过。若没有稳定服务端 ID，不建议持久化带签名的临时地址。明确提示无法恢复时需要用户决定是否重新生成。
4. 用 `write_bytes_atomic` 写到独立产物，校验摘要，再在短事务中保存 ready。由任务策略或用户采用后写 adopted。清单发布前核对书与源版本，使用 `write_json_atomic`。数据库、图片文件、JSON 之间不存在跨文件原子事务，因此记录发布代次并支持重建。
5. 三个故障注入点必须验证。文件已写但数据库未提交时，按 attempt 和摘要查找孤立文件，无法核实时留待清理。数据库已提交但清单未更新时重建清单。清单已更新但 UI 未收到时只恢复展示，不再生成。
6. 取消信号在每张图、每次网络请求前、重试等待和保存边界检查。已确认成功的保留，未发的停留待处理，已发送但结果不明的待核。不要为了“结束干净”写一份无条件空清单。
7. 仅重试失败项时，从清单或数据库读取当前仍有效的其他成功项，合并后发布完整映射。不能把本次成功子集直接覆盖整书清单。若本次为新来源或新语言，绝不能用合并逻辑带回旧译图。

### 4.4 I3 预览与导出

- 入口“图片结果”显示带缩略图的列表，按待译、可复用、失败、待核、已采用、保留原图过滤。右侧原图与译图等比例缩放，提供适应窗口、实际像素、同步平移、上一张和下一张。
- 后台生成缩略图，限制在途解码数量和缓存字节量。Tk PhotoImage 在 UI 线程创建并持有引用。快速切图用选中 ID 丢弃迟到预览。损坏图片显示占位和原因，不影响其他图片。
- 按钮“重试检测”“仅重试明确失败”“重新生成本张”“采用此版本”“恢复原图”分开。付费动作展示数量与预估，保留原图和切换已生成版本不产生网络调用。
- 同时检查 [export_helpers.py](../src/ui/export_helpers.py) 的读取、`TranslationController.export_epub_file`、双语导出选项，以及 [concurrent_window.py](../src/ui/concurrent_window.py) 内单独读取 result_map 的路径。提取共用清单加载方法，避免一处执行版本检查另一处绕开。继续遵守双语模式已有的图片策略。
- [image_rewriter.py](../src/infrastructure/image_rewriter.py) 支持相对路径与 `images/` 下的旧文件名，并在导出中验证替换图。预览要如实区分已生成、已采用、实际导出成功。封面或几何尺寸被拒绝时报告原因。
- 兼容旧字典及 schema_version=2。没有内容和语言证明的旧译图保留可预览与旧版导出路径，标注“历史结果未核验”，不能计为自动缓存命中。备份旧清单后再升级。清理只删除明确无引用、超出保留期的本功能产物，先列出范围和容量。

**I 验收**　准备 5 个引用，其中 2 个内容相同、1 个无文字、1 个生成后下载失败、1 个正常。为一个唯一内容配置一次生成，断言去重后 4 次检测、3 次生成、3 个可用译图引用、1 个无需翻译、1 个待恢复。关闭重开仅恢复下载时新增生成次数应为 0。追加测试切换目标语言、相同文件名不同目录、同路径换图、损坏缓存、用户取消、同书双窗口、部分失败后再试和队列导出。假客户端分别记录 OCR、生成、下载调用次数。

<a id="series"></a>

## 5. 系列小说共享术语库（S1–S3）

### 5.1 产品规则

解决“第 1 卷确认的译名，第 2 卷自动使用，而另一个系列同名角色互不干扰”。一个系列包含多本书，首版一本书最多属于一个系列。书籍通过 `BookContext.book_id` 关联，系列通过随机 series_id 关联。书名、作者和文件名只用于搜索和建议，不自动建立关系。单卷用户无需创建系列。

**作用域行为**

- 全局规则适用于未被更具体规则覆盖的书。系列规则适用于成员书。本书规则只在当前书生效。未确认候选、忽略项和自动抽取建议不能直接成为系列正式规则。
- 沿用 [glossary.py](../src/domain/glossary.py) 中 `GlossaryRule.key`、`normalize_target_language`、`select_glossary_rules`。先比较语言具体程度，再对同一规范原词和同一语言按本书、系列、全局的顺序决胜。不要按大小写或简单字符串包含自行合并。
- 保留原绑定语言。例如 zh-Hans 可以继承 zh，zh 不可向下继承 zh-Hans，zh-Hant 不继承 zh-Hans。相同作用域、同一键出现多个互斥译法时阻止发布并要求解决。允许变体应使用 target_variants，不能插多条冲突主译法。
- 规则记录必须保留目标语言、原词及别名、译名、可接受变体、匹配模式、来源和确认状态。实体 ID 管理人物别名组，单条可执行绑定按现有规范键检查冲突。同名不同人无法用现有单键自动区分时，保留本书例外并列入人工复核，不猜测上下文。
- 系列发布只改变有效规则和待复检状态。默认不改已有译文、不打开其他卷的写事务、不自动触发任何跨卷付费重译。未加入系列的书结果应与基线完全一致。

**决策样例**　下表假设同一原词。斜线左侧是绑定语言，右侧为译名。

| 请求 | 全局 | 系列 | 本书 | 期望 |
|---|---|---|---|---|
| zh-Hans | zh / 艾琳 | zh / 爱琳 | 无 | 爱琳，来源系列，继承 zh |
| zh-Hans | zh-Hans / 艾琳 | zh / 爱琳 | 无 | 艾琳，语言更具体 |
| zh-Hans | zh / 艾琳 | zh-Hans / 爱琳 | zh-Hans / 艾凛 | 艾凛，来源本书 |
| zh-Hant | 无 | zh-Hans / 爱琳 | 无 | 无适用规则 |
| en-GB | en / Erin | en-US / Eryn | 无 | Erin，不继承兄弟语言 |
| zh | zh / 艾琳 | 未确认建议 | 无 | 艾琳，建议不参与执行 |

### 5.2 S1 数据模型与书籍关系

建议建立 `src/domain/series.py`、`src/application/series_service.py`、`src/infrastructure/series_store.py` 和 `src/ui/series_window.py`。系列库建议路径 `books_dir/series/catalog.sqlite3`。不要把系列全部规则复制到每本书的 glossary 文件，否则难以区分继承和本地覆盖。

| 表 | 关键字段和约束 |
|---|---|
| series | series_id 主键、display_name、revision、active_snapshot_id、created_utc、archived_utc。重命名不改变 ID |
| series_member | book_id 唯一、series_id、sort_key、volume_label、membership_revision、joined_utc。排序键与“外传 1”等展示标签分离 |
| series_entity | series_id、entity_id、display_name、category、notes、revision。别名记录通过实体 ID 关联 |
| series_binding | series_id、entity_id、source_raw、source_key、language、target、variants_json、match_mode、state、origin_book_id、revision。已发布有效键唯一 |
| series_snapshot | snapshot_id、series_id、revision、execution_digest、canonical_rules、created_utc。序列化不可变，可在撤销时读旧值 |
| series_change | change_id、series_id、base_revision、new_revision、operation_id 唯一、actor、reason、created_utc。撤销产生新版本 |
| series_evidence | series_id、entity_id、book_id、row_id、source_digest、chapter_id、scan_generation。按索引查首次出现，默认不保存原句 |
| pending_impact | change_id、book_id、language、old_digest、new_digest、state、checkpoint。唯一键防止重复登记 |

建议服务接口如下，名称仅供实现时参考。

```python
class SeriesService:
    def create(self, display_name): ...
    def preview_membership(self, book_id, destination_series_id): ...
    def apply_membership(self, plan, *, expected_membership_revision): ...
    def propose_promotion(self, book_id, entity_ids, language): ...
    def publish(self, changes, *, expected_revision, operation_id): ...
    def effective_snapshot(self, book_id, language): ...
    def scan_impact(self, change_id, *, cancelled): ...
    def revert(self, change_id, *, expected_revision): ...
```

1. 用户通过书籍管理或术语窗口建立系列，选择当前书或已登记的卷。候选显示书名、卷号、简短来源路径和注册状态。找不到正文或身份冲突的书允许查看关系，暂缓写入。
2. 加入、移出、移动前展示生效规则增减与本书冲突。用户确认后单事务改变关系、递增 membership_revision 和登记影响任务。已保存路径变化但 book_id 相同，关系仍在；复制分叉后的新书需要显式加入。
3. 排序先比较 sort_key，再按 book_id 保证确定性。插卷和外传改变阅读次序只影响“首次出现”，不能改变翻译缓存。首次出现优先卷序，再按 EPUB spine 和正文行序。只扫描过部分卷时显示“已扫描卷中首次出现”。
4. 第一版提供归档、恢复和移出，不做级联删除正文。归档系列时展示涉及卷数及失效规则。历史引用期间保留所需快照。备份与恢复要连同系列、成员、版本和关联身份，不能仅导出平铺术语对。

### 5.3 S2 统一解析与缓存

当前 [book_glossary.py](../src/domain/book_glossary.py) 的 `merge_effective_rules` 合并全局和本书。增加系列功能最容易遗漏的是其他路径仍然只读旧两层。建议抽取一个纯函数解析三层，另设应用服务加载来源。旧函数保留原签名并在无系列时复用经过等价测试的逻辑。

```text
读取 global_rules、series_snapshot、book.confirmed_rules()
→ 规范化目标语言与键，在每层拒绝同键冲突
→ 合并所有候选，按现有语言链筛选每个原词的最佳语言
→ 同键按本书、系列、全局选唯一项
→ 固定顺序输出 rules、provenance、execution_digest、source_revisions
→ 注入、校验、质检、历史、影响分析使用同一结果
```

- rules 只包含生效的执行字段。provenance 另存作用域、绑定 ID、继承语言、本地覆盖说明。只改显示名、卷号、备注不应使翻译缓存失效。修改译名、允许变体、匹配方式或执行语言必须改变相关校验摘要。
- source_revisions 包含全局版本、系列 ID 与快照、成员版本和本书版本。用于判断是否重读。execution_digest 反映有效执行语义。继续使用批次实际注入摘要作为翻译缓存身份的重要部分，避免无关规则或备注让整本缓存失效。
- 读快照时若系列库损坏、版本过高或已登记的快照丢失，明确显示“系列规则不可用”。不把读取失败当成没有加入系列。允许查阅本地译文，规则相关写入和依赖该系列的自动任务暂停，待恢复或用户显式解除关联。
- 校验版本和发布必须使用条件更新，如 `UPDATE series SET revision = revision + 1 WHERE series_id = ? AND revision = ?`，要求恰好一行成功。规则、快照、版本、变更单与待核记录在同一事务中提交。失败后读取新旧差异，让用户选择重新合并。避免持有系列事务时再争抢其他书的租约。

**逐个入口核验，不可只改一个窗口**

| 入口 | 必须处理 |
|---|---|
| `MainWindow._effective_glossary_rules` 与 `GlossaryWindow` | 展示和编辑使用同一来源。编辑继承项默认创建本书覆盖，写系列必须明确显示影响卷数 |
| [glossary_runtime.py](../src/application/glossary_runtime.py) 的 _effective_rules、snapshot、runtime_for_project、runtime_for_mapping_dir | 主窗口与队列均能解析 book_id。快照的版本缓存必须感知系列变更与移出 |
| [term_commit_worker.py](../src/application/term_commit_worker.py) 与 [term_policy_sets.py](../src/application/term_policy_sets.py) | 后台提交、继承规则保护、仅向后生效策略不能回到全局加本书两个来源 |
| [term_rule_changes.py](../src/application/term_rule_changes.py)、[term_sync_history.py](../src/application/term_sync_history.py) | 保存当时有效摘要和必要版本引用。旧历史缺系列字段时按旧两层语义读，不用今天的系列反算旧历史 |
| [term_run_guard.py](../src/application/term_run_guard.py)、翻译控制器、队列结果提交 | 发出后规则被改，按受影响键判断。只保护相关行，不丢弃无关译文。新批次重新冻结版本 |
| [automatic_glossary.py](../src/application/automatic_glossary.py)、[candidate_confirmation.py](../src/application/candidate_confirmation.py) | 自动提取不直接污染系列。若已有系列译名，作为建议展示，冲突时说明来源 |
| 质检、历史复检、影响预览、导入导出 | 相同书、语言、时点和输入应取得同一有效规则集合。批次注入仍按当前批次筛选，不能强制注入整个系列 |

开发前后各运行一次以下只读搜索。为每个剩余旧调用解释其来源是否已合并，特别检查 _global_rules 以及直接进入历史校验的路径。避免把已合并的系列再注入第二次。

```powershell
rg -n 'merge_effective_rules|confirmed_rules\(|get_glossary_rules\(|_effective_glossary_rules|rule_execution_digest|injection_digest' src
rg -n 'runtime_for_project|runtime_for_mapping_dir|TermCommitWorker|prepare_rule_transition' src
```

### 5.4 S3 提升、冲突、跨卷影响与撤销

**从本书提升到系列**

1. 在已确认实体或别名旁提供“提升到系列”。显示实体组、每个别名、语言、译法、变体、来源卷与首次出现。未确认项不可直接提升。
2. 预览分成新增、同值、同键不同值、被本书覆盖、其他语言五类。同值去重，不同值默认不覆盖。每个冲突允许保留系列、改为新译名、设为允许变体或继续保留本书例外。
3. 确认时验证来源书规则版本、成员版本、系列版本、选择范围与操作 ID。成功后默认保留原书现有规则，明确提示该卷仍是本书覆盖。可另行选择“改为继承系列”，独立核验和保存本书。第二步失败要明确提示系列已发布、本书覆盖仍在，不重复发布。
4. 第 1 卷“艾琳”、第 2 卷“爱琳”的冲突报告需区分正式规则冲突、历史机器译文差异和人工保留。名称相似不代表同一实体。高风险合并只列候选，不自动改变跨卷身份。

**影响与回滚**

- 为每本成员书计算变更前后有效规则差异。若同键已被本书覆盖且差异为空，报告“本书覆盖，实际不受影响”。按目标语言与变化原词过滤，复用已有影响分析和已提交译文证据。
- 逐卷只读扫描，分页返回，允许暂停、恢复、取消。开放中的书读取已核实快照。不可访问的书标为未扫描，不算 0。检查点保存 change_id、成员版本、书籍内容版本和下一段位置。重新打开文件发生变化则重扫该卷。
- 汇总列出涉及卷、可能变化的机器行、人工行、语言待核、无需修改和未扫描。允许按卷打开详情。用户显式选择后再调用定向处理，重复执行不得重复付费。保留本书已有的人工保护与仅向后生效语义。
- 撤销系列变更要对比当前版本和被撤销变更。若后续有人修改同键，先展示冲突。生成新的反向快照并再次登记影响，已写回的正文由本书自己的历史处理。撤销规则不会撤销费用或静默回滚其他卷的正文。

**S 验收**　覆盖六个语言样例、无系列等价、不同系列同名、两窗口同时发布、移入移出、路径变更、分叉身份、部分离线、备份恢复、自动术语准备、后台提交时修改相关或无关规则。为同一本书取编辑器、队列、质检、历史复检四份快照，确认同一时点的有效键和值完全一致。改备注应保持执行摘要，改命中译名应改变对应批次注入摘要。

<a id="acceptance"></a>

## 6. 验证、交付与独立任务拆分

### 6.1 公共验收数据

建立临时目录，运行结束后只清理本次测试创建的数据。不要拿用户工作区书籍复制到测试快照。使用仓库已有 pytest fixtures，并按功能补充以下合成数据。

| 数据 | 构造 | 应观察的结果 |
|---|---|---|
| TXT-A | 空行、空白行、00123、日文、英文、译文含数字、重复长句、人工译文和超长单行 | 选区原样传递、行身份不偏移、仅目标行触发预检、复检后原顺序 |
| EPUB-A | 两章，同名不同路径图片、同内容不同引用、无字图、一个不支持的输入 | 可定位章节，不误复用，损坏原图计失败。单语、双语、队列导出各自符合现有策略 |
| 系列 A | 第 1、2 卷与外传，卷 2 含本书覆盖。另有一本无权写入的离线卷 | 原规则可回溯，未扫描卷明确计数，冲突不自动改正文 |
| 系列 B | 和系列 A 同名角色、另一译名，另设无系列书 | 独立作用域，缓存与费用按正确身份隔离 |
| 假提供商 | 可按请求 ID 指定正常回包、无 usage、429、超时、迟到、重复终态、错误下载和取消 | 记录请求顺序、物理次数、逻辑批次、预算变化和最终状态 |
| 假时钟与故障开关 | 固定起始时间，可跨日、模拟崩溃、写入失败及同版本并发 | 重启可恢复，不依赖真实睡眠或网络偶然性 |

每个自动化用例至少断言两个层面。例如 UI 提示与实际调用数、数据库状态与导出映射、视图行序与文档内容。只断言函数返回 True 很容易掩盖阶段性失败。

### 6.2 现有定向测试与新增测试

按根目录 AGENTS.md，只运行与本次具体改动直接相关的集合。下列命令是不同任务可选的起点，不是连续执行的脚本。新增文件在创建后再运行。发现跨模块影响时按调用关系逐步扩大，不擅自运行全量测试。

```powershell
$python = ".\.venv\Scripts\python.exe"

# Q1/Q2 有效问题、筛选顺序、单独的 INFO 组
& $python -m pytest -q tests/test_main_window_filter_order.py tests/test_p2_4_large_lists.py::FilterCacheTests tests/test_target_language_glossary.py::test_info_only_quality_review_does_not_highlight_error_rows tests/test_preflight_quality_usage.py::test_quality_review_detects_deterministic_line_level_issues

# Q3 出现选区或写回变更时追加
& $python -m pytest -q tests/test_preflight_quality_usage.py::test_selected_preflight_and_worker_use_same_nonblank_rows tests/test_translation_single_flight.py tests/test_retranslation.py

# C1 预估与上下文预算
& $python -m pytest -q tests/test_preflight_quality_usage.py tests/test_long_context_ui.py::TestPreflightMatchesRuntime tests/test_translation_performance.py::test_token_budget_builds_smaller_batches

# C2/C3 按接入入口选用，以下仅覆盖现有缓存和分析逻辑
& $python -m pytest -q tests/test_persistent_smart_cache.py tests/test_candidate_ai_analysis.py

# I1/I2 结果归类、导出清单和兼容
& $python -m pytest -q tests/test_image_translation_workflow.py tests/test_image_fixes.py::TestEmptyResultFile tests/test_image_fixes.py::TestResultFileCompat tests/test_export_helpers.py::LoadImageTranslationResultTests

# S2/S3 有效规则、语言隔离、受影响行与后台提交
& $python -m pytest -q tests/test_glossary_runtime.py tests/test_target_language_glossary.py tests/test_glossary_impact.py tests/test_term_commit_worker.py
```

新增用例的建议归属如下。不要为让用例通过而放宽已有断言。

| 文件建议 | 核心断言 |
|---|---|
| `tests/test_quality_session.py`、`tests/test_quality_window.py` | Q01–Q08、乱序回调、跨章重复、导出隐私、键盘定位 |
| `tests/test_cost_preview.py`、`tests/test_usage_ledger.py`、`tests/test_spend_limit.py` | 单位、价格快照、重复事件、并发保留、恢复和多币种 |
| `tests/test_image_result_store.py`、`tests/test_image_resume.py`、`tests/test_image_review_window.py` | 两层缓存、故障注入、不可确认费用、版本采用、关闭窗口、导出读取 |
| `tests/test_series_store.py`、`tests/test_series_resolution.py`、`tests/test_series_impact.py` | 多窗口条件更新、语言决策表、成员变更、迁移、离线、回滚、跨入口一致 |
| `tests/test_book_feature_integration.py` | 仅在多个功能接通后做下面的组合场景，避免每次 UI 改动都跑所有组合 |

对实际修改的 Python 文件执行项目版本 Ruff 的 check、format --check 和对应源码 Pyright。示例将变量替换成当次变更文件。新增文件不要漏掉。只检查自己的改动，保留用户其他修改。

```powershell
$source = @("src/application/preflight.py")
$checks = $source + @("tests/test_preflight_quality_usage.py")
& .\.venv\Scripts\ruff.exe check $checks
& .\.venv\Scripts\ruff.exe format --check $checks
& .\.venv\Scripts\pyright.exe --pythonpath $python $source
git diff --check
git status --short
```

### 6.3 跨功能演练

1. 导入 EPUB-A 第 1 卷，完成本地质检。预期网络次数为零。按术语问题定位一条规则，加入系列 A。
2. 第 2 卷打开时核对继承，另给一个角色设置本书例外。切换目标语言后重新匹配，不把上一语言的规则带入任务。
3. 选中三条问题，其中两条属于同一行，另一条为人工行。预览只包含一行。记下请求 ID、估算范围和余额。
4. 启动后切换到另一书，让旧请求延迟返回。确认正文写回保护、预算结算与报告归属。重新打开第 2 卷验证持久状态。
5. 用假图像服务完成两张后取消。恢复时不重发已成功的生成。令下一张生成成功但下载失败，确认图像状态和账本都保留事实。
6. 在另一个窗口同时修改系列规则并触发队列翻译。核对旧结果中相关行进入待核，无关行照常完成，两个入口不会各发布一份系列版本。
7. 从主窗口和队列分别导出，重新打开产物核验文本行、章节、图片引用、封面和用户选择的版本。核对报告中“生成成功”和“导出替换成功”的差别。
8. 重启后核对预算、手工译文、规则来源、忽略记录和待恢复图片。关闭四项新功能后，原有打开、补译、保存和导出流程仍可用。

### 6.4 性能与失败验收

建议用同一机器、相同 Python 与合成数据记录改动前后的结果。下面是建议目标，尚非实测承诺。

- 小样本 100 行核对正确性，1 万和 5 万行检查质量扫描、重复索引与批次估算。记录首屏时间、总耗时、Tk 心跳最大延迟和峰值内存。分别记录冷启动和重复操作。不要用单次最佳值给出结论。
- 建议 Tk 更新按约 8 ms 一批分片，前台操作期间 50 ms 心跳的额外延迟 P95 目标低于 100 ms。若无法达到，先定位采集快照、计算或渲染哪一阶段阻塞，再决定是否加后台任务。
- 以 200 张合成图片验证预览内存不随浏览次数无限增长。重点看同时存活的原始字节、PNG、base64、缩略图与 Tk 对象数量。第二轮同配置应无重复生成；改变一张图只失效对应项。
- 20 卷、每卷千行的合成系列按卷分页，先展示已扫描进度。取消、切书和重开均不重复登记影响或发布新规则。读取失败不能抹掉原有快照。
- 断网、用户停止、磁盘占用、预算不足、旧版数据、版本冲突要有可操作提示。提示应写清已完成数量、剩余范围、是否可能已计费、恢复入口。不能只弹出异常栈。

### 6.5 每个阶段的完成定义

- [ ] 明确哪些功能已经接入真实入口，哪些仅为未启用的底层能力。没有放置无效菜单或占位按钮。
- [ ] 变更前可复现目标行为，完成后通过对应定向测试。模拟回包、真实控件验证和真实外部服务验证分别报告。
- [ ] 验证旧格式、首次启动、重开、连续点击、取消、切书、任务迟到、只读目录和失败回滚中与本阶段相关的路径。
- [ ] 价格、请求计数、恢复结果与用户提示能互相核对。未经用户授权不发生新付费动作。
- [ ] 对新增持久数据给出路径、版本、迁移、备份、恢复、清理与降级说明。保留旧版本样本和恢复测试。
- [ ] 导入原文和人工译文不因复检、统计、切换系列或重试图片而改变。没有修改用户真实配置或书库。
- [ ] 涉及新模块的打包路径按项目现有构建方式核对，尤其是动态导入、离线启动和单文件版用户目录。需要时仅做对应构建冒烟验证。
- [ ] 提交交接摘要，包括改动位置、实际运行命令与结果、性能数据的测量条件、未验证项、恢复方法，以及下一阶段可直接调用的接口。

**建议的首个交付**　Q1 只读质检中心。用现有检测器显示 8 类问题，保留原筛选、定位、键盘操作和无 API 环境支持。由于它不产生付费调用且不改书稿，可以独立交付，再按本指南的依赖关系接入后续能力。
