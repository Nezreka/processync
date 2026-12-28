"""tracked subprocesses for the ffmpeg-shaped job handlers.

the analysis has its own child-process machinery (copied from SoulSync);
the loudness / markers / thumbnails handlers just run ffmpeg, ffprobe
and fpcalc. they all share this one shape: run a command to completion
capturing its output, remember the process while it runs, and be able
to kill it on the spot — ``kill_all()`` is how the local governor yields
a job mid-handler, the same contract ``analysis_runner.kill_current()``
gives the analysis.
"""

from __future__ import annotations

import subprocess
import threading
from typing import Optional


class CancelledError(RuntimeError):
    """the job's cooperative cancellation flag was set: the local
    governor took the machine back and the stage in flight stopped at
    its next polling point. raised only inside the job's work thread;
    the governor wrapper turns it into the job's "yielded" outcome."""


def check_cancelled(cancel: Optional[threading.Event]) -> None:
    """the polling point every long non-subprocess stage calls between
    chunks: killing a subprocess does nothing for numpy work or an
    upload loop, so those stages stop themselves here."""
    if cancel is not None and cancel.is_set():
        raise CancelledError("the job was yielded")


class ProcessTracker:
    """the subprocesses one handler has in flight right now."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set[subprocess.Popen] = set()

    def register(self, proc: subprocess.Popen) -> None:
        """track a process the caller runs itself (a streaming decode
        read block by block, an fpcalc being fed) so kill_all() ends
        it on a yield like any other."""
        with self._lock:
            self._procs.add(proc)

    def unregister(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)

    def run(self, cmd: list, *, timeout: Optional[float] = None,
            input_data: Optional[bytes] = None) -> subprocess.CompletedProcess:
        """run ``cmd`` to completion, captured. raises TimeoutExpired
        (after killing the process) and OSError like subprocess.run."""
        proc = subprocess.Popen(  # noqa: S603 - our own argv, no shell
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL)
        with self._lock:
            self._procs.add(proc)
        try:
            out, err = proc.communicate(input=input_data, timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.communicate(timeout=10)
            except Exception:  # noqa: BLE001 - it is already being killed
                pass
            raise
        finally:
            with self._lock:
                self._procs.discard(proc)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)

    def kill_all(self) -> None:
        """end everything in flight. safe to call when nothing runs."""
        with self._lock:
            procs = list(self._procs)
        for proc in procs:
            try:
                proc.kill()
            except OSError:
                pass
