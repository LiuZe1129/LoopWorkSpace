"""确定性命令执行策略，位于 Harness 公共控制协议与工具路由之间。"""
from __future__ import annotations
import json
from .agent_loop import AgentLoopOutcome, AgentLoopStatus
from .cancellation import CancellationToken
from .errors import BudgetExceededError, CancellationRequestedError, HarnessError, PauseRequestedError


class CommandExecution:
    """执行固定命令，复用 Harness 权限、预算、检查点和工具账本。"""
    def __init__(self, loop):
        self.loop = loop

    def run(self, task, profile, *, execution_id, attempt_id, sandbox_id, lease,
            cancellation=None, resume_from=None):
        """运行或恢复固定命令，位于 Harness Attempt 执行到验收的交接边界。"""
        loop = self.loop
        token = cancellation or CancellationToken()
        messages, pending = loop._restore_state(resume_from)
        try:
            if resume_from is None:
                pending = {
                    "action": "tool_call", "tool_name": "shell_exec",
                    "arguments": {"argv": list(task.execution.argv)},
                    "idempotency_key": "fixed-command-v1",
                }
                loop._checkpoint(execution_id, attempt_id, lease, "command_dispatch", messages, pending)
            loop._check_control(execution_id, token)
            observations = [m for m in messages if m.content.startswith("Tool Observation:\n")]
            if pending is not None or not observations:
                decision = pending or {
                    "action": "tool_call", "tool_name": "shell_exec",
                    "arguments": {"argv": list(task.execution.argv)},
                    "idempotency_key": "fixed-command-v1",
                }
                # Persist intent before any effect; replay is protected by ToolLedger.
                if pending is None:
                    loop._checkpoint(execution_id, attempt_id, lease, "command_dispatch", messages, decision)
                outcome = loop._handle_decision(
                    task, profile, execution_id=execution_id, attempt_id=attempt_id,
                    sandbox_id=sandbox_id, lease=lease, messages=messages,
                    decision=decision, cancellation=token,
                )
                if outcome is not None:
                    return outcome
                observations = [m for m in messages if m.content.startswith("Tool Observation:\n")]
            receipt = json.loads(observations[-1].content.split("\n", 1)[1])
            if receipt["status"] != "succeeded":
                status = {"ambiguous": AgentLoopStatus.NEEDS_RECONCILIATION,
                          "timed_out": AgentLoopStatus.TIMED_OUT}.get(receipt["status"], AgentLoopStatus.FAILED)
                return AgentLoopOutcome(status, error_code=receipt.get("error_code") or "command_failed",
                                        error_message=receipt.get("error_message") or "command failed")
            loop._budget.check(task, loop._controller.task_store.load_attempt(execution_id, attempt_id))
            loop._checkpoint(execution_id, attempt_id, lease, "completion_proposed", messages, None)
            return AgentLoopOutcome(AgentLoopStatus.COMPLETED, completion={"summary": "Command completed"})
        except CancellationRequestedError as exc:
            return AgentLoopOutcome(AgentLoopStatus.CANCELLED, error_code="cancelled", error_message=str(exc))
        except PauseRequestedError as exc:
            return AgentLoopOutcome(AgentLoopStatus.PAUSED, error_code="paused", error_message=str(exc))
        except BudgetExceededError as exc:
            status = AgentLoopStatus.TIMED_OUT if exc.dimension == "wall_seconds" else AgentLoopStatus.BUDGET_EXHAUSTED
            return AgentLoopOutcome(status, error_code=exc.dimension, error_message=str(exc))
        except HarnessError as exc:
            return AgentLoopOutcome(AgentLoopStatus.FAILED, error_code=type(exc).__name__, error_message=str(exc))
