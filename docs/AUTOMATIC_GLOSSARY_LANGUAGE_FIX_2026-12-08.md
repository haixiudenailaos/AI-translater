# 自动术语语言修复（2026-12-08）

## 行为

- 自动术语表新增“AI识别并填充”和“停止识别”。已开启本书一致性、且当前目标语言的本书术语表为空时，打开窗口自动开始识别；在设置页开启一致性也会触发空表填充。已有表格可点击按钮补充。
- AI 从全书不同位置的原文样本识别正文主要语言，再分批分析原文。原文术语必须逐字存在于对应原文片段；模型不得先翻译或改写原文术语。
- 译文使用发起任务时用户设置的目标语言，绑定到对应语言的规则。自动术语表只展示当前设置语言，目标语言字段只读，避免手动填成另一种语言。
- 结果经校验后通过现有本书原子变更流程保存，复用规则版本和同步通知。已有本书/全局译法作为上下文；不覆盖已有语言绑定。AI 填充的规则直接用于后续术语一致性，可在编辑区修订。
- 取消、关闭、主要语言无法判断、协议错误、原文不匹配、目标语言或书籍内容变更均不发布本次结果。界面显示失败原因并可重试。
- 无 API 配置时显示提示，不初始化引擎。识别复用用户配置模型的独立辅助请求，不使用正文缓存或正文停止标记。

## 验证

- `build/automatic-language-tests.log`：195 项相关测试通过。
- `build/automatic-language-final-controls.log`：最后界面联动调整后 50 项专项测试通过。
- `build/automatic-language-domain-final.log`：最终补充实体版本递增校验后 18 项领域测试通过。
- `build/automatic-language-pyright.log`：0 errors、0 warnings；Ruff、格式与 diff 检查通过。
- 模拟模型响应覆盖日文→英文、俄文、简体中文、泰文；验证整书采样、请求目标语言、原文出现校验、无效响应、跨批复用译名、保留人工结果、取消和上下文变更。
- 真实 Tk 界面和存储验证日文原文→俄语译名自动填充、保存和重新打开不重复请求。使用隔离临时数据和确定性模拟模型，未向真实 API 发送测试书籍、未使用个人凭据。
- 桌面显示检查确认表格中的日文原文、俄语译名与 `ru` 目标语言完整展示。验证脚本：`docs/verification/term_sync_ui_2026_12_08/automatic_preview.py`。

输出：`dist/automatic-terms-language-20261208/LightNovelTranslatorV1.6.5.exe`。
最终打包日志：`build/automatic-language-package-final.log`。成品旁附构建信息及 SHA256。
最终 EXE 执行 `--packaged-smoke-test` 通过（退出码 0），见 `build/automatic-language-exe-smoke.log`。
