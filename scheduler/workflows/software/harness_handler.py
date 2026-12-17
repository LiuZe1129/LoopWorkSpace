"""GraphFlow 节点到 Agent-Harness Task 的适配器。

该模块位于现有 DRGExecutor 与 HarnessTaskRunner 的边界，只负责契约转换和
TaskResult 映射；GraphFlow 不读取模型消息、ToolCall 或 Sandbox 内部状态。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Protocol

from scheduler.runs import RunState, relative_to_root, utc_now, write_json
from scheduler.node_contracts import NodeError

from harness.contracts import Task, TaskResult, TaskResultStatus
from harness.task_runner import HarnessTaskRunner
from harness.integration.agent_profile import AgentProfile


class TaskRunner(Protocol):
    """约束 GraphFlow 可调用的 Harness 入口，位于编排层与执行内核的边界。"""

    def run(self, task: Task, profile: AgentProfile) -> TaskResult:
        """执行单 Task 并返回稳定结果契约，供 GraphFlow Handler 消费。"""
        ...


class HarnessNodeHandler:
    """把 GraphFlow 节点映射为 Task，位于 DRGExecutor 的真实节点执行分支。"""

    def __init__(
        self,
        root: Path,
        runner: TaskRunner | HarnessTaskRunner,
        profile_resolver: Callable[[str], AgentProfile],
    ) -> None:
        self.root = root.resolve()
        self._runner = runner
        self._profiles = profile_resolver

    def __call__(
        self,
        run_id: str,
        graph: dict[str, Any],
        state: RunState,
        node_payload: dict[str, Any],
    ):
        """执行节点并映射 NodeExecutionResult，位于 GraphFlow 节点执行主流程。"""
        from scheduler.node_contracts import NodeResult as NodeExecutionResult

        agent_name = str(node_payload.get("agent") or "")
        pinned = node_payload.get("execution_config", {}).get("profiles", {}).get(agent_name)
        if "profiles" in node_payload.get("execution_config", {}) and not pinned:
            raise ValueError(f"missing pinned profile for {agent_name}")
        if pinned:
            from harness.integration import AgentProfileStore
            from harness.contracts import AgentProfileRef
            profile = AgentProfileStore(self.root).load(AgentProfileRef.from_dict(pinned))
        else:
            profile = self._profiles(agent_name)
        task = self._build_task(run_id, graph, state, node_payload, profile)
        from ...delegation import submit_task
        result = submit_task(self._runner, task, profile)
        artifact_path = self._write_node_artifact(run_id, node_payload, result)
        artifact_type = {
            "test": "test-result",
            "gate": "gate-result",
            "plan_gate": "gate-result",
        }.get(str(node_payload.get("type")), "node-result")
        artifacts = [{
            "type": artifact_type,
            "path": relative_to_root(self.root, artifact_path),
            "description": f"Harness TaskResult mapping for {node_payload['id']}",
        }]
        if result.status == TaskResultStatus.SUCCEEDED:
            return NodeExecutionResult("success", result.summary, artifacts)
        if result.failure_kind == "spec_gap":
            return NodeExecutionResult("spec_change", result.summary, artifacts, result.error_message)
        if result.failure_kind in {"needs_human", "needs_reconciliation"} or result.status == TaskResultStatus.CANCELLED:
            return NodeExecutionResult("l3_review", result.summary, artifacts, result.error_message)
        failure = result.failure_kind or result.status.value
        return NodeExecutionResult("failed", result.summary, artifacts, result.error_message or result.summary,
                                   error_info=NodeError(result.error_code or "execution_failed", failure, result.retryable))

    def _build_task(self, run_id, graph, state, node_payload, profile):
        from .task_builder import SoftwareTaskBuilder
        return SoftwareTaskBuilder(self.root)._build_task(run_id, graph, state, node_payload, profile)

    def _write_node_artifact(
        self,
        run_id: str,
        node_payload: dict[str, Any],
        result: TaskResult,
    ) -> Path:
        path = self.root / ".loop" / "runs" / run_id / "artifacts" / f"{node_payload['id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, {
            "run_id": run_id,
            "node_id": node_payload["id"],
            "node_type": node_payload.get("type"),
            "agent": node_payload.get("agent"),
            "status": result.status.value,
            "summary": result.summary,
            "task_id": result.task_id,
            "execution_id": result.execution_id,
            "result_ref": (
                f".loop/harness/executions/{result.execution_id}/result.json"
            ),
            "artifacts": [item.to_dict() for item in result.artifacts],
            "evidence": [item.to_dict() for item in result.evidence],
            "validation_status": result.validation.get("status"),
            "checks": result.validation.get("checks", []),
            "spec_hash": result.version_set.get("spec_hash"),
            "workspace_snapshot": result.version_set.get("workspace_snapshot"),
            "verified_snapshot": result.version_set.get("verified_snapshot"),
            "workspace_changed": any(result.changeset.get(k) for k in ("created", "modified", "deleted")),
            "failure_kind": result.failure_kind,
            "retryable": result.retryable,
            "completed_at": utc_now(),
        })
        return path
