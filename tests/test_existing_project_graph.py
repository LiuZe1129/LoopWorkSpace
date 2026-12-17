import json
import subprocess
import sys

import pytest

from scheduler.workflows.existing_project.graph import build_graph


def package(name):
    return {"id": name, "title": name, "requirements": ["REQ-" + name], "acceptance_criteria": ["ACC-" + name]}


def test_graph_parallel_analysis_and_independent_packages():
    graph = build_graph({"work_packages": [package("a"), package("b")], "depends_on": []})
    edges = {(e["source"], e["target"]) for e in graph["edges"]}
    assert {("baseline", "source_analysis"), ("baseline", "sdk_analysis"),
            ("source_analysis", "impact_design"), ("sdk_analysis", "impact_design")} <= edges
    assert ("a_test", "b_implement") not in edges
    assert {("a_test", "integration"), ("b_test", "integration")} <= edges
    test = next(n for n in graph["nodes"] if n["id"] == "a_test")
    assert test["rework_target"] == "a_implement" and test["acceptance_criteria"] == ["ACC-a"]
    assert test["inputs"]["change"] == {"node": "a_implement", "output": "result", "contract": "work-package-change"}
    assert all(n.get("input_descriptions") and n.get("output_descriptions") and n.get("gate_descriptions") for n in graph["nodes"])


def test_graph_respects_package_dependencies_and_optional_sdk():
    plan = {"work_packages": [package("a"), package("b")], "depends_on": [{"source": "a", "target": "b"}]}
    graph = build_graph(plan, sdk_required=False)
    assert "sdk_analysis" not in {n["id"] for n in graph["nodes"]}
    assert {"source": "a_test", "target": "b_implement"} in graph["edges"]
    b = next(n for n in graph["nodes"] if n["id"] == "b_implement")
    assert b["inputs"]["dependency_a"]["node"] == "a_test"


def test_graph_rejects_missing_coverage_and_cycles():
    with pytest.raises(ValueError):
        build_graph({"work_packages": [{"id": "a", "requirements": [], "acceptance_criteria": ["acc"]}]})
    with pytest.raises(ValueError, match="DAG"):
        build_graph({"work_packages": [package("a"), package("b")], "depends_on": [
            {"source": "a", "target": "b"}, {"source": "b", "target": "a"}]})
    with pytest.raises(ValueError):
        build_graph({"work_packages": [package("../bad")]})


def test_cli_compiles_graph_without_starting_execution(tmp_path):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"work_packages": [package("a")]}))
    result = subprocess.run([sys.executable, "-m", "scheduler.workflows.existing_project.graph", str(plan)],
                            text=True, capture_output=True, check=True)
    assert json.loads(result.stdout)["workflow_id"] == "existing-project-delivery"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["plan.json"]


def test_registered_workflow_refuses_execution_without_handlers():
    from scheduler.node_contracts import HandlerRegistry
    from scheduler.workflow import WorkflowAssembly, WorkflowRegistry, compile_workflow
    from scheduler.workflows.existing_project.workflow import register_existing_project_workflow
    registry = WorkflowRegistry(HandlerRegistry())
    ref = register_existing_project_workflow(registry)
    with pytest.raises(ValueError, match="handler not registered"):
        compile_workflow(registry, ref, {"plan": {"work_packages": [package("a")]}}, WorkflowAssembly())
