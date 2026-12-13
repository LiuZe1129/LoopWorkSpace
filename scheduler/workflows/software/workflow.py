"""软件编图器作为通用 WorkflowRegistry 的动态提供者注册。"""
from ...workflow import WorkflowDefinition
from ...plans import ExecutionPlan, validate_execution_plan_payload
from .compiler import build_execution_graph, validate_execution_graph_payload
from .bindings import default_ref


def register_software_workflow(registry, version="1.0.0"):
    if version not in {"1.0.0", "2.0.0"}:
        raise ValueError("software workflow version is unavailable")
    completion_ref = None
    metadata = {}
    if version == "2.0.0":
        from .publication import completion
        from ...node_contracts import HandlerRef
        completion_ref = HandlerRef("software.acceptance", "2.0.0").to_dict()
        registry.register_completion(completion_ref, completion)
        metadata = {"title": "软件交付", "phases": [
            {"id": "binding", "label": "规格绑定", "nodes": ["spec_binding_node"]},
            {"id": "planning", "label": "规划设计", "nodes": ["planning_node", "plan_gate_node", "architecture_impact_node", "architecture_gate_node", "design_spec_node", "design_gate_node", "drg_compile_node"]},
            {"id": "execution", "label": "实施测试", "nodes": ["implementation_drg_node"], "node_types": ["implementation", "test"]},
            {"id": "delivery", "label": "验收交付", "nodes": ["final_gate_node", "conformance_node", "delivery_review_node", "deploy_node", "done_node"]}]}
    def provider(inputs):
        plan = inputs["plan"]
        result = validate_execution_plan_payload(plan)
        if not result.ok:
            raise ValueError("; ".join(i.message for i in result.issues))
        graph = build_execution_graph(ExecutionPlan(None, plan))
        for node in graph["nodes"]:
            node["handler"] = default_ref(node).to_dict()
            if inputs.get("profile_config"):
                node["config_keys"] = [inputs["profile_config"]]
        graph["entry_nodes"] = ["spec_binding_node"]
        graph["terminal_nodes"] = ["done_node"]
        return graph
    registry.register_provider("software.compiler", "1.0.0", provider, validate_execution_graph_payload)
    return registry.register_definition(WorkflowDefinition(
        "software-delivery", version, {"id": "software.compiler", "version": "1.0.0"},
        input_schema={"type": "object", "required": ["plan"], "properties": {"plan": {"type": "object"}}},
        completion_ref=completion_ref, metadata=metadata))


def create_software_run(root, run_id, snapshot_path, *, harness_handler=None, profiles=None, execution_mode="harness"):
    from ...workflow import WorkflowRegistry, WorkflowAssembly, create_workflow_run
    from ...specs import load_spec_snapshot
    from ...plans import build_execution_plan
    from ...runs import RunState, SpecBinding, write_json, utc_now, GraphRunStore
    from .bindings import build_bindings
    snapshot = load_spec_snapshot(snapshot_path)
    if snapshot.issues:
        raise ValueError("invalid software snapshot")
    plan = build_execution_plan(run_id, snapshot)
    handlers, _, roles, artifacts, _ = build_bindings(root, execution_mode, harness_handler, production=execution_mode != "mock")
    registry = WorkflowRegistry(handlers)
    ref = register_software_workflow(registry)
    inputs = {"plan": plan.payload}
    config_refs = {"runtime": registry.register_config("software.runtime", "1.0.0", {
        "max_retries": 3, "wait_timeout_seconds": 86400})}
    if execution_mode != "mock":
        if not profiles:
            raise ValueError("software workflow requires pinned profile references")
        from harness.integration import AgentProfileStore
        from harness.contracts import AgentProfileRef
        profile_store = AgentProfileStore(root)
        for node in build_execution_graph(plan)["nodes"]:
            if handlers.resolve(default_ref(node)).max_tasks:
                if node["agent"] not in profiles:
                    raise ValueError(f"missing pinned profile for {node['agent']}")
                profile_store.load(AgentProfileRef.from_dict(profiles[node["agent"]]))
        config_refs["profiles"] = registry.register_config("software.profiles", "1.0.0", profiles)
        inputs["profile_config"] = "profiles"
    executor = create_workflow_run(root, run_id, registry, ref, inputs,
        WorkflowAssembly(config_refs=config_refs), roles=roles, artifact_types=artifacts,
        plan=plan.payload, initial_state=RunState(run_id, "BOUND", snapshot.spec_ref(root)))
    binding = SpecBinding(run_id, utc_now(), snapshot.spec_ref(root))
    write_json(GraphRunStore(root).run_dir(run_id) / "spec-binding.json", binding.to_dict())
    return executor, registry
