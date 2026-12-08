# 术语一致性第二轮四项缺陷修复（2026-12-05）

范围：修复 `TERM_CONSISTENCY_CODE_REVIEW_ROUND2_2026-12-05.md` 的四项问题。保留已有工作区修改，不提交Git，不访问在线API或真实书籍。总体方案仍为契约，修复不能替代35组真实GUI及完整性能验收。

## 已完成的行为

1. **继承补修保留术语外文字。** 预览中的 `observed_targets` 仅作为整行样本展示，不再发布为 `retired_targets`。片段替换只使用已有待办/规则记录或已验证的消费历史。没有可靠绑定的机器行进入需另行授权的重译，人工行保留为待处理。`Old smiled.` 不再被整句替换为 `New`；存在真实 `Alice→Old` 消费时仍可安全修成 `New smiled.`。
2. **外部导入同次登记变更意图。** 接到 `prepare_rule_transition` 和 `BookStateMutation`，准备并固定有效快照，再一次发布规则、pending、旧译法、全检标记及全局观察摘要/引用。未观察到的全局差异与本次本书变化一起合并。无运行库、准备失败、JSON写入失败或预览版本冲突均不发布新规则。
3. **完整预览执行差异。** 比较双方规则键并集、主译法、批准变体、匹配方式和确认状态，支持显式删除和降为待定；解除本书覆盖时对已有正文建立继承规则的前向保护。预览固定外部内容摘要和本书修订，确认后文件/书籍变化要求重新预览。
4. **兼容副本包含schema1候选。** 按用户明确选择的规范语言投影草稿/AI/本地建议及可表达状态，人工空草稿保持空，不回退到AI或其他语言；未归属旧草稿不猜语言。TXT写到 `<project_id>.terms/term_candidates.json`，EPUB写到独立副本映射目录。提示多语言状态、草稿来源和采用回执的格式损失，源候选保持不变。候选中已有区域语言代码也加入语言选择列表。

## UI与故障边界

外部导入在确认前后检查正文/书籍身份，翻译运行期间要求先停止；提交前获取实际书籍写占用、使在途及排定同步失效。导入后只安排 `check_only` 免费计划，保持自动同步暂停，不学习、不改正文、不派发API。只读免费计划允许在暂停状态运行，不能借此恢复付费授权。用户取消、占用失败及语言选择取消均保留原数据。

候选损坏/未来版本禁止带着空候选导出；没有候选时兼容导出无需选择候选语言。固定旧版候选读取器在独立Python进程中读取实际导出文件，核对schema、语言、空草稿和确认状态。

```mermaid
flowchart LR
    A[外部规则完整差异预览] --> B[明确确认和写占用]
    B --> C[准备并固定不可变引用]
    C --> D[同次发布规则和待办]
    D --> E[仅免费检查]
    style C fill:#bbdefb,color:#0d47a1
    style E fill:#c8e6c9,color:#1a5e20
```

## 验证材料

新增 `tests/test_term_round2_repairs.py`，覆盖无消费的机器/人工行、真实消费片段、规则删除/变体/匹配/降级、继承保护、未观察的全局变化合并、准备与JSON失败、GC准备引用、文件及修订冲突、导入免费链、TXT/EPUB候选位置、多语言/空草稿/区域语言、UI取消及冻结旧读取器。

原始修复后证据存放 `docs/verification/term_round2_repairs_2026_12_05/`。`fixed_findings.jsonl` 四条输出均为 `contract_violation=false`；修复前证据继续保留在原审核目录。

最终检查：

- 完整 `pytest -q --tb=short`：**2619 passed in 264.86s**，无失败或跳过；包含28项新增回归。
- 相关模块扩展回归：69 passed in 12.33s。
- `ruff check src tests docs/benchmarks`：通过。
- `ruff format --check src tests docs/benchmarks`：291 files already formatted。
- Pyright：0 errors、0 warnings、0 informations。
- `source_sha256.json` 固定本轮六个生产/测试文件的当前内容摘要；日志分别存为 `pytest.txt`、`targeted.txt`、`ruff_check.txt`、`ruff_format.txt`、`pyright.txt`。

本轮不修改存储布局和历史扫描核心，未重复十万行性能基准。真实GUI录制、在线API和Tk时延仍属独立验收，不能凭模拟UI及回归通过宣称整体阶段已完全通过。
