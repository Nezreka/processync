"""the hear handler: one local audio file in, its fingerprint out.

Hear recognises a song that's playing by fingerprints like this one. making it
is a second or two of work, so the runner does several songs side by side.
ffmpeg and numpy both work outside python's lock: threads are enough.
"""

from __future__ import annotations

import base64
import os
import sys
import threading
from typing import Any, Optional

from processync.hear import extract, fpv1
from processync.loudness_runner import _low_priority_prefix
from processync.procutil import ProcessTracker, check_cancelled

MOST_AT_ONCE = 8        # what the server hands to one machine


class HearError(RuntimeError):
    """no fingerprint of this file (it said why)."""


def at_once(settings: dict[str, Any]) -> int:
    """how many songs side by side: half the cores, or what the owner said"""
    said = int(settings.get("hear_at_once") or 0)
    return max(1, min(MOST_AT_ONCE, said or (os.cpu_count() or 2) // 2))


def _step_back() -> None:
    """this thread gives way to whatever else the machine does. linux counts
    niceness per thread; elsewhere on posix it would be the whole program's"""
    try:
        if sys.platform.startswith("linux"):
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
        elif sys.platform == "win32":
            import ctypes
            kernel = ctypes.windll.kernel32
            kernel.GetCurrentThread.restype = ctypes.c_void_p
            kernel.SetThreadPriority(ctypes.c_void_p(kernel.GetCurrentThread()), -2)
    except (OSError, AttributeError):
        pass


def run_hear(job: dict[str, Any], path: str, cancel: Optional[threading.Event] = None,
             tracker: Optional[ProcessTracker] = None) -> dict[str, Any]:
    """the job's result payload: ``{hear: {format_version, blob}}``. every song
    has its own tracker: ending one song's ffmpeg must not leave the next one
    with half a song that looks whole"""
    check_cancelled(cancel)
    wanted = (job.get("params") or {}).get("format_version")
    if wanted != fpv1.FORMAT_VERSION:
        raise HearError(f"this worker makes version {fpv1.FORMAT_VERSION} fingerprints, not {wanted!r}. "
                        "it needs an update")
    _step_back()
    pcm = extract.decode(path, tracker or ProcessTracker(), _low_priority_prefix())
    check_cancelled(cancel)     # a killed ffmpeg leaves half a song behind
    hashes, offsets = extract.landmarks(pcm, cancel)
    blob = fpv1.encode_blob(hashes, offsets)
    return {"hear": {"format_version": fpv1.FORMAT_VERSION, "blob": base64.b64encode(blob).decode("ascii")}}
