"""按工作流元数据投影节点、验收和交付，不维护业务节点列表。"""
from scheduler.workflow import RevisionStore
from scheduler.runs import GraphRunStore
from scheduler.completion import CompletionService

def project(reader, folder, state, executions):
    bundle = RevisionStore(reader.root, state["run_id"]).current()
    definition = bundle["binding"]["definition"]
    metadata = definition.get("metadata", {})
    phases = metadata.get("phases") or [{"id": "execution", "label": "工作流执行"}]
    nodes = []
    presentation = {"SUCCEEDED": "done", "FAILED": "failed", "RUNNING": "current",
                    "WAITING_INPUT": "blocked", "RETRY_WAIT": "blocked"}
    for node in bundle["graph"]["nodes"]:
        lifecycle = state.get("node_states", {}).get(node["id"], "PENDING")
        index = next((i for i, phase in enumerate(phases) if node.get("phase") == phase["id"]
                      or node["id"] in phase.get("nodes", []) or node.get("type") in phase.get("node_types", [])), 0)
        nodes.append({**{k: node[k] for k in ("id", "label", "agent", "type", "work_package_id") if k in node},
                      "lifecycle": lifecycle, "phase_index": index, "status": presentation.get(lifecycle, "pending"),
                      "attempt": state.get("attempts", {}).get(node["id"], 0),
                      "executions": executions.get((state["run_id"], node["id"]), [])})
    deliveries, acceptance = [], []
    if state.get("status") == "DONE" and definition.get("completion_ref"):
        try:
            pointer = reader.read(folder / "delivery-receipt.json")
            if pointer != state.get("runtime", {}).get("delivery_receipt"):
                raise ValueError("uncommitted delivery receipt")
            receipt = CompletionService(reader.root, state["run_id"]).validate(
                pointer, GraphRunStore(reader.root).read_state(state["run_id"]), bundle)
            deliveries = [{k: item[k] for k in ("id", "filename", "media_type", "size")} for item in receipt["deliverables"]]
            acceptance = [{"id": c["id"], "title": c["id"], "status": "PASS", "node": c["node"],
                           "checks": [{"status": "PASS", "attempt_id": c["attempt_id"]}],
                           "evidence": [a["path"] for a in c["evidence"]]} for c in receipt["checks"]]
        except (OSError, ValueError, KeyError) as exc:
            reader.warnings.append(f"{state['run_id']}: {exc}")
    runtime = state.get("runtime") or {}
    wait = runtime.get("wait") if state["status"] == "AWAITING_INPUT" else None
    history = [{"node": row.get("node"), "action": row["action"],
                "note": (row.get("evidence") or {}).get("note", "")}
               for row in runtime.get("wait_history", []) if row.get("action") in ("approve", "reject")
               and isinstance(row.get("evidence") or {}, dict)]
    return {"wait": wait, "reviews": history, "id": state["run_id"], "version": (state.get("bound_spec") or {}).get("version") or bundle["binding"]["workflow"]["version"],
            "title": metadata.get("title") or state["run_id"], "workflow": bundle["binding"]["workflow"],
            "phases": phases, "nodes": nodes, "edges": [{"source": e["source"], "target": e["target"]} for e in bundle["graph"].get("edges", [])], "status": state["status"], "error": state.get("last_error"),
            "downloadable": bool(deliveries), "deliveries": deliveries, "acceptance": acceptance,
            "evaluated": bool(acceptance), "packages": [],
            "events": reader.read(folder / "events.jsonl", events=True)}
