# GraphFlow 从发布到验收的闭环审计

本文及所附 SVG 记录修复前的审计基线。修复后的处理器、状态和交付主线见 [当前运行说明](../README.md#从发布到本地交付)。

审查范围为默认生产 CLI、GraphRun 调度器与 Harness 适配层。审查基于源码和独立临时项目。P0 表示正常交付受阻或完成信号失真，P1 表示重试、恢复、并发或版本切换时的一致性缺口。

## 生产执行图

![从发布到验收的逐节点生产执行图](diagrams/graphflow-production-flow-baseline.svg)

图中四列从左至右，每列从上到下；红色为缺少默认处理器的节点。下游连线表示依赖关系；上游成功后才会执行。默认图含 14 个固定节点和每个工作包的实现、测试两步。工作包按顺序连接，还可附加计划中声明的依赖。节点 ID、角色的显式处理器优先于默认路由。[编图](../scheduler/drg.py#L76) · [装配](../scheduler/main.py#L27) · [分派](../scheduler/executor.py#L363)

## 当前 GraphRun 状态转换

```mermaid
stateDiagram-v2
    [*] --> BOUND : create-run 绑定快照
    BOUND --> BOUND : plan 和 compile-graph 写产物
    BOUND --> RUNNING : execute 校验通过
    RUNNING --> RUNNING : 继续调度或重试
    RUNNING --> AWAITING_SPEC_CHANGE : spec_change
    AWAITING_SPEC_CHANGE --> BOUND : resume-run 绑定新版本
    BOUND --> ESCALATED : 重绑后计划或编图失败
    RUNNING --> AWAITING_HUMAN : l3_review
    AWAITING_HUMAN --> RUNNING : 批准并记节点完成
    AWAITING_HUMAN --> ESCALATED : 拒绝
    RUNNING --> ESCALATED : 不可重试或重试耗尽
    RUNNING --> FAILED : 卡死或超时等健康检查
    RUNNING --> DONE : 无剩余节点时先写状态
    DONE --> ESCALATED : 随后生成证据清单失败
    ESCALATED --> RUNNING : reset-node 可重开
    BOUND --> SUPERSEDED : 版本接替的一个入口
```

发布快照与创建运行之间需另行触发。声明中的 CREATED、PLANNING 没有出现在常规创建、计划、编图路径上。supersede-run 也能从其他符合条件的旧状态发起，新运行从 BOUND 开始。图或工具契约非法时，execute 返回 INVALID_GRAPH 或 INVALID_TOOL_CONTRACT，未同步提交相应的运行终态。[状态定义](../scheduler/runs.py#L38) · [运行前检查](../scheduler/executor.py#L176) · [接替](../scheduler/supersede.py#L27)

## 当前单节点状态转换

下图用行为描述 GraphFlow 节点。当前节点状态由 current_nodes、completed_nodes、failed_nodes、blocked_nodes、retry_count 与事件共同表示。Harness 内部另有持久化的 TaskExecution、Attempt 状态机和恢复 Worker。[运行记录](../scheduler/runs.py#L74) · [Harness 状态机](../harness/state_machine.py#L24) · [恢复 Worker](../harness/worker.py#L67)

```mermaid
flowchart TD
    D["等待依赖"] -->|前驱全部完成| R["推导就绪节点"]
    R --> S["选择首个节点，写 node_started，生成上下文"]
    S --> H{"分派"}
    H --> L["内置或专用处理器"]
    H --> T["Harness Task → Execution / Attempt → TaskResult"]
    H -->|缺处理器| F["失败分类"]
    L --> O{"节点结果"}
    T --> O
    O -->|success| V["核验产物类型、路径及存在性"]
    V -->|通过| C["加入 completed_nodes，解锁下游"]
    O -->|失败或处理器异常| F
    V -->|不通过| F
    F -->|可重试| I["失效同节点和下游，重试计数加一"]
    I --> R
    F -->|不可重试或超限| E["运行 ESCALATED"]
    O -->|spec_change| P["等待新快照，重新绑定并从首节点开始"]
    O -->|l3_review| A["等待人工裁决"]
    A -->|批准，当前直接记完成| C
    A -->|拒绝| E
```

Harness 的 SUCCEEDED 映射为 success，spec_gap 映射为 spec_change，needs_human、needs_reconciliation 和 CANCELLED 映射为 l3_review。其余失败携带重试分类。符合性节点自身也能产生规格变更请求；FAIL 和 UNVERIFIED 走规格变更，GAP_FOUND 交付评审。[结果映射](../harness/integration/graphflow_handler.py#L68) · [符合性分支](../scheduler/executor.py#L523)

## 四条闭环标准的审查结果

| 条件 | 优先级 | 缺口与影响 | 通过条件 |
|---|---|---|---|
| 启动不漏 | P0 | 发布快照后直接返回。create-run 默认 ID 含时间，同一发布缺少稳定去重键。临时项目实测发布成功后运行数为 0。[发布](../scheduler/main.py#L210) · [ID 生成](../scheduler/runs.py#L285) | 发布自动驱动运行；重复投递与重启复用同一运行。 |
| 启动不漏 | P0 | 工具契约预检未校验处理器覆盖。绑定、计划、架构影响、实施入口、交付评审和部署均缺默认处理器。临时项目实测首节点重试 3 次后升级，完成 0 项。[分派](../scheduler/executor.py#L363) | 启动前一次报告所有未绑定节点；正式配置覆盖整图。 |
| 运行不悬空 | P1 | CLI 无条件续跑 RUNNING。零步预算，或仍有剩余节点却没有就绪节点时，可无进展返回 RUNNING。连续两次零步调用实测均无进展。两个外部等待态也缺少默认到期处理。[返回状态](../scheduler/executor.py#L310) · [CLI 循环](../scheduler/main.py#L419) | 每个非终态均能指出可执行工作、在途尝试、重试时间或带期限的外部等待；否则报告阻塞并退出。 |
| 运行不悬空 | P1 | 健康检查按节点 ID 汇总全部历史结束事件。首次中断可能直接 FAILED，第二次尝试中断可能被第一次的结束事件遮蔽。后者已用有界事件序列复验。Harness 有租约与恢复，GraphFlow 缺少可对账的节点尝试领取记录。[健康检查](../scheduler/executor.py#L145) · [结果回写](../harness/integration/graphflow_handler.py#L54) | 首次中断、重试中断、Harness 完成后回写前中断，均能找回正确尝试。 |
| 运行不悬空 | P1 | 调度器读就绪节点、写状态、写事件分步进行；GraphRun 没有原子领取或运行级租约。并发 execute 可能领取同一节点，进程中断可能留下部分写入。[领取](../scheduler/executor.py#L234) · [持久化](../scheduler/runs.py#L227) | 双执行器只有一次领取；重启不重复提交已有交付动作。 |
| 失败有去向 | P1 | 重试从失败节点开始，只失效本节点及下游。测试发现实现缺陷后会重测原实现。人工与规格恢复又直接创建未装配生产 Harness 的执行器，只驱动一次 run。[重置](../scheduler/retry.py#L27) · [恢复入口](../scheduler/main.py#L492) | 瞬时失败重试原节点；实现缺陷返工再测；恢复沿用生产装配并持续推进。 |
| 失败有去向 | P1 | 重绑新版清节点列表，保留原 artifact_refs。相同 run 和节点得到同一 Task ID；新 Spec 改变任务契约后，会与已注册的不可变 Task 冲突。[重绑](../scheduler/executor.py#L931) · [Task ID](../harness/integration/graphflow_handler.py#L87) · [注册](../harness/task_runner.py#L73) | 新版可执行，证据按代次归属，旧证据不能满足新验收。 |
| 失败有去向 | P1 | 转换表未在统一写入口强制。实测 reset-node 可将 ESCALATED 重开为 RUNNING。细化计划先落盘，重编图失败仍可将编译节点记成功，接着使用旧图。[重置](../scheduler/retry.py#L44) · [计划更新](../scheduler/plans.py#L525) · [编图失败分支](../scheduler/executor.py#L698) | 明确恢复权限与代次；计划和图一致提交，编译失败不能解锁下游。 |
| 完成有依据 | P0 | 计划、架构门禁的确定性检查未进入默认 Harness Task。缺 check、expect 的验收会被略过；空验收可仅凭完成输出通过；符合性矩阵可按节点已完成、文件存在记 PASS。[规则转换](../scheduler/gate_auto.py#L98) · [验证](../harness/validation.py#L82) · [矩阵](../scheduler/conformance.py#L143) | 每项必验要求都有当前交付版本的检查证据。缺失、失败、错版本均阻止交付。 |
| 完成有依据 | P0 | 取消和需要对账的执行也可转人工。批准直接标记节点完成，绕过正常成功分支的产物检查。[结果映射](../harness/integration/graphflow_handler.py#L68) · [人工恢复](../scheduler/executor.py#L977) | 批准仅满足审批条件；技术结果需重新执行或核对成功证据。 |
| 完成有依据 | P0 | DONE 先落盘，再生成清单。CLI 按 issues 判定退出码，实测 ESCALATED 返回 0。smoke-flow 可在中间状态生成清单；到 DONE 的冒烟测试替换了默认执行器。[提交顺序](../scheduler/executor.py#L310) · [退出码](../scheduler/main.py#L425) · [冒烟测试](../tests/test_scheduler_runtime.py#L440) | 对外部消费者区分失败、暂停和成功；清单及交付证明提交成功后方可观察到 DONE。 |

**执行输入也影响验收可信度。** 适配器把 .loop 下的上下文包路径放入 Task，模型收到路径，默认工程快照却排除 .loop。需要在委托时把必要内容传入任务，或让沙箱能按引用读取。[任务输入](../harness/integration/graphflow_handler.py#L91) · [模型上下文](../harness/context_manager.py#L57) · [快照排除](../harness/workspace/manager.py#L243)

## 验收顺序与验证范围

1. 重放同一发布并重启消费者，确认只启动一个有效运行，且自动推进到工作包。
2. 让首轮测试发现实现缺陷，确认产生新实现尝试，重跑受影响测试，保留两轮独立证据。
3. 并发启动执行器，在外部动作完成、GraphFlow 尚未回写时中断，确认可以对账且交付回执唯一。
4. 分别注入缺失、过期和失败的必验证据，确认禁止发布成功信号；人工批准同样不能补齐缺失的技术证据。
5. 分别验证规格重绑、人工批准、拒绝及超时，每个等待态均有明确的后续推进者。
6. 在清单与终态提交之间中断，恢复后确认只有本次证据和约定交付物齐备才出现 DONE。

调度器与 Harness 第 5、7 阶段共三个测试模块，141 项通过。生产 CLI 探针使用独立临时目录并禁止网络连接。并发领取、外部部署副作用与断电窗口为源码审查发现，未做真实部署或故障注入。

