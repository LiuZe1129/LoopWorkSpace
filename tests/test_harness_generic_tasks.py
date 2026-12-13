"""Stage-one contract and execution boundary regression tests (offline transports)."""
import hashlib
import json
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from harness.cancellation import CancellationToken
from harness.contracts import ExecutionConfig, InputMaterial, TaskSource, Task, TaskBudget, TaskPermissions, WorkspaceConfig
from harness.integration import build_agent_profile
from harness.runtime_factory import RuntimeFactory
from harness.sandbox import SandboxExecResult
from tests.test_harness_stage4 import DecisionProvider, LoopSandboxRuntime


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


def profile():
    return build_agent_profile(agent_id="generic-worker", version="1.0.0", prompt="Execute the task.",
                               model="offline", tools=("read_file", "write_file", "shell_exec"),
                               max_input_tokens=8000, max_output_tokens=200)


def task(p, **kwargs):
    return Task(task_id="generic-task", graph_run_id="", node_id="", objective="Perform work",
                agent_profile=p.to_ref(), permissions=TaskPermissions(tools=p.tools),
                budget=TaskBudget(), **kwargs)


def test_legacy_and_new_contract_roundtrip():
    original = task(profile())
    legacy = original.to_dict()
    for key in ("task_type", "payload_version", "payload", "payload_schema", "execution", "input_materials"):
        legacy.pop(key)
    legacy["schema_version"] = "1.0"
    assert Task.from_dict(legacy) == original
    legacy.pop("source")
    assert Task.from_dict(legacy).graph_run_id == ""
    custom = replace(original, source_ref=TaskSource("report-workflow", "r1/report"), task_type="report", payload={"subject": "sales"},
                     execution=ExecutionConfig("command", ("echo", "ok")))
    assert Task.from_dict(custom.to_dict()) == custom
    with pytest.raises(ValueError):
        replace(original, payload_schema={"type": "object", "required": ["subject"]})
    with pytest.raises(ValueError):
        ExecutionConfig.from_dict({"mode": "command", "argv": "echo ok"})
    with pytest.raises(ValueError):
        ExecutionConfig("unknown")


@pytest.mark.parametrize("kind,output", [("software.code", "result.py"), ("report", "report.md")])
def test_business_tasks_share_kernel_and_stage_materials(root, kind, output):
    p = profile()
    (root / "source.txt").write_text("input-data", encoding="utf-8")
    provider = DecisionProvider([
        {"action": "tool_call", "tool_name": "read_file", "arguments": {"path": ".harness-inputs/source.txt"}, "idempotency_key": "read"},
        {"action": "tool_call", "tool_name": "write_file", "arguments": {"path": output, "content": "delivered"}, "idempotency_key": "write"},
        {"action": "complete", "result": {"summary": "done"}},
    ])
    runtime = RuntimeFactory(root, provider=provider, sandbox_runtime=LoopSandboxRuntime()).build()
    result = runtime.runner.run(task(p, task_type=kind, payload={"subject": "sales"},
        input_materials=(InputMaterial("source.txt", "source.txt"),),
        acceptance=({"id": "output", "type": "file_exists", "path": output},)), p)
    assert result.status.value == "succeeded"
    assert (root / output).read_text() == "delivered"
    assert not (root / ".harness-inputs").exists()
    assert not any(x.startswith(".harness-inputs/") for x in result.changeset["created"])
    context = json.loads(provider.requests[0].messages[1].content.split("\n", 1)[1])
    assert context["payload"] == {"subject": "sales"}
    assert context["inputs"][0]["path"] == ".harness-inputs/source.txt"
    assert "input-data" in provider.requests[1].messages[-1].content
    evidence = next(x for x in result.evidence if x.evidence_type == "input-manifest")
    manifest = json.loads((root / evidence.path).read_text())
    assert manifest["inputs"][0]["sha256"] == hashlib.sha256(b"input-data").hexdigest()


@pytest.mark.parametrize("case", ["missing", "escape", "hash"])
def test_bad_materials_rejected_before_execution(root, case):
    (root / "source.txt").write_text("input")
    material = {"missing": InputMaterial("s", "missing.txt"),
                "escape": InputMaterial("s", "../outside"),
                "hash": InputMaterial("s", "source.txt", "bad")}[case]
    sandbox = LoopSandboxRuntime()
    runtime = RuntimeFactory(root, provider=DecisionProvider([]), sandbox_runtime=sandbox).build()
    p = profile()
    with pytest.raises(ValueError):
        runtime.runner.run(task(p, input_materials=(material,)), p)
    assert runtime.controller.task_store.list_executions() == []
    assert sandbox.handles == {}


@pytest.mark.parametrize("case", ["success", "failed", "denied", "budget", "cancelled", "timeout"])
def test_fixed_command_without_model_credentials(root, case):
    sandbox = LoopSandboxRuntime()
    calls = []
    def execute(handle, request):
        calls.append(request)
        return SandboxExecResult(1 if case == "failed" else 0, b"done", b"", timed_out=case == "timeout")
    sandbox.exec = execute
    with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
        runtime = RuntimeFactory(root, sandbox_runtime=sandbox).build()
        p = profile()
        t = task(p, execution=ExecutionConfig("command", ("echo", "ok")), workspace=WorkspaceConfig(mode="none"))
        if case == "denied":
            t = replace(t, permissions=TaskPermissions(tools=()))
        if case == "budget":
            t = replace(t, budget=TaskBudget(max_tool_calls=0))
        token = CancellationToken()
        if case == "cancelled":
            token.cancel("test")
        result = runtime.runner.run(t, p, cancellation=token)
    expected = {"success": "SUCCEEDED", "cancelled": "CANCELLED", "timeout": "TIMED_OUT"}.get(case, "FAILED")
    assert result.status.value == expected.lower()
    assert result.usage.model_tokens == result.usage.rounds == 0
    assert len(calls) == (1 if case in {"success", "failed", "timeout"} else 0)
    assert runtime.controller.task_store.load_execution(result.execution_id).status.value == expected
    assert sandbox.destroy_count == 1
    if case == "failed":
        assert result.failure_kind == "execution"


def test_command_resume_does_not_repeat_confirmed_effect(root):
    sandbox = LoopSandboxRuntime()
    runtime = RuntimeFactory(root, sandbox_runtime=sandbox).build()
    calls = []
    def execute(handle, request):
        calls.append(request)
        execution, = runtime.controller.task_store.list_executions()
        runtime.controller.request_pause(execution.execution_id, reason="test restart")
        return SandboxExecResult(0, b"done", b"")
    sandbox.exec = execute
    p = profile()
    t = task(p, execution=ExecutionConfig("command", ("echo", "ok")))
    paused = runtime.runner.run(t, p)
    assert paused.status.value == "needs_reconciliation"
    restarted = RuntimeFactory(root, sandbox_runtime=sandbox).build()
    result = restarted.runner.resume(paused.execution_id, p)
    assert result.status.value == "succeeded"
    assert len(calls) == 1
    assert result.usage.tool_calls == 1
    assert result.usage.model_tokens == 0


def test_command_can_resume_pause_before_dispatch(root):
    sandbox = LoopSandboxRuntime()
    runtime = RuntimeFactory(root, sandbox_runtime=sandbox).build()
    create = sandbox.create
    calls = []
    def pause_on_create(spec):
        handle = create(spec)
        execution, = runtime.controller.task_store.list_executions()
        runtime.controller.request_pause(execution.execution_id, reason="pause before dispatch")
        return handle
    sandbox.create = pause_on_create
    def execute(handle, request):
        calls.append(request)
        return SandboxExecResult(0, b"done", b"")
    sandbox.exec = execute
    p = profile()
    paused = runtime.runner.run(task(p, execution=ExecutionConfig("command", ("echo", "ok"))), p)
    assert paused.status.value == "needs_reconciliation"
    assert calls == []
    result = runtime.runner.resume(paused.execution_id, p)
    assert result.status.value == "succeeded"
    assert len(calls) == 1


def test_command_completion_still_requires_acceptance(root):
    p = profile()
    runtime = RuntimeFactory(root, sandbox_runtime=LoopSandboxRuntime()).build()
    result = runtime.runner.run(task(p, execution=ExecutionConfig("command", ("echo", "ok")),
        acceptance=({"id": "missing-output", "type": "file_exists", "path": "missing.txt"},)), p)
    assert result.status.value == "failed"
    assert result.failure_kind == "validation"
    assert result.validation["status"] == "failed"
    assert result.usage.model_tokens == 0
