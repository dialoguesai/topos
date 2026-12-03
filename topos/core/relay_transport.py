"""Authenticated WebSocket transport shared by the engine and sync clients."""

import ipaddress
import ssl
from typing import Any

import certifi
from websockets.asyncio.client import connect as WebSocketConnect
from websockets.exceptions import SecurityError
from websockets.uri import parse_uri


def is_loopback_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def relay_connection_options(url: str, *, ca_file: str | None) -> dict[str, Any]:
    uri = parse_uri(url)
    if uri.secure:
        context = ssl.create_default_context(cafile=certifi.where())
        if ca_file:
            context.load_verify_locations(cafile=ca_file)
        return {"ssl": context}

    if not is_loopback_host(uri.host):
        raise ssl.SSLError("Remote TOPOS relay connections require wss://.")
    # Never send a local development connection through an environment proxy.
    return {"ssl": None, "proxy": None}


class RelayConnect(WebSocketConnect):
    def process_redirect(self, exc: Exception) -> Exception | str:
        target = super().process_redirect(exc)
        if isinstance(target, str):
            old = parse_uri(self.uri)
            new = parse_uri(target)
            # websockets retains additional_headers, including our bearer token.
            if (old.secure, old.host, old.port) != (new.secure, new.host, new.port):
                return SecurityError("TOPOS relay credentials cannot follow a cross-origin redirect.")
        return target
