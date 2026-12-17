# 已有项目增量交付执行图（首版）

工作流标识为 `existing-project-delivery@1.0.0`。当前实现提供执行图编译器、节点的输入／输出及门禁描述、工作包依赖及版本化工作流定义；**尚未实现或注册对应的业务节点处理器、知识库检索、生产发布入口和最终交付契约，因此当前不能启动真实任务或将门禁描述当作实际验证结果。** 编译运行绑定时缺少处理器会明确失败。

## 编译图

准备计划 JSON，至少包含每个工作包的编号、需求和验收项：

```json
{
  "work_packages": [
    {"id": "wp-camera", "title": "设备接入", "agent": "client-dev", "requirements": ["REQ-001"], "acceptance_criteria": ["ACC-001"]},
    {"id": "wp-ui", "title": "界面展示", "agent": "client-dev", "requirements": ["REQ-002"], "acceptance_criteria": ["ACC-002"]}
  ],
  "depends_on": [{"source": "wp-camera", "target": "wp-ui"}]
}
```

```bash
python3 -m scheduler.workflows.existing_project.graph plan.json
```

不涉及 SDK 时可加 `--without-sdk`。默认生成 SDK 分析节点。该命令只输出 JSON，不发布规格、不执行节点、不修改项目。

## 图的边界

- 需求与验收整理 → 项目与环境基线 → 源码分析与 SDK 分析（可并行）→ 影响评估与设计 → 工作包拆分。
- 每个工作包展开开发和测试节点，测试节点声明对应开发节点为返工目标；独立工作包没有强制串行，显式依赖从前置测试连接到后续开发。
- 所有工作包测试完成后进入集成回归、最终验收和交付。
- 节点中的输入、输出和门禁描述是设计契约；`inputs` 和 `outputs` 是引擎可校验的产物类型关联，不等同于已存在的产物或已执行的检查。
- 计划缺少需求或验收项、存在重复编号、错误依赖或循环依赖时拒绝编图。

## 后续实现

需要实现并注册节点处理器和可验证的产物契约，增加需求覆盖、项目／知识／SDK 清单、源码和 SDK 分析依据、工作包规划、集成回归、最终交付等逻辑，再接入发布、恢复和看板。不可将图中 `gate_descriptions` 的文字作为门禁已通过的证据。
