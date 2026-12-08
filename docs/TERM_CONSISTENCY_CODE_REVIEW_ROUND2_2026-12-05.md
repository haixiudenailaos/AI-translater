# 术语一致性代码审核第二轮（2026-12-05）

后续状态：四项问题已按用户指示修复。以下保留修复前审核结论及证据；修复后的回归和实现说明见 [第二轮修复记录](TERM_CONSISTENCY_ROUND2_REPAIRS_2026-12-05.md)。原始 findings.jsonl 保留不变，复现脚本现按显式候选语言导出接口运行，修复后的输出另存。

审核范围：当前工作区的阶段一、二、三实现，包含未提交和新增文件。总体方案是唯一权威，先读 §4–§9，再对照三个阶段说明、存储基准及两个独立实验脚本。既有审核报告仅作为定位线索，不作为当前正确性的证据。本轮没有修改生产代码或既有测试，只新增本报告和独立复现材料。

结论：存在四项确认缺陷，不能认定完整阶段门禁通过。第1项涉及正文丢失，应优先修复。四项均由两名独立复核者逐项确认（2/2），并已在临时目录通过正式应用服务复现。

| 编号 | 问题 | 建议 | 当前代码位置 |
| --- | --- | --- | --- |
| 1 | **[P1] 继承补修把整句当旧术语替换** | 仅用可追溯的术语片段，不把整行译文用作词条旧译法；没有绑定则待核或按机器行策略处理 | `src/application/term_policy_sets.py:274–275, 363–364` |
| 2 | **[P2] 外部规则导入没有同步待办** | 在统一变更提交中准备有效规则快照，并原子发布规则、pending、旧译法及观察引用；仍保持免费核验、不自动付费 | `src/application/book_format_migration.py:591–595` |
| 3 | **[P2] 外部差异遗漏删除、变体及状态变化** | 按双方规则键并集比较所有执行字段，分别预览替换/放宽/撤除，再条件提交和建立前向保护 | `src/application/book_format_migration.py:543–555, 569–570, 578–581` |
| 4 | **[P2] 旧版兼容副本遗漏候选** | 要求选择目标语言，导出该语言可表达的 schema1 候选值/状态，明确格式损失，以冻结旧读取器验收 | `src/application/book_format_migration.py:513–524` |

## 1. 继承补修可导致正文丢失

契约：总体 §5.4 只允许替换确定术语区间，区间外文字必须保留；S3-4 的继承补修不能放宽此条件。

`build_inherited_repair_preview` 将 `row.target` 全文加入 `observed_targets`。`confirm_inherited_rule_repair` 再将这些整句作为词条的 `retired_targets` 发布。主窗口 `preview_inherited_rule_repair` 随后从范围计划器执行补修，`_build_patch` 允许把整个已知旧字符串定位为唯一片段。

复现输入：原文 `Alice smiled.`，已有译文 `Old smiled.`，语言显式标为 en，无消费记录，继承规则 `Alice → New`。正式全文历史计划和UI使用的范围计划均输出 `Old smiled. → New`，结果是单个 `New`，丢失 ` smiled.`。这是可达的已标注外部译文场景；已授权自动片段修补的人工行同样受影响。历史缺失保护不会拦截没有消费记录的行。

```mermaid
flowchart LR
    A[继承补修预览] --> B[整行译文记为旧术语]
    B --> C[发布 retired_targets]
    C --> D[范围计划定位唯一旧片段]
    D --> E[整句替换为单个新术语]
    style B fill:#fff3e0,color:#e65100
    style E fill:#ffcdd2,color:#7f0000
```

## 2. 外部导入绕过规则变更意图

契约：总体 §4.3.1、§4.5 要求明确接受的规则差异走统一规则变更，规则和待办同次发布，保留有效规则观察基线及可定位的旧译法。导入只作免费核验，不意味着可以省略恢复依据。

`import_external_changes` 只 upsert 实体，再直接调用 `BookStateMutation.commit`。后者确实准备了本书规则快照并原子写 JSON，但不会自行生成语义变更待办、旧译法或有效规则观察引用；不能将“调用底层提交器”视为已完成规则变更用例。UI成功分支也只显示计数，没有免费计划或后续补记。

复现新增 Alice→New 后，结果 `applied=true`，但 `pending_count=0`、`requires_full_check=false`、`observed_ref=""`。已有观察基线的书籍在全局摘要不变时，重开会在 `main_window.py:3172–3174` 直接结束观察；首次建基线则将导入后的规则同时作为比较双方，也无法可靠补回导入意图。

## 3. 外部导入误报没有规则差异

契约：总体 §4.5 的外部修改预览及显式接受包括规则执行差异，撤除/放宽应遵守 §7.1 的仅向后语义。

预览只遍历外部文件现有规则并比较主译法字符串，不比较双方键并集、批准变体、匹配模式或状态。仅删除 Alice 规则，或将批准变体 Ally 改为 Alicia 且主译法不变，均得到空差异；`import_external_changes` 随即返回 `applied=true, changed_rules=0`，本书仍保留旧规则/Ally。状态降为待定还会被导入循环的 confirmed 判断跳过，即使其他规则使导入得以启动也无法表达撤除。

第2项是已接受变化缺少恢复/同步意图，第3项是变化根本未被识别和应用，两者需分别修复。

```mermaid
flowchart LR
    A[选择外部术语表] --> B{主译法有变化?}
    B -->|否| C[报告没有差异并退出]
    B -->|是| D[仅发布实体]
    D --> E[规则已变但未登记同步待办]
    style C fill:#fff3e0,color:#e65100
    style E fill:#fff3e0,color:#e65100
```

## 4. 兼容导出没有候选数据

契约：总体 §7.3、§9.1 和 S3-3 明确要求兼容副本按所选语言输出 schema1 可表达的当前建议值和状态，说明多语言草稿来源、回执等损失，并保持新版源文件不变。

`export_legacy_copy` 只输出词表、项目、正文及可选EPUB映射，没有候选读取/转换/写入。生产UI无目标语言选择或后续补全。复现为源书保存 en 人工候选草稿 `Human draft` 后导出，副本中 `term_candidates.json` 数量为0，源候选文件保持不变。影响是旧版兼容工作副本不可使用本可表达的候选草稿/建议/状态，不是新版源文件被删除。

## 验证及边界

原始证据位于 `docs/verification/term_code_review_round2_2026_12_05/`：

- `reproduce_findings.py`：四项独立复现，只操作自动清理的临时书籍，无真实GUI/在线API；`findings.jsonl` 为四条原始输出。
- `pytest.txt`：完整 `pytest -q --tb=short`，**2590 passed, 1 skipped in 276.82s**。
- `pyright.txt`：0 errors、0 warnings、0 informations。
- `ruff_check.txt` / `ruff_format.txt`：`src tests docs/benchmarks` 检查通过，290 files already formatted。
- `production_benchmark.jsonl`：正式后端单次1000规则档，10万行、10000派发、200行/事务、500事务；初建52.562s，完整历史14.803s，节点10000/未知0，313 full / 9687 delta / depth31，规则值编码10999次；100次×100行增量p95 40.872ms/最慢43.398ms；OS峰值120.875MiB，主库+物理WAL109.124MiB。当前单次样本符合对应预算。

该基准初导200行保存p95为349.752ms、最慢708.687ms，单独披露，不能与100行增量p95混用。它是静态正文元数据回填，不含Tk实际autosave/在线API费用凭证。性能运行与其他检查有部分重叠，且仅单次1000规则档，不能替代独立三次中位数、100规则档或真实UI退出门禁。

本轮读取了两个原型脚本，但未重跑原型三进程实验；正式实现使用生产基准复测。未执行35组真实GUI录制、在线API及Tk心跳/取消时延验收。回归通过不覆盖上述四项缺陷，不能据此宣称阶段一至三完整通过。

复现命令：

```powershell
.venv\Scripts\python.exe docs/verification/term_code_review_round2_2026_12_05/reproduce_findings.py
.venv\Scripts\python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 30
```
