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
