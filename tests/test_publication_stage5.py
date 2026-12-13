"""Publication, current acceptance evidence, local delivery and crash boundaries."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
import json
import tempfile
from unittest.mock import patch, Mock
from types import SimpleNamespace
from io import BytesIO

import pytest

from scheduler.publication import PublicationService
from scheduler.workflows.report_publication import prepare
from scheduler.workflow import RevisionStore, load_workflow_executor
from scheduler.worker import WorkflowWorker
from scheduler.runs import GraphRunStore, read_json
from scheduler.completion import CompletionService, load_delivery
from scheduler.lifecycle import LifecycleEngine, RuntimeStore

@pytest.fixture
def root():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)
        (path / "source.txt").write_text("reference material", encoding="utf-8")
        yield path

def publish(root):
    spec = prepare(root, {"sources": ["source.txt"]})
    result = PublicationService(root).publish(spec)
    return spec, result

def run(root, spec, result):
    executor = load_workflow_executor(root, result["run_id"], spec.registry)
    assert executor.run(result["run_id"]).status == "DONE"
    return executor

def test_report_publish_worker_acceptance_and_download(root):
    spec, result = publish(root)
    state = GraphRunStore(root).read_state(result["run_id"])
    assert state.status == "BOUND"
    (root / "source.txt").write_text("changed input", encoding="utf-8")
    from scheduler.workflow_loaders import builtin
    assert WorkflowWorker(root, lambda binding: builtin(root, binding)).tick()[result["run_id"]].status == "DONE"
    path, item, receipt = load_delivery(root, result["run_id"])
    assert "reference material" in path.read_text(encoding="utf-8")
    assert "changed input" not in path.read_text(encoding="utf-8")
    assert {c["id"] for c in receipt["checks"]} == {"sources", "sections", "nonempty"}
    assert all(c["validator"]["version"] == "2.0.0" and c["attempt_id"] for c in receipt["checks"])
    from dashboard.server import Reader, Handler
    board = Reader(root).board()
    projected = next(r for t in board["tasks"] for r in t["runs"] if r["id"] == result["run_id"])
    assert projected["downloadable"] and projected["phases"][0]["label"]
    assert projected["deliveries"][0]["filename"] == "report.md"
    response = Mock(server=SimpleNamespace(workspace=root.resolve()), wfile=BytesIO())
    Handler.download(response, result["run_id"], "report")
    response.send_response.assert_called_once_with(200)
    assert response.wfile.getvalue() == path.read_bytes()

def test_duplicate_and_concurrent_publish_reuses_run(root):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: publish(root)[1], range(2)))
    assert results[0] == results[1]
    assert len(list((root / ".loop/runs").iterdir())) == 1
    spec = prepare(root, {"sources": ["source.txt"]})
    run(root, spec, results[0])
    before = GraphRunStore(root).read_state(results[0]["run_id"]).to_dict()
    assert PublicationService(root).publish(spec) == results[0]
    assert GraphRunStore(root).read_state(results[0]["run_id"]).to_dict() == before

@pytest.mark.parametrize("boundary", ["before_install", "before_revision", "before_accept"])
def test_publication_recovered_by_worker_after_interruption(root, boundary):
    spec = prepare(root, {"sources": ["source.txt"]})
    import scheduler.publication as module
    original_write = module._atomic_write_json
    original_install = module.PublicationService._install
    original_commit = RevisionStore.commit
    def write(path, payload):
        if boundary == "before_accept" and path.parent.name == "publications" and payload["status"] == "ACCEPTED":
            raise OSError("interrupted")
        return original_write(path, payload)
    def install(service, record):
        if boundary == "before_install":
            raise OSError("interrupted")
        return original_install(service, record)
    def commit(store, *args, **kwargs):
        if boundary == "before_revision":
            raise OSError("interrupted")
        return original_commit(store, *args, **kwargs)
    with patch.object(module, "_atomic_write_json", side_effect=write), patch.object(module.PublicationService, "_install", install), patch.object(RevisionStore, "commit", commit):
        with pytest.raises(OSError):
            PublicationService(root).publish(spec)
    worker = WorkflowWorker(root, lambda binding: spec.registry)
    results = worker.tick()
    assert all(not isinstance(v, dict) and v.status == "DONE" for v in results.values())
    record, = (root / ".loop/publications").glob("p-*.json")
    assert read_json(record)["status"] == "ACCEPTED"
    assert len(list((root / ".loop/runs").iterdir())) == 1

def test_invalid_input_not_accepted_and_changed_input_is_new_publication(root):
    with pytest.raises(ValueError):
        prepare(root, {"sources": []})
    assert not (root / ".loop/publications").exists()
    _, first = publish(root)
    (root / "source.txt").write_text("new revision", encoding="utf-8")
    _, second = publish(root)
    assert first["run_id"] != second["run_id"]

def test_assembly_changes_identity_and_old_run_stays_pinned(root):
    spec, first = publish(root)
    spec.assembly.config_refs["runtime"] = spec.registry.register_config("runtime", "1.0.0", {"max_retries": 1})
    second = PublicationService(root).publish(spec)
    assert first["run_id"] != second["run_id"]
    assert "runtime" not in RevisionStore(root, first["run_id"]).current()["binding"]["configs"]

def test_delivery_receipt_written_before_done_recovers_without_reexecution(root):
    spec, result = publish(root)
    e = load_workflow_executor(root, result["run_id"], spec.registry)
    original = RuntimeStore.commit
    def crash(store, state, event, details=None):
        if event == "run_completed":
            raise OSError("interrupted before DONE")
        return original(store, state, event, details)
    with patch.object(RuntimeStore, "commit", crash), pytest.raises(OSError):
        e.run(result["run_id"])
    directory = e.store.run_dir(result["run_id"])
    pointer = read_json(directory / "delivery-receipt.json")
    assert e.store.read_state(result["run_id"]).status == "RUNNING"
    assert e.run(result["run_id"]).status == "DONE"
    assert read_json(directory / "delivery-receipt.json") == pointer
    assert set(e.store.read_state(result["run_id"]).attempts.values()) == {1}
    assert len(list((directory / "completions").glob("*.json"))) == 1

def test_tampered_delivery_blocks_download_and_stale_generation_is_rejected(root):
    spec, result = publish(root)
    e = run(root, spec, result)
    path, _, _ = load_delivery(root, result["run_id"])
    path.write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity|evidence"):
        load_delivery(root, result["run_id"])
    state = e.store.read_state(result["run_id"])
    LifecycleEngine(e).control(result["run_id"], "reopen", "report")
    with pytest.raises(ValueError):
        load_delivery(root, result["run_id"])
    assert e.run(result["run_id"]).status == "DONE"
    _, _, receipt = load_delivery(root, result["run_id"])
    assert receipt["identity"]["generation"] == state.generation + 1

def test_missing_completion_version_cannot_be_substituted(root):
    spec, result = publish(root)
    spec.registry.completions.clear()
    with pytest.raises(ValueError, match="completion implementation"):
        load_workflow_executor(root, result["run_id"], spec.registry)

def test_report_business_rejection_reworks_before_delivery(root):
    spec, result = publish(root)
    key = ("report.draft", "2.0.0", "1.0")
    registration = spec.registry.handlers._entries[key]
    count = 0
    def bad_first(context):
        nonlocal count
        count += 1
        outcome = registration.execute(context)
        if count == 1:
            (root / outcome.artifacts[0]["path"]).write_text("missing sections", encoding="utf-8")
        return outcome
    spec.registry.handlers._entries[key] = replace(registration, execute=bad_first)
    worker = WorkflowWorker(root, lambda binding: spec.registry)
    assert worker.tick()[result["run_id"]].status == "RUNNING"
    assert not (GraphRunStore(root).run_dir(result["run_id"]) / "delivery-receipt.json").exists()
    assert worker.tick()[result["run_id"]].status == "DONE"
    state = GraphRunStore(root).read_state(result["run_id"])
    assert state.attempts["report"] == state.attempts["review"] == 2

def test_generic_publication_cli(root, capsys):
    from scheduler.publication_cli import main
    request = {"workflow": {"workflow_id": "local-report", "version": "2.0.0"}, "sources": ["source.txt"]}
    (root / "request.json").write_text(json.dumps(request), encoding="utf-8")
    assert main(["--root", str(root), "publish", "request.json"]) == 0
    value = json.loads(capsys.readouterr().out)
    assert value["status"] == "ACCEPTED"
    from scheduler.worker import main as worker
    assert worker(["--root", str(root), "--once"]) == 0
    assert main(["--root", str(root), "status", value["run_id"]]) == 0

def test_third_workflow_needs_only_package_contracts_and_registration(root):
    from scheduler.node_contracts import HandlerRegistry, HandlerRegistration, HandlerRef, NodeResult
    from scheduler.workflow import WorkflowRegistry, WorkflowDefinition, WorkflowAssembly
    from scheduler.role_contracts import ToolContract
    from scheduler.publication import PublicationSpec
    from scheduler.workflow_loaders import builtin
    from scheduler.workflows import RESTORE_PACKAGES
    import sys
    from types import ModuleType
    def package():
        handlers = HandlerRegistry()
        def emit(context):
            path = context.artifact_dir / "message.txt"
            path.write_text(context.node["message"], encoding="utf-8")
            return NodeResult("success", "written", [{"type": "message", "path": path.relative_to(root).as_posix(), "description": "message"}])
        handlers.register(HandlerRegistration(HandlerRef("message.emit"), emit, required_artifacts=("message",)))
        registry = WorkflowRegistry(handlers)
        registry.register_provider("message.graph", "1.0.0", lambda inputs: {
            "nodes": [{"id": "emit", "type": "write", "agent": "writer", "handler": HandlerRef("message.emit").to_dict(), "message": inputs["text"]}],
            "edges": [], "entry_nodes": ["emit"], "terminal_nodes": ["emit"]})
        completion = HandlerRef("message.acceptance").to_dict()
        registry.register_completion(completion, lambda ctx: {
            "checks": [{"id": "message.exists", "passed": ctx.artifact("emit", kind="message")[1].read_text() == "hello", "node": "emit"}],
            "deliverables": [{"id": "text", "node": "emit", "artifact_index": 0, "filename": "message.txt", "media_type": "text/plain"}]})
        ref = registry.register_definition(WorkflowDefinition("message-file", "1.0.0", {"id": "message.graph", "version": "1.0.0"},
            input_schema={"type": "object", "required": ["text"]}, completion_ref=completion,
            metadata={"title": "Message", "phases": [{"id": "write", "label": "Write"}]}))
        role = ToolContract("writer", {"write"}, ["write_file"], [".loop/runs/{run_id}/**"], [".loop/runs/{run_id}/**"], {"message"})
        return registry, ref, {"writer": role}
    registry, ref, roles = package()
    result = PublicationService(root).publish(PublicationSpec(registry, ref, {"text": "hello"}, WorkflowAssembly(), roles))
    module = ModuleType("test_message_package")
    module.restore = lambda root, binding: package()[0]
    with patch.dict(sys.modules, {"test_message_package": module}), patch.dict(RESTORE_PACKAGES, {"message-file": "test_message_package:restore"}):
        assert WorkflowWorker(root, lambda binding: builtin(root, binding)).tick()[result["run_id"]].status == "DONE"
    path, _, _ = load_delivery(root, result["run_id"])
    assert path.read_text() == "hello"

@pytest.mark.parametrize("missing", ["manifest", "receipt", "evidence"])
def test_missing_or_changed_evidence_blocks_download(root, missing):
    spec, result = publish(root)
    e = run(root, spec, result)
    directory = e.store.run_dir(result["run_id"])
    if missing == "manifest":
        (directory / "evidence-manifest.json").unlink()
    elif missing == "receipt":
        (directory / "delivery-receipt.json").write_text("{}")
    else:
        record = e.attempt_store.latest(e.store.read_state(result["run_id"]), "sources")
        data = read_json(root / record["result_ref"])
        (root / data["artifacts"][0]["path"]).write_text("changed evidence")
    with pytest.raises((ValueError, KeyError, OSError)):
        load_delivery(root, result["run_id"])

def test_wrong_business_acceptance_cannot_commit_done(root):
    spec, result = publish(root)
    callback = spec.registry.completions["report.acceptance", "2.0.0", "1.0"]
    def reject(context):
        outcome = callback(context)
        outcome["checks"][0]["passed"] = False
        return outcome
    spec.registry.completions["report.acceptance", "2.0.0", "1.0"] = reject
    executor = load_workflow_executor(root, result["run_id"], spec.registry)
    assert executor.run(result["run_id"]).status == "ESCALATED"
    assert not (executor.store.run_dir(result["run_id"]) / "delivery-receipt.json").exists()

def test_done_recheck_and_evidence_command_do_not_rewrite_receipt(root):
    from scheduler.evidence import generate_evidence_manifest
    spec, result = publish(root)
    e = run(root, spec, result)
    directory = e.store.run_dir(result["run_id"])
    manifest = (directory / "evidence-manifest.json").read_bytes()
    assert generate_evidence_manifest(root, result["run_id"]).path
    assert (directory / "evidence-manifest.json").read_bytes() == manifest
    assert e.run(result["run_id"]).status == "DONE"
    path, _, _ = load_delivery(root, result["run_id"])
    path.write_text("corrupt", encoding="utf-8")
    assert e.run(result["run_id"]).status == "INVALID_EVIDENCE"

def test_existing_execute_entry_loads_bound_workflow(root, capsys):
    import sys
    from scheduler.main import main
    spec, result = publish(root)
    with patch.object(sys, "argv", ["sched", "--root", str(root), "execute", result["run_id"]]):
        assert main() == 0
    assert GraphRunStore(root).read_state(result["run_id"]).status == "DONE"

def test_multiple_deliveries_require_selection(root):
    spec, result = publish(root)
    original = spec.registry.completions["report.acceptance", "2.0.0", "1.0"]
    def complete(context):
        data = original(context)
        data["deliverables"].append({**data["deliverables"][0], "id": "copy", "filename": "copy.md"})
        return data
    spec.registry.completions["report.acceptance", "2.0.0", "1.0"] = complete
    run(root, spec, result)
    with pytest.raises(ValueError, match="select"):
        load_delivery(root, result["run_id"])
    path, item, _ = load_delivery(root, result["run_id"], "copy")
    assert item["filename"] == "copy.md"

def test_initial_record_write_failure_is_not_accepted(root):
    spec = prepare(root, {"sources": ["source.txt"]})
    import scheduler.publication as module
    with patch.object(module, "_atomic_write_json", side_effect=OSError("disk unavailable")), pytest.raises(OSError):
        PublicationService(root).publish(spec)
    assert not (root / ".loop/runs").exists()
    assert not list((root / ".loop/publications").glob("p-*.json"))
    result = PublicationService(root).publish(spec)
    assert result["status"] == "ACCEPTED"

def test_first_file_lock_acquisition_is_safe_under_contention(root):
    from threading import Barrier
    from harness.persistence.atomic import _exclusive_lock
    for index in range(4):
        barrier = Barrier(8)
        owners = []
        count = []
        target = root / f"lock-{index}"
        def enter(number):
            barrier.wait(timeout=5)
            with _exclusive_lock(target):
                assert not owners
                owners.append(number)
                count.append(number)
                owners.pop()
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(enter, range(8)))
        assert sorted(count) == list(range(8))
        # No failed initializer may leave a handle open on Windows.
        target.with_name("." + target.name + ".lock").unlink()

def test_accepted_run_missing_revision_is_not_recreated(root):
    spec, result = publish(root)
    e = run(root, spec, result)
    before = e.store.read_state(result["run_id"]).to_dict()
    (e.store.run_dir(result["run_id"]) / "active-revision.json").unlink()
    with pytest.raises(ValueError, match="reconciliation"):
        PublicationService(root).publish(spec)
    assert e.store.read_state(result["run_id"]).to_dict() == before
    errors = WorkflowWorker(root, lambda binding: spec.registry).tick()
    assert "active run revision" in errors[result["publication_id"]]["message"]
