# 阶段一：通用 Task 与 Harness 执行内核

实现日期：2026-12-11。

后续迁移：阶段二已将软件处理器集中到 scheduler/workflows/software，原 scheduler/harness_handler.py 保留兼容导出。最新节点分派与委托协议见 [阶段二实现说明](node-handler-decoupling-stage2.md)。

本阶段实现固定公共契约、可扩展业务参数与可选择执行策略。新增任务种类不需要复制一套 Harness；代码和报告使用 agent 策略，确定性命令使用 command 策略。GraphFlow 的处理器注册、图校验和调度策略仍按后续阶段推进。

## 边界和形态

Harness 仍是进程内 Python 运行库，也可通过 `python -m harness.cli` 调用。RuntimeFactory 装配 Controller、AgentLoop、ToolRouter、SandboxManager、Validator 和 TaskRunner。它不再装配软件 GraphFlow Handler。

软件工作流适配移到 `scheduler/harness_handler.py`，负责 SPEC、需求与验收项选择、软件工具映射、Task 构造和节点结果映射。`harness/integration/graphflow_handler.py` 仅保留旧导入兼容。核心运行路径不导入软件适配器；现有路径与文件工具仍使用 scheduler 的通用基础设施函数，此阶段没有迁移这些通用工具。

| 层次 | 内容 | 扩展方式 |
| --- | --- | --- |
| 来源 | source.kind / source.ref；兼容 graph_run_id / node_id | 任意工作流或直接调用提供关联引用 |
| 业务数据 | task_type、payload_version、payload、payload_schema | 新业务提供自己的参数和校验规则 |
| 执行配置 | execution.mode / version / argv、AgentProfile、workspace | 选择 agent 或 command，配置工具、工作区及运行时 |
| 公共内核 | 租约、控制请求、预算、工具权限、账本、沙箱、检查点 | 两种策略共用 |
| 完成判定 | acceptance、Profile 输出 Schema、TaskResult、证据与文件回写 | 验收通过后提交成功结果 |

`AgentProfile` 在命令模式中继续承载工具授权与结果 Schema，不触发模型请求。模型凭据在首次模型调用时才加载。当前提供两种内置策略；新增远程执行器等策略需要扩展执行代码，尚未提供动态插件注册协议。

## Task 契约

写出版本为 1.1，继续读取 1.0；旧任务默认 agent 策略、generic 类型和空业务参数。未知 Task/执行策略版本被拒绝。

以下为新字段示例，其他公共字段（task_id、objective、agent_profile、permissions、budget 等）沿用原契约：

```json
{
  "schema_version": "1.1",
  "source": {"kind": "report-workflow", "ref": "run-001/write-report"},
  "task_type": "report",
  "payload_version": "1.0",
  "payload": {"subject": "季度销售分析"},
  "payload_schema": {
    "type": "object",
    "required": ["subject"],
    "properties": {"subject": {"type": "string"}},
    "additionalProperties": false
  },
  "execution": {"mode": "agent", "version": "1.0", "argv": []},
  "input_materials": [
    {"name": "sales.csv", "path": "inputs/sales.csv"}
  ],
  "acceptance": [
    {"id": "report-present", "type": "file_exists", "path": "report.md"}
  ]
}
```

业务类型和参数版本由调用方解释，Harness 不按 report/software 等名称分支。payload_schema 使用仓库现有 JSON Schema 子集（基本类型、required、properties、enum、长度和 additionalProperties 等），不宣称实现完整 JSON Schema 标准。

固定命令只需将 execution 改成：

```json
{"mode": "command", "version": "1.0", "argv": ["python", "build.py"]}
```

命令在沙箱中由 shell_exec 工具执行，仍需 Task、Profile 和平台三方授权。command 不调用模型，rounds/model_tokens 为零；非零退出码直接失败，不会进入成功验收。成功退出仍须通过 acceptance 和结果 Schema。命令完成对象为 `{"summary": "Command completed"}`，配置的输出 Schema 应与此兼容。命令输出、退出码及错误保存在工具账本和检查点中。

## 输入物料

1. input_materials 显式声明仓库根目录下的文件；禁止绝对路径、越界路径、重复物料名，单次输入总量上限为 16 MiB。
2. 执行前检查文件存在性与可选 sha256；未通过则拒绝请求，不创建 Execution 或沙箱。
3. 同一份读取内容保存到 Execution 的 `inputs/<name>`，并复制到沙箱 `.harness-inputs/<name>`。
4. Agent 上下文获得业务 payload 和沙箱内可读路径。命令也可直接读取这些路径。
5. `inputs.json` 记录来源、沙箱路径、快照引用、内容哈希与大小，并作为 TaskResult 证据引用返回。
6. 输入目录不参与业务 ChangeSet 与回写；沙箱内副本可被任务修改，Execution 保存的原始输入快照用于追踪。恢复使用既有沙箱和快照，不重新读取可能变化的宿主输入。

旧 input_refs 继续作为描述性引用保留，不自动猜测其含义或下载内容。需要沙箱可读物料的新任务应使用 input_materials。软件适配器已经将节点 context pack 转成显式物料。

## 执行与状态

```mermaid
sequenceDiagram
    participant W as 工作流适配器 / CLI
    participant R as Harness TaskRunner
    participant C as Controller / Store
    participant E as 执行策略
    participant T as ToolRouter / Sandbox
    participant V as Validator
    W->>R: Task + Profile
    R->>R: 校验 Profile 与输入物料
    R->>C: 注册 Task、创建 Execution/Attempt、获取租约
    R->>R: 工作区快照、物料快照及装载
    R->>C: CREATED → VALIDATING → RUNNING
    R->>E: 按 execution.mode 执行
    alt agent
        E->>E: 模型决策循环
    else command
        E->>C: 持久化固定命令意图
    end
    E->>T: 工具调用：权限检查、幂等账本、沙箱执行
    T-->>E: 成功 / 失败 / 超时 / 副作用不确定
    E->>C: 保存检查点和用量
    alt 执行完成
        R->>C: VALIDATING_RESULT
        R->>V: 输出 Schema + acceptance
        V-->>R: 验收报告
        R->>R: 通过后生成变更集、按配置安全回写
        R->>C: SUCCEEDED 或 FAILED，附结果引用
    else 取消、失败、超时
        R->>C: CANCELLED / FAILED / TIMED_OUT
    else 暂停或副作用不确定
        R->>C: 保存可恢复或待核对状态
    end
    R-->>W: TaskResult + 输入/验证/产物证据
    W->>W: 工作流消费结果并决定后续节点
```

Execution 的状态由公共 Controller 管理。暂停保留沙箱，TaskResult 使用 needs_reconciliation 表示尚未完成；恢复依据检查点和账本，已确认的固定命令不会重复执行。不确定副作用沿用原有 Reconciler 判定，不能据此承诺任意外部副作用“恰好一次”。

## 验证与范围

本次验证：全量 pytest 223 项通过、2 项跳过；Harness 中文注释检查与发布门禁均通过。

回归覆盖代码 Agent、报告 Agent、固定命令；输入读取与哈希证据、旧契约载入、无模型凭据的命令执行、权限拒绝、预算不足、取消、超时、非零退出和暂停恢复。原软件生产链路保留正常交付与测试失败返工后生成本地 ZIP 的回归。

测试使用确定性 ModelProvider 和 Fake Sandbox，验证契约、状态转换及路由，不代表真实模型质量、Docker/AppContainer 环境或任意软件任务成功率已获验证。

本阶段完成的是执行层与软件任务输入的解耦。新报告任务可直接调用同一 TaskRunner；把新的报告整条工作流接入发布、编图、调度、最终交付仍属于阶段二至五。
