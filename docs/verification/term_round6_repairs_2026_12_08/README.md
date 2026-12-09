# 第六轮修复验证证据（2026-12-08）

- `full_pytest.txt`：最终全量 2991 passed，461.41 秒。
- `targeted_pytest.txt`：新增回归与首轮两项复测，共 33 passed。
- `pyright.json`：143 文件，0 错误、0 警告。
- `static_checks.txt`：Ruff、320 文件格式检查及差异空白检查结果。
- `production_benchmark.jsonl`：十万行真实正文保存、历史与增量基准。
- `initial_full_pytest.txt`：保留首轮 2986 passed、2 failed 的原始记录；最终全量已经全部通过。

全量命令：`.venv/Scripts/python.exe -m pytest -q --disable-warnings --maxfail=5`

基准命令：`.venv/Scripts/python.exe docs/benchmarks/term_runtime_production_benchmark_2026_12_03.py --storage-batch 200 --rules 1000 --history-budget 300 --write-body-each-commit`

范围补修探针：`docs/verification/term_code_review_round2_2026_12_08/scope_probes.py`，真实类运行成功。范围规划始终保留完整安全上下文，仅动作受所选规则约束。

固定性能数字仅观测，原始性能预算 false 不作强制失败；完整历史、人工保护、引用与费用事实仍必须正确。未发送真实在线 API 请求，未执行断电或完整 GUI 联合验收。
