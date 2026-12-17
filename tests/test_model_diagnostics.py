import json

import pytest

from dashboard.server import event_facts
from harness.models import ModelGateway, ModelMessage, ModelRequest, ModelResponse, ModelUsage
from harness.models.base import ModelError
from harness.models.provider_adapter import GlmChatAdapter


SCHEMA = {"type": "object", "required": ["action"], "properties": {"action": {"type": "string"}}}


class Provider:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []

    def complete(self, request, *, timeout_seconds):
        self.requests.append(request)
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


def response(text, reason="stop", output=7):
    return ModelResponse("r", "test", text, reason, ModelUsage(10, output, 10 + output))


def request():
    return ModelRequest("req", "test", (ModelMessage("user", "task"),), 100)


def test_truncation_is_not_accepted_even_if_json_is_valid():
    provider = Provider([response('{"action":"ok"}', "length", 100), response('{"action":"ok"}')])
    records = []
    result = ModelGateway(provider, max_attempts=2, recorder=records.append, sleeper=lambda _: None).invoke(request(), output_schema=SCHEMA)
    assert result.attempts == 2
    assert records[0]["finish_reason"] == "length" and records[0]["output_limit"] == 100
    assert records[0]["response_summary"]["kind"] == "output_truncated"
    assert "输出上限" in provider.requests[1].messages[-1].content
    assert provider.requests[1].max_output_tokens == 100


def test_invalid_json_diagnostics_do_not_record_response_content():
    raw = '{"password":"sensitive-value","action":'
    provider = Provider([response(raw), response('{"action":"ok"}')])
    records = []
    ModelGateway(provider, max_attempts=2, recorder=records.append, sleeper=lambda _: None).invoke(request(), output_schema=SCHEMA)
    failure = records[0]
    assert failure["response_summary"]["kind"] == "invalid_json"
    assert failure["response_summary"]["line"] == 1
    assert "sensitive-value" not in json.dumps(records) and "password" not in json.dumps(records)
    assert "第 1 行" in provider.requests[1].messages[-1].content
    assert "sensitive-value" not in provider.requests[1].messages[-1].content


def test_schema_mismatch_and_unknown_finish_reason_are_distinct():
    provider = Provider([response('{"other":1}', "unknown"), response('{"action":"ok"}')])
    records = []
    ModelGateway(provider, max_attempts=2, recorder=records.append, sleeper=lambda _: None).invoke(request(), output_schema=SCHEMA)
    assert records[0]["response_summary"]["kind"] == "schema_mismatch"
    assert records[0]["finish_reason"] == "unknown"
    assert "字段校验" in provider.requests[1].messages[-1].content


def test_empty_response_preserves_finish_reason_and_gets_targeted_retry():
    adapter = GlmChatAdapter("key", endpoint="https://example.invalid", transport=lambda *args: {"choices": [{"message": {"content": ""}, "finish_reason": "length"}], "usage": {"completion_tokens": 100}})
    with pytest.raises(ModelError) as caught:
        adapter.complete(request(), timeout_seconds=1)
    provider = Provider([caught.value, response('{"action":"ok"}')])
    records = []
    ModelGateway(provider, max_attempts=2, recorder=records.append, sleeper=lambda _: None).invoke(request(), output_schema=SCHEMA)
    assert records[0]["finish_reason"] == "length"
    assert records[0]["response_summary"]["kind"] == "output_truncated"
    assert "输出上限" in provider.requests[1].messages[-1].content


def test_dashboard_allows_only_structural_summary():
    event = {"event_type": "model.call", "payload": {"finish_reason": "length", "output_limit": 100,
             "response_summary": {"kind": "output_truncated", "shape": "{secret}", "chars": 8}}}
    fact = event_facts(event)
    assert fact["finish_reason"] == "length" and fact["output_limit"] == 100
    assert "shape" not in fact["response_summary"]
