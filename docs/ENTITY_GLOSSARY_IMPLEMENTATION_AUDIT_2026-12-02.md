# 术语开发结果审核（2026-12-02）

审核基线：当前工作区，依据 `ENTITY_GLOSSARY_FULL_DEVELOPMENT_PLAN_2026-12-02.md`，并复核用户附上的上一轮问题清单。没有修改业务代码。当前大量功能文件尚未提交，因此结论对应工作区而非独立提交。

实现意图：形成“本地发现候选 → 人工确认 → 按批注入 → 本地复检 → 稀疏重译”的小说术语闭环。规则、存储、候选分析及主翻译集成已经存在，但不能据此认定文档所有验收条款已经兑现。

本次发现均经两个独立复核代理读取代码确认；对人工编辑覆盖、源行过期回写、重复绑定另执行了最小运行复现。复现调用实际领域模型和控制器写回方法，没有调用付费 API。

```mermaid
flowchart LR
    A[手动扫描候选] --> B[本地证据与可选 AI 建议]
    B --> C[人工确认本书规则]
    C --> D[批次快照与预算检查]
    D --> E[翻译并提交结果]
    E --> F[本地复检与稀疏重译]
    F --> D
    E -. 成功后自动积累尚未接入 .-> A
    classDef normal fill:#bbdefb,color:#0d47a1
    class A,B,C,D,E,F normal
```

```mermaid
flowchart LR
    A[重译请求已派发] --> B{期间编辑内容}
    B -->|编辑译文| C{运行模式}
    C -->|term_recheck| D[人工标记阻止写入]
    C -->|retranslate| E[清人工标记后覆盖]
    B -->|编辑原文| F[未核对源行版本]
    F --> G[旧原文译文写入当前行]
    classDef safe fill:#c8e6c9,color:#1a5e20
    classDef risk fill:#fff3e0,color:#e65100
    class D safe
    class E,F,G risk
```

| 编号 | 级别 / 问题 | 影响与修复建议 | 当前代码位置 |
| --- | --- | --- | --- |
| 1 | P1：全部重译覆盖运行期间的新人工译文 | `retranslate` 回写无条件清除人工标记，无法区分启动前授权覆盖的旧译文与启动后新编辑。派发时记录逐行编辑版本，回写发现变化则跳过并报告；保留对启动前已明确授权内容的重译能力。 | `src/ui/translation_controller.py:1092–1100` |
| 2 | P2：定向重译未拒绝原文已变化的结果 | `retranslate_indices` 保存请求字符串与索引，没有源行身份/版本核对。原文编辑只调用 `update_source`，不设置人工译文保护，也不使 run 失效。派发时冻结源行身份和版本，提交前核对；同时补齐 §10 的相关规则版本契约。 | `src/ui/translation_controller.py:539–544`、`1096–1100`；`src/ui/main_window.py:881–884` |
| 3 | P2：成功译文自动积累候选/证据未接入 | `append_occurrences` 只有测试调用；生产召回与对齐仍由手动扫描触发。把通过校验且成功提交的译文接入本地积累，或明确将默认流程改为手动扫描。 | `src/application/candidate_store.py:124–147`；`src/ui/glossary_window.py:692–716` |
| 4 | P2：核心术语频次优先未生效 | `GlossaryRuntime.snapshot()` 没有传 `source_frequency`，超过 100 条时默认按 NFC 原文排序选核心。批内命中仍会追加，所以不是命中规则丢失。接入本书频次并建立对应缓存失效条件。 | `src/application/glossary_runtime.py:264–269` |
| 5 | P2：缺少停用术语注入的功能开关 | AI 分析开关不控制注入；编辑器和队列按路径构建运行时。增加持久化配置并覆盖普通、长文及队列路径，关闭后保留人工词表。 | `src/ui/translation_controller.py:743–754`；`src/core/queue_scheduler.py:1639–1658` |
| 6 | P2：同一实体内重复绑定可加载 | 唯一性检查只拒绝不同实体之间的重复 key。同实体中两个不同译名会被加载，提示词合并为一条，复检却检查两条，采用提示词译名的行仍可判违规。统一拒绝同一源别名/语言的冲突。常规 UI upsert 会去重，本问题主要由手改或其他写入入口产生的数据触发。 | `src/domain/book_glossary.py:246–258` |
| 7 | P3：候选页缺少类型列 | `category_hint` 存在，但候选 Treeview 没有类型列，未满足 §11。展示每条候选的当前类型建议。 | `src/ui/glossary_window.py:388–403` |
| 8 | P3：费用无常规设置入口，估算无区间 | UI 没有单价输入，已有显示分支只给点估算。增加可选输入/输出单价设置与估算区间及误差说明；未配置时继续只报 token。手动编辑配置可以到达费用分支，不能声称费用功能绝对不可达。 | `src/ui/glossary_window.py:574–581` |
| 9 | P3：usage 缺失时无估算回退 | 完成标签仅在 `result.usage` 非空时显示用量；发送前的估算没有保留到完成状态。保存运行估算，并明确标记估算与服务实测的区别。 | `src/ui/glossary_window.py:613–620` |
| 10 | P3：AI 建议没有证据 ID | 请求只有 snippets，系统 schema 和 `AnalysisSuggestion` 均无证据引用字段。定义本地证据 ID，在请求、严格响应校验和持久化中贯通；不要把任意返回 ID 当成有效证据。 | `src/application/candidate_ai_analysis.py:60–67`、`102–122` |
| 11 | P3：影响分析未追踪曾使用规则的批次 | 当前依赖当前源文本命中和当前译文，没有 §10 所述旧/新别名及历史批次执行依赖。删除或更名规则后，不能从当前规则集合恢复这类影响。补历史执行依赖与旧/新规则比较，或同步收窄 §10 与验收口径。 | `src/application/glossary_impact.py:49–110` |

编号 6 从附文的 P3 调整为 P2：虽然入口低频，但它破坏规则唯一性，并让提示词与复检给出相互矛盾的要求。其余 UI 展示及可追溯范围缺口维持 P3。

对上一轮报告的必要校正：

- 其 P1 的“术语复检 → 新人工编辑 → 被清标覆盖”复现不成立。`retranslate_indices` 默认运行模式是 `term_recheck`，而清标分支仅对 `retranslate` 执行。真实 P1 出现在“全部重新翻译”；定向重译的独立问题是源行修改后仍接受旧源结果。
- session 并非完全无保护。`invalidate_session` 和当前 run ID 过滤已经存在；缺口是同一有效会话中行内容/版本发生变化后的校验。
- 单价并非绝对无法配置。`ConfigManager` 会加载、合并和保留额外配置键，可手工配置单价；缺的是常规设置入口与区间。
- 上一轮开头写“4 项 P3”，但对应表格实际有 7 行。本次将未提交基线列为过程风险，不混入功能缺陷计数。

运行复现记录（无 API）：

```text
mode=retranslate; dispatch 后人工改 target
  accepted={0: 'machine result'}; manually_edited=False
mode=term_recheck; dispatch 后人工改 target
  accepted={}; 人工 target 与标记保留
mode=term_recheck; 请求原文 Alice，dispatch 后原文改 Bob
  accepted={0: 'Alice arrived'}; 当前 source='Bob left.'
同实体同 source/language 两个 confirmed target
  加载规则数=2；提示词有效规则数=1；采用提示词结果仍被复检列为违规
```

结论：1 项 P1、5 项 P2、5 项 P3。主体闭环已经实现，但当前不能按“迭代 1–4 所有文档承诺均满足”验收。

| 检查 | 本次实际执行结果 |
| --- | --- |
| `python -m pytest -q` | **2124 passed, 2 failed，338.19 秒**。两个失败均为 `test_p2_4_large_lists.py::GlossaryIndexTests` 的 `tk.Tk()` 初始化读取 Tcl 脚本失败，未进入业务断言。具体缺失读取为 `scrlbar.tcl` 和 `ttk/clamTheme.tcl`。 |
| 针对失败文件及关键术语回归复测 | `python -m pytest -q tests/test_p2_4_large_lists.py tests/test_entity_glossary_review_fixes.py tests/test_candidate_scan_integration.py tests/test_candidate_language_integration.py tests/test_glossary_bugfixes.py tests/test_terminology_metadata_regressions.py`：**106 passed，12.30 秒**。不能将这次复测改写为全仓 2126 全通过。 |
| `python -m pyright` | **0 errors / 0 warnings / 0 informations** |
| `python -m ruff check src tests tools` | **All checks passed** |
| `git diff --check` | 通过，仅既有文件换行符提示 |
| 关键文件收集数量 | review_fixes 24、scan_integration 12、language_integration 6、bugfixes 31、metadata 14，合计 87，与文档对应数量一致。 |
| 俄语完整质检性能 | `python -m tools.benchmark_glossary_quality --rules 1000 --chars 300000 --lines 1000 --repeats 20 --language ru --max-review-p95-seconds 5`：median **0.4860 秒**，p95 **0.5723 秒**，通过 5 秒门槛。 |
| 300 规则对照 | `python -m tools.benchmark_glossary_quality --rules 300 --chars 41000 --lines 400 --repeats 1 --compare-unprepared`：完整质检 **0.1057 秒**，dense 预处理 **2.1384 秒**，dense 未预处理 **8.4044 秒**。单次值不作为生产 p95。 |

§17 六项修复的对应测试已包含在上述 106 项复测中并通过；没有将测试数量或单次耗时当作产品效果证据。性能基准为合成数据，与全仓回归在同机运行，不能解释为真实书籍的独占性能保证。

未执行真实书籍 A/B、付费 API、人工标注或实际计费评估，§1 的 50% / 40% 与零覆盖发布门槛不能由单元测试替代。工作区新模块未提交是交付与回滚风险，不另计为运行缺陷。

## 修复跟进（2026-12-02）

用户授权后已针对 11 项发现实施修复，具体行为及范围见开发计划 §20。独立二次复核发现的候选旧快照覆盖后台数据、本地证据建议不刷新、同行其他术语屏蔽已删除别名、run 初始规则误拒后续新批次，均已补充修复和回归。以上审计正文为修复前快照，不应作为当前仍未修复清单。真实书籍 A/B 与付费调用仍未执行。


本轮验证记录：

- 全仓 `python -m pytest -q`：**2164 passed**，531.17 秒。
- 最终相关链路回归：**304 passed**，44.34 秒。
- 全仓启动后追加了 1 项跨语言 UI 保存回归，并调整对应语言守卫和闭包类型收窄；最后单独执行语言/UI相关回归 **80 passed**，6.29 秒，包含新增回归。不将其叠加宣称为全仓 2165 项通过。
- 最终 Pyright：**0 errors / 0 warnings / 0 informations**；全仓 Ruff lint、涉及 21 个 Python 文件的格式检查和 `git diff --check` 通过。
- 两位独立复核者已复查各自发现的具体缺口，未发现本轮修复范围内新的明确阻断问题。
