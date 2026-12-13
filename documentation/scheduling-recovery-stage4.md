# 阶段四：调度、节点状态与恢复解耦

实现日期：2026-12-13。

阶段三创建的新运行在绑定快照中固定 runtime_engine=lifecycle.v1，进入统一生命周期引擎。旧运行保留原兼容入口，不在读取时自动迁移。阶段五仍负责默认发布入口的切换和通用业务交付。

## 改动前后

| 项目 | 改动前 | 新运行 |
| --- | --- | --- |
| 失败判断 | 默认软件节点类型、部分错误文本 | NodeError 结构化分类与固定 runtime 策略 |
| 返工目标 | 调度器识别 test/work_package_id | 工作流声明 rework_target 或策略映射 |
| 状态提交 | 多处直接写状态 | 生命周期命令入口、版本比较、状态前置条件 |
| 节点结果失效 | 清理部分软件文件 | 撤销受影响节点有效引用，保留历史回执和快照 |
| 等待 | 软件规格变更或人工审核 | 条件、责任方、关联尝试、期限和等待 ID |
| 中断恢复 | 部分已确认回执恢复 | worker 扫描原绑定，恢复状态命令并核对执行回执 |
| 重试推进 | 依赖再次调用执行器 | 持久化重试到期时间，由 worker 自动推进 |
| 终态重开 | 部分旧入口支持 | 显式新 generation，旧代次回执不能用于新的执行尝试 |

## 代码

- scheduler/lifecycle.py：RuntimeStore、LifecycleEngine、策略检查、等待解除和运行控制。
- scheduler/worker.py：扫描器、单次 tick、持续 serve 与 CLI。
- scheduler/workflow_loaders.py：内置软件、报告的恢复装配；第三种工作流可以传入自己的 loader。
- scheduler/runtime_cli.py：等待解除、取消、替代、终态重开。
- scheduler/runs.py：增加 state_version、runtime 和 RETRY_WAIT 状态投影。
- scheduler/workflows/software/compiler.py：在软件测试节点声明返工目标，动态新增节点同样携带声明。
- scheduler/workflow.py：创建时固定生命周期版本及策略，修订时校验策略目标。
- tests/test_lifecycle_stage4.py：异常路径与恢复回归。

调度器原来的软件恢复与返工分支仅供 legacy 路径使用，新生命周期引擎不根据软件工作流名称、软件节点 ID 或工作包字段选择动作。软件包解释软件输入和生成返工声明。

## 状态与尝试

NodeRun 的状态由运行事实统一投影：PENDING、READY、RUNNING、RETRY_WAIT、WAITING_INPUT、SUCCEEDED、FAILED、CANCELLED。NodeAttempt 仍使用 dispatched、result_ready、committing、committed 等回执阶段，二者职责不同。

重试创建新的尝试身份；返工撤销目标及下游节点的有效成功状态和产物引用，保存 invalidations 记录，不删除历史尝试与产物快照。重开递增 generation，只对显式目标及其下游失效，未失效的上游结果仍可作为输入。

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> READY: 上游有效结果齐备
    READY --> RUNNING: 持久化领取
    RUNNING --> SUCCEEDED: 验证并提交成功回执
    RUNNING --> RETRY_WAIT: 可重试且预算未耗尽
    RETRY_WAIT --> READY: 到达重试时间
    RUNNING --> WAITING_INPUT: 缺输入、审批或对账
    WAITING_INPUT --> READY: 对应条件满足后创建新尝试
    RUNNING --> FAILED: 不可重试或预算耗尽
    SUCCEEDED --> PENDING: 显式返工撤销有效性，保留历史
```

所有必要节点及声明终结节点成功、证据生成通过后才进入 DONE。不满足依赖或没有成功回执，不能提交节点完成。

## 状态提交与恢复

每个状态命令先写 transitions/版本.json，包含目标状态、状态哈希、事件与版本；完整命令落盘后，再重放到 run-state.json 和事件日志。运行锁覆盖领取、执行及状态转换，状态版本阻止陈旧写入。

- 命令文件写入前中断：没有提交，恢复读取旧状态。
- 命令落盘后、状态写入前中断：重放命令。
- 状态写入后、事件追加前中断：按 transition_id 补齐事件。
- 节点回执已保存、状态提交前中断：核验回执后提交，不再次调用处理器。
- Harness 已成功、外层回执尚未保存：使用关联执行结果及处理器 recover 恢复回执，不重复提交 Task。
- 没有可信结果：进入 reconciliation 等待，审批按钮不能绕过对账。

transitions 是状态提交事实源，events.jsonl 是可修复的查询日志。证据清单收录完成前已有的状态命令。锁按整个运行持有，本阶段采用串行执行，不是分布式租约或节点并发执行。

## 工作流策略

通过 WorkflowAssembly.config_refs 的 runtime 配置固定：

```json
{
  "max_retries": 3,
  "retry_delay_seconds": 10,
  "wait_timeout_seconds": 86400,
  "run_timeout_seconds": 86400,
  "wait_owner": "operator",
  "rework_targets": {"review": "draft"},
  "wait_input_schema": {
    "type": "object",
    "required": ["materials"]
  }
}
```

返工目标必须是当前节点的上游节点；新增图修订继续核验。结构化错误明确 retryable=true，且没有要求 fail，才允许预算内重试。max_retries 是失败节点的重试预算，首次执行不计入。

默认等待和运行期限均为一天。worker 扫描时执行到期检查；这些期限不具备强制终止阻塞进程的能力，Harness 执行超时仍由执行层控制。

## 等待协议

等待记录包含 ID、原因、节点、尝试、责任方、解除条件和截止时间。

| 原因 | 解除方式 |
| --- | --- |
| human | approve 后重新执行节点，或 reject 后升级终止 |
| materials | provide 且通过工作流输入 Schema，材料进入下一尝试的 run_snapshot.runtime.provided_inputs |
| spec_change | 等待业务输入处理；不能仅通过批准解除 |
| reconciliation | worker 查到可信执行回执后恢复；结果不明时继续等待，最终超时升级 |

新材料不会静默覆盖已绑定输入或软件 SPEC。软件 SPEC 版本变化仍需软件包创建绑定新版本的运行，并显式替代旧运行；本阶段未提供在途 SPEC 迁移工具。没有配置输入契约的等待不能用 provide 绕过。

不可确认副作用的执行不会自动重放。相关等待可拒绝或到期升级；已知回执可以自动恢复。外部系统特定的取消、回滚与对账操作需要对应执行适配器提供证据，不把任意人工文本当作成功回执。

## 使用

扫描一次：

```powershell
python -m scheduler.worker --root . --once
```

持续推进（在终端前台运行）：

```powershell
python -m scheduler.worker --root . --interval 1
```

worker 扫描绑定生命周期引擎的新运行。缺失实现版本返回明确错误，不更换绑定。自定义包通过 --loader package.module:function 接入，函数接收 root、binding，返回 WorkflowRegistry。内置软件 loader 需要已配置的真实 Harness 环境；离线测试显式注入测试运行时。

等待 ID 从 run-state.json 的 runtime.wait 获取：

```powershell
python -m scheduler.runtime_cli --root . resolve-wait report-demo WAIT_ID --action approve
python -m scheduler.runtime_cli --root . resolve-wait report-demo WAIT_ID --action provide --evidence materials/input.json
python -m scheduler.runtime_cli --root . reopen report-demo report
python -m scheduler.runtime_cli --root . cancel report-demo
python -m scheduler.runtime_cli --root . supersede report-demo
```

取消或替代在途结果尚未核对的运行会被拒绝。取消和被替代的运行不能直接重开。DONE、FAILED、ESCALATED 可在没有未核对在途执行时显式重开。

worker --once 返回码：0 表示本次扫描没有待推进状态或错误，1 表示失败/升级或加载错误，2 表示仍在执行或等待。持续 worker 不负责系统开机自启，部署方应由进程管理器维持。

## 验收范围

验证结果：全量回归 287 项通过、2 项跳过；阶段四专项 21 项通过；最终重开与软件审批补查 3 项通过。Harness 发布门禁、中文注释检查与新增模块编译检查通过。

专项覆盖报告的定时重试、预算耗尽、返工失效、资料校验、批准、拒绝、等待超时、运行期限、双执行器竞争、陈旧版本、状态日志重放、回执后中断、终态重开、缺版本与 CLI；软件图覆盖返工、Harness 成功后中断恢复、本地 ZIP、通用审批协议。

真实模型、远程沙箱和外部交付基础设施未在本次离线回归中验收。默认软件 publish-spec 兼容入口和旧历史运行仍走旧实现，统一发布入口切换属于阶段五。本阶段不提供多 Task 节点、分布式并发或在途工作流版本迁移。
