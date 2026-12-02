"""Torch's thread pools are bounded before any model loads, whether or not app startup imports torch.

Why it matters: an unbounded intra-op pool deadlocked the event loop twelve times on 2026-08-15
(``topos/engine/torch_runtime.py``). Startup used to be the one place that bounded it. A node that sleeps when idle
no longer imports torch at startup (``torch_runtime.at_start``), so the bound has to hold at the load itself:

- ``ModelCache.acquire`` calls ``torch_runtime.configure`` before it runs a loader, and loads all the same when that
  call fails;
- EVERY loader in the package goes through ``ModelCache.acquire``. That is checked on the source, not on a list
  someone has to remember to extend: each call that constructs a model (``from_pretrained``, ``SentenceTransformer``,
  ``CrossEncoder``, ``pipeline``) must sit inside a function handed to a model cache's ``acquire``, or inside a
  helper that is only ever used from one. A new loader that constructs a model on its own fails here;
- what decides ``at_start`` and the privacy-filter prewarm: the settings, and never on a node that sleeps when idle.
"""
from __future__ import annotations

import ast
import asyncio
import copy
import sys
from pathlib import Path

import pytest

from topos import idle_sleep
from topos.engine import model_cache, torch_runtime
from topos.engine.model_cache import ModelCache, ModelSlot

PACKAGE = Path(torch_runtime.__file__).resolve().parents[1]
#: A call to one of these constructs a model.
CONSTRUCTORS = frozenset({"from_pretrained", "SentenceTransformer", "CrossEncoder", "pipeline"})


def test_the_cache_bounds_torch_before_it_runs_a_loader(monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(torch_runtime, "configure", lambda: order.append("configure"))
    cache = ModelCache()
    handle, hit = cache.acquire(ModelSlot.EMBEDDING, "m", lambda: order.append("load") or "model")
    assert (handle, hit) == ("model", False)
    assert order == ["configure", "load"]
    assert cache.acquire(ModelSlot.EMBEDDING, "m", lambda: order.append("load again"))[1] is True
    assert order == ["configure", "load"]          # a hit loads nothing, so it has nothing to bound


def test_a_failing_bound_never_refuses_the_load(monkeypatch):
    def broken():
        raise RuntimeError("no torch here")

    monkeypatch.setattr(torch_runtime, "configure", broken)
    assert ModelCache().acquire(ModelSlot.NER, "m", lambda: "model") == ("model", False)


def test_configure_is_safe_to_call_again(monkeypatch):
    monkeypatch.setattr(torch_runtime, "_configured", True)
    torch_runtime.configure()                      # already done: returns before it would import anything
    model_cache._bound_torch_threads()


# -- every loader, read off the source --------------------------------------------------------------------------------

def _trees() -> dict:
    return {path: ast.parse(path.read_text("utf-8"), filename=str(path)) for path in sorted(PACKAGE.rglob("*.py"))}


def _parents(tree) -> dict:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _name(func) -> str | None:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _is_cache_acquire(call: ast.Call) -> bool:
    """``<a model cache>.acquire(slot, model_id, loader, ...)``: three arguments or a ``loader=``; a lock's
    ``acquire`` takes none of that."""
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "acquire"):
        return False
    return len(call.args) >= 3 or any(keyword.arg == "loader" for keyword in call.keywords)


def _scopes(node, parents) -> list:
    """The functions, lambdas and classes around ``node``, innermost first."""
    found = []
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            found.append(node)
    return found


def _loaders(tree, parents) -> set:
    """The functions and lambdas handed to a model cache's ``acquire`` in this module."""
    found = set()
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and _is_cache_acquire(call)):
            continue
        loader = next((keyword.value for keyword in call.keywords if keyword.arg == "loader"), None)
        if loader is None and len(call.args) >= 3:
            loader = call.args[2]
        if isinstance(loader, ast.Lambda):
            found.add(loader)
            continue
        # A local ``def _load`` beside the call, or a factory called for its loader (``ner_loader(model, device)``:
        # the constructor call is in the closure the factory returns): the nearest definition of that name.
        named_by = loader.func if isinstance(loader, ast.Call) else loader
        if isinstance(named_by, ast.Name):
            for scope in [*_scopes(call, parents), tree]:
                named = [node for node in ast.walk(scope)
                         if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == named_by.id]
                if named:
                    found.update(named)
                    break
    return found


def test_every_call_that_constructs_a_model_is_reached_only_through_the_model_cache():
    trees = _trees()
    parents = {path: _parents(tree) for path, tree in trees.items()}
    covered = {path: _loaders(tree, parents[path]) for path, tree in trees.items()}
    assert sum(len(found) for found in covered.values()) >= 9, "the model cache's loaders were not found"

    def inside_a_loader(path, node) -> bool:
        return any(scope in covered[path] for scope in _scopes(node, parents[path]))

    def unit_of(path, node):
        """The module-level function or class a node sits in (None at module level)."""
        scopes = _scopes(node, parents[path])
        return scopes[-1] if scopes else None

    # Each constructor call is inside a loader, or inside a helper (a module-level function or class).
    helpers: dict = {}          # helper name -> where it is defined
    constructed = 0
    for path, tree in trees.items():
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and _name(call.func) in CONSTRUCTORS):
                continue
            constructed += 1
            if inside_a_loader(path, call):
                continue
            unit = unit_of(path, call)
            assert unit is not None, f"{path.relative_to(PACKAGE)}:{call.lineno} constructs a model at module level"
            helpers[unit.name] = (path, unit)
    assert constructed >= 10, "the constructor calls were not found"

    # A helper is fine only while every call of it (for a class: every construction), anywhere in the package, is
    # inside a loader or inside another helper that passes the same test. Checked until nothing new turns up.
    checked: set = set()
    while helpers.keys() - checked:
        name = sorted(helpers.keys() - checked)[0]
        checked.add(name)
        home, _definition = helpers[name]
        uses = 0
        for path, tree in trees.items():
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and _name(node.func) == name):
                    continue
                uses += 1
                if inside_a_loader(path, node):
                    continue
                unit = unit_of(path, node)
                where = f"{path.relative_to(PACKAGE)}:{node.lineno}"
                assert unit is not None, f"{where} calls the model constructor helper {name} at module level"
                if unit.name == name and path == home:
                    continue                      # the helper calling itself
                helpers.setdefault(unit.name, (path, unit))
        assert uses, (f"{name} constructs a model and nothing calls it from a model cache loader "
                      f"({home.relative_to(PACKAGE)})")
    assert checked == {"ToposFacts", "load_pipeline"}, (
        "a model is now constructed outside the model cache's loaders, or a helper was added or renamed: "
        f"{sorted(checked)}. Every loader must go through ModelCache.acquire, which bounds torch's threads first.")


def test_the_guard_above_would_catch_a_loader_that_skips_the_cache():
    source = (
        "from sentence_transformers import SentenceTransformer\n"
        "def embed(text):\n"
        "    return SentenceTransformer('m').encode(text)\n"
        "def handler(text):\n"
        "    return embed(text)\n"
    )
    tree = ast.parse(source)
    parents = _parents(tree)
    assert not _loaders(tree, parents)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _name(node.func) in CONSTRUCTORS]
    assert len(calls) == 1 and not any(scope in _loaders(tree, parents) for scope in _scopes(calls[0], parents))
    # ``embed`` is then a helper, and its use in ``handler`` is inside no loader, which makes ``handler`` a helper
    # too, used nowhere: the walk in the test above ends on "is never used" for it.


# -- what decides the two start-up loads -------------------------------------------------------------------------------

def test_torch_is_imported_at_startup_unless_the_node_sleeps_when_idle_or_the_setting_says(monkeypatch):
    monkeypatch.delenv(torch_runtime.ENV_AT_START, raising=False)
    monkeypatch.setattr(idle_sleep, "seconds", lambda: 0)
    assert torch_runtime.at_start() is True                    # as it always was
    monkeypatch.setattr(idle_sleep, "seconds", lambda: 900)
    assert torch_runtime.at_start() is False
    monkeypatch.setenv(torch_runtime.ENV_AT_START, "on")
    assert torch_runtime.at_start() is True                    # the setting wins either way
    monkeypatch.setattr(idle_sleep, "seconds", lambda: 0)
    monkeypatch.setenv(torch_runtime.ENV_AT_START, "off")
    assert torch_runtime.at_start() is False


def test_the_privacy_filter_is_not_loaded_at_startup_on_a_node_that_sleeps_when_idle(monkeypatch):
    from topos.config.settings import settings
    from topos.sanitization import prewarm

    loaded: list[str] = []
    # The skip writes "ready, 0 models of 0" into the module's state, as it does on a real node. Here that goes to
    # a copy: the module's resting state (one model expected) is what other tests in the process read.
    monkeypatch.setattr(prewarm, "_state", copy.deepcopy(prewarm._state))
    monkeypatch.setattr(prewarm, "prewarm_privacy_filter", lambda: loaded.append("privacy filter"), raising=False)
    monkeypatch.setattr(settings, "sanitization_prewarm_on_startup", True)
    monkeypatch.setattr(idle_sleep, "seconds", lambda: 0)
    assert prewarm.at_startup() is True                        # the default, as it always was
    monkeypatch.setattr(idle_sleep, "seconds", lambda: 900)
    assert prewarm.at_startup() is False
    prewarm.prewarm_sanitization_models()
    status = prewarm.prewarm_status()
    assert loaded == [] and (status["phase"], status["models_done"], status["models_total"]) == ("ready", 0, 0)
    monkeypatch.setattr(idle_sleep, "seconds", lambda: 0)
    monkeypatch.setattr(settings, "sanitization_prewarm_on_startup", False)
    assert prewarm.at_startup() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("idle_seconds, startups_own_calls, prewarms", [(0, 1, True), (900, 0, False)])
async def test_app_startup_bounds_torch_and_prewarms_only_on_a_node_that_does_not_sleep_when_idle(
        monkeypatch, tmp_path, idle_seconds, startups_own_calls, prewarms):
    """One start, with the prewarm setting on (its default), on a node that does not sleep when idle and on one
    that does. What is counted is what startup itself does:

    - its own call to ``configure``, told by who made the call. ``configure`` has two other callers, and both run
      during a start without being startup's doing: ``device_for``, which a loader asks for its device (the prewarm's
      loader among them), and the model cache before a load. An earlier form of this test counted every call and
      failed wherever the prewarm's thread got as far as ``device_for`` before the count was read;
    - whether it starts the prewarm. On a node that sleeps when idle it starts no task at all, so the module's
      status is exactly what it was. Left to the task, the skip rewrote that status for the rest of the process,
      and another file's test of the module's resting state failed after this one.
    """
    from topos import app as app_module
    from topos.config.settings import settings
    from topos.sanitization import prewarm, privacy_filter
    from topos.testing.lifespan import LifespanManager

    class Client:
        def __init__(self, control_plane_url, api_key, handler, verify_ssl=True):
            pass

        def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def send_message(self, message) -> None:
            pass

        def set_device_info_snapshot(self, payload) -> None:
            pass

    callers: list[tuple[str, str]] = []

    def configure() -> None:
        frame = sys._getframe(1)
        callers.append((Path(frame.f_code.co_filename).name, frame.f_code.co_name))

    prewarmed: list[str] = []
    at_rest = copy.deepcopy(prewarm._state)
    # Whatever a start writes into the prewarm status goes to a copy and ends with this test.
    monkeypatch.setattr(prewarm, "_state", copy.deepcopy(prewarm._state))
    monkeypatch.setattr(privacy_filter, "prewarm_privacy_filter", lambda: prewarmed.append("privacy filter"))
    # The product's default, said outright: a test session runs with the prewarm off (tests/conftest.py sets the
    # variable before the settings object is made), and this test is about a start that has it on.
    monkeypatch.setattr(settings, "sanitization_prewarm_on_startup", True)
    monkeypatch.delenv(torch_runtime.ENV_AT_START, raising=False)
    monkeypatch.setattr(idle_sleep, "seconds", lambda: idle_seconds)
    monkeypatch.setattr(torch_runtime, "configure", configure)
    monkeypatch.setattr(settings, "control_plane_url", "ws://example.test/ws/engine", raising=False)
    monkeypatch.setattr(settings, "topos_database_path", str(tmp_path / "engine.db"))
    monkeypatch.setattr(app_module, "ControlPlaneClient", Client, raising=True)
    async with LifespanManager(app_module.app):
        for _ in range(300):                      # the prewarm runs on a worker thread: give it its moment
            if prewarmed or not prewarms and _ >= 30:
                break
            await asyncio.sleep(0.01)
    assert set(callers) <= {("app.py", "startup_event"), ("torch_runtime.py", "device_for"),
                            ("model_cache.py", "_bound_torch_threads")}, callers
    assert callers.count(("app.py", "startup_event")) == startups_own_calls, callers
    assert bool(prewarmed) is prewarms
    if not prewarms:
        assert prewarm._state == at_rest          # no task was started: the status was never written
