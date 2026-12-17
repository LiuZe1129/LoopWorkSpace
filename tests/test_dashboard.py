import json

from dashboard.server import Reader, criteria


def test_node_detail_projects_model_attempts_and_recorded_decisions(tmp_path):
    def write(path, payload):
        path = tmp_path / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    write(".loop/runs/r/execution-graph.json", {"nodes": [{"id": "test"}]})
    write(".loop/harness/tasks/t/task.json", {"task_id": "t", "source": {"graph_run_id": "r", "node_id": "test"}})
    base = ".loop/harness/executions/e/"
    write(base + "execution.json", {"execution_id": "e", "task_id": "t"})
    write(base + "checkpoints/c.json", {"state": {"pending_decision": {"action": "complete", "result": {"summary": "done"}}}})
    events = [
        {"event_type": "model.call", "payload": {"model": "test", "status": "succeeded", "duration_ms": 120, "usage": {"input_tokens": 10, "output_tokens": 5}}},
        {"event_type": "checkpoint.committed", "payload": {"stage": "model_response", "checkpoint_id": "c"}},
    ]
    (tmp_path / base / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events))
    call, = Reader(tmp_path).node_detail("r", "test", "e")["harness"]["model_calls"]
    assert call["duration_ms"] == 120 and call["usage"]["input_tokens"] == 10
    assert call["decision"]["action"] == "complete"


def test_generation_markers_are_independent_of_acceptance_verdicts():
    spec = {"acceptance_criteria": [{"id": "a"}, {"id": "b", "generation_status": "FAILED"},
                                    {"id": "c", "generation_status": "pending"}]}
    report = {"acceptance_criteria": [{"acceptance_id": "a", "status": "FAIL"}]}
    generated, failed, pending = criteria(spec, report)
    assert generated["status"] == "FAIL" and "generation_status" not in generated
    assert failed["generation_status"] == "failed"
    assert pending["generation_status"] == "pending"


def test_shared_criterion_keeps_each_packages_verdict_and_evidence():
    spec = {"acceptance_criteria": [{"id": "resume", "summary": "Resume download"}]}
    checks = [{"acceptance_id": "resume", "verification_node": node,
               "status": status, "evidence_refs": [node + ".json"]}
              for node, status in [("server_test", "FAIL"), ("client_test", "PASS")]]
    row, = criteria(spec, {"acceptance_criteria": checks})
    assert row["status"] == "FAIL"
    assert [(c["verification_node"], c["status"]) for c in row["checks"]] == [
        ("server_test", "FAIL"), ("client_test", "PASS")]
    assert row["evidence"] == ["server_test.json", "client_test.json"]


def test_live_execution_and_report_are_read_without_writing(tmp_path):
    def record(name, payload):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    snapshot = "specs/maps/published/download/v2/spec-snapshot.json"
    record(snapshot, {"project": "maps", "spec_id": "download", "version": 2,
                      "acceptance_criteria": [{"id": "ac", "summary": "Resume download"}]})
    run = ".loop/runs/r/"
    record(run + "run-state.json", {"run_id": "r", "bound_spec": {"spec_id": "download",
           "version": 2, "snapshot_uri": snapshot}, "current_nodes": ["test"], "status": "RUNNING"})
    record(run + "conformance-report.json", {"acceptance_criteria": [
        {"acceptance_id": "ac", "status": "FAIL", "evidence_refs": ["report"]}]})
    record(run + "events.jsonl", {"type": "node_retry_scheduled", "node_id": "test",
                                  "retry_count": 1, "max_retries": 3, "reason": "timeout"})
    base = ".loop/harness/"
    record(base + "tasks/t/task.json", {"task_id": "t", "graph_run_id": "r", "node_id": "test"})
    record(base + "executions/e/execution.json", {"execution_id": "e", "task_id": "t",
           "attempt_ids": ["a"], "status": "RUNNING"})
    record(base + "executions/e/events.jsonl", {"event_type": "tool.started", "attempt_id": "a",
                                                "payload": {"tool_name": "read_file", "raw": "private"}})

    def inventory():
        return {p.relative_to(tmp_path): (p.stat().st_mtime_ns, p.read_bytes())
                for p in tmp_path.rglob("*") if p.is_file()}

    before = inventory()
    data = Reader(tmp_path).board()
    view = data["tasks"][0]["runs"][0]
    assert view["acceptance"][0]["status"] == "FAIL"
    assert view["nodes"][0]["executions"][0]["events"] == [
        {"event_type": "tool.started", "attempt_id": "a", "tool_name": "read_file"}]
    assert view["events"] == [{"type": "node_retry_scheduled", "node_id": "test",
                               "retry_count": 1, "max_retries": 3, "reason": "timeout"}]
    assert view["nodes"][0]["executions"][0]["result"] == {}
    assert before == inventory()


def test_empty_workspace_is_read_only(tmp_path):
    assert Reader(tmp_path).board() == {"tasks": [], "warnings": []}
    assert not list(tmp_path.iterdir())


def test_graphflow_source_connects_failure_to_node(tmp_path):
    base = tmp_path / ".loop" / "harness"
    task = base / "tasks" / "t" / "task.json"
    execution = base / "executions" / "e" / "execution.json"
    task.parent.mkdir(parents=True)
    execution.parent.mkdir(parents=True)
    task.write_text(json.dumps({"task_id": "t", "source": {
        "graph_run_id": "run", "node_id": "implement"}}))
    execution.write_text(json.dumps({"execution_id": "e", "task_id": "t"}))
    (execution.parent / "result.json").write_text(json.dumps({
        "status": "failed", "failure_kind": "model",
        "error": {"code": "invalid_structured_output", "message": "missing tool_name"}}))
    result = Reader(tmp_path).executions()[("run", "implement")][0]["result"]
    assert result["error_code"] == "invalid_structured_output"
    assert result["error_message"] == "missing tool_name"


def test_node_detail_reads_persisted_messages_and_checks_membership(tmp_path, monkeypatch):
    import pytest
    def record(path, data):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(data), encoding="utf-8")

    monkeypatch.setenv("GLM_API_KEY", "very-secret-key-123")
    run = ".loop/runs/r/"
    record(run + "execution-graph.json", {"nodes": [{"id": "planning_node"}]})
    record(run + "context-packs/planning_node.json", {"input": "requirements"})
    record(run + "artifacts/planning_node.json", {"status": "success"})
    record(run + "execution-plan.json", {"work_packages": [{"id": "wp"}]})
    record(".loop/harness/tasks/t/task.json", {"task_id": "t",
        "source": {"graph_run_id": "r", "node_id": "planning_node"}})
    record(".loop/harness/executions/e/execution.json", {
        "task_id": "t", "execution_id": "e", "checkpoint_ref": "cp"})
    record(".loop/harness/executions/e/checkpoints/cp.json", {"state": {"messages": [
        {"role": "assistant", "content": "Bearer very-secret-key-123"},
        {"role": "user", "content": "Tool Observation:\n{\"status\":\"succeeded\"}"}]}})
    reader = Reader(tmp_path)
    detail = reader.node_detail("r", "planning_node", "e")
    assert detail["context"]["input"] == "requirements"
    assert detail["plan"]["work_packages"][0]["id"] == "wp"
    assert "very-secret-key-123" not in json.dumps(detail)
    assert len(detail["harness"]["messages"]) == 2
    with pytest.raises(ValueError):
        reader.node_detail("r", "planning_node", "../other")
