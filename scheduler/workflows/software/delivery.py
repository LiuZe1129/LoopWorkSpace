"""Production handlers for the software-delivery graph."""
from __future__ import annotations

import hashlib
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile

from ...node_contracts import NodeResult as NodeExecutionResult
from ...path_security import resolve_within, safe_child
from ...plans import load_execution_plan
from ...runs import GraphRunStore, read_json, relative_to_root, write_json
from ...specs import load_spec_snapshot


def verified_workspace(root, gate):
    """确认源码基线，只允许项目显式声明的生成路径发生变化。"""
    execution = safe_child(root / ".loop" / "harness" / "executions", gate["execution_id"], "execution_id")
    baseline = execution / "workspace-snapshot"
    verified = execution / "verified-workspace"
    before = read_json(baseline / "manifest.json")
    if not gate.get("verified_snapshot"):
        if gate.get("workspace_changed") or before.get("snapshot_id") != gate.get("workspace_snapshot"):
            raise ValueError("Legacy acceptance workspace does not match its snapshot")
        return baseline, before
    after = read_json(verified / "manifest.json")
    if (before.get("snapshot_id") != gate.get("workspace_snapshot") or
        after.get("base_snapshot") != gate.get("workspace_snapshot") or
        after.get("snapshot_id") != gate.get("verified_snapshot")):
        raise ValueError("Verified workspace does not match acceptance evidence")
    entries = after.get("files", [])
    if not isinstance(entries, list) or any(not isinstance(f, dict) or not all(k in f for k in ("path", "sha256", "size_bytes")) for f in entries):
        raise ValueError("Invalid verified workspace manifest")
    encoded = "\n".join(f"{f['path']}\0{f['sha256']}\0{f['size_bytes']}" for f in entries)
    if after["snapshot_id"] != "snapshot-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]:
        raise ValueError("Verified workspace manifest integrity failure")
    config = baseline / "source" / "config" / "generated-files.json"
    declared = read_json(config).get("paths", []) if config.is_file() else []
    if not isinstance(declared, list):
        raise ValueError("Generated paths must be a list")
    allowed = []
    for item in declared:
        if not isinstance(item, str) or not item or "\\" in item:
            raise ValueError("Invalid generated path")
        parts = item.split("/")
        if any(p in ("", ".", "..") for p in parts) or parts[0] in {"src", "specs", "config", ".loop", ".git"} or item.endswith((".pro", ".pri", ".py", ".h", ".hpp", ".c", ".cc", ".cpp")):
            raise ValueError("Generated paths cannot include source or configuration")
        allowed.append(item)
    def files(manifest):
        return {f["path"]: f["sha256"] for f in manifest.get("files", [])}
    old, new = files(before), files(after)
    changed = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
    if any(p in old and p.endswith((".pro", ".pri", ".py", ".h", ".hpp", ".c", ".cc", ".cpp")) for p in changed):
        raise ValueError("Existing source file changed during final acceptance")
    if any(not any(p == entry or p.startswith(entry + "/") for entry in allowed) for p in changed):
        raise ValueError("Source or undeclared file changed during final acceptance")
    return verified, after


def build_directory(root, snapshot):
    name = snapshot.payload.get("product_shape", {}).get("build_output", "dist")
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("build_output must name a project-relative build directory")
    parts = Path(name).parts
    if not parts or any(p.startswith(".") or p.lower() == "node_modules" for p in parts):
        raise ValueError("build_output must be a dedicated build directory")
    path = resolve_within(root, name)
    if path != root / name:
        raise ValueError("Redirected build directory")
    return path


def sha256_stream(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def package_build(directory, destination, expected):
    if not directory.is_dir() or directory.resolve() != directory.absolute():
        raise ValueError(f"Missing or redirected build directory: {directory}")
    with ZipFile(destination, "w", compression=ZIP_DEFLATED) as archive:
        for item in sorted(directory.rglob("*")):
            if item.is_symlink() or item.resolve() != item.absolute():
                raise ValueError(f"Redirected build entry: {item.name}")
            if item.is_file():
                archive.write(item, item.relative_to(directory).as_posix())
        if not archive.namelist() or set(archive.namelist()) != set(expected):
            raise ValueError("Missing build files or build differs from the verified snapshot")
    with ZipFile(destination) as archive:
        for name in archive.namelist():
            with archive.open(name) as stream:
                if sha256_stream(stream) != expected[name]:
                    raise ValueError(f"Build file differs from verified snapshot: {name}")


class DeliveryHandlers:
    def __init__(self, root, harness_handler):
        self.root = root
        self.store = GraphRunStore(root)
        self.harness = harness_handler

    def bindings(self):
        return {
            "spec_binding_node": self.binding,
            "planning_node": self.plan,
            "architecture_impact_node": self.impact,
            "implementation_drg_node": self.implementation_entry,
            "final_gate_node": self.final_gate,
            "delivery_review_node": self.review,
            "deploy_node": self.delivery,
        }

    def artifact(self, state, node, kind="node-result", **payload):
        path = self.store.run_dir(state.run_id) / "artifacts" / (node["id"] + ".json")
        write_json(path, {
            "status": "success", "node_id": node["id"], "run_id": state.run_id,
            "spec_hash": state.bound_spec.content_hash, **payload,
        })
        return NodeExecutionResult("success", node["label"], [{
            "type": kind, "path": relative_to_root(self.root, path), "description": node["label"],
        }])

    def snapshot(self, state):
        snapshot = load_spec_snapshot(self.root / state.bound_spec.snapshot_uri)
        if snapshot.issues or snapshot.spec_ref(self.root) != state.bound_spec:
            raise ValueError("Bound snapshot failed integrity check")
        return snapshot

    def binding(self, run_id, graph, state, node):
        self.snapshot(state)
        binding = read_json(self.store.run_dir(run_id) / "spec-binding.json")
        if binding["bound_spec"] != state.bound_spec.to_dict() or binding["run_id"] != run_id:
            raise ValueError("Run binding does not match snapshot")
        return self.artifact(state, node, bound_spec=binding["bound_spec"])

    def plan(self, run_id, graph, state, node):
        plan = load_execution_plan(self.store.run_dir(run_id) / "execution-plan.json", self.snapshot(state))
        if plan.issues or (plan.payload["run_id"], plan.payload["spec_id"], plan.payload["spec_version"]) != (
            run_id, state.bound_spec.spec_id, state.bound_spec.version
        ):
            raise ValueError("Execution plan failed binding or coverage checks")
        snapshot = self.snapshot(state)
        missing = [str(r.get("id")) for r in snapshot.payload["acceptance_criteria"]
                   if not r.get("check") or not r.get("expect")]
        if missing:
            return NodeExecutionResult("spec_change", "Missing executable acceptance for " + ", ".join(missing))
        return self.artifact(state, node, work_packages=[wp["id"] for wp in plan.work_packages])

    def impact(self, run_id, graph, state, node):
        plan = load_execution_plan(self.store.run_dir(run_id) / "execution-plan.json")
        architecture = {
            "template": plan.template_id,
            "work_packages": [{"id": wp["id"], "requirements": wp["requirements"],
                               "agent": wp["agent"]} for wp in plan.work_packages],
            "dependencies": plan.payload["depends_on"],
        }
        return self.artifact(state, node, architecture=architecture)

    def implementation_entry(self, run_id, graph, state, node):
        packages = [n["id"] for n in graph["nodes"] if n["type"] == "implementation"]
        if not packages or graph["spec_version"] != state.bound_spec.version:
            raise ValueError("Missing work packages or stale implementation graph")
        return self.artifact(state, node, implementations=packages, graph_hash=graph["content_hash"])

    def final_gate(self, run_id, graph, state, node):
        snapshot = self.snapshot(state)
        rules = snapshot.payload["acceptance_criteria"]
        if not rules or any(not isinstance(r, dict) or not all(r.get(k) for k in ("id", "check", "expect")) for r in rules):
            return NodeExecutionResult("spec_change", "Every delivery criterion needs an executable check and expectation")
        result = self.harness(run_id, graph, state, node)
        if result.status != "success":
            return result
        gate = read_json(self.root / result.artifacts[0]["path"])
        checks = gate.get("checks", [])
        passed = {c["check_id"] for c in checks if c.get("type") == "command" and c.get("passed") is True}
        if (gate.get("spec_hash") != state.bound_spec.content_hash
                or gate.get("validation_status") != "passed" or passed != {r["id"] for r in rules}):
            return NodeExecutionResult("failed", "Final evidence does not cover the bound snapshot")
        try:
            verified_workspace(self.root, gate)
        except (ValueError, OSError, KeyError) as exc:
            return NodeExecutionResult("failed", str(exc))
        return result

    def review(self, run_id, graph, state, node):
        report = read_json(self.store.run_dir(run_id) / "conformance-report.json")
        if report["overall"] == "GAP_FOUND":
            return NodeExecutionResult("l3_review", "Conformance report requires a decision on the documented gaps")
        if report["overall"] != "PASS":
            return NodeExecutionResult("failed", "Conformance review did not pass")
        return self.artifact(state, node, "review-result", verdict="APPROVE", basis="conformance")

    def delivery(self, run_id, graph, state, node):
        gate = read_json(self.store.run_dir(run_id) / "artifacts" / "final_gate_node.json")
        executions = self.root / ".loop" / "harness" / "executions"
        baseline, manifest = verified_workspace(self.root, gate)
        if gate["spec_hash"] != state.bound_spec.content_hash:
            raise ValueError("Build snapshot does not match final acceptance evidence")
        directory = build_directory(baseline / "source", self.snapshot(state))
        artifacts = self.store.run_dir(run_id) / "artifacts"
        with NamedTemporaryFile(dir=artifacts, suffix=".zip", delete=False) as handle:
            staging = Path(handle.name)
        archive = artifacts / "delivery.zip"
        try:
            prefix = directory.relative_to(baseline / "source").as_posix() + "/"
            expected = {f["path"][len(prefix):]: f["sha256"] for f in manifest["files"]
                        if f["path"].startswith(prefix)}
            package_build(directory, staging, expected)
            with staging.open("rb") as stream:
                digest = sha256_stream(stream)
            staging.replace(archive)
        finally:
            staging.unlink(missing_ok=True)
        path = relative_to_root(self.root, archive)
        result = self.artifact(state, node, "deploy-result", archive=path, sha256=digest)
        return NodeExecutionResult("success", result.summary, [
            *result.artifacts, {"type": "deploy-result", "path": path, "description": "Validated local build archive"},
        ])
