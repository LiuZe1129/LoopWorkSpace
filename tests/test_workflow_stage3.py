"""Generic workflows, explicit assembly and atomic graph revisions."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import tempfile
from unittest.mock import patch

import pytest

from scheduler.workflow import (
    WorkflowDefinition, WorkflowAssembly, WorkflowRef, WorkflowRegistry, RevisionStore,
    RunBindingSnapshot, compile_workflow, create_workflow_run, load_workflow_executor, static_provider, validate_graph,
)
from scheduler.node_contracts import HandlerRef
from scheduler.node_attempts import content_hash
from scheduler.runs import GraphRunStore, read_json, write_json
from scheduler.workflows.report import register_report_workflow, report_assembly
from scheduler.workflows.software.workflow import create_software_run
from scheduler.workflows.software.compiler import validate_execution_graph_payload
from tests.test_scheduler_runtime import write_snapshot


@pytest.fixture
def root():
    with tempfile.TemporaryDirectory() as folder:
        yield Path(folder)


def report_setup():
    registry, ref, roles = register_report_workflow()
    assembly = report_assembly(registry, ["source A", "source B"])
    return registry, ref, roles, assembly


def test_report_runs_without_software_spec_or_node_names(root):
    registry, ref, roles, assembly = report_setup()
    executor = create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles)
    result = executor.run("report")
    assert result.status == "DONE"
    state = GraphRunStore(root).read_state("report")
    assert state.bound_spec is None
    assert set(state.completed_nodes) == {"sources", "analysis", "report"}
    assert not (root / ".loop/runs/report/spec-binding.json").exists()
    output = next(a for a in state.artifact_refs if a["type"] == "report")
    assert "source A" in (root / output["path"]).read_text()
    attempt = executor.attempt_store.latest(state, "report")
    context = read_json(executor.attempt_store.directory("report", attempt["attempt_id"]) / "context.json")
    assert context["node"]["resolved_inputs"]["sources"]["producer_attempt"]
    assert attempt["binding_snapshot_ref"] == RevisionStore(root, "report").current()["binding_hash"]
    manifest = read_json(root / ".loop/runs/report/evidence-manifest.json")
    assert manifest["schema_version"] == "2.0"


def test_software_and_report_share_compilation_and_dispatch(root):
    executor, registry = create_software_run(root, "software", write_snapshot(root), execution_mode="mock")
    result = executor.run("software")
    assert result.status == "DONE"
    bundle = RevisionStore(root, "software").current()
    assert bundle["binding"]["workflow"]["workflow_id"] == "software-delivery"
    assert "done_node" in {n["id"] for n in bundle["graph"]["nodes"]}
    registry2, ref, roles, assembly = report_setup()
    graph, _ = compile_workflow(registry2, ref, {}, assembly)
    assert validate_graph(graph).ok
    assert not validate_execution_graph_payload(graph).ok


@pytest.mark.parametrize("case", ["missing_slot", "unknown_slot", "unknown_handler", "wrong_contract", "both", "latest"])
def test_explicit_binding_errors_rejected(root, case):
    registry, ref, roles, assembly = report_setup()
    definition = registry.definition(ref)
    provider, validator = registry.providers["report.static", "1.0.0"]
    graph = provider({})
    if case == "missing_slot":
        assembly.handler_bindings.pop("compose")
    elif case == "unknown_slot":
        assembly.handler_bindings["typo"] = HandlerRef("report.draft").to_dict()
    elif case == "unknown_handler":
        assembly.handler_bindings["compose"]["id"] = "missing"
    elif case == "wrong_contract":
        assembly.handler_bindings["compose"]["contract_version"] = "2.0"
    elif case == "both":
        graph["nodes"][0]["handler"] = HandlerRef("report.collect").to_dict()
        registry.providers["report.static", "1.0.0"] = (static_provider(graph), None)
    else:
        assembly.handler_bindings["compose"]["version"] = "latest"
    with pytest.raises(ValueError):
        create_workflow_run(root, "bad", registry, ref, {}, assembly, roles=roles)
    assert not (root / ".loop/runs/bad/run-state.json").exists()


@pytest.mark.parametrize("case", ["cycle", "edge", "input", "contract", "terminal", "entries"])
def test_general_graph_validation(case):
    registry, ref, _, assembly = report_setup()
    graph, _ = compile_workflow(registry, ref, {}, assembly)
    if case == "cycle":
        graph["edges"].append({"source": "report", "target": "sources"})
    elif case == "edge":
        graph["edges"].append({"source": "unknown", "target": "report"})
    elif case == "input":
        graph["nodes"][-1]["inputs"]["sources"]["node"] = "report"
    elif case == "contract":
        graph["nodes"][-1]["inputs"]["sources"]["contract"] = "other"
    elif case == "terminal":
        graph["terminal_nodes"] = ["sources"]
    else:
        graph["entry_nodes"] = ["sources"]
    assert not validate_graph(graph).ok


def test_static_and_dynamic_provider_share_contract():
    registry, ref, _, assembly = report_setup()
    graph, _ = compile_workflow(registry, ref, {}, assembly)
    registry.register_provider("dynamic", "1.0.0", lambda inputs: deepcopy(graph))
    dynamic = registry.register_definition(WorkflowDefinition("dynamic-report", "1.0.0",
        {"id": "dynamic", "version": "1.0.0"}, input_schema={"type": "object", "required": ["topic"]}))
    with pytest.raises(ValueError, match="topic"):
        compile_workflow(registry, dynamic, {}, WorkflowAssembly(config_refs=assembly.config_refs))
    result, _ = compile_workflow(registry, dynamic, {"topic": "sales"}, WorkflowAssembly(config_refs=assembly.config_refs))
    assert result["terminal_nodes"] == graph["terminal_nodes"]


def test_binding_freezes_configs_and_restores_original_graph(root):
    registry, ref, roles, assembly = report_setup()
    create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles)
    bundle = RevisionStore(root, "report").current()
    write_json(root / ".loop/runs/report/execution-graph.json", {"broken": True})
    resumed = load_workflow_executor(root, "report", registry)
    assert resumed.run("report").status == "DONE"
    assert read_json(root / ".loop/runs/report/execution-graph.json") == bundle["graph"]
    registry.configs["report.materials", "1.0.0"] = {"sources": ["modified"]}
    with pytest.raises(ValueError):
        load_workflow_executor(root, "report", registry)


def test_missing_bound_handler_is_not_replaced(root):
    registry, ref, roles, assembly = report_setup()
    create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles)
    del registry.handlers._entries["report.draft", "1.0.0", "1.0"]
    with pytest.raises(ValueError, match="not registered"):
        load_workflow_executor(root, "report", registry)


def test_upgrade_only_affects_new_run(root):
    registry, ref, roles, assembly = report_setup()
    create_workflow_run(root, "old", registry, ref, {}, assembly, roles=roles)
    before = RevisionStore(root, "old").current()
    new_config = registry.register_config("report.materials", "2.0.0", {"sources": ["new"]})
    upgraded = WorkflowAssembly(deepcopy(assembly.handler_bindings), {"materials": new_config})
    create_workflow_run(root, "new", registry, ref, {}, upgraded, roles=roles)
    assert RevisionStore(root, "old").current() == before
    assert RevisionStore(root, "new").current()["binding_hash"] != before["binding_hash"]
    assert load_workflow_executor(root, "old", registry).run("old").status == "DONE"


@pytest.mark.parametrize("failure", ["candidate", "pointer"])
def test_interrupted_revision_commit_keeps_previous_bundle(root, failure):
    registry, ref, roles, assembly = report_setup()
    create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles, plan={"version": 1})
    store = RevisionStore(root, "report")
    old = store.current()
    graph = deepcopy(old["graph"])
    graph["nodes"][0]["label"] = "updated"
    original_write = __import__("scheduler.workflow", fromlist=["_atomic_write_json"])._atomic_write_json
    def crash(path, payload):
        if (failure == "candidate" and path.parent.name == "revisions") or (failure == "pointer" and path.name == "active-revision.json"):
            raise OSError("simulated crash")
        return original_write(path, payload)
    with patch("scheduler.workflow._atomic_write_json", side_effect=crash):
        with pytest.raises(OSError):
            store.commit(graph, RunBindingSnapshot(old["binding"]), plan={"version": 2}, expected_parent=old["revision_id"])
    assert store.current() == old
    store.materialize()
    assert read_json(store.run_dir / "execution-plan.json") == {"version": 1}


def test_stale_commit_and_protected_node_changes_rejected(root):
    registry, ref, roles, assembly = report_setup()
    executor = create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles)
    store = RevisionStore(root, "report")
    old = store.current()
    with pytest.raises(ValueError, match="stale"):
        store.commit(old["graph"], RunBindingSnapshot(old["binding"]), expected_parent="wrong")
    executor.run("report", max_steps=1)
    graph = deepcopy(old["graph"])
    graph["nodes"][0]["label"] = "replace completed node"
    with pytest.raises(ValueError, match="completed"):
        store.commit(graph, RunBindingSnapshot(old["binding"]), expected_parent=old["revision_id"])


def test_revision_pointer_wins_if_alias_materialization_crashes(root):
    registry, ref, roles, assembly = report_setup()
    create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles, plan={"version": 1})
    store = RevisionStore(root, "report")
    old = store.current()
    graph = deepcopy(old["graph"])
    graph["nodes"][0]["label"] = "new label"
    revision = store.commit(graph, RunBindingSnapshot(old["binding"]), plan={"version": 2}, expected_parent=old["revision_id"])
    # Alias files still contain the old pair; rebuilding from the committed pointer repairs both.
    assert read_json(store.run_dir / "execution-plan.json") == {"version": 1}
    store.materialize()
    assert store.current()["revision_id"] == revision.revision_id
    assert read_json(store.run_dir / "execution-plan.json") == {"version": 2}
    assert read_json(store.run_dir / "execution-graph.json")["nodes"][0]["label"] == "new label"

def test_revision_commit_is_reentrant_and_serialized_with_dispatch(root):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    registry, ref, roles, assembly = report_setup()
    create_workflow_run(root, "report", registry, ref, {}, assembly, roles=roles)
    revisions = RevisionStore(root, "report")
    old = revisions.current()
    entered, finished = Event(), Event()
    def commit():
        entered.set()
        value = revisions.commit(old["graph"], RunBindingSnapshot(old["binding"]),
                                 expected_parent=old["revision_id"])
        finished.set()
        return value
    with ThreadPoolExecutor(max_workers=1) as pool:
        with GraphRunStore(root).dispatch_lock("report"):
            with GraphRunStore(root).dispatch_lock("report"):
                assert revisions.current() == old
            future = pool.submit(commit)
            assert entered.wait(2)
            assert not finished.wait(0.15)
        assert future.result(timeout=5).parent == old["revision_id"]


def test_report_cli_snapshots_local_sources(root, capsys):
    from scheduler.workflow_cli import main
    (root / "source.txt").write_text("original source", encoding="utf-8")
    assert main(["--root", str(root), "report-create", "report", "source.txt"]) == 0
    (root / "source.txt").write_text("changed source", encoding="utf-8")
    assert main(["--root", str(root), "report-run", "report"]) == 0
    state = GraphRunStore(root).read_state("report")
    report = next(a for a in state.artifact_refs if a["type"] == "report")
    assert "original source" in (root / report["path"]).read_text()
    assert state.attempts["report"] == 1


def test_bound_software_recompile_commits_consistent_bundle(root):
    from scheduler.workflows.software.compiler import compile_execution_graph
    executor, _ = create_software_run(root, "software", write_snapshot(root), execution_mode="mock")
    old = RevisionStore(root, "software").current()
    with GraphRunStore(root).dispatch_lock("software"):
        compiled = compile_execution_graph(root, "software")
    assert not compiled.issues
    current = RevisionStore(root, "software").current()
    assert current["parent"] == old["revision_id"]
    assert compiled.payload == current["graph"]
    assert current["binding"]["input"]["plan"] == current["plan"]
    assert executor.run("software").status == "DONE"


def test_bound_software_produces_zip_using_pinned_profiles(root):
    import shutil
    from zipfile import ZipFile
    from harness.runtime_factory import RuntimeFactory
    from scheduler.workflows.software.harness_handler import HarnessNodeHandler
    from scripts.bootstrap_harness_profiles import bootstrap
    from tests.test_harness_stage4 import DecisionProvider, LoopSandboxRuntime
    from tests.test_scheduler_runtime import spec_snapshot_payload
    shutil.copytree(Path(__file__).resolve().parents[1] / "agents", root / "agents")
    bindings_path = bootstrap(root, model="offline", version="1.0.0")
    profiles = read_json(bindings_path)
    complete = {"action": "complete", "result": {"summary": "verified"}}
    provider = DecisionProvider([
        {"action": "tool_call", "tool_name": "write_file",
         "arguments": {"path": "dist/index.html", "content": "demo"}, "idempotency_key": "build"},
        complete, complete, complete,
    ])
    runtime = RuntimeFactory(root, provider=provider, sandbox_runtime=LoopSandboxRuntime()).build()
    def forbid_latest(agent):
        raise AssertionError("mutable profile resolver must not be used")
    handler = HarnessNodeHandler(root, runtime.runner, forbid_latest)
    snapshot = write_snapshot(root, spec_snapshot_payload(acceptance_check={
        "check": "printf ok", "expect": "ok", "gate_stage": "final"}))
    executor, _ = create_software_run(root, "software", snapshot,
                                     harness_handler=handler, profiles=profiles)
    write_json(bindings_path, {})
    result = executor.run("software")
    assert result.status == "DONE", result.issues
    with ZipFile(root / ".loop/runs/software/artifacts/delivery.zip") as archive:
        assert archive.read("index.html") == b"demo"
