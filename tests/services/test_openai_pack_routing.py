import json

import httpx
import pytest

from topos.core.api_models import GenerationRequest
from topos.openai_client import OpenAIClient
from topos.services.llm import openai as service


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["gpt-5.4-mini", "gpt-4o-mini", None])
async def test_generation_sends_pack_model_and_reports_upstream_model(monkeypatch, model):
    monkeypatch.setattr(service.settings, "enable_llm", True)
    monkeypatch.setattr(service.settings, "openai_api_key", "test")
    monkeypatch.setattr(service.settings, "openai_model", "gpt-4o-mini")
    monkeypatch.setattr(service.state, "get_engine_mode", lambda: "full")
    monkeypatch.setattr(service.state, "openai_client", OpenAIClient(api_key="test"))
    outgoing = []
    served = "provider-reported-snapshot"

    def complete(request):
        outgoing.append(json.loads(request.content))
        return httpx.Response(200, json={
            "model": served,
            "choices": [{"message": {"content": "42"}}],
            "usage": {"completion_tokens": 1},
        })

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(complete), **kw))
    request = GenerationRequest(provider="platform", model=model, prompt="17 plus 25?",
                                max_tokens=8000, temperature=0.2, effort="low")
    result = await service.OpenAILLMService().generate(request.model_dump())
    assert result["model"] == served
    assert result["output"] == "42"
    body, = outgoing
    assert body["model"] == (model or "gpt-4o-mini")
    if model == "gpt-5.4-mini":
        assert body["max_completion_tokens"] == 8000
        assert body["reasoning_effort"] == "low"
        assert "max_tokens" not in body and "temperature" not in body
    else:
        assert body["max_tokens"] == 8000
        assert body["temperature"] == 0.2
        assert "reasoning_effort" not in body
