"""Stage two: registered handlers, attempt receipts and one-Task delegation."""
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from harness.contracts import ExecutionConfig, Task, TaskBudget, TaskPermissions, WorkspaceConfig
from harness.runtime_factory import RuntimeFactory
from scheduler.drg import calculate_graph_hash, compile_execution_graph
from scheduler.executor import DRGExecutor
from scheduler.harness_execution import HarnessHandler
from scheduler.node_contracts import HandlerRef, HandlerRegistration, HandlerRegistry, NodeResult
from scheduler.node_attempts import NodeAttemptStore
from scheduler.plans import generate_execution_plan
from scheduler.role_contracts import ToolContract
from scheduler.runs import GraphRunStore, read_json, write_json
from scheduler.workflows.software.bindings import build_bindings
from tests.test_scheduler_runtime import write_snapshot
from tests.test_harness_generic_tasks import profile
from tests.test_harness_stage4 import LoopSandboxRuntime


@pytest.fixture
def project():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        store = GraphRunStore(root)
        store.create(write_snapshot(root), run_id="run-001")
        generate_execution_plan(root, "run-001")
        compile_execution_graph(root, "run-001")
        yield root, store


def setup_custom(project, callback, *, max_tasks=0, recover=None, required_tools=()):
    root, store = project
    registry, resolver, roles, artifacts, _ = build_bindings(root, "mock")
    ref = HandlerRef("reports.render")
    registry.register(HandlerRegistration(ref, callback, required_artifacts=("report",),
                                           required_tools=required_tools, max_tasks=max_tasks, recover=recover))
    roles["analyst"] = ToolContract("analyst", {"governance"}, ["shell_exec"], [".loop/**"],
        [".loop/runs/{run_id}/**"], {"report", "node-result"})
    graph_path = store.run_dir("run-001") / "execution-graph.json"
    graph = read_json(graph_path)
    graph["nodes"][0].update(handler=ref.to_dict(), agent="analyst")
    graph["content_hash"] = calculate_graph_hash(graph)
    write_json(graph_path, graph)
    executor = DRGExecutor(root, execution_mode="mock", handler_registry=registry,
        binding_resolver=resolver, role_contracts=roles, artifact_types=artifacts)
    return executor, graph


def report(context):
    with pytest.raises(TypeError):
        context.node["id"] = "changed"
    with pytest.raises(TypeError):
        context.run_snapshot["status"] = "DONE"
    path = context.artifact_dir / "report.md"
    path.write_text("report-v1")
    return NodeResult("success", "Report created", [{
        "type": "report", "path": path.relative_to(context.root).as_posix(), "description": "Report",
    }])


def test_register_new_role_and_handler_without_dispatch_branches(project):
    executor, _ = setup_custom(project, report)
    result = executor.run("run-001", max_steps=1)
    assert result.status == "RUNNING"
    state = project[1].read_state("run-001")
    assert state.completed_nodes == ["spec_binding_node"]
    record = executor.attempt_store.latest(state, "spec_binding_node")
    assert record["status"] == "committed"
    assert record["handler"]["id"] == "reports.render"
    assert record["task_id"] is None
    receipt = read_json(project[0] / record["result_ref"])
    assert (project[0] / receipt["artifacts"][0]["path"]).read_text() == "report-v1"


def test_registry_rejects_duplicate_version_and_multiple_tasks():
    registry = HandlerRegistry()
    entry = HandlerRegistration(HandlerRef("x"), report)
    registry.register(entry)
    with pytest.raises(ValueError):
        registry.register(entry)
    with pytest.raises(ValueError):
        registry.resolve(HandlerRef("x", "2.0"))
    with pytest.raises(ValueError):
        HandlerRegistration(HandlerRef("x"), report, max_tasks=2)


def test_preflight_reports_all_missing_bindings_before_dispatch(project):
    executor, graph = setup_custom(project, report)
    graph["nodes"][0]["handler"]["version"] = "missing"
    graph["nodes"][1]["handler"]["id"] = "unknown"
    graph["content_hash"] = calculate_graph_hash(graph)
    write_json(project[1].run_dir("run-001") / "execution-graph.json", graph)
    result = executor.run("run-001")
    assert result.status == "INVALID_HANDLER"
    assert len([i for i in result.issues if i.code == "handler.preflight"]) == 2
    assert project[1].read_state("run-001").attempts == {}
    assert not (project[1].run_dir("run-001") / "node-attempts").exists()


def test_preflight_rejects_role_permission_expansion(project):
    executor, _ = setup_custom(project, report, required_tools=("write_file",))
    result = executor.run("run-001")
    assert result.status == "INVALID_HANDLER"
    assert project[1].read_state("run-001").attempts == {}


def test_duplicate_result_is_idempotent_conflict_is_rejected(project):
    executor, _ = setup_custom(project, report)
    executor.run("run-001", max_steps=1)
    state = project[1].read_state("run-001")
    record = executor.attempt_store.latest(state, "spec_binding_node")
    saved = executor.attempt_store.result("run-001", record["attempt_id"])
    assert executor.attempt_store.receive("run-001", record["attempt_id"], saved) is False
    with pytest.raises(ValueError, match="conflicting"):
        executor.attempt_store.receive("run-001", record["attempt_id"], replace(saved, summary="different"))


def test_recovery_commits_saved_receipt_without_reexecuting_handler(project):
    calls = []
    def callback(context):
        calls.append(1)
        return report(context)
    executor, _ = setup_custom(project, callback)
    with patch.object(executor, "complete_node", side_effect=SystemExit("crash before state commit")):
        with pytest.raises(SystemExit):
            executor.run("run-001", max_steps=1)
    assert len(calls) == 1
    executor.run("run-001", max_steps=1)
    assert len(calls) == 1
    state = project[1].read_state("run-001")
    assert state.completed_nodes == ["spec_binding_node"]
    assert executor.attempt_store.latest(state, "spec_binding_node")["status"] == "committed"


def command_handler(project, sandbox, callback=None):
    root, _ = project
    runtime = RuntimeFactory(root, sandbox_runtime=sandbox).build()
    p = profile()
    def build(context, profile):
        return Task(context.attempt_id, context.run_id, context.node_id, "fixed command",
                    profile.to_ref(), TaskPermissions(("shell_exec",)), TaskBudget(),
                    workspace=WorkspaceConfig(mode="none"),
                    execution=ExecutionConfig("command", ("echo", "ok")))
    handler = HarnessHandler(runtime.runner, lambda _: p, build, "report")
    return handler, runtime


def test_harness_link_is_persisted_before_sandbox_execution(project):
    sandbox = LoopSandboxRuntime()
    handler, runtime = command_handler(project, sandbox)
    create = sandbox.create
    seen = []
    def check(spec):
        state = project[1].read_state("run-001")
        record = NodeAttemptStore(project[0]).latest(state, "spec_binding_node")
        assert record["execution_id"] is not None
        assert record["task_id"] is not None
        seen.append(record)
        return create(spec)
    sandbox.create = check
    executor, _ = setup_custom(project, handler, max_tasks=1, recover=handler.recover)
    executor.run("run-001", max_steps=1)
    assert len(seen) == 1
    assert len(runtime.controller.task_store.list_executions()) == 1
    state = project[1].read_state("run-001")
    assert state.completed_nodes == ["spec_binding_node"]


def test_second_task_submission_is_blocked(project):
    sandbox = LoopSandboxRuntime()
    handler, runtime = command_handler(project, sandbox)
    def double(context):
        handler(context)
        return handler(context)
    executor, _ = setup_custom(project, double, max_tasks=1)
    result = executor.run("run-001", max_steps=1)
    assert result.status == "AWAITING_HUMAN"
    assert len(runtime.controller.task_store.list_executions()) == 1


def test_non_delegating_handler_cannot_submit_task(project):
    sandbox = LoopSandboxRuntime()
    handler, runtime = command_handler(project, sandbox)
    executor, _ = setup_custom(project, handler, max_tasks=0)
    executor.run("run-001", max_steps=1)
    assert runtime.controller.task_store.list_executions() == []
    assert project[1].read_state("run-001").completed_nodes == []


def test_recover_harness_result_without_second_execution(project):
    sandbox = LoopSandboxRuntime()
    handler, runtime = command_handler(project, sandbox)
    executor, _ = setup_custom(project, handler, max_tasks=1, recover=handler.recover)
    with patch.object(handler, "map_result", side_effect=SystemExit("crash after Harness")):
        with pytest.raises(SystemExit):
            executor.run("run-001", max_steps=1)
    executor.run("run-001", max_steps=1)
    assert len(runtime.controller.task_store.list_executions()) == 1
    assert project[1].read_state("run-001").completed_nodes == ["spec_binding_node"]


def test_association_failure_stops_before_sandbox(project):
    sandbox = LoopSandboxRuntime()
    handler, runtime = command_handler(project, sandbox)
    executor, _ = setup_custom(project, handler, max_tasks=1, recover=handler.recover)
    with patch.object(executor.attempt_store, "link_execution", side_effect=OSError("disk failure")):
        result = executor.run("run-001", max_steps=1)
    assert result.status == "AWAITING_HUMAN"
    assert sandbox.handles == {}
    execution, = runtime.controller.task_store.list_executions()
    assert execution.status.value == "FAILED"


def test_retry_keeps_previous_receipt_and_artifact_snapshot(project):
    executor, graph = setup_custom(project, report)
    executor.run("run-001", max_steps=1)
    state = project[1].read_state("run-001")
    old = executor.attempt_store.latest(state, "spec_binding_node")
    old_receipt = read_json(project[0] / old["result_ref"])
    state.completed_nodes.clear()
    executor.start_node(state, "spec_binding_node")
    executor.execute_node("run-001", graph, state, graph["nodes"][0])
    new = executor.attempt_store.latest(state, "spec_binding_node")
    assert old["attempt_id"] != new["attempt_id"]
    assert (project[0] / old_receipt["artifacts"][0]["path"]).read_text() == "report-v1"
    assert read_json(project[0] / old["result_ref"]) == old_receipt


def test_duplicate_state_commit_does_not_duplicate_artifacts(project):
    executor, graph = setup_custom(project, report)
    executor.run("run-001", max_steps=1)
    state = project[1].read_state("run-001")
    record = executor.attempt_store.latest(state, "spec_binding_node")
    receipt = executor.attempt_store.result("run-001", record["attempt_id"])
    before = state.to_dict()
    executor.complete_node(state, graph["nodes"][0], receipt)
    assert state.to_dict() == before


def test_stale_first_result_rejected_after_generation_changes(project):
    def interrupted(context):
        raise SystemExit("interrupted before receipt")
    executor, _ = setup_custom(project, interrupted)
    with pytest.raises(SystemExit):
        executor.run("run-001", max_steps=1)
    state = project[1].read_state("run-001")
    record = executor.attempt_store.latest(state, "spec_binding_node")
    state.generation += 1
    project[1].write_state(state)
    with pytest.raises(ValueError, match="stale"):
        executor.attempt_store.receive("run-001", record["attempt_id"], NodeResult("failed", "late result"))


def test_changed_artifact_blocks_recovery_instead_of_reexecuting(project):
    calls = []
    def callback(context):
        calls.append(1)
        return report(context)
    executor, _ = setup_custom(project, callback)
    with patch.object(executor, "complete_node", side_effect=SystemExit("crash before commit")):
        with pytest.raises(SystemExit):
            executor.run("run-001", max_steps=1)
    state = project[1].read_state("run-001")
    record = executor.attempt_store.latest(state, "spec_binding_node")
    receipt = executor.attempt_store.result("run-001", record["attempt_id"])
    (project[0] / receipt.artifacts[0]["path"]).write_text("changed")
    result = executor.run("run-001", max_steps=1)
    assert result.status == "AWAITING_HUMAN"
    assert calls == [1]


def test_attempt_state_cannot_skip_receipt(project):
    def interrupted(context):
        raise SystemExit("interrupted")
    executor, _ = setup_custom(project, interrupted)
    with pytest.raises(SystemExit):
        executor.run("run-001", max_steps=1)
    state = project[1].read_state("run-001")
    record = executor.attempt_store.latest(state, "spec_binding_node")
    with pytest.raises(ValueError, match="illegal"):
        executor.attempt_store.mark("run-001", record["attempt_id"], "committed")


def test_preflight_collects_profile_io_errors_before_execution(project):
    executor, graph = setup_custom(project, report)
    def broken_profile(node):
        raise OSError("profile file is unavailable")
    ref = HandlerRef("reports.profile-check")
    executor.handlers.register(HandlerRegistration(ref, report, preflight=broken_profile))
    graph["nodes"][0]["handler"] = ref.to_dict()
    graph["content_hash"] = calculate_graph_hash(graph)
    write_json(project[1].run_dir("run-001") / "execution-graph.json", graph)
    result = executor.run("run-001")
    assert result.status == "INVALID_HANDLER"
    assert any("profile file is unavailable" in i.message for i in result.issues)
    assert project[1].read_state("run-001").attempts == {}
