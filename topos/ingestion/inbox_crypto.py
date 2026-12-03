"""Decrypt Usage Inbox payloads on the Topos engine."""

from __future__ import annotations

import base64
import json
import os
import stat
import tempfile
from typing import Any, Dict, List, Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

HKDF_INFO = b"topos-usage-inbox-v1"
ENV_INBOX_PRIVATE_KEY = "TOPOS_USAGE_INBOX_PRIVATE_KEY_B64"
INBOX_RECIPIENT_KEY_FILE = "offline-inbox.key"


def _load_private_key() -> Optional[X25519PrivateKey]:
    raw_b64 = str(os.environ.get(ENV_INBOX_PRIVATE_KEY) or "").strip()
    if not raw_b64:
        from ..storage.db.paths import active_base

        path = active_base() / INBOX_RECIPIENT_KEY_FILE
        try:
            handle = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            return None
        with os.fdopen(handle, "rb") as key_file:
            info = os.fstat(key_file.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
                raise ValueError("Offline Inbox key file must be private and owned by the node user")
            raw = key_file.read(33)
        return X25519PrivateKey.from_private_bytes(raw)
    raw = base64.b64decode(raw_b64, validate=True)
    if len(raw) != 32:
        raise ValueError("TOPOS_USAGE_INBOX_PRIVATE_KEY_B64 must decode to 32 bytes")
    return X25519PrivateKey.from_private_bytes(raw)


def provision_inbox_recipient_public_key() -> str:
    """Persist a profile-local private key and return only its public component."""
    key = _load_private_key()
    if key is None:
        from pathlib import Path

        from ..storage.db.paths import active_base

        base = active_base()
        candidate = X25519PrivateKey.generate()
        fd, temporary_name = tempfile.mkstemp(prefix=".offline-inbox-", dir=base)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as key_file:
                key_file.write(candidate.private_bytes_raw())
                key_file.flush()
                os.fsync(key_file.fileno())
            try:
                os.link(temporary, base / INBOX_RECIPIENT_KEY_FILE)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
        key = _load_private_key()
        if key is None:
            raise OSError("Offline Inbox key could not be persisted")
    return base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii")


def decrypt_inbox_records_if_needed(records: List[Any]) -> List[Dict[str, Any]]:
    if not records or not isinstance(records[0], dict):
        return records  # type: ignore[return-value]
    wrapper = records[0]
    if not wrapper.get("_inbox_encrypted"):
        return records  # type: ignore[return-value]
    private_key = _load_private_key()
    if private_key is None:
        raise ValueError("encrypted inbox write requires this node's Offline Inbox private key")
    ephemeral_pubkey = base64.b64decode(str(wrapper.get("ephemeral_pubkey") or ""))
    nonce = base64.b64decode(str(wrapper.get("nonce") or ""))
    ciphertext = base64.b64decode(str(wrapper.get("ciphertext") or ""))
    sender_public = X25519PublicKey.from_public_bytes(ephemeral_pubkey)
    shared = private_key.exchange(sender_public)
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=HKDF_INFO,
    ).derive(shared)
    plaintext = ChaCha20Poly1305(key).decrypt(nonce, ciphertext, None)
    decoded = json.loads(plaintext.decode("utf-8"))
    if not isinstance(decoded, list):
        raise ValueError("decrypted inbox payload must be a list")
    return decoded
