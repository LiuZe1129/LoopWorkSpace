import pytest

from scheduler.workflows.existing_project.incremental_graph import build_incremental_graph
from scheduler.workflows.existing_project.log_evidence import inspect_log, verify_log


def test_graph_orders_human_gates_and_serializes_packages():
    def package(name):
        return {"id": name, "requirements": ["REQ-" + name], "acceptance_criteria": ["ACC-" + name]}
    graph = build_incremental_graph({"work_packages": [package("a"), package("b")]})
    edges = {(e["source"], e["target"]) for e in graph["edges"]}
    assert {("instrument", "baseline_input"), ("baseline_input", "criteria"),
            ("criteria", "publish"), ("a_build", "a_candidate_input"),
            ("a_candidate_input", "a_accept"), ("a_accept", "b_develop"),
            ("cleanup", "final"), ("final", "delivery")} <= edges
    assert next(n for n in graph["nodes"] if n["id"] == "a_accept")["rework_target"] == "a_develop"


def test_log_inspection_and_integrity(tmp_path):
    path = tmp_path / "baseline.log"
    path.write_text("start\nconnected\n", encoding="utf-8")
    receipt = inspect_log(tmp_path, path.name, required_text=["connected"])
    assert verify_log(tmp_path, receipt) == receipt
    path.write_text("connected but changed", encoding="utf-8")
    with pytest.raises(ValueError, match="differs"):
        verify_log(tmp_path, receipt)
    with pytest.raises(ValueError, match="missing required"):
        inspect_log(tmp_path, path.name, required_text=["success"])
    with pytest.raises(ValueError):
        inspect_log(tmp_path, "../baseline.log")


def test_log_rejects_symlinks(tmp_path):
    (tmp_path / "actual").write_text("content")
    (tmp_path / "link").symlink_to(tmp_path / "actual")
    with pytest.raises(ValueError, match="symlink"):
        inspect_log(tmp_path, "link")


def test_graph_rejects_reverse_dependencies():
    packages = [{"id": n, "requirements": ["REQ"], "acceptance_criteria": ["ACC"]} for n in ("a", "b")]
    with pytest.raises(ValueError, match="execution order"):
        build_incremental_graph({"work_packages": packages, "depends_on": [{"source": "b", "target": "a"}]})
