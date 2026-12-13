"""工作流定义、显式装配、通用图校验与原子图修订提交。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from harness.persistence.atomic import _atomic_write_json, _exclusive_lock
from harness.schema_validation import validate_json_schema
from .node_attempts import content_hash
from .node_contracts import HandlerRef
from .path_security import resolve_within
from .runs import GraphRunStore, RunState, read_json
from .state import ValidationResult


@dataclass(frozen=True)
class WorkflowRef:
    workflow_id: str
    version: str
    content_hash: str


@dataclass(frozen=True)
class WorkflowDefinition:
    workflow_id: str
    version: str
    graph_provider: dict
    input_schema: dict = field(default_factory=lambda: {"type": "object"})
    handler_slots: dict[str, str] = field(default_factory=dict)
    handler_dependencies: tuple[dict, ...] = ()
    policy_refs: dict[str, dict] = field(default_factory=dict)
    completion_ref: dict | None = None
    metadata: dict = field(default_factory=dict)

    def to_dict(self):
        value = asdict(self)
        if self.completion_ref is None:
            value.pop("completion_ref")
        if not self.metadata:
            value.pop("metadata")
        return value

    def to_ref(self):
        return WorkflowRef(self.workflow_id, self.version, content_hash(self.to_dict()))


@dataclass(frozen=True)
class WorkflowAssembly:
    handler_bindings: dict[str, dict] = field(default_factory=dict)
    config_refs: dict[str, dict] = field(default_factory=dict)

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class GraphDefinition:
    nodes: tuple[dict, ...]
    edges: tuple[dict, ...]
    entry_nodes: tuple[str, ...]
    terminal_nodes: tuple[str, ...]

    def to_dict(self):
        return {k: list(v) for k, v in asdict(self).items()}


@dataclass(frozen=True)
class RunBindingSnapshot:
    payload: dict

    @property
    def content_hash(self):
        return content_hash(self.payload)


@dataclass(frozen=True)
class GraphRevision:
    revision_id: str
    content_hash: str
    parent: str | None


class WorkflowRegistry:
    """精确版本注册；定义、图提供者、处理器及配置分别维护。"""
    def __init__(self, handlers):
        self.handlers = handlers
        self.definitions = {}
        self.providers = {}
        self.configs = {}
        self.completions = {}

    def register_completion(self, reference, callback):
        ref = HandlerRef.from_dict(reference)
        key = (ref.id, ref.version, ref.contract_version)
        if ref.version == "latest" or key in self.completions:
            raise ValueError("completion requires a unique exact version")
        self.completions[key] = callback

    def resolve_completion(self, reference):
        ref = HandlerRef.from_dict(reference)
        try:
            return self.completions[ref.id, ref.version, ref.contract_version]
        except KeyError as exc:
            raise ValueError("bound completion implementation is unavailable") from exc

    def register_definition(self, definition):
        key = (definition.workflow_id, definition.version)
        if not all(isinstance(x, str) and x and x != "latest" for x in key):
            raise ValueError("workflow requires an exact identity/version")
        if key in self.definitions:
            raise ValueError("workflow version already registered")
        self.definitions[key] = deepcopy(definition.to_dict())
        return definition.to_ref()

    def register_provider(self, id, version, provider, validator=None):
        if not version or version == "latest" or (id, version) in self.providers:
            raise ValueError("provider requires a unique exact version")
        self.providers[id, version] = (provider, validator)

    def register_config(self, id, version, value):
        if not version or version == "latest" or (id, version) in self.configs:
            raise ValueError("configuration requires a unique exact version")
        self.configs[id, version] = deepcopy(value)
        return {"id": id, "version": version, "content_hash": content_hash(value)}

    def config(self, ref):
        value = self.configs[ref["id"], ref["version"]]
        if ref.get("content_hash") != content_hash(value):
            raise ValueError("configuration hash mismatch")
        return deepcopy(value)

    def definition(self, ref):
        payload = self.definitions[ref.workflow_id, ref.version]
        if content_hash(payload) != ref.content_hash:
            raise ValueError("workflow definition hash mismatch")
        return WorkflowDefinition(**deepcopy(payload))


def validate_graph(graph):
    """只检查图结构与数据依赖，不解释软件节点或业务角色。"""
    result = ValidationResult(ok=True)
    def error(message):
        result.add("workflow.invalid_graph", "critical", message)
    nodes, edges = graph.get("nodes"), graph.get("edges")
    if not isinstance(nodes, list) or not nodes or not isinstance(edges, list):
        error("graph requires nonempty nodes and an edge list")
        return result
    if any(not isinstance(n, dict) or not isinstance(n.get("id"), str) or not n["id"] for n in nodes):
        error("every node requires a string id")
        return result
    ids = {n["id"] for n in nodes}
    if len(ids) != len(nodes):
        error("duplicate node ids")
    for node in nodes:
        if not isinstance(node.get("inputs", {}), dict) or not isinstance(node.get("outputs", {}), dict):
            error("node inputs and outputs must be objects")
    for key in ("entry_nodes", "terminal_nodes"):
        if not isinstance(graph.get(key), list) or any(not isinstance(x, str) for x in graph[key]):
            error(f"{key} must be a list of node ids")
    if not isinstance(graph.get("policy_targets", {}), dict):
        error("policy_targets must be an object")
    if not result.ok:
        return result
    parents = {id: set() for id in ids}
    children = {id: set() for id in ids}
    for edge in edges:
        if not isinstance(edge, dict) or edge.get("source") not in ids or edge.get("target") not in ids:
            error("edge refers to an unknown node")
            continue
        parents[edge["target"]].add(edge["source"])
        children[edge["source"]].add(edge["target"])
    pending = set(ids)
    order = []
    while pending:
        ready = sorted(n for n in pending if parents[n] <= set(order))
        if not ready:
            error("graph must be a DAG")
            return result
        order.extend(ready)
        pending.difference_update(ready)
    roots = {n for n in ids if not parents[n]}
    entries = graph.get("entry_nodes")
    terminals = graph.get("terminal_nodes")
    if not isinstance(entries, list) or set(entries) != roots:
        error("entry_nodes must explicitly declare all roots")
    if not isinstance(terminals, list) or not terminals or not set(terminals) <= ids:
        error("terminal_nodes must declare known nodes")
    else:
        ancestors = set(terminals)
        for node in reversed(order):
            if node in ancestors:
                ancestors.update(parents[node])
        if ancestors != ids:
            error("every node must contribute to a declared terminal")
    by_id = {n["id"]: n for n in nodes}
    ancestors = {}
    for id in order:
        ancestors[id] = set(parents[id])
        for parent in parents[id]:
            ancestors[id].update(ancestors[parent])
    for node in nodes:
        direct, slot = "handler" in node, "handler_slot" in node
        if direct == slot:
            error(f"{node['id']}: declare exactly one handler or handler_slot")
        for port, binding in node.get("inputs", {}).items():
            if not isinstance(binding, dict):
                error(f"{node['id']}.{port}: invalid input binding")
                continue
            source, output = binding.get("node"), binding.get("output")
            if source not in ancestors[node["id"]]:
                error(f"{node['id']}.{port}: producer is not an upstream dependency")
                continue
            declaration = by_id[source].get("outputs", {}).get(output)
            if declaration is None or declaration != binding.get("contract"):
                error(f"{node['id']}.{port}: missing or incompatible output contract")
    for targets in graph.get("policy_targets", {}).values():
        if not isinstance(targets, list) or not set(targets) <= ids:
            error("policy target refers to an unknown node")
    if graph.get("completion", "all_required") != "all_required":
        error("unsupported completion policy")
    return result


def compile_workflow(registry, reference, inputs, assembly):
    definition = registry.definition(reference)
    if definition.completion_ref:
        registry.resolve_completion(definition.completion_ref)
    errors = validate_json_schema(inputs, definition.input_schema)
    if errors:
        raise ValueError("invalid workflow input: " + "; ".join(errors))
    provider_ref = definition.graph_provider
    try:
        provider, validator = registry.providers[provider_ref["id"], provider_ref["version"]]
    except KeyError as exc:
        raise ValueError("exact graph provider version is unavailable") from exc
    graph = provider(deepcopy(inputs))
    graph = graph.to_dict() if isinstance(graph, GraphDefinition) else deepcopy(graph)
    validation = validate_graph(graph)
    if validator:
        validation.issues.extend(validator(graph).issues)
        validation.ok = not validation.issues
    issues = [i.message for i in validation.issues]
    if set(assembly.handler_bindings) - set(definition.handler_slots):
        issues.append("assembly contains undeclared slots")
    if any(k in definition.policy_refs and definition.policy_refs[k] != v for k, v in assembly.config_refs.items()):
        issues.append("assembly cannot override a declared policy reference")
    configs = {}
    for key, ref in {**definition.policy_refs, **assembly.config_refs}.items():
        try:
            configs[key] = registry.config(ref)
        except (KeyError, ValueError) as exc:
            issues.append(f"configuration {key}: {exc}")
    for dependency in definition.handler_dependencies:
        try:
            registry.handlers.resolve(HandlerRef.from_dict(dependency))
        except (KeyError, ValueError, TypeError) as exc:
            issues.append(str(exc))
    bindings = {}
    for node in graph.get("nodes", []):
        if not isinstance(node, dict):
            continue
        try:
            if "handler_slot" in node:
                slot = node["handler_slot"]
                if slot not in definition.handler_slots:
                    raise ValueError(f"undeclared handler slot: {slot}")
                ref = HandlerRef.from_dict(assembly.handler_bindings[slot])
                if ref.contract_version != definition.handler_slots[slot]:
                    raise ValueError("slot contract version mismatch")
            else:
                ref = HandlerRef.from_dict(node["handler"])
            if ref.version == "latest":
                raise ValueError("exact handler version required")
            entry = registry.handlers.resolve(ref)
            for key in node.get("config_keys", []):
                if key not in configs:
                    raise ValueError(f"missing node configuration: {key}")
            if entry.preflight:
                entry.preflight(node)
            bindings[node["id"]] = ref.to_dict()
            node.pop("handler_slot", None)
            node["handler"] = ref.to_dict()
        except Exception as exc:
            issues.append(f"{node.get('id')}: {exc}")
    if issues:
        raise ValueError("; ".join(issues))
    graph.setdefault("completion", "all_required")
    snapshot = RunBindingSnapshot({
        "workflow": asdict(reference), "definition": definition.to_dict(),
        "assembly": assembly.to_dict(), "assembly_hash": content_hash(assembly.to_dict()),
        "input": deepcopy(inputs), "input_hash": content_hash(inputs),
        "provider": provider_ref, "handlers": bindings, "configs": configs,
    })
    return graph, snapshot


class RevisionStore:
    """候选文件先完整落盘，活动指针是唯一提交点；根目录文件仅为兼容视图。"""
    def __init__(self, root, run_id):
        self.root = Path(root).resolve()
        self.run_id = run_id
        self.run_dir = GraphRunStore(root).run_dir(run_id)
        self.pointer = self.run_dir / "active-revision.json"

    def current(self):
        if not self.pointer.is_file():
            return None
        pointer = read_json(self.pointer)
        bundle = read_json(resolve_within(self.run_dir, pointer["path"]))
        if content_hash(bundle) != pointer["content_hash"]:
            raise ValueError("active revision integrity check failed")
        if content_hash(bundle["binding"]) != bundle["binding_hash"]:
            raise ValueError("binding snapshot integrity check failed")
        return bundle

    def commit(self, graph, binding, *, plan=None, expected_parent=None):
        with GraphRunStore(self.root).dispatch_lock(self.run_id):
            return self._commit(graph, binding, plan=plan, expected_parent=expected_parent)

    def _commit(self, graph, binding, *, plan=None, expected_parent=None):
        validation = validate_graph(graph)
        if not validation.ok:
            raise ValueError("; ".join(i.message for i in validation.issues))
        if binding.payload["handlers"] != {n["id"]: n["handler"] for n in graph["nodes"]}:
            raise ValueError("binding does not match executable graph")
        if binding.payload["assembly_hash"] != content_hash(binding.payload["assembly"]):
            raise ValueError("invalid assembly hash")
        if binding.payload["input_hash"] != content_hash(binding.payload["input"]):
            raise ValueError("invalid compilation input hash")
        if binding.payload["workflow"]["content_hash"] != content_hash(binding.payload["definition"]):
            raise ValueError("invalid workflow hash")
        from .lifecycle import policy_validate
        policy_validate(binding.payload["configs"].get("runtime", {}), graph)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        with _exclusive_lock(self.pointer):
            previous = self.current()
            parent = previous["revision_id"] if previous else None
            if parent != expected_parent:
                raise ValueError("stale graph revision commit")
            state_path = self.run_dir / "run-state.json"
            if previous and state_path.is_file():
                state = GraphRunStore(self.root).read_state(self.run_id)
                if previous["binding"]["workflow"] != binding.payload["workflow"] or previous["binding"]["assembly_hash"] != binding.payload["assembly_hash"]:
                    raise ValueError("running workflow/assembly upgrade requires explicit migration")
                if (any(previous["binding"].get(key) != binding.payload.get(key) for key in ("roles", "artifact_types", "runtime_engine"))
                        or previous["binding"]["configs"] != binding.payload["configs"]):
                    raise ValueError("bound execution configuration cannot change in place")
                if state.status not in {"BOUND", "PLANNING", "RUNNING"}:
                    raise ValueError("graph revision requires an active run")
                allowed_refs = [*previous["binding"]["handlers"].values(),
                                *previous["binding"]["definition"].get("handler_dependencies", []),
                                *previous["binding"]["assembly"]["handler_bindings"].values()]
                if any(n["handler"] not in allowed_refs for n in graph["nodes"]):
                    raise ValueError("new node handler is not part of the fixed assembly")
                if any(k not in binding.payload["configs"] for n in graph["nodes"] for k in n.get("config_keys", [])):
                    raise ValueError("new node configuration is not bound")
                protected = set(state.completed_nodes) | ({state.active_node} if state.active_node else set())
                old_nodes = {n["id"]: n for n in previous["graph"]["nodes"]}
                new_nodes = {n["id"]: n for n in graph["nodes"]}
                for id in old_nodes.keys() & new_nodes.keys():
                    if old_nodes[id]["handler"] != new_nodes[id]["handler"] or old_nodes[id].get("config_keys", []) != new_nodes[id].get("config_keys", []):
                        raise ValueError("existing node execution binding requires explicit migration")
                for id in protected:
                    before = sorted(e["source"] for e in previous["graph"]["edges"] if e["target"] == id)
                    after = sorted(e["source"] for e in graph["edges"] if e["target"] == id)
                    if old_nodes.get(id) != new_nodes.get(id) or before != after:
                        raise ValueError("cannot replace a completed or in-flight node")
            graph = deepcopy(graph)
            graph["binding_snapshot_hash"] = binding.content_hash
            graph["workflow"] = binding.payload["workflow"]
            graph.pop("content_hash", None)
            graph["content_hash"] = "sha256:" + content_hash(graph)
            body = {"graph": graph, "binding": deepcopy(binding.payload), "binding_hash": binding.content_hash,
                    "plan": deepcopy(plan), "parent": parent}
            revision_id = "gr-" + content_hash(body)[:24]
            body["revision_id"] = revision_id
            path = self.run_dir / "revisions" / (revision_id + ".json")
            _atomic_write_json(path, body)
            _atomic_write_json(self.pointer, {"revision_id": revision_id,
                "path": path.relative_to(self.run_dir).as_posix(), "content_hash": content_hash(body)})
        return GraphRevision(revision_id, content_hash(body), parent)

    def materialize(self):
        bundle = self.current()
        if bundle:
            _atomic_write_json(self.run_dir / "execution-graph.json", bundle["graph"])
            if bundle["plan"] is not None:
                _atomic_write_json(self.run_dir / "execution-plan.json", bundle["plan"])
        return bundle


def static_provider(graph):
    frozen = deepcopy(graph)
    return lambda inputs: deepcopy(frozen)


def create_workflow_run(root, run_id, registry, reference, inputs, assembly, *, roles, artifact_types=None, plan=None, initial_state=None):
    """创建通用运行；输入无需软件 SPEC。发布幂等入口留待阶段五。"""
    from .executor import DRGExecutor
    graph, binding = compile_workflow(registry, reference, inputs, assembly)
    executor = DRGExecutor(root, handler_registry=registry.handlers, role_contracts=roles,
                          artifact_types=artifact_types or {}, graph_validator=validate_graph)
    from .tool_contracts import validate_tool_contracts
    issues = [*executor.preflight(graph), *validate_tool_contracts(
        graph, run_id, contracts=roles, artifact_types=artifact_types or {}).issues]
    if issues:
        raise ValueError("; ".join(i.message for i in issues))
    from .lifecycle import policy_validate
    policy_validate(binding.payload["configs"].get("runtime", {}), graph)
    binding.payload["runtime_engine"] = "lifecycle.v1"
    binding.payload["roles"] = {key: role.to_dict() for key, role in roles.items()}
    binding.payload["artifact_types"] = {key: sorted(value) for key, value in (artifact_types or {}).items()}
    executor.workflow_registry = registry
    store = GraphRunStore(root)
    path = store.run_dir(run_id)
    if path.exists():
        raise ValueError("run already exists")
    state = initial_state or RunState(run_id, "BOUND", None)
    if state.run_id != run_id or state.attempts or state.active_node or state.completed_nodes or state.status != "BOUND":
        raise ValueError("initial run state is not fresh")
    path.mkdir(parents=True)
    for name in ("artifacts", "context-packs", "state-snapshots"):
        (path / name).mkdir()
    store.write_state(state)
    RevisionStore(root, run_id).commit(graph, binding, plan=plan)
    RevisionStore(root, run_id).materialize()
    return executor


def load_workflow_executor(root, run_id, registry):
    """按固定快照恢复处理器与角色，缺版本或配置不一致时拒绝。"""
    from .executor import DRGExecutor
    from .role_contracts import ToolContract
    bundle = RevisionStore(root, run_id).current()
    if bundle is None:
        raise ValueError("legacy run requires an explicit software adapter")
    binding = bundle["binding"]
    registry.definition(WorkflowRef(**binding["workflow"]))
    if binding["definition"].get("completion_ref"):
        registry.resolve_completion(binding["definition"]["completion_ref"])
    for ref in binding["handlers"].values():
        registry.handlers.resolve(HandlerRef.from_dict(ref))
    for key, ref in {**binding["definition"].get("policy_refs", {}), **binding["assembly"]["config_refs"]}.items():
        if registry.config(ref) != binding["configs"][key]:
            raise ValueError("bound configuration unavailable")
    roles = {}
    for key, value in binding["roles"].items():
        value = dict(value)
        value["node_types"] = set(value["node_types"])
        value["artifact_types"] = set(value["artifact_types"])
        roles[key] = ToolContract(**value)
    executor = DRGExecutor(root, handler_registry=registry.handlers, role_contracts=roles,
                       artifact_types={k: set(v) for k, v in binding["artifact_types"].items()},
                       graph_validator=validate_graph)
    executor.workflow_registry = registry
    return executor
