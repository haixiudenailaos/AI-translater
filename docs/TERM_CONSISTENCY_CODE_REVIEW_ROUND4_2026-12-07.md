# 术语一致性开发指导代码审核：第四轮

审核日期：2026-12-07。审核对象为当前工作区实现及现有修改；本轮未修改业务代码。

依据：总体方案 `TERM_CONSISTENCY_MODE_PLAN_2026-12-03.md` 为唯一权威，重点核对 §4–§9，并参考阶段一、二、三文档、存储基准文档与两份基准脚本。实现意图是贯通书籍身份及持久化、翻译消费与补修、人工学习及候选采用，并保持保存、保护、费用及恢复约束。

本轮确认 3 项 P2 问题。两名独立复核者均逐项核对规范、调用链和真实函数复现，三项均获 2/2 确认。

| 编号 | 级别 | 问题 | 建议 | 主要位置（当前代码行号） |
|---|---|---|---|---|
| 1 | P2 | 批量采用不校验建议修订，旧值可发布并确认更新后的候选 | 将实际输入通道、修订和值摘要绑定到采用校验、意图、权威回执及恢复条件 | `src/application/candidate_confirmation.py:143–145` |
| 2 | P2 | 没有有效规则仍宣告全文同步完成 | 为无可用规则提供明确状态，禁止生成全文同步完成状态 | `src/ui/main_window.py:6593–6597` |
| 3 | P2 | 关闭自动保存后，脏文档无法通过“保存并让出”保存 | 使用独立于自动保存开关的显式保存路径，成功后再释放占用 | `src/ui/main_window.py:2620–2621` |

## 1. 批量采用未绑定建议修订

触发条件：用户视图中候选没有人工草稿，建议为修订 1；AI 建议随后刷新为修订 2，但 `draft_revision` 仍为 0；用户按旧视图批量确认。

`glossary_window.py:1274–1284` 从已显示候选生成目标值；只有单条确认才在 `1299` 起持久化人工草稿。批量入口在 `1497–1509` 重新读取最新候选文件，却继续传入旧目标值及旧候选的 `draft_revision`。

`candidate_confirmation.py:143–145` 仅检查草稿修订和非空草稿值。无草稿时，机器建议的修订和值发生变化仍能通过。最终确认 `375–380` 和恢复确认 `493–509` 也仅以草稿修订判定是否是同一输入。

复现结果：当前建议为“爱丽丝”，正式规则却发布“艾丽斯”；候选状态为 `confirmed`，`confirmed_languages` 包含 `zh`。这会让正式规则与候选所显示的已确认值不一致。

依据：总体方案 §7.3，第 484–495 行要求记录 draft/suggestion 修订、采用值摘要，并按原输入修订条件补齐候选结果。建议将输入通道及其修订和值摘要贯穿准备、提交、候选回写及退出恢复；旧输入被替换时拒绝提交或保留旧操作回执，不能把新输入标为已采用。

```mermaid
flowchart LR
    A[用户看到建议修订 1] --> B[AI 刷新为修订 2]
    B --> C[按旧视图批量采用]
    C --> D[只比较草稿修订 0]
    D --> E[发布旧译法并确认当前候选]
    style A fill:#bbdefb,color:#0d47a1
    style B fill:#bbdefb,color:#0d47a1
    style C fill:#bbdefb,color:#0d47a1
    style D fill:#fff3e0,color:#a33c00
    style E fill:#ffcdd2,color:#8b0000
```

## 2. 空有效规则被记为全文已同步

触发条件：本书模式已启用，存在语言已知的译文，但有效确认规则为空；运行全文补检。

`term_consistency.py:121–131` 的 `is_fully_synced` 只判断是否存在未完成项，没有判断规则是否可用。空规则计划因此返回 `True`。`main_window.py:6593–6597` 显示“已完成全文术语同步”，`7130` 也将 UI 状态设置为 `synced`。

复现使用真实 `build_history_plan`、完成处理和检查记录函数，得到 `is_fully_synced=true`、`ui_phase="synced"`，并显示“已完成全文术语同步。已修补 0 行……”。

依据：总体方案 §5.1，第 302 行明确要求显示“已启用，暂无可用规则”或 AI 待确认建议，不能显示全文已一致。建议让计划携带有效规则可用性，并在结果显示及持久化完成状态两处应用该约束。

## 3. “保存并让出”被自动保存开关拦截

触发条件：关闭自动保存，人工修改正文形成脏行，然后点击“保存并让出”。

`main_window.py:2620–2621` 调用自动保存调度再 flush；调度在 `2676–2678` 因 `auto_save=False` 直接返回。随后 `2826–2830` 发现自动保存状态为 CLEAN 而正文仍脏，返回失败。重复点击仍无法发起保存，队列继续等待写占用。

复现结果：`succeeded=false`、`save_requested=false`、`lease_release_requested=false`、`document_dirty=true`。当前实现保留了占用，因此没有发现此路径直接覆盖或丢弃正文，但显式保存让出动作无法完成。

依据：总体方案 §4.1.1 及第 659 行、阶段一第 96–99 行要求脏主窗口可保存并让出，失败时保留权限。建议复用独立于自动保存偏好的显式同代保存路径，并在正文、元数据和消费缓冲保存成功后释放占用。

```mermaid
flowchart LR
    A[脏正文点击保存并让出] --> B[自动保存调度]
    B --> C{自动保存已启用?}
    C -->|否| D[未发起保存]
    D --> E[flush 检测到脏正文]
    E --> F[让出失败且保留占用]
    C -->|是| G[调度保存并等待结果]
    style A fill:#bbdefb,color:#0d47a1
    style B fill:#bbdefb,color:#0d47a1
    style C fill:#fff3e0,color:#a33c00
    style D fill:#ffcdd2,color:#8b0000
    style E fill:#fff3e0,color:#a33c00
    style F fill:#ffcdd2,color:#8b0000
    style G fill:#c8e6c9,color:#1a5e20
```

## 验证及边界

- 全量测试：`.venv/Scripts/python.exe -m pytest -q`，**2937 passed in 620.26s**。
- `ruff check src main.py`：通过。
- `ruff format --check src main.py`：155 个文件已符合格式。
- `pyright`：0 errors、0 warnings、0 informations。
- 本轮三项复现均可重复；脚本为 `docs/verification/term_guidance_review_2026_12_07_r4/reproduce_findings.py`，输出为同目录 `results.jsonl`。书籍文件和数据库写入均位于临时目录。UI 方法通过轻量替身调用；复现没有运行 Tk 交互或在线模型请求。
- 已阅读两份指定基准脚本及当前预算解释，本轮未重跑十万行性能基准。固定耗时已调整为观测参考，不据此认定功能缺陷。
- 当前 `storage_preview` 发布门控属于文档规定的阶段安排，不列为缺陷。本轮结果不代替完整 GUI、在线协议或生产保存频率验收。

现有测试全绿未覆盖上述三个组合场景，不能据此认定全部规范验收完成。本轮仅新增审核报告与复现证据，业务修复待用户选择。
