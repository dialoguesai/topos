"""Topos control plane package root."""

from . import process_start as _process_start  # noqa: F401 -- first, so its stamp is ahead of every other import
from .__version__ import __version__, __version_info__

__all__ = ["__version__", "__version_info__"]
