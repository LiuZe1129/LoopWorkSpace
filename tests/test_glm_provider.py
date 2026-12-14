"""Exercise GLM routing and its wire format through the runtime's provider."""
import json
from unittest.mock import patch

from harness.models.base import ModelMessage, ModelRequest
from harness.runtime_factory import RuntimeFactory, _LazyProvider


def test_glm_chat_completion(tmp_path, monkeypatch):
    monkeypatch.setenv("CLM_API_KEY", "test-key")
    monkeypatch.setenv("HARNESS_GLM_ENDPOINT", "https://example.invalid/chat/completions")
    provider = _LazyProvider(RuntimeFactory(tmp_path)._model_provider)
    messages = (ModelMessage("system", "Be concise."), ModelMessage("user", "Say OK"))
    request = ModelRequest("probe", "glm-5.4", messages, 128, temperature=0.6)
    reply = {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}}
    with patch("harness.models.provider_adapter.urlopen") as post:
        post.return_value.__enter__.return_value.read.return_value = json.dumps(reply).encode()
        result = provider.complete(request, timeout_seconds=5)
    http_request = post.call_args.args[0]
    assert http_request.full_url == "https://example.invalid/chat/completions"
    assert http_request.get_header("Authorization") == "Bearer test-key"
    assert json.loads(http_request.data) == {
        "model": "glm-5.4", "messages": [item.to_dict() for item in messages],
        "max_tokens": 128, "temperature": 0.6,
    }
    assert result.text == "OK"
    assert result.usage.total_tokens == 6
    assert result.provider_metadata["provider"] == "glm"
