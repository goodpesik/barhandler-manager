"""Keep a Mac on mains power from idle system sleep while the manager runs.

Device Handler is the bridge between the cash register and its devices
(printer, payment terminal) and the uplink our support uses for remote
diagnostics. When an idle Mac goes to system sleep, the process stops in the
middle of everything: the uplink only lives during short dark wakes (seen on a
live install as a reconnect every 3-7 minutes, each followed by
"Server has stopped communicating"), and every remote diagnostic times out.

We hold the standard macOS power assertion through ``/usr/bin/caffeinate``:

- ``-s`` prevents system sleep only while the Mac runs on AC power, so a
  laptop on battery still sleeps as usual; the display still turns off and
  closing the lid still puts the Mac to sleep;
- ``-w <pid>`` ties the assertion to this process: when the manager exits,
  caffeinate exits too and nothing is left behind.

Off by default: the operator switches it on in the dashboard (saved as
`mac_keep_awake` in config.yaml), and `apply` starts or stops it at runtime.

Best effort: any failure is logged and never stops the server from starting.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from typing import Optional

logger = logging.getLogger(__name__)

CAFFEINATE = "/usr/bin/caffeinate"


def caffeinate_command(pid: int) -> list[str]:
    return [CAFFEINATE, "-s", "-w", str(pid)]


def hold_awake_on_mains() -> Optional[subprocess.Popen]:
    """Start caffeinate for this process on macOS. None elsewhere or on failure."""
    if sys.platform != "darwin":
        return None
    try:
        proc = subprocess.Popen(
            caffeinate_command(os.getpid()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:  # noqa: BLE001 — must never block the start
        logger.warning("keep awake: caffeinate did not start (%s), the Mac may sleep when idle", exc)
        return None
    logger.info("keep awake: system sleep on AC power is held off while the manager runs (caffeinate pid=%s)", proc.pid)
    return proc


def is_supported() -> bool:
    return sys.platform == "darwin"


def release(proc: Optional[subprocess.Popen]) -> None:
    """Stop a caffeinate we started; the Mac may sleep again when idle."""
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception as exc:  # noqa: BLE001 — best effort, like the start
        logger.warning("keep awake: caffeinate pid=%s did not stop cleanly (%s)", proc.pid, exc)
        return
    logger.info("keep awake: released, the Mac may sleep when idle")


def apply(current: Optional[subprocess.Popen], enabled: bool) -> Optional[subprocess.Popen]:
    """Bring the running state in line with the setting; returns the process
    now holding the assertion (None when off, off-mac or failed to start)."""
    if not enabled:
        release(current)
        return None
    if current is not None and current.poll() is None:
        return current
    return hold_awake_on_mains()
