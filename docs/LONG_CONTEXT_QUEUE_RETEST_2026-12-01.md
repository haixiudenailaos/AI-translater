# 超长翻译队列专项复测（2026-12-01）

结论：**已修复队列续跑译文未落盘的问题**。修复前，300 行任务续跑后内存完整、磁盘只有 29 行；修复后，三种启动入口均只请求剩余 271 行，关闭队列再加载项目及 TXT 文件，300 行译文全部保留。首轮截断、稀疏漏行等恢复场景也继续通过。最终验证记录见文末“修复与验证”。

最初复测只新增故障注入测试和本报告，随后按用户要求修复保存生命周期。HTTP/SSE 均使用 `httpx.MockTransport`，项目和实际 TXT 保存写入 pytest 临时目录，未调用真实付费服务。

## 修复前测试结果（历史记录）

| 测试 | 结果 |
| --- | --- |
| 新增 `tests/test_long_context_queue_faults.py` | **12 passed、1 failed，20.39 秒**；失败为续跑后的项目保存。 |
| 续跑保存失败用例单独复测，并在检查前关闭队列 | **1 failed，3.80 秒**；关闭后磁盘仍只有 29 行译文，排除仅未等到 debounce 保存的解释。 |
| 既有六个相关测试文件 | **178 passed，76.88 秒**。 |
| `ruff check .` | All checks passed。 |
| `ruff format --check .` | 203 files already formatted。 |
| `git diff --check` | 通过。 |

既有测试命令：

```powershell
.venv/Scripts/python.exe -m pytest tests/test_long_context_queue.py tests/test_translation_output_recovery.py tests/test_queue_scheduler.py tests/test_queue_concurrency_invariants.py tests/test_queue_lifecycle.py tests/test_txt_queue_recovery.py -q
```

新增故障注入测试命令：

```powershell
.venv/Scripts/python.exe -m pytest tests/test_long_context_queue_faults.py -q -x
.venv/Scripts/python.exe -m pytest tests/test_long_context_queue_faults.py::test_queue_partial_restart_retries_only_remaining_rows -q --tb=short
```

## 已通过的队列场景

所有场景均经过真实 Coordinator、真实翻译引擎解析和检查点保存路径；完成场景同时核对逐行译文、绝对索引、失败集合、进度和项目磁盘内容。

- **1001 行，首批只返回前 30 行且第 30 行截断**：自动补齐全部译文，前 29 行不反复请求，可疑尾行重译。
- **1001 行全部行号存在但尾句 `length` 截断**：仅重译尾行，最终完整保存。
- **1001 行 `stop` 但每 7 行稀疏漏一行**：缺失行补齐，绝对索引未错位。
- **1001 行出现重复标记**：仅重复标记对应行重译，其他可信行保留。
- **1001 行缺结束信号，补译时协议恢复正常**：尾行重新确认后补齐。
- **前两次返回空内容，后续小批正常**：继续拆批，最终补齐，未因大批次连续零结果而提前结束。
- **恢复期出现一次 503、传输层第二次请求成功**：最终 COMPLETED，失败索引清空。
- **恢复期持续 503 或 401**：保留可信行，准确标记 PARTIAL、未完成索引及错误类别，进度低于 100%；不会把残缺结果标记为完成。
- **服务始终不提供任何结束信号**：有限重试后仅尾行未完成，其余 299 行保留，错误明确包含 `finish_reason` 与 `[DONE]`。
- **模型输出能力设为 256，300 行且含一次漏行**：父批次和恢复请求均遵守封顶值，最终全部补齐。
- **三个 1001 行任务，含已有译文、空白源行及一个永久失败行**：已有译文不覆盖，稀疏索引正确；首个任务部分完成不会阻塞其余任务全部完成，各任务磁盘内容与其实际结果一致。

这些结果证明已测异常下的首轮内容恢复正常；服务持续失败时仍会按有界策略留下明确的 PARTIAL，需要故障恢复后继续运行，不能承诺任何服务响应下都必定补齐。

## 修复前故障：部分完成后续跑，新增译文未落盘

可重复的步骤：

1. 创建 300 行队列任务，使用超长上下文模式。
2. 首轮响应只产生前 29 行可信译文；剩余行恢复请求均返回 503。任务正确进入 PARTIAL，磁盘项目保存 29 行译文及 271 个失败索引。
3. 模拟服务恢复，再次对同一任务执行超长翻译。第二轮只请求剩余 271 行，原有 29 行不重译。
4. 第二轮队列显示 COMPLETED，内存中 300 行全部正确，失败索引已清空。
5. 等待终态并关闭 Coordinator，再从 `ProjectRepository` 重新加载项目：**磁盘仍只有前 29 行译文，271 个失败索引仍存在**。

单独复测中的关键断言输出：

```text
AssertionError: Queue completed 300 rows, but the saved project contains only 29 translated rows
At index 29 diff: '' != 'T:row29'
```

回归入口：`tests/test_long_context_queue_faults.py::test_queue_partial_restart_retries_only_remaining_rows`。修复前用例保留真实失败；修复后继续保留同一保存完整性断言，未标记 skip/xfail。

### 原因与影响

- `src/core/queue_scheduler.py::_finalize_task_resources` 在首轮进入终态后关闭检查点协调器。
- `src/core/queue_scheduler.py::_prepare_attempt_locked` 在续跑时重建引擎、attempt 和批次，但继续使用原来的检查点对象。
- `src/core/queue_checkpoint.py::mark_dirty_lazy` 对已关闭对象直接返回，第二轮结果没有提交保存。
- `flush_blocking` 对已关闭且不 dirty 的对象返回成功，任务因此仍能显示为 COMPLETED。

该问题位于队列的共有保存生命周期，超长模式可以触发。修复前确认的风险是**第二轮已经成功生成的译文未写入项目，重新打开后仍恢复为缺失状态**；当时尚未据此推断导出行为。修复后的验证进一步加入了实际 TXT 写入与读取，见下节。

### 修复要求

新 attempt 必须拥有可工作的检查点协调器，并安全处理旧协调器的 flush/close，避免旧终结器关闭新 attempt 的保存资源。保留已有可信行、不重复请求已完成行，并让上述回归用例在关闭队列后验证磁盘项目的 300 行译文、空失败集合及恢复状态。

## 修复与验证（2026-12-01）

### 实际修改

1. **保存协调器与队列任务同生命周期**：`_handle_terminal_tasks` 调用终结器时传入 `close_checkpoint=False`。每轮完成仍等待 `flush_blocking` 的实际结果，失败仍进入 ERROR；引擎正常关闭。保存协调器保留给续跑和详情编辑，仅在移除任务或关闭队列时关闭。
2. **跨轮次复用同一个串行保存器**：不通过重新打开 closed 对象或每轮创建新写入器补救，因此保留 single-flight 和单调 generation，旧轮次不会另起一个保存器覆盖新轮次。保存线程空闲时自行退出，后续 dirty 会按原机制重新启动线程。
3. **移除时保留上下文策略**：移除任务的最终快照补齐 `context_mode`、`context_window_tokens`、`budget`。该关联缺陷已独立复现：移除前是 long，移除后变成 standard；修复后模式和预算均保留。
4. **回归验证扩展到真实文件**：续跑用例参数化覆盖 `start`、`start_all`、`start_all_long`，同时验证项目 JSON 与 `_译文.txt`。另覆盖终态手工修改后保存和移除，以及首次存储失败后只重试保存、不重译已完成行。

业务源码改动为 `src/core/queue_scheduler.py`；`src/core/queue_checkpoint.py` 仅更新生命周期注释。测试改动位于 `tests/test_long_context_queue_faults.py`，共 **17 项**。保留原工作区其他改动，不修改真实配置、密钥、译文或缓存。

### 最终验证结果

最终全量在所有源码和测试修改完成后重新启动，收集 **1636 项**，其中包含本文件对应的 **17 项队列故障注入测试**及原输出恢复专项 **69 项**。

| 检查 | 实际结果 |
| --- | --- |
| `.venv/Scripts/python.exe -m pytest -q --tb=short -rs --durations=8` | **1636 passed，182.27 秒**；0 failed、0 skipped，无警告。 |
| 队列故障注入专项（包含在上述最终全量中） | **17/17 passed**，含 3 种续跑入口、终态编辑及移除、存储故障恢复。 |
| `.venv/Scripts/ruff.exe check .` | All checks passed。 |
| `.venv/Scripts/ruff.exe format --check .` | 203 files already formatted。 |
| `.venv/Scripts/pyright.exe` | 0 errors / 0 warnings / 0 informations。 |
| `git diff --check` | 通过。 |

过程记录：生命周期修复后的首轮专项为 17 passed、30.57 秒；随后扩展移除任务断言，单独复现模式被写回 standard，再补齐移除快照字段，单独复测 1 passed、2.14 秒。期间已在运行的第一次全量为 1636 passed、187.18 秒，附 1 条 Tk `Variable.__del__` 的主线程清理警告。因为最后的移除快照补充发生在该次全量启动之后，又按最终版本重跑全量，结果如上表；未通过跳过、放宽断言或修改 Tk 逻辑获得通过结果。

### 验证边界

回归测试覆盖了真实调度器、翻译引擎、HTTP/SSE 解析、项目仓库及临时 TXT 文件。服务持续失败或协议一直不完整时，仍会按有界恢复策略留下明确的 PARTIAL；本修复保证已成功生成的续跑译文进入保存流程，不代表任何真实服务故障下都必然完成翻译。

## 再次独立复测（2026-12-01）

按用户“再次测试”的要求，对上述修复版本重新执行测试。本轮未修改业务源码、测试用例或断言，仅追加实际复测记录；继续使用模拟 HTTP/SSE 和 pytest 临时目录。

| 检查 | 本轮实际结果 |
| --- | --- |
| `.venv/Scripts/python.exe -m pytest tests/test_long_context_queue_faults.py tests/test_translation_output_recovery.py tests/test_queue_checkpoint.py -q --tb=short -rs` | **102 passed，89.28 秒**；包含队列故障注入 17 项、输出恢复 69 项、检查点 16 项。 |
| 续跑持久化回归独立进程重复 3 轮 | 每轮 **3 passed**，分别为 **7.40 / 8.15 / 5.40 秒**；3 个启动入口 × 3 轮，共 **9 次通过**。 |
| `.venv/Scripts/python.exe -m pytest -q --tb=short -rs --durations=8` | **1636 passed，189.62 秒**；0 failed、0 skipped，无警告，包含上述 102 项专项。 |
| `.venv/Scripts/ruff.exe check .` | All checks passed。 |
| `.venv/Scripts/ruff.exe format --check .` | 203 files already formatted。 |
| `.venv/Scripts/pyright.exe` | 0 errors / 0 warnings / 0 informations；另有工具升级提示，不属于类型诊断。 |

重复执行的命令为：

```powershell
foreach ($retestRound in 1..3) {
    & .venv/Scripts/python.exe -m pytest tests/test_long_context_queue_faults.py::test_queue_partial_restart_retries_only_remaining_rows -q --tb=short
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
```

每次均验证：首轮保留 29 行可信译文，续跑只请求剩余 271 行；等待终态并关闭队列后，从项目仓库及实际 `_译文.txt` 重新读取均为完整 300 行，失败索引清空，超长模式仍被保留。该重复执行用于检查偶发时序风险，不计入全量测试的独立用例总数。

本轮复测未发现新的业务失败或译文持久化丢失，全量和专项均未新增跳过条件。追加本记录后再次执行 `git diff --check` 通过。
