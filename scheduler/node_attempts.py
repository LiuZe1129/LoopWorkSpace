"""持久化节点分派、单 Task 委托和幂等回执。"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from harness.persistence.atomic import _atomic_write_json, _exclusive_lock
from .path_security import resolve_within, safe_child
from .runs import GraphRunStore, read_json, relative_to_root, utc_now
from .node_contracts import NodeResult, thaw
from .events import EventLogger


def content_hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class NodeAttemptStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.runs = GraphRunStore(self.root)

    def directory(self, run_id, attempt_id):
        return safe_child(self.runs.run_dir(run_id) / "node-attempts", attempt_id, "node_attempt_id")

    def load(self, run_id, attempt_id):
        return read_json(self.directory(run_id, attempt_id) / "dispatch.json")

    def begin(self, context, registration, role=None):
        directory = self.directory(context.run_id, context.attempt_id)
        path = directory / "dispatch.json"
        payload = {
            "attempt_id": context.attempt_id, "run_id": context.run_id, "generation": context.generation,
            "node_id": context.node_id, "attempt_number": context.attempt_number,
            "retry_count_before": context.run_snapshot.get("retry_count", {}).get(context.node_id, 0),
            "graph_revision": context.graph_revision, "handler": context.handler.to_dict(),
            "binding_snapshot_ref": context.binding_snapshot_ref,
            "input_refs": list(context.input_refs), "node": thaw(context.node),
            "status": "dispatched", "max_tasks": registration.max_tasks,
            "role": None if role is None else role.to_dict(),
            "task_id": None, "execution_id": None, "harness_attempt_id": None,
            "result_ref": None, "created_at": utc_now(),
        }
        with _exclusive_lock(path):
            if path.exists():
                previous = read_json(path)
                for key in ("generation", "graph_revision", "handler", "node_id", "attempt_number"):
                    if previous[key] != payload[key]:
                        raise ValueError("dispatch identity conflict")
                return previous
            inputs = []
            for index, ref in enumerate(context.input_refs):
                source = resolve_within(self.root, ref)
                if not source.is_file():
                    raise ValueError(f"node input is not a readable file: {ref}")
                target = directory / "inputs" / f"{index}{source.suffix}"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                inputs.append({"source": ref, "path": relative_to_root(self.root, target),
                               "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
            payload["input_snapshots"] = inputs
            _atomic_write_json(directory / "context.json", {
                "node": thaw(context.node), "run_snapshot": thaw(context.run_snapshot),
                "execution_config": thaw(context.execution_config),
                "graph": thaw(context.graph), "input_refs": list(context.input_refs),
            })
            _atomic_write_json(path, payload)
        return payload

    def update(self, run_id, attempt_id, mutate):
        path = self.directory(run_id, attempt_id) / "dispatch.json"
        with _exclusive_lock(path):
            value = read_json(path)
            mutate(value)
            _atomic_write_json(path, value)
        return value

    def claim_task(self, run_id, attempt_id, task):
        def change(value):
            if value["status"] != "dispatched" or value["max_tasks"] != 1 or value["task_id"] is not None:
                raise ValueError("node attempt cannot submit another Harness Task")
            value["task_id"] = task.task_id
            value["task_contract"] = task.to_dict()
        return self.update(run_id, attempt_id, change)

    def link_execution(self, run_id, attempt_id, execution, harness_attempt):
        def change(value):
            if value["task_id"] != execution.task_id or value["execution_id"] is not None:
                raise ValueError("Harness execution association conflict")
            value["execution_id"] = execution.execution_id
            value["harness_attempt_id"] = harness_attempt.attempt_id
            value["harness_result_ref"] = f".loop/harness/executions/{execution.execution_id}/result.json"
        value = self.update(run_id, attempt_id, change)
        EventLogger(self.root).append_run(run_id, "harness_execution_linked", {
            "run_id": run_id, "node_id": value["node_id"], "node_attempt_id": attempt_id,
            "task_id": value["task_id"], "execution_id": value["execution_id"],
            "harness_attempt_id": value["harness_attempt_id"],
        })
        return value

    def receive(self, run_id, attempt_id, result):
        result.validate()
        directory = self.directory(run_id, attempt_id)
        path = directory / "dispatch.json"
        digest = content_hash(result.to_dict())
        with _exclusive_lock(path):
            value = read_json(path)
            if value.get("result_hash"):
                if value["result_hash"] != digest:
                    raise ValueError("conflicting result for node attempt")
                return False
            if value["status"] != "dispatched":
                raise ValueError("node attempt is not accepting results")
            state = self.runs.read_state(run_id)
            if state.generation != value["generation"] or state.attempts.get(value["node_id"]) != value["attempt_number"]:
                raise ValueError("stale node attempt result")
            snapshots = []
            for index, artifact in enumerate(result.artifacts):
                source = resolve_within(self.root, artifact["path"])
                if not source.is_file():
                    raise ValueError("result artifact does not exist")
                target = directory / "artifacts" / f"{index}{source.suffix}"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                snapshots.append({
                    "type": artifact["type"], "source": artifact["path"], "output": artifact.get("output"),
                    "path": relative_to_root(self.root, target),
                    "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                })
            receipt = {"result": result.to_dict(), "artifacts": snapshots, "received_at": utc_now()}
            _atomic_write_json(directory / "result.json", receipt)
            value.update(status="result_ready", result_hash=digest,
                         result_ref=relative_to_root(self.root, directory / "result.json"))
            _atomic_write_json(path, value)
        return True

    def result(self, run_id, attempt_id, *, verify_sources=False):
        record = self.load(run_id, attempt_id)
        receipt = read_json(self.directory(run_id, attempt_id) / "result.json")
        if content_hash(receipt["result"]) != record["result_hash"]:
            raise ValueError("node receipt integrity check failed")
        for artifact in receipt["artifacts"]:
            path = resolve_within(self.root, artifact["path"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != artifact["sha256"]:
                raise ValueError("node artifact snapshot integrity check failed")
            if verify_sources:
                source = resolve_within(self.root, artifact["source"])
                if hashlib.sha256(source.read_bytes()).hexdigest() != artifact["sha256"]:
                    raise ValueError("node artifact changed before result commit")
        return NodeResult.from_dict(receipt["result"])

    def mark(self, run_id, attempt_id, status):
        transitions = {
            "dispatched": {"reconciliation_required"},
            "result_ready": {"committing", "reconciliation_required"},
            "committing": {"committed", "reconciliation_required"},
            "committed": set(), "reconciliation_required": set(),
        }
        def change(value):
            current = value["status"]
            if status != current and status not in transitions[current]:
                raise ValueError(f"illegal dispatch transition: {current} -> {status}")
            value["status"] = status
        return self.update(run_id, attempt_id, change)

    def latest(self, state, node_id):
        base = self.runs.run_dir(state.run_id) / "node-attempts"
        if not base.exists():
            return None
        candidates = []
        for path in base.glob("*/dispatch.json"):
            value = read_json(path)
            if (value["node_id"] == node_id and node_id in state.completed_nodes
                    and value["attempt_number"] == state.attempts.get(node_id)
                    and value["generation"] < state.generation and value["status"] == "committed"):
                candidates.append(value)
            if (value["generation"], value["node_id"], value["attempt_number"]) == (
                    state.generation, node_id, state.attempts.get(node_id)):
                return value
        return max(candidates, key=lambda v: v["generation"]) if candidates else None
        return None
