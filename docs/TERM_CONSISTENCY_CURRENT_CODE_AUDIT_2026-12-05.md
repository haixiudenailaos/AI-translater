# 术语一致性当前代码审核

审核日期：2026-12-05（客户端时区 Asia/Shanghai）。审核对象是当前工作区代码，基于 HEAD `cb75be605b6aa136b379f41dd0e12e2743730714`，包含尚未提交的修改和新增模块。现有修改保持原样；本轮只新增本报告，没有修改业务代码。

## 结论与依据

发现 **4 项 P1、1 项 P2**，暂不建议认定三阶段全部验收通过。每项均有调用链证据和临时目录复现；两位独立复核者分别核验了全部五项，均确认存在。

唯一权威为 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md`，重点 §§4–9；三份阶段说明用于核对交付和验收归属。存储基准说明及两个 benchmark 脚本用于核对真实派发批次、存储合批、完整历史校验与性能预算。已有修复记录和历史审核报告不替代当前代码证据。

本次实现的目标是让书籍身份、规则状态、SQLite 消费证据、人工学习与术语撤销组成可恢复的一致性闭环。发现的问题集中在并发读改写、合法本地修改后的证据接续、API 修改的撤销覆盖及错误输入边界。

| 编号 | 问题 | 修复建议 | 当前代码位置 |
| --- | --- | --- | --- |
| 1 | **P1：并发登记会覆盖其他书籍及别名** | 用登记索引专用跨进程锁覆盖完整读取、合并和原子发布；所有关联入口复用同一事务 | [book_registry.py:294](../src/application/book_registry.py#L294)，证据区间 [293, 309] |
| 2 | **P1：成功本地修补后，历史持续被判未知** | 保存并核验消费证据到当前行的授权变换链，保留原 API 消费事实 | [term_history_plan.py:279](../src/application/term_history_plan.py#L279)，证据区间 [276, 284] |
| 3 | **P1：API 补修改写遗漏于术语组撤销** | 写正文前准备所属组的逐行旧新值和版本凭证，保存成功后记录实际效果；日志失败阻止自动写入 | [translation_controller.py:1337](../src/ui/translation_controller.py#L1337)，证据区间 [1337, 1342] |
| 4 | **P2：旧“本书术语复检”扩大到仅命中全局规则的行** | 旧入口以本书确认规则限定检查范围，将历史解释和请求约束与该范围分开传入 | [main_window.py:5244](../src/ui/main_window.py#L5244)，证据区间 [5243, 5244] |
| 5 | **P1：全局加载失败被当成规则撤除并推进观察基线** | 观察和计划前检查加载错误，保留有效旧基线并暂停相关增强处理，恢复后重新比较 | [main_window.py:3207](../src/ui/main_window.py#L3207)，证据区间 [3207, 3214] |

P1 表示应在交付前修复的核心正确性问题；P2 表示应修复的范围兼容回归。未发现需要列为 P0 的证据。

## 1. 登记索引仅锁最终写入，完整读改写未串行

**触发与影响：**两个不同书籍的导入、恢复或路径关联并发更新同一 `registry.json`。`register()` 在第 294 行读取整份索引，第 309 行保存；`_save_data()` 第 192–196 行只在最终原子写入期间取得进程内锁。两个操作可以读取同一旧版本，后写覆盖先写新增的书籍、路径别名及 recent 更新。`associate_project()` 第 329–332 行也采用相同模式。跨实例还缺少登记索引专用文件锁。

这会破坏稳定身份恢复：已成功创建的书籍状态目录仍在，登记条目却消失；同一 TXT 再打开时可能分配另一 ID，无法自动关联原状态。文件原子替换不能解决丢失更新。

**文档依据：**总体 §4.1、§4.1.1，尤其第 131 行“登记索引独立串行原子更新”。

**复现：**临时目录准备两个书籍上下文，将两个 `register()` 的保存入口用线程屏障同步，使它们都完成旧状态读取后再调用真实保存。两个调用均未报错，最终仅剩一条登记：

```text
registry_concurrent_register {'errors': [], 'expected_books': 2, 'actual_books': 1}
```

**修复验收：**同进程并发及两个独立进程分别登记和关联别名后，两份更新均保留；故障退出不得发布半份文件。锁应覆盖新鲜读取至发布，相关入口不能在锁外构造整份旧记录再覆盖并发字段。

## 2. 本地合法修补没有接续到历史证据判定

**触发与影响：**某机器译文已有完整消费证据，规则从 Old 改为 New，计划器允许本地确定片段修补。`_apply_term_patches_with_history()` 第 5586–5588 行通过 `apply_term_target()` 改正文并提升编辑版本，然后保存组回执。原 API 消费事实正确地保持不变。

但历史计划第 276–284 行将当前行的编辑版本、元数据版本及原译文 SHA 与旧消费记录直接比较，任何不一致都标为 unknown。计划器没有核验本地修补组日志来接续该证据。第 364–365 行因此使历史检查不完整：译文已经符合 New、也已保存，后续免费复检仍持续待核，不能自然收敛为已完成。

**文档依据：**总体 §5.4 要求本地修补正常提升版本并保存；§5.5、§8.2 要求保存后最终校验形成完成闭环。

**复现：**临时运行库先写 Alice→Old 的完整批次、快照、行元数据及消费绑定；将当前规则改为 Alice→New 并保留 Old 为旧译法。首次生成一个本地补丁；按实际保存路径更新目标和编辑版本而不伪造新 API 消费，再连续计划两次：

```text
history_after_local_patch {
  'before_patches': 1,
  'after_complete': False,
  'after_unknown': (0,),
  'after_synced': False,
  'repeat_unknown': (0,)
}
```

**修复验收：**成功修补并同代保存后，凭可验证的授权变换链或独立当前验证基线完成检查；重开仍可验证。后来人工修改、错误语言或版本冲突仍须待核。不能把本地修补重写成“API 已消费新规则”。

## 3. API 补修没有记录所属组实际传播行

**触发与影响：**人工学习改变规则并创建组，其他机器行必须经 API 稀疏补修。`TranslationController._apply_to_document()` 第 1337–1342 行直接 `update_target()`，第 1354–1360 行只在写后传递运行 ID、行索引和文档代号。

`_on_term_rows_committed()` 第 6095–6130 行维护尝试记录和 pending，没有保存写前正文、创建逐行变更或追加所属组的 `propagated_rows`。当前追加该字段的路径是本地片段修补（第 5564 行）。结果是组撤销能够恢复原始人工编辑，却遗漏该组 API 补修实际改写的正文；写前日志失败也没有成为这条自动写路径的阻断边界。

**文档依据：**总体 §4.3 第 4 条、§6.3；阶段三 S3-5 及撤销交付契约要求准备日志先于自动修改，实际传播行必须可条件恢复。

**复现：**两行源文均含 Alice，目标分别为 Old 和 `She arrived.`；显式标注 en。人工将第一行改成 New，调用实际学习入口创建组，再经真实控制器提交第二行 API 结果 `New arrived.`，最后调用真实组撤销：

```text
api_repair_undo {
  'accepted': {1: 'New arrived.'},
  'logged_propagated_rows': 0,
  'undo_applied_rows': 1,
  'targets_after_undo': ['Old', 'New arrived.']
}
```

**修复验收：**按运行及规则映射到 pending 所属组，在写正文前持久准备旧新值、稳定行身份和版本凭证；同代保存后确认实际效果。组撤销覆盖 API 和本地两类实际传播行，后来修改的行按冲突处理；准备日志失败不得先改正文。

## 4. 旧菜单检查范围被合并有效规则扩大

**触发与影响：**用户使用原有“本书术语复检”，某行只命中全局规则、没有命中任何本书规则。`run_book_term_recheck()` 第 6340–6342 行传入 `legacy=True`，但计划冻结第 5244 行仍无条件使用 `_effective_glossary_rules()`。第 6326–6338 行可见该方法返回全局和本书合并规则，旧入口后续也未将待处理集合收回本书范围。

因此仅命中全局规则的行也进入旧菜单的重译集合和付费确认，扩大旧操作范围。人工保护及确认交互仍在，所以此项列为 P2，不声称存在无确认自动付费。

**文档依据：**总体 §5.1、第 537 行（§8.2）；阶段一 S1-5、阶段二 S2-3，均要求保留旧菜单的本书范围。

**复现：**书内只有 Alice 规则；另设全局 GlobalName→GlobalTarget/en。当前行源文 GlobalName、译文 OldGlobal/en，没有历史消费。调用实际 legacy 计划入口并等待后台计划：

```text
legacy_scope {
  'book_rule_sources': ['Alice'],
  'source': 'GlobalName',
  'retranslation_indices': (0,)
}
```

**修复验收：**全局规则仍可参与请求约束及历史解释，但旧菜单的待处理行只由本书规则范围产生；主模式关闭时该兼容入口也须回归。增强补修入口继续按其既定有效规则集合检查。

## 5. 全局词表加载错误与合法空表未区分

**触发与影响：**此前已经观察过有效全局规则，随后全局 JSON 损坏或读取失败。`ConfigManager.load_glossary()` 第 935–939 行记录 `glossary_load_error`，同时返回默认空 terms。`_observe_global_glossary()` 第 3207–3214 行读取回退值后直接编码摘要，未检查该错误。

第 3236–3261 行将空规则输入 `prepare_rule_transition()`，发布新的观察引用和摘要，并把原全局规则认作撤除；暂停标记仍为 false。本地计划入口同样缺少该诊断门禁。错误输入从此被记成一次成功观察，破坏故障前有效基线，制造撤除待办，并允许本地增强处理继续推进。

**限定：**`translator.resolve_batch_glossary()` 第 248–252 行已检查加载错误。此项不能推导出在线增强 API 会照常发送；成立的问题是观察基线及本地状态被错误发布。

**文档依据：**总体 §4.3.1、§8.4（第 570–572 行），要求保留有效旧观察基线，并区分合法空词表和损坏/加载失败；失败时暂停相关增强处理。

**复现：**先观察 Alice 本书规则及 GlobalName 全局规则；随后配置返回空 terms，同时置 `glossary_load_error='invalid JSON'`，再次调用真实观察器：

```text
corrupt_global_observation {
  'error': 'invalid JSON',
  'digest_changed': True,
  'old_sources': ['Alice', 'GlobalName'],
  'new_sources': ['Alice'],
  'paused': False
}
```

第二位复核者另行用 Bob 全局规则实际复现，确认生成 `Bob\x1fen` 撤除 pending 且 `baseline_advanced=True`。

**修复验收：**获取全局快照后、任何观察及计划发布前检查加载诊断；错误期间保留旧摘要、旧引用和保护策略，不制造撤除待办，暂停相关增强处理并给出恢复原因。合法空词表仍允许正常表示真实删除；恢复后从原有效基线比较。

## 跨模块流程核对

以下标橙节点是本轮发现的断点。第一图显示本地补修与组撤销的业务闭环：

```mermaid
flowchart TD
  A[人工学习或显式规则修改] --> B[持久规则与关联组 pending]
  B --> C[冻结正文并生成补修计划]
  C --> D{处理方式}
  D -->|确定片段| E[准备本地组日志并修改正文]
  E --> F[保存后再次校验]
  F --> G[旧消费绑定不匹配且无证据接续：持续待核]
  D -->|API 补修| H[直接写正文但缺少组传播记录]
  H --> I[组撤销只恢复已记录成员]
  classDef normal fill:#bbdefb,color:#0d47a1,stroke:#0d47a1;
  classDef issue fill:#fff3e0,color:#a63c00,stroke:#a63c00;
  class A,B,C,D,E,F normal;
  class G,H,I issue;
```

第二图显示两处状态发布前缺少的保护边界：

```mermaid
flowchart TD
  A[登记操作甲读取索引版本 v] --> C[各自修改整份索引]
  B[登记操作乙读取索引版本 v] --> C
  C --> D[仅最终写入加锁]
  D --> E[后写覆盖先写新增项]
  F[全局词表读取失败] --> G[错误字段加默认空 terms]
  G --> H[观察器未检查错误字段]
  H --> I[按规则撤除计算 pending]
  I --> J[发布新摘要和引用：有效旧基线丢失]
  classDef normal fill:#bbdefb,color:#0d47a1,stroke:#0d47a1;
  classDef issue fill:#fff3e0,color:#a63c00,stroke:#a63c00;
  class A,B,C,F,G normal;
  class D,E,H,I,J issue;
```

## 本轮验证与验收边界

| 检查 | 本轮结果 |
| --- | --- |
| `.venv/Scripts/python.exe -m pytest -q --tb=short` | **2726 passed，1 warning，305.15 秒** |
| Ruff `check src tests docs/benchmarks` | 通过 |
| Ruff `format --check src tests docs/benchmarks` | 298 个文件已符合格式 |
| `.venv/Scripts/pyright.exe` | 0 errors，0 warnings |
| 五项定向复现 | 均复现；使用临时目录和实际核心调用链，部分 UI 依赖使用测试替身 |
| 两位独立复核 | 每位均检查全部五项；存在性确认均为 2/2 |

pytest 的唯一警告发生于 `tests/test_queue_concurrency_invariants.py::TestSchedulerFairness::test_short_task_is_not_starved_by_long_task`，为 Tk `Variable.__del__` 在线程退出期间报告 `RuntimeError: main thread is not in main loop`。本轮未将这一警告追加为已经充分定位的产品缺陷。

本轮没有重新执行独立三进程性能门禁、35 组真实 GUI 录制、在线 API 验收及真实 Tk 自动保存压力实验；不能用单元测试通过代替这些材料。两个 benchmark 脚本的代码和预算已核对，旧报告数字不冒充本轮新增测量。用户指定的示例参数 `--case 1000_changing`、`--storage-batch 200` / `10` 不改变此验收边界。

建议修复后新增覆盖上述触发条件的回归，先跑对应模块及保存/撤销集成测试，再执行仓库门禁；性能、真实 GUI 和在线验收继续独立记录。当前仅完成审核，尚未执行修复。
