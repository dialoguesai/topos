"""When this process first loaded the node's code, on both clocks.

Stamped at the first import of the ``topos`` package (``topos/__init__.py`` imports this module before anything
else), so it sits ahead of the node's own imports, which are most of a cold start. It is not the operating system's
process start: the interpreter's own start-up and whatever the entry point imported before ``topos`` come before it.

Two readers (PRD_TOPOS_ASLEEP_STATE §4.1, §6):

- ``engine_register`` and ``engine_heartbeat`` carry ``ISO`` as ``process_started_at``. The value never changes
  while the process lives, so the control plane can tell a node that reconnected from one that restarted.
- The control-plane client logs how long after ``MONOTONIC`` its first ``engine_register`` went out.

Standard library only, and nothing here reads a setting or opens a file.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

WALL = time.time()
MONOTONIC = time.monotonic()
ISO = datetime.fromtimestamp(WALL, timezone.utc).isoformat()
