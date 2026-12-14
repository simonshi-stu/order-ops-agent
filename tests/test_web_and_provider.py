import httpx
import pytest
from fastapi.testclient import TestClient

from order_agent import providers
from order_agent.providers import OpenAICompatibleProvider, ProviderError, make_provider
from order_agent.web import create_app

SECRET = "sk-test-should-never-leak-123"


@pytest.fixture
def client(settings):
    return TestClient(create_app(settings, "fake"))


def test_index(client):
    r = client.get("/")
    assert r.status_code == 200 and "订单运营助手" in r.text


def test_ask_and_draft_flow(client):
    r = client.post("/api/ask", json={"question": "商品 5 快卖完了，帮我起草补货 100 件"})
    assert r.status_code == 200
    body = r.json()
    assert body["tools_used"] == ["draft_action"] and body["trace"]
    drafts = client.get("/api/drafts").json()
    assert drafts[0]["status"] == "PENDING"
    did = drafts[0]["id"]
    assert client.post(f"/api/drafts/{did}/approve").json()["status"] == "APPROVED"
    assert client.post(f"/api/drafts/{did}/reject").status_code == 409
    assert client.post(f"/api/drafts/{did}/delete").status_code == 404


def test_ask_validation(client):
    assert client.post("/api/ask", json={"question": ""}).status_code == 422


def test_deepseek_without_key(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(ProviderError):
        make_provider("deepseek")


def test_deepseek_defaults(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", SECRET)
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)
    p = make_provider("deepseek")
    assert p.base_url == "https://api.deepseek.com" and p.model == "deepseek-chat"
    assert SECRET not in repr(p)


def test_openai_compatible_parsing_and_key_hygiene(monkeypatch):
    sent = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        sent.update(url=url, body=json, headers=headers)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "sales_summary",
                                        "arguments": '{"date_from":"2026-11-30","date_to":"2026-11-30"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 321, "completion_tokens": 12},
            },
        )

    monkeypatch.setattr(providers.httpx, "post", fake_post)
    p = OpenAICompatibleProvider(name="t", base_url="https://example.invalid/", model="m", api_key=SECRET)
    reply = p.complete([{"role": "user", "content": "hi"}], [])
    assert sent["url"] == "https://example.invalid/chat/completions"
    assert sent["body"]["model"] == "m" and sent["body"]["tool_choice"] == "auto"
    assert reply.tool_calls[0].name == "sales_summary" and reply.prompt_tokens == 321


def test_http_error_does_not_leak_key(monkeypatch):
    monkeypatch.setattr(providers.httpx, "post", lambda *a, **k: httpx.Response(401, text=f"invalid key {SECRET}"))
    p = OpenAICompatibleProvider(name="t", base_url="https://example.invalid", model="m", api_key=SECRET)
    with pytest.raises(ProviderError) as exc:
        p.complete([], [])
    assert SECRET not in str(exc.value) and "401" in str(exc.value)


def test_web_returns_503_without_key(settings, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    c = TestClient(create_app(settings, "deepseek"))
    assert c.post("/api/ask", json={"question": "昨天销售额"}).status_code == 503
