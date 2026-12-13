"""本地资料报告工作流；1.x 保留兼容，2.x 增加业务验收与交付契约。"""
import json
from ..node_contracts import HandlerRef, HandlerRegistration, HandlerRegistry, NodeResult, NodeError
from ..role_contracts import ToolContract
from ..workflow import WorkflowAssembly, WorkflowDefinition, WorkflowRegistry, static_provider
from ..path_security import resolve_within

def register_report_workflow(version="1.0.0"):
    if version not in {"1.0.0", "2.0.0"}:
        raise ValueError("report workflow version is unavailable")
    modern = version == "2.0.0"
    handlers = HandlerRegistry()
    def reference(id):
        return HandlerRef(id, version)
    def write_artifact(context, name, kind, content):
        path = context.artifact_dir / name
        path.write_text(content, encoding="utf-8")
        return NodeResult("success", name, [{"type": kind, "path": path.relative_to(context.root).as_posix(),
                                            "description": name}])
    def collect(context):
        return write_artifact(context, "sources.txt", "sources", "\n".join(context.execution_config["materials"]["sources"]))
    def analyze(context):
        return write_artifact(context, "analysis.txt", "analysis",
                              "Materials: " + str(len(context.execution_config["materials"]["sources"])))
    def draft(context):
        materials = {name: resolve_within(context.root, ref["path"]).read_text(encoding="utf-8")
                     for name, ref in context.node["resolved_inputs"].items()}
        values = list(materials.values())
        content = "# Source report\n\n" + "\n\n".join(values)
        if modern:
            content = "# Source report\n\n## Sources\n\n" + materials["sources"] + "\n\n## Analysis\n\n" + materials["analysis"]
        return write_artifact(context, "report.md", "report", content)
    def review(context):
        document = resolve_within(context.root, context.node["resolved_inputs"]["document"]["path"]).read_text(encoding="utf-8")
        from ..completion import CompletionContext
        from ..runs import GraphRunStore
        from ..workflow import RevisionStore
        state = GraphRunStore(context.root).read_state(context.run_id)
        evidence = CompletionContext(context.root, state, RevisionStore(context.root, context.run_id).current())
        _, source = evidence.artifact("sources", kind="sources")
        checks = {"sources": source.read_text(encoding="utf-8") in document,
                  "sections": all(section in document for section in ("## Sources", "## Analysis")),
                  "nonempty": bool(document.strip())}
        if not all(checks.values()):
            return NodeResult("failed", "report acceptance failed", suggested_action="rework",
                              error_info=NodeError("report_acceptance", "validation", True))
        return write_artifact(context, "review.json", "review", json.dumps(checks))
    entries = [("report.collect", collect, "sources"), ("report.analyze", analyze, "analysis"),
               ("report.draft", draft, "report")]
    if modern:
        entries.append(("report.review", review, "review"))
    for id, function, kind in entries:
        handlers.register(HandlerRegistration(reference(id), function, required_artifacts=(kind,)))
    registry = WorkflowRegistry(handlers)
    graph = {
        "nodes": [
            {"id": "sources", "type": "collect", "agent": "analyst", "handler_slot": "collect",
             "config_keys": ["materials"], "outputs": {"text": "sources"}},
            {"id": "analysis", "type": "analyze", "agent": "analyst", "handler": reference("report.analyze").to_dict(),
             "config_keys": ["materials"], "outputs": {"text": "analysis"}},
            {"id": "report", "type": "compose", "agent": "analyst", "handler_slot": "compose",
             "inputs": {"sources": {"node": "sources", "output": "text", "contract": "sources"},
                        "analysis": {"node": "analysis", "output": "text", "contract": "analysis"}},
             "outputs": {"document": "report"}},
        ],
        "edges": [{"source": "sources", "target": "report"}, {"source": "analysis", "target": "report"}],
        "entry_nodes": ["sources", "analysis"], "terminal_nodes": ["report"],
    }
    completion_ref = None
    metadata = {}
    if modern:
        for node in graph["nodes"]:
            node["phase"] = "production"
        graph["nodes"].append({"id": "review", "type": "verify", "agent": "analyst", "phase": "acceptance",
            "handler": reference("report.review").to_dict(), "rework_target": "report",
            "inputs": {"document": {"node": "report", "output": "document", "contract": "report"}}})
        graph["edges"].append({"source": "report", "target": "review"})
        graph["terminal_nodes"] = ["review"]
        from .report_publication import completion
        completion_ref = HandlerRef("report.acceptance", "2.0.0").to_dict()
        registry.register_completion(completion_ref, completion)
        metadata = {"title": "资料报告", "phases": [{"id": "production", "label": "资料分析与报告"},
                    {"id": "acceptance", "label": "验收交付"}]}
    registry.register_provider("report.static", version, static_provider(graph))
    definition = WorkflowDefinition("local-report", version,
        {"id": "report.static", "version": version}, handler_slots={"collect": "1.0", "compose": "1.0"},
        completion_ref=completion_ref, metadata=metadata)
    ref = registry.register_definition(definition)
    roles = {"analyst": ToolContract("analyst", {"collect", "analyze", "compose", *({"verify"} if modern else set())},
        ["read_file", "write_file"], [".loop/runs/{run_id}/**"], [".loop/runs/{run_id}/**"],
        {"sources", "analysis", "report", *({"review"} if modern else set())})}
    return registry, ref, roles

def report_assembly(registry, sources, version="1.0.0"):
    material_ref = registry.register_config("report.materials", "1.0.0", {"sources": list(sources)})
    return WorkflowAssembly(
        {"collect": HandlerRef("report.collect", version).to_dict(), "compose": HandlerRef("report.draft", version).to_dict()},
        {"materials": material_ref})
