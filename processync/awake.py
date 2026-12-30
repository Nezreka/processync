"""keeps this computer from going to sleep by itself while there's work.

a spare desktop that nobody touches goes to sleep after a quarter of an hour,
and with it a library's worth of songs. so while there's something to do it is
asked not to, the way a video player asks. only the automatic sleep: the screen
still turns off, and whoever puts the machine to sleep by hand does that. on
battery, paused, or with nothing to do it sleeps as always. ``keep_awake`` off:
it's never asked.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import Callable, Optional

logger = logging.getLogger("processync.awake")

WHY = "working for your SoulSync server"

# ends by itself when we're gone, however we went
_WHILE_WE_LIVE = 'while kill -0 "$1" 2>/dev/null; do sleep 15; done'

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def linux_command(desktop: str, which: Callable[[str], Optional[str]] = shutil.which) -> Optional[list[str]]:
    """what asks this desktop, or None. systemd-inhibit isn't used on purpose:
    kde reads its "idle" as "leave the screen on" and sleeps anyway, and its
    "sleep" would refuse the owner's own sleep button too"""
    names = desktop.lower().split(":")
    if "kde" in names:
        tool, options = which("kde-inhibit"), ["--power"]
    elif "gnome" in names:
        tool, options = which("gnome-session-inhibit"), [
            "--app-id", "processync", "--reason", WHY, "--inhibit", "suspend"]
    else:
        return None
    return [tool, *options, "sh", "-c", _WHILE_WE_LIVE, "sh", str(os.getpid())] if tool else None


def _command() -> Optional[list[str]]:
    if sys.platform == "darwin":
        return ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())]
    return linux_command(os.environ.get("XDG_CURRENT_DESKTOP", ""))


def _windows(flags: int) -> bool:
    import ctypes
    return bool(ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags)))  # type: ignore[attr-defined]


class KeepAwake:
    """hold() as often as you like while there's work, let_go() when there's
    none. always from the same thread: windows forgets it with the thread"""

    def __init__(self, on: bool = True):
        self._on = on
        self._held = False
        self._child: Optional[subprocess.Popen] = None
        self._began = 0.0
        self._short = 0     # times the helper ended right away

    def hold(self) -> None:
        if not self._on:
            return
        if self._held and (self._child is None or self._child.poll() is None):
            return
        try:
            asked = self._ask()
        except Exception as exc:  # noqa: BLE001 - it works without, until the machine sleeps
            logger.debug("couldn't ask: %s", exc)
            asked = False
        if asked and not self._held:
            logger.info("this computer stays awake while there's work "
                        "(PROCESSYNC_KEEP_AWAKE=0 lets it sleep)")
        self._held = asked
        if not asked:
            self._on = False
            logger.info("this computer can't be asked to stay awake from here. if it goes to sleep "
                        "by itself, switch that off in its power settings")

    def _ask(self) -> bool:
        if sys.platform.startswith("win"):
            return _windows(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
        if self._child is not None:
            self._short = self._short + 1 if time.monotonic() - self._began < 60 else 0
            self._child = None
            if self._short >= 3:
                return False
        command = _command()
        if command is None:
            return False
        self._child = subprocess.Popen(  # noqa: S603 - fixed tools, no shell of ours
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)
        self._began = time.monotonic()
        return True

    def let_go(self) -> None:
        if not self._held:
            return
        self._held = False
        child, self._child = self._child, None
        try:
            if sys.platform.startswith("win"):
                _windows(_ES_CONTINUOUS)
            elif child is not None and child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)   # the tool and what it runs
                child.wait(timeout=5)
        except Exception as exc:  # noqa: BLE001 - it ends with us at the latest
            logger.debug("couldn't let go: %s", exc)
        logger.info("nothing to do: this computer may sleep again")
