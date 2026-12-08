# 术语一致性代码审核（2026-12-07）

结论：按总体方案与三个阶段说明审核当前工作区实现，确认 3 个问题：P1 一项、P2 两项。全量自动检查和本轮三次独立生产基准通过，但不能据此认定三个阶段已完成发布验收。正式入口 `main.py:36` 仍为 `STORAGE_PREVIEW`，应在问题修复及缺失验收完成前继续保持。

本轮仅新增审核材料，没有修改业务源码。工作区已有的大量未提交实现、测试和文档均作为当前审核对象，不以 HEAD 旧版本代替。实现意图是以稳定书籍身份、SQLite 消费证据及快照、保存/恢复协议支撑翻译约束与人工学习，同时通过发行能力值控制阶段开放。

**问题清单**

两位复核者分别独立核验全部三项，三项均为 2/2 确认；下表采用当前工作区行号，位置范围分别为 787–790、1947–1951、1396–1409。

| 编号 | 问题与影响 | 修复建议 | 代码位置 |
| --- | --- | --- | --- |
| 1 / P1 | 恢复旧备份重置已经用过的自动补修额度。同一书籍、行和修订在恢复后可再次自动预留，绕过失败项单独确认费用的要求。 | 在恢复发布前合并同书已存在的费用尝试凭证；冲突或无法核验时保守暂停自动派发。恢复过程及其失败回滚必须保持费用记录。 | [book_format_migration.py:787](../src/application/book_format_migration.py#L787) |
| 2 / P2 | 已被替代的批次永久固定规则快照。GC 将所有 `translation_batches` 当根，生产没有清理失效批次的路径；旧行消费被覆盖后，历史仍不断积累，增加存储和全历史处理成本并最终触及容量降级。 | 按真实消费、进行中任务、历史、准备记录及备份引用，有界清理失效批次，再清理无引用快照；保留 base 闭包及费用凭证。 | [book_runtime_store.py:1947](../src/infrastructure/book_runtime_store.py#L1947) |
| 3 / P2 | 人工学习新建本书语言覆盖时丢失继承规则的匹配模式。只传入变体而未传 `match_mode`，使原 `WORD` 等模式回落为 `AUTO`，改变后续合规判定。 | 从实际有效旧规则取得匹配配置，创建覆盖时显式传递 `match_mode`，并保留批准变体；覆盖全局和父语言来源的回归。 | [main_window.py:1396](../src/ui/main_window.py#L1396) |

**证据与契约**

1. 总体 §4.3、§8.3（尤其第 565–566 行）要求保留原尝试及费用记录，同一修订最多一次自动补修，失败后须显式重试。`restore_backup()` 第 657 行虽创建当前状态恢复快照，后续只合并发布凭证；`_publish_backup()` 直接以备份 SQLite 替换活动库，`available_term_attempts()` 不读取恢复快照中的尝试。复现：先建旧备份，再预留固定槽和尝试键；恢复前 `available=[false]`，恢复后 `available=[true]`，同键再次 `reserve=true`。这是额度保护被重置的实证，未实际调用付费 API。

2. 总体 §4.3.2、§4.4、§9.4 要求按真实引用与 base 闭包执行有界回收。复现使用两个互不依赖的 full 快照，先后覆盖同一行的消费；旧批次行引用为 0，新批次为 1，无额外历史/备份/准备根。10 轮 GC 移除 0，仍有 1 行、1 消费、2 批次、2 快照。`src` 中没有 `DELETE FROM translation_batches` 路径。正式基准保留全部活跃批次时 GC=0 本身不是错误，本问题由覆盖消费后的独立样本证明。

3. 总体 §4.2 第 144 行要求只有全局/父语言规则时“复制必要匹配配置”，§6.2 约束人工学习。`merge_term_change()` 支持 `match_mode`，调用处遗漏；新规则在 `book_state_mutation.py:177` 默认 `AUTO`。复现以全局中文 `Alice→旧 / WORD` 为有效输入，在人工将“旧”改为“新”后得到本书 `Alice→新 / AUTO`。对“小新”检查“新”，按应继承的 `WORD` 为 `missing`，实际学习后的 `AUTO` 为 `exact`。已有同语言本书绑定会保留自身模式，问题集中在新建语言覆盖。

复现脚本调用真实应用函数和临时磁盘存储；第三项以轻量窗口替身调用真实人工学习处理函数，没有启动 Tk，也没有执行在线 API。

```mermaid
flowchart LR
    A[旧备份] --> B[直接替换活动数据库]
    C[备份后已经使用的费用凭证] --> D[仅留在恢复快照]
    B --> E[活动库查不到已用额度]
    D --> E
    E --> F[同一修订再次可自动预留]
    style B fill:#fff3e0,color:#7a3200
    style E fill:#ffebee,color:#8b0000
    style F fill:#ffebee,color:#8b0000
```

```mermaid
flowchart LR
    A[源文本及语言] --> B[有效全局与本书规则]
    B --> C[请求约束与翻译]
    C --> D[同代正文 元数据 消费保存]
    D --> E[SQLite 批次与规则快照]
    E --> F[历史检查与补修计划]
    G[人工编辑] --> H[学习本书规则及待办]
    H --> B
    F --> D
    style E fill:#bbdefb,color:#0d47a1
    style H fill:#fff3e0,color:#7a3200
```

**自动检查**

| 检查 | 本轮结果 |
| --- | --- |
| 完整 pytest | 2873 passed，401.00 秒 |
| Pyright | 143 files，0 errors，0 warnings |
| Ruff check `src main.py` | 通过 |
| Ruff format --check `src main.py` | 155 files already formatted |
| 三问题合并复现脚本 | 退出码 0，三项断言及观测输出均符合上述结果 |

这些通过结果说明已有回归未失败，不能覆盖三个新发现的反例。

**生产存储及完整历史基准**

命令连续独立运行三次，每次单独 Python 进程，使用本仓库 `term_runtime_production_benchmark_2026_12_03.py`：

```powershell
.venv/Scripts/python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```

| 指标 | 第一次 | 第二次 | 第三次 | 汇总 |
| --- | ---: | ---: | ---: | --- |
| 十万行初建 / 秒 | 55.141 | 54.028 | 54.160 | 中位 54.160，≤60 |
| 完整历史检查 / 秒 | 16.419 | 15.494 | 15.706 | 中位 15.706，≤30 |
| 百行增量保存 p95 / 毫秒 | 58.994 | 51.345 | 63.863 | 最差 63.863，≤200 |
| OS 进程峰值 / MiB | 124.988 | 125.512 | 125.137 | 最高 125.512，≤128 |

三次均完整核验 10,000 节点和 100,000 行，313 full / 9687 delta，深度 31，规则值编码 10,999 次，`history_complete=true`、`performance_budget_pass=true`。每次主库 74.455 MiB、物理 WAL 58.996 MiB、活动 WAL 12.488 MiB；主库与物理 WAL 合计 133.451 MiB，按正式基准口径分别报告，不将简化原型的体积直接套在生产字段上。

本轮另有一次与全量测试并行的测量，初建为 63.062 秒；该次资源竞争样本没有纳入上述独立三次统计。

本轮是 200 行合并建库及脚本定义的百行增量测量，没有启用 `--write-body-each-commit`，也没有新测 10 行真实 autosave 频率、100 规则档或全部规则变化极端。初建保存的 checkpoint 长尾及实际 Tk 主线程延迟不能由本表 p95 推断。

**范围与验收边界**

以总体方案 §4/§5/§6/§7/§8/§9 为唯一行为契约，交叉核对阶段一身份/格式/SQLite/迁移/占用/恢复、阶段二约束/消费/补修/语言标注、阶段三学习/AI 编辑/候选 schema 2/撤销恢复。阅读存储基准及两个原型脚本，生产测量使用真实服务脚本；没有把原型实测替代正式保存链。

本轮重点追踪书籍登记、保存协调器与状态 mutation、格式备份恢复、自动保存、SQLite 批次/快照/费用表、术语检查与历史计划、人工学习、候选确认、语言标注、组撤销及主窗口/翻译控制器接线。审核不构成对所有组合状态的穷尽证明。

总体方案当前状态说明要求的 35 组真实 GUI 场景、在线 API 与计费验证、实际 Tk autosave 压力材料仍须独立验收。本轮没有生成这些材料；修复三个问题并补齐相应反例回归后，仍应依据阶段门禁逐项验收，再决定提升发行能力值。

**可复查材料**

- [三项问题复现脚本](verification/term_review_2026_12_07/reproduce_findings.py)
- [复现输出](verification/term_review_2026_12_07/reproduce_output.jsonl)
- [pytest 日志](verification/term_review_2026_12_07/pytest.txt)
- [Pyright 日志](verification/term_review_2026_12_07/pyright.json)
- [Ruff 结果](verification/term_review_2026_12_07/lint.txt)
- [独立复核汇总](verification/term_review_2026_12_07/validator_consensus.json)
- [独立三次基准原始日志](verification/term_review_2026_12_07/benchmark_isolated.jsonl)
- [基准汇总](verification/term_review_2026_12_07/benchmark_summary.json)

复现命令：`.venv/Scripts/python.exe docs/verification/term_review_2026_12_07/reproduce_findings.py`。复现会在系统临时目录创建测试书籍并清理，不操作用户真实书籍数据。
