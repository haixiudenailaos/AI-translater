# LightNovelTranslator 1.6.6

## Highlights

- 新增「质检中心」：整书本地质检报告按错误、警告、待核分组，可逐条定位原文与译文、忽略或确认问题；编辑、批次写回与术语规则变化后自动增量复检，保留筛选与位置。定向重译只发送用户确认的行，人工译文不会被覆盖。
- 新增费用预估与用量账本：翻译前给出预计 Token 与费用（含模型价格、缓存命中、长上下文、选区和动态术语），每本书记录逐请求用量与实测金额，支持可选预算上限；在无法计量或超出上限时停止派发，避免无提示的超额花费。
- 图片翻译增强：逐图记录处理身份与结果，支持中断后续跑、失败子集重试、OCR 与生成费用分项记账；新增图片译文对照预览窗口，可查看原图、采用版本与恢复原图，失败结果单独重试。
- 新增系列术语库：可新建系列并把多卷加入同一系列，跨卷继承术语规则并支持按书覆盖，提供影响分析与冲突提示，规则变更可撤销。
- 修复 Windows 下 SVG 图片输入转换失败（缺少可加载的 Cairo 动态库）的问题，Windows 改用 `resvg-py` 渲染 SVG 并同步依赖声明、哈希锁与打包配置，其他平台仍使用 CairoSVG。
- 启动与打包优化：延迟加载仅启动期使用的模块，Windows 默认构建单文件便携版，并按需可选生成快速启动的目录版。

## Downloads

- Windows 单文件便携版 `LightNovelTranslator-1.6.6-Windows-x64.exe`
- macOS: `LightNovelTranslator-1.6.6-macOS.app.zip`

## 参考文档

- [四组新增功能验收记录](FULL_GUIDE_ACCEPTANCE_2026-12-15.md)
- [质检中心验收记录](QUALITY_ACCEPTANCE_2026-12-15.md)
- [后续功能开发指南](AI_DEVELOPMENT_GUIDE_QUALITY_COST_IMAGES_SERIES.md)
