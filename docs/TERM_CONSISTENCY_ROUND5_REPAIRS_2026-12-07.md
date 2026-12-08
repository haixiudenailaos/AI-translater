# 术语一致性第五轮修复闭环（2026-12-07）

本轮已修复第五轮审核的 4 项 P2，以及用户补充的跨书恢复隔离 P2、语言标注收费授权 P3，共 6 项。两名独立复核者均逐项确认修复成立，未发现新的需要修改的问题。

审核范围为当前工作区，包括未提交和未跟踪的实现。依据是总体方案 §4–§9、阶段一至三和存储基准文档；总体方案为唯一权威。本记录说明实现及验证结果，不变更方案要求。原始缺陷证据见 [第五轮审核](TERM_CONSISTENCY_CODE_REVIEW_ROUND5_2026-12-07.md)。

## 修复对应表

| 编号 | 原级别 | 修复结果 | 实现位置 |
| --- | --- | --- | --- |
| 1 | P2 | 候选损坏重建先保留坏文件，再通过 `restore_publication` 准备、写入及更新发布凭证；重读失败明确报错。主文件发布后凭证写入中断，可重开恢复。 | `src/application/candidate_store.py` |
| 2 | P2 | 增加持久化 `capacity_paused`，兼容旧容量暂停原因。GC、免费检查及普通状态变化不能解除暂停；手动确认后仍须低于 256 MiB、运行库引用校验及 JSON CAS 成功。容量读取失败按保守状态处理。 | `src/domain/book_consistency.py`、`src/ui/main_window.py` |
| 3 | P2 | 人工学习调用统一的 `prepare_rule_transition`，传入完整全局规则和采用键；正式规则、待办和相关保护解除同次 CAS 发布，保留无关保护。 | `src/ui/main_window.py` |
| 4 | P2 | 缓存实际批次的 prompt、发送 JSON 和注入摘要。同执行集合跨备注/进度修订复用；实际命中、规则值、语言及核心规则裁剪变化均区分。运行时拥有线程安全缓存，最多 8 项，保守累计大小不超过 8 MiB，超大项不保留。 | `src/application/glossary_runtime.py`、`src/core/translator.py` |
| 5 | P2 | 词表和候选读写按目标 artifact 恢复 pending；共享升级凭证只处理目标路径匹配项，清理时同时匹配升级 ID 和路径。保留专属书籍目录的整体恢复接口。 | `src/application/format_receipts.py`、`src/application/book_glossary_store.py`、`src/application/candidate_store.py` |
| 6 | P3 | `annotate_target_language` 在更新元数据前冻结收费授权代，标注后保留原授权代。显式授权和旧版回退授权均不会因语言往返标注获得新额度。 | `src/application/translation_document.py` |

新增回归文件为 `tests/test_term_round5_contract_repairs_2026_12_07.py`，共 13 项测试。受影响旧测试补齐了完整全局规则读取接口的模拟配置。

## 恢复与发布链

```mermaid
flowchart LR
    A[加载词表或候选] --> B[按当前目标选择 pending]
    B --> C{目标与摘要匹配}
    C -->|是| D[完成该文件发布恢复]
    C -->|其他书籍| E[保留其他书籍凭证]
    F[确认重建损坏候选] --> G[保留坏文件]
    G --> H[准备恢复凭证并原子写入]
    H --> D
    D --> I[重读验证]
    classDef fixed fill:#c8e6c9,color:#1a5e20
    class B,D,E,G,H,I fixed
```

## 容量恢复与派发链

```mermaid
flowchart LR
    A[容量触发付费暂停] --> B[持久保存暂停锁定]
    B --> C{手动确认继续}
    C -->|否| B
    C -->|是| D{低于256 MiB且引用校验成功}
    D -->|否| B
    D -->|是| E[CAS解除容量暂停]
    E --> F[执行付费准入与授权检查]
    F --> G[按实际注入集合查询缓存]
    G --> H[复用或构建payload和摘要]
    H --> I[派发]
    classDef gate fill:#fff3e0,color:#e65100
    classDef fixed fill:#bbdefb,color:#0d47a1
    class B,C,D,F gate
    class E,G,H fixed
```

## 验证结果

- 全量：`.venv\Scripts\python.exe -m pytest -q --tb=short`，**2955 passed in 395.28s**。
- 新增及受影响链路定向集：**185 passed in 76.28s**，包含新增 13 项。
- Ruff：`ruff check main.py src tests --output-format concise` 通过；`ruff format --check main.py src tests` 通过，313 个文件格式一致。
- Pyright：143 个文件，0 errors、0 warnings、0 information。
- 两名独立复核者分别执行新增 13 项并逐项核对全部 6 处修复。复核额外覆盖真实生产计划入口的自动、手动取消、手动确认分支，以及人工学习发布失败时旧规则和保护保留、正文编辑不丢失。
- 全量测试原始输出：工作区 `.tmp_term_round5_repairs_full_pytest.txt`；Pyright 输出：`.tmp_term_round5_repairs_pyright.json`。

全根目录 Ruff 曾检出历史未跟踪审核探针的既有问题；本轮未修改这些无关探针，以上静态门禁明确覆盖 `main.py src tests`。

## 验证边界

本轮没有发送真实收费 API 请求，没有执行真实 GUI、在线服务和实际自动保存节奏的完整端到端验收。固定耗时、合成体积及进程峰值依总体方案作为观测项，本轮未重复执行大型存储基准；缓存回归验证的是复用次数、内容正确性及缓存预算。这些结果不代表 GUI 或生产发布验收已完成。

未发现新的 P1 阻塞缺陷。本轮列出的 6 项问题均已闭环；保留工作区其他既有变更，未创建提交。
