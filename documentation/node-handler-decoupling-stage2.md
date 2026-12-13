# 阶段二：节点处理器与业务角色解耦

本阶段将节点执行改为版本化处理器注册与统一分派。每次节点尝试最多委托一个 Harness Task；是否委托由处理器注册配置决定，节点完成状态由调度器提交。

## 改动前后

| 方面 | 修改前 | 修改后 |
| --- | --- | --- |
| 分派 | 调度器按节点 ID、角色、节点类型分支 | 公共调度器通过 HandlerRef 解析注册项 |
| 软件实现 | 多个执行方法位于 executor.py | 集中到 scheduler/workflows/software |
| 角色 | 公共模块内固定全局角色表 | 工作流注册角色契约，公共验证函数接受注入 |
| 输入 | 完整可变 RunState 传给回调 | NodeContext 保存不可变快照；旧回调获得独立副本 |
| Task 委托 | 软件适配器直接调用 Runner | 公共委托服务登记 Task，再调用 Runner |
| 下发关联 | 主要依靠结束时产物中的 execution_id | Execution 创建后、沙箱启动前持久化关联 |
| 回执 | 返回后直接推进 | 先保存独立回执与产物快照，再提交节点状态 |
| 重试记录 | 计数与节点级路径 | 每次尝试独立目录；旧路径保留为兼容视图 |
| 恢复 | 在途节点通常进入人工等待 | 已保存回执可继续提交；声明恢复能力的处理器可消费已完成 Harness 结果 |
| 错误 | 部分通过错误字符串判断 | 新结果使用 NodeError；旧字符串规则保留兼容 |

## 公共协议

位于 `scheduler/node_contracts.py`：

- **HandlerRef**：id、version、contract_version。注册表按完整三元组查找；重复注册和未知版本均拒绝。
- **HandlerRegistration**：执行函数、所需工具与产物、max_tasks、是否要求刷新图，以及可选预检和恢复函数。max_tasks 只允许 0 或 1。
- **NodeContext**：运行 ID、运行代次、图修订指纹、节点 ID、尝试 ID/序号、处理器引用、输入引用、节点/图/运行状态的只读快照，以及本次输出目录。
- **NodeResult**：执行状态、摘要、产物、错误消息、结构化 NodeError、建议动作和等待原因。
- **NodeError**：错误代码、类别、可重试性及校验详情。

新处理器返回 success、failed 或 wait_input。旧 spec_change、l3_review 通过兼容路径继续工作。retry、rework、fail 等建议动作不会直接改状态：调度器及现有重试策略核验预算与条件。阶段二仅支持既有软件测试返工目标；其他返工建议会被拒绝，通用目标策略留在阶段四。

## 工作流注册

软件配置与实现集中于：

```text
scheduler/
  node_contracts.py           公共协议和 HandlerRegistry
  role_contracts.py           角色能力、路径与产物契约
  node_attempts.py            分派记录、回执与历史快照
  delegation.py               单 Task 委托服务
  harness_execution.py        通用 HarnessHandler
  workflows/software/
    bindings.py               软件处理器注册与旧图兼容映射
    contracts.py              软件角色与产物要求
    nodes.py                  软件确定性处理器
    task_builder.py           软件 Task 构造
    harness_handler.py        软件 TaskResult 投影
    delivery.py               本地构建产物交付
```

原 scheduler/harness_handler.py、scheduler/delivery_handlers.py 以及 Harness 旧导入路径保留兼容导出。旧 node_handlers/agent_handlers 参数转换成显式注册项；其优先级只存在于软件兼容装配逻辑中。新接入应提供 handler_registry 和显式节点引用。

新编译的软件图包含：

```json
{
  "id": "wp-r1_implement",
  "type": "implementation",
  "agent": "backend-dev",
  "handler": {
    "id": "software.harness",
    "version": "1.0.0",
    "contract_version": "1.0"
  }
}
```

旧图不必重写，由软件绑定解析器补齐引用。处理器代码有变化时，需要由实现方正确提升版本；注册键本身不等于对 Python 源码的不可变发布。

注册一个新确定性报告处理器的核心代码：

```python
from scheduler.node_contracts import HandlerRef, HandlerRegistration, NodeResult

def render_report(context):
    output = context.artifact_dir / "report.md"
    output.write_text("报告内容", encoding="utf-8")
    return NodeResult("success", "报告已生成", [{
        "type": "report",
        "path": output.relative_to(context.root).as_posix(),
        "description": "报告",
    }])

registry.register(HandlerRegistration(
    ref=HandlerRef("reports.render", "1.0.0", "1.0"),
    execute=render_report,
    required_artifacts=("report",),
    max_tasks=0,
))
```

此外应注册业务角色契约，并给节点绑定该处理器与角色。通用 HarnessHandler 接受 runner、profile_resolver 和 task_builder；委托型注册项设置 max_tasks=1，并可将其 recover 方法注册为恢复函数。新增模型任务与固定命令任务继续使用阶段一的 Task 协议。

当前图合法性校验仍属于软件图规则；测试通过替换软件图中的节点处理器证明扩展能力。任意新任务链路的编图与发布入口尚未在阶段二完成。

## 角色和权限

处理器选择与角色名称分离。角色继续使用 agent 字段标识，以兼容已有图；它承载权限与 Profile 绑定，不是公共调度器的分派条件。

启动预检汇总处理器缺失、版本不兼容、角色/产物契约问题、显式工具授权问题，以及注册的 Profile 预检错误。全部通过后才开始节点执行。

Harness 委托时检查 Task 工具权限不超过角色、Profile 及节点显式 allowed_tools。软件 TaskBuilder 也使用权限交集，取消原来以 Profile 工具为起点扩充权限的做法。

路径声明用于产物回执校验；确定性处理器是受信任的进程内 Python 代码，角色声明并不是它的操作系统隔离边界。模型与命令任务仍由 Harness 沙箱执行。

## 下发、回执与状态

```mermaid
sequenceDiagram
    participant S as 调度器
    participant R as HandlerRegistry
    participant A as NodeAttemptStore
    participant H as 节点处理器
    participant D as 委托服务
    participant K as Harness
    S->>R: 预检并解析 HandlerRef
    S->>A: 保存分派、角色、输入快照
    S->>H: NodeContext
    alt 确定性处理器
        H->>H: 完成本节点工作
    else 委托型处理器
        H->>D: Task + Profile
        D->>A: 原子占用唯一 Task 委托名额
        D->>K: Runner.run
        K->>A: on_created 关联 Execution 与 Attempt
        K->>K: 准备沙箱、执行、验收
        K-->>H: TaskResult
    end
    H-->>S: NodeResult
    S->>S: 校验结果与产物契约
    S->>A: 保存回执、产物快照和哈希
    S->>A: 标记 committing
    S->>S: 提交成功、失败、重试或等待状态
    S->>A: 标记 committed
```

分派记录的正常状态是：

```text
dispatched → result_ready → committing → committed
```

committed 表示回执已经被调度器处理，不代表节点成功；节点成功、失败或等待由 NodeResult 和 RunState 表达。无回执的中断不会被假定为成功，运行进入待核对状态。

分派记录位于：

```text
.loop/runs/<run_id>/node-attempts/<attempt_id>/
  dispatch.json       身份、代次、图指纹、角色、Handler、Task/Execution 关联、提交状态
  context.json        本次节点、执行图、运行信息及输入引用
  inputs/             下发时输入文件快照
  outputs/            新处理器的本次输出目录
  result.json         原始 NodeResult 与产物快照索引
  artifacts/          独立产物副本及对应哈希
```

尝试 ID 包含运行、代次、图指纹、节点和尝试序号。回执检查当前代次与尝试号；相同回执重复到达不重复接收，冲突回执拒绝。分派、Harness 关联和回执接收均有事件。交付证据清单纳入节点尝试文件。

## 恢复规则与边界

- 已保存 NodeResult、尚未提交节点状态：校验回执和产物完整性后继续提交，不重新运行处理器。
- 节点状态已提交、分派记录尚未标记 committed：根据已完成节点或已应用的重试/等待事实补齐记录。
- Harness 已保存 TaskResult、处理器尚未保存 NodeResult：仅调用注册项显式提供的 recover 函数。通用 HarnessHandler 和已知的软件委托适配器支持此路径。
- 没有可确认结果、关联登记失败、产物发生变化或运行中契约改变：进入待核对流程，禁止自动重复下发。
- 原生外部副作用、在途任务的全自动恢复、跨进程资源调度和通用等待解除仍属于后续阶段。这里没有保证任意处理器的外部操作都能“恰好一次”。

## 验证

验证记录：全量 pytest 239 项通过、2 项跳过，中文注释检查与发布门禁通过。最终补充 Profile 文件读取异常预检后，阶段二专项 17 项全部通过（包含前述全量中的阶段二用例）。

新增回归覆盖注册扩展、只读上下文、预检汇总、角色授权、单 Task 上限、下发前关联、关联失败不启动沙箱、重复/冲突回执、独立历史产物、两类中断恢复、旧代次回执拒绝、产物变化阻断提交，以及分派状态非法跳转。

原有软件发布、测试失败返工、本地 ZIP 交付和下载继续回归。模型与沙箱采用确定性替身，因此这些测试验证框架协议和状态行为，不代表已验证真实模型输出质量或生产沙箱环境。
