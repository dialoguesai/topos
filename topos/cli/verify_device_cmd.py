"""Re-verify the node already bound to a Topos without showing either key."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import click
import httpx

from topos.cli import pair_cmd

STAGE_FILENAME = "device-verification.json"
KEY_FORMAT = re.compile(r"tpn_[0-9a-f]{40}")
RETRY_COPY = "Could not confirm verification. Run `topos-node verify-device` again to resume safely."


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _control_plane_url() -> str:
    url = pair_cmd._cp_http_base()
    address = urlsplit(url)
    secure = address.scheme == "https" or (
        address.scheme == "http" and address.hostname in {"localhost", "127.0.0.1", "::1"}
    )
    if not secure or not address.hostname or address.username is not None or address.query or address.fragment:
        raise click.ClickException("Device verification needs an HTTPS control plane.")
    return url


@contextmanager
def _stage_lock(path: Path):
    try:
        import fcntl
    except ImportError as exc:
        raise click.ClickException("Device verification requires a filesystem with private file locking.") from exc
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise click.ClickException("A device verification is already running.") from exc
        yield
    finally:
        os.close(descriptor)


def _read_stage(path: Path) -> dict | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, encoding="utf-8") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise click.ClickException("The local verification file must be private to this account.")
        try:
            record = json.load(source)
        except ValueError as exc:
            raise click.ClickException("The local verification file could not be read.") from exc
        if not isinstance(record, dict):
            raise click.ClickException("The local verification file could not be read.")
        return record


def _write_stage(path: Path, record: dict) -> None:
    from topos.cli.commands import _replace_private_text

    _replace_private_text(path, json.dumps(record))


def _local_id() -> str | None:
    try:
        from topos.cli.status_cmd import _database_path, _read_only

        path = _database_path()
        database = _read_only(path) if path else None
        if database is None:
            return None
        try:
            row = database.execute("SELECT value FROM engine_config WHERE key = 'topos_id'").fetchone()
            return str(row[0]) if row and row[0] else None
        finally:
            database.close()
    except Exception:
        return None


def _await_key(http: httpx.Client, path: Path, record: dict) -> None:
    click.echo(f"Open {record['verification_url']} on a trusted signed-in device.")
    click.echo(f"Approve this code for your existing Topos → {record['user_code']}")
    interval = max(1, int(record["interval"]))
    expires = pair_cmd._parse_iso(record["expires_at"])
    while expires is not None and pair_cmd._now() < expires:
        time.sleep(interval)
        response = http.post("/v1/topos/device-pairing/poll", json={"device_code": record["device_code"]})
        if response.status_code == 429:
            interval += pair_cmd.SLOW_DOWN_STEP
            continue
        if response.status_code in {404, 409}:
            path.unlink()
            raise click.ClickException("The verification expired or the binding changed. Start again from the paired Mac.")
        if response.status_code != 200:
            raise click.ClickException(RETRY_COPY)
        result = response.json()
        if result.get("status") == "pending":
            continue
        if result.get("status") == "denied":
            path.unlink()
            raise click.ClickException("Verification was declined.")
        key = result.get("topos_key")
        if not isinstance(key, str) or not KEY_FORMAT.fullmatch(key) or result.get("topos_id") != record["topos_id"]:
            path.unlink()
            raise click.ClickException("No new key was received. Run verification again to get a new code.")
        record["pending_key"] = key
        _write_stage(path, record)
        return
    path.unlink()
    raise click.ClickException("The verification code expired. Run the command again for a new code.")


@click.command("verify-device")
@click.option("--topos-id", help="Select the existing Topos on this Mac if its local ID cannot be read.")
def verify_device_command(topos_id: str | None) -> None:
    """Verify this existing Topos connection for lost-device revocation."""
    from topos.cli.commands import _read_env_file_key, _save_topos_key, _user_env_path

    path = pair_cmd.topos_dir() / STAGE_FILENAME
    env = _user_env_path()
    try:
        with _stage_lock(path):
            control_plane = _control_plane_url()
            old = _read_env_file_key(env)
            if not old:
                raise click.ClickException("This computer needs its existing Topos key saved before verification.")
            record = _read_stage(path)
            expires = pair_cmd._parse_iso(record.get("expires_at")) if record else None
            if not record or (not record.get("pending_key") and expires and pair_cmd._now() >= expires):
                current_pairing = pair_cmd.read_pairing() or {}
                target = (topos_id or _local_id() or current_pairing.get("topos_id") or "").strip()
                if not target:
                    raise click.ClickException("Could not identify this Mac's Topos. Supply its ID from your signed-in workspace.")
                record = pair_cmd.start_pairing(client_name="cli", mode="verify", topos_id=target, existing_key=old)
                record["predecessor_digest"] = _hash(old)
                record["env_path"] = str(env.resolve())
                record["control_plane"] = control_plane
                _write_stage(path, record)
            if record.get("env_path") != str(env.resolve()) or (topos_id and topos_id != record.get("topos_id")):
                raise click.ClickException("This verification belongs to a different local profile. Select that profile first.")
            if record.get("control_plane") != control_plane:
                raise click.ClickException("Use the original control plane to resume this verification.")
            if _hash(old) != record.get("predecessor_digest") and old != record.get("pending_key"):
                raise click.ClickException("The local credential changed. Resolve the active profile before resuming.")
            with pair_cmd._http_client() as http:
                if not record.get("pending_key"):
                    _await_key(http, path, record)
                successor = record["pending_key"]
                if not isinstance(successor, str) or not KEY_FORMAT.fullmatch(successor):
                    raise click.ClickException("The staged verification key could not be read.")
                response = http.post(
                    "/v1/topos/device-pairing/verify-commit",
                    json={"device_code": record["device_code"]},
                    headers={"Authorization": f"Bearer {successor}"},
                )
                if response.status_code == 409:
                    if response.json().get("detail") == "pending_deliveries":
                        raise click.ClickException("Let the Mac finish receiving its queued saves, then run verification again.")
                    path.unlink()
                    raise click.ClickException("The binding could not be verified. The local credential was kept.")
                if response.status_code != 204:
                    raise click.ClickException(RETRY_COPY)
            if _read_env_file_key(env) not in {old, successor}:
                raise click.ClickException("The local credential changed during verification. Resolve the active profile before resuming.")
            _save_topos_key(successor, env_path=env, atomic=True)
            path.unlink()
    except (OSError, httpx.HTTPError, ValueError) as exc:
        raise click.ClickException(RETRY_COPY) from exc
    click.echo("This Topos is verified for lost-device revocation. Restart the Topos node to use the new credential.")
