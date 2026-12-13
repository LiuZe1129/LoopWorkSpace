"""通用运行推进：持久化状态提交、重试、等待、返工及回执恢复。"""
from copy import deepcopy
from datetime import datetime, timezone
import time

from harness.persistence.atomic import _atomic_write_json
from .runs import GraphRunStore, RUN_LEGAL_TRANSITIONS, read_json, relative_to_root
from .node_attempts import content_hash
from .node_contracts import NodeResult
from .retry import downstream_nodes
from .events import EventLogger

TERMINAL = {"DONE", "FAILED", "ESCALATED", "SUPERSEDED", "CANCELLED"}
TRANSITIONS = RUN_LEGAL_TRANSITIONS

def policy_validate(policy, graph):
    if not isinstance(policy, dict):
        raise ValueError("runtime policy must be an object")
    for key, default in (("max_retries", 3), ("retry_delay_seconds", 0), ("wait_timeout_seconds", 86400), ("run_timeout_seconds", 86400)):
        value = policy.get(key, default)
        if type(value) not in (int, float) or value < 0 or value != value or value == float("inf"):
            raise ValueError(f"invalid runtime policy {key}")
    if type(policy.get("max_retries", 3)) is not int:
        raise ValueError("max_retries must be an integer")
    ids = {n["id"] for n in graph["nodes"]}
    targets = {n["id"]: n["rework_target"] for n in graph["nodes"] if n.get("rework_target")}
    targets.update(policy.get("rework_targets", {}))
    for node, target in targets.items():
        if node not in ids or target not in ids or node not in downstream_nodes(graph, target):
            raise ValueError("rework target must be an upstream node")
    return policy

class RuntimeStore:
    """命令日志是状态与事件的共同提交依据；运行锁内按状态版本提交和重放。"""
    def __init__(self, root, run_id):
        self.store = GraphRunStore(root)
        self.root, self.run_id = root, run_id
        self.directory = self.store.run_dir(run_id) / "transitions"

    def recover(self):
        with self.store.dispatch_lock(self.run_id):
            return self._recover()

    def _recover(self):
        path = self.store.run_dir(self.run_id) / "run-state.json"
        state = read_json(path)
        for command in sorted(self.directory.glob("*.json")):
            value = read_json(command)
            if content_hash(value["state"]) != value["state_hash"]:
                raise ValueError("transition state integrity failure")
            if value["version"] > state.get("state_version", 0):
                if value["version"] != state.get("state_version", 0) + 1:
                    raise ValueError("transition version gap")
                _atomic_write_json(path, value["state"])
                state = value["state"]
            events = EventLogger(self.root)
            if not any(e.get("transition_id") == value["id"] for e in events.read_run(self.run_id)):
                events.append_run(self.run_id, value["event"], {
                    "run_id": self.run_id, "transition_id": value["id"], **value["details"]})
        return self.store.read_state(self.run_id)

    def commit(self, state, event, details=None):
        with self.store.dispatch_lock(self.run_id):
            return self._commit(state, event, details)

    def _commit(self, state, event, details=None):
        current = self.recover()
        if current.state_version != state.state_version:
            raise ValueError("stale runtime state version")
        if state.generation != current.generation and not (
            event == "run_reopened" and state.generation == current.generation + 1):
            raise ValueError("illegal runtime generation")
        if state.status != current.status and state.status not in TRANSITIONS.get(current.status, set()):
            if not (event == "run_reopened" and current.status in TERMINAL and current.status not in {"SUPERSEDED", "CANCELLED"} and state.status == "RUNNING"):
                raise ValueError(f"illegal run transition {current.status} -> {state.status}")
        from .workflow import RevisionStore
        graph = RevisionStore(self.root, self.run_id).current()["graph"]
        ids = {n["id"] for n in graph["nodes"]}
        if not set(state.completed_nodes) <= ids or not set(state.failed_nodes) <= ids or set(state.completed_nodes) & set(state.failed_nodes):
            raise ValueError("invalid node state partition")
        if state.active_node and (state.active_node not in ids or state.active_node in state.completed_nodes):
            raise ValueError("invalid active node")
        if state.status == "DONE" and set(state.completed_nodes) != ids:
            raise ValueError("cannot finish with unfinished nodes")
        bundle = RevisionStore(self.root, self.run_id).current()
        if state.status == "DONE" and bundle["binding"]["definition"].get("completion_ref"):
            from .completion import CompletionService
            CompletionService(self.root, self.run_id).validate(state.runtime.get("delivery_receipt"), state, bundle)
        from .node_attempts import NodeAttemptStore
        attempts = NodeAttemptStore(self.root)
        for node in set(state.completed_nodes) - set(current.completed_nodes):
            if not {e["source"] for e in graph["edges"] if e["target"] == node} <= set(state.completed_nodes):
                raise ValueError("node dependencies have not succeeded")
            record = attempts.latest(state, node)
            if not record or attempts.result(self.run_id, record["attempt_id"]).status != "success":
                raise ValueError("node completion requires a successful verified receipt")
        state.refresh_nodes(graph)
        state.state_version += 1
        payload = state.to_dict()
        identity = f"{state.state_version:010d}"
        command = {"id": identity, "version": state.state_version, "event": event,
                   "state": payload, "state_hash": content_hash(payload), "details": details or {}}
        _atomic_write_json(self.directory / (identity + ".json"), command)
        self.recover()

class LifecycleEngine:
    def __init__(self, executor, clock=None):
        self.executor = executor
        self.root = executor.root
        self.clock = clock or time.time

    def policy(self, run_id, graph):
        from .workflow import RevisionStore
        binding = RevisionStore(self.root, run_id).current()["binding"]
        return policy_validate(binding.get("configs", {}).get("runtime", {}), graph)

    def commit(self, state, event, details=None):
        RuntimeStore(self.root, state.run_id).commit(state, event, details)

    def invalidate(self, state, graph, target):
        ids = downstream_nodes(graph, target) | {target}
        if state.active_node in ids:
            raise ValueError("cannot invalidate an in-flight node before reconciliation")
        removed = set()
        for node in ids:
            record = self.executor.attempt_store.latest(state, node)
            if record and record.get("result_ref"):
                receipt = read_json(self.root / record["result_ref"])
                removed.update(a["source"] for a in receipt["artifacts"])
        state.completed_nodes = [n for n in state.completed_nodes if n not in ids]
        state.failed_nodes = [n for n in state.failed_nodes if n not in ids]
        state.artifact_refs = [a for a in state.artifact_refs if a["path"] not in removed]
        state.runtime.setdefault("invalidations", []).append({
            "nodes": sorted(ids), "generation": state.generation, "time": self.clock()})
        # Historical files and attempt snapshots remain; effective references are revoked.
        return ids

    def wait(self, state, node, reason, summary, record=None):
        graph = self.executor.load_graph(state.run_id)
        policy = self.policy(state.run_id, graph)
        state.status = "AWAITING_INPUT"
        state.blocked_nodes = [node]
        state.current_nodes = []
        state.runtime["wait"] = {
            "id": content_hash([state.run_id, state.generation, node, state.attempts.get(node), reason]),
            "node": node, "reason": reason, "owner": policy.get("wait_owner", "operator"),
            "condition": "verified_receipt" if reason == "reconciliation" else
                         "validated_input" if reason in {"materials", "spec_change"} else "approval",
            "created_at": self.clock(), "deadline": self.clock() + policy.get("wait_timeout_seconds", 86400),
            "attempt_id": None if record is None else record["attempt_id"], "summary": summary,
        }
        self.commit(state, "run_waiting", {"node_id": node, "reason": reason})

    def run(self, run_id, max_steps=None):
        if max_steps is not None and max_steps < 1:
            raise ValueError("max_steps must be positive")
        with self.executor.store.dispatch_lock(run_id):
            return self._run(run_id, max_steps)

    def _run(self, run_id, max_steps=None):
        from .executor import ExecutorResult
        e = self.executor
        state = RuntimeStore(self.root, run_id).recover()
        graph = e.load_graph(run_id)
        policy = self.policy(run_id, graph)
        for node in graph["nodes"]:
            record = e.attempt_store.latest(state, node["id"])
            if record and record["status"] == "committing" and (
                node["id"] in state.completed_nodes or node["id"] in state.failed_nodes
                or state.retry_count.get(node["id"], 0) > record.get("retry_count_before", 0)
                or state.runtime.get("wait", {}).get("attempt_id") == record["attempt_id"]):
                e.attempt_store.mark(run_id, record["attempt_id"], "committed")
        if state.status in TERMINAL:
            if state.status == "DONE":
                from .workflow import RevisionStore
                bundle = RevisionStore(self.root, run_id).current()
                if bundle["binding"]["definition"].get("completion_ref"):
                    try:
                        from .completion import load_delivery
                        # Validate all deliveries even when there is more than one export.
                        from .completion import CompletionService
                        pointer = state.runtime.get("delivery_receipt")
                        CompletionService(self.root, run_id).validate(pointer, state, bundle)
                    except (ValueError, OSError, KeyError, TypeError) as exc:
                        from .state import ValidationIssue
                        return ExecutorResult(run_id, "INVALID_EVIDENCE", issues=[ValidationIssue("delivery.integrity", "critical", str(exc))])
            return ExecutorResult(run_id, state.status)
        if "started_at" not in state.runtime:
            state.runtime["started_at"] = self.clock()
            self.commit(state, "runtime_initialized")
        if self.clock() - state.runtime["started_at"] >= policy.get("run_timeout_seconds", 86400):
            state.status = "ESCALATED"
            state.last_error = "run lifetime budget exceeded"
            self.commit(state, "run_expired")
            return ExecutorResult(run_id, state.status)
        if state.status == "AWAITING_INPUT":
            wait = state.runtime["wait"]
            if self.clock() >= wait["deadline"]:
                state.status = "ESCALATED"
                state.last_error = "wait deadline expired: " + wait["reason"]
                self.commit(state, "wait_expired")
                return ExecutorResult(run_id, state.status)
            if wait["reason"] != "reconciliation" or not e._pending_receipt(state):
                return ExecutorResult(run_id, state.status, blocked_nodes=state.blocked_nodes)
            state.status = "RUNNING"
            state.runtime.pop("wait")
            state.blocked_nodes = []
            self.commit(state, "receipt_reconciled")
        validation = e.graph_validator(graph)
        issues = [*validation.issues, *e.preflight(graph)]
        from .tool_contracts import generate_tool_contract_report
        issues.extend(generate_tool_contract_report(self.root, run_id, graph, contracts=e.roles,
                                                    artifact_types=e.artifact_types).issues)
        if issues:
            state.status = "ESCALATED"
            state.last_error = "; ".join(i.message for i in issues)
            self.commit(state, "preflight_failed")
            return ExecutorResult(run_id, state.status, issues=issues)
        if state.status != "RUNNING":
            state.status = "RUNNING"
            self.commit(state, "run_started")
        executed = []
        limit = max_steps or len(graph["nodes"])
        started = self.clock()
        while len(executed) < limit:
            if e.wall_clock_timeout_seconds is not None and self.clock() - started > e.wall_clock_timeout_seconds:
                state.status = "FAILED"
                state.last_error = "execution time budget exceeded"
                self.commit(state, "run_timeout")
                return ExecutorResult(run_id, state.status, executed)
            due = state.runtime.setdefault("retry_due", {})
            expired = [n for n, when in due.items() if when <= self.clock()]
            for n in expired:
                del due[n]
            if expired:
                self.commit(state, "retries_ready", {"nodes": expired})
            if state.active_node:
                node = next(n for n in graph["nodes"] if n["id"] == state.active_node)
                if not e._pending_receipt(state):
                    self.wait(state, node["id"], "reconciliation", "Interrupted execution needs a verified receipt",
                              e.attempt_store.latest(state, node["id"]))
                    return ExecutorResult(run_id, state.status, executed)
            else:
                ready = [n for n in e.ready_nodes(graph, state) if n["id"] not in due]
                if not ready:
                    if due:
                        return ExecutorResult(run_id, state.status, executed)
                    if e.remaining_nodes(graph, state):
                        state.status = "ESCALATED"
                        state.last_error = "No progress: no ready node, execution, timer or wait"
                        self.commit(state, "run_stalled")
                        return ExecutorResult(run_id, state.status, executed)
                    break
                node = ready[0]
                state.active_node = node["id"]
                state.attempts[node["id"]] = state.attempts.get(node["id"], 0) + 1
                state.current_nodes = [node["id"]]
                self.commit(state, "node_claimed", {"node_id": node["id"], "attempt": state.attempts[node["id"]]})
            try:
                context = e.context_builder(self.root, run_id, graph, state, node, contracts=e.roles)
                if context.issues:
                    raise ValueError("; ".join(i.message for i in context.issues))
                payload = {**node, "context_pack_path": relative_to_root(self.root, context.path)}
                payload = e.resolve_data_inputs(state, payload)
                result = e.execute_node(run_id, graph, state, payload)
            except Exception as exc:
                self.wait(state, node["id"], "reconciliation", str(exc), e.attempt_store.latest(state, node["id"]))
                return ExecutorResult(run_id, state.status, executed)
            record = e.attempt_store.latest(state, node["id"])
            e._mark_attempt(state, node["id"], "committing")
            state.active_node = None
            if result.status in {"wait_input", "spec_change", "l3_review"}:
                reason = result.wait_reason or ("spec_change" if result.status == "spec_change" else "human")
                self.wait(state, node["id"], reason, result.summary, record)
                e._mark_attempt(state, node["id"], "committed")
                return ExecutorResult(run_id, state.status, executed)
            if result.status != "success":
                count = state.retry_count.get(node["id"], 0)
                target = policy.get("rework_targets", {}).get(node["id"], node.get("rework_target"))
                rework = result.suggested_action == "rework" or (
                    target and result.error_info and result.error_info.category == "validation")
                retryable = result.error_info is not None and result.error_info.retryable
                if retryable and result.suggested_action != "fail" and count < policy.get("max_retries", 3) and (not rework or target):
                    target = target if rework else node["id"]
                    self.invalidate(state, graph, target)
                    state.retry_count[node["id"]] = count + 1
                    state.runtime["retry_due"][target] = self.clock() + policy.get("retry_delay_seconds", 0)
                    self.commit(state, "node_retry_scheduled", {"node_id": node["id"], "target": target, "rework": bool(rework)})
                else:
                    state.failed_nodes.append(node["id"])
                    state.status = "ESCALATED"
                    state.last_error = result.error or result.summary
                    self.commit(state, "node_failed", {"node_id": node["id"], "error": state.last_error})
                e._mark_attempt(state, node["id"], "committed")
                return ExecutorResult(run_id, state.status, executed)
            state.completed_nodes.append(node["id"])
            state.current_nodes = []
            state.artifact_refs.extend(deepcopy(result.artifacts))
            self.commit(state, "node_completed", {"node_id": node["id"], "attempt_id": record["attempt_id"]})
            e._mark_attempt(state, node["id"], "committed")
            executed.append(node["id"])
            if e.handlers.resolve(e.resolve_binding(node)).refresh_graph:
                graph = e.load_graph(run_id)
                policy = self.policy(run_id, graph)
                if max_steps is None:
                    limit = len(graph["nodes"])
        if not e.remaining_nodes(graph, state):
            if not set(graph["terminal_nodes"]) <= set(state.completed_nodes):
                raise ValueError("terminal nodes not satisfied")
            from .completion import CompletionService
            from .workflow import RevisionStore
            bundle = RevisionStore(self.root, run_id).current()
            if bundle["binding"]["definition"].get("completion_ref"):
                try:
                    pointer = CompletionService(self.root, run_id).complete(state, e.workflow_registry)
                    state.runtime["delivery_receipt"] = pointer
                except Exception as exc:
                    state.status = "ESCALATED"
                    state.last_error = str(exc)
                    self.commit(state, "acceptance_delivery_failed")
                    return ExecutorResult(run_id, state.status, executed)
            from .evidence import generate_evidence_manifest
            manifest = generate_evidence_manifest(self.root, run_id, state)
            state.blocked_nodes = []
            if not manifest.issues and bundle["binding"]["definition"].get("completion_ref"):
                from .completion import file_hash
                state.runtime["evidence_manifest"] = {"path": relative_to_root(self.root, manifest.path),
                                                       "sha256": file_hash(manifest.path)}
            state.status = "ESCALATED" if manifest.issues else "DONE"
            state.last_error = "; ".join(i.message for i in manifest.issues) or None
            self.commit(state, "run_completed")
        return ExecutorResult(run_id, state.status, executed)

    def resolve_wait(self, run_id, wait_id, *, action, evidence=None):
        e = self.executor
        with e.store.dispatch_lock(run_id):
            state = RuntimeStore(self.root, run_id).recover()
            wait = state.runtime.get("wait")
            if state.status != "AWAITING_INPUT" or not wait or wait["id"] != wait_id:
                raise ValueError("stale or missing wait")
            if self.clock() >= wait["deadline"]:
                raise ValueError("wait expired")
            if action == "reject":
                state.status = "ESCALATED"
            elif wait["condition"] == "approval" and action == "approve":
                state.status = "RUNNING"
            elif wait["condition"] == "validated_input" and action == "provide":
                from harness.schema_validation import validate_json_schema
                schema = self.policy(run_id, e.load_graph(run_id)).get("wait_input_schema")
                if schema is None or validate_json_schema(evidence, schema):
                    raise ValueError("missing or invalid workflow input contract")
                # Input is persisted in the run snapshot for the next attempt.
                state.runtime.setdefault("provided_inputs", {})[wait["node"]] = deepcopy(evidence)
                state.status = "RUNNING"
            else:
                raise ValueError("wait requires its specific condition; approval is insufficient")
            state.runtime.setdefault("wait_history", []).append({**wait, "action": action, "evidence": evidence})
            state.runtime.pop("wait")
            state.blocked_nodes = []
            state.active_node = None
            self.commit(state, "wait_resolved", {"node_id": wait["node"], "action": action})
            return state

    def control(self, run_id, action, target=None):
        e = self.executor
        with e.store.dispatch_lock(run_id):
            state = RuntimeStore(self.root, run_id).recover()
            if action == "reopen":
                if state.status not in {"DONE", "FAILED", "ESCALATED"}:
                    raise ValueError("run cannot reopen")
                if state.active_node:
                    raise ValueError("in-flight execution must be reconciled")
                graph = e.load_graph(run_id)
                if target not in {n["id"] for n in graph["nodes"]}:
                    raise ValueError("unknown reopen target")
                self.invalidate(state, graph, target)
                state.generation += 1
                state.runtime.pop("wait", None)
                state.runtime["retry_due"] = {}
                state.runtime["started_at"] = self.clock()
                state.blocked_nodes = []
                state.current_nodes = []
                state.retry_count = {}
                state.status = "RUNNING"
                state.last_error = None
                self.commit(state, "run_reopened")
            elif action in {"cancel", "supersede"}:
                if state.status in TERMINAL or state.active_node:
                    raise ValueError("cannot stop a terminal or unreconciled in-flight run")
                state.status = "CANCELLED" if action == "cancel" else "SUPERSEDED"
                self.commit(state, "run_stopped")
            else:
                raise ValueError("unknown control action")
            return state
