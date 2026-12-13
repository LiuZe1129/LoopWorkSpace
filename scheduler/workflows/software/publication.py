"""软件发布接入及验收交付契约；业务知识留在软件包。"""
import json
from pathlib import Path

from ...publication import PublicationSpec, PublicationService
from ...workflow import WorkflowRegistry, WorkflowAssembly, load_workflow_executor
from ...plans import build_execution_plan
from ...specs import load_spec_snapshot
from ...runs import read_json, GraphRunStore
from ...path_security import resolve_within
from ...completion import file_hash

def completion(context):
    def artifact(node, kind):
        return context.artifact(node, kind=kind)[1]
    snapshot = load_spec_snapshot(context.root / context.state.bound_spec.snapshot_uri)
    if snapshot.issues or snapshot.spec_ref(context.root) != context.state.bound_spec:
        raise ValueError("software input snapshot is no longer valid")
    gate = json.loads(artifact("final_gate_node", "gate-result").read_text(encoding="utf-8"))
    conformance = json.loads(artifact("conformance_node", "conformance-report").read_text(encoding="utf-8"))
    review = json.loads(artifact("delivery_review_node", "review-result").read_text(encoding="utf-8"))
    _, deploy_receipt = context.receipt("deploy_node")
    archives = [(i, a) for i, a in enumerate(deploy_receipt["artifacts"]) if a["path"].endswith(".zip")]
    records = [a for a in deploy_receipt["artifacts"] if a["path"].endswith(".json")]
    if len(archives) != 1 or len(records) != 1:
        raise ValueError("software delivery receipt is incomplete")
    deploy = read_json(context.root / records[0]["path"])
    index, archive = archives[0]
    rules = snapshot.payload["acceptance_criteria"]
    passed = {c["check_id"] for c in gate.get("checks", []) if c.get("passed") is True and c.get("type") == "command"}
    checks = [{"id": str(r["id"]), "passed": r["id"] in passed and gate.get("spec_hash") == context.state.bound_spec.content_hash,
               "node": "final_gate_node"} for r in rules]
    checks.extend([
        {"id": "software.conformance", "passed": conformance.get("overall") == "PASS", "node": "conformance_node"},
        {"id": "software.review", "passed": review.get("verdict") == "APPROVE", "node": "delivery_review_node"},
        {"id": "software.archive", "passed": deploy.get("sha256") == archive["sha256"], "node": "deploy_node"},
    ])
    return {"checks": checks, "deliverables": [{"id": "build", "node": "deploy_node",
        "artifact_index": index, "filename": "delivery.zip", "media_type": "application/zip"}]}

def prepare_snapshot(root, path, *, harness_handler=None, profiles=None):
    from .bindings import build_bindings, default_ref
    from .compiler import build_execution_graph
    from .workflow import register_software_workflow
    from harness.integration import AgentProfileStore
    from harness.contracts import AgentProfileRef
    snapshot = load_spec_snapshot(path)
    if snapshot.issues:
        raise ValueError("invalid published software snapshot")
    if harness_handler is None:
        from harness.runtime_factory import RuntimeFactory
        from .harness_handler import HarnessNodeHandler
        runtime = RuntimeFactory(root).build()
        harness_handler = HarnessNodeHandler(root, runtime.runner, runtime.profile_resolver)
    if profiles is None:
        profiles = read_json(Path(root) / ".loop/harness/agent-bindings.json")
    plan = build_execution_plan("publication", snapshot)
    handlers, _, roles, artifacts, _ = build_bindings(root, "harness", harness_handler, production=True)
    profile_store = AgentProfileStore(root)
    for node in build_execution_graph(plan)["nodes"]:
        if handlers.resolve(default_ref(node)).max_tasks:
            profile_store.load(AgentProfileRef.from_dict(profiles[node["agent"]]))
    registry = WorkflowRegistry(handlers)
    ref = register_software_workflow(registry, "2.0.0")
    refs = {"profiles": registry.register_config("software.profiles", "1.0.0", profiles),
            "runtime": registry.register_config("software.runtime", "1.0.0", {
                "max_retries": 3, "wait_timeout_seconds": 86400})}
    return PublicationSpec(registry, ref, {"plan": plan.payload, "profile_config": "profiles"},
                           WorkflowAssembly(config_refs=refs), roles, artifacts, plan.payload, snapshot.spec_ref(root))

def restore(root, binding):
    from harness.runtime_factory import RuntimeFactory
    from .harness_handler import HarnessNodeHandler
    from .bindings import build_bindings
    from .workflow import register_software_workflow
    runtime = RuntimeFactory(root).build()
    handler = HarnessNodeHandler(root, runtime.runner, runtime.profile_resolver)
    handlers, _, _, _, _ = build_bindings(root, "harness", handler, production=True)
    registry = WorkflowRegistry(handlers)
    register_software_workflow(registry, binding["workflow"]["version"])
    return registry

def prepare(root, request):
    return prepare_snapshot(root, resolve_within(root, request["snapshot"]))

def publish_snapshot(root, path):
    from ...lifecycle import TERMINAL
    spec = prepare_snapshot(root, path)
    result = PublicationService(root).publish(spec)
    executor = load_workflow_executor(root, result["run_id"], spec.registry)
    # Zero-delay retries are driven here too; persistent worker owns future timers.
    for _ in range(64):
        execution = executor.run(result["run_id"])
        status = execution.status
        state = GraphRunStore(root).read_state(result["run_id"])
        if status in TERMINAL or status == "INVALID_EVIDENCE" or status.startswith("AWAITING_") or state.runtime.get("retry_due") and any(
            when > __import__("time").time() for when in state.runtime["retry_due"].values()):
            break
    return {**result, "status": status, "error": "; ".join(i.message for i in execution.issues) or state.last_error}
