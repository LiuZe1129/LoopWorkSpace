# 不随任务类型变化的固定框架架构

[查看从发布受理到结果下载的完整运行时序图](diagrams/framework-runtime-sequence.mmd)

基线日期：2026-12-13。对应五阶段改造后的新生产入口；旧软件兼容路径单独保留。

这里的“固定”指组件职责、公共契约、状态提交与恢复规则固定。它不意味着框架内部有一条固定的业务节点执行链，也不意味着以后不能升级框架。

任务类型、节点数量、节点含义、依赖拓扑、角色、Task 构造、验收和交付规则由工作流包提供。软件生产图只是这些扩展能力的一个实例。

## 固定架构图

```mermaid
flowchart TB
  classDef core fill:#eaf1fb,stroke:#547eae,color:#183653;
  classDef plugin fill:#fff3dd,stroke:#bd944e,color:#60451c;
  classDef store fill:#f0ebf9,stroke:#9075ac,color:#4e346a;
  classDef exec fill:#e8f5ee,stroke:#5d997b,color:#25573c;

  USER["调用方 / CLI / API"] --> PUB["统一发布服务<br/>校验、幂等身份、PREPARED → ACCEPTED"]
  subgraph EXT["可替换的工作流包：任务类型与节点拓扑所在层"]
    DEF["WorkflowDefinition / WorkflowRef<br/>输入契约、图提供者、依赖声明、元数据"]
    GRAPH["图提供者<br/>静态图或动态编图器 → GraphDefinition"]
    ASSEMBLY["WorkflowAssembly<br/>HandlerRef / handler_slot、配置与权限"]
    IMPL["版本化业务实现<br/>节点处理器、TaskBuilder、策略、验收与交付契约"]
    DEF --> GRAPH
    DEF --> ASSEMBLY
  end
  PUB --> COMP["通用编译与装配<br/>结构 / 数据依赖 / 版本 / 权限预检"]
  GRAPH --> COMP
  ASSEMBLY --> COMP
  IMPL --> REG["独立版本注册与解析<br/>工作流 / 处理器 / 配置 / 验收实现"]
  REG --> COMP
  COMP --> BIND["固定运行绑定<br/>RunBindingSnapshot + GraphRevision<br/>候选成组保存，原子切换活动指针"]
  BIND --> WORKER["推进与恢复入口<br/>worker / 同一推进函数"]
  subgraph CONTROL["固定控制内核：业务类型不决定调度分支"]
    SCHED["依赖调度与领取<br/>运行锁、就绪判定、NodeAttempt 身份"]
    DISPATCH["统一节点分派<br/>NodeContext → 精确 HandlerRef"]
    RESULT["统一结果接收<br/>NodeResult / 错误分类 / 回执与产物快照"]
    STATE["统一生命周期与状态提交<br/>前置条件、版本比较、命令日志、事件重放"]
    RECOVERY["重试 / 返工 / 条件等待 / 对账<br/>执行固定策略引用，核验目标、范围与预算"]
    SCHED --> DISPATCH
    RESULT --> STATE
    STATE -->|仍有就绪节点| SCHED
    STATE -->|异常 / 等待 / 中断| RECOVERY
    RECOVERY -->|条件满足或到期| SCHED
  end
  WORKER --> SCHED
  REG --> DISPATCH
  DISPATCH --> HANDLER["业务节点处理器实例<br/>执行方式由处理器实现与契约决定"]
  IMPL -.提供实现.-> HANDLER
  HANDLER --> LOCAL["确定性执行<br/>返回统一 NodeResult"]
  HANDLER -->|需要执行层时显式委托| ADAPTER["通用 Harness 适配边界<br/>Task 契约与执行引用关联"]
  LOCAL --> RESULT
  subgraph HARNESS["固定执行内核：不解释工作流业务拓扑"]
    RUNNER["TaskRunner<br/>Task → TaskExecution → Attempt"]
    RUNTIME["Agent / Command 执行运行时<br/>Profile、工具、权限、工作区与沙箱"]
    VERIFY["执行验证与 TaskResult<br/>执行状态、错误分类、证据与产物"]
    RUNNER --> RUNTIME --> VERIFY
  end
  ADAPTER --> RUNNER
  VERIFY --> ADAPTER
  ADAPTER --> RESULT
  STATE -->|所有必要节点及终结条件满足| FIN["通用验收与交付协调<br/>调用绑定的业务验收契约"]
  REG --> FIN
  FIN --> RECEIPT["通用本地导出<br/>有效产物快照 → 导出文件 → 交付回执"]
  RECEIPT --> EVID["证据有效性校验<br/>输入、图修订、代次、尝试与哈希"]
  EVID -->|满足全部条件| STATE
  STATE -->|统一提交完成| DONE["DONE / 可验证交付"]
  DONE --> VIEW["通用查询 / 看板 / 下载<br/>读取工作流元数据；下载前再次校验"]
  FIN -->|最终验收或交付失败| FAIL["ESCALATED / 明确失败出口"]
  EVID -->|证据不满足| FAIL

  subgraph STORAGE["固定持久化与追溯协议"]
    DATA["发布记录 · 运行/节点状态 · 状态命令日志<br/>图修订与绑定快照 · 输入/产物快照<br/>Task/Execution/Attempt · 回执 · 验收证据 · 交付记录"]
  end
  PUB -.-> DATA
  BIND -.-> DATA
  STATE -.-> DATA
  RUNNER -.-> DATA
  EVID -.-> DATA
  DATA -.查询与恢复.-> VIEW
  class PUB,COMP,REG,BIND,WORKER,SCHED,DISPATCH,RESULT,STATE,RECOVERY,ADAPTER,FIN,RECEIPT,EVID,VIEW core;
  class DEF,GRAPH,ASSEMBLY,IMPL,HANDLER plugin;
  class DATA store;
  class LOCAL,RUNNER,RUNTIME,VERIFY,DONE exec;
```

## 固定部分与变化部分

| 层次 | 不随任务类型变化的部分 | 工作流包可替换的部分 |
| --- | --- | --- |
| 发布接入 | 受理协议、幂等身份、发布记录、创建/恢复运行 | 输入契约与业务输入适配 |
| 定义与装配 | 精确版本解析、图结构/契约/权限检查、绑定快照和修订提交 | 工作流定义、静态图或编图器、节点与边、处理器绑定 |
| 调度与状态 | 依赖判定、运行锁、领取、NodeAttempt、状态转换和版本比较 | 重试预算、返工目标、等待输入契约等声明 |
| 节点执行 | NodeContext → HandlerRef → NodeResult 公共协议 | 节点处理器及其确定性逻辑；是否显式委托 Harness |
| Harness 执行 | Task、Execution、Attempt、运行时、工具/沙箱、TaskResult 与执行证据 | Task 内容、AgentProfile、工具约束、输入、验证要求 |
| 验收与交付 | 当前有效结果校验、交付回执、证据清单、DONE 提交和下载校验 | 验收项与业务验证实现、交付声明；当前通用导出支持本地文件 |
| 查询与追溯 | 运行/尝试/执行/证据关联和通用状态展示 | 工作流名称、阶段标签、节点标签、交付文件名 |

框架不根据“软件”“报告”之类的任务名称选择下一步，而是读取已绑定图中的依赖关系和节点引用。新增任务类型通常增加工作流包及注册项，复用相同控制与执行内核。

## 不变的调用闭环

```mermaid
flowchart LR
    P[发布并固定绑定] --> R[领取就绪节点]
    R --> H[调用节点处理器]
    H --> O[统一结果与证据]
    O --> S[统一状态提交]
    S -->|后续任务| R
    S -->|异常| X[重试 / 返工 / 等待 / 对账]
    X -->|条件满足| R
    S -->|必要节点完成| A[业务验收与交付协调]
    A --> E[交付回执和有效证据]
    E --> D[DONE]
```

处理器可以直接返回确定性结果，也可以构造 Task 并委托 Harness。Harness 返回执行结果后，节点结果仍由控制内核提交；Harness 不管理工作流拓扑，也不直接修改 Run 状态。

节点是图中的业务执行单元；Agent 是部分 Task 所使用的执行能力或角色配置。二者不一一对应，节点不是必须启动的 Agent 进程。

## 三种不同生命周期

- Run：整个工作流运行的状态、代次、绑定与有效结果集合。
- NodeRun：节点在该运行中的逻辑状态，由依赖和持久化事实投影。
- NodeAttempt：节点的一次实际尝试；如有委托，关联 Harness TaskExecution 及其内部 Attempt。

重试创建新的 NodeAttempt；返工失效当前结果而保留历史；终态重开显式增加 generation。审批或补材料只解除对应条件，不直接代替业务验收。

## 当前实现边界

- 新路径支持 DAG 与 all_required 完成策略，执行器按运行串行推进。
- 一次 NodeAttempt 最多委托一个 Harness Task，不支持节点内多 Task 扇出。
- 重试、返工、等待和恢复通过当前已经实现的结构化策略配置与处理器恢复接口表达，尚不是任意自定义策略插件系统。
- 已实现本地文件导出。增加远程交付介质需要对应交付适配器及幂等/对账协议；这属于能力扩展，不是为某个任务种类增加调度分支。
- 工作流包自行组合、复用节点处理器；更换任务图不要求更换 Harness 内核。
- 旧运行兼容代码仍包含软件相关分支，不属于这里描述的新通用生产控制路径。

## 相关资料

- [可编辑架构图源码](diagrams/framework-architecture-fixed.mmd)
- [软件工作流实例图](production-execution-current.md)
- [五阶段实施计划](generic-workflow-decoupling-plan.md)
- [统一发布、验收与交付](production-entry-stage5.md)
