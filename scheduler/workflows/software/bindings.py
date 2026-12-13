"""软件节点的版本化注册与旧执行图兼容映射。"""
from dataclasses import replace
from ...node_contracts import HandlerRef, HandlerRegistry, HandlerRegistration, LegacyHandlerAdapter, NodeResult
from .nodes import SoftwareNodeHandlers
from .contracts import DEFAULT_TOOL_CONTRACTS, NODE_TYPE_ARTIFACT_TYPES

FIXED_HANDLERS = {
    "spec_binding_node": "binding", "planning_node": "plan",
    "plan_gate_node": "gate", "architecture_impact_node": "impact",
    "architecture_gate_node": "gate", "design_spec_node": "design",
    "design_gate_node": "design_gate", "drg_compile_node": "compile",
    "implementation_drg_node": "implementation_entry",
    "final_gate_node": "final_gate", "conformance_node": "conformance",
    "delivery_review_node": "review", "deploy_node": "delivery", "done_node": "done",
}


def default_ref(node):
    name = FIXED_HANDLERS.get(node["id"])
    if name is None:
        name = "harness" if node.get("type") in {"implementation", "test", "gate", "plan_gate"} else "unsupported"
    return HandlerRef("software." + name)


def runtime_roles():
    roles = {}
    for name, role in DEFAULT_TOOL_CONTRACTS.items():
        tools = set(role.allowed_tools)
        if any(x.startswith("read_") for x in tools):
            tools.add("read_file")
        if tools & {"write_json", "code_edit"}:
            tools.add("write_file")
        if any(x.startswith("shell_") for x in tools):
            tools.add("shell_exec")
        roles[name] = replace(role, allowed_tools=sorted(tools))
    return roles


def build_bindings(root, mode, harness_handler=None, node_handlers=None, agent_handlers=None, production=False):
    registry = HandlerRegistry()
    legacy = SoftwareNodeHandlers(root, mode)
    def register(name, callback, *, max_tasks=0, refresh_graph=False):
        adapted = LegacyHandlerAdapter(callback)
        registry.register(HandlerRegistration(HandlerRef(name), adapted,
            max_tasks=max_tasks, refresh_graph=refresh_graph,
            preflight=getattr(harness_handler, "preflight", None) if max_tasks else None,
            recover=adapted if name in {"software.harness", "software.final_gate"} and max_tasks else None))
    def mock(run, graph, state, node):
        path = legacy.write_node_result(run, node)
        return legacy.artifact_result(node["id"], "node-result", path, "Mock node result")
    fixed = {
        "gate": lambda r, g, s, n: legacy.execute_gate_node(r, s, n),
        "design": lambda r, g, s, n: legacy.execute_design_spec_node(r, s, n),
        "design_gate": lambda r, g, s, n: legacy.execute_design_gate_node(r, s, n),
        "compile": lambda r, g, s, n: legacy.execute_drg_compile_node(r, s, n),
        "conformance": legacy.execute_conformance_node,
        "done": lambda r, g, s, n: legacy.execute_done_node(r, n),
    }
    if production:
        from ...delivery_handlers import DeliveryHandlers
        delivery = DeliveryHandlers(root, harness_handler)
        fixed.update({name: getattr(delivery, name) for name in (
            "binding", "plan", "impact", "implementation_entry", "final_gate", "review", "delivery")})
    elif mode == "mock":
        fixed.update({name: mock for name in ("binding", "plan", "impact", "implementation_entry")})
        fixed.update({
            "final_gate": lambda r, g, s, n: legacy.execute_gate_node(r, s, n),
            "review": lambda r, g, s, n: legacy.execute_review_node(r, n),
            "delivery": lambda r, g, s, n: legacy.execute_deploy_node(r, n),
        })
    elif harness_handler is not None:
        fixed["final_gate"] = harness_handler
    for name, callback in fixed.items():
        register("software." + name, callback, max_tasks=int(name == "final_gate" and mode != "mock"),
                 refresh_graph=name == "compile")
    if harness_handler is not None:
        register("software.harness", harness_handler, max_tasks=1)
    elif mode == "mock":
        def mock_task(r, g, s, n):
            if n["type"] in {"test", "gate", "plan_gate"}:
                return legacy.execute_test_node(r, s, n) if n["type"] == "test" else legacy.execute_gate_node(r, s, n)
            return mock(r, g, s, n)
        register("software.harness", mock_task)
    node_refs, agent_refs = {}, {}
    for group, items, target in (("node", node_handlers or {}, node_refs), ("agent", agent_handlers or {}, agent_refs)):
        for index, (key, callback) in enumerate(items.items()):
            ref = HandlerRef(f"legacy.{group}.{index}")
            register(ref.id, callback, max_tasks=1)
            target[key] = ref
    def resolve(node):
        if node["id"] in node_refs:
            return node_refs[node["id"]]
        if node.get("agent") in agent_refs:
            return agent_refs[node["agent"]]
        return HandlerRef.from_dict(node["handler"]) if "handler" in node else default_ref(node)
    return registry, resolve, runtime_roles(), dict(NODE_TYPE_ARTIFACT_TYPES), legacy
