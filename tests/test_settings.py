"""Model defaults and SDK request headers."""
from __future__ import annotations

from app import agent
from app import model_providers


def test_chat_client_uses_configured_endpoint(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1/")
    monkeypatch.setattr(agent, "OpenAI", lambda **kwargs: kwargs)
    client = agent._openai_sdk_client(provider="deepseek", key="dummy", session_id="s")
    assert client["base_url"] == "https://example.invalid/v1"
    assert model_providers.catalog_url("deepseek") == "https://example.invalid/v1/models"


def test_go_and_custom_keys_stay_separate(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/inference/go/v1")
    monkeypatch.setenv("LLM_API_KEY", "custom-only")
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    assert model_providers.api_key("opencode_go") == ""
    monkeypatch.delenv("LLM_API_KEY")
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-only")
    assert model_providers.api_key("deepseek") == ""


def test_catalog_changes_with_active_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(model_providers, "CACHE_PATH", tmp_path / "models.json")
    monkeypatch.setenv("LLM_API_KEY", "dummy")
    calls = []

    def get(url, key, timeout):
        calls.append(url)
        return 200, b'{"data": []}'

    monkeypatch.setattr(model_providers, "_http_get", get)
    for host in ("one", "one", "two"):
        monkeypatch.setenv("LLM_BASE_URL", f"https://{host}.invalid/v1")
        model_providers.discover("deepseek")
    assert calls == ["https://one.invalid/v1/models", "https://two.invalid/v1/models"]


def test_opencode_session_header_generated_as_provided(monkeypatch):
    args = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            args.update(kwargs)

    monkeypatch.setattr(agent, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(model_providers, "api_key", lambda provider: "test-secret")
    agent._openai_sdk_client(provider="deepseek", key="test-secret",
                             session_id="stable-session-123")
    assert args["api_key"] == "test-secret"
    assert args["default_headers"]["x-opencode-session"] == "stable-session-123"
    assert args["default_headers"]["User-Agent"].startswith("TaskBuddy")
    assert args["max_retries"] == 0


def test_legacy_new_llm_client_still_resolves_default_model(monkeypatch):
    """No explicit provider keeps the historical LLM_MODEL workflow."""
    monkeypatch.setattr(agent, "llm_settings",
                        lambda: ("test-secret", "deepseek-v4.1-flash", ""))
    target = agent.resolve_model_target(None, None)
    assert target == {'provider': 'deepseek', 'model': 'deepseek-v4.1-flash',
                      'protocol': 'chat-completions', 'legacy': True}
