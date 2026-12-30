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
can say (a headless box, a container, Wayland), unknown idle can't open
the gate by itself: a single quiet CPU reading proves nothing, because
a person typing and browsing keeps a modern CPU nearly idle. instead
the governor has to *watch* the CPU stay under the cap for the whole
idle window before the first job may start — or the owner opts in
explicitly (``allow_unknown_idle``) for a box that is headless on
purpose. and unknown idle never *starts* a yield either: a job is not
killed on a guess.
"""

from __future__ import annotations

import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from processync import config as config_mod

# a job yields when the last input was more recent than this: somebody
# is at the machine now
YIELD_IDLE_S = 30.0

# when idle time is unknown, CPU samples count as "watched quiet" only
# if they cover the window without a gap bigger than this — a process
# that slept or stalled for ten minutes did not watch anything
MAX_SAMPLE_GAP_S = 120.0

# a busy reading is a quarter of a second. something that wakes up for a
# moment isn't a person, so it's looked at for five seconds before it counts
SECOND_LOOKS = 20

# an update that ran for a moment isn't somebody sitting down either. a machine
# that was at work goes on after this much quiet, not after ten minutes
A_MOMENT_S = 60.0
MOST_MOMENTS = 3    # more than that within the window is somebody after all
QUIET_AGAIN_S = 120.0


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


def _own_cpu_seconds(psutil) -> float:
    """what this program and everything it started has used so far"""
    me = psutil.Process(os.getpid())
    spent = 0.0
    for process in [me, *me.children(recursive=True)]:
        try:
            times = process.cpu_times()
        except psutil.Error:    # ended just now
            continue
        # the ones that ended are in their parent's children_*
        spent += times.user + times.system + times.children_user + times.children_system
    return spent


def system_cpu_percent() -> float:
    """how busy the rest of the machine is. our own work doesn't count: the
    end of one song read as somebody using the computer, and the next one
    waited ten minutes"""
    try:
        import psutil
        own, began = _own_cpu_seconds(psutil), time.monotonic()
        everything = float(psutil.cpu_percent(interval=0.25))
        took = max(time.monotonic() - began, 0.001)
        ours = max(0.0, _own_cpu_seconds(psutil) - own) / took / (psutil.cpu_count() or 1) * 100.0
        return max(0.0, everything - ours)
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
                 battery_fn: Callable[[], bool] = system_on_battery,
                 clock_fn: Callable[[], float] = time.monotonic):
        self.home = home
        self.settings = settings
        self._idle_fn = idle_fn
        self._cpu_fn = cpu_fn
        self._battery_fn = battery_fn
        self._clock_fn = clock_fn
        self._idle_cache: tuple[float, Optional[float]] = (0.0, None)
        # the cpu was watched quiet for the whole window, and nobody came since
        self._at_work = False
        # (clock, cpu%) readings, kept for the unknown-idle path: the
        # gate there is earned by watching, so the watching is recorded
        self._cpu_samples: list[tuple[float, float]] = []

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

    def _cpu(self, cap: float) -> float:
        cpu = self._cpu_fn()
        if cpu > cap:
            cpu = statistics.median([cpu, *(self._cpu_fn() for _ in range(SECOND_LOOKS))])
        return cpu

    # ── decisions ───────────────────────────────────────────────────────

    def can_start_heavy(self) -> tuple[bool, str]:
        """(may a heavy job start, why not when it may not)"""
        if self.paused():
            return False, "paused by the owner"
        if self.on_battery() and not self.settings.get("allow_on_battery", False):
            return False, "on battery"
        needed = float(self.settings.get("idle_minutes", 10.0)) * 60.0
        cpu_cap = float(self.settings.get("cpu_max_percent", 35.0))
        idle = self.idle_seconds()
        if idle is not None:
            if idle < needed:
                return False, f"the machine was used {idle:.0f}s ago"
            cpu = self._cpu(cpu_cap)
            if cpu > cpu_cap:
                return False, f"the machine is busy (cpu {cpu:.0f}%)"
            return True, "idle"
        # idle time is unknowable on this system. a momentary quiet CPU
        # reading opens the gate only when the owner opted in for a
        # deliberately headless box; otherwise the quiet has to be
        # watched for the whole idle window first.
        if self.settings.get("allow_unknown_idle", False):
            cpu = self._cpu(cpu_cap)
            if cpu > cpu_cap:
                return False, f"the machine is busy (cpu {cpu:.0f}%)"
            return True, "idle unknown; the owner opted in, and the cpu is quiet"
        return self._watched_quiet_cpu(needed, cpu_cap)

    def _watched_quiet_cpu(self, needed: float, cpu_cap: float) -> tuple[bool, str]:
        """the unknown-idle gate: sample the CPU now, and open only when
        the samples on record cover the whole idle window, with no gaps and
        nothing over the cap anywhere in it. once open, a busy moment costs
        two quiet minutes and a longer one the whole window again"""
        now = self._clock_fn()
        self._cpu_samples.append((now, self._cpu(cpu_cap)))
        window_start = now - needed
        # drop history the window has moved past, but keep the newest
        # sample at or before the window's start: it is the proof that
        # the watching began at least one full window ago
        older = [s for s in self._cpu_samples if s[0] <= window_start]
        self._cpu_samples = (older[-1:] if older else []) + \
            [s for s in self._cpu_samples if s[0] > window_start]
        watched = (f"idle time can't be read on this system, and the cpu hasn't "
                   f"been watched quiet for a full {needed / 60.0:.0f} minutes yet")
        if not older:
            self._at_work = False
            return False, watched
        previous = window_start
        busy: list[list[float]] = []    # [from, to, cpu]
        quiet = True
        for at, cpu in self._cpu_samples:
            if at - previous > MAX_SAMPLE_GAP_S:
                self._at_work = False
                return False, watched
            if at > window_start and cpu > cpu_cap:
                if quiet or not busy:
                    busy.append([at, at, cpu])
                busy[-1][1:] = [at, cpu]
            quiet = cpu <= cpu_cap
            previous = max(previous, at)
        if now - previous > MAX_SAMPLE_GAP_S:
            self._at_work = False
            return False, watched
        if busy:
            if len(busy) > MOST_MOMENTS or any(to - since > A_MOMENT_S for since, to, _cpu in busy):
                self._at_work = False
            if not self._at_work or now - busy[-1][1] < QUIET_AGAIN_S:
                return False, (f"the cpu was busy ({busy[-1][2]:.0f}%) while being watched "
                               f"for idle, and idle time can't be read on this system")
        self._at_work = True
        return True, "idle (unreadable here; the cpu was watched quiet instead)"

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
        if idle is None and self._cpu_samples:
            # the watch goes on while a job runs. a film takes longer than the
            # gap allows, and each one cost another ten minutes of watching
            now = self._clock_fn()
            if now - self._cpu_samples[-1][0] > MAX_SAMPLE_GAP_S / 4:
                self._cpu_samples.append((now, 0.0))
        return False, ""
