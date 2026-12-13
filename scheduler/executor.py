from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .agent_invoker import build_agent_context_pack
from .drg import validate_execution_graph_payload
from .evidence import generate_evidence_manifest
from .events import EventLogger
from .runs import GraphRunStore, RunState, read_json, relative_to_root, utc_now, write_json
from .spec_change import create_spec_change_request, scr_artifact_ref
from .retry_policy import RetryPolicy, RetryPolicyRunner
from .state import ValidationIssue
from .tool_contracts import generate_tool_contract_report, validate_node_result_artifacts


EXECUTABLE_RUN_STATUSES = {"BOUND", "PLANNING", "RUNNING"}
# 执行模式位于 GraphFlow 节点进入 Harness 前的分流点：harness 为正式 fail-closed
# 模式，mock 仅供确定性 GraphFlow 回归测试注入，用户 CLI 不暴露 mock 开关。
EXECUTION_MODES = {"harness", "mock"}
MAX_SPEC_REBOUND_COUNT = 3  # V-8: circuit breaker for spec_rebound events
NodeHandler = Callable[[str, dict[str, Any], RunState, dict[str, Any]], "NodeExecutionResult"]


from .node_contracts import NodeResult as NodeExecutionResult, NodeContext, NodeError, HandlerRef, freeze
from .node_attempts import NodeAttemptStore, content_hash
from .delegation import dispatch_scope


@dataclass(frozen=True)
class ExecutorResult:
    run_id: str
    status: str
    executed_nodes: list[str] = field(default_factory=list)
    blocked_nodes: list[str] = field(default_factory=list)
    issues: list[ValidationIssue] = field(default_factory=list)


class DRGExecutor:
    """GraphFlow 的确定性节点调度器，也是节点进入 Harness 的外层边界。

    它负责依赖顺序、GraphRun 状态、节点重试和 TaskResult 映射，不应承载模型轮次、
    ToolCall 或 Sandbox 生命周期。阶段 0 先确保正式模式缺少真实 Handler 时关闭失败。
    """

    def __init__(
        self,
        root: Path,
        node_handlers: dict[str, NodeHandler] | None = None,
        agent_handlers: dict[str, NodeHandler] | None = None,
        retry_policy: RetryPolicy | None = None,
        wall_clock_timeout_seconds: float | None = None,
        execution_mode: str = "harness",
        harness_handler: NodeHandler | None = None,
        handler_registry=None, binding_resolver=None, role_contracts=None, artifact_types=None,
        production: bool = False,
        graph_validator=None, context_builder=None,
    ):
        if execution_mode not in EXECUTION_MODES:
            raise ValueError(f"unsupported execution mode: {execution_mode}")
        self.root = root
        self.store = GraphRunStore(root)
        self.events = EventLogger(root)
        self.node_handlers = node_handlers or {}
        self.agent_handlers = agent_handlers or {}
        self.retry_policy_runner = RetryPolicyRunner(root, retry_policy)
        self.wall_clock_timeout_seconds = wall_clock_timeout_seconds
        self.execution_mode = execution_mode
        # Harness Handler 位于 GraphFlow 调度与单 Task 执行内核之间，正式模式由它接管实现、测试和门禁节点。
        self.harness_handler = harness_handler
        self.attempt_store = NodeAttemptStore(root)
        self.graph_validator = graph_validator or validate_execution_graph_payload
        self.context_builder = context_builder or build_agent_context_pack
        if handler_registry is None:
            from .workflows.software.bindings import build_bindings
            (self.handlers, self.resolve_binding, self.roles, self.artifact_types,
             self._legacy_handlers) = build_bindings(
                 root, execution_mode, harness_handler, node_handlers, agent_handlers, production)
        else:
            self.handlers = handler_registry
            self.resolve_binding = binding_resolver or (lambda node: HandlerRef.from_dict(node["handler"]))
            self.roles = role_contracts or {}
            self.artifact_types = artifact_types or {}
            self._legacy_handlers = None

    def __getattr__(self, name):
        # Compatibility for callers of the former software executor methods.
        if name.startswith("execute_") or name in {"artifact_result", "write_node_result", "missing_handler_result"}:
            legacy = self.__dict__.get("_legacy_handlers")
            if legacy is not None and hasattr(legacy, name):
                return getattr(legacy, name)
        raise AttributeError(name)

    def preflight(self, graph):
        issues = []
        for node in graph.get("nodes", []):
            try:
                entry = self.handlers.resolve(self.resolve_binding(node))
                if entry.preflight is not None:
                    entry.preflight(node)
                role = self.roles.get(node.get("agent", ""))
                if role is None:
                    raise ValueError("node role is not registered")
                allowed = set(role.allowed_tools)
                if node.get("allowed_tools") is not None:
                    requested = set(node["allowed_tools"])
                    if not requested <= allowed:
                        raise ValueError("node requests tools outside role authorization")
                    allowed &= requested
                if not set(entry.required_tools) <= allowed:
                    raise ValueError("handler requires tools outside node/role authorization")
                if not set(entry.required_artifacts) <= role.artifact_types:
                    raise ValueError("handler outputs are not authorized by role")
            except Exception as exc:
                issues.append(ValidationIssue("handler.preflight", "critical", str(exc), str(node.get("id"))))
        return issues

    def _pending_receipt(self, state):
        if state.active_node:
            record = self.attempt_store.latest(state, state.active_node)
            if record and record["status"] in {"result_ready", "committing"}:
                return record
            if record and record.get("harness_result_ref"):
                entry = self.handlers.resolve(HandlerRef.from_dict(record["handler"]))
                if entry.recover and (self.root / record["harness_result_ref"]).is_file():
                    return record
        return None

    def _mark_attempt(self, state, node_id, status):
        record = self.attempt_store.latest(state, node_id)
        if record:
            self.attempt_store.mark(state.run_id, record["attempt_id"], status)


    def _check_run_health(self, run_id: str) -> ExecutorResult | None:
        """Read events.jsonl to detect runaway conditions (lightweight, no RunState mutation beyond FAILED).

        Returns an ExecutorResult with FAILED status if unhealthy, else None
        to allow normal execution.

        V-8: spec_rebound count >= MAX_SPEC_REBOUND_COUNT → circuit breaker
        V-9: cumulative wall-clock (first→last event timestamp) > timeout
        V-10 (secondary): node_started without terminal event → stuck node
        """
        events = self.events.read_run(run_id)
        if not events:
            return None

        state = self.store.read_state(run_id)

        # V-8: count spec_rebound events (written by rebind_spec)
        rebound_count = sum(1 for e in events if e.get("type") == "spec_rebound")
        if rebound_count >= MAX_SPEC_REBOUND_COUNT:
            state.status = "FAILED"
            state.last_error = (
                f"spec rebound circuit breaker: {rebound_count} spec_rebound events "
                f"(limit {MAX_SPEC_REBOUND_COUNT})"
            )
            state.current_nodes = []
            self.store.write_state(state, f"{len(state.completed_nodes):03d}-spec-rebound-limit.json")
            self.events.append_run(
                run_id,
                "run_health_check_failed",
                {"run_id": run_id, "reason": "spec_rebound_limit", "rebound_count": rebound_count},
            )
            return ExecutorResult(run_id=run_id, status="FAILED")

        # V-9: cumulative wall-clock time from first to last event.
        # Only applies when there's evidence of prior node execution (resumed
        # run), not for a fresh run() call where per-call timeout (V-7) is
        # the primary defense.
        if self.wall_clock_timeout_seconds is not None:
            has_prior_execution = any(e.get("type") == "node_started" for e in events)
            if has_prior_execution:
                try:
                    first_ts = datetime.fromisoformat(events[0]["timestamp"])
                    last_ts = datetime.fromisoformat(events[-1]["timestamp"])
                    elapsed = (last_ts - first_ts).total_seconds()
                    if elapsed > self.wall_clock_timeout_seconds:
                        state.status = "FAILED"
                        state.last_error = (
                            f"cumulative wall-clock timeout: {elapsed:.1f}s exceeds "
                            f"limit {self.wall_clock_timeout_seconds}s"
                        )
                        state.current_nodes = []
                        self.store.write_state(state, f"{len(state.completed_nodes):03d}-cumulative-timeout.json")
                        self.events.append_run(
                            run_id,
                            "run_health_check_failed",
                            {
                                "run_id": run_id,
                                "reason": "cumulative_timeout",
                                "elapsed_seconds": round(elapsed, 1),
                                "timeout_seconds": self.wall_clock_timeout_seconds,
                            },
                        )
                        return ExecutorResult(run_id=run_id, status="FAILED")
                except (KeyError, ValueError):
                    pass  # malformed event timestamp — skip this check

        # V-10 (secondary): node_started without matching terminal event.
        # "Terminal" = node_completed, node_failed, spec_change_requested,
        # or l3_review_required (properly paused nodes are not "stuck").
        pending = set()
        for event in events:
            node = event.get("node_id")
            kind = event.get("type")
            if kind == "spec_rebound":
                pending.clear()
            elif node and kind == "node_started":
                pending.add(node)
            elif kind in {"node_completed", "node_failed", "node_invalidated", "spec_change_requested", "l3_review_required"}:
                pending.discard(node)
        if self._pending_receipt(state):
            return None
        if state.active_node:
            interrupted = state.active_node
            self.await_human_review(state, interrupted, "Interrupted attempt requires reconciliation",
                                    "Verify the previous attempt before retrying", [])
            return ExecutorResult(run_id, state.status, blocked_nodes=[interrupted])
        stuck = sorted(pending - set(state.completed_nodes))
        if stuck:
            state.status = "FAILED"
            state.last_error = f"stuck node(s) detected: {', '.join(stuck)}"
            state.current_nodes = []
            for node_id in stuck:
                if node_id not in state.failed_nodes:
                    state.failed_nodes.append(node_id)
            self.store.write_state(state, f"{len(state.completed_nodes):03d}-stuck-nodes.json")
            self.events.append_run(
                run_id,
                "run_health_check_failed",
                {"run_id": run_id, "reason": "stuck_nodes", "nodes": stuck},
            )
            return ExecutorResult(run_id=run_id, status="FAILED")

        return None

    def run(self, run_id: str, max_steps: int | None = None) -> ExecutorResult:
        if max_steps is not None and max_steps < 1:
            raise ValueError("max_steps must be positive")
        with self.store.dispatch_lock(run_id):
            return self._run(run_id, max_steps)

    def _run(self, run_id: str, max_steps: int | None = None) -> ExecutorResult:
        from .workflow import RevisionStore
        active = RevisionStore(self.root, run_id).current()
        if active and active["binding"].get("runtime_engine") == "lifecycle.v1":
            if active["binding"]["definition"].get("completion_ref") and not getattr(self, "workflow_registry", None):
                from .workflow_loaders import builtin
                from .workflow import load_workflow_executor
                return load_workflow_executor(self.root, run_id, builtin(self.root, active["binding"])).run(run_id, max_steps)
            from .lifecycle import LifecycleEngine
            return LifecycleEngine(self).run(run_id, max_steps)
        graph = self.load_graph(run_id)
        validation = self.graph_validator(graph)
        if not validation.ok:
            return ExecutorResult(run_id=run_id, status="INVALID_GRAPH", issues=validation.issues)
        tool_contract = generate_tool_contract_report(self.root, run_id, graph, contracts=self.roles, artifact_types=self.artifact_types)
        handler_issues = self.preflight(graph)
        if tool_contract.issues or handler_issues:
            status = "INVALID_HANDLER" if handler_issues else "INVALID_TOOL_CONTRACT"
            return ExecutorResult(run_id, status, issues=[*tool_contract.issues, *handler_issues])
        state = self.store.read_state(run_id)
        for node in graph["nodes"]:
            node_id = node["id"]
            record = self.attempt_store.latest(state, node_id)
            if record and record["status"] == "committing" and (
                node_id in state.completed_nodes or node_id in state.failed_nodes
                or state.retry_count.get(node_id, 0) > record.get("retry_count_before", 0)
                or (state.status.startswith("AWAITING_") and node_id in state.blocked_nodes)
            ):
                self.attempt_store.mark(run_id, record["attempt_id"], "committed")
        if state.status not in EXECUTABLE_RUN_STATUSES:
            issue = ValidationIssue(
                code="executor.invalid_run_status",
                severity="critical",
                message=f"cannot execute GraphRun in status: {state.status}",
            )
            return ExecutorResult(run_id=run_id, status=state.status, issues=[issue])

        # Lightweight health check via event log (V-8/V-9/V-10)
        health = self._check_run_health(run_id)
        if health is not None:
            return health

        state.status = "RUNNING"
        self.events.append_run(
            run_id,
            "run_execution_started",
            {"run_id": run_id, "execution_mode": self.execution_mode},
        )
        executed: list[str] = []
        limit = max_steps if max_steps is not None else len(graph["nodes"])
        start_time = time.monotonic()

        while len(executed) < limit:
            # Wall-clock timeout check (漏洞7)
            if self.wall_clock_timeout_seconds is not None:
                elapsed = time.monotonic() - start_time
                if elapsed > self.wall_clock_timeout_seconds:
                    state.status = "FAILED"
                    state.last_error = (
                        f"wall-clock timeout: {elapsed:.1f}s exceeds "
                        f"limit {self.wall_clock_timeout_seconds}s"
                    )
                    self.store.write_state(state, f"{len(state.completed_nodes):03d}-timeout.json")
                    self.events.append_run(
                        run_id,
                        "run_timeout",
                        {
                            "run_id": run_id,
                            "elapsed_seconds": round(elapsed, 1),
                            "timeout_seconds": self.wall_clock_timeout_seconds,
                            "executed_nodes": executed,
                        },
                    )
                    return ExecutorResult(
                        run_id=run_id,
                        status="FAILED",
                        executed_nodes=executed,
                    )
            ready = self.ready_nodes(graph, state)
            if not ready:
                if self.remaining_nodes(graph, state) or state.failed_nodes:
                    state.status = "FAILED"
                    state.last_error = "No ready nodes while unfinished or failed nodes remain"
                    self.store.write_state(state, "999-blocked.json")
                    return ExecutorResult(run_id, state.status, executed)
                break
            node_payload = next((n for n in ready if n["id"] == state.active_node), ready[0])
            node_id = node_payload["id"]
            if not (state.active_node == node_id and self._pending_receipt(state)):
                self.start_node(state, node_id)
            context_pack = self.context_builder(self.root, run_id, graph, state, node_payload, contracts=self.roles)
            if context_pack.issues:
                error = "; ".join(f"{issue.code}: {issue.message}" for issue in context_pack.issues)
                self.retry_policy_runner.handle_failure(state, node_payload, error)
                updated_state = self.store.read_state(run_id)
                return ExecutorResult(
                    run_id=run_id,
                    status=updated_state.status,
                    executed_nodes=executed,
                    blocked_nodes=updated_state.blocked_nodes,
                    issues=context_pack.issues,
                )
            assert context_pack.path is not None
            self.events.append_run(
                run_id,
                "agent_context_prepared",
                {"run_id": run_id, "node_id": node_id, "path": relative_to_root(self.root, context_pack.path)},
            )
            node_payload_with_context = dict(node_payload)
            node_payload_with_context["context_pack_path"] = relative_to_root(self.root, context_pack.path)
            try:
                node_payload_with_context = self.resolve_data_inputs(state, node_payload_with_context)
                result = self.execute_node(run_id, graph, state, node_payload_with_context)
            except Exception as exc:
                record = self.attempt_store.latest(state, node_id)
                if record is not None:
                    self.await_human_review(state, node_id, "Dispatch receipt requires reconciliation", str(exc), [])
                    return ExecutorResult(run_id, state.status, executed, blocked_nodes=[node_id])
                self.retry_policy_runner.handle_failure(state, node_payload_with_context, str(exc))
                updated_state = self.store.read_state(run_id)
                return ExecutorResult(
                    run_id=run_id,
                    status=updated_state.status,
                    executed_nodes=executed,
                    blocked_nodes=updated_state.blocked_nodes,
                )
            self._mark_attempt(state, node_id, "committing")
            if result.status == "wait_input":
                result = replace(result, status="spec_change" if result.wait_reason == "spec_change" else "l3_review")
            if result.status == "spec_change":
                if not any(a.get("type") == "spec-change-request" for a in result.artifacts):
                    scr = create_spec_change_request(self.root, state, node_id, "spec_gap", result.summary,
                                                     [node_id], [a["path"] for a in result.artifacts])
                    if scr.path:
                        result = NodeExecutionResult("spec_change", result.summary,
                                                     [*result.artifacts, scr_artifact_ref(self.root, scr.path)], result.error)
                self.await_spec_change(state, node_id, result.error or result.summary, result.artifacts)
                self._mark_attempt(state, node_id, "committed")
                return ExecutorResult(run_id=run_id, status=state.status, executed_nodes=executed)
            if result.status == "l3_review":
                self.await_human_review(state, node_id, result.summary, result.error, result.artifacts)
                self._mark_attempt(state, node_id, "committed")
                return ExecutorResult(run_id=run_id, status=state.status, executed_nodes=executed)
            if result.status != "success":
                if result.suggested_action == "rework" and not (
                    node_payload["type"] == "test" and node_payload.get("work_package_id")
                    and result.error_info and result.error_info.category == "validation"
                    and any(n.get("type") == "implementation" and n.get("work_package_id") == node_payload["work_package_id"] for n in graph["nodes"])
                ):
                    result = replace(result, error="No authorized rework target for this result",
                        error_info=NodeError("rework_not_allowed", "policy", False))
                self.retry_policy_runner.handle_failure(state, node_payload_with_context, result.error or result.summary, error_info=result.error_info, suggested_action=result.suggested_action)
                self._mark_attempt(state, node_id, "committed")
                result_issues = [] if result.error_info is None else [ValidationIssue(**i) for i in result.error_info.details]
                updated_state = self.store.read_state(run_id)
                return ExecutorResult(
                    run_id=run_id,
                    status=updated_state.status,
                    executed_nodes=executed,
                    blocked_nodes=updated_state.blocked_nodes,
                    issues=result_issues,
                )
            self.complete_node(state, node_payload_with_context, result)
            self._mark_attempt(state, node_id, "committed")
            executed.append(node_id)

            # Graph hot-reload: after drg_compile_node, the plan may have
            # been refined from design spec and the graph recompiled.
            # Reload to pick up new WP nodes.  Governance head/tail node IDs
            # are fixed, so state.completed_nodes remains valid.
            if self.handlers.resolve(self.resolve_binding(node_payload)).refresh_graph:
                graph = self.load_graph(run_id)
                limit = len(graph["nodes"])
                issues = self.preflight(graph)
                if issues:
                    return ExecutorResult(run_id, "INVALID_HANDLER", executed, issues=issues)

        remaining = self.remaining_nodes(graph, state)
        if state.failed_nodes:
            state.status = "FAILED"
            state.last_error = "Failed nodes remain at end of dispatch"
            self.store.write_state(state, "999-failed.json")
            return ExecutorResult(run_id, state.status, executed)
        if not remaining:
            if not set(graph.get("terminal_nodes", [])) <= set(state.completed_nodes):
                raise ValueError("declared terminal nodes have not completed")
            state.current_nodes = []
            manifest = generate_evidence_manifest(self.root, run_id, state)
            if manifest.issues:
                error = "; ".join(f"{issue.code}: {issue.message}" for issue in manifest.issues)
                state.status = "ESCALATED"
                state.last_error = error
                self.store.write_state(state, "999-evidence-escalated.json")
                self.events.append_run(run_id, "run_escalated", {"run_id": run_id, "reason": error})
                return ExecutorResult(run_id=run_id, status=state.status, executed_nodes=executed, issues=manifest.issues)
            state.status = "DONE"
            self.store.write_state(state, "999-done.json")
            self.events.append_run(run_id, "run_done", {"run_id": run_id})
        else:
            state.status = "RUNNING"
            state.current_nodes = [node["id"] for node in self.ready_nodes(graph, state)]
            state.blocked_nodes = [node["id"] for node in remaining if node["id"] not in state.current_nodes]
            self.store.write_state(state)

        return ExecutorResult(
            run_id=run_id,
            status=state.status,
            executed_nodes=executed,
            blocked_nodes=state.blocked_nodes,
        )

    def load_graph(self, run_id: str) -> dict[str, Any]:
        from .workflow import RevisionStore
        active = RevisionStore(self.root, run_id).materialize()
        if active:
            return active["graph"]
        return read_json(self.store.run_dir(run_id) / "execution-graph.json")

    def ready_nodes(self, graph: dict[str, Any], state: RunState) -> list[dict[str, Any]]:
        completed = set(state.completed_nodes)
        failed = set(state.failed_nodes)
        nodes = graph["nodes"]
        incoming = incoming_edges(graph)
        return [
            node
            for node in nodes
            if node["id"] not in completed
            and node["id"] not in failed
            and all(source in completed for source in incoming.get(node["id"], []))
        ]

    def remaining_nodes(self, graph: dict[str, Any], state: RunState) -> list[dict[str, Any]]:
        completed = set(state.completed_nodes)
        failed = set(state.failed_nodes)
        return [node for node in graph["nodes"] if node["id"] not in completed and node["id"] not in failed]

    def start_node(self, state: RunState, node_id: str) -> None:
        state.current_nodes = [node_id]
        state.active_node = node_id
        state.attempts[node_id] = state.attempts.get(node_id, 0) + 1
        self.store.write_state(state)
        self.events.append_run(state.run_id, "node_started", {
            "run_id": state.run_id, "node_id": node_id, "attempt": state.attempts[node_id],
        })

    def resolve_data_inputs(self, state, node):
        resolved = {}
        for name, binding in node.get("inputs", {}).items():
            if binding["node"] not in state.completed_nodes:
                raise ValueError("data producer has not completed")
            record = self.attempt_store.latest(state, binding["node"])
            if record is None or record["status"] != "committed":
                raise ValueError("data producer has no committed receipt")
            self.attempt_store.result(state.run_id, record["attempt_id"])
            receipt = read_json(self.root / record["result_ref"])
            candidates = [a for a in receipt["artifacts"] if a["type"] == binding["contract"]
                          and a.get("output") in {None, binding["output"]}]
            if len(candidates) != 1:
                raise ValueError("input port does not resolve to exactly one artifact")
            resolved[name] = {**candidates[0], "producer_attempt": record["attempt_id"]}
        if not resolved:
            return node
        return {**node, "resolved_inputs": resolved,
                "input_refs": [*node.get("input_refs", []), *[a["path"] for a in resolved.values()]]}

    def execute_node(self, run_id: str, graph: dict[str, Any], state: RunState, node_payload: dict[str, Any]) -> NodeExecutionResult:
        entry = self.handlers.resolve(self.resolve_binding(node_payload))
        previous = self.attempt_store.latest(state, node_payload["id"])
        replay = False
        if previous is not None and state.active_node == node_payload["id"]:
            if previous.get("role") != self.roles[node_payload.get("agent", "")].to_dict():
                raise ValueError("in-flight role contract changed")
            if previous["handler"] != entry.ref.to_dict():
                raise ValueError("in-flight handler version changed")
            if previous["graph_revision"] != content_hash(graph) and not entry.refresh_graph:
                raise ValueError("in-flight graph revision changed")
            if previous.get("result_ref"):
                return self.attempt_store.result(run_id, previous["attempt_id"], verify_sources=True)
            if previous.get("task_id"):
                if not entry.recover or not previous.get("harness_result_ref") or not (self.root / previous["harness_result_ref"]).is_file():
                    raise ValueError("in-flight Harness Task requires reconciliation")
                replay = True
        revision = previous["graph_revision"] if replay else content_hash(graph)
        number = state.attempts.get(node_payload["id"], 0)
        identity = [run_id, state.generation, revision, node_payload["id"], number]
        attempt_id = "na-" + content_hash(identity)[:20]
        context = NodeContext(
            self.root, run_id, state.generation, revision, node_payload["id"], attempt_id,
            number, entry.ref, freeze(node_payload), freeze(graph), freeze(state.to_dict()),
            self.attempt_store.directory(run_id, attempt_id) / "outputs",
            tuple(str(x) for x in [node_payload.get("context_pack_path"), *node_payload.get("input_refs", [])] if x),
        )
        from .workflow import RevisionStore
        active = RevisionStore(self.root, run_id).current()
        if active:
            context = replace(context, binding_snapshot_ref=active["binding_hash"],
                execution_config=freeze({k: active["binding"]["configs"][k] for k in node_payload.get("config_keys", [])}))
        previous = self.attempt_store.begin(context, entry, self.roles[node_payload.get("agent", "")])
        if previous.get("result_ref"):
            return self.attempt_store.result(run_id, attempt_id, verify_sources=True)
        self.events.append_run(run_id, "node_dispatched", {
            "run_id": run_id, "node_id": context.node_id, "attempt_id": attempt_id,
            "handler": entry.ref.to_dict(), "graph_revision": revision,
        })
        context.artifact_dir.mkdir(parents=True, exist_ok=True)
        try:
            with dispatch_scope(self.attempt_store, context, self.roles[node_payload.get("agent", "")], replay=replay):
                result = entry.recover(context) if replay else entry.execute(context)
            if not isinstance(result, NodeExecutionResult):
                raise ValueError("handler must return NodeResult")
            result.validate()
            if result.status == "success":
                validation = validate_node_result_artifacts(
                    self.root, run_id, node_payload, result.artifacts, contracts=self.roles,
                    artifact_types=self.artifact_types,
                    required_types=set(entry.required_artifacts) if entry.required_artifacts else self.artifact_types.get(node_payload["type"], set()),
                )
                if not validation.ok:
                    error = "; ".join(f"{i.code}: {i.message}" for i in validation.issues)
                    result = NodeExecutionResult("failed", "Artifact contract rejected", error=error,
                        error_info=NodeError("artifact_contract", "contract", True,
                            [{"code": i.code, "severity": i.severity, "message": i.message, "path": i.path} for i in validation.issues]))
        except Exception as exc:
            record = self.attempt_store.load(run_id, attempt_id)
            # Once delegated, an unexpected adapter failure requires reconciliation, not blind replay.
            delegated = record["task_id"] is not None
            result = NodeExecutionResult(
                "wait_input" if delegated else "failed", "Handler execution failed", error=str(exc),
                error_info=NodeError("handler_exception", "reconciliation" if delegated else "handler", not delegated),
                wait_reason="reconciliation" if delegated else None,
            )
        self.attempt_store.receive(run_id, attempt_id, result)
        self.events.append_run(run_id, "node_result_received", {
            "run_id": run_id, "node_id": context.node_id, "attempt_id": attempt_id,
            "result_ref": relative_to_root(self.root, self.attempt_store.directory(run_id, attempt_id) / "result.json"),
        })
        return result

    def complete_node(self, state: RunState, node_payload: dict[str, Any], result: NodeExecutionResult) -> None:
        node_id = node_payload["id"]
        if node_id in state.completed_nodes:
            return
        state.active_node = None
        if node_id not in state.completed_nodes:
            state.completed_nodes.append(node_id)
        state.current_nodes = []
        for artifact in result.artifacts:
            self.store.append_artifact_ref(
                state,
                artifact["type"],
                self.root / artifact["path"],
                artifact["description"],
            )
            self.events.append_run(
                state.run_id,
                "artifact_written",
                {"run_id": state.run_id, "node_id": node_id, "path": artifact["path"], "artifact_type": artifact["type"]},
            )
        self.store.write_state(state, f"{len(state.completed_nodes):03d}-{node_id}.json")
        self.events.append_run(
            state.run_id,
            "node_completed",
            {"run_id": state.run_id, "node_id": node_id, "summary": result.summary, "attempt": state.attempts.get(node_id)},
        )

    def fail_node(self, state: RunState, node_id: str, error: str) -> None:
        if node_id not in state.failed_nodes:
            state.failed_nodes.append(node_id)
        state.current_nodes = []
        state.status = "FAILED"
        state.last_error = error
        self.store.write_state(state, f"{len(state.completed_nodes):03d}-{node_id}-failed.json")
        self.events.append_run(state.run_id, "node_failed", {"run_id": state.run_id, "node_id": node_id, "error": error})

    def await_spec_change(self, state: RunState, node_id: str, reason: str, artifacts: list[dict[str, str]]) -> None:
        state.current_nodes = []
        state.blocked_nodes = [node_id]
        state.active_node = None
        state.status = "AWAITING_SPEC_CHANGE"
        state.last_error = reason
        for artifact in artifacts:
            self.store.append_artifact_ref(
                state,
                artifact["type"],
                self.root / artifact["path"],
                artifact["description"],
            )
            self.events.append_run(
                state.run_id,
                "artifact_written",
                {"run_id": state.run_id, "node_id": node_id, "path": artifact["path"], "artifact_type": artifact["type"]},
            )
        self.store.write_state(state, f"{len(state.completed_nodes):03d}-{node_id}-awaiting-spec-change.json")
        self.events.append_run(
            state.run_id,
            "spec_change_requested",
            {"run_id": state.run_id, "node_id": node_id, "reason": reason},
        )

    def await_human_review(
        self,
        state: RunState,
        node_id: str,
        summary: str,
        reason: str | None,
        artifacts: list[dict[str, str]],
    ) -> None:
        """Pause the run for L3 human review.

        Triggered when a review handler returns ``status="l3_review"``.
        The run enters ``AWAITING_HUMAN`` and stays there until
        ``resume_human_review`` is called with APPROVE or REJECT.
        """
        state.current_nodes = []
        state.blocked_nodes = [node_id]
        state.active_node = None
        state.status = "AWAITING_HUMAN"
        state.last_error = reason or summary
        for artifact in artifacts:
            self.store.append_artifact_ref(
                state,
                artifact["type"],
                self.root / artifact["path"],
                artifact["description"],
            )
            self.events.append_run(
                state.run_id,
                "artifact_written",
                {"run_id": state.run_id, "node_id": node_id, "path": artifact["path"], "artifact_type": artifact["type"]},
            )
        self.store.write_state(state, f"{len(state.completed_nodes):03d}-{node_id}-awaiting-human.json")
        self.events.append_run(
            state.run_id,
            "l3_review_required",
            {"run_id": state.run_id, "node_id": node_id, "reason": reason or summary},
        )

    def resume_spec_change(self, run_id: str, new_snapshot_path: Path) -> ExecutorResult:
        with self.store.dispatch_lock(run_id):
            return self._resume_spec_change(run_id, new_snapshot_path)

    def _resume_spec_change(self, run_id, new_snapshot_path):
        """Resume a run from ``AWAITING_SPEC_CHANGE``.

        Rebinds the run to a new SpecSnapshot version (published via the
        SCR → revision draft → approve → publish flow), resets all completed
        / failed / blocked nodes, regenerates the execution plan and graph,
        then continues execution from ``spec_binding_node``.
        """
        state = self.store.read_state(run_id)
        if state.status != "AWAITING_SPEC_CHANGE":
            issue = ValidationIssue(
                code="executor.resume_spec_change.invalid_status",
                severity="critical",
                message=f"cannot resume: run status is {state.status}, expected AWAITING_SPEC_CHANGE",
            )
            return ExecutorResult(run_id=run_id, status=state.status, issues=[issue])

        # V-8: circuit breaker — check spec_rebound count before rebind
        health = self._check_run_health(run_id)
        if health is not None:
            return health

        state = self.store.rebind_spec(run_id, new_snapshot_path)

        state.completed_nodes = []
        state.failed_nodes = []
        state.blocked_nodes = []
        state.current_nodes = ["spec_binding_node"]
        state.generation += 1
        state.retry_count = {}
        state.artifact_refs = []
        state.active_node = None
        state.last_error = None
        state.status = "BOUND"
        self.store.write_state(state, "001-rebound.json")
        self.events.append_run(run_id, "run_resumed_spec_change", {"run_id": run_id})

        from .plans import generate_execution_plan
        from .drg import compile_execution_graph

        plan_result = generate_execution_plan(self.root, run_id)
        if plan_result.issues:
            state.status = "ESCALATED"
            state.last_error = "plan regeneration failed after spec rebind"
            self.store.write_state(state, "999-resume-failed.json")
            return ExecutorResult(run_id=run_id, status="ESCALATED", issues=plan_result.issues)

        graph_result = compile_execution_graph(self.root, run_id)
        if graph_result.issues:
            state.status = "ESCALATED"
            state.last_error = "graph compilation failed after spec rebind"
            self.store.write_state(state, "999-resume-failed.json")
            return ExecutorResult(run_id=run_id, status="ESCALATED", issues=graph_result.issues)

        return self._run(run_id)

    def resume_human_review(self, run_id: str, decision: str, reason: str = "") -> ExecutorResult:
        with self.store.dispatch_lock(run_id):
            return self._resume_human_review(run_id, decision, reason)

    def _resume_human_review(self, run_id, decision, reason):
        """Resume a run from ``AWAITING_HUMAN`` after L3 human review.

        ``decision`` is ``"APPROVE"`` (mark the paused node as completed and
        continue execution) or ``"REJECT"`` (escalate the run).
        """
        state = self.store.read_state(run_id)
        if state.status != "AWAITING_HUMAN":
            issue = ValidationIssue(
                code="executor.resume_human_review.invalid_status",
                severity="critical",
                message=f"cannot resume: run status is {state.status}, expected AWAITING_HUMAN",
            )
            return ExecutorResult(run_id=run_id, status=state.status, issues=[issue])

        blocked_node = state.blocked_nodes[0] if state.blocked_nodes else "delivery_review_node"

        if decision == "APPROVE":
            node = next(n for n in self.load_graph(run_id)["nodes"] if n["id"] == blocked_node)
            if node["type"] == "review" and blocked_node not in state.completed_nodes:
                path = self.store.run_dir(run_id) / "artifacts" / f"{blocked_node}.json"
                write_json(path, {"node_id": blocked_node, "run_id": run_id, "status": "success",
                                  "spec_hash": state.bound_spec.content_hash, "verdict": "APPROVE",
                                  "source": "human_review", "reason": reason})
                result = self.artifact_result(blocked_node, "review-result", path, "Human review decision")
                self.complete_node(state, node, result)
            state.blocked_nodes = []
            state.current_nodes = []
            state.last_error = None
            state.status = "RUNNING"
            self.store.write_state(state, f"{len(state.completed_nodes):03d}-{blocked_node}-human-approved.json")
            self.events.append_run(
                run_id,
                "l3_review_approved",
                {"run_id": run_id, "node_id": blocked_node, "reason": reason},
            )
            return self._run(run_id)

        if decision == "REJECT":
            state.status = "ESCALATED"
            state.last_error = f"L3 human review rejected: {reason}"
            state.blocked_nodes = []
            if blocked_node not in state.failed_nodes:
                state.failed_nodes.append(blocked_node)
            self.store.write_state(state, f"{len(state.completed_nodes):03d}-{blocked_node}-human-rejected.json")
            self.events.append_run(
                run_id,
                "l3_review_rejected",
                {"run_id": run_id, "node_id": blocked_node, "reason": reason},
            )
            return ExecutorResult(run_id=run_id, status="ESCALATED", executed_nodes=state.completed_nodes)

        issue = ValidationIssue(
            code="executor.resume_human_review.invalid_decision",
            severity="critical",
            message=f"invalid decision: {decision}, expected APPROVE or REJECT",
        )
        return ExecutorResult(run_id=run_id, status=state.status, issues=[issue])


def incoming_edges(graph: dict[str, Any]) -> dict[str, list[str]]:
    incoming = {node["id"]: [] for node in graph["nodes"]}
    for edge in graph["edges"]:
        incoming.setdefault(edge["target"], []).append(edge["source"])
    return incoming
