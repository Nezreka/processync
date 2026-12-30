"""where the worker keeps its small amount of state, and its settings.

everything lives in one dir: ``$PROCESSYNC_HOME`` when set, else
``~/.processync``. in it:

- ``worker_key`` — the identity's private key (see identity.py), 0600
- ``config.json`` — server URL, pairing state, and the owner's settings
- ``pause.json`` — the pause state, when paused. a file of its own so the
  CLI (a short-lived process) and ``processync run`` (a long one) share
  it without a protocol.

settings are the machine owner's, not the server admin's: how long the
machine must sit idle before heavy work, how much CPU is too much,
whether battery work is allowed. env vars override the file for the
Docker image's sake.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

CONFIG_FILE_NAME = "config.json"
PAUSE_FILE_NAME = "pause.json"

DEFAULTS: dict[str, Any] = {
    "server_url": None,          # set by pairing
    "claim_id": None,            # the pairing claim this worker made
    "paired": False,             # the server approved the claim
    "idle_minutes": 10.0,        # untouched this long before heavy work
    "cpu_max_percent": 35.0,     # machine busier than this: no new heavy work
    "allow_unknown_idle": False,  # systems that can't report idle time
                                  # (headless, Docker, Wayland): by default the
                                  # governor must watch the CPU stay quiet for
                                  # the whole idle window before starting; this
                                  # opt-in (for deliberately headless boxes)
                                  # lets a single quiet CPU reading open the gate
    "allow_on_battery": False,   # heavy work on battery power
    "keep_awake": True,          # no automatic sleep while there's work
    "heartbeat_seconds": 30.0,   # check-in cadence while enabled
    "disabled_heartbeat_seconds": 120.0,  # ...while the server has us off
    "poll_seconds": 15.0,        # gap between job claims when there is none
    "status_port": 8799,         # the local status page (127.0.0.1 only)
    "hear_at_once": 0,           # songs fingerprinted side by side; 0: half the cores
}

_ENV_OVERRIDES = {
    "PROCESSYNC_SERVER": "server_url",
    "PROCESSYNC_IDLE_MINUTES": "idle_minutes",
    "PROCESSYNC_CPU_MAX_PERCENT": "cpu_max_percent",
    "PROCESSYNC_ALLOW_UNKNOWN_IDLE": "allow_unknown_idle",
    "PROCESSYNC_ALLOW_ON_BATTERY": "allow_on_battery",
    "PROCESSYNC_KEEP_AWAKE": "keep_awake",
    "PROCESSYNC_STATUS_PORT": "status_port",
    "PROCESSYNC_HEAR_AT_ONCE": "hear_at_once",
}


def config_home() -> Path:
    home = os.environ.get("PROCESSYNC_HOME")
    return Path(home).expanduser() if home else Path.home() / ".processync"


def _coerce(key: str, value: Any) -> Any:
    default = DEFAULTS[key]
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, float):
        return float(value)
    if isinstance(default, int):
        return int(value)
    return value


@dataclass
class WorkerConfig:
    home: Path
    values: dict[str, Any] = field(default_factory=lambda: dict(DEFAULTS))

    def get(self, key: str) -> Any:
        return self.values.get(key, DEFAULTS.get(key))

    def set(self, key: str, value: Any) -> None:
        self.values[key] = value

    @property
    def server_url(self) -> Optional[str]:
        url = self.values.get("server_url")
        return str(url).rstrip("/") if url else None

    def save(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        _put(self.home / CONFIG_FILE_NAME, json.dumps(self.values, indent=2, sort_keys=True) + "\n")


def _put(file: Path, text: str) -> None:
    """whole or not at all. windows won't replace a file while somebody reads
    it, and the running worker reads the pause every few seconds"""
    tmp = file.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    for wait in (0.01, 0.05, 0.1, 0.25, 0.5, None):
        try:
            tmp.replace(file)
            return
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def load_config(home: Optional[Path] = None) -> WorkerConfig:
    home = home or config_home()
    values = dict(DEFAULTS)
    file = home / CONFIG_FILE_NAME
    if file.exists():
        try:
            stored = json.loads(file.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                for key in DEFAULTS:
                    if key in stored:
                        values[key] = _coerce(key, stored[key])
        except (OSError, ValueError):
            pass  # a damaged config file falls back to defaults; pairing state is re-earned
    for env_name, key in _ENV_OVERRIDES.items():
        raw = os.environ.get(env_name)
        if raw not in (None, ""):
            try:
                values[key] = _coerce(key, raw)
            except (TypeError, ValueError):
                pass
    return WorkerConfig(home=home, values=values)


# ── pause state ─────────────────────────────────────────────────────────
# {"mode": "timed", "until": <epoch>} or {"mode": "indefinite"}

def read_pause(home: Path) -> Optional[dict[str, Any]]:
    file = home / PAUSE_FILE_NAME
    for _ in range(20):
        try:
            state = json.loads(file.read_text(encoding="utf-8"))
            return state if isinstance(state, dict) else None
        except PermissionError:
            time.sleep(0.01)    # windows, and it's being replaced right now
        except (OSError, ValueError):
            return None
    return None


def is_paused(home: Path, now: Optional[float] = None) -> bool:
    state = read_pause(home)
    if state is None:
        return False
    if state.get("mode") == "indefinite":
        return True
    until = state.get("until")
    return isinstance(until, (int, float)) and (now or time.time()) < float(until)


def set_pause(home: Path, *, hours: Optional[float] = None, indefinite: bool = False,
              now: Optional[float] = None) -> dict[str, Any]:
    home.mkdir(parents=True, exist_ok=True)
    if indefinite:
        state: dict[str, Any] = {"mode": "indefinite", "set_at": now or time.time()}
    else:
        state = {"mode": "timed", "until": (now or time.time()) + (hours or 1.0) * 3600.0,
                 "set_at": now or time.time()}
    # written the way config.json is: tmp file, then replace. a bare
    # write can be read half-finished by the running worker, and a torn
    # read parses as "not paused" — the failure would land on the owner,
    # whose pause is supposed to outrank everything.
    _put(home / PAUSE_FILE_NAME, json.dumps(state, indent=2) + "\n")
    return state


def clear_pause(home: Path) -> None:
    try:
        (home / PAUSE_FILE_NAME).unlink()
    except FileNotFoundError:
        pass
