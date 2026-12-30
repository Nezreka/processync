"""yielding a running job: the local governor kills the analysis child
through analysis_runner.kill_current, the waiting analyze() must raise
(not retry the song as if it had crashed), and the machinery must be
clean for the next song."""

import threading
import time

import numpy as np
import pytest

from processync import analysis_runner, markers_runner, thumbs_runner
from processync.analysis import isolated
from processync.procutil import CancelledError
from processync.runner import Runner, WorkerState

isolated.NEEDS_MB = 64  # see test_roundtrip.py: deployment policy, tight test box


@pytest.fixture()
def song(tmp_path):
    import math
    import struct
    import wave
    path = tmp_path / "long.wav"
    rate = 22050
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * 440.0 * i / rate)))
            for i in range(rate * 60)))
    return str(path)


def test_kill_current_yields_and_recovers(song):
    # a cold child, stopped as soon as it's there: a fast machine is done
    # with a plain sine within a second
    isolated.shutdown()
    box: dict = {}

    def work():
        try:
            analysis_runner.analyze_file(song)
            box["outcome"] = "completed"
        except Exception as exc:  # noqa: BLE001 - the outcome is the assertion's subject
            box["outcome"] = f"error: {type(exc).__name__}"

    thread = threading.Thread(target=work)
    thread.start()
    give_up = time.monotonic() + 30
    while not (isolated._CHILD and isolated._CHILD.alive()) and time.monotonic() < give_up:
        time.sleep(0.005)
    time.sleep(0.05)
    analysis_runner.kill_current()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert box["outcome"] == "error: AnalysisError"

    result, blob = analysis_runner.analyze_file(song)
    assert result["feature_version"] == 3
    assert len(blob) == len(result["features"]) * 4
    isolated.shutdown()


# ── phase 2: a yield must wait for a non-subprocess stage ──────────────

class _YieldGovernor:
    def should_yield(self):
        return True, "the machine is wanted back"


class _StubClient:
    def job_heartbeat(self, job_id):
        pass


def test_yield_waits_for_a_non_subprocess_stage_to_die():
    """a phase-2 handler stuck in numpy work has no subprocess for
    kill_current to kill (kill_fn here is a deliberate no-op). the
    wrapper must set the cancellation flag, the stage must poll it and
    stop, and "yielded" must not be returned while the work thread
    still lives — the old wrapper joined 15s, gave up, and reported
    yielded anyway."""
    runner = Runner(_StubClient(), _YieldGovernor(), {}, WorkerState())
    pcm = np.random.default_rng(1).integers(
        -20000, 20000, size=markers_runner.RATE * 120, dtype=np.int16)
    finished = threading.Event()

    def work(cancel):
        try:
            while True:
                markers_runner.own_fingerprint(pcm, cancel=cancel)
        finally:
            finished.set()

    outcome, why = runner._run_with_governor(
        {"job_id": "job-yield", "lease_seconds": 600}, work, lambda: None)
    assert outcome == "yielded"
    assert why == "the machine is wanted back"
    # the thread is *dead*, not merely abandoned: its finally ran
    # before the wrapper returned, so nothing of this job (work, or
    # the input proxy a real handler holds) outlives the outcome, and
    # the loop — which claims only after run_job returns — cannot
    # claim the next job while this one still lives
    assert finished.is_set()


def test_thumbnail_upload_loop_stops_between_sheets_on_cancel(tmp_path, monkeypatch):
    sheets = []
    for i in range(3):
        sheet = tmp_path / f"{i}.jpg"
        sheet.write_bytes(b"\xff\xd8" + bytes([i]) * 16)
        sheets.append(sheet)
    monkeypatch.setattr(thumbs_runner, "generate", lambda *a, **k: sheets)
    cancel = threading.Event()
    uploads: list[str] = []

    class Client:
        def upload_result_file(self, job_id, name, path):
            uploads.append(name)
            cancel.set()          # the yield lands mid-loop

    job = {"job_id": "job-thumbs", "params": {"duration_s": 20.0}}
    with pytest.raises(CancelledError):
        thumbs_runner.run_thumbnails(job, "proxy://source", Client(), cancel=cancel)
    assert uploads == ["0.jpg"]   # the released job got no more sheets
