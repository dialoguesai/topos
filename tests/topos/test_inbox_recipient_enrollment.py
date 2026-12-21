import base64
import stat

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from topos.ingestion.inbox_crypto import (
    ENV_INBOX_PRIVATE_KEY,
    INBOX_RECIPIENT_KEY_FILE,
    provision_inbox_recipient_public_key,
)
from topos.storage.db import paths
from topos.engine import registration


def test_first_start_persists_one_private_profile_key(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_INBOX_PRIVATE_KEY, raising=False)
    monkeypatch.setattr(paths, "active_base", lambda: tmp_path)

    public_key = provision_inbox_recipient_public_key()
    key_file = tmp_path / INBOX_RECIPIENT_KEY_FILE
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    stored = X25519PrivateKey.from_private_bytes(key_file.read_bytes())
    assert base64.b64decode(public_key) == stored.public_key().public_bytes_raw()
    assert provision_inbox_recipient_public_key() == public_key


def test_install_upgrade_keeps_an_existing_configured_private_key(tmp_path, monkeypatch):
    private = X25519PrivateKey.generate()
    monkeypatch.setenv(ENV_INBOX_PRIVATE_KEY, base64.b64encode(private.private_bytes_raw()).decode())
    monkeypatch.setattr(paths, "active_base", lambda: tmp_path)

    assert base64.b64decode(provision_inbox_recipient_public_key()) == private.public_key().public_bytes_raw()
    assert not (tmp_path / INBOX_RECIPIENT_KEY_FILE).exists()


def test_native_register_frame_contains_the_public_component_only(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_INBOX_PRIVATE_KEY, raising=False)
    monkeypatch.setattr(paths, "active_base", lambda: tmp_path)
    monkeypatch.setattr(registration.settings, "topos_database_mode", "local")
    monkeypatch.setattr(registration.settings, "hosted_pool_lease_enabled", False)
    monkeypatch.setattr(registration, "build_engine_capabilities", lambda: {})
    monkeypatch.setattr(registration, "_with_presence", lambda payload: payload)

    frame = registration.build_engine_register_message()
    private = (tmp_path / INBOX_RECIPIENT_KEY_FILE).read_bytes()
    assert frame["payload"]["offline_inbox_recipient_pubkey"] == provision_inbox_recipient_public_key()
    assert base64.b64encode(private).decode() not in repr(frame)
