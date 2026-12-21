import hashlib
import json
from unittest.mock import patch

import httpx
import pytest

from topos.core.handlers import HANDLERS, OWNER_ONLY_MESSAGE_TYPES
from topos.core.handlers.moments import handle_moments_request
from topos.principal import Principal, set_principal, reset_principal
from topos.config.settings import settings

KEY = 'synthetic-moments-node'
FP = hashlib.sha256(KEY.encode()).hexdigest()


@pytest.fixture
def configured(tmp_path, monkeypatch):
    descriptor = tmp_path / 'bridge.json'
    descriptor.write_text(json.dumps({'port': 8792, 'token': 't' * 40, 'engine_fingerprint': FP}))
    descriptor.chmod(0o600)
    monkeypatch.setenv('TOPOS_MOMENTS_BRIDGE_FILE', str(descriptor))
    monkeypatch.setattr(settings, 'topos_key', KEY)
    return descriptor


async def invoke(payload, cls='owner_app', channel='cp_relay'):
    scope = set_principal(Principal(cls=cls, channel=channel, acting_user='owner'))
    try:
        return await handle_moments_request({'id': 'request', 'payload': payload})
    finally:
        reset_principal(scope)


def test_registered_owner_only():
    assert 'moments_request' in OWNER_ONLY_MESSAGE_TYPES
    assert HANDLERS['moments_request'] is handle_moments_request


@pytest.mark.asyncio
async def test_owner_bridge_stays_on_fixed_loopback(configured):
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'job_id': 'synthetic-job'})
    original = httpx.AsyncClient
    with patch('topos.core.handlers.moments.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(handler), **kw)):
        result = await invoke({'operation': 'start', 'engine_fingerprint': FP})
    assert result['status'] == 'ok'
    assert str(seen[0].url) == 'http://127.0.0.1:8792/api/mobile'
    assert seen[0].headers['x-moments-mobile-token'] == 't' * 40
    assert 'token' not in str(result)


@pytest.mark.asyncio
async def test_agent_unstamped_and_wrong_node_refused(configured):
    body = {'operation': 'start', 'engine_fingerprint': FP}
    for cls in ('third_party', 'owner_agent', 'cp_relay'):
        assert (await invoke(body, cls))['http_status'] == 403
    assert (await invoke(body, channel='local_http'))['http_status'] == 403
    assert (await invoke({**body, 'engine_fingerprint': 'wrong'}))['http_status'] == 409


@pytest.mark.asyncio
async def test_nonprivate_or_missing_descriptor_refused(configured):
    body = {'operation': 'start', 'engine_fingerprint': FP}
    configured.chmod(0o644)
    assert (await invoke(body))['http_status'] == 503
    configured.unlink()
    assert (await invoke(body))['http_status'] == 503

@pytest.mark.asyncio
async def test_originals_resolved_only_inside_owner_bridge(configured):
    original = 'A complete source record\n' * 80
    def handler(request):
        return httpx.Response(200, json={'done': True, 'cursor': 1, 'events': [{'result': {'candidate_id': 'c', '_originals': {'fact_ids': ['fact'], 'records': []}}}]})
    async def read(run):
        return [{'source': 'journal', 'content': original, 'complete': True}]
    client = httpx.AsyncClient
    with patch('topos.core.handlers.moments.httpx.AsyncClient', side_effect=lambda **kw: client(transport=httpx.MockTransport(handler), **kw)), patch('topos.core.handlers.common.run_db_read', side_effect=read):
        result = await invoke({'operation': 'poll', 'engine_fingerprint': FP})
        denied = await invoke({'operation': 'poll', 'engine_fingerprint': FP}, cls='owner_agent')
    shown = result['payload']['events'][0]['result']
    assert '_originals' not in shown
    assert shown['evidence'][0]['content'] == original
    assert denied['http_status'] == 403
