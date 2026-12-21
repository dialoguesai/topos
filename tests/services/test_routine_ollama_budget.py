"""Non-stream local routine generations can use time left from model admission."""

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from topos.principal import Principal, reset_principal, set_principal
from topos.services.llm import openai as llm

ROUTINE = Principal(cls="owner_automation", channel="cp_relay", client_id="routine_executor")


@pytest.mark.parametrize(("principal", "elapsed", "expected"), [
    (ROUTINE, 0, 600),
    (ROUTINE, 450, 450),
    (ROUTINE, 600, 300),
    (ROUTINE, 901, 0),
    (None, 0, None),
    (Principal(cls="third_party", channel="cp_relay", client_id="routine_executor"), 0, None),
    (Principal(cls="owner_automation", channel="cp_relay", client_id="other"), 0, None),
])
def test_generation_budget(principal, elapsed, expected):
    token = set_principal(principal)
    try:
        assert llm._routine_generation_budget(300, elapsed) == expected
    finally:
        reset_principal(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["delayed_success", "stall", "think_retry"])
async def test_admitted_routine_uses_one_deadline(monkeypatch, outcome):
    calls = []
    original_client = httpx.AsyncClient

    async def provider(request):
        calls.append(request.extensions["timeout"].copy())
        if outcome == "think_retry" and len(calls) == 1:
            await asyncio.sleep(.12)
            return httpx.Response(400, text="disabling thinking is not supported")
        if outcome == "stall":
            await asyncio.Future()
        # Longer than the original .1s budget. On retry this would succeed if
        # the second POST wrongly reset the .2s deadline.
        await asyncio.sleep(.12)
        return httpx.Response(200, json={"response": "ok"})

    @asynccontextmanager
    async def admitted(body, **kwargs):
        yield body

    def client(**kwargs):
        return original_client(transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setattr(llm, "_ensure_ollama_running", lambda base: None)
    monkeypatch.setattr(llm.local_serving, "request_async", admitted)
    monkeypatch.setattr(llm.httpx, "AsyncClient", client)
    monkeypatch.setattr(llm, "_ollama_generate_timeout", lambda: httpx.Timeout(.1, connect=.03))
    token = set_principal(ROUTINE)
    try:
        if outcome != "delayed_success":
            with pytest.raises(llm.HTTPException, match="Ollama did not answer") as exc:
                await asyncio.wait_for(llm._ollama_generate({"prompt": "test"}), timeout=2)
            assert exc.value.status_code == 502
        else:
            result = await llm._ollama_generate({"prompt": "test"})
            assert result["output"] == "ok"
        assert len(calls) == (2 if outcome == "think_retry" else 1)
        assert calls[0]["read"] == pytest.approx(.2)
        assert calls[0]["connect"] == .03
    finally:
        reset_principal(token)
