"""the local governor: whether this machine is free to work, and whether
work already running has to stop.

the household rules from the design (§6), in order of who wins:

- the machine's owner, always: a pause (CLI or status page) stops
  everything, and the owner's settings set the bars;
- a person at the machine: heavy work starts only after the machine has
  sat untouched for a while (default 10 minutes) with a quiet CPU, and
  any fresh activity while a job runs yields it within seconds;
- the battery: no heavy work on battery by default.

idle time is best-effort per OS — Windows asks the input queue, macOS
asks the HID system, Linux asks xprintidle when it's there. when nobody
can say, the governor falls back to CPU load alone and says so: unknown
idle never *starts* a yield (a job is not killed on a guess), it just
can't open the gate by itself.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from processync import config as config_mod

# a job yields when the last input was more recent than this: somebody
# is at the machine now
YIELD_IDLE_S = 30.0


def _idle_windows() -> Optional[float]:
    import ctypes

    class _LastInput(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = _LastInput()
    info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):  # type: ignore[attr-defined]
        return None
    millis = ctypes.windll.kernel32.GetTickCount() - info.dwTime  # type: ignore[attr-defined]
    return millis / 1000.0


def _idle_macos() -> Optional[float]:
    try:
        out = subprocess.run(  # noqa: S603 - a fixed system tool, no shell
            ["/usr/sbin/ioreg", "-rd1", "-c", "IOHIDSystem"],
            capture_output=True, text=True, timeout=5, check=False)
    except OSError:
        return None
    for line in out.stdout.splitlines():
        if "HIDIdleTime" in line:
            try:
                return int(line.rsplit("=", 1)[1].strip()) / 1_000_000_000.0
            except ValueError:
                return None
    return None


def _idle_linux() -> Optional[float]:
    tool = shutil.which("xprintidle")
    if not tool:
        return None
    try:
        out = subprocess.run([tool], capture_output=True, text=True, timeout=5, check=False)  # noqa: S603
        return int(out.stdout.strip()) / 1000.0
    except (OSError, ValueError):
        return None


def system_idle_seconds() -> Optional[float]:
    """seconds since the last keyboard/mouse input, or None when this
    system can't say."""
    try:
        if sys.platform.startswith("win"):
            return _idle_windows()
        if sys.platform == "darwin":
            return _idle_macos()
        return _idle_linux()
    except Exception:  # noqa: BLE001 - a probe that fails means "unknown", never a crash
        return None


def system_cpu_percent() -> float:
    try:
        import psutil
        return float(psutil.cpu_percent(interval=0.25))
    except Exception:  # noqa: BLE001 - no psutil: call the machine quiet
        return 0.0


def system_on_battery() -> bool:
    try:
        import psutil
        battery = psutil.sensors_battery()
        return bool(battery is not None and not battery.power_plugged)
    except Exception:  # noqa: BLE001 - no battery reading: treat as plugged in
        return False


class LocalGovernor:
    """the decision maker. the three probes are injectable so the rules
    can be tested without a machine that cooperates."""

    def __init__(self, home: Path, settings: dict, *,
                 idle_fn: Callable[[], Optional[float]] = system_idle_seconds,
                 cpu_fn: Callable[[], float] = system_cpu_percent,
                 battery_fn: Callable[[], bool] = system_on_battery):
        self.home = home
        self.settings = settings
        self._idle_fn = idle_fn
        self._cpu_fn = cpu_fn
        self._battery_fn = battery_fn
        self._idle_cache: tuple[float, Optional[float]] = (0.0, None)

    # ── probes ──────────────────────────────────────────────────────────

    def idle_seconds(self) -> Optional[float]:
        now = time.monotonic()
        if now - self._idle_cache[0] > 2.0:
            self._idle_cache = (now, self._idle_fn())
        return self._idle_cache[1]

    def paused(self) -> bool:
        return config_mod.is_paused(self.home)

    def on_battery(self) -> bool:
        return self._battery_fn()

    # ── decisions ───────────────────────────────────────────────────────

    def can_start_heavy(self) -> tuple[bool, str]:
        """(may a heavy job start, why not when it may not)"""
        if self.paused():
            return False, "paused by the owner"
        if self.on_battery() and not self.settings.get("allow_on_battery", False):
            return False, "on battery"
        idle = self.idle_seconds()
        needed = float(self.settings.get("idle_minutes", 10.0)) * 60.0
        if idle is not None and idle < needed:
            return False, f"the machine was used {idle:.0f}s ago"
        cpu = self._cpu_fn()
        if cpu > float(self.settings.get("cpu_max_percent", 35.0)):
            return False, f"the machine is busy (cpu {cpu:.0f}%)"
        return True, "idle"

    def should_yield(self) -> tuple[bool, str]:
        """(must the running job stop now, why) — checked every few
        seconds while a job runs."""
        if self.paused():
            return True, "paused by the owner"
        if self.on_battery() and not self.settings.get("allow_on_battery", False):
            return True, "the machine went on battery"
        idle = self.idle_seconds()
        if idle is not None and idle < YIELD_IDLE_S:
            return True, "somebody is using the machine"
        return False, ""
