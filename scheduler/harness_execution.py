"""通用 Harness 节点处理器；TaskBuilder 注入业务解释。"""
from .delegation import submit_task
from .node_contracts import NodeError, NodeResult
from .runs import relative_to_root, write_json


class HarnessHandler:
    def __init__(self, runner, profile_resolver, task_builder, artifact_type="task-result"):
        self.runner = runner
        self.profile_resolver = profile_resolver
        self.task_builder = task_builder
        self.artifact_type = artifact_type

    def preflight(self, node):
        self.profile_resolver(node.get("agent", ""))

    def __call__(self, context):
        profile = self.profile_resolver(context.node.get("agent", ""))
        task = self.task_builder(context, profile)
        result = submit_task(self.runner, task, profile)
        return self.map_result(context, result)

    def recover(self, context):
        from harness.persistence import ResultStore
        from .node_attempts import NodeAttemptStore
        record = NodeAttemptStore(context.root).load(context.run_id, context.attempt_id)
        result = ResultStore(context.root).load_result(record["execution_id"])
        if result.task_id != record["task_id"] or result.attempt_id != record["harness_attempt_id"]:
            raise ValueError("recovery result association mismatch")
        return self.map_result(context, result)

    def map_result(self, context, result):
        path = context.artifact_dir / "task-result.json"
        write_json(path, result.to_dict())
        artifact = {"type": self.artifact_type, "path": relative_to_root(context.root, path),
                    "description": "Harness execution result"}
        if result.status.value == "succeeded":
            return NodeResult("success", result.summary, [artifact])
        error = NodeError(result.error_code or "task_failed", result.failure_kind or "execution", result.retryable)
        if result.status.value in {"needs_reconciliation", "cancelled"} or result.failure_kind == "needs_human":
            return NodeResult("wait_input", result.summary, [artifact], result.error_message,
                              error, "wait_input", "reconciliation")
        if result.failure_kind == "spec_gap":
            return NodeResult("wait_input", result.summary, [artifact], result.error_message,
                              error, "wait_input", "spec_change")
        return NodeResult("failed", result.summary, [artifact], result.error_message, error)
