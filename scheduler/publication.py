"""可恢复发布协议：准备记录先落盘，运行安装完成后才返回 ACCEPTED。"""
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from harness.persistence.atomic import _atomic_write_json, _exclusive_lock
from .workflow import compile_workflow, RunBindingSnapshot, RevisionStore
from .node_attempts import content_hash
from .runs import GraphRunStore, RunState, read_json, utc_now

@dataclass
class PublicationSpec:
    registry: object
    reference: object
    inputs: dict
    assembly: object
    roles: dict
    artifact_types: dict = field(default_factory=dict)
    plan: dict | None = None
    bound_spec: object = None

class PublicationService:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.directory = self.root / ".loop/publications"

    def publish(self, spec):
        from .executor import DRGExecutor
        from .tool_contracts import validate_tool_contracts
        from .lifecycle import policy_validate
        graph, snapshot = compile_workflow(spec.registry, spec.reference, spec.inputs, spec.assembly)
        if not snapshot.payload["definition"].get("completion_ref"):
            raise ValueError("publication requires a versioned acceptance/delivery contract")
        identity = {"workflow": snapshot.payload["workflow"], "input": spec.inputs,
                    "assembly": spec.assembly.to_dict(),
                    "roles": {k: v.to_dict() for k, v in spec.roles.items()},
                    "artifact_types": {k: sorted(v) for k, v in spec.artifact_types.items()},
                    "bound_spec": None if spec.bound_spec is None else spec.bound_spec.to_dict()}
        publication_id = "p-" + content_hash(identity)
        run_id = "pub-" + publication_id[2:34]
        # Package plans are prepared with a stable placeholder; runtime identity is assigned here.
        if spec.plan is not None:
            plan = deepcopy(spec.plan)
            plan["run_id"] = run_id
            graph["run_id"] = run_id
            snapshot.payload["input"]["plan"] = plan
            snapshot.payload["input_hash"] = content_hash(snapshot.payload["input"])
        else:
            plan = None
        executor = DRGExecutor(self.root, handler_registry=spec.registry.handlers,
                               role_contracts=spec.roles, artifact_types=spec.artifact_types)
        issues = [*executor.preflight(graph), *validate_tool_contracts(
            graph, run_id, contracts=spec.roles, artifact_types=spec.artifact_types).issues]
        if issues:
            raise ValueError("; ".join(i.message for i in issues))
        policy_validate(snapshot.payload["configs"].get("runtime", {}), graph)
        snapshot.payload.update(runtime_engine="lifecycle.v1",
                                roles=identity["roles"], artifact_types=identity["artifact_types"])
        graph.pop("content_hash", None)
        state = RunState(run_id, "BOUND", spec.bound_spec)
        state.runtime["publication_id"] = publication_id
        record = {"publication_id": publication_id, "run_id": run_id, "identity": identity,
                  "status": "PREPARED", "created_at": utc_now(),
                  "candidate": {"graph": graph, "binding": snapshot.payload, "plan": plan, "state": state.to_dict()}}
        record["candidate_hash"] = content_hash(record["candidate"])
        path = self.directory / (publication_id + ".json")
        with _exclusive_lock(path):
            if path.is_file():
                record = read_json(path)
                if record["identity"] != identity:
                    raise ValueError("publication identity conflict")
            else:
                _atomic_write_json(path, record)
            self._install(record)
            if record["status"] != "ACCEPTED":
                record["status"] = "ACCEPTED"
                _atomic_write_json(path, record)
        return {"publication_id": publication_id, "run_id": run_id, "status": "ACCEPTED"}

    def _install(self, record):
        candidate = record["candidate"]
        if content_hash(candidate) != record["candidate_hash"]:
            raise ValueError("publication candidate integrity failure")
        run_id = record["run_id"]
        store = GraphRunStore(self.root)
        with store.dispatch_lock(run_id):
            directory = store.run_dir(run_id)
            marker = directory / "publication.json"
            if marker.is_file():
                if read_json(marker)["publication_id"] != record["publication_id"]:
                    raise ValueError("run publication ownership conflict")
            else:
                existing = {p.name for p in directory.iterdir()} if directory.exists() else set()
                if existing - {".dispatch.lock"}:
                    raise ValueError("refusing to overwrite an unowned run")
                _atomic_write_json(marker, {"publication_id": record["publication_id"],
                                            "candidate_hash": record["candidate_hash"]})
            revisions = RevisionStore(self.root, run_id)
            active = revisions.current()
            if active is None:
                state_path = directory / "run-state.json"
                existing_state = read_json(state_path) if state_path.is_file() else {}
                if (record["status"] == "ACCEPTED" or existing_state.get("attempts")
                        or existing_state.get("active_node") or existing_state.get("state_version", 0)
                        or existing_state.get("status", "BOUND") != "BOUND"):
                    raise ValueError("missing active revision for an installed run; reconciliation required")
                for name in ("artifacts", "context-packs", "state-snapshots"):
                    (directory / name).mkdir(parents=True, exist_ok=True)
                _atomic_write_json(directory / "run-state.json", candidate["state"])
                if candidate["state"]["bound_spec"]:
                    _atomic_write_json(directory / "spec-binding.json", {
                        "run_id": run_id, "bound_at": record["created_at"],
                        "bound_spec": candidate["state"]["bound_spec"]})
                revisions.commit(candidate["graph"], RunBindingSnapshot(candidate["binding"]), plan=candidate["plan"])
            else:
                # Dynamic graph refinement is permitted after the initial installation.
                state = store.read_state(run_id)
                if state.runtime.get("publication_id") != record["publication_id"]:
                    raise ValueError("active run does not belong to the publication")
            revisions.materialize()
            from .lifecycle import RuntimeStore
            runtime_store = RuntimeStore(self.root, run_id)
            state = runtime_store.recover()
            if not state.runtime.get("publication_accepted"):
                state.runtime["publication_accepted"] = True
                runtime_store.commit(state, "publication_accepted", {"publication_id": record["publication_id"]})

    def recover(self):
        errors = {}
        for path in sorted(self.directory.glob("p-*.json")):
            try:
                with _exclusive_lock(path):
                    record = read_json(path)
                    if record["status"] == "ACCEPTED":
                        revisions = RevisionStore(self.root, record["run_id"])
                        if revisions.current() is None:
                            raise ValueError("accepted publication has no active run revision")
                        continue
                    self._install(record)
                    record["status"] = "ACCEPTED"
                    _atomic_write_json(path, record)
            except Exception as exc:
                errors[path.stem] = {"error": type(exc).__name__, "message": str(exc)}
        return errors
