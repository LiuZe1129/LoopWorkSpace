"""编译已有项目增量交付图；图契约描述节点边界，不伪造执行证据。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from scheduler.node_contracts import HandlerRef
from scheduler.path_security import validate_path_segment
from scheduler.workflow import validate_graph


STAGES = {
    "requirements": ("需求与验收整理", "校验已发布需求与验收关系", ["已发布规格"], ["需求与验收清单"], ["每项需求都有验收依据"]),
    "baseline": ("项目与环境基线", "记录源码、构建环境和资料基线", ["项目资源配置", "已发布规格"], ["项目基线", "环境基线"], ["项目与必要资源可访问"]),
    "source_analysis": ("现有源码分析", "定位相关模块、调用链及现有测试", ["项目基线", "需求与验收清单"], ["源码分析及来源"], ["关键结论可追溯至源码"]),
    "sdk_analysis": ("SDK 接口与约束分析", "根据需求确认接口、示例与调用约束", ["项目基线", "SDK 与知识资料"], ["接口分析及来源", "未解决问题"], ["关键接口和约束具有来源依据"]),
    "impact_design": ("影响评估与设计", "综合源码和接口分析制定增量设计", ["源码分析", "接口分析"], ["影响范围", "设计方案", "验证计划"], ["设计覆盖需求且验证方式明确"]),
    "work_packages": ("工作包拆分", "将设计映射到可验证的工作包", ["设计方案", "需求与验收清单"], ["工作包计划", "需求验收映射"], ["需求和验收均有工作包覆盖"]),
    "integration": ("集成与回归", "对所有工作包合并后的项目运行集成与回归验证", ["所有工作包测试结果", "项目基线"], ["集成与回归报告"], ["指定回归检查通过或已明确处理基线失败"]),
    "final_acceptance": ("最终验收", "对绑定规格执行最终验证并固定证据", ["集成与回归报告", "绑定规格"], ["验收结果", "已验证产物快照"], ["全部必需验收项通过且证据完整"]),
    "delivery": ("交付代码与证据", "交付已验证变更、产物和证据", ["已验证产物快照", "验收结果"], ["代码变更", "交付包", "证据清单"], ["交付物与验收快照哈希一致"]),
}


def _node(id, stage, *, phase, handler=None, **extra):
    label, purpose, inputs, outputs, gates = STAGES[stage]
    return {"id": id, "label": label, "type": stage, "phase": phase,
            "handler": HandlerRef(handler or "existing_project." + stage).to_dict(),
            "purpose": purpose, "input_descriptions": inputs, "output_descriptions": outputs,
            "gate_descriptions": gates, **extra}


def _bind(consumer, port, producer, output, contract):
    consumer.setdefault("inputs", {})[port] = {"node": producer, "output": output, "contract": contract}


def build_graph(plan: dict, *, sdk_required: bool = True) -> dict:
    """从明确的工作包及依赖编译 DAG；仅描述处理器契约，不执行节点。"""
    if not isinstance(plan, dict) or not isinstance(plan.get("work_packages"), list) or not plan["work_packages"]:
        raise ValueError("at least one work package is required")
    if not isinstance(sdk_required, bool):
        raise ValueError("sdk_required must be boolean")
    packages = plan["work_packages"]
    ids = []
    for p in packages:
        if not isinstance(p, dict):
            raise ValueError("work package must be an object")
        id = validate_path_segment(p.get("id", ""), "work package id")
        if id in ids:
            raise ValueError("duplicate work package id")
        for key in ("requirements", "acceptance_criteria"):
            if not isinstance(p.get(key), list) or not p[key] or any(not isinstance(v, str) or not v for v in p[key]):
                raise ValueError(f"{id} requires nonempty {key}")
        ids.append(id)
    nodes = [_node("requirements", "requirements", phase="discovery"),
             _node("baseline", "baseline", phase="discovery"),
             _node("source_analysis", "source_analysis", phase="analysis")]
    edges = [{"source": "requirements", "target": "baseline"}, {"source": "baseline", "target": "source_analysis"}]
    if sdk_required:
        nodes.append(_node("sdk_analysis", "sdk_analysis", phase="analysis"))
        edges.append({"source": "baseline", "target": "sdk_analysis"})
    design = _node("impact_design", "impact_design", phase="design")
    if not sdk_required:
        design["input_descriptions"] = ["源码分析", "需求与验收清单"]
    nodes.extend([design, _node("work_packages", "work_packages", phase="design")])
    edges.extend([{"source": "source_analysis", "target": "impact_design"}, {"source": "impact_design", "target": "work_packages"}])
    if sdk_required:
        edges.append({"source": "sdk_analysis", "target": "impact_design"})
    for p in packages:
        id = p["id"]
        dev, test = id + "_implement", id + "_test"
        common = {"work_package_id": id, "requirements": list(p["requirements"]),
                  "acceptance_criteria": list(p["acceptance_criteria"])}
        nodes.extend([
            {"id": dev, "label": "开发 · " + str(p.get("title") or id), "type": "implementation", "phase": "execution",
             "agent": p.get("agent") or "backend-dev", "handler": HandlerRef("existing_project.implementation").to_dict(),
             "purpose": "根据设计和依据完成增量代码修改", "input_descriptions": ["工作包", "源码与 SDK 依据"],
             "output_descriptions": ["代码变更", "开发自检"], "gate_descriptions": ["变更符合工作包范围"], **common},
            {"id": test, "label": "测试 · " + str(p.get("title") or id), "type": "test", "phase": "execution",
             "agent": "test-agent", "handler": HandlerRef("existing_project.test").to_dict(), "rework_target": dev,
             "purpose": "验证工作包关联的验收项", "input_descriptions": ["工作包变更", "验收规则"],
             "output_descriptions": ["验收结果", "测试证据"], "gate_descriptions": ["关联验收项通过"], **common},
        ])
        edges.extend([{"source": "work_packages", "target": dev}, {"source": dev, "target": test},
                      {"source": test, "target": "integration"}])
    dependencies = plan.get("depends_on", [])
    if not isinstance(dependencies, list):
        raise ValueError("depends_on must be a list")
    for dep in dependencies:
        if not isinstance(dep, dict) or dep.get("source") not in ids or dep.get("target") not in ids or dep["source"] == dep["target"]:
            raise ValueError("invalid work package dependency")
        edges.append({"source": dep["source"] + "_test", "target": dep["target"] + "_implement"})
    nodes.extend([_node("integration", "integration", phase="verification"),
                  _node("final_acceptance", "final_acceptance", phase="verification"),
                  _node("delivery", "delivery", phase="delivery")])
    edges.extend([{"source": "integration", "target": "final_acceptance"}, {"source": "final_acceptance", "target": "delivery"}])
    graph = {"schema_version": "1.0", "workflow_id": "existing-project-delivery", "workflow_version": "1.0.0",
             "nodes": nodes, "edges": edges, "entry_nodes": ["requirements"], "terminal_nodes": ["delivery"],
             "metadata": {"title": "已有项目增量交付", "sdk_required": sdk_required}}
    by_id = {node["id"]: node for node in nodes}
    contracts = {"requirements": "requirements-analysis", "baseline": "project-baseline",
                 "source_analysis": "source-analysis", "sdk_analysis": "sdk-analysis",
                 "impact_design": "impact-design", "work_packages": "work-package-plan",
                 "integration": "integration-report", "final_acceptance": "acceptance-report",
                 "delivery": "delivery-evidence"}
    for id, contract in contracts.items():
        if id in by_id:
            by_id[id]["outputs"] = {"result": contract}
    _bind(by_id["baseline"], "requirements", "requirements", "result", contracts["requirements"])
    for id in ("source_analysis", "sdk_analysis"):
        if id in by_id:
            _bind(by_id[id], "baseline", "baseline", "result", contracts["baseline"])
    for id in ("source_analysis", "sdk_analysis"):
        if id in by_id:
            _bind(by_id["impact_design"], id, id, "result", contracts[id])
    _bind(by_id["work_packages"], "design", "impact_design", "result", contracts["impact_design"])
    for id in ids:
        dev, test = id + "_implement", id + "_test"
        by_id[dev]["outputs"] = {"result": "work-package-change"}
        by_id[test]["outputs"] = {"result": "work-package-test"}
        _bind(by_id[dev], "plan", "work_packages", "result", contracts["work_packages"])
        _bind(by_id[test], "change", dev, "result", "work-package-change")
        _bind(by_id["integration"], "test_" + id, test, "result", "work-package-test")
    for dependency in dependencies:
        source, target = dependency["source"], dependency["target"]
        _bind(by_id[target + "_implement"], "dependency_" + source, source + "_test", "result", "work-package-test")
    for source, target in (("integration", "final_acceptance"), ("final_acceptance", "delivery")):
        _bind(by_id[target], source, source, "result", contracts[source])
    validation = validate_graph(graph)
    if not validation.ok:
        raise ValueError("; ".join(issue.message for issue in validation.issues))
    return graph


def main():
    parser = argparse.ArgumentParser(description="生成已有项目增量交付执行图（仅编译，不启动运行）")
    parser.add_argument("plan", type=Path, help="包含 work_packages 和 depends_on 的执行计划 JSON")
    parser.add_argument("--without-sdk", action="store_true", help="本任务不涉及 SDK")
    args = parser.parse_args()
    print(json.dumps(build_graph(json.loads(args.plan.read_text(encoding="utf-8-sig")), sdk_required=not args.without_sdk), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
