"""增量开发第二版图契约；处理器尚未注册，不能作为可执行工作流。"""
from scheduler.node_contracts import HandlerRef
from scheduler.path_security import validate_path_segment
from scheduler.workflow import validate_graph


STAGES = {
    "intake": ("接收需求", "需求草案", "目标项目与期望变化明确"),
    "resources": ("确认项目与资源", "项目资源清单", "必需资源可访问"),
    "analysis": ("分析项目并制定方案", "分析与设计方案", "关键结论有来源依据"),
    "plan": ("规划工作包与日志验收", "工作包与采集方案草案", "需求和验收思路覆盖完整"),
    "instrument": ("准备基线采集版本", "基线采集版本", "诊断变更及版本已记录"),
    "baseline_input": ("人工采集基线日志", "基线日志证据", "用户确认且日志检查通过"),
    "criteria": ("完善需求与验收条件", "REQ-ACC 草案", "验收条件和证据要求明确"),
    "publish": ("发布 SPEC 快照", "SPEC 快照", "需求、验收项和工作包覆盖完整"),
    "develop": ("工作包开发", "代码变更", "开发结果与工作包对应"),
    "build": ("构建待验收版本", "待验收版本", "构建成功且版本可追溯"),
    "candidate_input": ("人工采集改动后日志", "验收日志证据", "用户确认且日志检查通过"),
    "accept": ("工作包验收", "验收报告", "所有必需验收项有通过证据"),
    "integration": ("集成与回归", "集成回归报告", "约定的检查通过"),
    "cleanup": ("处理临时诊断代码", "诊断代码处理记录", "按任务约定完成清理或保留"),
    "final": ("最终验收", "最终验收报告", "清理后的交付版本验证通过"),
    "delivery": ("交付", "交付清单", "交付版本与最终验收一致"),
}

# 仅为节点声明角色意图；运行时仍需绑定经过版本固定的 AgentProfile。
AGENTS = {"analysis": "project-analyst", "plan": "project-analyst", "instrument": "developer",
          "criteria": "acceptance-analyst", "develop": "developer", "accept": "acceptance-analyst",
          "cleanup": "developer"}


def build_incremental_graph(plan):
    """编译串行工作包图；不注册处理器，不声称节点可执行。"""
    if not isinstance(plan, dict) or not isinstance(plan.get("work_packages"), list) or not plan["work_packages"]:
        raise ValueError("at least one work package is required")
    packages = plan["work_packages"]
    seen = set()
    for package in packages:
        if not isinstance(package, dict) or not isinstance(package.get("id"), str):
            raise ValueError("work package requires an id")
        ident = validate_path_segment(package["id"], "work package id")
        if ident in seen:
            raise ValueError("duplicate work package id")
        seen.add(ident)
        for field in ("requirements", "acceptance_criteria"):
            if not isinstance(package.get(field), list) or not package[field] or any(not isinstance(x, str) or not x.strip() for x in package[field]):
                raise ValueError(f"{ident} requires nonempty {field}")
    positions = {package["id"]: index for index, package in enumerate(packages)}
    dependencies = plan.get("depends_on", [])
    if not isinstance(dependencies, list):
        raise ValueError("depends_on must be a list")
    for dependency in dependencies:
        if (not isinstance(dependency, dict) or dependency.get("source") not in positions
                or dependency.get("target") not in positions
                or positions[dependency["source"]] >= positions[dependency["target"]]):
            raise ValueError("dependencies must refer to packages in execution order")
    nodes, edges = [], []
    def add(ident, stage, previous=None, **extra):
        label, output, gate = STAGES[stage]
        node = {"id": ident, "label": label, "type": stage,
                "handler": HandlerRef("existing_project_v2." + stage).to_dict(),
                "purpose": label, "input_descriptions": ["任务输入" if previous is None else STAGES[previous[1]][1]],
                "output_descriptions": [output], "gate_descriptions": [gate], **extra}
        if stage in AGENTS:
            node["agent"] = AGENTS[stage]
        if stage in {"baseline_input", "candidate_input"}:
            node["interaction"] = {"kind": "manual_log", "confirmation_required": True,
                                   "phase": "baseline" if stage == "baseline_input" else "candidate"}
        nodes.append(node)
        if previous:
            edges.append({"source": previous[0], "target": ident})
        return ident, stage
    previous = None
    for stage in ("intake", "resources", "analysis", "plan", "instrument", "baseline_input", "criteria", "publish"):
        previous = add(stage, stage, previous)
    for p in packages:
        ident = p["id"]
        common = {"work_package_id": ident, "requirements": list(p["requirements"]),
                  "acceptance_criteria": list(p["acceptance_criteria"])}
        for stage in ("develop", "build", "candidate_input", "accept"):
            extra = dict(common)
            if stage == "accept":
                extra["rework_target"] = ident + "_develop"
            previous = add(ident + "_" + stage, stage, previous, **extra)
    for stage in ("integration", "cleanup", "final", "delivery"):
        previous = add(stage, stage, previous)
    graph = {"schema_version": "1.0", "workflow_id": "existing-project-delivery", "workflow_version": "2.0.0",
             "nodes": nodes, "edges": edges, "entry_nodes": ["intake"], "terminal_nodes": ["delivery"],
             "metadata": {"title": "已有项目增量开发", "implementation_status": "design_only"}}
    validation = validate_graph(graph)
    if not validation.ok:
        raise ValueError("; ".join(issue.message for issue in validation.issues))
    return graph
