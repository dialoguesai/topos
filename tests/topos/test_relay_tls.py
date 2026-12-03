import asyncio
import ssl
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

from topos.config.settings import Settings, settings
from topos.control_plane_client import ControlPlaneClient
from topos.sync.client import SyncClient


def _cert(name, issuer=None, *, expired=False):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer[0].subject if issuer else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=3))
        .not_valid_after(now + timedelta(days=-1 if expired else 1))
        .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    if issuer:
        certificate = certificate.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer[1].public_key()), critical=False
        ).add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False
        ).add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
    else:
        certificate = certificate.add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True
        )
    return certificate.sign(issuer[1] if issuer else key, hashes.SHA256()), key


def _client(kind, url):
    async def handle(_):
        return None

    if kind == "engine":
        return ControlPlaneClient(url, "fixture-credential", handle, verify_ssl=False)
    return SyncClient(url, "fixture-credential", "fixture-user", "fixture-data", handle, verify_ssl=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["engine", "sync"])
@pytest.mark.parametrize("result", ["trusted", "expired", "untrusted", "hostname"])
async def test_relay_verifies_tls_even_with_legacy_bypass(kind, result, tmp_path, monkeypatch):
    root = _cert("Relay Fixture CA")
    issuer = _cert("Other Fixture CA") if result == "untrusted" else root
    name = "other.example" if result == "hostname" else "localhost"
    server_cert, server_key = _cert(name, issuer, expired=result == "expired")
    ca_path, cert_path, key_path = (tmp_path / name for name in ("ca.pem", "cert.pem", "key.pem"))
    ca_path.write_bytes(root[0].public_bytes(serialization.Encoding.PEM))
    cert_path.write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(server_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    monkeypatch.setattr(settings, "control_plane_ca_file", str(ca_path))
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert_path, key_path)
    received = []

    async def handler(ws):
        received.append(ws.request.headers.get("Authorization"))
        await ws.wait_closed()

    async with serve(handler, "127.0.0.1", 0, ssl=server_tls) as server:
        port = server.sockets[0].getsockname()[1]
        client = _client(kind, f"wss://localhost:{port}/ws/{kind}")
        task = asyncio.create_task(client._run())
        try:
            if result == "trusted":
                assert await client.wait_until_connected(timeout_s=2)
                assert received == ["Bearer fixture-credential"]
            else:
                async with asyncio.timeout(2):
                    while client.get_connection_status()["last_failure_category"] == "none":
                        await asyncio.sleep(0.01)
                assert client.get_connection_status()["last_failure_category"] == "ssl"
                assert received == []
        finally:
            await client.stop()
            await task


@pytest.mark.asyncio
async def test_local_relay_does_not_forward_credentials_on_cross_origin_redirect():
    received = []

    async def target(ws):
        received.append(ws.request.headers.get("Authorization"))

    async with serve(target, "127.0.0.1", 0) as target_server:
        destination = target_server.sockets[0].getsockname()[1]

        def redirect(_connection, _request):
            return Response(307, "Temporary Redirect", Headers({"Location": f"ws://127.0.0.1:{destination}/"}))

        async with serve(target, "127.0.0.1", 0, process_request=redirect) as server:
            source = server.sockets[0].getsockname()[1]
            client = _client("sync", f"ws://127.0.0.1:{source}/ws/sync")
            client.start()
            try:
                async with asyncio.timeout(2):
                    while client.get_connection_status()["last_failure_category"] == "none":
                        await asyncio.sleep(0.01)
                assert "cross-origin" in client.get_connection_status()["last_failure_reason"]
                assert received == []
            finally:
                await client.stop()


def test_cleartext_relay_is_only_available_on_loopback():
    from topos.core.relay_transport import relay_connection_options

    assert relay_connection_options("ws://[::1]/", ca_file=None) == {"ssl": None, "proxy": None}
    with pytest.raises(ssl.SSLError, match="require wss"):
        relay_connection_options("ws://relay.example/", ca_file=None)


@pytest.mark.parametrize("field", ["topos_control_plane_url", "topos_sync_url"])
@pytest.mark.parametrize("scheme", ["http", "ws"])
def test_node_refuses_cleartext_remote_configuration_before_startup(field, scheme):
    with pytest.raises(ValidationError, match="endpoints require TLS"):
        Settings(**{field: f"{scheme}://relay.example/"})
    value = f"{scheme}://127.0.0.1/"
    assert getattr(Settings(**{field: value}), field) == value
