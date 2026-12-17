"""Exercise GLM routing and its wire format through the runtime's provider."""
import json
from unittest.mock import patch

import pytest

from harness.models.base import ModelMessage, ModelRequest
from harness.runtime_factory import RuntimeFactory, _LazyProvider


@pytest.mark.parametrize("glm_key,legacy_key", [(None, None), (None, "test-key"), ("glm-test-key", "test-key")])
def test_glm_chat_completion(tmp_path, monkeypatch, glm_key, legacy_key):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    config = tmp_path / ".config" / "loop-workspace"
    config.mkdir(parents=True)
    (config / "credentials.json").write_text(json.dumps({"GLM_API_KEY": "file-key"}))
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    if glm_key:
        monkeypatch.setenv("GLM_API_KEY", glm_key)
    monkeypatch.delenv("CLM_API_KEY", raising=False)
    if legacy_key:
        monkeypatch.setenv("CLM_API_KEY", legacy_key)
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
    assert http_request.get_header("Authorization") == f"Bearer {glm_key or legacy_key or 'file-key'}"
    assert json.loads(http_request.data) == {
        "model": "glm-5.4", "messages": [item.to_dict() for item in messages],
        "max_tokens": 128, "temperature": 0.6,
    }
    assert result.text == "OK"
    assert result.usage.total_tokens == 6
    assert result.provider_metadata["provider"] == "glm"


def test_empty_glm_output_retains_provider_usage():
    from harness.models.base import ModelError
    from harness.models.provider_adapter import GlmChatAdapter
    adapter = GlmChatAdapter("key", endpoint="https://example.invalid",
                             transport=lambda *args: {
                                 "choices": [{"message": {"content": ""}}],
                                 "usage": {"prompt_tokens": 120, "completion_tokens": 7, "total_tokens": 127},
                             })
    request = ModelRequest("empty", "glm-5.4", (ModelMessage("user", "test"),), 100)
    with pytest.raises(ModelError) as error:
        adapter.complete(request, timeout_seconds=1)
    assert error.value.usage.total_tokens == 127
