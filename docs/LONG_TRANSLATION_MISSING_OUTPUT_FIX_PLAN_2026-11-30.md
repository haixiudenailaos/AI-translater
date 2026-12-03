# 超长翻译大范围缺失修复说明与实施任务

日期：2026-11-30。适用项目：`C:\Users\Administrator\Desktop\AI-translater-1.6`，当前源码版本 1.6.4。

本文保留原始排查与实施方案，并已按后续授权完成源码修复。第 2～10 节描述修复前的问题及设计约束，原行号仅用于定位；本次实际落地范围、恢复边界与验证结果见第 11 节。

## 1. 结论及目标

修复方向成立，但不能仅增加请求参数或提高自动补译次数。必须把模型能力、批次预算、请求输出上限、响应完整性、补译编排与缓存提交串起来。

目标：主界面和队列的超长翻译发生输出截断或漏行后，保留可信译文，自动缩小待译批次并补齐；只在取消、不可重试错误或持续无进展后结束为部分完成。不得把残缺内容缓存为成功结果，不得因为所有行“非空”就把被截断的最后半句视为完成。

保持普通翻译、小模型逐行翻译、人工修改保护、稀疏行绝对索引、共享并发限流及检查点恢复等既有语义。无需更换 UI 框架或重构无关功能。

## 2. 已确认的问题与证据

| 问题 | 源码位置 | 实际行为 |
| --- | --- | --- |
| 输出预算未落实到请求 | `src/api/base_api.py:584`；`src/core/translator.py:1458` | 流式请求未传输出上限；规划产生的 `output_budget_tokens` 没有进入请求。非流式 `_direct_translate` 也没有对应参数。 |
| 输出能力未知 | `src/application/context_budget.py:56` | `max_output_tokens` 缺失时返回 `None`；现用 API 配置没有声明该字段。不能从总上下文推导单次输出上限。 |
| 即使配置输出能力，约束仍不正确 | `src/application/context_budget.py:151`；`src/application/batch_planner.py:170` 附近 | 当前把总批次额度收紧到 `输出上限 + 安全余量`，但规划器只检查输入加预计输出是否落在总预算内，没有直接检查预计输出是否超过输出上限。 |
| 主界面自动补译最多 40 行 | `src/ui/translation_controller.py:54,1430,1482,1630` | `MAX_MISSING_CHECK_ROUNDS = 2`，每轮只取 20 行；成功也消耗轮数，仍有缺失时也会停。 |
| 队列不自动补漏 | `src/core/queue_scheduler.py:496,1848,1942` 附近 | PARTIAL 结果写回后标记批次完成；待发送和在途批次耗尽，就进入 PARTIAL 终态，没有安排失败行补译。 |
| 提前缓存残缺响应 | `src/api/base_api.py:820`；`src/core/translator.py:1528` | API 返回非空就缓存，之后翻译层才校验完整性；缓存命中直接回放。 |
| 截断行的完成标记不可靠 | `src/core/translator.py:1537`；`src/core/queue_scheduler.py:1878` | 截断时如果有其他缺失行，已返回的最后半句未必列入失败；队列又把非空译文加入 `completed_indices`，可能导致以后跳过不可信行。 |

注意：`translator.py` 中“PARTIAL 不写入成功缓存”的注释不能证明实际行为，缓存已经在下层写入。

### 2.1 已完成的本地验证

均使用模拟 API，未向真实翻译服务发起付费请求：

1. 300 行只返回前 30 行并标记 `finish_reason=length`：引擎只发送一次请求，返回 270 行失败；真实队列调度流程也只发送一次请求并进入 PARTIAL。
2. 100 行为空，每次补译都成功：主界面只补完 40 行，仍剩 60 行。
3. 相同的残缺请求调用两次：底层只请求一次，第二次复用残缺缓存。
4. 纯规划复现：总上下文 1,048,576、声明输出上限 8,192；输入为 300 行、每行 400 个 ASCII `x`。首批预计输入 11,639、预计输出 17,459，超过声明的 8,192 上限。这里的 8,192 只是测试输入，不是模型能力断言。
5. 原有 `test_long_context_translation.py`、`test_long_context_queue.py`、`test_long_context_boundaries.py` 合计 78 项测试通过。这说明旧测试没有覆盖完整的缺失恢复目标，不能作为修复验收的全部依据。

2026-11-30 的应用日志有超长队列启动记录，但缺少逐批 `finish_reason`、实际请求上限及缺失统计，无法证明用户每一次缺失的具体触发原因。不要把所有历史缺失都断言为输出截断。

## 3. 能力与预算：必须配套修改

### 3.1 区分四个值

- `C`：本次有效总上下文预算，仍受用户预算及模型容量约束。
- `M`：当前服务商、接口、模型及运行模式支持的单次最大输出能力。
- `E`：根据原文估算的本批输出需求；这是估算，不能当作真实上限。
- `R`：最终发送给接口的输出额度；服务商省略参数时的默认额度也不等于 `M`。

把 `max_output_tokens` 保留为应用侧模型能力字段；它与 HTTP 字段 `max_tokens` 不同。接口可能使用其他输出参数名称，应由 provider 适配层映射，不能向所有兼容接口盲发同一字段。

能力来源优先考虑用户明确配置及经官方文档核实的、精确匹配服务商端点/模型/模式的能力配置。记录来源和核验日期。未知时保持“未知”，可采用明确标注的保守请求策略与拆批恢复，但不得编造 `provider_default_output_cap` 并当成模型事实，也不得用大上下文值代替输出能力。

### 3.2 修正规划约束

已知输出能力时，每个批次必须同时满足：

```text
estimated_input + planned_request_output + safety_margin <= C
estimated_output_with_headroom <= planned_request_output
planned_request_output <= M
estimated_input <= provider_input_limit（存在时）
```

若实施时暂时令 `planned_request_output = estimated_output_with_headroom`，则至少显式检查 `E <= M` 及 `I + E + S <= C`。预计需求超过 M，必须在规划阶段拆批，不能通过 `min(E, M)` 截小请求值来假装该批可发送。

当前 `batch_budget_tokens = min(C-S, M+S)` 的间接约束不成立，须替换；不要只增加预设字段并沿用原公式。为短文本设置的输出预留下限（当前 4096）也不能被当作模型的最小能力：若模型输出上限小于该值，应让预留策略适配，或报告真正不能容纳的源行，避免把所有短文本错误拒绝。

E 不够准确的问题通过合理余量、预算内的 R、真实 usage 观测及拆批恢复共同解决。没有任何固定的 1.5 倍可以保证所有语言方向完整。首轮修复可保留估算基线并补恢复能力，不必立即上线不稳定的自适应算法。

### 3.3 配置、预设和运行快照一起打通

涉及 `src/config/config_manager.py`、`src/config/translation_profile.py`、`src/ui/settings_window.py` 及模型/运行快照相关类型：

- 支持输出能力字段的规范化、编辑、保存、加载、切换和运行时传递。严格拒绝布尔值、负数、小数等非法输入，兼容缺字段的旧配置。
- `save_api_and_model_preset` 当前只显式接收上下文容量等字段；只给示例 JSON 加字段不够，保存预设时会丢失新增能力。
- 切换到没有能力值的模型/端点时，清除上一个模型的能力，避免错误沿用。
- 不要把旧的全局 `max_tokens` 配置原样复活；保留“能力配置”与“每批请求选项”的区别。
- 本次能力、预算及请求额度取不可变快照。运行过程中修改设置不应改变已派发批次。
- 若队列重启恢复需要能力信息，更新快照序列化并兼容旧项目；不能要求用户删除旧项目才能继续。

## 4. 缓存：由完整性判断方批准提交

建议让 `translate_stream_enhanced` 负责请求与合格缓存回放，移除其“非空即缓存”的自动提交行为。翻译层确认本批成功之后，调用公开的缓存提交接口；缓存存储实现仍可留在 API/缓存组件中，不必让翻译引擎直接操作缓存内部字段。

完整性门槛至少包括：行号/数量可接受、所有必需行成功、没有确定截断或未解决的可疑尾行、未取消。HTTP 200、非空字符串及单纯行数对齐都不够。

同时处理：

1. 升级缓存验证版本/键命名空间，跳过旧的未验证缓存。仅停止写入不能修复已经持久化的残缺缓存。
2. 对旧缓存或无法确认验证版本的命中结果，校验失败时应失效并发起真实请求，不能永远回放同一结果。不要无差别删除用户所有缓存。
3. 缓存命中必须附带明确的本次元数据，不能继承线程上次网络请求的 `finish_reason` 或 usage；可通过统一请求结果对象实现。
4. 缓存键覆盖模型、provider/端点语义、目标语言、提示词/术语、行协议与验证版本。结果恢复后不得把多个子请求直接拼成伪造的原始模型响应缓存。
5. 检查非流式和其他缓存调用入口。若继续保留通用 `translate_with_cache` 等自动缓存方法，不得让文档翻译绕过完整性门槛调用它们。

## 5. 建立共用的缺失恢复策略

### 5.1 共用策略，不制造第二层调度器

建议在 application 层提供与 Tk、队列线程和 API 实例无关的恢复策略。它接收源行、绝对行索引、可信结果、失败/不可信索引、预算、尝试状态和取消信号；输出本次可以接受的结果以及下一组待执行子批次。

主界面引擎与队列都复用同一策略。队列实际请求继续由现有 Coordinator + Executor 派发，并经过共享 ProviderLimiter。不要在队列持有状态锁时同步执行完整补译入口，也不要在 worker 里再起一组不受控的线程池。

统一入口可以设计为可注入执行器的编排，但必须保持只有一个调度所有者；不要让引擎、主界面查漏、队列各自独立重复补同一组失败行。

### 5.2 响应校验与可信结果

- 通过明确行号确认对齐；重复、越界、缺失标记须有可测试的处理。当前用任意无标记行填充缺失位置可能掩盖错位，对已出现行号协议破坏的响应应谨慎处理，不能把解释文字当作成功译文。
- `finish_reason=length` 是明确恢复信号。除缺失行外，最后一个可能被截断的非空译文行也应进入不可信集合；即使所有行号都有内容，也不能认定最后半句完成。
- 其他已验证完整的行可保留，不必每次把整批全部重译；无法可靠定位影响范围时，扩大不可信范围并拆批恢复。
- 队列不得仅因译文非空就加入 `completed_indices`。成功、失败、人工编辑保护集合必须保持一致；恢复后移除对应旧失败标记。
- 主界面查漏须支持失败/不可信索引，不得只扫描空字符串，否则非空的半句永远不会被补译。

### 5.3 拆批与停止规则

1. 截断或大比例缺行时，对待恢复索引按顺序拆为两部分，分别重新按预算规划；少量稀疏漏行可直接规划较小补译批次。
2. 优先恢复失败或不可信行，保留可信成功行和人工修改。
3. 二分深度达到明确上限后可退为逐行。单行仍超过预算时，返回可定位错误；若另行实现句段切分，必须保留原行映射并单独验收，不能随意裁掉源文。
4. 以同一批待恢复行的成功推进衡量“无进展”。连续两次为零才停止，是合理起点；成功完成一组 20 行不应消耗整个文档的失败额度。
5. 无进展计数应在当前拆分策略内判断；从大批缩小到单行的策略推进不能被全局“两轮零进展”提前掐断。为单行/未解决索引设置有限尝试次数，防止前面永久失败的 20 行长期挡住后面可成功的行。
6. 计数需基于新增可信行或不可信集合减少，重复收到同一结果不算进展。保留明确的总请求/时间保护，默认值有解释且不会等价于“全篇最多补40行”。
7. HTTP 429、网络退避继续由现有 API/共享限流负责；不要因为一次限流就二分原文。鉴权、余额、模型不可用及内容拒绝按错误类别处理，不能对所有错误递归重试。
8. 用户暂停/停止应在子批次边界及网络层及时生效。队列恢复任务延续 attempt_id 校验，旧 attempt 的结果不得写回。

## 6. 主界面与队列接线

### 6.1 主界面

替换 `_missing_check_rounds` 的全局固定次数语义。补译应继承本次运行的上下文政策与能力快照，经统一预算算法安排；不要无条件切换 `translate_fast_mode` 丢失超长模式语义。

自动恢复期间保持运行态与取消入口，完成状态区分“请求已处理”“正在补译”“全部可信完成”“剩余失败”。不得在存在待恢复行时显示最终 100% 完成并允许第二个运行重叠启动。所有视图和文档更新仍经过原事件邮箱及主线程写回流程。

### 6.2 队列

在 `_apply_outcome` / `_check_task_completion_locked` 对应状态转换处，先接受可信结果，并将需要恢复的索引按共用策略形成新 BatchJob，再考虑终态。确保：

- 子批次 ID 不与已完成/在途批次冲突，绝对 source_indices 保持正确。
- pending/in_flight/恢复待处理集合全部耗尽后才 finalizing。
- 保持其他任务的公平调度；每次真实请求仍消耗共享许可及 RPM/TPM。
- 同一行多次尝试不重复累计成功行或让进度超过 100%；`failed_indices` 与 `completed_indices` 无矛盾。
- 已保存的可信译文、失败状态与恢复边界可被检查点续接；暂停/恢复不丢失待补行。
- `BatchOutcome` 传递截断、结束原因、请求额度、usage 等所需结构信息。不要只保留 error_message，丢失恢复依据。

## 7. 请求元数据、usage 与日志

为每次调用返回或提供隔离的元数据：是否网络/缓存、provider/model、计划额度、实际发送额度、finish_reason、usage（可缺失）、请求完成/中断状态。避免不同线程、重试尝试、缓存命中和非流式调用之间串值。

流式 usage：在 provider 支持时请求 `stream_options.include_usage`，同时兼容 usage 在空 choices 块或末尾 choices 块中的实现；先独立解析 usage，再处理 choices，不能只在 `if choices` 内读取。非流式响应也要采集 finish_reason 与 usage。只在有依据的兼容性拒绝时降级不支持的可选参数，禁止无限重发或吞掉其他 HTTP 400。

`completion_tokens` 达到本次请求额度可标记“疑似触顶”，结合 finish_reason 和行完整性决定恢复；不要单凭相等就宣告确定截断。恰好正常结束也可能用满额度，不同服务商的推理 token 统计口径也不完全相同。usage 缺失时不能当作 0 或成功依据，stream 中断时也可能没有最终统计。

逐批日志至少包含：run/task/attempt/batch 标识、行数及绝对索引范围（稀疏时避免伪称连续）、恢复深度、估算输入/输出、声明输出能力、实际请求输出额度、finish_reason、真实 usage 或 unknown、缺失与不可信行数、新增成功数、耗时及下一步动作。禁止写 API Key、完整原文或完整译文。

首轮收集语言方向、估算/真实输出比值以便校准。后续若引入自适应，按 provider/模型/方向隔离、设置上下界与最少样本数，且不能让并发中的批次读写同一可变预算。

## 8. 官方资料核验与数值使用约束

本节依据 2026-11-30 的用户复核记录修订。实现采用的是**单次最大输出能力**；省略请求参数时的默认额度另行核实。参考页面如下，本次仅修订文档，未重新抓取网页：

```text
https://api-docs.deepseek.com/api/create-chat-completion
https://api-docs.deepseek.com/quick_start/pricing
https://api-docs.deepseek.com/guides/thinking_mode
```

| 概念 | 可复核依据与数值归因 | 在代码中的用途 |
| --- | --- | --- |
| 最大输出能力 | 定价页 Model Details 的 MAX OUTPUT 为 384K；**393,216 是本项目按 `384 × 1024` 换算的请求封顶值，不是接口页原文**。用户本轮复核的中英文接口页均只将取值范围与默认值指向定价页。 | `resolve_model_max_output_tokens` 的能力回退/封顶值为 **393,216**，适用范围见“模型与端点范围”行；每批仍按估算需求和剩余上下文决定请求额度。 |
| 省略参数的默认额度 | 用户本轮在可访问的接口页、定价页及思考指南中均未见默认额度数字。8K / 64K / 128K 仅保留为此前排查的历史观察，当前无法独立复现，不作为已核实事实。 | 上述默认额度数字**未进入代码、不参与任何判定**；不据此推导未知服务商或模型的输出能力。 |
| 模型与端点范围 | 定价页列出 `deepseek-flash` 和 `deepseek-v4-pro`，并说明接受历史名 `deepseek-v4-flash`。 | 仅当 hostname 为 `api.deepseek.com`、provider 为 `deepseek`、model 为上述三者之一时自动回退；第三方代理及未知模型不继承该值。 |
| 思考模式 | 思考指南说明切换参数与默认思考行为；它不是本次最大输出能力数值的来源。 | 不用思考指南是否出现默认输出数字来验证能力常量。 |

能力值来源与核验日期保存在 `src/application/context_budget.py` 的注释中；专项测试使用字面值 `393216` 精确断言三种模型、较小配置保留和超大配置封顶，避免仅断言非空或直接复用实现常量而漏掉数值误改。官方文档会更新，维护者应重新核验上述来源与适用范围，再同步修改代码、测试和本文。实际请求额度由本批估算需求决定，并接受输出能力及剩余上下文约束。

## 9. 必须补充的验收测试

优先使用模拟 HTTP/SSE 与真实引擎/Coordinator 路径，不需要真实 API Key 或付费调用。测试结果要证明最终行为，不能只断言参数存在。

| 范围 | 场景与预期 |
| --- | --- |
| 能力配置 | 保存、重载、切换预设后能力不丢失；旧配置可加载；未知模型不继承上一模型能力；非法值被拒绝。 |
| 预算约束 | 不同总上下文/安全余量/输出能力下每批满足独立输出约束；加入本文件 1M/8192 反例，其中 **8192 是合成约束用例，不代表任何模型事实**；低于4096的可用能力下短文本不被无理由全部拒绝。 |
| 请求参数 | 主界面、队列、流式与非流式实际 HTTP 请求包含正确额度，且不超过能力与剩余上下文；兼容 provider 使用正确字段。 |
| 大量缺失恢复 | 300 行首次仅返回30行且第30行被截断，随后小批成功：自动最终补齐，可信前29行不反复覆盖，第30行重新翻译；100行缺失可补完，不在40行停止。 |
| 策略推进 | 大批零结果但二分后可成功，不被全局两轮限制过早停止；少数永久失败行不阻塞后面可成功行。 |
| 尾行截断 | 全部行号存在但最后半句且 length；前30行最后一行半句且后270行缺失；两者都恢复可疑尾行。 |
| 格式漏行 | stop 但有稀疏漏行、重复/越界标记、解释性无标记行；不错误填成成功，不写错绝对位置。 |
| 重复标记 | 同一有效行号重复出现时，该行判失败并进入补译，不取最后一个值；含未解决重复标记的响应不写入成功缓存，其他唯一标记的可信行保留。 |
| 有限重试 | 单行永久失败最终 PARTIAL 并显示索引与原因，次数有限；恢复期间已有可信行后发生鉴权/余额等不可重试错误，全文和补译路径均立即停止后续补译；保留 HTTP 状态码，不能依赖响应正文关键词；429遵守原退避。 |
| 补译进度 | 自动补译 PARTIAL/耗尽后按整份文档可信完成率显示，存在未完成行时不显示 100%，提示包含失败原因；全部补齐后显示 100%。 |
| 缓存 | PARTIAL/截断/取消不提交；旧残缺缓存不再命中；成功响应可命中；命中不继承上次 length/usage；修复后的子批成功缓存可复用。 |
| usage | 正常 finish_reason、缺失 usage、choices为空的usage块、choices非空的末尾usage块均可解析；completion恰等额度但正常完整结束不产生无穷重试。 |
| 调度与持久化 | 补译仍遵守共享并发、RPM/TPM、公平性；暂停、停止、重启、旧attempt回调及检查点恢复正确；无重复计数。 |
| 原有行为 | 普通、小模型逐行、人工编辑保护、已有译文续翻、非连续绝对索引及1000以上行号保持兼容。 |

现有测试入口：`tests/test_long_context_translation.py`、`test_long_context_queue.py`、`test_long_context_boundaries.py`、`test_long_context_controller.py`、`test_persistent_smart_cache.py`、`test_queue_concurrency_invariants.py`、`test_queue_lifecycle.py`、`test_translation_single_flight.py`。根据改动添加针对性用例，并运行项目要求的检查。

## 10. 建议实施顺序与交付标准

1. 补失败验收用例，明确可信行/不可信行与请求元数据契约。
2. 实施能力配置流转、独立输出约束、每批请求选项及 provider 映射。这三项是一个闭环，不能宣称互相独立、单改任何一项即可解决。
3. 实施校验后缓存提交、缓存版本迁移和命中元数据隔离；补齐尾行截断与对齐校验。
4. 实施共用恢复策略及有限重试，分别接入引擎与队列现有调度流程。
5. 移除主界面固定两轮的文档总额度，统一补译所有权并保持运行/取消状态正确。
6. 补 usage、逐批日志和回归验证。日志/元数据可提前随前几步加入以辅助调试。

交付时说明修改文件、能力数值来源、回退策略、恢复边界、测试命令与结果，以及尚不能确认的 provider 行为。对配置缺字段的现有用户也要生效，不能只在新建配置中通过。未经用户另行要求，不修改其真实 API 密钥、译文数据或清空其缓存目录，不发起真实付费翻译，不顺手发布或打包。

接手 AI 可直接按本文实施；若发现当前源码已有其他变更，先保留它们，再对照上述验收目标调整实现。

## 11. 本次实施记录（2026-11-30）

### 11.1 已完成的代码修复

1. **能力、规划与请求贯通**：支持可选 `max_output_tokens` 的配置及预设保存/加载、设置界面编辑、运行及项目快照。切换模型/端点不沿用旧能力，拒绝布尔值、非正整数及小数。规划器分别约束输入、总上下文和预计输出，修复原先间接收紧输入的公式；低于 4096 的输出能力仍能承载短文本。已知能力时，流式和非流式 HTTP 请求携带本批合法输出额度。`output_token_parameter` 默认为 `max_tokens`，也支持配置为 `max_completion_tokens`；此项目前没有 UI，需要编辑当前数据目录的 `config/api_config.json`（准确路径以 `ConfigManager.api_config_file` 为准），不能只改示例预设。
2. **未知能力兼容**：旧配置可继续使用。只有官方 `api.deepseek.com`、`deepseek` provider 和已核实的精确模型名使用官方能力回退；声明值仍受到官方最大值约束。其他服务商或代理未知时不猜测能力、不盲发超大输出额度，依靠有限拆批恢复。默认额度与模型最大能力分开处理。
3. **校验后缓存**：API 传输层不再自动缓存非空文档响应。引擎验证行号、必需行及截断尾行后才批准提交；校验失败的命中被失效。缓存升级到 `line-marker-v3-validated` 并加入端点，跳过历史未验证缓存。命中时重置 finish reason、usage 等线程元数据。
4. **共用恢复策略**：新增 `src/application/translation_recovery.py`。主界面引擎在现有 worker 中执行，队列由原 Coordinator 安排子任务，均只补失败或不可信行。保留可信译文、绝对行索引、人工编辑保护、attempt 隔离及原有共享限流，不创建嵌套线程池。
5. **截断与协议完整性**：`length` 和无正常结束信号的流式响应会让实际响应尾行重新待译，即使该行非空；乱序标记也按实际尾行定位。**重复标记的对外行为已从“取最后一个值”改为“该行判失败并重译”**，其他唯一标记的可信行仍保留；越界标记与解释行不会填补缺失行。空响应作为内容不完整处理，鉴权/网络错误与内容拆批区分。
6. **界面与队列状态**：删除每次仅取 20 行的补漏限制，旧界面回退一次提交全部缺失行并继承超长策略；连续无进展才消耗回退次数。引擎已耗尽恢复时不启动第二套重复循环。队列清除已恢复行的失败标记，重复尝试不重复累计完成数量，待恢复任务全部结束后再判定终态。
7. **观测**：逐批记录输入/输出估算、实际输出额度、finish reason、usage、缺行数及中断状态；队列额外记录 task/attempt/batch、恢复深度、索引边界及耗时。支持 usage 在空 choices 或末尾 choices 块返回；仅 hostname 为 `api.deepseek.com` 时默认发送 `stream_options.include_usage=true`。其他端点默认不发送，`stream_include_usage` 可显式设为 JSON 布尔值 `true` 或 `false` 覆盖；该配置也位于当前 `api_config.json`，没有 UI。usage 恰好等于额度、但正常 stop 且行完整时，不武断判定为截断。

### 11.2 恢复边界

- 优先二分剩余失败行；达到三层后退到逐行，每个单行最多再尝试两次。拆分属于策略推进，不会被文档级“两次零进展”提前终止；永久失败行最终保留明确失败索引，不阻塞其余行。
- **默认配置的能力仍未知**：默认 `siliconflow` / `api.siliconflow.cn` 没有自动能力回退，`max_output_tokens=None`，因此不会发送 `max_tokens` 或 `max_completion_tokens`，主要通过拆批补译恢复。若要在规划和请求阶段启用已知上限，应在“模型最大输出（token）”填写该服务商当前模型真实支持的值；也可使用已核验的官方 DeepSeek 配置。不可将官方 DeepSeek 的 393216 复制为 SiliconFlow 的能力。本轮没有替用户修改真实配置。对应专项测试：`test_default_provider_has_unknown_output_cap_and_omits_output_limit`。
- **缺少两种结束信号的代理仍受保守限制**：正常 EOF、非空译文或 usage 块不能证明尾行完整。代理既不返回非空 `finish_reason`、又不发送 `[DONE]` 时，尾行持续被视为不可信，单行补译次数耗尽后保留失败状态。本轮增加该代理场景的端到端测试与明确错误提示，未通过关闭校验将可能残缺的尾行当成成功。应修复代理协议或使用会提供结束信号的端点；仅缺其中一种但另一种正常时可成功。对应专项测试：`test_proxy_without_either_end_signal_stops_with_explicit_partial_error`、`test_proxy_with_either_end_signal_accepts_complete_rows`。
- **重复标记会触发额外补译**：过去取最后一个值，现在整行失败重译，可能增加请求数；若持续重复，最终保留失败索引，不缓存为成功。
- **旧常量名的新语义**：`MAX_MISSING_CHECK_ROUNDS=2` 与 `_missing_check_rounds` 为兼容保留名称，但只表示“连续无新增可信译文的查漏轮数”。成功推进会清零，和恢复策略中的单行尝试上限是两套不同计数；代码注释已明确，不可重新解释为整份文档最多补两批。
- 网络/HTTP 重试仍归传输层与原限流机制处理，不因 401 等错误安排内容二分。非流式文档请求也保留 HTTP 失败类别；明确的 `content_filter` 内容拒绝直接报错，避免误当空内容放大请求。
- 用户取消后停止后续补译，保留此前已经确认的译文。单行本身无法满足已知容量时报告预算错误，不裁剪原文；本轮没有新增句段拆分功能。
- 保留 1.5 倍估算基线，实际 usage 用于日志观测；本轮未引入自动学习倍率。无法仅凭语义检测模型未给结束信号但伪装完整的句子，不能承诺任何服务商都绝无漏译。
- 本轮未修改真实 API 密钥或译文文件，未清空缓存目录，未调用付费翻译服务，未打包发布。

### 11.3 回归验证

**本节历史用例基线：全量 1590 项、专项 41 项；最新结果见第 11.7 节。** 当时修复方全量实测为 1590 passed；用户随后复核为 1589 passed、1 项 Tk 初始化失败，相关 6 个文件独立复测 126 项全部通过。以下区分运行来源保留历史记录；该次仅修改文档，未重新运行代码测试。

新增 `tests/test_translation_output_recovery.py`，专项测试已从 32 项补充至 **41 项**，通过模拟 HTTP/SSE 和真实引擎/Coordinator 验证 300 行自动补齐、永久失败行隔离、非空截断尾行、乱序与越界标记、取消保留、校验后缓存、旧缓存隔离、usage、流式与非流式输出参数、鉴权失败和明确内容拒绝不拆批，以及配置/设置/预设兼容。本轮新增官方能力精确数值与封顶、默认服务商不发送未知额度、代理缺少全部/部分结束信号的行为验证。

验证命令：

```powershell
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/ruff.exe check .
.venv/Scripts/ruff.exe format --check .
.venv/Scripts/pyright.exe
git diff --check
```

验证记录分开保留，避免把不同运行的数字写成同一次实测：原交付全量 **1580 passed, 1 skipped**、专项 **32 passed**；用户复核报告全量 **1581 passed, 0 skipped，约 122 秒**。两次总数同为 1581；skip 可能受 Tk 等环境条件影响，不能为统一数字删除历史记录。测试使用模拟翻译服务，尚未进行真实服务端付费验证。

环境记录：一次全量运行中，原有术语表测试在 `tk.Tk()` 初始化时遇到 `init.tcl` 临时读取失败，未进入断言；该文件独立复测 19 项全部通过，随后串行全量复核得到上述通过结果。未为此修改业务逻辑、放宽断言或新增跳过条件。

**修复方上轮修订后的实测（2026-11-30）**：全量 **1590 passed, 0 skipped，123.79 秒**；专项 **41 passed，23.42 秒**。新增 9 项用例，因此不再沿用 1581 的总数。Ruff lint 全库通过，格式检查 **202 files already formatted**，Pyright **0 errors / 0 warnings / 0 informations**，`git diff --check` 通过。

**用户随后独立复核（2026-11-30，用户提供）**：专项 **41 passed，22.50 秒**；全量 **1589 passed, 1 failed，124.61 秒**，失败发生在 `tk init.tcl` 环境性读取阶段；Tk 相关 6 个文件独立复测 **126 项全部通过**。Pyright、Ruff lint / format 和 `git diff --check` 均与上述通过结果一致。该结果说明全量执行仍可能受 Tk 环境波动影响，不能将独立复测通过改写为该次全量零失败。

### 11.4 修改文件清单

相对本次超长缺译修复开始前的源码，共修改 **13 个已有源文件、3 个已有测试文件**，新增 **2 个 Python 文件与本文档**；合计 19 个文件。下表含先前修复及本轮复核修订，工作区未提交时以 `git status --short` 核验。

| 类型 | 文件 | 变更用途 |
| --- | --- | --- |
| 已有源码 | `src/api/base_api.py` | 每批输出额度、请求元数据、usage、校验后缓存接口与错误分类。 |
| 已有源码 | `src/application/batch_planner.py` | 独立输出能力及总上下文约束。 |
| 已有源码 | `src/application/context_budget.py` | 能力解析、官方数值来源、输出预算计算。 |
| 已有源码 | `src/config/config_manager.py` | 能力字段规范化、保存及预设流转。 |
| 已有源码 | `src/core/queue_scheduler.py` | 恢复子任务、可信写回、失败集合与日志。 |
| 已有源码 | `src/core/smart_cache.py` | 指定缓存项失效。 |
| 已有源码 | `src/core/translation_result.py` | 标记恢复已耗尽，防止重复补译循环。 |
| 已有源码 | `src/core/translator.py` | 请求额度、完整性校验、可信缓存提交、共用恢复执行与代理错误提示。 |
| 已有源码 | `src/domain/errors.py` | 区分内容不完整与网络/HTTP 失败。 |
| 已有源码 | `src/domain/project.py` | 输出能力的项目快照兼容。 |
| 已有源码 | `src/domain/translation_policy.py` | 预算值对象与策略版本。 |
| 已有源码 | `src/ui/settings_window.py` | 输出能力编辑、预设保存/加载及切换清理。 |
| 已有源码 | `src/ui/translation_controller.py` | 全量查漏、连续无进展判据及计数语义注释。 |
| 新增源码 | `src/application/translation_recovery.py` | 无线程、无网络的有界恢复策略。 |
| 已有测试 | `tests/test_context_budget.py` | 修正独立输出约束的旧断言。 |
| 已有测试 | `tests/test_long_context_boundaries.py` | 输出能力与总体预算边界断言。 |
| 已有测试 | `tests/test_long_context_translation.py` | 重复标记改为行失败的协议断言。 |
| 新增测试 | `tests/test_translation_output_recovery.py` | HTTP/SSE、引擎、队列及配置专项回归。 |
| 新增文档 | `docs/LONG_TRANSLATION_MISSING_OUTPUT_FIX_PLAN_2026-11-30.md` | 原始排查、约束、实施记录与复核结果。 |

### 11.5 验收复核与补充修复（2026-12-01）

本节保留上一轮修复方的执行记录。其“不可重试错误仍直接停止”和 PARTIAL 进度修复的覆盖范围，在后续独立验收中发现不足，补充修复与最新验证见第 11.6 节。

按第 9 节验收表对既有实现独立复核，确认主流程与既有 41 项专项用例通过，同时发现并修复四处与本文目标不一致之处：

1. **可重试传输错误被误报为“恢复已耗尽”**：`_recover_batch` 在已有可信行、随后遇到 5xx/网络错误时中止恢复，却返回 `recovery_exhausted=True`，主界面因此不再安排下一轮补译，与“只在取消、不可重试错误或持续无进展后结束”冲突。现改为返回 PARTIAL 且 `recovery_exhausted=False`，由既有错误分类决定是否重试；不可重试错误仍由 `_handle_full_translation_complete` 的动作项直接停止。
2. **空白缓存命中未失效**：缓存命中返回空/空白内容时会在完整性判定前抛出 `TranslationResponseIncomplete`，旧缓存因此可能在后续运行中反复回放。现确认本次元数据 `from_cache` 后调用失效接口，再发起真实请求。
3. **补译策略可能沿用上一次运行**：`_missing_context_policy` 仅在 `start_translation` 赋值，之后的“继续翻译/重新翻译”运行不会刷新，补译可能错误沿用上一次超长策略。现由 `_translate_worker` 按当前 run 的策略快照刷新（无策略的 run 重置为普通模式），并在控制器初始化时显式置空。
4. **存在未完成行时仍显示最终 100%**：主界面完成处理在 PARTIAL 时也把进度条设为 100。现按文档模型计算实际完成比例并封顶 99%，同时在“自动补译已结束”状态与提示中带上失败原因。

新增 11 项专项用例，覆盖：`stop` 稀疏漏行补译、全部行号存在但尾句截断、重复标记不缓存且只重译该行、缺失 usage、空白缓存失效后真实请求、恢复期间 5xx 不标记耗尽、队列稀疏绝对索引补译、主界面引擎端到端输出额度、官方端点默认 `include_usage`、补译策略随运行刷新、失败时进度不满 100%。专项用例由 41 项增至 **52 项**；全量总数由 1590 项增至 **1601 项**。

本轮修改文件：`src/core/translator.py`、`src/ui/translation_controller.py`、`tests/test_translation_output_recovery.py`（新增用例）及本文档；未新增源码文件，未改变第 8 节能力数值与回退范围，未修改真实密钥、译文或缓存目录。

验收命令与结果（2026-12-01，模拟服务）：

```powershell
.venv/Scripts/python.exe -m pytest -q tests/test_translation_output_recovery.py  # 52 passed
.venv/Scripts/python.exe -m pytest -q                              # 1600 passed；另 1 项 Tk 环境失败
# 按第 11.3 节既有做法拆分 Tk 相关文件（独立进程）：
.venv/Scripts/python.exe -m pytest -q --ignore=<8 个 Tk 文件>      # 1426 passed
# 8 个 Tk 文件逐个独立运行                                      # 175 passed
.venv/Scripts/ruff.exe check .                                     # All checks passed
.venv/Scripts/ruff.exe format --check .                            # 202 files already formatted
.venv/Scripts/pyright.exe                                          # 0 errors
git diff --check                                                   # 通过
```

全量收集数为 **1601**。本轮多次串行全量运行分别为：1597 passed / 0 failed（较早一次）、1600 passed + 1 skipped、1600 passed + 1 failed。唯一失败始终发生在全量进程中**首个** `tk.Tk()` 初始化读取 `init.tcl`/`tk.tcl`/`icons.tcl` 时（不同轮次落在 `test_p2_4_large_lists.py` 等文件），异常为 `_tkinter.TclError: couldn't read file ...: No error/no such file or directory`，不是断言失败；异常文件及全部 8 个 Tk 相关文件在独立进程中逐个复测均通过（175 passed），随后独立进程执行 `tk.Tk()` 也正常。为得到无环境波动的完整证据，将 8 个 Tk 文件从全量中拆出独立运行：非 Tk 子集 **1426 passed**，Tk 子集 **175 passed**，合计 **1601/1601** 全部通过。该现象与第 11.3 节记录的用户复核一致，属于既有 Tk/Tcl 安装环境波动，与本次修改无关；未因此修改业务逻辑、放宽断言或新增跳过条件。

### 11.6 独立验收后的边界修复（2026-12-01）

修复前独立运行：专项 **52 passed**，全量 **1600 passed、1 failed，135.18 秒**。失败为 `tests/test_ui_callback_mailbox.py::TestPumpErrorHandling::test_callback_exception_does_not_crash_pump` 的 `executed == [1, 3]` 断言，**不是 Tk 初始化错误**；该文件独立复测 27 项通过。不能用第 11.5 节的 Tk 环境结论解释这次断言失败，也不能将独立复测通过改写为那次全量零失败。

本轮修复如下：

1. **错误分类保留结构化状态**：`BatchTranslationResult.error_status_code` 从恢复批次、直接请求失败和小模型终止路径传递到运行结果及 UI。多个批次的错误汇总保留不可重试错误，避免其被后来的 5xx/漏行消息覆盖。全文与自动补译均对 PARTIAL 执行错误分类，401/403、余额不足、模型不存在等错误停止安排后续补译，并保留已有可信译文；408/425/429/5xx 等暂时性错误仍可按既有边界重试。其余 4xx 与 `content_filter` 拒绝也不自动重发。
2. **补译终态进度按文档计算**：补译中的批次进度最多显示 99%，完成处理按整份文档的可信译文比例重新计算；有缺失行时封顶 99%，全部补齐才显示 100%。耗尽提示带上失败原因，全文与补译共用完成比例计算方法。
3. **回调泵测试覆盖跨帧继续**：回调泵本来就在达到单帧 8ms 预算后将剩余回调延至下一帧。旧测试仅触发一帧就要求三个回调全部执行，容易受耗时影响失败。现最多推进三帧，仍严格断言执行顺序、异常计数和异常类型；增加强制每帧耗尽预算的参数化场景，验证异常后的回调不会在延迟执行时丢失。未修改回调泵业务实现，未增加跳过条件。

新增 17 项输出恢复专项用例（52 → 69），覆盖无特定错误正文关键词的 400/401/402/403/404/422、可重试的 408/425/429/503、`content_filter`、无状态码的鉴权错误、多个批次错误汇总、尚无可信行时失败的状态码，以及补译部分/全部完成的文档进度。回调泵新增 1 项参数化用例（27 → 28）。

本轮修改 7 个文件：`src/core/translation_result.py`、`src/core/translator.py`、`src/application/error_handling.py`、`src/ui/translation_controller.py`、`tests/test_translation_output_recovery.py`、`tests/test_ui_callback_mailbox.py` 及本文档。保留既有工作区其他改动；测试使用模拟 HTTP/SSE，未进行真实付费翻译。

**本节历史收集基线：全量 1619 项、输出恢复专项 69 项；后续队列修复见第 11.7 节。** 本轮验证结果：

| 命令 | 实际结果 |
| --- | --- |
| `.venv/Scripts/python.exe -m pytest tests/test_translation_output_recovery.py tests/test_ui_callback_mailbox.py tests/test_translation_actionable_errors.py -q` | **102 passed，47.80 秒**（69 项输出恢复、28 项回调泵、5 项错误交互）。 |
| `.venv/Scripts/python.exe -m pytest -q` | **1618 passed、1 skipped，147.07 秒**；没有断言失败，不能记录为 1619 passed。 |
| `.venv/Scripts/python.exe -m pytest tests/test_settings_form_validation.py -q -rs` | **38 passed、1 failed，4.53 秒**；失败发生在 `SettingsWindowValidationTests.test_form_validator_registered_for_all_spinboxes` 的 `tk.Tk()` 初始化阶段，`init.tcl` 读取失败，未进入业务断言。 |
| `.venv/Scripts/python.exe -m pytest tests/test_settings_form_validation.py::FormValidatorTests::test_clamp_field_handles_invalid_input -q -rs` | 独立进程 **1 passed，0.31 秒**。 |
| `.venv/Scripts/python.exe -m pytest tests/test_settings_form_validation.py::SettingsWindowValidationTests::test_form_validator_registered_for_all_spinboxes -q -rs` | 独立进程 **1 passed，0.58 秒**。 |
| `.venv/Scripts/ruff.exe check .` | All checks passed。 |
| `.venv/Scripts/ruff.exe format --check .` | 202 files already formatted。 |
| `.venv/Scripts/pyright.exe` | 0 errors / 0 warnings / 0 informations。 |
| `git diff --check` | 通过。 |

Tk/Tcl 初始化仍存在读取波动：独立进程通过不能改写上述全量跳过或文件级复测失败记录。未修改 Tk 业务逻辑、安装环境、已有显示检测或跳过条件；未放宽回调顺序、异常计数或恢复结果断言。

### 11.7 队列续跑保存生命周期修复（2026-12-01）

再次复测发现真实持久化缺陷：300 行任务首轮保存 29 行并进入 PARTIAL，服务恢复后续跑只请求剩余 271 行，内存全部完成、队列显示 COMPLETED，但关闭队列再加载项目仍只有 29 行。原因是每轮终态关闭了任务的检查点协调器，后续 attempt 继续使用该对象，dirty 通知被忽略，flush 又把关闭且干净的旧对象视为保存成功。

已改为每个队列任务保留同一个检查点协调器：每轮终态只 flush 并关闭引擎，移除任务或关闭队列才 close 保存协调器。这样续跑、终态详情编辑共用同一个串行保存器和单调 generation；真实保存失败仍显示 ERROR，不通过放宽完成判定掩盖。关联验证还发现移除任务的快照缺少上下文模式和预算，已补齐，避免最终保存把 long 写回 standard。

`tests/test_long_context_queue_faults.py` 共 17 项，新增于第 11.6 节的 1619 项基线，当前全量收集数为 **1636 项**，输出恢复专项仍为 **69 项**。覆盖首轮截断/漏行恢复、持续服务失败、缺结束信号、输出封顶、多任务隔离，以及三种启动入口续跑后的项目 JSON 与实际 TXT 完整保存、终态编辑及移除后的元数据保留、存储恢复后只保存不重译。

完整复现、源码变更与实际验证命令见 [超长翻译队列专项复测](LONG_CONTEXT_QUEUE_RETEST_2026-12-01.md) 的“修复与验证”节；历史失败记录保留，不改写为修复前已通过。测试均使用模拟 HTTP/SSE 和临时项目/译文文件，未调用真实付费服务。

最终源码和测试修改完成后重新运行全量：**1636 passed，182.27 秒，零失败、零跳过，无警告**；含队列故障注入专项 **17/17**、原输出恢复专项 **69/69**。Ruff check 通过，format 检查 203 个文件均已格式化，Pyright 为 0 errors / 0 warnings / 0 informations，`git diff --check` 通过。中间轮次及 Tk 清理警告的原始结果保留在专项复测报告中。
