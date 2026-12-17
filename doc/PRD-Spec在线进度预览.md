# Spec 在线进度预览 PRD

> 状态：需求梳理稿
> 日期：2026-12-01
> 范围：与具体运行框架解耦的单页、只读 Spec 执行预览

## 1. Summary

为当前系统增加一个单页在线进度界面，让使用者能看清某个 Spec 执行到哪个阶段、哪些工作项已完成或失败、为何阻塞，以及产生了哪些交付证据。

首版定位为“只读观测台”，不直接执行重试、审批、终止、发布 Spec 等控制操作。界面只依赖稳定的 Preview Contract，不直接识别 GraphFlow 节点名、文件路径或状态机；当前项目通过独立适配器把运行事实转换为 Preview Contract。

## 2. Contacts

| 角色 | 责任 | 当前建议 |
|---|---|---|
| Product Owner | 确认使用场景、首版边界和成功标准 | 待指定 |
| Architect | 确认读取边界、状态派生规则和在线服务方式 | ArchitectAgent |
| Frontend / UI | 信息架构、阶段/工作项视图、时间线和异常态 | FrontendAgent / UIDesignAgent |
| Backend | 聚合文件事实、增量事件和查询 API | BackendAgent |
| Runtime Owner | 保证事件语义与 RunState 一致 | GraphFlow / Harness Owner |

## 3. Background

### 3.1 当前问题

系统已经具备完整的机器可读执行事实，但主要散落在 `.loop/runs/{run_id}/` 下。用户需要通过 CLI 或逐个读取 JSON 才能回答以下问题：

- 当前执行的是哪个 Spec 版本？
- Run 是运行中、等待人工、等待 Spec 变更、失败，还是已被替代？
- 当前节点是什么？上下游依赖是什么？
- 哪个节点失败、重试了几次、哪些下游节点因此失效？
- Requirement 和 Acceptance Criterion 是否已被实现与验证？
- 节点产物、门禁结果和最终证据在哪里？
- 新 Spec 版本发布后，旧 Run 与新 Run 是什么关系？

### 3.2 已有事实源

| 层级 | 当前事实源 | 可展示信息 |
|---|---|---|
| Spec | `spec-snapshot.json` | Spec ID、版本、哈希、需求、验收标准 |
| 绑定 | `spec-binding.json` | Run 与不可变 SpecSnapshot 的绑定 |
| Run | `run-state.json` | Run 状态、当前/完成/失败/阻塞节点、重试、错误 |
| 计划 | `execution-plan.json` | WorkPackage、Requirement/Acceptance 覆盖关系 |
| 图 | `execution-graph.json` | 节点、类型、Agent、边和依赖 |
| 事件 | `events.jsonl` | 节点开始/完成/失败、重试、失效、人工门禁、Spec 变化 |
| 结果 | `artifacts/` | 节点结果、测试、门禁、评审、部署结果 |
| 证据 | `conformance-report.json`、`evidence-manifest.json` | 符合性和可审计证据 |

### 3.3 关键产品判断

页面必须区分四类状态，不能只展示一个混合百分比：

1. **Spec 生命周期**：草稿、已发布、已绑定、要求变更、已被新版本替代。
2. **Run 生命周期**：`BOUND / PLANNING / RUNNING / AWAITING_HUMAN / AWAITING_SPEC_CHANGE / DONE / FAILED / ESCALATED / SUPERSEDED`。
3. **节点推进状态**：等待、可运行、运行中、完成、失败、阻塞、已失效、待重试。
4. **需求覆盖状态**：Requirement 是否已实现，Acceptance Criterion 是否已有通过证据。

### 3.4 解耦原则

预览界面不等于 GraphFlow 调试器。系统内部有多少节点、节点如何命名、以后是否替换调度框架，都不应迫使前端重做。

整体边界固定为：

```text
实际运行框架与文件
        ↓
Framework Adapter（框架专属）
        ↓
Preview Contract（稳定语义模型）
        ↓
单页预览界面（框架无关）
```

前端禁止直接读取 `run-state.json`、`execution-graph.json` 或 `events.jsonl`。这些文件只属于当前 GraphFlow Adapter。

## 4. Objective

### 4.1 目标

让产品、研发和运行维护人员无需读取底层文件，即可在 10 秒内判断一次 Spec 执行的真实进度、当前阻塞点和下一步预期。

### 4.2 成功指标

- 100% 的有效执行实例都能打开单页预览；数据损坏时显示明确降级状态，而不是白屏。
- 页面展示的 Run 状态、完成节点、失败节点和重试次数与事实文件一致。
- 新事件产生后，运行详情在 2 秒内更新，断线后能够自动补齐遗漏事件。
- 用户最多 3 次点击可从失败节点定位到错误、相关事件和产物。
- `SUPERSEDED`、`AWAITING_SPEC_CHANGE`、`AWAITING_HUMAN` 必须使用独立且醒目的语义，不得被普通“进行中”覆盖。
- 对 500 个节点、10,000 条事件的单个 Run，首屏可交互时间目标小于 3 秒。
- 更换底层运行框架时，只需新增或替换 Adapter，不修改页面组件和页面状态逻辑。

### 4.3 非目标

首版不包含：

- 在页面内创建或编辑 Spec；
- 触发节点重试、终止 Run、人工审批或发布新版本；
- 替代现有 CLI 和运行时状态机；
- 直接修改 `.loop/runs` 下任何文件；
- 展示模型的完整思维过程或未脱敏敏感数据；
- 跨仓库、跨租户的集中管理；
- 把 Harness 的 Model、ToolCall、Sandbox 等内部执行细节完整搬到主界面。

## 5. Market Segments

### 5.1 Product Owner / 项目负责人

关心“需求做到哪里、为何停住、是否需要我审批或修改 Spec”，不希望理解底层文件结构。

### 5.2 研发与测试人员

关心当前节点、依赖关系、失败原因、重试传播、Acceptance 和测试证据。

### 5.3 架构与运行维护人员

关心 Run 健康度、状态漂移、事件顺序、卡死节点、版本替代和证据完整性。

## 6. Value Propositions

- **可解释进度**：不仅显示“完成多少”，还说明完成了什么、下一步是什么、为何无法继续。
- **Spec 可追踪**：从 Spec 版本一路追踪到 WorkPackage、节点、Artifact 和 Evidence。
- **异常可定位**：失败、重试、失效传播、等待人工和等待 Spec 变更在同一时间线上呈现。
- **历史不失真**：旧 Run 被替代后仍保留原始状态，并提供新 Run 跳转关系。
- **零侵入首版**：只读现有事实，不改变调度器和 Harness 的控制权。

## 7. Solution

### 7.1 信息架构

首版只有一个页面。页面通过 URL 中的 `preview_id` 打开一个执行实例，不建设独立列表页、Spec 管理页或后台管理页。

单页从上到下分为五个区域：

1. **执行摘要**：标题、Spec 版本、总状态、工作项进度、当前阶段、持续时间、最后更新和连接状态。
2. **六阶段总览**：规格确认 → 计划 → 方案设计 → 构建与验证 → 验收 → 交付。
3. **工作项主区**：按阶段展示工作项；当前、失败、等待的工作项优先展开，完成项自动收起。
4. **异常与等待区**：重试、人工处理、Spec 变更、升级和版本替代作为横幅/状态卡显示，不伪装成普通流程节点。
5. **详情抽屉**：点击阶段或工作项后，查看实际框架节点、事件、Requirement/Acceptance、Artifact 和 Evidence。

主区不默认展示完整 DRG 大图。完整底层图属于框架调试视图，容易让单页被大量治理节点淹没。首版使用阶段 + 工作项关系，只有工作项之间存在真实依赖时才画连接线。

### 7.2 展示层级与覆盖方案

统一采用四层模型，其中前三层默认可见：

| 层级 | 含义 | 首版展示方式 |
|---|---|---|
| L0 执行概览 | 一个 Spec 的一次执行 | 顶部摘要，始终可见 |
| L1 语义阶段 | 与框架无关的交付阶段 | 六阶段进度条，始终可见 |
| L2 工作项/检查点 | 用户可以理解的任务或质量结论 | 主区卡片，默认可见 |
| L3 原始节点/事件 | GraphFlow、Harness 等框架事实 | 详情抽屉，按需查看 |

当前 GraphFlow 的推荐映射如下：

| L1 语义阶段 | L2 默认显示 | 当前框架节点如何覆盖 |
|---|---|---|
| 规格确认 | Spec 版本、需求数、验收数、绑定结果 | `spec_binding_node`；SpecSnapshot 和 SpecBinding 作为阶段证据 |
| 计划 | 计划已生成、计划门禁 | `planning_node`、`plan_gate_node` |
| 方案设计 | 架构影响、设计规约、设计门禁 | `architecture_impact_node`、`architecture_gate_node`、`design_spec_node`、`design_gate_node` |
| 构建与验证 | 每个 WorkPackage 一张卡；卡内合并实现与测试状态 | `implementation_drg_node` 后的 `*_implement` 与 `*_test`，按 `work_package_id` 合并 |
| 验收 | 最终门禁、需求符合性、未验证项 | `final_gate_node`、`conformance_node` |
| 交付 | 交付评审、部署/交付结果、完成 | `delivery_review_node`、`deploy_node`、`done_node` |

下列内容不作为主进度节点：

| 内容 | 处理方式 | 原因 |
|---|---|---|
| `drg_compile_node`、`implementation_drg_node` | 归入“方案设计 → 构建与验证”的转换证据 | 属于编排准备，不是用户工作结果 |
| `retry_node` | 显示为工作项状态和异常提示 | 重试是状态变化，不是交付阶段 |
| `awaiting_human_node` | 显示全局等待横幅并指向相关工作项 | 用户需要知道“正在等什么”，而非多一个节点 |
| `awaiting_spec_change_node` | 显示 Spec 变更横幅 | 它会中断原流程，优先级高于普通节点 |
| `escalated_node` | 显示终止/升级告警 | 属于 Run 结果，不是正常步骤 |
| `agent_context_prepared`、`artifact_written` | 仅进入详情时间线 | 是技术事件，不应增加进度分母 |
| Harness Execution/Attempt/Model/Tool/Sandbox | 首版不展示；预留详情扩展槽 | 粒度过细且会绑定 Harness 实现 |

未知框架节点不能丢弃。Adapter 应先按显式映射，再按 `node_type` 映射；仍无法识别时归入当前阶段的“其他执行项”，状态标为正常可见的 `UNKNOWN`，同时产生数据质量提示。

### 7.3 规范化状态模型

前端不自行猜测状态。后端聚合层按以下优先级派生节点状态：

| 状态 | 判定规则 |
|---|---|
| `RUNNING` | 节点在 `current_nodes`，或最后事件是 `node_started` 且无终止事件 |
| `FAILED` | 节点在 `failed_nodes`，且未被后续失效/重试事件覆盖 |
| `BLOCKED` | 节点在 `blocked_nodes` |
| `COMPLETED` | 节点在 `completed_nodes`，且完成后未被 `node_invalidated` |
| `INVALIDATED` | 最近有效事件为 `node_invalidated`，尚未重新开始 |
| `RETRY_SCHEDULED` | 最近有效事件为 `node_retry_scheduled`，尚未重新开始 |
| `READY` | 所有上游节点有效完成，节点自身尚未开始 |
| `PENDING` | 仍有未完成上游依赖 |
| `UNKNOWN` | 数据矛盾、缺失或无法安全派生 |

Run 的终态优先于百分比：若 Run 为 `SUPERSEDED`、`FAILED` 或 `ESCALATED`，页面主状态必须显示终态，不能以完成率暗示成功。

Preview Contract 对外只暴露以下状态，当前框架的更多内部状态由 Adapter 负责归一化：

- 执行状态：`NOT_STARTED / ACTIVE / WAITING / SUCCEEDED / FAILED / CANCELLED / SUPERSEDED / UNKNOWN`；
- 阶段/工作项状态：`PENDING / READY / RUNNING / WAITING / SUCCEEDED / FAILED / INVALIDATED / UNKNOWN`；
- 等待原因：`HUMAN / SPEC_CHANGE / RETRY / DEPENDENCY / EXTERNAL / UNKNOWN`。

### 7.4 进度计算

同时展示三种互补进度：

- **主进度**：`已验证通过的 WorkPackage 数 / WorkPackage 总数`。同一个 WorkPackage 的实现和测试合并计算，只有验证完成才算完成。
- **阶段进度**：按固定治理阶段展示每一阶段的状态，不把阶段数直接当作工作量比例。
- **验收进度**：`已有通过证据的 Acceptance 数 / Acceptance 总数`。

原始框架节点数不用于主进度。增加一个编排节点、日志节点或 Agent 内部节点，不应导致用户看到的进度倒退。节点被失效后，其所属 WorkPackage 恢复为未完成。

首版不提供“预计完成时间”。现有数据缺少稳定的节点耗时基线，直接预测会产生误导。

### 7.5 Preview Contract 与适配器

页面只消费以下稳定概念：

```text
PreviewSnapshot
├── identity          # preview/spec/execution 标识和显示名称
├── overall           # 总状态、主进度、时间和当前阶段
├── stages[]          # 固定六阶段
│   └── items[]       # 工作项或检查点
├── attention[]       # 等待、失败、重试、Spec 变更、版本替代
├── traceability      # Requirement / Acceptance / Evidence 覆盖摘要
├── recent_events[]   # 已脱敏的规范化事件
└── data_quality[]    # 缺失、冲突、未知映射和数据过期
```

每个 Adapter 实现相同的只读接口：

- `load_snapshot(preview_id)`：读取一次一致性快照；
- `load_events(preview_id, after_cursor)`：读取游标后的增量事件；
- `resolve_detail(preview_id, entity_id)`：按需读取工作项、原始节点或证据详情；
- `health()`：报告数据源连接和映射状态。

当前项目只实现 `GraphFlowPreviewAdapter`。它可以读取当前 `.loop/runs` 文件，但这些路径和字段不能泄漏到页面组件中。将来接入其他框架时，只增加新的 Adapter 和映射配置。

### 7.6 实时更新机制

- 首次进入页面获取一致性快照，包含 `snapshot_version` 或事件游标。
- 后续通过 SSE 获取增量事件；首版优先 SSE，不要求双向 WebSocket。
- 每条消息带单调递增的 `sequence`。客户端发现序号断档时重新拉取快照或补拉事件。
- 服务端读取 JSONL 时忽略未完整写入的尾行，并在下一次轮询重试。
- 页面显示连接状态：实时、正在重连、数据可能过期。
- 即使事件流中断，定期对 `run-state.json` 做低频对账，避免 UI 长期漂移。

### 7.7 建议的只读 API

当前项目尚无在线 API。建议新增独立查询层，不让浏览器直接访问文件系统。

| 方法 | 路径 | 用途 |
|---|---|---|
| `GET` | `/api/previews/{preview_id}` | 返回完整 PreviewSnapshot |
| `GET` | `/api/previews/{preview_id}/stream` | SSE 规范化增量事件 |
| `GET` | `/api/previews/{preview_id}/details/{entity_id}` | 返回阶段、工作项、原始节点或证据详情 |

所有响应使用统一错误格式，并包含 `data_updated_at` 和 Adapter 标识/版本。

### 7.8 安全与可靠性要求

- 只允许访问仓库根目录下已登记的 Run/Spec/Artifact 路径，沿用现有路径安全校验。
- 不接受客户端传入任意文件路径；Artifact 使用服务端生成的稳定 ID。
- 默认隐藏绝对路径、环境变量、凭证、Token 和可能敏感的 stdout/stderr。
- 大文件只返回元数据和截断预览，并限制最大响应体。
- 损坏或缺失文件形成 `data_quality_warnings`，其他健康区域仍可展示。
- 读取层不加写锁，不阻塞调度器；以原子快照和事件游标保证可接受的一致性。
- 初期仅监听本机地址；若开放到局域网或公网，必须增加身份认证和访问审计。

### 7.9 核心交互与显示规则

- 单击阶段或工作项打开详情抽屉，不离开当前单页。
- 失败节点默认展示最近错误、失败事件、重试次数和受影响的下游节点。
- Gate 节点展示 `PASS / FAIL / WAITING`，并列出每项检查结果。
- `AWAITING_HUMAN` 展示“等待谁、等待哪个节点、发生时间”；没有负责人数据时明确显示“负责人未知”。
- `AWAITING_SPEC_CHANGE` 展示 SpecChangeRequest 类型、原因、受影响 Requirement/Acceptance 和关联证据。
- `SUPERSEDED` 展示替代它的新 Spec 版本和新 Run 链接。
- 时间默认按浏览器时区显示，并允许查看原始 ISO 8601 时间。
- 空数据、文件缺失、无图、无事件、连接断开、权限不足均有独立页面状态。

### 7.10 首版验收标准

1. Given 一个有效 `preview_id`，When 打开单页，Then 能看到 Spec 版本、总状态、当前阶段、工作项进度和最后更新时间。
2. Given Run 正在执行，When 新增 `node_started` 或 `node_completed` 事件，Then 页面在 2 秒内更新对应节点和进度。
3. Given 节点失败并触发重试，When 查看节点，Then 能看到失败原因、重试次数、`INVALIDATED/RETRY_SCHEDULED` 状态及受影响下游。
4. Given Run 为 `AWAITING_HUMAN`，Then 页面不得显示普通运行中，且必须突出待人工处理的节点和原因。
5. Given Run 为 `AWAITING_SPEC_CHANGE`，Then 能查看 SpecChangeRequest 摘要及受影响需求。
6. Given Run 被新版本替代，Then 旧 Run 显示 `SUPERSEDED`，并可跳转到新 Spec/Run。
7. Given 某 Artifact 路径越界或包含敏感内容，Then API 拒绝访问或返回脱敏内容，不暴露绝对路径。
8. Given `events.jsonl` 最后一行暂未写完，Then 页面保持上一个有效状态，不报致命错误，并在后续自动恢复。
9. Given 底层图有 500 个节点，Then 主界面仍按六阶段和 WorkPackage 聚合，并能快速定位当前或失败工作项。
10. Given Requirement/Acceptance 有映射，Then 用户可从需求跳转到 WorkPackage、节点和证据。
11. Given 替换为另一种执行框架且其 Adapter 输出相同 Preview Contract，Then 单页无需修改即可正确渲染。
12. Given 出现未映射的框架节点，Then 页面显示“未知执行项”和数据质量提示，不丢失或伪造进度。

### 7.11 已确认边界与剩余假设

已确认：首版只读、单界面、展示层与实际项目框架解耦。

其余采用以下默认方案：

1. **部署范围**：先做单仓库、本机在线服务，不做多项目中央控制台。
2. **实时协议**：采用“快照 API + SSE 增量事件”，不使用双向 WebSocket。
3. **页面入口**：通过包含 `preview_id` 的 URL 直接打开，不建设列表页。
4. **主视图策略**：六阶段 + WorkPackage 卡片；原始 DRG 节点只在详情抽屉出现。
5. **Artifact 预览**：首版只预览 JSON、JSONL、Markdown 和纯文本；二进制仅展示元数据。
6. **访问控制**：仅本机访问可暂不登录；一旦开放远程访问，认证是发布阻断项。
7. **状态权威性**：由 Adapter 决定当前框架的权威源；页面只相信 Preview Contract，并显示 Adapter 输出的数据质量警告。

## 8. Release

### MVP：可用的只读观测台

建议按 3 个相对阶段交付：

1. **契约与适配器**：Preview Contract、GraphFlow Adapter、状态/层级映射、安全读取和契约测试。
2. **单页界面**：摘要、六阶段、WorkPackage 卡片、异常区、详情抽屉和 SSE 更新。
3. **证据闭环**：Requirement/Acceptance 覆盖、Artifact/Evidence 预览、性能和异常态验收。

### 后续版本

- 带权限的人工审批、重试、取消和恢复操作；
- 多仓库、多项目、用户和角色权限；
- 节点耗时基线、吞吐趋势和可靠 ETA；
- Run 对比、Spec v1/v2 差异和回归影响分析；
- 告警订阅、审计报表和长期指标存储；
- 对 Harness `Execution / Attempt / Model / Tool` 细粒度时间线的下钻。
