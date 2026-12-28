"""the worker's end of song analysis: one local file in, the result dict
and the embedding bytes out — the same two things SoulSync's own
MusicAnalysisWorker save path consumes (core/analysis/worker.py:save at
the base commit):

- the result dict is features.analyze's, as it comes back over the
  copied isolated child's line protocol (plain JSON values);
- the embedding is np.asarray(result["features"], dtype="<f4").tobytes()
  — the exact blob save() stores in sonic_embeddings.vector_blob.

the analysis runs in the copied isolated child process, so a crash or a
hang costs one song. kill_current() ends the child: that is how the
local governor yields a job — the runner thread sees AnalysisFailed and
the runner reports the job as yielded, not failed.
"""

from __future__ import annotations

import math
import os
import tempfile
import wave
from typing import Any

import numpy as np


class AnalysisError(RuntimeError):
    """the analysis child couldn't do this song (it said why)."""


def analyze_file(path: str) -> tuple[dict[str, Any], bytes]:
    from processync.analysis import isolated

    try:
        result = isolated.analyze(path, governed=False)
    except isolated.AnalysisFailed as exc:
        raise AnalysisError(str(exc)) from exc
    blob = np.asarray(result["features"], dtype="<f4").tobytes()
    return result, blob


def self_check() -> None:
    """a made-up song through the whole analysis. raises AnalysisError with
    the reason when this machine can't do the work."""
    rate = 22050
    t = np.arange(rate * 12) / rate
    beat = np.exp(-18 * ((t * 2) % 1)) * np.random.default_rng(3).uniform(-1, 1, t.size)
    song = 0.3 * np.sin(2 * math.pi * 220 * t) + 0.2 * np.sin(2 * math.pi * 330 * t) + 0.4 * beat
    fd, path = tempfile.mkstemp(prefix="processync-check-", suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as raw, wave.open(raw, "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes((song * 30000).astype("<i2").tobytes())
        result, blob = analyze_file(path)
        if not blob or not result.get("bpm"):
            raise AnalysisError("the test song came back empty")
    finally:
        os.unlink(path)


def kill_current() -> None:
    """end the analysis child, wherever it is in its song. safe to call
    when nothing is running.

    the child is ended through its own kill(): that marks it stopped
    here, so the waiting analyze() raises AnalysisFailed instead of
    reading the death as a crash and retrying the song — a yield is not
    a crash. (isolated.shutdown() is not used: it waits for the shared
    child's lock, which the in-flight analyze() holds until its song
    ends.)"""
    from processync.analysis import isolated

    child = isolated._CHILD
    if child is not None and child.alive():
        child.kill()
    else:
        isolated.shutdown()
