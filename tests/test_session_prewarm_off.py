"""A test session runs with the privacy-filter warm-up off, and an app start begins none.

protects: ``tests/conftest.py`` turns the warm-up off for the suite with
``SANITIZATION_PREWARM_ON_STARTUP=false``. From 15 Aug to 2 Dec 2026 that line sat
BELOW the conftest's own ``import topos.core.handlers``, and that import builds the
settings singleton (``topos/core/handlers/common.py`` imports it). The variable was
set, the settings never read it, and ``settings.sanitization_prewarm_on_startup``
stayed True for the session. Every app start on the session's settings then spawned
``startup-prewarm-sanitization``: a real model load on a thread per start (a Hub
download on a cold cache, which is what the variable was added to stop), a thread
that outlived its test, and ``topos.sanitization.prewarm._state`` rewritten for
every test after it.

Nothing failed while it was wrong, which is why this file exists: the first test
reads the settings themselves, and the app-start pair proves the read is the one
the app acts on.
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

VARIABLE = "SANITIZATION_PREWARM_ON_STARTUP"
TASK_NAME = "startup-prewarm-sanitization"

#: The spellings pydantic reads as True for a bool field.
_TRUTHY = {"1", "true", "t", "yes", "y", "on"}


def _skip_when_the_shell_opted_in() -> None:
    """The conftest uses ``setdefault`` so a lane can export the variable and opt in.

    That session has the warm-up on by choice, and these tests have nothing to say
    about it. Unset, or any spelling of off, is the suite's own default and is checked.
    """
    if os.environ.get(VARIABLE, "").strip().lower() in _TRUTHY:
        pytest.skip(f"{VARIABLE} is exported as on: this session opted in to the warm-up")


def _bound_settings() -> Dict[int, Tuple[object, List[str]]]:
    """Every settings object a loaded ``topos`` module holds, with the modules holding it.

    Not just ``topos.config.settings.settings``: a test that pops that module and
    imports it again leaves a NEW object there, built from the environment as it is
    by then (the variable long set), and reading only that one would pass with the
    session's own object still saying on. The object the conftest's imports built
    stays bound, by value, in every module imported with it, so it is always found here.
    """
    found: Dict[int, Tuple[object, List[str]]] = {}
    for name, module in list(sys.modules.items()):
        if module is None or not (name == "topos" or name.startswith("topos.")):
            continue
        candidate = vars(module).get("settings")
        if type(candidate).__name__ != "Settings" or not hasattr(candidate, "sanitization_prewarm_on_startup"):
            continue
        found.setdefault(id(candidate), (candidate, []))[1].append(name)
    return found


def test_no_settings_object_in_this_session_says_the_warm_up_is_on() -> None:
    _skip_when_the_shell_opted_in()
    import topos.core.handlers.common as handlers_common  # the import that builds the session's settings

    bound = _bound_settings()
    assert id(handlers_common.settings) in bound, "the scan no longer finds the settings the conftest's imports built"
    on = {
        holders[0]: len(holders)
        for settings, holders in bound.values()
        if settings.sanitization_prewarm_on_startup is not False
    }
    assert not on, (
        f"settings.sanitization_prewarm_on_startup is on in this test session (first holder: modules sharing it) {on}. "
        f"tests/conftest.py must set {VARIABLE} BEFORE its first topos import: the settings singleton is built by "
        "that import and never reads the environment again."
    )


async def _start_the_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, wait_s: float) -> Tuple[List[str], bool]:
    """Start the real app once. Returns (background task names, whether the warm-up was called).

    The warm-up itself is a recorder, so neither test loads a model whichever way it goes.
    """
    from topos import app as app_module
    from topos.sanitization import prewarm
    from topos.testing.lifespan import LifespanManager

    called = threading.Event()
    spawned: List[str] = []
    spawn = app_module._spawn_background

    def _recording_spawn(coro, *, name: str):
        spawned.append(name)
        return spawn(coro, name=name)

    monkeypatch.setattr(prewarm, "prewarm_sanitization_models", called.set)
    monkeypatch.setattr(app_module, "_spawn_background", _recording_spawn)
    monkeypatch.setattr(app_module.settings, "control_plane_url", None, raising=False)
    monkeypatch.setattr(app_module.settings, "topos_database_path", str(tmp_path / "engine.db"))
    async with LifespanManager(app_module.app):
        deadline = time.monotonic() + wait_s
        while not called.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    return spawned, called.is_set()


@pytest.mark.asyncio
async def test_an_app_start_on_the_session_settings_begins_no_warm_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _skip_when_the_shell_opted_in()
    spawned, called = await _start_the_app(monkeypatch, tmp_path, wait_s=0.3)
    assert spawned, "the app start spawned no background task at all: the recorder is not on the path"
    assert TASK_NAME not in spawned and not called, (
        f"an app start in a test session began the privacy-filter warm-up (task spawned: {TASK_NAME in spawned}, "
        f"warm-up called: {called}). See the module docstring: {VARIABLE} was set too late for the settings to read it."
    )


@pytest.mark.asyncio
async def test_the_same_app_start_begins_the_warm_up_when_the_setting_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control for the test above: with the setting on, the same recorders see the warm-up.

    Without it a renamed task or a moved call would leave that test passing while it watched nothing.

    The setting is the only thing this test turns, so a start's two other reasons to begin no warm-up
    are held off: a node that sleeps when idle starts none (``prewarm.at_startup``), and under the
    start gate the task waits for a first request that never comes here.
    """
    from topos import app as app_module
    from topos.config.settings import settings as at_startups_settings  # the import at_startup() makes

    # The app reads the settings it imported; at_startup() imports them again at each call. One object
    # in a clean session, two after a test re-imports the settings and nothing puts them back.
    for settings in {id(s): s for s in (app_module.settings, at_startups_settings)}.values():
        monkeypatch.setattr(settings, "sanitization_prewarm_on_startup", True)
        monkeypatch.setattr(settings, "topos_idle_sleep_seconds", 0)
    monkeypatch.delenv("TOPOS_START_GATE", raising=False)
    spawned, called = await _start_the_app(monkeypatch, tmp_path, wait_s=10.0)
    assert TASK_NAME in spawned, spawned
    assert called, "the warm-up task was spawned but never reached prewarm_sanitization_models"
