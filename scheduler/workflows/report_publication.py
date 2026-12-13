"""报告包的输入接入、验收与本地报告交付。"""
import json
from ..path_security import resolve_within
from ..publication import PublicationSpec

def completion(context):
    _, review = context.artifact("review", kind="review")
    checks = json.loads(review.read_text(encoding="utf-8"))
    index, report = context.artifact("report", kind="report")
    return {"checks": [{"id": key, "passed": checks.get(key) is True, "node": "review"} for key in ("sources", "sections", "nonempty")],
            "deliverables": [{"id": "report", "node": "report", "artifact_index": index,
                              "filename": "report.md", "media_type": "text/markdown"}]}

def restore(root, binding):
    from .report import register_report_workflow
    return register_report_workflow(binding["workflow"]["version"])[0]

def prepare(root, request):
    from .report import register_report_workflow, report_assembly
    registry, ref, roles = register_report_workflow("2.0.0")
    if not isinstance(request.get("sources"), list) or not request["sources"]:
        raise ValueError("report sources must be a nonempty list")
    sources = []
    for name in request["sources"]:
        path = resolve_within(root, name)
        text = path.read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError("report source is empty")
        sources.append(f"Source: {name}\n" + text)
    assembly = report_assembly(registry, sources, "2.0.0")
    return PublicationSpec(registry, ref, {}, assembly, roles)
