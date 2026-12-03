# 术语开发复审（2026-12-03）

审核依据：`ENTITY_GLOSSARY_FULL_DEVELOPMENT_PLAN_2026-12-02.md`，包含最新 §22。审核对象为当前工作区中的实现及测试，不把既有未提交改动全部归为本轮新增；§21 的旧快照不包含 §22，不能替代工作区基线。

修复跟进：用户授权后已修复下述 4 项，并加入缓存容量限制与新的最终审查引用，详见开发计划 §23。**下方问题描述、代码位置和初次验证为修复前审核记录，不是当前未修复清单。**

结论：主体闭环和 §20–22 的主要修复已接入，但仍有 **4 项 P2**，不建议按全部验收条款通过。未发现可确认的新 P0/P1。本次没有修改业务代码；下列问题均由两位可用的独立复核者逐项确认，并由主审执行最小运行复现。复现使用临时目录、真实领域/存储/UI 方法及模拟控件，不调用模型 API。

实现意图：本地发现候选，结合已成功提交的分语言译文生成建议，人工确认本书规则，按批注入提示词，再做本地复检和稀疏重译。人工决定与可重建证据分开保存，跨批、跨运行的版本与语言来源均有显式保护。

```mermaid
flowchart LR
    A[成功提交译文] --> B[保存分语言证据增量]
    B --> C[更新本地候选统计]
    C --> D[人工确认规则]
    D --> E[批次快照与预算检查]
    E --> A
    D --> F[规则变化后本地复检]
    F --> G[选择受影响行重译]
    G --> E
    classDef normal fill:#bbdefb,color:#0d47a1
    class A,B,C,D,E,F,G normal
```

| 编号 | 问题与触发条件 | 实际影响及建议 | 代码位置 |
| --- | --- | --- | --- |
| 1 | **P2：候选确认先发布正式规则，后校验候选版本。** 磁盘候选已换原文指纹，而窗口仍持有旧候选时确认。 | `book_store.save(updated)` 已经发布正式规则，之后 `update_latest` 才拒绝旧指纹，界面报保存失败但规则实际生效。应在正式发布前锁内校验候选代际，并处理两份文件提交失败的半完成状态，不能只增加一个锁外预检查。 | [glossary_window.py:1041](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/glossary_window.py:1041)，后置校验在 1057 行；校验实现为 `candidate_store.py:169–173`。 |
| 2 | **P2：扫描结果保存失败仍显示成功。** 候选备份或保存、出现位置保存抛异常。 | 异常仅记日志，随后仍发布新内存候选并显示“扫描完成”；损坏文件备份失败时还显示“已另存恢复备份”。候选未发布时应保留旧工作副本并显示失败；候选成功、位置索引失败时应明确报告部分成功。 | [glossary_window.py:847](C:/Users/Administrator/Desktop/AI-translater-1.6/src/ui/glossary_window.py:847)，847–852 行。 |
| 3 | **P2：上一有效词表备份失败后继续替换主文件。** 当前人工词表有效，但复制 `.previous` 失败。 | 只写 warning 后仍原子发布新版。原子发布保证新文件完整，无法保证上一有效版本保留；备份可能缺失、停留更早版本，或被复制操作部分截断。不满足 §4 的上一有效版本约定。应原子生成备份，失败时阻止本次发布。此项是恢复能力丢失，不等同于当次一定丢失当前新版人工规则。 | [book_glossary_store.py:142](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/book_glossary_store.py:142)，142–148 行。 |
| 4 | **P2：历史批次规则把无关行判为需重译。** 修改曾作为核心表注入的规则，其历史批次包含未命中该术语的普通行。 | `rules_json` 包含未命中核心规则，成功提交时每行都登记整批规则；`index in historical and not hits` 又直接把无术语行加入不合规集合。改一个名字会扩大到无关批次行，核心规则可影响大量历史行。应保留批次追溯信息，将它与实际术语违规和重译资格分开；使用行内新旧别名或明确旧译法证据决定需重译行。 | [glossary_impact.py:140](C:/Users/Administrator/Desktop/AI-translater-1.6/src/application/glossary_impact.py:140)，140–144 行。 |

第 4 项的完整链路：`translator.py:212–213` 记录整批注入规则（包含核心规则）；`glossary_activity.py:397–403` 为每个成功提交行保存该 payload；`glossary_impact.py:140–144` 将仅有历史关系的行列入不合规；`main_window.py:2067–2085` 将其展示为不符合当前规则并用于派发重译。§10 允许追溯历史批次，但不能据此证明批内每行存在术语违规；§14 仍要求改一个名字只处理受影响行。

```mermaid
flowchart LR
    A[核心规则注入整个批次] --> B[每行记录同一规则列表]
    B --> C[核心规则译名发生变化]
    C --> D[天气行也有历史关系]
    D --> E[没有术语命中仍判不合规]
    E --> F[进入稀疏重译集合]
    classDef risk fill:#fff3e0,color:#e65100
    class D,E,F risk
```

最小运行复现结果：

```text
1. 旧窗口 source_fingerprint=old；磁盘候选 source_fingerprint=new
   confirm_selected_candidates()
   正式规则已发布数=1；磁盘候选仍为new；随后报候选保存失败

2. 损坏候选文件；模拟 shutil.copyfile 抛 OSError("backup denied")
   _on_candidate_scan_done(...)
   新内存候选已发布=True；新列表已渲染=True；恢复备份存在=False
   界面文字仍为“扫描完成：1 条候选。原候选文件损坏，已另存恢复备份。”

3. 有效人工词表 revision=1；模拟上一版本备份抛 OSError
   save(revision=2)
   主文件revision=2；previous文件不存在

4. 原文=['Alice arrived.', 'The weather is fine.']
   Alice从OldAlice改为NewAlice；第一行译文已使用NewAlice
   两行历史消费记录均包含OldAlice规则
   affected_indices=(0, 1)
   historical_indices=(0, 1)
   nonconforming_indices=(1,)
   select_retranslation_indices(report)=(1,)
   即：已合规的人名行不需重译，无人名的天气行反而需重译
```

对文档主要交付项的核查：

| 范围 | 本轮结论 |
| --- | --- |
| §3 匹配、语言继承、忽略 ID、ruby 兼容与章节元数据 | 对应实现与回归存在；本轮未将字面匹配视为完整语言学消歧。 |
| §4–5 人工词表、候选分离、唯一绑定 | 已实现；上一有效备份和候选确认发布顺序仍有问题 1、3。 |
| §6–7 候选召回、本地证据、可选 AI 分析 | 本地积累已接入实际成功提交路径，AI 为独立显式入口；扫描保存失败传播仍有问题 2。 |
| §8–9 批次快照、注入开关、请求预算及缓存依赖 | 已有集成与回归，未用旧的“成功积累尚未接入”报告否定当前实现。 |
| §10/§14 定向复检与人工编辑保护 | 行身份/编辑版本/会话和规则保护已接入；重译范围仍有问题 4。 |
| §20–21 并发合并、取消、分语言建议、增量日志恢复 | 相应修复和故障边界测试存在，相关测试通过。 |
| §22 I/O 优化 | 进程级 8 本书有界缓存、文件状态失效、候选单次读取和冷热启动增量路径存在；9 项专用回归包含于本轮 111 项测试中。 |
| §1 真实书籍效果及费用门槛 | 仍待验证。本轮未执行真实书籍 A/B、付费 API、人工标注或计费评估，不能宣布违规下降 50% / token 增幅不超过 40% 已达标。 |

本轮验证记录：

| 检查 | 结果 |
| --- | --- |
| 最新持久化、候选、影响分析等 8 个相关测试文件 | **111 passed，5.12 秒**；包含 §22 专用测试。 |
| 全仓 `python -m pytest -q` | **2199 passed, 1 failed，354.91 秒**。唯一失败为 `tests/test_settings_form_validation.py::SettingsWindowValidationTests::test_save_settings_persists_keys`，在 `setUp` 的 `tk.Tk()` 初始化读取 `ttk/sizegrip.tcl` 失败，尚未进入业务断言。 |
| 失败文件独立复测 `python -m pytest -q tests/test_settings_form_validation.py` | **39 passed，6.46 秒**。不与全仓数字相加，不将独立复测写成全仓全通过。 |
| `python -m pyright` | **0 errors / 0 warnings / 0 informations**。 |
| `python -m ruff check src tests tools` | **All checks passed**。本轮使用当前 Python 环境的 Ruff **0.16.5** 进行 lint；未运行格式改写，不将其作为项目约定 Ruff 0.6.9 的格式验收。 |
| `git diff --check` | 通过；仅既有文件 LF/CRLF 提示。 |
| 俄语完整质检，1000 规则、原/译各 30 万字符、1000 行、20 次 | median **0.5648 秒**，p95 **0.6233 秒**，通过 ≤5 秒门槛。 |
| 芬兰语同规模完整质检，20 次 | median **0.5198 秒**，p95 **0.5518 秒**，通过 ≤5 秒门槛。 |

基准环境：Windows 10 build 19045，Intel64 Family 6 Model 85 Stepping 4，8 个逻辑 CPU，Python 3.14.5。p95 使用最近秩法。两种语言基准及全仓测试同机并行，合成数据的结果不是真实书籍或独占环境吞吐承诺。

上文为修复前审核记录；4 项缺陷现已修复，具体修复、内存实测、最终回归和快照信息以开发计划 §23 为准。既有 2026-12-02 审核报告保留为历史记录，不能把其中已由 §20–23 修复的条目再次计入当前未修复数量。
