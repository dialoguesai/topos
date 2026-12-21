"""Runtime PyPI update checks for the Topos node (non-blocking while server runs)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Optional
import subprocess
import sys
import threading
import tomllib
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version as package_version
from urllib.error import URLError
from urllib.request import urlopen

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .runtime_platform import INSTALL_PYTHON

DEFAULT_PACKAGE_NAME = "topos-node"
DEFAULT_CHECK_INTERVAL_SECONDS = 6 * 60 * 60
INITIAL_CHECK_DELAY_SECONDS = 10.0
PYPI_TIMEOUT_SECONDS = 2.0

_logger = logging.getLogger("topos.runtime_update")
_lock = threading.Lock()
_update_info: UpdateInfo | None = None
_announcement_logged = False
_local_install_logged = False
_monitor_task: asyncio.Task[None] | None = None
_hotkey_thread: threading.Thread | None = None
#: Requires-Python of each release PyPI has named as latest, keyed by
#: (package, version), so check_for_update can carry it without a second fetch.
_requires_python_seen: dict[tuple[str, str], str] = {}


@dataclass(frozen=True)
class UpdateInfo:
    package_name: str
    installed: str
    latest: str
    #: The latest release's Requires-Python as PyPI publishes it; None when it
    #: names none or the check did not read it.
    requires_python: str | None = None


def should_skip_update_check(*, cli_skip: bool = False) -> bool:
    if cli_skip:
        return True
    env_value = (os.getenv("TOPOS_SKIP_UPDATE_CHECK") or "").strip().lower()
    return env_value in {"1", "true", "yes", "on"}


def get_installed_package_version(package_name: str = DEFAULT_PACKAGE_NAME) -> str | None:
    try:
        return package_version(package_name)
    except PackageNotFoundError:
        return None


def get_module_version() -> str | None:
    try:
        from topos.__version__ import __version__
    except Exception:
        return None
    return __version__ or None


def get_runtime_version(package_name: str = DEFAULT_PACKAGE_NAME) -> str:
    return get_module_version() or get_installed_package_version(package_name) or "unknown"


def get_latest_pypi_version(
    package_name: str = DEFAULT_PACKAGE_NAME,
    timeout_seconds: float = PYPI_TIMEOUT_SECONDS,
) -> str | None:
    url = f"https://pypi.org/pypi/{package_name}/json"
    try:
        with urlopen(url, timeout=timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, URLError, ValueError):
        return None
    info = payload.get("info") or {}
    latest = str(info.get("version") or "").strip() or None
    requires_python = str(info.get("requires_python") or "").strip()
    if latest and requires_python:
        with _lock:
            _requires_python_seen[(package_name, latest)] = requires_python
    return latest


def is_update_available() -> bool:
    with _lock:
        return _update_info is not None


def get_update_info() -> UpdateInfo | None:
    with _lock:
        return _update_info


def _set_update_info(info: UpdateInfo | None) -> None:
    global _update_info
    with _lock:
        _update_info = info


def _is_newer_version(installed: str, latest: str) -> bool:
    try:
        return Version(latest) > Version(installed)
    except InvalidVersion:
        return False


class UpdateCheckError(RuntimeError):
    """A manual check could not establish whether the node is current."""


def check_for_update(package_name: str = DEFAULT_PACKAGE_NAME, *, strict: bool = False) -> UpdateInfo | None:
    """Return update details when PyPI has a newer release, else None."""
    if should_skip_update_check():
        if strict:
            raise UpdateCheckError("Node update checks are disabled by TOPOS_SKIP_UPDATE_CHECK.")
        return None

    installed = get_installed_package_version(package_name) or get_module_version()
    if not installed or installed == "unknown":
        if strict:
            raise UpdateCheckError("Could not determine the installed node version.")
        return None

    latest = get_latest_pypi_version(package_name)
    if not latest:
        if strict:
            raise UpdateCheckError("Could not reach PyPI to check for node updates.")
        return None
    if not _is_newer_version(installed, latest):
        if strict:
            try:
                Version(installed)
                Version(latest)
            except InvalidVersion as exc:
                raise UpdateCheckError("Could not compare the node release versions.") from exc
        return None

    # An install that did not come from PyPI cannot be moved by a PyPI release.
    # Offering the update anyway is what produced an update button that could
    # be pressed forever with nothing to show for it.
    source = local_install_source(package_name)
    if source is not None:
        _log_local_install_once(package_name, source)
        if strict:
            raise UpdateCheckError(
                f"Node {installed} is installed from {source}; PyPI {latest} cannot update this installation."
            )
        return None

    with _lock:
        requires_python = _requires_python_seen.get((package_name, latest))
    return UpdateInfo(
        package_name=package_name, installed=installed, latest=latest, requires_python=requires_python
    )


def _running_python() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}"


def python_for_update(requires_python: str | None) -> str | None:
    """The `X.Y` the next release must be installed on, or None when this interpreter will do.

    `uv tool upgrade` keeps a tool on the interpreter its environment was built
    with. When the newest release's Requires-Python excludes that interpreter,
    uv resolves the newest release that still allows it, finds the one already
    installed, prints "Nothing to upgrade" and exits 0 (measured with uv 0.5.11
    and 0.12.23, 24 Oct 2026). A node on Python 3.10 would have stayed on its
    last 3.10 release for good, offered the same update every six hours, and
    failed it every time. Moving it takes `--python`, and this is the version
    to name: the lowest one the release accepts.
    """
    if not requires_python:
        return None
    try:
        allowed = SpecifierSet(requires_python)
    except InvalidSpecifier:
        return None
    major, minor = sys.version_info.major, sys.version_info.minor
    if allowed.contains(f"{major}.{minor}.{sys.version_info.micro}"):
        return None
    for candidate in range(minor + 1, minor + 20):
        if allowed.contains(f"{major}.{candidate}.0"):
            return f"{major}.{candidate}"
    return None


# uv records what a tool was installed FROM in its receipt. A plain
# `name = "topos-node"` requirement came from an index; anything carrying a
# path, url or git ref did not, and `uv tool upgrade` will faithfully reinstall
# THAT source no matter what PyPI publishes.
# A TOML key must start here: \b also matched the "path" in uv's
# entrypoint "install-path", incorrectly classifying every index install.
_LOCAL_REQUIREMENT_RE = re.compile(r'(?<![\w-])(directory|editable|path|url|git)\s*=\s*"([^"]+)"')


def _uv_tool_receipt(package_name: str = DEFAULT_PACKAGE_NAME) -> Path:
    """Where uv keeps the record of how this tool was installed."""
    base = os.getenv("UV_TOOL_DIR")
    if not base:
        data_home = os.getenv("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
        base = os.path.join(data_home, "uv", "tools")
    return Path(base) / package_name / "uv-receipt.toml"


def local_install_source(package_name: str = DEFAULT_PACKAGE_NAME) -> Optional[str]:
    """The local path this engine was installed from, or None if it came from PyPI.

    The deploy lane installs the engine from a working copy
    (`uv tool install ~/.topos/deploy-head`), and that is a perfectly good way
    to run a build that is not on PyPI yet. What it is not is upgradable:
    `uv tool upgrade` re-resolves that same directory, rebuilds the same
    version, and exits 0. Reported live 2026-08-18 as "the installer is
    broken" — the menu offered 1.3.21, said "Installing update…", restarted,
    came back on 1.3.20, and offered 1.3.21 again, forever. Nothing failed;
    the update simply could never have applied, and nothing said so.

    Parsed with a regex rather than tomllib: the receipt is small and uv owns
    its shape. (The regex dates from when this package still ran on 3.10, which
    has no tomllib.)
    """
    try:
        text = _uv_tool_receipt(package_name).read_text(encoding="utf-8")
    except OSError:
        return None  # no receipt: not a uv tool install, so nothing to warn about
    match = _LOCAL_REQUIREMENT_RE.search(text)
    return match.group(2) if match else None


# An extra goes into the requirement string handed to uv, so only plain names
# pass: letters, digits, "-", "_" and ".". Anything else is not an extra uv
# wrote, and must not reach the command line as part of the requirement.
_EXTRA_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _receipt_extras(receipt: str, package_name: str = DEFAULT_PACKAGE_NAME) -> list[str]:
    """The extras this tool was installed with (`topos-node[telemetry]`), per uv's receipt.

    `uv tool upgrade` keeps them on its own; the pinned path below reinstalls
    by name, and a bare name drops them. On 30 Nov 2026 the app's updater
    moved an install pinned at `topos-node[telemetry]==1.5.60` to 1.5.61 and
    left it without the OpenTelemetry exporter: the node kept running and
    simply stopped sending telemetry.

    Returns [] for anything it cannot read — no receipt, bad TOML, an
    `extras` that is not a list of names — so a damaged receipt costs the
    extras, never the update. A single bad name is skipped, not the rest.
    """
    if not receipt:
        return []
    try:
        requirements = tomllib.loads(receipt).get("tool", {}).get("requirements", [])
    except (tomllib.TOMLDecodeError, AttributeError):
        return []
    if not isinstance(requirements, list):
        return []
    wanted = _canonical_name(package_name)
    for requirement in requirements:
        if not isinstance(requirement, dict):
            continue
        name = requirement.get("name")
        if not isinstance(name, str) or _canonical_name(name) != wanted:
            continue
        extras = requirement.get("extras", [])
        if not isinstance(extras, list):
            _logger.warning("Ignoring the extras in %s's uv receipt: %r is not a list.", package_name, extras)
            return []
        kept: list[str] = []
        for extra in extras:
            if isinstance(extra, str) and _EXTRA_NAME_RE.fullmatch(extra):
                if extra not in kept:
                    kept.append(extra)
            else:
                _logger.warning("Ignoring extra %r in %s's uv receipt: not a valid extra name.", extra, package_name)
        return kept
    return []


def _requirement_with_extras(package_name: str, extras: list[str]) -> str:
    return f"{package_name}[{','.join(extras)}]" if extras else package_name


def _installed_version_on_disk(package_name: str = DEFAULT_PACKAGE_NAME) -> Optional[str]:
    """What is in the tool's site-packages right now, read fresh from disk.

    Deliberately not `importlib.metadata`: this runs inside the very process
    uv just rewrote underneath, whose own metadata was resolved at import time.
    The question after an upgrade is what is on disk now, not what this
    interpreter loaded minutes ago.

    Returns None when it cannot tell, so an unknown is never mistaken for an
    unchanged version — the caller must not turn "I could not read it" into
    "the update failed".
    """
    tool_dir = _uv_tool_receipt(package_name).parent
    distribution = package_name.replace("-", "_")
    try:
        matches = sorted(tool_dir.glob(f"lib/python*/site-packages/{distribution}-*.dist-info"))
    except OSError:
        return None
    if not matches:
        return None
    stem = matches[-1].name[: -len(".dist-info")]
    return stem[len(distribution) + 1 :] or None


def _log_local_install_once(package_name: str, source: str) -> None:
    global _local_install_logged
    with _lock:
        if _local_install_logged:
            return
        _local_install_logged = True
    _logger.info(
        "%s was installed from %s, not from PyPI, so published releases do not "
        "apply to it and no update is offered. To follow PyPI again: "
        "`uv tool install --force --python %s %s`.",
        package_name,
        source,
        INSTALL_PYTHON,
        package_name,
    )


def resolve_uv_binary() -> Optional[str]:
    """Find a usable `uv`, without assuming a login shell's PATH.

    A GUI-launched node inherits PATH=/usr/bin:/bin:/usr/sbin:/sbin, where uv
    never lives — so a bare `uv` raised FileNotFoundError and self-update was
    impossible for every app install. The macOS shell now passes TOPOS_UV_BIN
    (its own bundled uv); the fallbacks cover terminal installs and anyone
    running an older shell.
    """
    explicit = os.environ.get("TOPOS_UV_BIN", "").strip()
    if explicit and os.access(explicit, os.X_OK):
        return explicit
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (
        os.path.expanduser("~/.local/bin/uv"),
        "/opt/homebrew/bin/uv",
        "/usr/local/bin/uv",
        # Last resort: the uv the macOS app ships inside its own bundle. Shells
        # before 0.2.13 set neither TOPOS_UV_BIN nor PATH, and a DMG user who
        # never installed uv has a copy *only* here — leaving them unable to
        # update from the menu or by hand.
        "/Applications/Topos.app/Contents/Resources/uv",
        os.path.expanduser("~/Applications/Topos.app/Contents/Resources/uv"),
    ):
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def apply_package_update(package_name: str = DEFAULT_PACKAGE_NAME, *, requires_python: str | None = None) -> bool:
    """Install the latest PyPI release with uv, removing index version pins when needed.

    ``requires_python`` is the latest release's Requires-Python (``UpdateInfo``).
    When it excludes the running interpreter the update also moves the tool
    environment to the lowest Python it accepts (``python_for_update``).
    """
    source = local_install_source(package_name)
    if source is not None:
        # `uv tool upgrade` would exit 0 here and change nothing, which is the
        # one outcome this function must never report as success.
        _logger.error(
            "Update refused: %s is installed from %s, not from PyPI, so a published "
            "release cannot replace it. Reinstall from the index with "
            "`uv tool install --force --python %s %s`, or update that working copy and reinstall it.",
            package_name,
            source,
            INSTALL_PYTHON,
            package_name,
        )
        return False
    before = _installed_version_on_disk(package_name) or get_installed_package_version(package_name)
    uv = resolve_uv_binary()
    if uv is None:
        _logger.error(
            "Update failed: could not find `uv`. PATH=%s. Install uv, or run "
            "`uv tool upgrade %s` yourself.",
            os.environ.get("PATH", ""),
            package_name,
        )
        return False
    target_python = python_for_update(requires_python)
    command = [uv, "tool", "upgrade", package_name]
    if target_python:
        command = [uv, "tool", "upgrade", "--python", target_python, package_name]
    try:
        receipt = _uv_tool_receipt(package_name).read_text(encoding="utf-8")
    except OSError:
        receipt = ""
    # uv respects the original version constraint on upgrade. An index
    # install pinned to ==1.5.3 needs an unpinned reinstall to move to 1.5.4.
    # A reinstall rebuilds the environment, and without --python uv builds it
    # on whichever interpreter it prefers (3.14 on 24 Oct 2026), so name one.
    # It also installs exactly the requirement named, so carry the receipt's
    # extras: a bare name silently drops `[telemetry]`.
    if re.search(r'(?<![\w-])specifier\s*=\s*"[^"]+"', receipt):
        command = [
            uv, "tool", "install", "--force", "--upgrade",
            "--python", target_python or _running_python(),
            _requirement_with_extras(package_name, _receipt_extras(receipt, package_name)),
        ]
    if target_python:
        _logger.warning(
            "%s's latest release requires Python %s; this node runs %s, so the update "
            "also moves it to Python %s.",
            package_name,
            requires_python,
            _running_python(),
            target_python,
        )
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=900,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # Previously this raised out of the worker thread and the only trace
        # was last_result="failed" — a silent failure by construction.
        _logger.error("Update failed to run `%s`: %s", " ".join(command), exc)
        return False
    if result.returncode != 0:
        _logger.error(
            "Update failed (`%s` exited %d): %s",
            " ".join(command),
            result.returncode,
            (result.stderr or result.stdout or "").strip()[:500],
        )
        return False
    # Exit 0 is not proof the version moved: uv is content to reinstall what is
    # already there. Read it back rather than trusting the return code — a
    # "success" that leaves the same version is how this looked broken.
    after = _installed_version_on_disk(package_name)
    if before and after and after == before:
        _logger.error(
            "Update ran but %s is still %s. uv exited 0 without "
            "changing anything, so nothing was installed. Output: %s",
            package_name,
            before,
            (result.stdout or result.stderr or "").strip()[:500],
        )
        return False
    _logger.info("Update installed: %s. Restart Topos to run it.", package_name)
    return True


def _log_update_available_once(info: UpdateInfo) -> None:
    global _announcement_logged
    with _lock:
        if _announcement_logged:
            return
        _announcement_logged = True

    _logger.warning(
        "New Topos version available: %s -> %s. "
        "Timestamps will show in amber until you restart. "
        "Update with `uv tool upgrade %s` then stop (Ctrl+C) and re-run `topos-node`. "
        "In an interactive terminal, type `:update` and press Enter to install now.",
        info.installed,
        info.latest,
        info.package_name,
    )


async def _monitor_loop(
    *,
    package_name: str = DEFAULT_PACKAGE_NAME,
    initial_delay_seconds: float = INITIAL_CHECK_DELAY_SECONDS,
    interval_seconds: float = DEFAULT_CHECK_INTERVAL_SECONDS,
) -> None:
    await asyncio.sleep(initial_delay_seconds)
    while True:
        try:
            info = await asyncio.to_thread(check_for_update, package_name)
            if info:
                _set_update_info(info)
                _log_update_available_once(info)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _logger.debug("Runtime update check failed (non-fatal): %s", exc)
        await asyncio.sleep(interval_seconds)


def start_runtime_update_monitor(
    *,
    cli_skip: bool = False,
    package_name: str = DEFAULT_PACKAGE_NAME,
) -> asyncio.Task[None] | None:
    """Schedule periodic PyPI checks; safe to call once at app startup."""
    global _monitor_task
    if should_skip_update_check(cli_skip=cli_skip):
        return None
    if _monitor_task is not None and not _monitor_task.done():
        return _monitor_task

    loop = asyncio.get_running_loop()
    _monitor_task = loop.create_task(
        _monitor_loop(package_name=package_name),
        name="topos-runtime-update-monitor",
    )
    return _monitor_task


async def stop_runtime_update_monitor() -> None:
    global _monitor_task
    task = _monitor_task
    _monitor_task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _handle_hotkey_line(line: str, package_name: str = DEFAULT_PACKAGE_NAME) -> None:
    command = line.strip().lower()
    if command not in {":update", ":u"}:
        return

    info = get_update_info() or check_for_update(package_name)
    if not info:
        _logger.info("Topos is already on the latest published version.")
        return

    _logger.info("Updating %s (%s -> %s)...", package_name, info.installed, info.latest)
    if apply_package_update(package_name, requires_python=info.requires_python):
        _logger.warning(
            "Update installed. Stop Topos (Ctrl+C) and re-run `topos-node` to use %s.",
            info.latest,
        )
    else:
        _logger.error("Update failed. Run `uv tool upgrade %s` manually.", package_name)


def _hotkey_listener_loop(package_name: str = DEFAULT_PACKAGE_NAME) -> None:
    try:
        for line in sys.stdin:
            _handle_hotkey_line(line, package_name=package_name)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("Update hotkey listener stopped: %s", exc)


def start_update_hotkey_listener(
    *,
    cli_skip: bool = False,
    package_name: str = DEFAULT_PACKAGE_NAME,
) -> None:
    """Listen for `:update` on stdin (interactive terminals only)."""
    global _hotkey_thread
    if should_skip_update_check(cli_skip=cli_skip):
        return
    if not sys.stdin.isatty():
        return
    if _hotkey_thread is not None and _hotkey_thread.is_alive():
        return

    _hotkey_thread = threading.Thread(
        target=_hotkey_listener_loop,
        kwargs={"package_name": package_name},
        name="topos-update-hotkey",
        daemon=True,
    )
    _hotkey_thread.start()


def can_prompt_for_input() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()
