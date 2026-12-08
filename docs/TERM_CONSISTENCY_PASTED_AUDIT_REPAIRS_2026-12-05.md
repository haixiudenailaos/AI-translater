# 粘贴审核清单修复记录（2026-12-05）

范围：用户粘贴的审核清单，实际列出 2 项 P1、5 项 P2、5 项 P3，共 12 项。继续以总体方案 §4–§9 为权威，保留之前各轮修复及未提交改动。

| 审核项 | 修复 |
| --- | --- |
| P1-1 发行能力绕过 | 主窗口动作内部统一检查能力；补修计划启动、完成、自动规则回调、付费派发、显式重试均不能绕过。设术语、组撤销/重做/恢复与候选采用要求 full。off 菜单不再泄漏增强项，预览重试按钮禁用。翻译控制器在读取已启用书籍前先检查发行能力；组合根注入同一不可变能力。 |
| P1-2 初建超时 | 保存 worker 在连续工作时将 checkpoint 摊销到活动 WAL 56 MiB；空闲维护仍从 32 MiB 启动，独立 64 MiB 边界及 FULL 持久化不放宽。首次六进程门禁通过，最终版本另行复测并保留原始数据。 |
| P2-1 旧语言消费 | 同一行新消费在同一事务内移除旧语言 usage、hits、evidence。命中表旧版缺少级联约束，显式按行清理全部语言后写入当前命中，不能假设存在外键级联。 |
| P2-2 历史分类顺序 | 已知语言不匹配先跳过；历史核验仅为当前语言行建立索引，旧安装残留消费和缓存证据不能把其他语言行列为当前语言的历史未知。 |
| P2-3 候选修订回退 | 重建结果取 max(stored_revision, fresh_revision)+1；保留稳定候选 ID、各语言草稿及采用凭证。 |
| P2-4 无语言候选 | schema1 无戳建议进入 legacy_unscoped_suggestion；早期 schema2 空语言草稿同样保守恢复。当前下拉框不再提供语言归属。采用前拒绝未知建议，新增独立“归属旧建议语言…”动作与确认，保存为指定语言草稿后才可采用。表格及证据面板显示语言未确认及原建议值。 |
| P2-5 历史组选取 | 历史页改为可选列表，按明确 group_id 查询最新已提交逆操作凭证。撤销和重做均预览组 ID、原始编辑、扩散、规则及预计冲突，确认后执行；切书时旧窗口不能操作新书。键盘可选、无选择/不可执行时按钮禁用，Escape 可关闭。 |
| P3-1 关闭失败提示 | 立即停止后若保存失败，明确显示“本次已停止，关闭状态未保存”；本会话复选框与状态刷新保持停止，磁盘状态不伪报已关闭，后续成功保存才清除此会话标记。 |
| P3-2 schema 文档 | 总体 §4.4/§4.5 及阶段一说明统一到运行库 user_version=4；说明事务迁移 1/2/3、消费证据及缺证据旧记录保持未知。 |
| P3-3 候选备份摘要 | 首次升级备份增加原路径、备份路径、SHA-256 和字节数清单；已有清单校验失败即拒绝覆盖原候选文件。 |
| P3-4 未启动额度 | 新增按 run_id 退还接口，仅在 preflight/运行标记准备失败或控制器明确返回 False（未接受 worker）时退还。已接受、网络状态不明或启动抛出未知异常均保留收费尝试凭证；清理 prepared_run 使用 finally，不退还其他运行的记录。 |
| P3-5 容量口径 | 准入采用 (page_count-freelist_count)*page_size，含已提交但仍在 WAL 中的逻辑页；主库物理文件、总物理占用、空闲页、物理及活动 WAL 分列，不能因历史空闲空间提前拒绝。 |

```mermaid
flowchart LR
    A[动作回调] --> B{发行能力允许}
    B -->|否| C[提示并结束]
    B -->|是| D[冻结输入与保存运行凭证]
    D --> E{控制器接受 worker}
    E -->|明确未启动| F[仅退还本 run 的尝试]
    E -->|接受或状态不明| G[保留尝试及核验凭证]
    style B fill:#bbdefb,color:#0d47a1
    style F fill:#c8e6c9,color:#1a5e20
```

```mermaid
flowchart LR
    A[历史中选择 group_id] --> B[读取该组最新成功凭证]
    B --> C[预览成员和预计冲突]
    C --> D{用户确认且书籍仍相同}
    D -->|是| E[使任务失效并取得写占用]
    E --> F[按当前值与版本条件恢复]
    F --> G[同代保存成功后吸收关联单元格命令]
    style C fill:#bbdefb,color:#0d47a1
    style F fill:#c8e6c9,color:#1a5e20
```

## 验证

新增回归文件 `tests/test_term_pasted_audit_repairs.py`，覆盖直接回调能力绕过、跨语言三表清理、旧安装历史、重建保存修订、未知建议禁止采用与显式归属、备份篡改、非最近组选择与确认取消、关闭保存失败刷新、未启动/已接受/状态不明的额度处理、逻辑容量和忙/闲 WAL 维护。既有行为测试现在显式注入 full，避免依赖生产初始化被跳过的测试替身。

全量回归：2666 passed，300.85s。后续补充旧入口兼容和阶段二人工权限边界后，相关回归：158 passed，33.16s。新增审核专用用例共52项，其中真实 Tk 历史列表的选择、按钮状态和回调测试通过。Ruff check / format（293个Python文件）及 Pyright（0 errors / 0 warnings）通过。原始日志见 docs/verification/term_pasted_audit_2026_12_05。

旧菜单继续保留既有的显式付费确认流程，不受新增模式的发行能力取消；legacy 分支禁止 auto/apply_manual/allow_auto_paid，所有片段问题仅进入确认后的稀疏重译，不自动改正文。主模式增强回调始终执行能力检查，阶段二不会继承 full 书籍保存的人工修补权限。

最终版本在全量测试结束后，串行运行六个独立进程（100/1000规则各三次），门禁退出码0，两档全部通过。原始数据：docs/benchmarks/term_audit_repairs_gate_2026_12_05.jsonl；中间版数据保留在 term_audit_repairs_gate_intermediate_2026_12_05.jsonl，不替代最终测量。

| 规则数 | 初建中位/s（≤60） | 完整历史中位/s（≤10/30） | 增量最差p95/ms（≤200） | 峰值内存/MiB（≤128） |
| --- | --- | --- | --- | --- |
| 100 | 45.694 | 9.447 | 67.899 | 115.211 |
| 1000 | 54.905 | 17.600 | 46.210 | 121.047 |

1000规则初建由审核所列69.149s降为54.905s。六次均完整检查10000个历史节点，保留313 full / 9687 delta / depth 31，未放宽预算、FULL持久化或省略消费证据。测试不发在线 API 请求，真实 GUI 35 组人工录制仍独立于本次修复验收。


可复现命令：

```powershell
.venv/Scripts/python.exe -m pytest -q --tb=short
.venv/Scripts/python.exe -m pytest -q tests/test_term_pasted_audit_repairs.py tests/test_term_consistency_acceptance_repairs.py tests/test_term_review_repairs.py
.venv/Scripts/python.exe -m ruff check src tests docs/benchmarks
.venv/Scripts/python.exe -m ruff format --check src tests docs/benchmarks
.venv/Scripts/python.exe -m pyright
.venv/Scripts/python.exe docs/benchmarks/term_runtime_gate_suite_2026_12_05.py --output docs/benchmarks/term_audit_repairs_gate_2026_12_05.jsonl
```
