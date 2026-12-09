# 自动术语全流程（2026-12-08）

## 用户行为

- 主窗口勾选「AI自动保持术语一致」，立即后台执行：识别书籍主要语言 → 分批提取原文术语并生成设置中的目标语言译名 → 校验并原子保存本书术语 → 自动检查和同步一致性。
- 导入前勾选会在导入后自动执行，包括打开已经登记的书籍。未配置 API 时保留启用状态，保存设置后自动开始。
- 自动术语表是查看结果、修改规则和设置的详情入口，不是任务启动前置步骤；关闭详情不取消主窗口任务。
- 点击翻译时术语尚未就绪，会等待建表完成后自动继续本次翻译。取消勾选、停止同步、切书、关闭主窗口会撤销待执行工作，丢弃迟到结果。
- 修改目标语言会取消旧任务并开始新语言任务。按原文指纹与目标语言保存整书扫描完成记录；即便没有提取到术语，也不重复扫描。
- 已有译法保留；原文或语言变化后的结果不会误写。当前完整扫描尚未完成时不发布部分表格。
- 正文正常保存后自动继续必要的一致性同步。既有人工行权限、用户例外、历史待核和失败尝试记录继续生效。
- 自动识别与必要重译使用已配置的 API；异常会显示原因，可重新勾选或在详情中重试。

## 实现

- `src/ui/automatic_glossary_flow.py`：主窗口拥有任务、取消事件、线程消息、语言/书籍身份校验和待继续的翻译动作。后台线程仅操作冻结数据，通过 Tk 定时器回到 UI 线程。
- `src/application/automatic_glossary.py`：全书源语言识别、分批术语提取、目标语言协议校验、保留现有绑定及保存完成记录。
- `BookGlossaryDocument.automatic_glossary_scans`：可选的语言→原文指纹元数据，和规则同文件、同次变更提交；旧文件缺失该字段时兼容读取。
- 术语发布复用 `BookStateMutation` / `prepare_rule_transition`，同步复用现有观察、计划、修补、稀疏重译和保存流程。

## 验证与交付

使用真实 Tk 控件、隔离临时书籍和模拟模型响应验证；没有向付费 API 发送测试内容。

- `build/one-click-final-targeted-tests.log`：112 项自动流程、控件、语言、翻译预检及超长上下文回归通过。
- `build/one-click-regression-tests.log`：230 项书籍词表、语言隔离、启动、主题、规划、接受性和撤销回归通过。
- `build/one-click-resume-tests.log`：最终恢复联动调整后 53 项自动流程和控件测试通过（含新增重新打开恢复测试）。
- `build/one-click-reopen-regression-tests.log`：51 项重新打开、容量暂停、旧版检查及审查回归通过。
- 以上共覆盖 394 项不同测试。类型检查 0 errors、0 warnings；Ruff 与 diff 检查通过。
- `build/one-click-pyright-final.log`：最终类型检查。
- `build/one-click-package-final.log`：最终 PyInstaller 打包。
- `build/one-click-exe-smoke.log`：成品启动检查。

输出：`dist/automatic-terms-one-click-20261208/LightNovelTranslatorV1.6.5.exe`，旁附构建记录及 SHA256。
