from __future__ import annotations

import json
import threading
from contextlib import contextmanager

_DISPATCH_OWNERS = threading.local()
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .events import EventLogger
from .path_security import resolve_within, safe_child
from .specs import SpecRef, SpecSnapshot, load_spec_snapshot
from .state import ValidationIssue, ValidationResult


RUN_STATUSES = {
    "CANCELLED",
    "AWAITING_INPUT",
    "CREATED",
    "BOUND",
    "PLANNING",
    "RUNNING",
    "AWAITING_HUMAN",
    "AWAITING_SPEC_CHANGE",
    "SUPERSEDED",
    "DONE",
    "FAILED",
    "ESCALATED",
}

# Mode A (GraphFlow) 合法状态转换表。
# 与 state.py:LEGAL_TRANSITIONS (Mode B 遗留 TaskCard 状态机) 完全独立。
# 本表描述 RunState 的实际转换路径，由 executor 状态机 + CLI 恢复命令驱动：
#   BOUND         → PLANNING (plan), RUNNING (direct execute)
#   PLANNING      → RUNNING, FAILED
#   RUNNING       → AWAITING_HUMAN (l3_review), AWAITING_SPEC_CHANGE (spec_change),
#                   DONE, FAILED, ESCALATED
#   AWAITING_HUMAN       → RUNNING (resume_human_review APPROVE), ESCALATED (REJECT)
#   AWAITING_SPEC_CHANGE → BOUND (resume_spec_change, rebind + reset)
#   DONE/FAILED/ESCALATED/SUPERSEDED → terminal
RUN_LEGAL_TRANSITIONS: dict[str, set[str]] = {
    "CREATED": {"BOUND"},
    "BOUND": {"PLANNING", "RUNNING", "CANCELLED", "SUPERSEDED", "ESCALATED"},
    "PLANNING": {"RUNNING", "FAILED", "CANCELLED", "SUPERSEDED", "ESCALATED"},
    "RUNNING": {"AWAITING_HUMAN", "AWAITING_SPEC_CHANGE", "AWAITING_INPUT", "DONE", "FAILED", "ESCALATED", "CANCELLED", "SUPERSEDED"},
    "AWAITING_INPUT": {"RUNNING", "ESCALATED", "CANCELLED", "SUPERSEDED"},
    "CANCELLED": set(),
    "AWAITING_HUMAN": {"RUNNING", "ESCALATED"},
    "AWAITING_SPEC_CHANGE": {"BOUND"},
    "SUPERSEDED": set(),
    "DONE": set(),
    "FAILED": set(),
    "ESCALATED": set(),
}


def is_legal_run_transition(from_status: str, to_status: str) -> bool:
    """Check if a RunState status transition is legal per RUN_LEGAL_TRANSITIONS."""
    return to_status in RUN_LEGAL_TRANSITIONS.get(from_status, set())


@dataclass(frozen=True)
class SpecBinding:
    run_id: str
    bound_at: str
    bound_spec: SpecRef

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "bound_at": self.bound_at,
            "bound_spec": self.bound_spec.to_dict(),
        }


@dataclass
class RunState:
    run_id: str
    status: str
    bound_spec: SpecRef | None
    current_nodes: list[str] = field(default_factory=list)
    completed_nodes: list[str] = field(default_factory=list)
    failed_nodes: list[str] = field(default_factory=list)
    blocked_nodes: list[str] = field(default_factory=list)
    retry_count: dict[str, int] = field(default_factory=dict)
    artifact_refs: list[dict[str, str]] = field(default_factory=list)
    last_error: str | None = None

    active_node: str | None = None
    attempts: dict[str, int] = field(default_factory=dict)
    generation: int = 1
    node_states: dict[str, str] = field(default_factory=dict)
    state_version: int = 0
    runtime: dict = field(default_factory=dict)

    def refresh_nodes(self, graph: dict[str, Any]) -> None:
        """Project the persisted run facts onto the nodes of any DAG."""
        parents = {node["id"]: set() for node in graph["nodes"]}
        for edge in graph["edges"]:
            parents[edge["target"]].add(edge["source"])
        completed = set(self.completed_nodes)
        statuses = {}
        for node, dependencies in parents.items():
            if node in completed:
                status = "SUCCEEDED"
            elif node in self.failed_nodes:
                status = "FAILED"
            elif self.status in {"FAILED", "ESCALATED", "SUPERSEDED", "CANCELLED"}:
                status = "CANCELLED"
            elif node in self.blocked_nodes and self.status.startswith("AWAITING_"):
                status = "WAITING_INPUT"
            elif node in self.runtime.get("retry_due", {}):
                status = "RETRY_WAIT"
            elif self.active_node == node:
                status = "RUNNING"
            elif dependencies <= completed:
                status = "READY"
            else:
                status = "PENDING"
            statuses[node] = status
        self.node_states = statuses

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "active_node": self.active_node,
            "attempts": self.attempts,
            "generation": self.generation,
            "node_states": self.node_states,
            "state_version": self.state_version,
            "runtime": self.runtime,
            "status": self.status,
            "bound_spec": None if self.bound_spec is None else self.bound_spec.to_dict(),
            "current_nodes": self.current_nodes,
            "completed_nodes": self.completed_nodes,
            "failed_nodes": self.failed_nodes,
            "blocked_nodes": self.blocked_nodes,
            "retry_count": self.retry_count,
            "artifact_refs": self.artifact_refs,
            "last_error": self.last_error,
        }


class GraphRunStore:
    """持久化 GraphFlow 外层 Run，并保存未来 Harness TaskExecution 的关联入口。

    当前阶段仍使用文件存储；所有 run_id 在进入运行目录前必须经过路径边界校验，
    防止编排层标识突破 Harness/GraphFlow 的授权工作区。
    """

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.runs_dir = resolve_within(self.root, ".loop", "runs")

    def run_dir(self, run_id: str) -> Path:
        """返回受控 Run 目录，位于 GraphRun 标识转换为持久化路径的执行环节。"""
        return safe_child(self.runs_dir, run_id, "run_id")

    @contextmanager
    def dispatch_lock(self, run_id: str):
        from harness.persistence.atomic import _exclusive_lock
        key = str(self.run_dir(run_id) / "dispatch")
        held = getattr(_DISPATCH_OWNERS, "held", set())
        if key in held:
            yield
            return
        with _exclusive_lock(Path(key)):
            _DISPATCH_OWNERS.held = held | {key}
            try:
                yield
            finally:
                _DISPATCH_OWNERS.held = held

    def create(self, snapshot_path: Path, run_id: str | None = None) -> RunState:
        snapshot = load_spec_snapshot(snapshot_path)
        if snapshot.issues:
            raise ValueError(format_issues("Cannot bind invalid SpecSnapshot", snapshot.issues))

        selected_run_id = run_id or new_run_id(snapshot)
        run_dir = self.run_dir(selected_run_id)
        if run_dir.exists():
            raise FileExistsError(f"GraphRun already exists: {run_dir}")

        run_dir.mkdir(parents=True)
        (run_dir / "artifacts").mkdir()
        (run_dir / "state-snapshots").mkdir()

        spec_ref = snapshot.spec_ref(self.root)
        now = utc_now()
        binding = SpecBinding(run_id=selected_run_id, bound_at=now, bound_spec=spec_ref)
        state = RunState(run_id=selected_run_id, status="BOUND", bound_spec=spec_ref, current_nodes=["spec_binding_node"])

        write_json(run_dir / "spec-binding.json", binding.to_dict())
        write_json(run_dir / "run-state.json", state.to_dict())
        write_json(run_dir / "state-snapshots" / "000-created.json", state.to_dict())

        events = EventLogger(self.root)
        events.append_run(selected_run_id, "run_created", {"run_id": selected_run_id})
        events.append_run(
            selected_run_id,
            "spec_bound",
            {
                "run_id": selected_run_id,
                "spec_id": spec_ref.spec_id,
                "spec_version": spec_ref.version,
                "content_hash": spec_ref.content_hash,
                "snapshot_uri": spec_ref.snapshot_uri,
            },
        )
        return state

    def rebind_spec(self, run_id: str, new_snapshot_path: Path) -> RunState:
        """Rebind an existing GraphRun to a newer SpecSnapshot version.

        Used when resuming from ``AWAITING_SPEC_CHANGE``: the spec owner has
        published a new version (via SCR → revision draft → approve → publish),
        and the *same* run is rebound to it rather than creating a new run.
        Validates that the new snapshot is the same spec_id with a strictly
        higher version.
        """
        snapshot = load_spec_snapshot(new_snapshot_path)
        if snapshot.issues:
            raise ValueError(format_issues("Cannot rebind to invalid SpecSnapshot", snapshot.issues))

        state = self.read_state(run_id)
        old_spec_ref = state.bound_spec
        new_spec_ref = snapshot.spec_ref(self.root)

        if new_spec_ref.spec_id != old_spec_ref.spec_id:
            raise ValueError(
                f"Cannot rebind: spec_id mismatch "
                f"({old_spec_ref.spec_id} -> {new_spec_ref.spec_id})"
            )
        if new_spec_ref.version <= old_spec_ref.version:
            raise ValueError(
                f"Cannot rebind: new version {new_spec_ref.version} "
                f"must be > current version {old_spec_ref.version}"
            )

        binding_path = self.run_dir(run_id) / "spec-binding.json"
        binding = read_json(binding_path)
        binding["bound_spec"] = new_spec_ref.to_dict()
        binding["rebound_at"] = utc_now()
        write_json(binding_path, binding)

        state.bound_spec = new_spec_ref
        self.write_state(state)

        events = EventLogger(self.root)
        events.append_run(
            run_id,
            "spec_rebound",
            {
                "run_id": run_id,
                "old_spec_id": old_spec_ref.spec_id,
                "old_version": old_spec_ref.version,
                "old_content_hash": old_spec_ref.content_hash,
                "new_spec_id": new_spec_ref.spec_id,
                "new_version": new_spec_ref.version,
                "new_content_hash": new_spec_ref.content_hash,
                "new_snapshot_uri": new_spec_ref.snapshot_uri,
            },
        )
        return state

    def read_state(self, run_id: str) -> RunState:
        payload = read_json(self.run_dir(run_id) / "run-state.json")
        spec = payload["bound_spec"]
        return RunState(
            run_id=payload["run_id"],
            status=payload["status"],
            bound_spec=None if spec is None else SpecRef(
                spec_id=spec["spec_id"],
                version=int(spec["version"]),
                content_hash=spec["content_hash"],
                snapshot_uri=spec["snapshot_uri"],
            ),
            current_nodes=list(payload.get("current_nodes", []) or []),
            completed_nodes=list(payload.get("completed_nodes", []) or []),
            failed_nodes=list(payload.get("failed_nodes", []) or []),
            blocked_nodes=list(payload.get("blocked_nodes", []) or []),
            retry_count=dict(payload.get("retry_count", {}) or {}),
            artifact_refs=list(payload.get("artifact_refs", []) or []),
            last_error=payload.get("last_error"),
            active_node=payload.get("active_node"),
            attempts=dict(payload.get("attempts", {})),
            generation=int(payload.get("generation", 1)),
            node_states=dict(payload.get("node_states", {})),
            state_version=int(payload.get("state_version", 0)),
            runtime=dict(payload.get("runtime", {})),
        )

    def write_state(self, state: RunState, snapshot_name: str | None = None) -> None:
        run_dir = self.run_dir(state.run_id)
        graph_path = run_dir / "execution-graph.json"
        from .workflow import RevisionStore
        active = RevisionStore(self.root, state.run_id).current()
        if active:
            state.refresh_nodes(active["graph"])
        elif graph_path.is_file():
            state.refresh_nodes(read_json(graph_path))
        from harness.persistence.atomic import _atomic_write_json
        _atomic_write_json(run_dir / "run-state.json", state.to_dict())
        if snapshot_name is not None:
            write_json(run_dir / "state-snapshots" / snapshot_name, state.to_dict())

    def append_artifact_ref(self, state: RunState, artifact_type: str, path: Path, description: str) -> None:
        state.artifact_refs.append(
            {
                "type": artifact_type,
                "path": relative_to_root(self.root, path),
                "description": description,
            }
        )

    def validate(self, run_id: str) -> ValidationResult:
        result = ValidationResult(ok=True)
        run_dir = self.run_dir(run_id)
        for name in ["spec-binding.json", "run-state.json", "events.jsonl"]:
            path = run_dir / name
            if not path.is_file():
                result.add("graph_run.missing_file", "critical", f"missing GraphRun file: {name}", str(path))

        binding_path = run_dir / "spec-binding.json"
        state_path = run_dir / "run-state.json"
        if not binding_path.is_file() or not state_path.is_file():
            return result

        binding = read_json(binding_path)
        state = read_json(state_path)
        if binding.get("run_id") != state.get("run_id"):
            result.add("graph_run.run_id_mismatch", "critical", "spec-binding.json and run-state.json run_id differ", str(run_dir))

        status = state.get("status")
        if status not in RUN_STATUSES:
            result.add("graph_run.invalid_status", "error", f"unknown GraphRun status: {status}", str(state_path))

        bound_from_binding = binding.get("bound_spec", {})
        bound_from_state = state.get("bound_spec", {})
        if bound_from_binding != bound_from_state:
            result.add("graph_run.spec_binding_mismatch", "critical", "RunState must match spec-binding.json", str(run_dir))

        snapshot_uri = bound_from_binding.get("snapshot_uri")
        if snapshot_uri:
            snapshot_path = (self.root / snapshot_uri).resolve()
            if not snapshot_path.is_file():
                result.add("graph_run.snapshot_missing", "critical", "bound SpecSnapshot does not exist", str(snapshot_path))
            else:
                snapshot = load_spec_snapshot(snapshot_path)
                result.issues.extend(snapshot.issues)
                if snapshot.issues:
                    result.ok = False
                if bound_from_binding.get("content_hash") != snapshot.content_hash:
                    result.add("graph_run.bound_hash_mismatch", "critical", "bound content_hash differs from snapshot", str(binding_path))

        return result


def new_run_id(snapshot: SpecSnapshot) -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"run-{snapshot.spec_id}-v{snapshot.version}-{timestamp}"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def relative_to_root(root: Path, path: Path) -> str:
    """生成仓库内引用，位于 Artifact/Evidence 写入 GraphFlow 状态之前的安全检查点。"""
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    try:
        return resolved_path.relative_to(resolved_root).as_posix()
    except ValueError as exc:
        raise ValueError(f"path is outside repository root: {resolved_path}") from exc


def format_issues(prefix: str, issues: list[ValidationIssue]) -> str:
    details = "; ".join(f"{issue.code}: {issue.message}" for issue in issues)
    return f"{prefix}: {details}"
