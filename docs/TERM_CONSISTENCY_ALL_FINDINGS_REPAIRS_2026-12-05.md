# 新附件与契约复审全部问题修复（2026-12-05）

范围：新附件实际列出 1 项 P1、12 项 P2、6 项 P3，共 **19 项**（附件标题写了5项P3）；另有契约复审文档的 **6 项**，合计 **25 项**。本记录分别保留编号，不遗漏附件末尾的发行能力勾选回调问题。总体方案仍是唯一行为契约。

保留已有未提交改动；没有提交或发布代码。本次修复新增行为回归 `tests/test_term_contract_repairs.py`，保存可复现的本地证据；不调用在线模型 API。

## 新附件19项

| 编号 | 原问题 | 实现与验证方向 |
| --- | --- | --- |
| A1 / P1 | AI及本地建议只写顶层，批次刷新清空付费AI结果 | AI、本地写入分别进入 language_states 的独立 SuggestionState；AI类别、置信度、实体、读音、证据一起持久化。本地刷新只刷新本地通道，不动AI、任何来源的草稿及采用凭证。按语言投影旧显示字段；早期schema2有语言戳的机器投影在读取时迁入通道。 |
| A2 / P2 | 人工学习清空全部批准变体 | 保留其他批准变体，仅移除被替换的旧译法和新主译法重复值；本书及继承规则均沿用匹配语义。 |
| A3 / P2 | 学习提交没有预期旧值CAS | 捕获书籍revision，提交前比较冻结的有效规则；同一次多术语学习在一次mutation中发布，冲突保留人工正文，不覆盖并发规则。 |
| A4 / P2 | 普通撤销接管后组撤销仍冲突，redo残留 | 保存 cell_metadata_revision，与实际普通撤销后的单调版本核对；组撤销识别接管并产生吸收edit_id凭证，仍等保存成功才清关联两栈项。 |
| A5 / P2 | prepared根组重开无法恢复 | 重开按真实SQLite行摘要、语言、编辑/元数据版本及正式规则回执核验prepared组；全部证明保存成功才补committed，缺少证据继续保留准备状态。 |
| A6 / P2 | 消失的pending候选丢草稿及intent | 保留各语言人工状态、稳定ID和凭证；标记needs_reassociation，在UI显示“原文已变化，待重新关联”，未关联前不采用。重新召回后按稳定ID关联出现位置。 |
| A7 / P2 | refresh_local删除legacy_unknown草稿 | legacy_unknown与user草稿一样受保护，包括主动清空字符串；刷新不得清除或猜其语言。 |
| A8 / P2 | 没有独立保存候选草稿入口 | 候选操作区新增“保存草稿”；按candidate/语言/草稿revision CAS保存，空草稿有效，不写正式规则、不派发补修。 |
| A9 / P2 | 历史节点内没有取消/预算检查 | 同一共享节点内每256行检查取消及预算；持久化准确的节点内已核验行与续查位置，先提交证据再发布游标凭证，续查不把未核行当完成。 |
| A10 / P2 | 读取缓存缺少8MiB字节上限 | 同时限制8条和8MiB，计入保留的Python规则对象、变体、字符串；超限按LRU淘汰，单个超大重建结果也不常驻。 |
| A11 / P2 | 人工提议被review预算挤掉，应用后计数归零 | review与人工提议各自有界取详情，完整manual_pending_indices保留；一次只应用可定位的一页，剩余待办仍计数并报告部分完成，下一次补修处理下一页。无定位建议不伪装成可应用片段。 |
| A12 / P2 | 运行快照没有book_id/人工权限 | 控制器启动时冻结book_id和人工片段许可，经引擎传入不可变TranslationRunContext。最终写回仍复核当前权限和会话，不因快照存在而跳过撤权。 |
| A13 / P2 | 无提交结束删除open_run | incomplete时保留运行根，同时保存requires_full_check及原因；仅已核验保存、最终复检完成的运行才清理。 |
| A14 / P3 | 缺payload当作显式空注入 | 缺字段保留空字符串，编码失败标消费未知；只有显式合法[]才能产生空规则快照，BookActivity不再补造[]。 |
| A15 / P3 | 旧JSON消费写者留在生产服务 | 移至独立legacy_glossary_usage兼容模块，生产BookActivity只向SQLite消费缓冲提交，不保留JSON消费写旁路。 |
| A16 / P3 | 容量常量没有执行检查 | mutation和最终书籍存储发布前检查512KiB小清单（待办/采用回执另按4MiB预算）；派发相关规则、消费负载及数据库写入检查单行256别名上限。 |
| A17 / P3 | 登记未校验运行库UUID | 读取实际运行库UUID并与清单比较，失配在登记及成功发布前拒绝，不借另一数据库恢复语言。已有损坏恢复入口仍保留。 |
| A18 / P3 | is_cancelling属性不存在 | 控制器提供真实只读取消状态，绑定当前终止/迟到提交守卫；主窗口原有取消窗口判定可实际生效。 |
| A19 / P3 | 模式勾选回调可绕过发行能力 | 动作内部先检查发行能力，off直接回调也不保存enabled、不预选或安排工作。 |

## 契约复审6项

| 编号 | 原问题 | 实现与验证方向 |
| --- | --- | --- |
| B1 / P1 | Windows副本分叉数据库连接占用 | 在线备份源/目标连接均通过closing显式关闭，随后才移除副本旧库；完整复制真实临时EPUB目录可分叉，不依赖GC释放句柄。 |
| B2 / P1 | 新书仍可执行原书撤销组 | 分叉把旧sync_history移入独立格式备份目录，新活动历史为空；新写组绑定book_id，执行时再检查书籍身份。 |
| B3 / P2 | 十万行标注超过50MiB且阻塞Tk | 元数据历史按最多512行、SHA-256校验的压缩不可变块引用，JSON仅小清单，50MiB限额仍执行。Tk冻结/写回每片128行，摘要/准备/效果日志在worker；标注、逆操作均可停止，历史只记录实际写入子集。大批量使用惰性冻结行，避免复制第二份十万行文档；分块编码避免同时展开十万字典。 |
| B4 / P2 | 新标注没有清旧redo | 新metadata_annotation使旧metadata_undo分支失效；普通单元格栈独立保留。 |
| B5 / P2 | 关闭模式采用丢失pending/旧译法 | 统一采用用例总是同事务保存同步意图和旧译法，模式只决定是否运行；不把关闭当作不登记。 |
| B6 / P2 | 正式绑定缺候选和操作来源 | 自定义UI实体变换后统一补写candidate_id、实际operation_id、candidate_adoption来源，并保存弃用译法/其他批准变体；采用入口同时执行书籍revision CAS。 |

```mermaid
flowchart LR
    A[AI分析] --> B[指定语言AI通道及归属证据]
    C[批次本地证据] --> D[仅刷新指定语言本地通道]
    B --> E[按语言投影与人工草稿优先]
    D --> E
    F[保存草稿] --> E
    E --> G[用户采用与候选intent]
    G --> H[CAS发布正式绑定与pending及权威回执]
    H --> I[候选回执完成]
    style B fill:#bbdefb,color:#0d47a1
    style D fill:#bbdefb,color:#0d47a1
    style H fill:#c8e6c9,color:#1a5e20
```

```mermaid
flowchart LR
    A[显式选择语言及范围] --> B[Tk每片冻结128行]
    B --> C[worker计算摘要并准备校验分块]
    C --> D[发布准备清单]
    D --> E[Tk每片条件写回128行]
    E --> F{停止或仍有剩余}
    F -->|继续| E
    F -->|停止或结束| G[worker记录实际效果子集]
    G --> H[同代保存正文与语言元数据]
    H --> I[完成凭证后可条件撤销及重做]
    style B fill:#bbdefb,color:#0d47a1
    style C fill:#bbdefb,color:#0d47a1
    style H fill:#c8e6c9,color:#1a5e20
```

## 验证记录

静态检查通过：Ruff check / format（296个Python文件），Pyright 0 errors / 0 warnings。最终全量回归：`2700 passed in 280.09s (0:04:40)`；中间结果保留原始日志，不能替代最终结果。

六进程正式后端复测通过（100/1000规则各3个顺序独立进程，100000行、10000次10行派发、200行存储事务）：

| 规则数 | 初建中位/s（≤60） | 完整历史中位/s（≤10/30） | 增量最差p95/ms（≤200） | OS峰值/MiB（≤128） |
| --- | --- | --- | --- | --- |
| 100 | 36.645 | 8.211 | 40.375 | 115.449 |
| 1000 | 44.690 | 14.471 | 40.917 | 120.469 |

六次全部核验10000个历史节点，313 full / 9687 delta / depth31，history_complete=true。原始数据为 `docs/benchmarks/term_contract_repairs_gate_2026_12_05.jsonl`。主库、物理及活动WAL分别报告，不降低FULL或省略费用/保护证据。

原生Tk探针 `docs/benchmarks/term_contract_gui_probe_2026_12_05.py`：十万行全部标注，真实历史凭证覆盖100000行。最终测量约9.335秒，最慢标注回调8.395ms、所有回调最大18.101ms（心跳回调）；停止测量实际写入512行，约97.938ms结束，日志同为512行。回调测量包含GIL/调度等待；不以平均值隐藏最大值。探针记录autosave调度请求，但没有把模拟调度称作正文/SQLite已保存；真实同代保存另由集成测试验证。

完整35组用户GUI场景录制、在线API、实际autosave节奏的端到端十万行压力仍是独立验收材料，本次不声称已完成。没有放宽FULL持久化、费用凭证或历史完整性要求，也没有用原型代替生产预算。


原始验证日志归档于 `docs/verification/term_contract_repairs_2026_12_05/`。其中 `verified_full` 是最终全量结果，`full`、`final_full` 为中间版本，GUI未带final后缀的记录含优化前测量，不混入最终数字。

可复现命令：

```powershell
.venv/Scripts/python.exe -m pytest -q --tb=short
.venv/Scripts/python.exe -m ruff check src tests docs/benchmarks
.venv/Scripts/python.exe -m ruff format --check src tests docs/benchmarks
.venv/Scripts/python.exe -m pyright
.venv/Scripts/python.exe docs/benchmarks/term_runtime_gate_suite_2026_12_05.py --output docs/benchmarks/term_contract_repairs_gate_2026_12_05.jsonl
.venv/Scripts/python.exe docs/benchmarks/term_contract_gui_probe_2026_12_05.py
.venv/Scripts/python.exe docs/benchmarks/term_contract_gui_probe_2026_12_05.py --cancel-after 256
```
