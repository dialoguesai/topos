"""A closed owner-only bridge to the separate local Moments service.

The sidecar still reads Topos using its own revocable app grant. Its process
secret stays on the Mac. A caller cannot choose a URL, file, or port.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
from pathlib import Path

import httpx

from .registry import handles


def bridge_descriptor() -> dict:
    path = Path(os.environ.get('TOPOS_MOMENTS_BRIDGE_FILE') or '~/.moments/mobile-bridge.json').expanduser()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('private descriptor required')
    data = json.loads(path.read_text())
    if not isinstance(data.get('port'), int) or not 1024 <= data['port'] <= 65535:
        raise ValueError('invalid port')
    if not isinstance(data.get('token'), str) or len(data['token']) < 32:
        raise ValueError('invalid token')
    return data


@handles('moments_request', owner_only=True)
async def handle_moments_request(message):
    from ...principal import OWNER_APP, current_principal
    from ...config.settings import settings

    def fail(code, detail):
        return {'id': message.get('id'), 'status': 'error', 'http_status': code, 'error': detail}

    # The registry enforces this too; keep the boundary on direct invocation.
    principal = current_principal()
    if not principal or principal.cls != OWNER_APP or principal.channel != 'cp_relay':
        return fail(403, 'Moments requires the signed-in owner app.')
    body = message.get('payload')
    if not isinstance(body, dict) or body.get('operation') not in {'start', 'poll', 'cancel', 'close'}:
        return fail(400, 'Invalid Moments request.')
    if len(json.dumps(body).encode()) > 16000:
        return fail(413, 'Moments request too large.')
    expected = hashlib.sha256((settings.topos_key or '').encode()).hexdigest()
    if not settings.topos_key or not secrets.compare_digest(str(body.get('engine_fingerprint', '')), expected):
        return fail(409, 'Moments is connected to a different Topos.')
    try:
        descriptor = bridge_descriptor()
    except (OSError, ValueError, TypeError):
        return fail(503, 'Start Moments on your Mac to use it here.')
    if not secrets.compare_digest(str(descriptor.get('engine_fingerprint', '')), expected):
        return fail(409, 'Moments is connected to a different Topos.')
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False, follow_redirects=False) as client:
            response = await client.post(f"http://127.0.0.1:{descriptor['port']}/api/mobile", json=body,
                                         headers={'x-moments-mobile-token': descriptor['token']})
        if response.status_code != 200:
            value = response.json()
            detail = value.get('detail')
            return fail(response.status_code, detail if isinstance(detail, str) else 'Moments could not accept this request.')
        if len(response.content) > 2_100_000:
            return fail(502, 'This Moments result is too large. Try a smaller selection.')
        value = response.json()
        for event in value.get('events', []):
            result = event.get('result')
            if isinstance(result, dict) and '_originals' in result:
                from .common import run_db_read
                from ...query.moments_originals import read_originals
                references = result.pop('_originals')
                result['evidence'] = await run_db_read(lambda conn: read_originals(conn, references))
        # Never truncate an original to meet transport limits: report an explicit error instead.
        if len(json.dumps(value).encode()) > 2_100_000:
            return fail(413, 'This original is too large to open on the phone.')
        return {'id': message.get('id'), 'status': 'ok', 'payload': value}
    except (httpx.HTTPError, ValueError):
        return fail(503, 'Moments is not responding on your Mac. Open Moments and try again.')
