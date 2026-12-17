"""Agent-Harness Model Gateway。

该模块位于 Context Manager 与 Provider Adapter 之间，统一执行超时参数、有限重试、
JSON 结构校验、跨重试用量累计和脱敏调用记录，是 Agent 访问模型的唯一入口。
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from typing import Any, Callable

from harness.cancellation import CancellationToken
from harness.observability import redact_value
from harness.schema_validation import validate_json_schema

from .base import ModelCallResult, ModelError, ModelMessage, ModelProvider, ModelRequest, ModelUsage


CallRecorder = Callable[[dict[str, Any]], None]
Sleeper = Callable[[float], None]


def _response_shape(text: str, limit: int = 180) -> dict[str, Any]:
    """只保留结构符号，不将回复正文、密钥或业务数据写入审计事件。"""
    structural = set('{}[],:"\\\n\r\t ')
    return {"chars": len(text), "shape": "".join(c if c in structural else "·" for c in text[:limit]),
            "shape_truncated": len(text) > limit}


class ModelGateway:
    """执行受控模型调用，位于 Harness Agent Runtime 与供应商网络边界。"""

    def __init__(
        self,
        provider: ModelProvider,
        *,
        max_attempts: int = 3,
        timeout_seconds: float = 120.0,
        recorder: CallRecorder | None = None,
        sleeper: Sleeper = time.sleep,
    ) -> None:
        if max_attempts <= 0:
            raise ValueError("max_attempts must be positive")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._provider = provider
        self._max_attempts = max_attempts
        self._timeout_seconds = timeout_seconds
        self._recorder = recorder
        self._sleeper = sleeper

    def invoke(
        self,
        request: ModelRequest,
        *,
        output_schema: dict[str, Any] | None = None,
        cancellation: CancellationToken | None = None,
        before_attempt: Callable[[ModelRequest, int], None] | None = None,
        on_attempt: Callable[[dict[str, Any], ModelUsage, int], None] | None = None,
    ) -> ModelCallResult:
        """调用模型并校验结果，位于 Harness 单 Agent 每轮推理的模型执行环节。"""
        # 聚合器以已知零费用开始；任一供应商未报告费用时，累计费用转为未知 None。
        if output_schema and output_schema.get("type") == "object":
            request = replace(request, json_object=True)
        original_request = request
        total_usage = ModelUsage(cost=0.0)
        last_error: ModelError | None = None
        for attempt_number in range(1, self._max_attempts + 1):
            if cancellation is not None:
                cancellation.raise_if_cancelled()
            if before_attempt is not None:
                before_attempt(request, attempt_number)
            started = time.monotonic()
            attempt_usage = ModelUsage()
            response = None
            diagnostic = None
            watcher_stop = threading.Event()
            watcher = None
            if cancellation is not None and callable(getattr(self._provider, "cancel", None)):
                def watch_cancellation() -> None:
                    while not watcher_stop.is_set():
                        if cancellation.wait(0.05):
                            self._provider.cancel(request.request_id)
                            return

                watcher = threading.Thread(target=watch_cancellation, daemon=True)
                watcher.start()
            try:
                response = self._provider.complete(request, timeout_seconds=self._timeout_seconds)
                if cancellation is not None:
                    cancellation.raise_if_cancelled()
                attempt_usage = response.usage
                total_usage = total_usage.add(response.usage)
                structured_output: Any = response.text
                if output_schema is not None:
                    if response.finish_reason.lower() in {"length", "max_tokens", "max_output_tokens"}:
                        diagnostic = {**_response_shape(response.text), "kind": "output_truncated"}
                        raise ModelError("invalid_structured_output", "model output ended at the output limit", retryable=True)
                    try:
                        structured_output = json.loads(response.text)
                    except json.JSONDecodeError as exc:
                        possible_limit = response.usage.output_tokens >= request.max_output_tokens
                        diagnostic = {**_response_shape(response.text),
                                      "kind": "possible_output_limit" if possible_limit else "invalid_json",
                                      "parse_error": exc.msg, "line": exc.lineno, "column": exc.colno, "position": exc.pos}
                        raise ModelError(
                            "invalid_structured_output",
                            "model output is not valid JSON",
                            retryable=True,
                        ) from exc
                    schema_errors = validate_json_schema(structured_output, output_schema)
                    if schema_errors:
                        diagnostic = {**_response_shape(response.text), "kind": "schema_mismatch"}
                        raise ModelError(
                            "invalid_structured_output",
                            "; ".join(schema_errors),
                            retryable=True,
                        )
                record = {
                        "request_id": request.request_id,
                        "response_id": response.response_id,
                        "model": response.model,
                        "attempt": attempt_number,
                        "status": "succeeded",
                        "duration_ms": int((time.monotonic() - started) * 1000),
                        "usage": response.usage.to_dict(),
                        "finish_reason": response.finish_reason,
                        "output_limit": request.max_output_tokens,
                        "request_metadata": dict(request.metadata),
                    }
                self._record(record)
                if on_attempt is not None:
                    on_attempt(record, response.usage, attempt_number)
                return ModelCallResult(response, structured_output, attempt_number, total_usage)
            except ModelError as exc:
                total_usage = total_usage.add(exc.usage)
                last_error = exc
                recorded_usage = attempt_usage.add(exc.usage)
                if response is None and exc.code == "empty_model_output":
                    diagnostic = {"kind": "output_truncated" if (exc.finish_reason or "").lower() in {"length", "max_tokens", "max_output_tokens"} else "empty_output", "chars": 0, "shape": "", "shape_truncated": False}
                record = {
                        "request_id": request.request_id,
                        "model": request.model,
                        "attempt": attempt_number,
                        "status": "failed",
                        "error_code": exc.code,
                        "error_message": str(exc),
                        "retryable": exc.retryable,
                        "duration_ms": int((time.monotonic() - started) * 1000),
                        "usage": recorded_usage.to_dict(),
                        "finish_reason": response.finish_reason if response else exc.finish_reason,
                        "output_limit": request.max_output_tokens,
                        **({"response_summary": diagnostic} if diagnostic else {}),
                        "request_metadata": dict(request.metadata),
                    }
                self._record(record)
                if on_attempt is not None:
                    on_attempt(record, recorded_usage, attempt_number)
                if not exc.retryable or attempt_number >= self._max_attempts:
                    raise ModelError(
                        exc.code,
                        str(exc),
                        retryable=exc.retryable and exc.code != "invalid_structured_output",
                        usage=total_usage,
                        attempts=attempt_number,
                        finish_reason=response.finish_reason if response else exc.finish_reason,
                    ) from exc
                if exc.code in {"invalid_structured_output", "empty_model_output"}:
                    guidance = ""
                    if output_schema and "action" in output_schema.get("properties", {}):
                        guidance = ('例如 {"action":"complete","result":{"summary":"已完成的工作"}}，'
                                    '或 {"action":"tool_call","tool_name":"read_file",'
                                    '"arguments":{"path":".harness-inputs/context.json"},'
                                    '"idempotency_key":"read-context-1"}。')
                    kind = (diagnostic or {}).get("kind")
                    if kind in {"output_truncated", "possible_output_limit"}:
                        explanation = "上一条回复可能因达到输出上限而不完整。请缩短内容，只输出一个完整的 JSON 决策。"
                    elif kind == "invalid_json":
                        explanation = (f"上一条回复不是有效 JSON（{diagnostic['parse_error']}，"
                                       f"第 {diagnostic['line']} 行第 {diagnostic['column']} 列）。"
                                       "请检查引号和括号，只输出一个完整的 JSON 对象。")
                    elif kind == "empty_output":
                        explanation = "上一条回复没有可读取的文本。请只输出一个完整的 JSON 决策。"
                    else:
                        explanation = "上一条回复未通过字段校验：" + str(exc) + "。请修正字段后只输出一个完整的 JSON 对象。"
                    request = replace(original_request, messages=original_request.messages + (
                        ModelMessage("user", explanation + guidance),
                    ))
                self._sleeper(min(0.1 * (2 ** (attempt_number - 1)), 1.0))
            finally:
                watcher_stop.set()
                if watcher is not None:
                    watcher.join(timeout=0.2)
        assert last_error is not None
        raise last_error

    def _record(self, record: dict[str, Any]) -> None:
        if self._recorder is None:
            return
        # Recorder 故障不能改变模型调用结果；记录内容在离开 Gateway 前统一脱敏。
        try:
            self._recorder(redact_value(record))
        except Exception:
            return
