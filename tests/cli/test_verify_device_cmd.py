from __future__ import annotations

import stat
from pathlib import Path
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from click.testing import CliRunner

from topos.cli import commands, pair_cmd, verify_device_cmd

OLD = "legacy-" + "a" * 40
NEW = "tpn_" + "b" * 40
DEVICE = "fixture-device-code-123"
TOPOS = "topos_" + "c" * 32


def setup_path(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    commands._save_topos_key(OLD, env_path=env)
    monkeypatch.setattr(commands, "_user_env_path", lambda: env)
    monkeypatch.setattr(pair_cmd, "topos_dir", lambda: tmp_path)
    monkeypatch.setattr(pair_cmd, "node_install_id", lambda: "00000000-0000-0000-0000-000000000042")
    monkeypatch.setattr(pair_cmd, "_cp_http_base", lambda: "https://fixture.invalid")
    monkeypatch.setattr(verify_device_cmd, "_local_id", lambda: TOPOS)
    monkeypatch.setattr(verify_device_cmd.time, "sleep", lambda _: None)
    return env


def test_private_stage_survives_a_lost_commit_response(tmp_path, monkeypatch):
    env = setup_path(tmp_path, monkeypatch)
    stage = tmp_path / verify_device_cmd.STAGE_FILENAME
    attempts = []

    def respond(request: httpx.Request):
        selected = str(request.url.path).split("/")[-1]
        attempts.append(selected)
        if selected == "start":
            assert request.headers["authorization"] == f"Bearer {OLD}"
            assert b'"mode":"verify"' in request.content
            assert OLD.encode() not in request.content
            return httpx.Response(200, json={
                "device_code": DEVICE, "user_code": "WDMJ-JMHT", "verification_url": "https://fixture.invalid/pair",
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(), "interval": 1,
            })
        if selected == "poll":
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"status": "approved", "topos_key": NEW, "topos_id": TOPOS})
        assert selected == "verify-commit"
        assert request.headers["authorization"] == f"Bearer {NEW}"
        assert DEVICE.encode() in request.content and NEW.encode() not in request.content
        assert stat.S_IMODE(stage.stat().st_mode) == 0o600
        assert commands._read_env_file_key(env) == OLD
        if attempts.count("verify-commit") == 1:
            raise httpx.ReadTimeout("synthetic commit response lost")
        return httpx.Response(204)

    monkeypatch.setattr(pair_cmd, "_transport", httpx.MockTransport(respond))
    runner = CliRunner()
    interrupted = runner.invoke(verify_device_cmd.verify_device_command)
    assert interrupted.exit_code and "again to resume" in interrupted.output
    assert commands._read_env_file_key(env) == OLD and stage.exists()
    assert OLD not in interrupted.output and NEW not in interrupted.output and DEVICE not in interrupted.output

    completed = runner.invoke(verify_device_cmd.verify_device_command)
    assert completed.exit_code == 0, completed.output
    assert attempts == ["start", "poll", "verify-commit", "verify-commit"]
    assert commands._read_env_file_key(env) == NEW and not stage.exists()
    assert OLD not in completed.output and NEW not in completed.output and DEVICE not in completed.output


def test_staged_candidate_cannot_overwrite_a_changed_profile(tmp_path, monkeypatch):
    env = setup_path(tmp_path, monkeypatch)
    stage = tmp_path / verify_device_cmd.STAGE_FILENAME
    verify_device_cmd._write_stage(stage, {
        "env_path": str(env.resolve()), "pending_key": NEW, "predecessor_digest": verify_device_cmd._hash(OLD),
        "device_code": DEVICE, "topos_id": TOPOS, "control_plane": "https://fixture.invalid",
    })
    unrelated = "unrelated-" + "d" * 40
    commands._save_topos_key(unrelated, env_path=env)
    rejected = CliRunner().invoke(verify_device_cmd.verify_device_command)
    assert rejected.exit_code and "local credential changed" in rejected.output
    assert commands._read_env_file_key(env) == unrelated and stage.exists()


def test_local_write_failure_preserves_settings_and_confirmed_successor(tmp_path, monkeypatch):
    env = setup_path(tmp_path, monkeypatch)
    env.write_text(f"TOPOS_KEY={OLD}\nTOPOS_LOG_LEVEL=INFO\n")
    stage = tmp_path / verify_device_cmd.STAGE_FILENAME
    verify_device_cmd._write_stage(stage, {
        "env_path": str(env.resolve()), "pending_key": NEW, "predecessor_digest": verify_device_cmd._hash(OLD),
        "device_code": DEVICE, "topos_id": TOPOS, "control_plane": "https://fixture.invalid",
    })
    monkeypatch.setattr(pair_cmd, "_transport", httpx.MockTransport(lambda _: httpx.Response(204)))
    replace = commands.os.replace

    def fail_replace(source, target):
        if Path(target) == env:
            raise OSError("synthetic disk failure")
        return replace(source, target)

    monkeypatch.setattr(commands.os, "replace", fail_replace)
    runner = CliRunner()
    interrupted = runner.invoke(verify_device_cmd.verify_device_command)
    assert interrupted.exit_code and "again to resume" in interrupted.output
    assert env.read_text() == f"TOPOS_KEY={OLD}\nTOPOS_LOG_LEVEL=INFO\n" and stage.exists()
    monkeypatch.setattr(commands.os, "replace", replace)
    resumed = runner.invoke(verify_device_cmd.verify_device_command)
    assert resumed.exit_code == 0
    assert env.read_text() == f"TOPOS_KEY={NEW}\nTOPOS_LOG_LEVEL=INFO\n" and not stage.exists()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_shipped_command_reads_the_configured_control_plane_from_the_env_file(tmp_path, monkeypatch):
    cp_http_base = pair_cmd._cp_http_base
    env = setup_path(tmp_path, monkeypatch)
    env.write_text(f"TOPOS_KEY={OLD}\nTOPOS_CONTROL_PLANE_URL=https://private-fixture.invalid\n")
    monkeypatch.setattr(pair_cmd, "_cp_http_base", cp_http_base)
    seen = []

    def record(request):
        seen.append(request.url.host)
        return httpx.Response(404)

    monkeypatch.setattr(pair_cmd, "_transport", httpx.MockTransport(record))
    invoked = CliRunner().invoke(commands.main, ["verify-device"], env={
        "TOPOS_CONTROL_PLANE_URL": None, "TOPOS_KEY": None,
    })
    assert invoked.exit_code and "not enabled on this control plane" in invoked.output
    assert seen == ["private-fixture.invalid"]


def test_other_control_planes_cannot_receive_a_staged_candidate(tmp_path, monkeypatch):
    env = setup_path(tmp_path, monkeypatch)
    stage = tmp_path / verify_device_cmd.STAGE_FILENAME
    verify_device_cmd._write_stage(stage, {
        "env_path": str(env.resolve()), "pending_key": NEW, "predecessor_digest": verify_device_cmd._hash(OLD),
        "device_code": DEVICE, "topos_id": TOPOS, "control_plane": "https://fixture.invalid",
    })
    def unexpected_request(_request):
        pytest.fail("verification credentials left the original control plane")

    monkeypatch.setattr(pair_cmd, "_transport", httpx.MockTransport(unexpected_request))
    runner = CliRunner()
    monkeypatch.setattr(pair_cmd, "_cp_http_base", lambda: "http://different-fixture.invalid")
    cleartext = runner.invoke(verify_device_cmd.verify_device_command)
    assert cleartext.exit_code and "needs an HTTPS" in cleartext.output
    monkeypatch.setattr(pair_cmd, "_cp_http_base", lambda: "https://different-fixture.invalid")
    changed = runner.invoke(verify_device_cmd.verify_device_command)
    assert changed.exit_code and "Use the original control plane" in changed.output
    assert commands._read_env_file_key(env) == OLD and stage.exists()
