"""Shell contract endpoints.

Everything a menu-bar/tray shell (the pystray tray, the future Swift macOS
shell, the Windows shell) needs to supervise this node lives here, so shells
stay dumb renderers: identity + version for attach-don't-double-start, the
log file location for a "Show Logs" action, and cached update state with a
localhost-only trigger to apply an update.

Polling reads cached state. A manual check explicitly refreshes it from PyPI
off the event loop, without waiting for the six-hour runtime monitor.
"""

from __future__ import annotations

import asyncio
import os
import threading
from time import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Request

from .. import local_serving
from ..core import state
from ..core.logging import get_log_file_path
from ..runtime_update import (
    DEFAULT_PACKAGE_NAME,
    UpdateCheckError,
    _set_update_info,
    apply_package_update,
    check_for_update,
    get_runtime_version,
    get_update_info,
)

router = APIRouter(prefix="/v1/shell", tags=["shell"])

_STARTED_AT = time()

_apply_lock = threading.Lock()
_apply_state: dict[str, object] = {"applying": False, "last_result": None}


def _control_plane_state(status: Optional[dict]) -> str:
    """`topos-node status`'s word for the control-plane link (CONTRACTS §4).

    Derived from ``ControlPlaneClient.get_connection_status()``: a rejected key
    is the ``auth`` failure category whatever the backoff state says, since
    that is the one a human must fix by pairing again rather than by waiting.
    """
    if not status:
        from ..config.settings import settings

        # No client at all because no account is connected: a state, not an unknown.
        return "local_only" if settings.local_only else "unknown"
    if status.get("connected") or status.get("state") == "connected":
        return "connected"
    if status.get("last_failure_category") == "auth":
        return "rejected"
    if status.get("state") == "degraded":
        return "degraded"
    return "offline"


def _db_connection():
    """The node's connection, or None — status must answer even without a database."""
    try:
        from ..core.state import get_db_connection

        return get_db_connection()
    except Exception:  # noqa: BLE001 — a status read never raises for the database
        return None


def _identity_fields() -> dict:
    """What `topos-node status --json` (CONTRACTS §4) reads from the node: the
    control plane's Topos id and whether a user id is bound. Ids only — never
    the user id itself and never a key."""
    topos_id = None
    user_id_present = False
    mode = None
    conn = _db_connection()
    if conn is not None:
        try:
            from ..core.state import get_engine_config_value, get_user_id
            from ..local_identity import identity_mode

            topos_id = (get_engine_config_value(conn, "topos_id") or "").strip() or None
            user_id_present = bool(get_user_id(conn))
            found = identity_mode(conn)
            mode = found if found in ("local", "account") else None
        except Exception:  # noqa: BLE001
            pass
    # `identity_mode`: `local` while the ids were minted on this computer (no account yet), `account` once paired.
    return {"topos_id": topos_id, "user_id_present": user_id_present, "identity_mode": mode}


def _client_is_local(request: Request) -> bool:
    # Applying an update is the one mutating action here; a LAN peer must not
    # be able to trigger it even though the node binds 0.0.0.0. ("testclient"
    # is FastAPI's TestClient peer name — unreachable over a real socket.)
    host = request.client.host if request.client else None
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


@router.get("/status")
async def shell_status() -> dict:
    from ..cli.service_cmd import current_supervisor
    from ..features.entities.rebuild_subprocess import graph_rebuild_running
    from ..owner_key import owner_key_persisted
    from ..sanitization.prewarm import prewarm_status
    from ..routines.store import run_quota_policy

    info = get_update_info()
    log_file = get_log_file_path()
    cp_client = state.control_plane_client
    cp_status = cp_client.get_connection_status() if hasattr(cp_client, "get_connection_status") else None
    identity = _identity_fields()
    return {
        "name": "topos-node",
        "version": get_runtime_version(),
        "pid": os.getpid(),
        "started_at": _STARTED_AT,
        "log_file": str(log_file) if log_file else None,
        "update": {
            "available": info is not None,
            "installed": info.installed if info else None,
            "latest": info.latest if info else None,
            "applying": _apply_state["applying"],
            "last_result": _apply_state["last_result"],
        },
        # Additive: existing shells decode a fixed set of keys and ignore this.
        # The tray cannot show it until the Swift ShellStatus struct adds the
        # field (its CodingKeys are explicit), which needs its own signed build —
        # shipping the data first means that release is a display change only.
        "models": prewarm_status(),
        # True only while the entity graph actually rebuilds, including
        # automatic refreshes, manual requests, and upgrade rebuilds. A dirty
        # or debouncing graph is not yet rebuilding.
        "graph_rebuild": {"running": graph_rebuild_running()},
        "routine_run_policy": run_quota_policy(),
        # How the node serves its local models: one context, and the watchdog's unloads (topos/local_serving.py).
        "local_serving": local_serving.status(),
        # Additive, for `topos-node status` / `doctor` over the owner socket and the
        # plugin's SessionStart hook (CONTRACTS §4): the control-plane link as a word,
        # who supervises this process, whether the owner key is on disk (DIGEST J6),
        # and the identity ids. Never a key, a user id value or a body from elsewhere.
        "control_plane": _control_plane_state(cp_status),
        "supervisor": current_supervisor(),
        "owner_key_persisted": owner_key_persisted(),
        "topos_id_present": bool(identity["topos_id"]),
        **identity,
    }


@router.post("/update")
async def shell_apply_update(request: Request) -> dict:
    if not _client_is_local(request):
        raise HTTPException(
            status_code=403, detail="Shell update can only be triggered from localhost."
        )
    info = get_update_info()
    if info is None:
        return {"started": False, "reason": "no_update_available"}
    with _apply_lock:
        if _apply_state["applying"]:
            return {"started": False, "reason": "already_applying"}
        _apply_state["applying"] = True
        _apply_state["last_result"] = None

    def worker() -> None:
        ok = False
        try:
            ok = apply_package_update(DEFAULT_PACKAGE_NAME, requires_python=info.requires_python)
        finally:
            with _apply_lock:
                _apply_state["applying"] = False
                # The running process keeps the old version until restart;
                # shells surface "restart to finish" off this value.
                _apply_state["last_result"] = "success" if ok else "failed"

    threading.Thread(target=worker, daemon=True, name="topos-shell-update").start()
    return {"started": True}


def _refuse_unless_local_shell(request: Request, what: str) -> None:
    """The two sleep notices come from the shell app on this machine and from nothing else. A browser page can
    reach 127.0.0.1 as well, and either notice would let any page the owner has open take the node off the control
    plane, so a request that carries an ``Origin`` (every cross-site browser POST does; a native app sends none)
    is refused too."""
    if not _client_is_local(request) or request.headers.get("origin"):
        raise HTTPException(status_code=403, detail=f"{what} can only be sent by the shell on this machine.")


@router.post("/system-sleep")
async def shell_system_sleep(request: Request) -> dict:
    """The operating system is about to put this machine to sleep (PRD_TOPOS_ASLEEP_STATE §4.6). The node itself
    cannot see that; the shell app can, and says so here. The control-plane client says goodbye and closes, so the
    absence reads as a sleep from its first second, and stays closed until the machine has slept and woken
    (``ControlPlaneClient.note_system_sleep``). Bounded: the machine does not wait for this."""
    _refuse_unless_local_shell(request, "A sleep notice")
    note = getattr(state.control_plane_client, "note_system_sleep", None)
    sent = False
    if note is not None:
        try:
            sent = bool(await asyncio.wait_for(note(), timeout=3.0))
        except Exception:  # noqa: BLE001 -- the machine sleeps either way
            sent = False
    return {"goodbye_sent": sent}


@router.post("/system-wake")
async def shell_system_wake(request: Request) -> dict:
    """The machine woke: the control-plane client connects now, skipping what is left of its hold or backoff."""
    _refuse_unless_local_shell(request, "A wake notice")
    note = getattr(state.control_plane_client, "note_system_wake", None)
    if note is not None:
        note()
    return {"reconnecting": note is not None}


@router.post("/update/check")
async def shell_check_update(request: Request) -> dict:
    if not _client_is_local(request):
        raise HTTPException(status_code=403, detail="Shell update checks can only be triggered from localhost.")
    # Never replace the update state while an install/restart is pending.
    with _apply_lock:
        pending = _apply_state["applying"] or _apply_state["last_result"] == "success"
    if not pending:
        try:
            info = await asyncio.to_thread(check_for_update, DEFAULT_PACKAGE_NAME, strict=True)
        except UpdateCheckError as exc:
            # Keep the last known update; a failed network check is not proof
            # the running node is current.
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        _set_update_info(info)
    return await shell_status()
