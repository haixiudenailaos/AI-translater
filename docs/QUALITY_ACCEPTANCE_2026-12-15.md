# 质检中心验收记录 · 2026-12-15

根据[开发指南第 2 节](AI_DEVELOPMENT_GUIDE_QUALITY_COST_IMAGES_SERIES.md#quality)，本次核对当前工作区中可运行的 Q1 本地质检与 Q2 处理状态、增量复检。修复后 73 项定向测试通过，未运行全仓测试。使用合成文本、真实 Tk 控件、模拟主表和临时 SQLite 数据库，无真实书稿、生产数据迁移或付费模型调用。

## 验收结论

| 编号 | 结果 | 本次验证内容 |
|---|---|---|
| Q01 | 通过 | 数字与内部标记可同属一行。忽略数字仍显示标记 |
| Q02 | 通过 | 仅词形待核可查看与定位，不产生正文错误高亮。俄语自动匹配保留待核语义 |
| Q03 | 通过 | 重复运行检查时正文按文档顺序显示，清空报告后无残留问题行 |
| Q04 | 通过 | 改写重复组首行、撤销后重新计算引用与忽略证据。随机编辑序列与完整本地复检对照 |
| Q05、Q06 | 未验收 | 当前代码中未找到 Q3 质检定向重译的预览、派发与费用归属。普通翻译批次写回不替代这两项验证 |
| Q07 | 通过 | 乱序完成只接纳最新结果。取消、切书与重开窗口不会恢复旧报告的写权限 |
| Q08 | 通过 | 空白书稿、未打开书籍和本地检查路径。未配置付费提供商 |

当前工作区也未找到指南中 C1–C3 的价格、费用账本和限额，I1–I3 的逐图恢复、重试和预览，以及 S1–S3 的系列术语继承实现。已有 Token 预估、图片结果统计和全局或本书术语功能不覆盖这些验收条件。建议下一阶段先验收 C1，再接入 Q3。

## 修复与回归检查

- [报告与后台任务](../src/application/quality_session.py)和[检测器](../src/application/quality_review.py)分开处理正文和规则导出权限。只导出正文时去掉含术语译名的提示，只导出规则时限制证据字段。检查器分批让出执行时间，生成证据期间也响应取消。复用同语言匹配器，并在创建报告时统计，减少界面重复遍历。
- [主窗口](../src/ui/main_window.py)接收结果前核对任务、书籍、会话、文档版本、语言与规则摘要。术语读取失败可以重试。编辑、批次写入、标注语言与规则变化触发本地复检，自动刷新保留用户筛选和位置。
- [质检窗口](../src/ui/quality_window.py)可恢复最后一条被忽略或确认的问题。修复长书名遮挡按钮、分批插入后抢回选择以及取消后重开窗口状态丢失。通过 Tk 缩放参数模拟 100%、150%、200%，在 980×680 和 720×520 下检查主要控件可见性。未做不同物理显示器的系统级 DPI 验证。
- [处理状态库](../src/infrastructure/review_store.py)和内存存储保留撤销前版本号，再次处理同一证据不会复用旧写入凭证。数据库操作移到后台。模拟延迟写入、切换书籍和其他窗口冲突，验证只刷新原会话且冲突时读取最新选择。

## 性能观察

Windows、项目虚拟环境 Python 3.14.5。两个规模分别启动独立进程，使用同一进程内的首次和再次检查。每行原文为 `Text paragraph {i}`，译文为空，每行产生一项漏译。主表用替身，质检窗口使用隐藏的真实 Tk 控件，计时包含快照、后台检查和结果列表插入。首批按首批记录插入且报告可用计，总计到分批插入结束。心跳间隔 50 ms，额外延迟为实际间隔减 50 ms，最小记零。内存为进程累计峰值工作集。

| 行数 | 轮次 | 首批 ms | 总计 ms | 心跳额外延迟 P95 ms | 最大 ms | 峰值 MiB |
|---:|---|---:|---:|---:|---:|---:|
| 10,000 | 首次 | 501 | 727 | 17 | 22 | 89.0 |
| 10,000 | 再次 | 475 | 708 | 33 | 48 | 101.8 |
| 50,000 | 首次 | 2465 | 3690 | 51 | 113 | 220.7 |
| 50,000 | 再次 | 2653 | 3753 | 31 | 217 | 283.7 |

这四次观察的 P95 均低于指南建议的 100 ms。5 万行再次检查时仍有 217 ms 的单次延迟，后续可优先减少一次性删除旧表格行的开销。数据不包含真实 EPUB 导入、主表重排和可见窗口绘制，未覆盖超大术语表，不用于承诺实际书稿的完成时间。

## 复现定向测试

从仓库根目录使用 PowerShell 运行。Tk 用例需要可用的桌面显示环境。本次无跳过。以下六个源码文件的 Pyright 检查为零错误、零警告。相关文件的 Ruff 检查与 Git 空白检查均通过。

```powershell
$cases = @(
    "tests/test_quality_session.py"
    "tests/test_quality_incremental.py"
    "tests/test_quality_window.py"
    "tests/test_review_store.py"
    "tests/test_main_window_filter_order.py"
    "tests/test_target_language_glossary.py::test_info_only_quality_review_does_not_highlight_error_rows"
    "tests/test_preflight_quality_usage.py::test_quality_review_detects_deterministic_line_level_issues"
    "tests/test_term_consistency_planning.py::test_annotate_language_only_unknown_by_default"
    "tests/test_term_consistency_planning.py::test_annotate_language_revision_conflict_and_restore"
    "tests/test_term_review_repairs_2026_12_05.py::test_deferred_rule_repair_cannot_reauthorize_after_stop"
    "tests/test_p0_2_streaming_preview.py::test_full_streaming_preview_does_not_write_to_document"
    "tests/test_p0_2_streaming_preview.py::test_full_batch_completed_writes_to_document_and_schedules_save"
    "tests/test_p0_2_streaming_preview.py::test_full_batch_completed_partial_commit_keeps_uncommitted_in_preview"
)
.\.venv\Scripts\python.exe -B -X utf8 -m pytest -q -p no:cacheprovider @cases
.\.venv\Scripts\pyright.exe src/ui/main_window.py src/ui/quality_window.py src/application/quality_session.py src/application/quality_review.py src/infrastructure/review_store.py src/ui/translation_controller.py
.\.venv\Scripts\ruff.exe check src/ui/main_window.py src/ui/quality_window.py src/application/quality_session.py src/application/quality_review.py src/infrastructure/review_store.py src/ui/translation_controller.py tests/test_quality_session.py tests/test_quality_incremental.py tests/test_quality_window.py tests/test_review_store.py tests/test_main_window_filter_order.py
git diff --check
```

## 兼容与回退

原 V1 处理记录表保持原格式。首次新增或撤销记录时，在同一事务中按需创建辅助表 `review_removed_revision`，仅保存记录键和上次版本号。已撤销项不会重新出现在已处理列表。未对用户的真实数据库执行迁移。回退前关闭所有窗口并一致性备份 `books_dir/review`，保留 SQLite 的配套文件。旧版可以读取原表，但不会维护撤销版本，避免新旧版本同时写同一本书。回退程序无需清空书库或改动正文。
