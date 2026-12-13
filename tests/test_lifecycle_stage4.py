"""Lifecycle regression: retries, wait conditions, journal recovery and contention."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import tempfile
from unittest.mock import patch

import pytest

from scheduler.workflow import create_workflow_run, load_workflow_executor, RevisionStore
from scheduler.workflows.report import register_report_workflow, report_assembly
from scheduler.node_contracts import NodeResult, NodeError
from scheduler.runs import GraphRunStore, read_json
from scheduler.lifecycle import LifecycleEngine, RuntimeStore
from scheduler.worker import WorkflowWorker

@pytest.fixture
def root():
    with tempfile.TemporaryDirectory() as folder:
        yield Path(folder)

def setup(root, policy=None, replace_handler=None):
    registry, ref, roles = register_report_workflow()
    assembly = report_assembly(registry, ["source"])
    if policy is not None:
        assembly.config_refs["runtime"] = registry.register_config("test.runtime", "1.0.0", policy)
    if replace_handler:
        key = ("report.draft", "1.0.0", "1.0")
        original = registry.handlers._entries[key]
        registry.handlers._entries[key] = replace(original, execute=replace_handler(original.execute))
    executor = create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles)
    return executor, registry

def test_retry_timer_and_new_attempt(root):
    calls = []
    def wrap(original):
        def handler(ctx):
            calls.append(ctx.attempt_id)
            return NodeResult("failed", "temporary", error_info=NodeError("temporary", "transport", True)) if len(calls) == 1 else original(ctx)
        return handler
    e, registry = setup(root, {"retry_delay_seconds": 10}, wrap)
    engine = LifecycleEngine(e, clock=lambda: 100)
    with e.store.dispatch_lock("report"):
        assert engine.run("report").status == "RUNNING"
        state = e.store.read_state("report")
        assert state.node_states["report"] == "RETRY_WAIT"
        assert engine.run("report").status == "RUNNING"
        assert len(calls) == 1
        assert LifecycleEngine(e, clock=lambda: 110).run("report").status == "DONE"
    assert len(set(calls)) == 2

def test_rework_invalidates_downstream_but_preserves_history(root):
    count = 0
    def wrap(original):
        def handler(ctx):
            nonlocal count
            count += 1
            if count == 1:
                return NodeResult("failed", "bad report", suggested_action="rework",
                                  error_info=NodeError("review", "validation", True))
            return original(ctx)
        return handler
    e, registry = setup(root, {"rework_targets": {"report": "sources"}}, wrap)
    assert e.run("report").status == "RUNNING"
    state = e.store.read_state("report")
    assert state.completed_nodes == ["analysis"]
    assert state.runtime["invalidations"][-1]["nodes"] == ["report", "sources"]
    assert e.run("report").status == "DONE"
    state = e.store.read_state("report")
    assert state.attempts == {"sources": 2, "analysis": 1, "report": 2}
    assert len(list((root / ".loop/runs/report/node-attempts").glob("*/result.json"))) == 5

@pytest.mark.parametrize("reason,action", [("human", "approve"), ("materials", "provide")])
def test_wait_specific_condition_and_resume(root, reason, action):
    count = 0
    def wrap(original):
        def handler(ctx):
            nonlocal count
            count += 1
            if count == 1:
                return NodeResult("wait_input", "need input", wait_reason=reason)
            if reason == "materials":
                assert ctx.run_snapshot["runtime"]["provided_inputs"]["report"] == {"text": "approved source"}
            return original(ctx)
        return handler
    e, registry = setup(root, {"wait_input_schema": {"type": "object", "required": ["text"]}}, wrap)
    assert e.run("report").status == "AWAITING_INPUT"
    state = e.store.read_state("report")
    wait = state.runtime["wait"]
    engine = LifecycleEngine(e)
    with pytest.raises(ValueError):
        engine.resolve_wait("report", "stale", action=action)
    if reason == "materials":
        with pytest.raises(ValueError):
            engine.resolve_wait("report", wait["id"], action="approve")
        with pytest.raises(ValueError):
            engine.resolve_wait("report", wait["id"], action="provide", evidence={})
    engine.resolve_wait("report", wait["id"], action=action, evidence={"text": "approved source"})
    assert load_workflow_executor(root, "report", registry).run("report").status == "DONE"
    assert e.store.read_state("report").attempts["report"] == 2

@pytest.mark.parametrize("timeout", [False, True])
def test_wait_rejection_or_timeout(root, timeout):
    e, _ = setup(root, {"wait_timeout_seconds": 1}, lambda original:
                 lambda ctx: NodeResult("wait_input", "approval", wait_reason="human"))
    engine = LifecycleEngine(e, clock=lambda: 100)
    with e.store.dispatch_lock("report"):
        assert engine.run("report").status == "AWAITING_INPUT"
    state = e.store.read_state("report")
    if timeout:
        with e.store.dispatch_lock("report"):
            assert LifecycleEngine(e, clock=lambda: 102).run("report").status == "ESCALATED"
    else:
        assert engine.resolve_wait("report", state.runtime["wait"]["id"], action="reject").status == "ESCALATED"

def test_retry_budget_is_bounded(root):
    e, _ = setup(root, {"max_retries": 1}, lambda original: lambda ctx:
                 NodeResult("failed", "temporary", error_info=NodeError("x", "transport", True)))
    assert e.run("report").status == "RUNNING"
    assert e.run("report").status == "ESCALATED"
    assert e.store.read_state("report").attempts["report"] == 2

def test_result_recovery_does_not_invoke_handler_twice(root):
    calls = []
    e, registry = setup(root, replace_handler=lambda original: lambda ctx:
                        (calls.append(ctx.attempt_id), original(ctx))[1])
    original_commit = RuntimeStore.commit
    def crash(store, state, event, details=None):
        if event == "node_completed" and details["node_id"] == "report":
            raise RuntimeError("crash before state commit")
        return original_commit(store, state, event, details)
    with patch.object(RuntimeStore, "commit", crash):
        with pytest.raises(RuntimeError):
            e.run("report")
    resumed = load_workflow_executor(root, "report", registry)
    assert resumed.run("report").status == "DONE"
    assert len(calls) == 1

def test_transition_journal_replays_state_after_crash(root):
    e, _ = setup(root)
    state = e.store.read_state("report")
    state.status = "RUNNING"
    import scheduler.lifecycle as module
    original = module._atomic_write_json
    def crash(path, payload):
        if path.name == "run-state.json":
            raise OSError("crash after journal")
        return original(path, payload)
    with e.store.dispatch_lock("report"):
        with patch.object(module, "_atomic_write_json", side_effect=crash):
            with pytest.raises(OSError):
                RuntimeStore(root, "report").commit(state, "run_started")
        recovered = RuntimeStore(root, "report").recover()
        assert recovered.status == "RUNNING"
        assert recovered.state_version == 1
        assert e.run("report").status == "DONE"

def test_stale_state_and_concurrent_executors(root):
    e, registry = setup(root)
    stale = e.store.read_state("report")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(load_workflow_executor(root, "report", registry).run, "report") for _ in range(2)]
        assert all(f.result().status == "DONE" for f in futures)
    assert set(e.store.read_state("report").attempts.values()) == {1}
    stale.status = "RUNNING"
    with e.store.dispatch_lock("report"), pytest.raises(ValueError, match="stale"):
        RuntimeStore(root, "report").commit(stale, "run_started")

def test_worker_restarts_and_reopens_with_old_sources(root):
    e, registry = setup(root)
    e.run("report", max_steps=1)
    worker = WorkflowWorker(root, lambda binding: registry)
    assert worker.tick()["report"].status == "DONE"
    assert worker.tick() == {}
    state = LifecycleEngine(e).control("report", "reopen", "report")
    assert state.generation == 2
    assert WorkflowWorker(root, lambda binding: registry).tick()["report"].status == "DONE"
    assert e.store.read_state("report").attempts["report"] == 2

def test_unknown_execution_requires_reconciliation(root):
    e, _ = setup(root)
    state = e.store.read_state("report")
    state.status = "RUNNING"
    state.active_node = "sources"
    state.attempts["sources"] = 1
    with e.store.dispatch_lock("report"):
        RuntimeStore(root, "report").commit(state, "node_claimed")
    assert e.run("report").status == "AWAITING_INPUT"
    wait = e.store.read_state("report").runtime["wait"]
    with pytest.raises(ValueError):
        LifecycleEngine(e).resolve_wait("report", wait["id"], action="approve")

def test_cancel_and_supersede_are_terminal(root):
    e, _ = setup(root)
    assert LifecycleEngine(e).control("report", "cancel").status == "CANCELLED"
    assert e.run("report").status == "CANCELLED"
    with pytest.raises(ValueError):
        LifecycleEngine(e).control("report", "reopen", "sources")

def test_invalid_rework_policy_rejected_before_creation(root):
    with pytest.raises(ValueError, match="upstream"):
        setup(root, {"rework_targets": {"sources": "report"}})
    assert not (root / ".loop/runs/report/run-state.json").exists()

@pytest.mark.parametrize("mode", ["rework", "harness_receipt_crash"])
def test_software_worker_rework_and_harness_recovery(root, mode):
    import shutil
    from zipfile import ZipFile
    from harness.runtime_factory import RuntimeFactory
    from harness.sandbox.base import SandboxExecResult
    from scheduler.workflows.software.harness_handler import HarnessNodeHandler
    from scheduler.workflows.software.workflow import create_software_run
    from scheduler.node_attempts import NodeAttemptStore
    from scripts.bootstrap_harness_profiles import bootstrap
    from tests.test_harness_stage4 import DecisionProvider, LoopSandboxRuntime
    from tests.test_scheduler_runtime import spec_snapshot_payload, write_snapshot
    shutil.copytree(Path(__file__).resolve().parents[1] / "agents", root / "agents")
    profiles = read_json(bootstrap(root, model="offline", version="1.0.0"))
    complete = {"action": "complete", "result": {"summary": "verified"}}
    provider = DecisionProvider([
        {"action": "tool_call", "tool_name": "write_file",
         "arguments": {"path": "dist/index.html", "content": "demo"}, "idempotency_key": "build"},
        *[complete for _ in range(8)],
    ])
    sandbox = LoopSandboxRuntime()
    normal_exec = sandbox.exec
    failed = False
    def fail_once(handle, request):
        nonlocal failed
        if mode == "rework" and request.argv[0] == "printf" and not failed:
            failed = True
            return SandboxExecResult(1, b"", b"test failed", duration_ms=1)
        return normal_exec(handle, request)
    sandbox.exec = fail_once
    runtime = RuntimeFactory(root, provider=provider, sandbox_runtime=sandbox).build()
    handler = HarnessNodeHandler(root, runtime.runner, runtime.profile_resolver)
    snapshot = write_snapshot(root, spec_snapshot_payload(acceptance_check={
        "check": "printf ok", "expect": "ok", "gate_stage": "final"}))
    e, registry = create_software_run(root, "software", snapshot, harness_handler=handler, profiles=profiles)
    class Crash(BaseException):
        pass
    original_receive = NodeAttemptStore.receive
    crashed = False
    def receive(store, run, attempt, result):
        nonlocal crashed
        if mode == "harness_receipt_crash" and not crashed and store.load(run, attempt).get("task_id"):
            crashed = True
            raise Crash()
        return original_receive(store, run, attempt, result)
    if mode == "harness_receipt_crash":
        with patch.object(NodeAttemptStore, "receive", receive), pytest.raises(Crash):
            e.run("software")
    worker = WorkflowWorker(root, lambda binding: registry)
    for _ in range(5):
        worker.tick()
        state = e.store.read_state("software")
        if state.status == "DONE":
            break
    assert state.status == "DONE", state.last_error
    assert state.attempts["wp-r1_implement"] == (2 if mode == "rework" else 1)
    with ZipFile(root / ".loop/runs/software/artifacts/delivery.zip") as archive:
        assert archive.read("index.html") == b"demo"


def test_worker_cli_and_missing_version_error(root, capsys):
    from scheduler.worker import main
    e, registry = setup(root)
    assert main(["--root", str(root), "--once"]) == 0
    assert e.store.read_state("report").status == "DONE"
    LifecycleEngine(e).control("report", "reopen", "report")
    registry.handlers._entries.pop(("report.draft", "1.0.0", "1.0"))
    result = WorkflowWorker(root, lambda binding: registry).tick()["report"]
    assert "not registered" in result["message"]
    assert e.store.read_state("report").status == "RUNNING"

def test_runtime_cli_cancel_and_reopen_validation(root, capsys):
    from scheduler.runtime_cli import main
    e, _ = setup(root)
    assert main(["--root", str(root), "cancel", "report"]) == 0
    assert e.store.read_state("report").status == "CANCELLED"
    assert main(["--root", str(root), "reopen", "report", "sources"]) == 1

def test_lifetime_timeout_and_invalid_completion(root):
    e, _ = setup(root, {"run_timeout_seconds": 1})
    with e.store.dispatch_lock("report"):
        assert LifecycleEngine(e, clock=lambda: 100).run("report", max_steps=1).status == "RUNNING"
        state = e.store.read_state("report")
        state.completed_nodes.append("report")
        with pytest.raises(ValueError, match="dependencies|receipt"):
            RuntimeStore(root, "report").commit(state, "node_completed")
        assert LifecycleEngine(e, clock=lambda: 102).run("report").status == "ESCALATED"

@pytest.mark.parametrize("action", ["approve", "reject"])
def test_software_uses_generic_wait_protocol(root, action):
    from scheduler.workflows.software.workflow import create_software_run
    from tests.test_scheduler_runtime import write_snapshot
    e, registry = create_software_run(root, "software", write_snapshot(root), execution_mode="mock")
    key = ("software.review", "1.0.0", "1.0")
    registration = registry.handlers._entries[key]
    calls = 0
    def wait_once(ctx):
        nonlocal calls
        calls += 1
        return NodeResult("wait_input", "review required", wait_reason="human") if calls == 1 else registration.execute(ctx)
    registry.handlers._entries[key] = replace(registration, execute=wait_once)
    assert e.run("software").status == "AWAITING_INPUT"
    wait = e.store.read_state("software").runtime["wait"]
    LifecycleEngine(e).resolve_wait("software", wait["id"], action=action)
    assert e.run("software").status == ("DONE" if action == "approve" else "ESCALATED")
