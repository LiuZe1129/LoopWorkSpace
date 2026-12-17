"""Agent-Harness 模型上下文管理器。

该模块位于 Task/AgentProfile 与 Model Gateway 之间，只把明确允许的 Prompt、任务契约、
历史和 Observation 组装为消息，并按确定策略裁剪可选历史，禁止 Agent 任意读取文件。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from .contracts import Task
from .errors import AgentProfileIntegrityError, ContextBudgetError
from .integration import AgentProfile
from .models.base import ModelMessage, ModelRequest


def estimate_tokens(text: str) -> int:
    """保守估算 Token 数，位于 Harness 无供应商 Tokenizer 时的上下文预算预检环节。"""
    if not text:
        return 0
    # UTF-8 字节数可对中英文给出稳定保守估算；真实用量最终以 Provider 返回值为准。
    return max(1, (len(text.encode("utf-8")) + 3) // 4)


@dataclass(frozen=True)
class ContextWindow:
    """描述已裁剪模型上下文，位于 Harness Context Manager 到 Gateway 的交接边界。"""

    messages: tuple[ModelMessage, ...]
    estimated_input_tokens: int
    dropped_messages: int
    context_hash: str
    max_output_tokens: int | None = None


class ContextManager:
    """构建受预算约束的模型消息，位于 Harness 单 Agent 每轮推理之前。"""

    def build(
        self,
        task: Task,
        profile: AgentProfile,
        *,
        history: tuple[ModelMessage, ...] = (),
        observations: tuple[ModelMessage, ...] = (),
        model_tokens_used: int = 0,
    ) -> ContextWindow:
        """组装并裁剪上下文，位于 Harness 调用 Model Gateway 之前的准备环节。"""
        if task.agent_profile != profile.to_ref():
            raise AgentProfileIntegrityError("Task AgentProfile reference does not match loaded profile")
        if model_tokens_used < 0:
            raise ValueError("model_tokens_used must not be negative")
        # 为本轮最大输出预留预算；重试和上一轮用量由 Attempt 累计后传入此处。
        remaining_task_tokens = task.budget.max_model_tokens - model_tokens_used
        task_payload = {
            "task_id": task.task_id,
            "objective": task.objective,
            "task_type": task.task_type,
            "payload_version": task.payload_version,
            "payload": task.payload,
            "inputs": [{"name": x.name, "path": f".harness-inputs/{x.name}"} for x in task.input_materials],
            "input_refs": [next((f".harness-inputs/{item.name}" for item in task.input_materials
                                 if item.path == ref), ref) for ref in task.input_refs],
            "acceptance": list(task.acceptance),
            "permissions": task.permissions.to_dict(),
            "version_set": dict(task.version_set),
        }
        required = (
            ModelMessage("system", profile.prompt),
            ModelMessage(
                "user",
                "Task Contract：单个 JSON；tool_call 含 tool_name、arguments、idempotency_key；complete 含 result。read_file 可用 offset、limit 分段。\n"
                + json.dumps(task_payload, ensure_ascii=False, sort_keys=True),
            ),
        )
        required_tokens = self._message_tokens(required)
        # 临近任务上限时缩减本轮输出额度，为必要输入和近期观察留出空间。
        minimum_output = min(profile.max_output_tokens, 512)
        output_reserve = min(profile.max_output_tokens,
                             max(minimum_output, (remaining_task_tokens - required_tokens) // 3))
        input_budget = min(profile.max_input_tokens, max(0, remaining_task_tokens - output_reserve))
        if required_tokens > input_budget:
            raise ContextBudgetError(
                f"required context exceeds available input budget: {required_tokens} > {input_budget}"
            )
        optional = self._compact_history(list(history + observations))
        dropped = 0
        while optional and self._message_tokens(required + tuple(optional)) > input_budget:
            optional.pop(0)
            dropped += 1
            if optional and optional[0].content.startswith("Tool Observation:\n"):
                optional.pop(0)
                dropped += 1
        messages = required + tuple(optional)
        estimated = self._message_tokens(messages)
        serialized = json.dumps([item.to_dict() for item in messages], ensure_ascii=False, sort_keys=True)
        return ContextWindow(
            messages=messages,
            estimated_input_tokens=estimated,
            dropped_messages=dropped,
            context_hash=f"sha256:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}",
            max_output_tokens=output_reserve,
        )

    def build_request(
        self,
        window: ContextWindow,
        profile: AgentProfile,
        *,
        request_id: str,
    ) -> ModelRequest:
        """构造带版本闭包的请求，位于 Harness Context 输出到 Model Gateway 的交接环节。"""
        return ModelRequest(
            request_id=request_id,
            model=profile.model,
            messages=window.messages,
            max_output_tokens=window.max_output_tokens or profile.max_output_tokens,
            temperature=profile.temperature,
            metadata={
                "agent_id": profile.agent_id,
                "profile_version": profile.version,
                "profile_hash": profile.content_hash,
                "context_hash": window.context_hash,
                "model": profile.model,
            },
        )

    def _message_tokens(self, messages: tuple[ModelMessage, ...]) -> int:
        return sum(estimate_tokens(message.role) + estimate_tokens(message.content) + 2 for message in messages)

    def _compact_history(self, messages: list[ModelMessage]) -> list[ModelMessage]:
        """压缩旧工具轮次，位于 Harness 构造模型上下文时的有界观察边界。"""
        compacted = []
        for message in messages:
            prefix = "Tool Observation:\n"
            if not message.content.startswith(prefix):
                compacted.append(message)
                continue
            try:
                observation = json.loads(message.content[len(prefix):])
            except ValueError:
                compacted.append(message)
                continue
            output = observation.get("output") if isinstance(observation, dict) else None
            if isinstance(output, dict):
                for key in ("content", "stdout", "stderr"):
                    value = output.get(key)
                    if isinstance(value, str) and len(value) > 3000:
                        output[key] = value[:2000] + "\n[内容已截断，可用 read_file 的 offset 和 limit 按字节分段读取]\n" + value[-500:]
            compacted.append(ModelMessage(message.role, prefix + json.dumps(observation, ensure_ascii=False)))
        # 近期决策与观察以原有顺序保留；较早轮次只保留操作和结果，原始记录仍在检查点。
        if len(compacted) <= 8:
            return compacted
        cutoff = len(compacted) - 6
        if compacted[cutoff].content.startswith("Tool Observation:\n"):
            cutoff -= 1
        summary = []
        expecting_observation = False
        for message in compacted[:cutoff]:
            try:
                if message.role == "assistant" and not expecting_observation:
                    decision = json.loads(message.content)
                    if decision.get("action") != "tool_call":
                        return compacted
                    args = decision.get("arguments", {})
                    argv = args.get("argv")
                    summary.append({"tool": decision.get("tool_name"), "path": args.get("path"),
                                    "argv": [str(item)[:160] for item in argv[:8]] if isinstance(argv, list) else None})
                    expecting_observation = True
                elif expecting_observation and message.content.startswith("Tool Observation:\n"):
                    result = json.loads(message.content.split("\n", 1)[1])
                    summary[-1]["status"] = result.get("status")
                    summary[-1]["error"] = result.get("error_code")
                    output = result.get("output") or {}
                    if isinstance(output, dict):
                        if "exit_code" in output:
                            summary[-1]["exit_code"] = output["exit_code"]
                        for field in ("stdout", "stderr"):
                            text = output.get(field)
                            if isinstance(text, str) and text:
                                summary[-1][field + "_tail"] = text[-500:]
                    expecting_observation = False
                else:
                    return compacted
            except (ValueError, AttributeError, TypeError):
                return compacted
        if not summary or expecting_observation:
            return compacted
        return [ModelMessage("user", "Earlier tool operations: " + json.dumps(summary[-20:], ensure_ascii=False))] + compacted[cutoff:]
