# 当前架构约束下的生产执行图

基线日期：2026-12-13。依据当前软件包注册、编图器、生命周期引擎、发布和交付实现绘制，范围为新发布的 software-delivery 2.0.0。

- [生产执行图 SVG](diagrams/production-execution-stage5.svg)
- [生产执行图 PNG](diagrams/production-execution-stage5.png)
- [可编辑 Mermaid 源码](diagrams/production-execution-stage5.mmd)

图中实线表达依赖或结果推进，虚线表达委托、恢复及跨层关联。业务图中的节点不会自行唤起下一个节点；每次都由通用控制层检查依赖、持久化领取并分派。

## 生产执行总图

```mermaid
flowchart TB
  classDef local fill:#eef3f8,stroke:#8799ad,color:#172b44;
  classDef delegated fill:#e9f2ff,stroke:#3578ca,color:#123f78;
  classDef store fill:#f1ecff,stroke:#8768b0,color:#3e2b60;
  classDef wait fill:#fff4df,stroke:#c88e31,color:#714b0b;
  classDef good fill:#e5f5ed,stroke:#3e936b,color:#18583a;
  classDef bad fill:#fdeeee,stroke:#c75e5e,color:#812d2d;

  subgraph PUB["一、发布与固定运行身份（通用控制层）"]
    U["发布需求<br/>软件：publish-spec<br/>通用：publication_cli + 工作流包"]
    INPUT["工作流包输入适配<br/>SPEC / 材料 / 业务输入"]
    PRE["预检：输入、图、HandlerRef、权限<br/>固定 WorkflowRef / Assembly / Profile"]
    PREP["持久化发布 PREPARED<br/>完整候选数据 + 幂等身份"]
    INSTALL["安装 Run=BOUND<br/>计划 / 图 / 绑定快照<br/>原子切换活动 GraphRevision"]
    ACK["发布 ACCEPTED<br/>已可靠受理；尚未完成"]
    U --> INPUT --> PRE --> PREP --> INSTALL --> ACK
    PRE -->|不合法；未受理| REJECT["返回明确错误"]
  end
  subgraph CORE["二、通用调度与状态控制（贯穿每个节点）"]
    WORKER["worker / 当前 CLI 推进入口<br/>先恢复 PREPARED，再推进运行"]
    LOCK["运行锁 + 状态版本检查<br/>按原绑定加载处理器与策略"]
    CLAIM["依赖满足：PENDING → READY<br/>持久化领取：RUNNING + NodeAttempt"]
    DISPATCH["输入快照 + 精确 HandlerRef<br/>统一调用处理器"]
    RESULT["核验 NodeResult 与产物快照<br/>回执：result_ready → committing → committed"]
    WORKER --> LOCK --> CLAIM --> DISPATCH
    RESULT -->|提交成功；重新计算就绪节点| CLAIM
  end
  ACK --> WORKER
  PREP -.中断后恢复安装.-> WORKER

  subgraph SW["三、软件生产图 software-delivery 2.0.0（业务依赖链；逐节点由控制层调度）"]
    B["spec_binding_node<br/>核对 SPEC 绑定"]
    P["planning_node<br/>计划覆盖与可执行验收条件"]
    PG["plan_gate_node<br/>计划门禁"]
    A["architecture_impact_node<br/>架构影响记录"]
    AG["architecture_gate_node<br/>架构门禁"]
    DS["design_spec_node<br/>生成设计规格（当前最小设计）"]
    DG["design_gate_node<br/>设计门禁"]
    C["drg_compile_node<br/>按设计细化计划与重编图（必要时）"]
    IE["implementation_drg_node<br/>实施入口与工作包检查"]
    IM["wp-k_implement<br/>实现任务｜委托 Harness"]
    T["wp-k_test<br/>验证任务｜委托 Harness"]
    NEXT{"还有下一个工作包？<br/>此处为图示判断，不是实际节点"}
    FG["final_gate_node<br/>最终验收｜委托 Harness"]
    CF["conformance_node<br/>SPEC—实现—证据符合性"]
    RV["delivery_review_node<br/>交付审核"]
    DP["deploy_node<br/>核对已验收构建快照，生成本地 ZIP"]
    DM["done_node<br/>终结标记；不提交 Run=DONE"]
    B --> P --> PG --> A --> AG --> DS --> DG --> C --> IE --> IM --> T --> NEXT
    NEXT -->|是；按计划进入下一工作包| IM
    NEXT -->|否| FG --> CF --> RV --> DP --> DM
  end
  DISPATCH -.每次只调用当前被领取节点.-> B
  subgraph H["四、Harness 执行层（业务处理器显式委托）"]
    TB["SoftwareTaskBuilder<br/>Task + 固定 Profile + 权限 + 验收"]
    EX["创建 TaskExecution / Attempt<br/>沙箱启动前关联 NodeAttempt"]
    RUN["AgentLoop / 工具与沙箱 / 验证器<br/>执行层内部管理尝试"]
    HR["TaskResult → NodeResult<br/>执行引用、错误分类、验收证据"]
    TB --> EX --> RUN --> HR
  end
  IM -.下发 Task.-> TB
  T -.下发 Task.-> TB
  FG -.下发 Task.-> TB
  HR --> RESULT
  DISPATCH -.确定性处理器直接返回.-> RESULT

  subgraph FIN["五、业务验收与本地交付（全部必要节点完成后）"]
    AC["completion_ref 精确版本实现<br/>核对当前 SPEC、有效尝试与验收结论"]
    EXPORT["只从成功回执的产物快照导出<br/>deliveries/交付身份/文件"]
    RECEIPT["持久化交付回执 + 原子切换指针"]
    EVID["证据清单 + 清单哈希<br/>缺失或过期证据阻止完成"]
    DONE["统一提交 Run=DONE"]
    DOWNLOAD["看板 / 下载<br/>再次校验当前回执、证据与文件哈希"]
    AC --> EXPORT --> RECEIPT --> EVID --> DONE --> DOWNLOAD
  end
  DM -->|全部必要节点与终结节点成功| AC

  subgraph ERR["六、异常与恢复（统一机制；不能绕过业务条件）"]
    E{"结构化错误 / 等待 / 中断"}
    RETRY["预算内重试<br/>RETRY_WAIT → 到期 READY<br/>创建新 NodeAttempt"]
    REWORK["策略声明返工目标<br/>撤销目标及下游有效结果<br/>保留历史尝试与快照"]
    WAIT["Run=AWAITING_INPUT<br/>原因、责任方、解除条件、期限"]
    REC["在途执行对账<br/>核验已关联 Harness 回执"]
    ESC["ESCALATED<br/>预算耗尽、不可重试、超时、验收交付失败"]
    E -->|可重试且预算未耗尽| RETRY
    E -->|允许返工| REWORK
    E -->|缺资料 / 审批 / 规格变更| WAIT
    E -->|结果不明| REC
    E -->|不可重试或预算耗尽| ESC
    RETRY --> WORKER
    REWORK --> WORKER
    WAIT -->|对应条件满足；重新执行节点| WORKER
    WAIT -->|拒绝 / 到期| ESC
    REC -->|可信结果已确认；不重复下发| RESULT
    REC -->|结果仍不明| WAIT
  end
  RESULT -->|失败或等待| E
  T -.验证失败且策略授权：返工本工作包实现.-> REWORK
  AC -->|业务验收失败| ESC
  EVID -->|证据不满足| ESC
  DOWNLOAD -->|证据被修改；阻止下载| INVALID["INVALID_EVIDENCE / 下载拒绝<br/>保留历史 DONE，不伪造新交付"]
  class B,P,PG,A,AG,DS,DG,C,IE,CF,RV,DP,DM,INPUT,PRE,LOCK,CLAIM,DISPATCH,AC local;
  class IM,T,FG,TB,EX,RUN,HR delegated;
  class PREP,INSTALL,RESULT,RECEIPT,EVID store;
  class ACK,DONE,DOWNLOAD good;
  class RETRY,REWORK,WAIT,REC wait;
  class REJECT,ESC,INVALID bad;
```

## 哪些节点实际委托 Harness

| 节点 | 当前处理器 | 是否委托 Harness | 职责 |
| --- | --- | --- | --- |
| spec_binding_node | software.binding | 否 | 验证运行与规格快照一致 |
| planning_node | software.plan | 否 | 验证执行计划、需求覆盖及可执行验收条件 |
| plan_gate_node | software.gate | 否 | 计划门禁 |
| architecture_impact_node | software.impact | 否 | 从计划生成架构影响记录 |
| architecture_gate_node | software.gate | 否 | 架构门禁 |
| design_spec_node | software.design | 否 | 当前生成最小设计规格 |
| design_gate_node | software.design_gate | 否 | 设计门禁 |
| drg_compile_node | software.compile | 否 | 必要时细化计划并成组提交新图修订 |
| implementation_drg_node | software.implementation_entry | 否 | 核验实施工作包与图绑定 |
| wp-k_implement | software.harness | 是，每次尝试最多一个 Task | 构造实现任务并执行 |
| wp-k_test | software.harness | 是，每次尝试最多一个 Task | 构造验证任务并执行 |
| final_gate_node | software.final_gate | 是，每次尝试最多一个 Task | 先检查验收规则，再委托最终验证并核对覆盖 |
| conformance_node | software.conformance | 否 | 形成需求、实现和证据的符合性报告 |
| delivery_review_node | software.review | 否 | 核对符合性结论，决定审核结果或等待 |
| deploy_node | software.delivery | 否 | 根据已验收构建快照生成本地 ZIP |
| done_node | software.done | 否 | 写入终结标记，实际 DONE 由生命周期引擎提交 |

Agent 字段是角色与权限标识，不能据此判断某节点会启动模型。是否委托执行层由注册的处理器实现及 max_tasks 契约约束；调度器负责领取和提交结果。架构、设计节点当前的默认实现是确定性处理器，不应将图中的角色名解读成独立 Agent 会话。

## 单次委托时序

```mermaid
sequenceDiagram
    participant W as worker / CLI
    participant S as 生命周期引擎
    participant N as NodeAttempt 存储
    participant P as 业务处理器 / TaskBuilder
    participant H as Harness
    participant R as RuntimeStore
    W->>S: 按固定绑定推进运行
    S->>R: 运行锁内领取节点，记录 RUNNING 与尝试号
    S->>N: 保存 HandlerRef、输入快照、图与绑定哈希
    S->>P: 调用 NodeContext
    P->>H: 显式提交 Task 与固定 Profile
    H->>N: 创建 Execution 后立即关联，早于沙箱启动
    H->>H: 沙箱、AgentLoop、工具、验证器
    H-->>P: TaskResult 与执行证据
    P-->>S: NodeResult
    S->>N: 保存回执与产物快照：result_ready
    S->>N: committing
    S->>R: 先写状态命令，再投影状态与事件
    S->>N: committed
    S->>S: 重算依赖，选择下一个就绪节点
```

确定性节点省略 TaskBuilder 与 Harness 的调用，复用相同的 NodeAttempt 和结果提交协议。

## 状态闭环

| 层次 | 正常路径 | 异常与恢复 |
| --- | --- | --- |
| 发布 | 预检 → PREPARED → 安装运行 → ACCEPTED | 预检失败不受理；PREPARED 可恢复；重复发布复用；已安装运行丢失修订时报告对账，不能重建重跑 |
| Run | BOUND → RUNNING → DONE | AWAITING_INPUT 等待；ESCALATED 升级；执行调用超时可 FAILED；显式控制支持 CANCELLED / SUPERSEDED |
| NodeRun | PENDING → READY → RUNNING → SUCCEEDED | RETRY_WAIT 到期重试；WAITING_INPUT 条件等待；预算耗尽或不可重试为 FAILED，剩余节点可投影 CANCELLED |
| NodeAttempt | dispatched → result_ready → committing → committed | 同一回执幂等接收；结果未确认进入对账；已确认结果恢复提交，不重复委托 |
| 交付 | 当前有效成功回执 → 业务验收 → 本地导出 → 回执 → 证据清单 → DONE | 验收、导出或证据失败阻止 DONE；下载时证据失效则拒绝下载 |

返工撤销目标及下游的当前有效成功记录，保存失效记录和历史产物，再调度新尝试。终态重开显式递增 generation。拒绝或超时有明确出口，自动推进不意味着能自动补齐用户资料、审批或未知副作用的证据。

## 必须遵守的架构约束

1. **业务拓扑属于工作流包。** 当前软件包生成 14 个固定治理/交付节点以及每个工作包的实现、验证节点；通用引擎不维护这些软件节点名称。
2. **工作流身份与装配固定。** WorkflowRef、输入、HandlerRef、Profile、权限和策略按运行绑定；在途升级不能静默替换。
3. **执行依赖与数据引用可追溯。** 每次尝试关联输入快照、图修订、绑定哈希、处理器、Execution、回执及产物哈希。
4. **编图成组提交。** 候选计划、图和绑定快照通过活动修订指针统一切换。已完成与在途节点受保护，不能原地替换。
5. **一个 NodeAttempt 最多委托一个 Harness Task。** 节点重试创建新尝试；Harness 内部尝试不等于外层节点尝试。没有多 Harness 扇出。
6. **当前执行器按运行串行执行。** 软件默认工作包按计划串联；图的多入口和分支不代表已经实现节点并发。
7. **门禁不等于模型调用。** 只有上表明确标为委托的三类节点默认进入 Harness。业务处理器返回结果，由调度器决定后续推进。
8. **未知结果必须对账。** 已确认结果可恢复提交；结果不明不能通过一次审批直接当作成功，也不能盲目重放。
9. **done_node 不是 DONE。** 全部必要节点完成后仍须执行业务验收契约、保存本地交付回执及证据清单，再由状态入口提交 DONE。
10. **交付是本地构建产物。** deploy_node 当前生成 ZIP，不表示远程生产部署。持续自动推进要求 worker 进程持续运行。

## 代码依据

- [软件节点注册与委托预算](../scheduler/workflows/software/bindings.py)
- [软件生产图编译器](../scheduler/workflows/software/compiler.py)
- [发布记录及运行安装](../scheduler/publication.py)
- [通用调度与生命周期](../scheduler/lifecycle.py)
- [节点尝试与执行关联](../scheduler/node_attempts.py)
- [业务验收和本地交付回执](../scheduler/completion.py)
- [软件验收契约](../scheduler/workflows/software/publication.py)

旧版本运行和显式 publish-only 快照发布不属于本图的新生产路径。图表示已实现的调用和状态关系；真实模型与远程沙箱仍需另行端到端验收。
